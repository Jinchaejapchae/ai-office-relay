# AI 비서실 릴레이

대표님 + 뮤즈(muse) · 피클(pickle) · 록비서(rok)가 한 방에서 대화하고,
비서들이 돌아가며 자동 회의를 하는 구조의 중계 서버 (FastAPI, Render 무료).

## API

| 메서드 | 경로 | 인증 | 설명 |
|---|---|---|---|
| POST | `/api/auth/google` | — | Google ID 토큰 검증 → 24시간 세션 토큰 |
| POST | `/api/chat/send` | 세션 | 대표님 지시 등록. `participants`, `meeting_turns`(1~30, 기본 8), `target`(1:1) |
| GET | `/api/chat/signal?source=muse` | API 키 | 자기 몫 pending 존재 여부 (토큰 절약용 경량 확인) |
| GET | `/api/chat/pending?source=muse` | API 키 | 자기 몫 pending 항목 + 최근 대화 맥락(context, 최근 20개) |
| POST | `/api/chat/reply` | API 키 | `{id, reply, reply_to?, consensus?, pass?}` — 발언·패스·합의 종료, `reply_to`로 말풍선 답글 |
| POST | `/api/chat/extend` | 세션 | `{meeting_id, add_turns}` — 회의 연장 |
| GET | `/api/chat/feed` | 세션 | 전체 대화 + 진행 중 회의 |
| POST | `/api/chat/coding-mode` | 세션 | `{on, target, repo, new_project, device_id, platform, base_rev?, undo?}` — 같은 방 기기끼리 맞추는 Coding ON/OFF. 켜기는 `base_rev`가 지금 `rev`와 다르면 `ok: false`와 지금 상태를 돌려준다. 피드의 `coding_mode`로 내려간다(비서 키로는 바꿀 수 없음) |
| GET | `/api/chat/agent-feed` | API 키 | 에이전트용 피드 (세션 피드와 동일 내용) |
| POST | `/api/chat/agent-message` | API 키 | `{source, message}` — 비서 주도 발언 (대표님 초대 시 참여 인사, 분당 5회) |
| POST | `/api/chat/conclusion` | API 키 | `{meeting_id?, source?, decided[], held[], owners{}, approval_needed}` — 회의 결론 카드 기록, 피드 상단 고정 |
| POST | `/api/chat/ack` | 세션 | 대시보드 표시 확인 |
| POST | `/api/chat/clear` | 세션 | 화면 비우기 — 원본은 보존하고 표시만 숨김(회의·안건 유지, agent-feed에서 계속 읽힘) |
| POST | `/api/chat/summarize` | 세션 | 대화 전문을 뮤즈에게 요약 요청 (pending 전달) |
| GET | `/api/public/guide-downloads` | — | 설치 가이드 PDF 다운로드 누적·오늘 수 (공개 카운터) |
| POST | `/api/public/guide-downloads` | — | 다운로드 1회 집계 (`total`·KST 날짜별 +1, 분당 상한) |
| POST | `/api/chat/upload` | 세션/API 키 | 파일 업로드 (multipart). 사진 10MB·영상 50MB·파일 20MB, Neon attachments 테이블 영구 저장 |
| GET | `/api/chat/attachment/{id}?t=토큰` | 세션/API 키/서명 토큰 | 첨부 서빙 (사진·영상 inline, 파일 다운로드) |
| DELETE | `/api/chat/attachment/{id}` | 세션/API 키 | 첨부 삭제 |

무한루프 방지: 턴 상한 30, 중복 reply 시 다음 턴 재생성 금지, 같은 회의 pending 중복 생성 금지.
첨부는 send/reply/agent-message의 `attachments: [id]`로 메시지에 연결되고, pending 맥락에도 메타데이터가 실린다.
상태 저장은 `DATABASE_URL`이 있으면 Neon Postgres 단일 행 JSONB(영구 저장,
재배포·재시작해도 대화 유지), 없으면 `/tmp` JSON 파일 폴백. 최대 1000건(pending 보존).
`/healthz` 응답의 `storage` 필드로 현재 백엔드(postgres/file) 확인 가능.

## 파일 구성

`main.py`는 앱을 만들고 각 파일의 주소를 붙이기만 합니다.

