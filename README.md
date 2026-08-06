# 🐷 ReelFork

> 인스타그램 릴스에서 **공유** 버튼 하나로 크루 공동 맛집 지도에 자동 저장되는 iOS 단축어 서비스

인스타에서 본 맛집 릴스를 공유하다가 정작 어디였는지 기억 못 하는 경험에서 비롯된 프로젝트. 릴스를 보다가 공유 버튼을 누르면 Notion 맛집 DB에 식당 이름, 주소, 카테고리까지 자동으로 정리된다.

<br />

## 동작 방식

```
iOS 단축어 (공유 시트)
    ↓ Instagram URL 전달
Apify (인스타 스크래핑)
    ↓ 게시물 본문 + 썸네일
Gemini (식당명 / 카테고리 / 추천 메뉴 추출)
    ↓ 검색 쿼리 생성
Naver 지역 검색 API (도로명 주소 + 좌표)
    ↓ 주소 정보
Notion API (DB에 페이지 생성)
```

저장 항목: 식당 이름, 주소, 카테고리, 인스타 원본 링크, 네이버/카카오맵 링크, 등록자, 추천 메뉴, 썸네일 커버

| 단축어 설치 안내 페이지 | 맛집 통계 대시보드 |
|:---:|:---:|
| ![home](docs/home.png) | ![stats](docs/stats.png) |

**저장 결과 — Notion DB**

![notion](docs/notion.png)

**지도 뷰**

![map](docs/map.png)

<br />

## 셋업

### 사용한 외부 서비스

- iPhone / iOS 단축어 앱
- Apify (무료 플랜)
- Google Gemini API
- Naver 지역 검색 API
- Notion
- Vercel (Serverless 배포)

### 1. 필요한 API 키

| 서비스 | 발급 경로 | 용도 |
|---|---|---|
| Gemini | [Google AI Studio](https://aistudio.google.com/app/apikey) | 본문에서 식당 정보 추출 (무료) |
| Notion | [notion.so/my-integrations](https://www.notion.so/my-integrations) | DB 저장 |
| Apify | [apify.com](https://apify.com) | 인스타 게시물 스크래핑 |
| Naver | [developers.naver.com](https://developers.naver.com) | 주소 검색 (지역 검색 API) |

### 2. Notion DB 구성

DB 속성 구성 및 Integration 연결 방법은 [NOTION_SETUP.md](./NOTION_SETUP.md)에 정리해뒀다.

### 3. 환경 변수

`.env.example` 기준. Vercel 배포 시엔 **Settings → Environment Variables** 에 등록.

```
NOTION_API_KEY      = secret_xxx...
NOTION_DB_ID        = (DB 페이지 URL에서 추출한 32자리 ID)
GEMINI_API_KEY      = AIzaSy...
APIFY_API_TOKEN     = apify_api_...
NAVER_CLIENT_ID     = (네이버 개발자센터 앱 Client ID)
NAVER_CLIENT_SECRET = (네이버 개발자센터 앱 Client Secret)
```

### 4. Vercel 배포

```bash
npx vercel --prod
```

### 5. iOS 단축어

단축어 iCloud 링크: https://www.icloud.com/shortcuts/ff533f5ea8a14de7a4741dcae0fe8fb1

설치 흐름:
1. 위 링크 또는 서비스 페이지(`/`)의 QR 코드로 단축어 추가
2. 설치 시 Vercel 배포 URL과 닉네임 입력
3. 인스타 릴스 → **공유 → 🐷 ReelFork** 탭하면 저장됨

팀원 배포는 서비스 페이지 URL을 공유하면 됨.

<br />

## 프로젝트 구조

```
├── api/
│   └── save.py        # 메인 API 핸들러 (Vercel Serverless Function)
├── index.html         # 단축어 설치 안내 페이지
├── stats.html         # 맛집 통계 대시보드
├── vercel.json        # Vercel 라우팅 설정
├── requirements.txt   # Python 패키지
└── .env.example       # 환경 변수 템플릿
```

<br />

## API

### `POST /api/save`

인스타 릴스 URL을 받아 파이프라인 실행 후 Notion에 저장.

**Request**
```json
{
  "url": "https://www.instagram.com/reel/xxxxx/",
  "nickname": "홍길동"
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

저장된 맛집 현황 집계.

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

<br />

## 기술 스택

- **Runtime**: Python 3.11 / Vercel Serverless
- **스크래핑**: [Apify](https://apify.com) — `apify~instagram-scraper` 액터
- **AI 추출**: Google Gemini (JSON 모드, 구조화된 응답)
- **주소 검색**: Naver 지역 검색 API + `pyproj` 좌표 변환
- **저장소**: Notion API

<br />

## 운영 메모

- 각 API는 개인용 사용 시 무료 크레딧으로 충분
- 인스타 구조 변경으로 스크래핑 실패 시 Apify 액터 업데이트 확인
