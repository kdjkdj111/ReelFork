# ───────────────────────────────────────────────────────────
# /api/save.py  — ReelFork v7
#
# 파이프라인:
#   단축어(URL) → Apify(본문+썸네일) → Gemini(식당명+카테고리)
#   → Naver(주소) → Notion(저장)
#
# v7 신기능: 카테고리 자동 태깅, 썸네일 커버, 방문 체크박스, 통계 API
# ───────────────────────────────────────────────────────────

from http.server import BaseHTTPRequestHandler
import base64
import hashlib
import html
import json
import os
import re
import time
import urllib.parse
import requests
import pyproj
from typing import Optional
from cryptography.fernet import Fernet, InvalidToken
from notion_client import Client as NotionClient
import google.generativeai as genai

NOTION_API_KEY = os.environ.get("NOTION_API_KEY", "").strip()
_raw_db_id     = os.environ.get("NOTION_DB_ID", "").strip().split("?")[0].rstrip("/")
_raw_db_id     = _raw_db_id.split("/")[-1]
_match         = re.search(r"([a-fA-F0-9]{32})$", _raw_db_id.replace("-", ""))
NOTION_DB_ID   = _match.group(1) if _match else _raw_db_id

NOTION_OAUTH_CLIENT_ID     = os.environ.get("NOTION_OAUTH_CLIENT_ID", "").strip()
NOTION_OAUTH_CLIENT_SECRET = os.environ.get("NOTION_OAUTH_CLIENT_SECRET", "").strip()
NOTION_OAUTH_REDIRECT_URI  = os.environ.get("NOTION_OAUTH_REDIRECT_URI", "").strip()
APP_SECRET_KEY             = os.environ.get("APP_SECRET_KEY", "").strip()

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
APIFY_API_TOKEN     = os.environ.get("APIFY_API_TOKEN", "").strip()
NAVER_CLIENT_ID     = os.environ.get("NAVER_CLIENT_ID", "").strip()
NAVER_CLIENT_SECRET = os.environ.get("NAVER_CLIENT_SECRET", "").strip()

APIFY_ACTOR_ID = "apify~instagram-scraper"


# ══════════════════════════════════════════════════════════
#  Stateless Key Encryption & Notion OAuth Helpers
# ══════════════════════════════════════════════════════════
def _get_fernet() -> Optional[Fernet]:
    if not APP_SECRET_KEY:
        return None
    derived = base64.urlsafe_b64encode(hashlib.sha256(APP_SECRET_KEY.encode("utf-8")).digest())
    return Fernet(derived)


def encrypt_user_key(notion_token: str, notion_db_id: str) -> str:
    f = _get_fernet()
    if not f:
        raise ValueError("서버에 APP_SECRET_KEY 환경 변수가 설정되지 않았습니다.")
    payload = json.dumps({"t": notion_token, "d": notion_db_id.replace("-", "")}, separators=(",", ":")).encode("utf-8")
    return "rf1_" + f.encrypt(payload).decode("ascii")


