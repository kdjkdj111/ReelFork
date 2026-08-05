# ───────────────────────────────────────────────────────────
# backfill_menu.py — 기존 맛집 데이터에 "메인 메뉴" 소급 적용
#
# 사용법:
#   pip install requests
#   python backfill_menu.py
#
# .env 파일에서 API 키를 읽어옵니다.
# ───────────────────────────────────────────────────────────

import json
import os
import re
import time
import requests

# ── .env 로드 (외부 패키지 없이 직접 파싱) ──
def load_env(filepath=".env"):
    """python-dotenv 없이 .env 파일을 직접 읽어서 환경 변수에 설정"""
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                os.environ[key] = val
        print(f"✅ {filepath} 로드 완료")
    except FileNotFoundError:
        print(f"⚠️  {filepath} 파일 없음 → 시스템 환경 변수 사용")

load_env(".env")

NOTION_API_KEY  = os.environ.get("NOTION_API_KEY", "").strip()
GEMINI_API_KEY  = os.environ.get("GEMINI_API_KEY", "").strip()
APIFY_API_TOKEN = os.environ.get("APIFY_API_TOKEN", "").strip()

_raw_db_id = os.environ.get("NOTION_DB_ID", "").strip().split("?")[0].rstrip("/")
_raw_db_id = _raw_db_id.split("/")[-1]
_match     = re.search(r"([a-fA-F0-9]{32})$", _raw_db_id.replace("-", ""))
NOTION_DB_ID = _match.group(1) if _match else _raw_db_id

APIFY_ACTOR_ID = "apify~instagram-scraper"

# ── 설정 ──
DRY_RUN = False   # True로 바꾸면 Notion 업데이트 없이 결과만 출력
DELAY   = 5       # 건 사이 대기 시간(초) — API 레이트 리밋 방지