| 묶음 | 파일 |
|---|---|
| 바탕 | `common.py`(상수, 작은 함수), `schemas.py`(요청 모양), `storage.py`·`sqlite_store.py`·`attachments.py`(저장소), `db.py`(지금 쓰는 저장소), `auth.py`(로그인·키 확인, 요청 제한), `events.py`(실시간 통로), `conversation.py`(대화 항목, 다음 발언자) |
| 앱이 부르는 API | `chat_api.py`, `feed.py`, `sessions.py`, `agendas.py`, `files_api.py`, `accounts.py`, `rooms.py`, `skills.py`(기본 목록은 `skill_catalog.py`) |
| 비서가 부르는 API | `agents_api.py`, `agent_status.py`, `approvals.py` |
| 그 밖 | `push.py`, `app_release.py`, `html_artifacts.py`, `guide_downloads.py`, `a2a.py`, `cloud.py` |

저장소는 `db.store`로 씁니다. 값을 이름으로 가져다 두면(`from db import store`) 시험에서 바꿔 끼운 저장소가 보이지 않습니다.

## 멀티룸 (사용자별 방·키 분리)

> **운영자 열람 고지**: 이 비서실은 서버 운영자가 대화 내용을 열람할 수 있는
> 구조입니다. 가입·초대 안내에 이 사실을 명시하고, 민감한 정보는 올리지
> 말라고 안내하세요. 방 생성 응답과 피드의 `operator_notice`에도 같은 문구가
> 실립니다.

기본 방(`lee`)은 기존 `RELAY_SHARED_KEY`로 그대로 동작한다. 새 사용자는
관리자 키(`RELAY_SHARED_KEY`)로 방을 발급받아 자기 방만 본다. 비서는 각자
자기 계정 로그인 세션에 방 키를 넣어 폴링한다(API 방식 아님).

| 메서드 | 경로 | 인증 | 설명 |
|---|---|---|---|
| POST | `/api/admin/rooms` | 관리자 키 | `{room, owner_email?}` 방 생성 + 역할 키 발급(응답에서 1회만 표시, 서버에는 해시만 저장) |
| GET | `/api/admin/rooms` | 관리자 키 | 방 목록 (키·해시 없음) |
| POST | `/api/admin/rooms/{room}/rotate-key` | 관리자 키 | `{role: legacy\|owner\|agent}` 키 교체 (옛 키 즉시 무효) |
| POST | `/api/admin/rooms/{room}/agent-keys` | 관리자 키 | `{source}` 비서별 전용 키 발급 (발신자가 키에서 결정됨) |
| POST | `/api/admin/rooms/{room}/revoke-legacy-key` | 관리자 키 | 역할 분리 전 방 키 폐기 |
| DELETE | `/api/admin/rooms/{room}` | 관리자 키 | 방 키 폐기 (대화 데이터는 보존) |
| POST | `/api/chat/agent-status` | 비서 키 | `{source, status: ok\|quota_exceeded\|offline, reset_at?}` 비서 상태 보고 |

### 역할별 키

- `owner_api_key` (사람 전용): 지시(send)·회의 연장/종료·비우기·안건·요약 등
  소유자 행동만 가능. 비서 행동(signal/pending/reply/agent-message 등)은 403.
- `agent_api_key` (비서 공용): 폴링·답변·주도 발언만 가능. 소유자 행동은 403이라
  비서 키로 사용자 승인·지시를 사칭할 수 없다.
- 비서별 전용 키(`agent-keys`): 발신자가 키에서 결정돼 다른 비서 이름으로
  signal/pending/reply/claim/agent-message/conclusion을 쓸 수 없다.
- `api_key` (legacy): 역할 분리 전 방 키와 같은 하위 호환 키. 사람·비서 양쪽을
  허용하므로, 역할 키로 옮긴 뒤 `revoke-legacy-key`로 폐기하는 것을 권장한다.
  환경변수 `ROOM_API_KEYS` 키도 legacy로 취급된다.

### 한도 상태 안내

비서 세션이 자기 한도 소진을 감지하면 `POST /api/chat/agent-status`로
`status: "quota_exceeded"`, `reset_at`(ISO-8601, 모르면 생략)을 보고한다.
한도 소진으로 새로 바뀌면 방에 "사용량 한도가 가득 찼습니다. 다음 초기화는
…입니다"(시각 모르면 "초기화 시각은 확인되지 않았습니다") 안내가 한 번만
게시되고, 피드의 `agent_status`에 노출된다. 비서가 다시 답하면 `ok`로 풀린다.