def decrypt_user_key(user_key: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Returns (notion_token, notion_db_id, error_message)"""
    f = _get_fernet()
    if not f:
        return None, None, "서버에 APP_SECRET_KEY 환경 변수가 설정되지 않았습니다."
    raw = (user_key or "").strip()
    if raw.startswith("rf1_"):
        raw = raw[4:]
    try:
        data = json.loads(f.decrypt(raw.encode("ascii")).decode("utf-8"))
        token = (data.get("t") or "").strip()
        db_id = (data.get("d") or "").strip().replace("-", "")
        if not token or not db_id:
            return None, None, "유효하지 않은 노션 연결 키입니다."
        return token, db_id, None
    except (InvalidToken, Exception):
        return None, None, "유효하지 않은 노션 연결 키입니다. 노션 다시 연결하기로 새 키를 발급받아 주세요."


def resolve_or_create_notion_db(access_token: str, duplicated_template_id: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """OAuth 연결 후 사용자의 맛집 DB ID를 찾거나 자동 생성합니다."""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }

    # 1) 템플릿 복제 ID가 내려온 경우: Notion이 비동기로 복제를 마무리하는 데 1~3초 걸릴 수 있어 재시도 후 폴백
    if duplicated_template_id:
        clean_id = duplicated_template_id.replace("-", "")
        for attempt in range(4):
            if attempt > 0:
                time.sleep(1.5)
            db_res = requests.get(f"https://api.notion.com/v1/databases/{clean_id}", headers=headers, timeout=15)
            if db_res.status_code == 200:
                return clean_id, None

            children_res = requests.get(f"https://api.notion.com/v1/blocks/{clean_id}/children", headers=headers, timeout=15)
            if children_res.status_code == 200:
                for block in children_res.json().get("results", []):
                    if block.get("type") == "child_database":
                        return block["id"].replace("-", ""), None
        # 전체 페이지 DB 템플릿인 경우 복제 완료 전이라도 duplicated_template_id 자체가 DB ID이므로 바로 사용
        return clean_id, None

    # 2) 접근 가능한 기존 DB 검색
    search_db = requests.post(
        "https://api.notion.com/v1/search",
        headers=headers,
        json={"filter": {"value": "database", "property": "object"}, "page_size": 5},
        timeout=15,
    )
    if search_db.status_code == 200:
        results = search_db.json().get("results", [])
        if results:
            return results[0]["id"].replace("-", ""), None

    # 3) 접근 가능한 페이지가 있으면 그 아래에 ReelFork 맛집 DB 자동 생성
    search_page = requests.post(
        "https://api.notion.com/v1/search",
        headers=headers,
        json={"filter": {"value": "page", "property": "object"}, "page_size": 5},
        timeout=15,
    )
    if search_page.status_code == 200:
        pages = search_page.json().get("results", [])
        if pages:
            parent_page_id = pages[0]["id"]
            create_payload = {
                "parent": {"type": "page_id", "page_id": parent_page_id},
                "icon": {"type": "emoji", "emoji": "🐷"},
                "title": [{"type": "text", "text": {"content": "ReelFork 맛집 지도"}}],
                "properties": {
                    "식당 이름":   {"title": {}},
                    "주소":        {"rich_text": {}},
                    "인스타 링크": {"url": {}},
                    "등록자":      {"select": {}},
                    "카테고리":    {"select": {}},
                    "지역":        {"select": {}},
                    "메인 메뉴":   {"rich_text": {}},
                    "방문":        {"checkbox": {}},
                    "가게 인스타": {"url": {}},
                    "네이버 앱":   {"url": {}},
                    "카카오맵 앱": {"url": {}},
                },
            }
            created = requests.post("https://api.notion.com/v1/databases", headers=headers, json=create_payload, timeout=15)
            if created.status_code in (200, 201):
                return created.json()["id"].replace("-", ""), None
            return None, f"맛집 DB 자동 생성 실패: {created.text[:200]}"

    return None, "연결된 노션 페이지나 데이터베이스를 찾지 못했습니다. OAuth 화면에서 템플릿 사용 또는 페이지 1개 이상을 선택해 주세요."


def render_oauth_result_html(
    success: bool,
    user_key: str = "",
    db_id: str = "",
    workspace_name: str = "",
    error_message: str = "",
) -> str:
    if not success:
        safe_err = html.escape(error_message or "알 수 없는 오류가 발생했습니다.")
        return f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="UTF-8" /><meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>🐷 ReelFork — 연결 실패</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #f8fafc; color: #1e293b; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 1.5rem; }}
  .card {{ background: #fff; border-radius: 1.5rem; padding: 2rem; max-width: 440px; width: 100%; text-align: center; box-shadow: 0 12px 32px rgba(0,0,0,0.08); }}
  h1 {{ font-size: 1.35rem; margin: 0.5rem 0 1rem; }}
  .err {{ background: #fef2f2; color: #b91c1c; padding: 1rem; border-radius: 0.8rem; font-size: 0.9rem; line-height: 1.5; word-break: break-word; }}
  a {{ display: inline-block; margin-top: 1.2rem; padding: 0.8rem 1.4rem; background: #ff6b35; color: #fff; border-radius: 0.8rem; text-decoration: none; font-weight: 700; }}
</style></head>
<body><div class="card"><div style="font-size:3rem">😥</div><h1>노션 연결에 실패했어요</h1><div class="err">{safe_err}</div><a href="/">홈으로 돌아가기</a></div></body></html>"""

    safe_ws  = html.escape(workspace_name or "내 노션")
    safe_key = html.escape(user_key)
    notion_url = f"https://www.notion.so/{db_id}"
    stats_url  = f"/stats?key={urllib.parse.quote(user_key)}"

    return f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="UTF-8" /><meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>🐷 ReelFork — 노션 연결 완료</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; background: #f8fafc; color: #1e293b; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 1.5rem; }}
  .card {{ background: #fff; border-radius: 1.75rem; padding: 2.2rem 1.75rem; max-width: 440px; width: 100%; text-align: center; box-shadow: 0 12px 36px rgba(0,0,0,0.08); }}
  h1 {{ font-size: 1.45rem; margin: 0.4rem 0 0.4rem; color: #ff6b35; }}
  .sub {{ color: #64748b; font-size: 0.92rem; margin-bottom: 1.4rem; line-height: 1.5; }}
  .key-box {{ background: #f1f5f9; border: 1px solid #e2e8f0; border-radius: 0.9rem; padding: 0.9rem; font-family: monospace; font-size: 0.78rem; word-break: break-all; text-align: left; color: #0f172a; max-height: 110px; overflow-y: auto; }}
  .btn {{ display: block; width: 100%; padding: 0.95rem; border-radius: 0.9rem; border: none; font-size: 0.98rem; font-weight: 700; cursor: pointer; text-decoration: none; margin-top: 0.75rem; }}
  .btn-primary {{ background: linear-gradient(135deg, #ff6b35, #ff9f1c); color: #fff; }}
  .btn-secondary {{ background: #f8fafc; color: #334155; border: 1px solid #e2e8f0; }}
  .guide {{ text-align: left; background: #fff7ed; border-radius: 0.9rem; padding: 1rem; margin-top: 1.2rem; font-size: 0.85rem; line-height: 1.6; color: #9a3412; }}
</style></head>
<body>
  <div class="card">
    <div style="font-size:3.2rem">🎉</div>
    <h1>노션 연결 완료!</h1>
    <p class="sub"><strong>{safe_ws}</strong>에 맛집 DB가 준비되었어요.<br />아래 개인 키를 복사해 iOS 단축어에 붙여넣으세요.</p>
    <div class="key-box" id="userKey">{safe_key}</div>
    <button class="btn btn-primary" id="copyBtn" onclick="copyKey()">📋 노션 연결 키 복사하기</button>
    <a class="btn btn-secondary" href="https://www.icloud.com/shortcuts/29f61e7e8eef4a9c9166c80f1c1290a5" target="_blank">🚀 iOS 단축어 바로 추가하기</a>
    <a class="btn btn-secondary" href="{notion_url}" target="_blank">🗺️ 내 노션 맛집 DB 열기</a>
    <a class="btn btn-secondary" href="{stats_url}">📊 내 맛집 통계 보기</a>
    <div class="guide">
      <strong>다음 단계</strong><br />
      1. 위 <strong>노션 연결 키</strong>를 복사하세요.<br />
      2. iOS 단축어 설치(또는 편집) 시 <strong>key</strong> 항목에 붙여넣으면 끝!<br />
      3. 이 키는 서버에 저장되지 않으니 필요 시 안전하게 보관해 주세요.
    </div>
  </div>
  <script>
    function copyKey() {{
      const text = document.getElementById('userKey').textContent.trim();
      navigator.clipboard.writeText(text).then(() => {{
        const btn = document.getElementById('copyBtn');
        btn.textContent = '✅ 복사 완료!';
        setTimeout(() => btn.textContent = '📋 노션 연결 키 복사하기', 2000);
      }});
    }}
  </script>
</body></html>"""


# ══════════════════════════════════════════════════════════
#  Step 1: Apify — 인스타 본문 + 썸네일
# ══════════════════════════════════════════════════════════
def fetch_instagram_data(instagram_url: str) -> tuple[bool, str, Optional[str]]:
    """Returns (success, caption_or_error, thumbnail_url)"""
    if not APIFY_API_TOKEN:
        return False, "서버에 APIFY_API_TOKEN 환경 변수가 설정되지 않았습니다.", None

    run_url = f"https://api.apify.com/v2/acts/{APIFY_ACTOR_ID}/run-sync-get-dataset-items"
    headers = {"Authorization": f"Bearer {APIFY_API_TOKEN}"}
    params  = {"timeout": 60, "memory": 1024}
    payload = {
        "directUrls":    [instagram_url],
        "resultsType":   "posts",
        "resultsLimit":  1,
        "addParentData": False,
    }

    try:
        res = requests.post(run_url, json=payload, headers=headers, params=params, timeout=90)
        if res.status_code == 401:
            return False, "Apify 인증 실패 (HTTP 401): APIFY_API_TOKEN이 유효하지 않거나 만료되었습니다.", None
        if res.status_code not in (200, 201):
            return False, f"Apify 오류 (HTTP {res.status_code}): {res.text[:200]}", None

        items = res.json()
        if not items:
            return False, "게시물을 찾을 수 없습니다. URL을 다시 확인해주세요.", None

        item    = items[0]
        caption = item.get("caption") or item.get("alt") or item.get("description") or ""

        # 썸네일 URL (우선순위 순)
        thumbnail_url = (
            item.get("displayUrl") or
            item.get("thumbnailUrl") or
            item.get("previewUrl") or
            ((item.get("images") or [None])[0])
        )

        if not caption:
            username = item.get("ownerUsername", "")
            return False, f"캡션(본문)이 없는 게시물입니다. (작성자: @{username})", None

        return True, caption, thumbnail_url

    except requests.exceptions.Timeout:
        return False, "Apify 요청 시간 초과 (60초). 잠시 후 다시 시도해주세요.", None
    except Exception as e:
        return False, f"Apify 호출 오류: {str(e)}", None


# ══════════════════════════════════════════════════════════
#  Step 2: Gemini — 식당명 + 카테고리 추출
# ══════════════════════════════════════════════════════════
def extract_restaurant_info(caption: str) -> tuple[bool, str, str, str, str]:
    """Returns (success, restaurant_name, search_query, category, menu)"""
    genai.configure(api_key=GEMINI_API_KEY)

    from typing import TypedDict

    class RestaurantInfo(TypedDict):
        restaurant_name: str
        category: str
        location_hint: str
        search_query: str
        recommended_menu: str

    prompt = f"""다음은 인스타그램 게시물 본문입니다.

[본문]
{caption[:2000]}

이 본문이 '음식점(식당)'이나 '카페'를 소개하는 글인지 먼저 판단하세요. 
만약 옷가게, 소품샵, 팝업스토어, 전시회, 개인 일상글 등 맛집/카페와 무관한 게시물이라면 억지로 정보를 찾지 말고 "restaurant_name"에 "null"을 반환하세요.
맛집/카페일 경우 주어진 스키마에 맞게 정보를 추출하세요.
- category: 한식|카페|일식|중식|양식|술집|분식|아시안|디저트|기타 중 하나
- search_query: 네이버 지도 검색 쿼리 (이름+지역, 예: 홍대 몽카페)
- recommended_menu: 본문에 언급된 메뉴 최대 3개 (예: 비빔국수, 곱창전골). 없으면 빈 문자열
"""

    models_to_try = ["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

    for model_name in models_to_try:
        try:
            model = genai.GenerativeModel(model_name)
            resp  = model.generate_content(
                prompt,
                generation_config=genai.GenerationConfig(
                    response_mime_type="application/json",
                    response_schema=RestaurantInfo
                )
            )
            clean = resp.text.strip()
            data  = json.loads(clean)

            name     = data.get("restaurant_name")
            query    = data.get("search_query", name or "")
            category = data.get("category", "기타") or "기타"
            menu     = data.get("recommended_menu", "") or ""

            if not name or name == "null":
                print(f"[Gemini] 본문: {caption[:300]}")
                print(f"[Gemini] 결과: {clean}")
                return False, "", "맛집이나 카페를 소개하는 게시글이 아닙니다. 저장을 취소합니다.", "기타", ""

            return True, str(name), str(query), str(category), str(menu)
        except Exception as e:
            if "404" in str(e):
                continue
            return False, "", str(e), "기타", ""

    return False, "", "모든 Gemini 모델 실패 (404 오류)", "기타", ""


# ══════════════════════════════════════════════════════════
#  Step 3: Naver — 주소 조회
# ══════════════════════════════════════════════════════════
def search_naver_address(query: str) -> tuple[Optional[str], Optional[str], Optional[float], Optional[float]]:
    """Returns (road_address, naver_map_link, lat, lon)"""
    url     = "https://openapi.naver.com/v1/search/local.json"
    headers = {
        "X-Naver-Client-Id":     NAVER_CLIENT_ID,
        "X-Naver-Client-Secret": NAVER_CLIENT_SECRET,
    }
    params = {"query": query, "display": 1}

    try:
        res   = requests.get(url, headers=headers, params=params, timeout=8)
        data  = res.json()
        items = data.get("items", [])
        if not items:
            return None, None, None, None

        item    = items[0]
        address = re.sub(r"<.*?>", "", item.get("roadAddress") or item.get("address") or "")
        link    = item.get("link", "")

        lat, lon = None, None
        try:
            mapx_str = item.get("mapx")
            mapy_str = item.get("mapy")
            if mapx_str and mapy_str:
                x = float(mapx_str)
                y = float(mapy_str)
                if x > 10000000 and y > 10000000:
                    cand_lon = x / 10000000.0
                    cand_lat = y / 10000000.0
                    if 124 < cand_lon < 132 and 33 < cand_lat < 43:
                        lon, lat = cand_lon, cand_lat
                if lon is None or lat is None:
                    katech_crs  = "+proj=tmerc +lat_0=38 +lon_0=128 +k=0.9999 +x_0=400000 +y_0=600000 +ellps=bessel +units=m +no_defs +towgs84=-115.80,474.99,674.11,1.16,-2.31,-1.63,6.43"
                    wgs84_crs   = "EPSG:4326"
                    transformer = pyproj.Transformer.from_crs(katech_crs, wgs84_crs, always_xy=True)
                    cand_lon, cand_lat = transformer.transform(x, y)
                    if str(cand_lon).lower() not in ["inf", "-inf", "nan"]:
                        if 124 < cand_lon < 132 and 33 < cand_lat < 43:
                            lon, lat = cand_lon, cand_lat
        except Exception:
            pass

        return address or None, link or None, lat, lon
    except Exception:
        return None, None, None, None


# ══════════════════════════════════════════════════════════
#  Step 4: Notion 저장
# ══════════════════════════════════════════════════════════
def save_to_notion(
    restaurant_name: str,
    address: Optional[str],
    instagram_url: str,
    nickname: str,
    naver_link: Optional[str] = None,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
    category: Optional[str] = None,
    thumbnail_url: Optional[str] = None,
    menu: Optional[str] = None,
    search_query: Optional[str] = None,
    notion_api_key: Optional[str] = None,
    notion_db_id: Optional[str] = None,
) -> dict:
    api_key = (notion_api_key or NOTION_API_KEY or "").strip()
    db_id   = (notion_db_id or NOTION_DB_ID or "").strip()
    if not api_key or not db_id:
        return {"error": "Notion 환경 변수 미설정"}

    notion = NotionClient(auth=api_key, notion_version="2025-09-03")

    properties: dict = {
        "식당 이름":  {"title": [{"text": {"content": restaurant_name}}]},
        "인스타 링크": {"url": instagram_url},
        "등록자":    {"select": {"name": nickname}},
        "방문":      {"checkbox": False},
    }

    # 카테고리
    if category:
        properties["카테고리"] = {"select": {"name": category}}

    # 메인 메뉴
    if menu:
        properties["메인 메뉴"] = {"rich_text": [{"text": {"content": menu}}]}

    # 네이버/카카오 앱 딥링크 (Notion URL 속성은 https만 허용하므로 유니버셜 웹 링크 사용)
    if search_query:
        import urllib.parse
        encoded_query = urllib.parse.quote(search_query)
        properties["네이버 앱"] = {"url": f"https://m.map.naver.com/search2/search.naver?query={encoded_query}"}
        properties["카카오맵 앱"] = {"url": f"https://map.kakao.com/link/search/{encoded_query}"}

    # 지역 (주소 첫 단어에서 추출)
    if address:
        parts = address.strip().split()
        if parts:
            f = parts[0]
            region = f
            
            # 도 단위(Province) 확인
            is_province = any(f.startswith(p) for p in ["경기", "강원", "충북", "충청북", "충남", "충청남", "전북", "전라북", "전남", "전라남", "경북", "경상북", "경남", "경상남", "제주"])
            
            if f.startswith("서울"): region = "서울"
            elif f.startswith("부산"): region = "부산"
            elif f.startswith("대구"): region = "대구"
            elif f.startswith("인천"): region = "인천"
            elif f.startswith("광주"): region = "광주"
            elif f.startswith("대전"): region = "대전"
            elif f.startswith("울산"): region = "울산"
            elif f.startswith("세종"): region = "세종"
            elif is_province:
                if len(parts) > 1:
                    region = parts[1]
                else:
                    region = f[:2]
            else:
                region = f

            # 시/군 제거 (예: 안동시 -> 안동, 칠곡군 -> 칠곡)
            if region.endswith("시") or region.endswith("군"):
                region = region[:-1]
                
            properties["지역"] = {"select": {"name": region}}

    # 주소
    if address:
        if lat and lon:
            properties["주소"] = {
                "place": {"lat": lat, "lon": lon, "name": address, "address": address}
            }
        else:
            properties["주소"] = {"rich_text": [{"text": {"content": address}}]}

    # 네이버 지도 링크
    if naver_link:
        properties["가게 인스타"] = {"url": naver_link}

    # 썸네일 → 페이지 커버
    cover = {"type": "external", "external": {"url": thumbnail_url}} if thumbnail_url else None

    try:
        create_kwargs: dict = {
            "parent":     {"database_id": db_id},
            "properties": properties,
        }
        if cover:
            create_kwargs["cover"] = cover
            create_kwargs["children"] = [
                {
                    "object": "block",
                    "type": "image",
                    "image": {
                        "type": "external",
                        "external": {"url": thumbnail_url}
                    }
                }
            ]

        page = notion.pages.create(**create_kwargs)
        return {"notion_page_id": page["id"], "page_obj": page}
    except Exception as e:
        error_msg = str(e)
        if "is not a property that exists" in error_msg or "Cannot find property" in error_msg:
            popped_any = False
            for key in list(properties.keys()):
                if key in error_msg:
                    properties.pop(key, None)
                    popped_any = True
            
            if not popped_any:
                for key in ["가게 인스타", "지역", "카테고리", "방문", "주소", "네이버 앱", "카카오맵 앱"]:
                    properties.pop(key, None)
            try:
                page = notion.pages.create(
                    parent={"database_id": db_id},
                    properties=properties,
                )
                return {"notion_page_id": page["id"], "page_obj": page, "warning": f"일부 속성이 누락되어 제외됨: {error_msg}"}
            except Exception as e2:
                return {"error": f"Notion API 재시도 오류: {str(e2)}"}
        return {"error": f"Notion API 오류: {error_msg}"}


# ══════════════════════════════════════════════════════════
#  Stats: Notion DB 집계
# ══════════════════════════════════════════════════════════
def get_stats(
    notion_api_key: Optional[str] = None,
    notion_db_id: Optional[str] = None,
) -> dict:
    api_key = (notion_api_key or NOTION_API_KEY or "").strip()
    db_id   = (notion_db_id or NOTION_DB_ID or "").strip()
    if not api_key or not db_id:
        return {"error": "Notion 환경 변수 미설정"}

    all_pages = []
    cursor    = None

    try:
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Notion-Version": "2022-06-28",
            "Content-Type": "application/json"
        }
        while True:
            payload = {"page_size": 100}
            if cursor:
                payload["start_cursor"] = cursor
            
            res = requests.post(
                f"https://api.notion.com/v1/databases/{db_id}/query",
                headers=headers,
                json=payload
            )
            res.raise_for_status()
            result = res.json()
            
            all_pages.extend(result.get("results", []))
            if not result.get("has_more"):
                break
            cursor = result.get("next_cursor")
    except Exception as e:
        import traceback
        return {"error": f"{str(e)} | Response: {res.text if 'res' in locals() else ''}", "traceback": traceback.format_exc(), "debug_db_id": db_id}

    total          = len(all_pages)
    visited        = 0
    by_region:    dict = {}
    by_category:  dict = {}
    by_registrar: dict = {}

    for page in all_pages:
        props = page.get("properties", {})

        if props.get("방문", {}).get("checkbox", False):
            visited += 1

        if r := (props.get("지역", {}).get("select") or {}).get("name"):
            by_region[r] = by_region.get(r, 0) + 1

        if c := (props.get("카테고리", {}).get("select") or {}).get("name"):
            by_category[c] = by_category.get(c, 0) + 1

        if n := (props.get("등록자", {}).get("select") or {}).get("name"):
            by_registrar[n] = by_registrar.get(n, 0) + 1

    return {
        "total":        total,
        "visited":      visited,
        "unvisited":    total - visited,
        "by_region":    dict(sorted(by_region.items(),    key=lambda x: -x[1])),
        "by_category":  dict(sorted(by_category.items(),  key=lambda x: -x[1])),
        "by_registrar": dict(sorted(by_registrar.items(), key=lambda x: -x[1])),
    }


# ══════════════════════════════════════════════════════════
#  Vercel HTTP Handler
# ══════════════════════════════════════════════════════════
class handler(BaseHTTPRequestHandler):

    def log_message(self, format, *args):
        print(f"[ReelFork] {format % args}")

    def _json(self, status: int, body: dict):
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type",                  "application/json; charset=utf-8")
        self.send_header("Content-Length",                str(len(payload)))
        self.send_header("Access-Control-Allow-Origin",  "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(payload)

    def _html(self, filename: str):
        import pathlib
        try:
            path  = pathlib.Path(__file__).parent.parent / filename
            data  = path.read_text(encoding="utf-8").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type",   "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            self._json(500, {"error": f"{filename} 로딩 실패: {e}"})

    def _html_str(self, status: int, content: str):
        data = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _get_redirect_uri(self) -> str:
        if NOTION_OAUTH_REDIRECT_URI:
            return NOTION_OAUTH_REDIRECT_URI
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "localhost:3000"
        proto = self.headers.get("X-Forwarded-Proto") or ("http" if host.startswith("localhost") else "https")
        return f"{proto}://{host}/api/auth/callback"

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin",  "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path   = parsed.path.rstrip("/") or "/"
        qs     = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            self._html("index.html")
        elif path == "/stats":
            self._html("stats.html")
        elif path == "/api/stats":
            user_key = (qs.get("key", [""])[0] or "").strip()
            if user_key:
                u_token, u_db, err = decrypt_user_key(user_key)
                if err:
                    self._json(401, {"error": err})
                    return
                self._json(200, get_stats(notion_api_key=u_token, notion_db_id=u_db))
            else:
                self._json(200, get_stats())
        elif path == "/api/auth/login":
            if not NOTION_OAUTH_CLIENT_ID or not NOTION_OAUTH_CLIENT_SECRET or not APP_SECRET_KEY:
                self._html_str(500, render_oauth_result_html(
                    False,
                    error_message="서버에 Notion OAuth 환경 변수(NOTION_OAUTH_CLIENT_ID, NOTION_OAUTH_CLIENT_SECRET, APP_SECRET_KEY)가 아직 설정되지 않았습니다."
                ))
                return
            redirect_uri = self._get_redirect_uri()
            auth_url = "https://api.notion.com/v1/oauth/authorize?" + urllib.parse.urlencode({
                "client_id":     NOTION_OAUTH_CLIENT_ID,
                "response_type": "code",
                "owner":         "user",
                "redirect_uri":  redirect_uri,
            })
            self.send_response(302)
            self.send_header("Location", auth_url)
            self.end_headers()
        elif path == "/api/auth/callback":
            oauth_error = (qs.get("error", [""])[0] or "").strip()
            if oauth_error:
                self._html_str(400, render_oauth_result_html(False, error_message=f"노션 인증이 취소되었거나 실패했습니다: {oauth_error}"))
                return

            code = (qs.get("code", [""])[0] or "").strip()
            if not code:
                self._html_str(400, render_oauth_result_html(False, error_message="인증 코드(code)가 누락되었습니다."))
                return

            if not NOTION_OAUTH_CLIENT_ID or not NOTION_OAUTH_CLIENT_SECRET or not APP_SECRET_KEY:
                self._html_str(500, render_oauth_result_html(False, error_message="서버 OAuth 환경 변수가 설정되지 않았습니다."))
                return

            try:
                redirect_uri = self._get_redirect_uri()
                basic = base64.b64encode(f"{NOTION_OAUTH_CLIENT_ID}:{NOTION_OAUTH_CLIENT_SECRET}".encode("utf-8")).decode("ascii")
                token_res = requests.post(
                    "https://api.notion.com/v1/oauth/token",
                    headers={
                        "Authorization": f"Basic {basic}",
                        "Content-Type":  "application/json",
                    },
                    json={
                        "grant_type":   "authorization_code",
                        "code":         code,
                        "redirect_uri": redirect_uri,
                    },
                    timeout=20,
                )
                if token_res.status_code != 200:
                    self._html_str(502, render_oauth_result_html(False, error_message=f"노션 토큰 발급 실패 (HTTP {token_res.status_code}): {token_res.text[:200]}"))
                    return

                token_data     = token_res.json()
                access_token   = (token_data.get("access_token") or "").strip()
                workspace_name = token_data.get("workspace_name") or "내 노션"
                dup_id         = token_data.get("duplicated_template_id")

                db_id, db_err = resolve_or_create_notion_db(access_token, dup_id)
                if db_err or not db_id:
                    self._html_str(400, render_oauth_result_html(False, error_message=db_err or "맛집 DB를 확인하지 못했습니다."))
                    return

                user_key = encrypt_user_key(access_token, db_id)
                self._html_str(200, render_oauth_result_html(True, user_key=user_key, db_id=db_id, workspace_name=workspace_name))
            except Exception as e:
                self._html_str(500, render_oauth_result_html(False, error_message=f"연결 처리 중 오류: {str(e)}"))
        else:
            self._json(200, {
                "status":   "ok",
                "service":  "🐷 ReelFork",
                "version":  "7.1.0",
                "pipeline": "Apify → Gemini → Naver → Notion",
            })

    def do_POST(self):
        t_start = time.time()
        parsed  = urllib.parse.urlparse(self.path)
        qs      = urllib.parse.parse_qs(parsed.query)

        try:
            length = int(self.headers.get("Content-Length", 0))
            body   = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            self._json(400, {"success": False, "message": "요청 바디를 파싱하지 못했습니다."})
            return

        instagram_url = (body.get("url") or "").strip()
        nickname      = (body.get("nickname") or "익명").strip()[:20]
        user_key      = (body.get("key") or body.get("user_key") or qs.get("key", [""])[0] or "").strip()

        if not instagram_url:
            self._json(400, {"success": False, "message": "url 파라미터가 필요합니다."})
            return

        # 개인 노션 연결 키가 넘어온 경우 사전에 복호화 검증 (잘못된 키로 Apify 크레딧 소모 방지)
        target_notion_key: Optional[str] = None
        target_notion_db:  Optional[str] = None
        if user_key:
            target_notion_key, target_notion_db, key_err = decrypt_user_key(user_key)
            if key_err:
                self._json(401, {"success": False, "message": f"❌ {key_err}"})
                return

        print(f"[ReelFork v7] 저장 시작 | {instagram_url} | by {nickname} | custom_key={bool(user_key)}")

        # ── Step 1: Apify
        ok, caption, thumbnail_url = fetch_instagram_data(instagram_url)
        if not ok:
            self._json(502, {"success": False, "message": f"❌ 스크래핑 실패: {caption}"})
            return
        print(f"[ReelFork v7] 캡션 {len(caption)}자 / 썸네일: {bool(thumbnail_url)}")

        # ── Step 2: Gemini
        ok, restaurant_name, search_query, category, menu = extract_restaurant_info(caption)
        if not ok:
            self._json(400, {"success": False, "message": f"❌ {search_query}"})
            return
        print(f"[ReelFork v7] {restaurant_name} / {category} / 메뉴: {menu} / 검색어: {search_query}")

        # ── Step 3: Naver
        address, naver_link, lat, lon = search_naver_address(search_query)
        print(f"[ReelFork v7] 주소: {address}")

        # ── Step 4: Notion
        result = save_to_notion(
            restaurant_name=restaurant_name,
            address=address,
            instagram_url=instagram_url,
            nickname=nickname,
            naver_link=naver_link,
            lat=lat,
            lon=lon,
            category=category,
            thumbnail_url=thumbnail_url,
            menu=menu,
            search_query=search_query,
            notion_api_key=target_notion_key,
            notion_db_id=target_notion_db,
        )

        elapsed = round(time.time() - t_start, 2)

        if "error" in result:
            self._json(502, {"success": False, "message": f"❌ Notion 저장 실패: {result['error']}"})
            return

        addr_display = address or "주소 미확인"
        print(f"[ReelFork v7] ✅ {restaurant_name} ({category}) | {addr_display} | {elapsed}s")

        msg = f"✅ {restaurant_name} 저장 완료!"
        if "warning" in result:
            msg += f"\n⚠️ {result['warning']}"

        self._json(200, {
            "success":         True,
            "message":         msg,
            "restaurant_name": restaurant_name,
            "category":        category,
            "menu":            menu or "",
            "address":         addr_display,
            "naver_link":      naver_link or "",
            "registered_by":   nickname,
            "elapsed_s":       elapsed,
            "debug_notion_category": result.get("page_obj", {}).get("properties", {}).get("카테고리")
        })
