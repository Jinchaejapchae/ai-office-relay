"""AI 비서실 릴레이 서버.

대표님(web)과 비서 11명(muse, pickle, rok, click, butjjang, bird, gemini, claude, gpt, nabdori, antigravity)이 한 방에서 대화하는 중계 서버.
회의 방식은 자유 토론(free, 기본)과 순서제(round)를 지원한다.
자유 토론: 지시가 선택된 비서 전원에게 전달되고, 각 비서는 답하거나
패스할 수 있다. 지목(@졸리 등) 우선 전달, 연속 발언 차단, 합의·상한 종료.

- 에이전트 API(signal/pending/reply/claim/agent-feed/agent-message/conclusion): X-API-Key 헤더 인증 (RELAY_SHARED_KEY)
  conclusion은 회의 결론 카드(결정된 것/보류된 것/담당자/승인 필요 여부) 기록용.
  pending 응답에는 최근 대화 맥락(context, 최근 20개)이 함께 실린다.
  agent-message는 pending 없이 비서가 먼저 발언할 때 쓴다(대표님 초대 인사 등).
- 대시보드 API(send/feed/ack/extend/end/clear/summarize): Google 로그인 후 발급된 세션 토큰 인증
- 첨부 파일(upload/attachment): 사진 10MB·영상 50MB·일반 파일 20MB 상한.
  원본은 Neon Postgres attachments 테이블(bytea)에 영구 저장하고,
  대표님 세션·비서 API 키·첨부별 서명 토큰 중 하나로만 서빙한다.
  Render 디스크에는 저장하지 않는다(재배포 시 유실).
- 상태 저장: DATABASE_URL 있으면 Neon Postgres(영구), 없으면 JSON 파일 폴백
- 비밀값은 전부 환경변수. 코드·채팅에 평문 금지.

기능마다 파일이 따로 있고, 여기서는 앱을 만들어 각 파일의 주소를 붙인다.
"""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

import a2a
import accounts
import agendas
import agent_status
import agents_api
import app_release
import chat_api
import db
import feed
import files_api
import guide_downloads
import html_artifacts
import push
import rooms
import sessions
import skills
from cloud import cloud_responder
from common import env


# API 문서(/docs, /openapi.json)는 공개 서버에서 전체 API 지도를 보여 주므로 기본으로 끈다.
_api_docs = env("ENABLE_API_DOCS").lower() in ("1", "true", "yes")
app = FastAPI(title="AI 비서실 릴레이",
              docs_url="/docs" if _api_docs else None,
              redoc_url="/redoc" if _api_docs else None,
              openapi_url="/openapi.json" if _api_docs else None)

class SafeGZipMiddleware:
    """Compress JSON payloads >= 500B while bypassing SSE streaming (/api/chat/events)."""

    def __init__(self, app, minimum_size: int = 500) -> None:
        self.app = app
        self._gzip = GZipMiddleware(app, minimum_size=minimum_size)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("path") == "/api/chat/events":
            await self.app(scope, receive, send)
            return
        await self._gzip(scope, receive, send)


app.add_middleware(SafeGZipMiddleware, minimum_size=500)

_origins = [o.strip() for o in env("ALLOWED_ORIGINS").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["http://localhost:8000"],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key", "If-None-Match"],
    expose_headers=["ETag"],
)


APP_VERSION = "2026.12.16-mention-call-sessions"


@app.get("/healthz")
def healthz():
    return {
        "ok": True,
        "storage": db.store.backend,
        "version": APP_VERSION,
        "cloud_agents": cloud_responder.enabled_agents(),
        "cloud_model": cloud_responder.last_model,
        "cloud_last_error": cloud_responder.last_error,
    }


for module in (
    html_artifacts, agent_status, accounts, rooms, sessions, skills,
    push, app_release, agents_api, chat_api, feed, files_api,
    agendas, guide_downloads, a2a,
):
    app.include_router(module.router)