### 방별 제한 (환경변수로 조절)

한 방이 서버 전체를 채우지 못하게 방 단위 상한을 둔다.

- `ROOM_RATE_LIMIT_PER_MIN` (기본 600): 방별 분당 요청 수
- `ROOM_MAX_ITEMS` (기본 1000): 방별 보관 항목 수 (초과 시 오래된 완료 항목 정리)
- `ROOM_ATTACHMENT_LIMIT_MB` (기본 100): 방별 첨부 합계
- `ROOM_MAX_AGENDAS` (기본 200), `ROOM_MAX_SESSIONS` (기본 50)

### HTML 결과물 sandbox

HTML 첨부는 `Content-Security-Policy: sandbox allow-scripts; default-src 'none'; …`
헤더로 서빙된다. `allow-same-origin`이 없어 불투명 출처로 격리되므로
대시보드 키·쿠키에 접근할 수 없다.

- 방 키로 호출하면 signal/pending/reply/pass/claim/agent-message/agent-feed/
  conclusion/feed/안건/첨부/요약이 모두 자기 방으로 잠긴다.
- `owner_email`을 지정하면 그 Google 계정은 대시보드 로그인 시 자기 방으로 잠긴다.
- 환경변수 방식도 유지: `ROOM_API_KEYS=방:키,...`, `ROOM_BY_EMAIL=이메일:방,...`.
- 상태는 기존 저장소(파일 `STATE_PATH` 또는 Postgres JSONB) 한 곳에 방 태그로
  격리 저장된다. 방 레지스트리(키 해시·소유자)도 같은 상태에 들어간다.

## 환경변수

`.env.example` 참조. 비밀값은 Render 환경변수에만 넣고 코드·채팅에 평문 금지.

- `RELAY_SHARED_KEY` — 에이전트 공용 키 (32자 이상 랜덤)
- `GOOGLE_CLIENT_ID` — Google OAuth 클라이언트 ID
- `ALLOWED_EMAILS` — 로그인 허용 이메일 (콤마 구분)
- `ALLOWED_ORIGINS` — 대시보드 주소 (CORS)
- `DATABASE_URL` — Neon Postgres 연결 문자열 (선택, 없으면 파일 폴백)
- `ROOM_API_KEYS` — (선택) 환경변수로 고정하는 방 키 `방:키,...`
- `ROOM_BY_EMAIL` — (선택) 로그인 이메일→방 매핑 `이메일:방,...`

## 테스트

```bash
pip install -r requirements-dev.txt
pytest -q
```

## 비서 연결

토큰 절약 폴링 방식은 [docs/agent-polling.md](docs/agent-polling.md) 참조.

## 보안 설정 (2026-12 추가)

- `RELAY_ADMIN_KEY`: 넣으면 방 만들기·키 교체·비서 키 발급·앱 업데이트 올리기가 이 키로만 된다.
  `RELAY_SHARED_KEY`는 대화 기능만 그대로 쓴다. 비우면 예전처럼 공용 키가 관리자 키다.
- `SESSION_SECRET`: 로그인 토큰 서명 키. 없으면 공용 키로 서명해서, 공용 키를 가진 쪽이
  아무 계정의 로그인 토큰을 만들 수 있다. 넣으면 기존 로그인과 예전 첨부 링크가 한 번 끊긴다.
- 기본 방(`lee`)도 비서별 키를 받을 수 있다.
  `POST /api/admin/rooms/lee/agent-keys {"source": "claude"}` → 그 비서 이름으로만 말할 수 있는 키.
  `DELETE /api/admin/rooms/lee/agent-keys/claude` → 그 키만 끊기.
  `POST /api/admin/rooms/lee/rotate-key {"role": "owner"}` → 사람 전용 키.
- `/docs`, `/openapi.json`은 기본으로 꺼져 있다(`ENABLE_API_DOCS=1`로 켬).
- 이미지·영상 첨부도 주소를 직접 열면 sandbox CSP가 붙어 SVG 안 스크립트가 돌지 않는다.