def get_all_pages():
    """Notion DB에서 전체 페이지 조회"""
    headers = {
        "Authorization": f"Bearer {NOTION_API_KEY}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }
    pages = []
    cursor = None

    while True:
        payload = {"page_size": 100}
        if cursor:
            payload["start_cursor"] = cursor

        res = requests.post(
            f"https://api.notion.com/v1/databases/{NOTION_DB_ID}/query",
            headers=headers,
            json=payload,
        )
        res.raise_for_status()
        result = res.json()
        pages.extend(result.get("results", []))

        if not result.get("has_more"):
            break
        cursor = result.get("next_cursor")

    return pages


def get_page_info(page):
    """페이지에서 식당 이름, 인스타 링크, 메인 메뉴 추출"""
    props = page.get("properties", {})

    # 식당 이름
    title_prop = props.get("식당 이름", {})
    title_arr = title_prop.get("title", [])
    name = title_arr[0]["text"]["content"] if title_arr else "(이름 없음)"

    # 인스타 링크
    insta_url = props.get("인스타 링크", {}).get("url", "")

    # 기존 메인 메뉴
    menu_prop = props.get("메인 메뉴", {})
    menu_texts = menu_prop.get("rich_text", [])
    existing_menu = menu_texts[0]["text"]["content"] if menu_texts else ""

    return name, insta_url, existing_menu


def fetch_caption(instagram_url):
    """Apify로 캡션 가져오기"""
    run_url = f"https://api.apify.com/v2/acts/{APIFY_ACTOR_ID}/run-sync-get-dataset-items"
    params  = {"token": APIFY_API_TOKEN, "timeout": 60, "memory": 1024}
    payload = {
        "directUrls":   [instagram_url],
        "resultsType":  "posts",
        "resultsLimit": 1,
        "addParentData": False,
    }

    try:
        res = requests.post(run_url, json=payload, params=params, timeout=120)
        if res.status_code not in (200, 201):
            return None

        items = res.json()
        if not items:
            return None

        item = items[0]
        return item.get("caption") or item.get("alt") or item.get("description") or ""
    except requests.exceptions.Timeout:
        print("  ⏱️  Apify 타임아웃")
        return None
    except Exception as e:
        print(f"  ⚠️  Apify 오류: {e}")
        return None


def extract_menu(caption):
    """Gemini REST API로 메뉴명 추출 (429 시 백오프 재시도)"""
    prompt = f"""다음은 인스타그램 맛집/카페 게시물 본문입니다.

[본문]
{caption[:2000]}

본문에서 언급된 음식/음료 메뉴명만 최대 3개 추출하세요.
반드시 본문에 나온 메뉴만 적고, 추측하지 마세요.
메뉴 언급이 없으면 빈 문자열을 반환하세요.

JSON 형식으로 응답:
{{"menu": "메뉴1, 메뉴2, 메뉴3 (또는 빈 문자열)"}}"""

    # 최신 지원 모델 사용 (rate limit 방지를 위한 백오프 포함)
    models = ["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    for model_name in models:
        # 429 재시도: 최대 3회, 지수 백오프
        for attempt in range(3):
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
                body = {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {
                        "responseMimeType": "application/json",
                    },
                }
                res = requests.post(url, json=body, timeout=30)

                if res.status_code == 404:
                    break  # 이 모델은 없음 → 다음 모델
                if res.status_code == 429:
                    wait = (attempt + 1) * 10  # 10초, 20초, 30초
                    print(f"  ⏳ {model_name} 레이트 리밋 → {wait}초 대기 (시도 {attempt+1}/3)")
                    time.sleep(wait)
                    continue
                res.raise_for_status()

                data = res.json()
                text = data["candidates"][0]["content"]["parts"][0]["text"]
                parsed = json.loads(text.strip())
                return parsed.get("menu", "") or ""

            except Exception as e:
                if "404" in str(e):
                    break
                print(f"  ⚠️  Gemini 오류 ({model_name}): {e}")
                break # 에러 나면 다음 모델로 넘어감

    # 모든 모델이 실패한 경우
    return None


def update_notion_menu(page_id, menu_text):
    """Notion 페이지의 '메인 메뉴' 필드 업데이트"""
    headers = {
        "Authorization": f"Bearer {NOTION_API_KEY}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }
    payload = {
        "properties": {
            "메인 메뉴": {
                "rich_text": [{"text": {"content": menu_text}}]
            }
        }
    }
    res = requests.patch(
        f"https://api.notion.com/v1/pages/{page_id}",
        headers=headers,
        json=payload,
    )
    res.raise_for_status()
    return True


def main():
    print("=" * 50)
    print("🐷 ReelFork — 메인 메뉴 백필 스크립트")
    print("=" * 50)

    if DRY_RUN:
        print("⚠️  DRY_RUN 모드 — Notion 업데이트 안 함\n")

    # 1. 전체 페이지 조회
    print("📋 Notion DB 조회 중...")
    pages = get_all_pages()
    print(f"   총 {len(pages)}건\n")

    # 2. 메인 메뉴가 비어있는 것만 필터
    targets = []
    for page in pages:
        name, insta_url, existing_menu = get_page_info(page)
        if not existing_menu and insta_url:
            targets.append((page["id"], name, insta_url))

    print(f"🎯 메인 메뉴 비어있는 건: {len(targets)}건")
    if not targets:
        print("✅ 모두 채워져 있습니다. 종료!")
        return

    print()

    # 3. 하나씩 처리
    success = 0
    skipped = 0
    failed  = 0

    for i, (page_id, name, insta_url) in enumerate(targets, 1):
        print(f"[{i}/{len(targets)}] {name}")
        print(f"  🔗 {insta_url}")

        try:
            # Apify 스크래핑
            caption = fetch_caption(insta_url)
            if not caption:
                print("  ⏭️  캡션 없음 → 스킵")
                skipped += 1
                time.sleep(DELAY)
                continue

            # Gemini 메뉴 추출
            menu = extract_menu(caption)
            if not menu:
                print("  ⏭️  메뉴 언급 없음 → 스킵")
                skipped += 1
                time.sleep(DELAY)
                continue

            print(f"  🍽️  메뉴: {menu}")

            # Notion 업데이트
            if not DRY_RUN:
                update_notion_menu(page_id, menu)
                print("  ✅ 저장 완료")
            else:
                print("  🔍 (DRY_RUN — 저장 안 함)")

            success += 1

        except Exception as e:
            print(f"  ❌ 오류: {e}")
            failed += 1

        time.sleep(DELAY)

    # 4. 결과 요약
    print("\n" + "=" * 50)
    print(f"📊 결과: 성공 {success} / 스킵 {skipped} / 실패 {failed} / 총 {len(targets)}")
    print("=" * 50)


if __name__ == "__main__":
    main()
