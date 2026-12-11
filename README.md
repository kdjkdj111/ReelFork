# 🐷 ReelFork

> 인스타그램 릴스에서 **공유** 버튼 하나로 나만의 노션 맛집 지도에 자동 저장되는 iOS 단축어 서비스

인스타에서 본 맛집 릴스를 저장해뒀다가 정작 어디였는지 못 찾는 불편함에서 시작된 프로젝트입니다.  
릴스를 보다가 공유 버튼을 누르면 **식당명·주소·카테고리·추천 메뉴·지도 링크·썸네일**까지 Notion 맛집 DB에 자동으로 정리됩니다.

🔗 **바로 사용하기**: https://reelfork.vercel.app

<br />

## 30초 시작하기

별도 앱 설치나 복잡한 노션 수동 세팅 없이 **OAuth 원클릭 연결**로 바로 쓸 수 있습니다.

1. **노션 원클릭 연결**: [ReelFork 페이지](https://reelfork.vercel.app)에서 **내 노션에 원클릭 연결하기** 클릭 → 템플릿 DB 자동 복제 후 개인 키(`rf1_...`) 복사
2. **iOS 단축어 추가**: [단축어 iCloud 링크](https://www.icloud.com/shortcuts/29f61e7e8eef4a9c9166c80f1c1290a5) (또는 페이지 내 QR 스캔)로 추가하면서 **닉네임**과 **노션 연결 키** 입력
3. **릴스 저장**: 인스타그램 릴스 → **공유 → 🐷 ReelFork** 선택하면 내 노션에 자동 저장!

> 💡 키를 비워두면 서버에 설정된 기본 공용 DB로 저장되므로 크루/친구 공동 맛집 지도 용도로도 함께 쓸 수 있습니다.

<br />

## 미리보기

저장 항목: `식당 이름`, `주소(지도 핀)`, `카테고리`, `지역`, `메인 메뉴`, `인스타 원본 링크`, `네이버/카카오맵 링크`, `등록자`, `방문 체크`, `썸네일 커버`

| 단축어 설치 안내 페이지 | 맛집 통계 대시보드 |
|:---:|:---:|
| ![home](docs/home.png) | ![stats](docs/stats.png) |

**저장 결과 — Notion DB**

![notion](docs/notion.png)

**지도 뷰**

![map](docs/map.png)

<br />

---

## 개발 아키텍처

```
iOS 단축어 (공유 시트)
    ↓ Instagram URL + 개인 키(선택)
Apify (apify~instagram-scraper)
    ↓ 게시물 본문 + 썸네일
Gemini (Structured JSON Output)
    ↓ 식당명 / 카테고리 / 추천 메뉴 / 검색 쿼리
Naver 지역 검색 API + pyproj 좌표 변환
    ↓ 도로명 주소 + 위경도 좌표
Notion API (개인 OAuth DB 또는 기본 DB에 페이지 생성)
```

### 기술 스택

- **Runtime**: Python 3.11 / Vercel Serverless
- **스크래핑**: [Apify](https://apify.com) — `apify~instagram-scraper` 액터
- **AI 추출**: Google Gemini (JSON 모드, 구조화된 응답)
- **주소 검색**: Naver 지역 검색 API + `pyproj` 좌표 변환
- **저장소 & 인증**: Notion API (OAuth 템플릿 자동 복제 + `cryptography` Fernet 무상태 개인 키)

### 프로젝트 구조

```
├── api/
│   └── save.py        # 메인 API & OAuth 핸들러 (Vercel Serverless Function)
├── index.html         # 노션 연결 및 단축어 설치 안내 페이지
├── stats.html         # 맛집 통계 대시보드 (/stats, /stats?key=...)
├── vercel.json        # Vercel 라우팅 설정
├── requirements.txt   # Python 패키지
└── .env.example       # 환경 변수 템플릿
```

<br />

## API 명세

### `POST /api/save`

인스타 릴스 URL을 받아 파이프라인 실행 후 Notion에 저장합니다.

**Request**
```json
{
  "url": "https://www.instagram.com/reel/xxxxx/",
  "nickname": "홍길동",
  "key": "rf1_... (선택: OAuth로 발급받은 개인 노션 연결 키)"
}
```

**Response (200)**
```json
{
  "success": true,
  "message": "✅ 몽카페 저장 완료!",
  "restaurant_name": "몽카페",
  "category": "카페",
  "address": "서울 마포구 와우산로 ...",
  "elapsed_s": 8.3
}
```

**Response (오류)**
```json
{ "success": false, "message": "❌ 맛집이나 카페를 소개하는 게시글이 아닙니다." }
```

### `GET /api/stats`

저장된 맛집 현황을 집계합니다. 개인 키를 쿼리로 넘기면(`/api/stats?key=rf1_...`, `/stats?key=rf1_...`) 해당 사용자의 노션 DB 통계를 조회합니다.

```json
{
  "total": 42,
  "visited": 11,
  "unvisited": 31,
  "by_region": { "서울": 20, "부산": 8 },
  "by_category": { "카페": 14, "한식": 10 },
  "by_registrar": { "홍길동": 15, "김철수": 12 }
}
```

### `GET /api/auth/login` · `GET /api/auth/callback`

Notion OAuth 원클릭 연결 엔드포인트입니다. 승인 시 템플릿 맛집 DB를 사용자 워크스페이스에 자동 복제하고, 별도 서버 DB 없이 동작하는 암호화된 개인 연결 키(`rf1_...`)를 발급합니다.

<br />

## 직접 서버 배포하기 (Self-Hosting)

### 1. 필요한 API 키

| 서비스 | 발급 경로 | 용도 |
|---|---|---|
| Gemini | [Google AI Studio](https://aistudio.google.com/app/apikey) | 본문에서 식당 정보 추출 |
| Notion | [notion.so/my-integrations](https://www.notion.so/my-integrations) | DB 저장 (Internal 또는 OAuth Public) |
| Apify | [apify.com](https://apify.com) | 인스타 게시물 스크래핑 |
| Naver | [developers.naver.com](https://developers.naver.com) | 주소 검색 (지역 검색 API) |

수동으로 Notion DB 속성 구성 및 Integration 연결이 필요한 경우 [NOTION_SETUP.md](./NOTION_SETUP.md)를 참고하세요.

### 2. 환경 변수

`.env.example` 기준. Vercel 배포 시 **Settings → Environment Variables**에 등록합니다.

```
NOTION_API_KEY      = secret_xxx...
NOTION_DB_ID        = (DB 페이지 URL에서 추출한 32자리 ID)
GEMINI_API_KEY      = AIzaSy...
APIFY_API_TOKEN     = apify_api_...
NAVER_CLIENT_ID     = (네이버 개발자센터 앱 Client ID)
NAVER_CLIENT_SECRET = (네이버 개발자센터 앱 Client Secret)

# (선택) 원클릭 노션 연결(OAuth) 기능 사용 시
NOTION_OAUTH_CLIENT_ID     = (Notion OAuth Client ID)
NOTION_OAUTH_CLIENT_SECRET = (Notion OAuth Client Secret)
APP_SECRET_KEY             = (개인 키 암호화용 임의의 긴 비밀 문자열)
NOTION_OAUTH_REDIRECT_URI  = https://<도메인>/api/auth/callback
```

### 3. Vercel 배포

```bash
npx vercel --prod
```

<br />

## 운영 메모

- 각 API는 개인용 사용 시 무료 크레딧으로 충분
- 인스타 구조 변경으로 스크래핑 실패 시 Apify 액터 업데이트 확인
