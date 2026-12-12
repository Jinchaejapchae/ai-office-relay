"""AI 비서실 릴레이 서버.

대표님(web)과 비서 3명(muse, pickle, rok)이 한 방에서 대화하고,
비서들이 돌아가며 자동 회의를 하는 구조의 중계 서버.

- 에이전트 API(signal/pending/reply): X-API-Key 헤더 인증 (RELAY_SHARED_KEY)
- 대시보드 API(send/feed/ack/extend): Google 로그인 후 발급된 세션 토큰 인증
- 비밀값은 전부 환경변수. 코드·채팅에 평문 금지.
"""

import base64
import hashlib
import hmac
import json
import os
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

AGENTS = ("muse", "pickle", "rok")
MAX_TURNS = 30
MAX_ITEMS = 200
SESSION_TTL_SECONDS = 24 * 60 * 60


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def allowed_emails() -> set[str]:
    return {e.strip().lower() for e in env("ALLOWED_EMAILS").split(",") if e.strip()}


def session_secret() -> bytes:
    secret = env("SESSION_SECRET") or env("RELAY_SHARED_KEY")
    return secret.encode()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------- 상태 저장

class Store:
    """JSON 파일 원자적 저장. pending 항목은 절대 지우지 않는다."""

    def __init__(self, path: str):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.state = {"items": [], "meetings": {}}
        if self.path.exists():
            try:
                self.state = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.state = {"items": [], "meetings": {}}

    def save(self) -> None:
        items = self.state["items"]
        if len(items) > MAX_ITEMS:
            # 오래된 done+acked부터 정리, pending은 보존
            removable = [i for i in items if i["status"] == "done" and i.get("acked")]
            excess = len(items) - MAX_ITEMS
            drop_ids = {i["id"] for i in removable[:excess]}
            self.state["items"] = [i for i in items if i["id"] not in drop_ids]
        tmp = self.path.with_suffix(".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)


store = Store(env("STATE_PATH", "/tmp/ai-office-state.json"))

# ---------------------------------------------------------------- 요청 제한

_rate: dict[str, deque] = defaultdict(deque)
_rate_lock = threading.Lock()


def rate_limit(request: Request) -> None:
    limit = int(env("RATE_LIMIT_PER_MIN", "120"))
    key = f"{request.client.host if request.client else '?'}:{request.url.path}"
    now = time.time()
    with _rate_lock:
        bucket = _rate[key]
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        if len(bucket) >= limit:
            retry_after = max(1, int(bucket[0] + 60 - now))
            raise HTTPException(
                status_code=429,
                detail="요청 제한 초과",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


# ---------------------------------------------------------------- 인증

def require_api_key(x_api_key: str = Header(default="")) -> None:
    expected = env("RELAY_SHARED_KEY")
    if not expected or not hmac.compare_digest(x_api_key, expected):
        raise HTTPException(status_code=401, detail="API 키 인증 실패")


def make_session_token(email: str) -> str:
    payload = {"email": email, "exp": int(time.time()) + SESSION_TTL_SECONDS}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(session_secret(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def require_session(authorization: str = Header(default="")) -> str:
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="로그인이 필요합니다")
    token = authorization.removeprefix("Bearer ").strip()
    try:
        body, sig = token.rsplit(".", 1)
    except ValueError:
        raise HTTPException(status_code=401, detail="세션 토큰 형식 오류")
    expected = hmac.new(session_secret(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(status_code=401, detail="세션 토큰 검증 실패")
    try:
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="세션 토큰 해석 실패")
    if payload.get("exp", 0) < time.time():
        raise HTTPException(status_code=401, detail="세션 만료")
    if payload.get("email", "").lower() not in allowed_emails():
        raise HTTPException(status_code=403, detail="허용되지 않은 계정")
    return payload["email"]


async def verify_google_token(id_token: str) -> dict:
    """Google tokeninfo 엔드포인트로 ID 토큰 검증. 테스트에서 monkeypatch 대상."""
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            "https://oauth2.googleapis.com/tokeninfo", params={"id_token": id_token}
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Google 토큰 검증 실패")
    return resp.json()


# ---------------------------------------------------------------- 스키마

class GoogleAuthIn(BaseModel):
    id_token: str


class SendIn(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    participants: list[Literal["muse", "pickle", "rok"]] = Field(
        default=["muse", "pickle", "rok"], min_length=1
    )
    meeting_turns: int = Field(default=8, ge=1, le=MAX_TURNS)
    target: Optional[Literal["muse", "pickle", "rok"]] = None


class ReplyIn(BaseModel):
    id: str
    reply: str = Field(min_length=1, max_length=16000)
    consensus: bool = False


class ExtendIn(BaseModel):
    meeting_id: str
    add_turns: int = Field(default=4, ge=1, le=MAX_TURNS)


class AckIn(BaseModel):
    ids: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------- 앱

app = FastAPI(title="AI 비서실 릴레이")

_origins = [o.strip() for o in env("ALLOWED_ORIGINS").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["http://localhost:8000"],
    allow_methods=["GET", "POST"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)


def new_item(**kwargs) -> dict:
    item = {
        "id": uuid.uuid4().hex,
        "message": "",
        "source": "web",
        "status": "done",
        "reply": None,
        "created_at": now_iso(),
        "replied_at": None,
        "acked": False,
        "meeting_id": None,
        "topic": None,
        "turn_index": None,
        "meeting_turns": None,
        "participants": [],
        "target": None,
    }
    item.update(kwargs)
    return item


def queue_turn(meeting: dict, turn_index: int, message: str) -> dict:
    participants = meeting["participants"]
    assignee = participants[(turn_index - 1) % len(participants)]
    item = new_item(
        message=message,
        source=assignee,
        status="pending",
        meeting_id=meeting["meeting_id"],
        topic=meeting["topic"],
        turn_index=turn_index,
        meeting_turns=meeting["meeting_turns"],
        participants=participants,
        target=meeting.get("target"),
    )
    store.state["items"].append(item)
    return item


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.post("/api/auth/google", dependencies=[Depends(rate_limit)])
async def auth_google(body: GoogleAuthIn):
    info = await verify_google_token(body.id_token)
    if info.get("aud") != env("GOOGLE_CLIENT_ID"):
        raise HTTPException(status_code=401, detail="클라이언트 ID 불일치")
    email = (info.get("email") or "").lower()
    if info.get("email_verified") not in (True, "true"):
        raise HTTPException(status_code=401, detail="이메일 미인증 계정")
    if email not in allowed_emails():
        raise HTTPException(status_code=403, detail="허용되지 않은 계정")
    return {"session_token": make_session_token(email), "email": email}


@app.post("/api/chat/send", dependencies=[Depends(rate_limit)])
def chat_send(body: SendIn, email: str = Depends(require_session)):
    participants = list(dict.fromkeys(body.participants))  # 중복 제거, 순서 유지
    if body.target:
        participants = [body.target]
    meeting_id = uuid.uuid4().hex
    meeting = {
        "meeting_id": meeting_id,
        "topic": body.message,
        "participants": participants,
        "meeting_turns": body.meeting_turns,
        "target": body.target,
        "ended": False,
        "consensus": False,
    }
    with store.lock:
        store.state["meetings"][meeting_id] = meeting
        # 대표님 원문 (피드 표시용)
        store.state["items"].append(
            new_item(
                message=body.message,
                source="web",
                status="done",
                acked=True,
                meeting_id=meeting_id,
                topic=body.message,
                meeting_turns=body.meeting_turns,
                participants=participants,
                target=body.target,
            )
        )
        if body.meeting_turns > 1:
            prompt = (
                f"[자동 회의 1/{body.meeting_turns}] 주제: {body.message}\n"
                f"참가자: {', '.join(participants)}. 첫 의견을 내주세요. "
                "합의에 도달했다고 판단하면 reply와 함께 consensus=true를 보내세요."
            )
        else:
            prompt = body.message
        first = queue_turn(meeting, 1, prompt)
        store.save()
    return {"meeting_id": meeting_id, "first_turn_id": first["id"], "assignee": first["source"]}


@app.get("/api/chat/signal", dependencies=[Depends(rate_limit), Depends(require_api_key)])
def chat_signal(source: Literal["muse", "pickle", "rok"]):
    count = sum(
        1
        for i in store.state["items"]
        if i["source"] == source and i["status"] == "pending"
    )
    return {"has_pending": count > 0, "count": count}


@app.get("/api/chat/pending", dependencies=[Depends(rate_limit), Depends(require_api_key)])
def chat_pending(source: Literal["muse", "pickle", "rok"]):
    return {
        "items": [
            i
            for i in store.state["items"]
            if i["source"] == source and i["status"] == "pending"
        ]
    }


@app.post("/api/chat/reply", dependencies=[Depends(rate_limit), Depends(require_api_key)])
def chat_reply(body: ReplyIn):
    with store.lock:
        item = next((i for i in store.state["items"] if i["id"] == body.id), None)
        if item is None:
            raise HTTPException(status_code=404, detail="항목을 찾을 수 없음")
        if item["status"] == "done":
            # 중복 reply: 다음 턴을 다시 만들지 않는다 (멱등)
            return {"ok": True, "duplicate": True, "next_turn_id": None}

        item["status"] = "done"
        item["reply"] = body.reply
        item["replied_at"] = now_iso()

        meeting = store.state["meetings"].get(item["meeting_id"] or "")
        next_item = None
        if meeting and not meeting["ended"]:
            turn_index = item["turn_index"] or 1
            if body.consensus:
                meeting["ended"] = True
                meeting["consensus"] = True
            elif turn_index >= meeting["meeting_turns"]:
                meeting["ended"] = True
            else:
                # 같은 회의에 pending이 이미 있으면 추가 생성 금지
                has_pending = any(
                    i["meeting_id"] == meeting["meeting_id"] and i["status"] == "pending"
                    for i in store.state["items"]
                )
                if not has_pending:
                    next_index = turn_index + 1
                    prompt = (
                        f"[자동 회의 {next_index}/{meeting['meeting_turns']}] "
                        f"주제: {meeting['topic']}\n"
                        f"직전 의견({item['source']}): {body.reply}\n"
                        "흐름을 이어서 보완·반박·결론을 내주세요. "
                        "합의에 도달하면 consensus=true를 보내세요."
                    )
                    next_item = queue_turn(meeting, next_index, prompt)
        store.save()
    return {
        "ok": True,
        "duplicate": False,
        "next_turn_id": next_item["id"] if next_item else None,
        "next_assignee": next_item["source"] if next_item else None,
        "meeting_ended": bool(meeting and meeting["ended"]),
    }


@app.post("/api/chat/extend", dependencies=[Depends(rate_limit)])
def chat_extend(body: ExtendIn, email: str = Depends(require_session)):
    with store.lock:
        meeting = store.state["meetings"].get(body.meeting_id)
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        new_total = meeting["meeting_turns"] + body.add_turns
        if new_total > MAX_TURNS:
            raise HTTPException(
                status_code=422, detail=f"회의 턴은 최대 {MAX_TURNS}턴까지입니다"
            )
        meeting["meeting_turns"] = new_total
        for i in store.state["items"]:
            if i["meeting_id"] == body.meeting_id:
                i["meeting_turns"] = new_total

        revived = None
        if meeting["ended"] and not meeting["consensus"]:
            done_turns = [
                i
                for i in store.state["items"]
                if i["meeting_id"] == body.meeting_id and i["turn_index"]
            ]
            last = max(done_turns, key=lambda i: i["turn_index"], default=None)
            if last and last["turn_index"] < new_total:
                meeting["ended"] = False
                next_index = last["turn_index"] + 1
                prompt = (
                    f"[자동 회의 {next_index}/{new_total}] 주제: {meeting['topic']}\n"
                    f"직전 의견({last['source']}): {last['reply']}\n"
                    "대표님이 회의를 연장했습니다. 결론을 향해 이어가 주세요."
                )
                revived = queue_turn(meeting, next_index, prompt)
        store.save()
    return {
        "ok": True,
        "meeting_turns": new_total,
        "revived_turn_id": revived["id"] if revived else None,
    }


@app.get("/api/chat/feed", dependencies=[Depends(rate_limit)])
def chat_feed(email: str = Depends(require_session)):
    meetings = store.state["meetings"]
    active = [
        {
            "meeting_id": m["meeting_id"],
            "topic": m["topic"],
            "participants": m["participants"],
            "meeting_turns": m["meeting_turns"],
            "ended": m["ended"],
            "consensus": m["consensus"],
        }
        for m in meetings.values()
        if not m["ended"]
    ]
    return {"items": store.state["items"], "active_meetings": active}


@app.post("/api/chat/ack", dependencies=[Depends(rate_limit)])
def chat_ack(body: AckIn, email: str = Depends(require_session)):
    ids = set(body.ids)
    with store.lock:
        for i in store.state["items"]:
            if i["id"] in ids:
                i["acked"] = True
        store.save()
    return {"ok": True}
