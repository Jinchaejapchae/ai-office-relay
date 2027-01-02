"""다른 에이전트가 표준 방식(Agent2Agent)으로 말을 거는 곳.

규격: https://github.com/a2aproject/A2A
"""

import re
import time
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Request

import db
from auth import key_identity, rate_limit
from common import (
    AGENTS, DEFAULT_ROOM, DEFAULT_SESSION_ID, DEFAULT_TURNS, find_mentions, item_room,
    item_session_id, normalize_room, normalize_session_id, now_iso,
)
from conversation import (
    free_prompt, mark_changed, new_item, queue_free, queue_mentioned,
)
from sessions import touch_session
from storage import _ensure_state

router = APIRouter()


A2A_PROTOCOL_VERSION = "0.2.5"
A2A_MAX_TEXT = 8000  # /api/chat/send와 같은 상한


def _a2a_agent_card(base_url: str) -> dict:
    """Build a public, zero-secret A2A Agent Card for this AI Office Relay."""
    clean_base = (base_url or "").rstrip("/")
    skills = [
        {
            "id": "office-free-discussion",
            "name": "Multi-Agent Free Discussion",
            "description": "Coordinate Muse, Claude, Gemini, and Antigravity in a shared AI Office room.",
            "tags": ["multi-agent", "coordination", "discussion"],
            "examples": ["주제를 정리하고 각 비서 의견을 모아줘"],
        },
        {
            "id": "grounded-doc-extract",
            "name": "LangExtract Grounded Document Extraction",
            "description": "Extract structured facts from attached documents with verified source quotes and line numbers.",
            "tags": ["extraction", "grounding", "documents"],
            "examples": ["첨부 계약서에서 핵심 조항과 금액을 원문 근거 추출해줘"],
        },
        {
            "id": "visualization-html",
            "name": "Interactive HTML Visualization",
            "description": "Generate self-contained interactive HTML/SVG/Canvas visual reports and dashboards.",
            "tags": ["visualization", "html", "report"],
            "examples": ["비교 분석 결과를 인터랙티브 대시보드로 그려줘"],
        },
    ]
    return {
        "name": "AI Office Multi-Agent Relay",
        "description": "Multi-assistant collaboration hub supporting Muse, Claude, Gemini, and Antigravity over A2A JSON-RPC 2.0.",
        "url": f"{clean_base}/a2a" if clean_base else "/a2a",
        "version": "1.0.0",
        "protocolVersion": A2A_PROTOCOL_VERSION,
        "provider": {
            "organization": "AI Office",
            "url": clean_base or "https://github.com/Jinchaejapchae/ai-office",
        },
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "stateTransitionHistory": False,
        },
        "securitySchemes": {
            "apiKeyHeader": {
                "type": "apiKey",
                "in": "header",
                "name": "X-API-Key",
            }
        },
        "security": [{"apiKeyHeader": []}],
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain", "text/markdown", "text/html"],
        "skills": skills,
    }


def _a2a_jsonrpc_ok(req_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _a2a_jsonrpc_error(req_id, code: int, message: str, data=None) -> dict:
    err: dict = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _a2a_extract_text(message_obj: dict) -> str:
    if not isinstance(message_obj, dict):
        return ""
    parts = message_obj.get("parts")
    if not isinstance(parts, list):
        return str(message_obj.get("text") or "").strip()
    texts: list[str] = []
    for p in parts:
        if not isinstance(p, dict):
            continue
        kind = str(p.get("kind") or p.get("type") or "").lower()
        if kind == "text" or ("text" in p and kind == ""):
            t = str(p.get("text") or "").strip()
            if t:
                texts.append(t)
    return "\n".join(texts).strip()


def _a2a_build_task(meeting: dict, items: list[dict]) -> dict:
    meeting_id = meeting["meeting_id"]
    session_id = item_session_id(meeting)
    child_items = [
        i for i in items
        if i.get("meeting_id") == meeting_id and i.get("source") != "web"
    ]
    user_items = [
        i for i in items
        if i.get("meeting_id") == meeting_id and i.get("source") == "web"
    ]

    artifacts: list[dict] = []
    has_pending = False
    has_working = False
    all_canceled = bool(child_items)
    for it in child_items:
        st = it.get("status")
        if st == "pending":
            has_pending = True
            all_canceled = False
            if it.get("claimed_by"):
                has_working = True
        elif st == "done":
            if not it.get("cancelled"):
                all_canceled = False
            reply_txt = str(it.get("reply") or "").strip()
            if reply_txt and not it.get("passed"):
                artifacts.append({
                    "artifactId": it["id"],
                    "name": f"{it.get('source', 'agent')}-reply",
                    "parts": [{"kind": "text", "text": reply_txt}],
                    "metadata": {
                        "source": it.get("source"),
                        "replied_at": it.get("replied_at"),
                    },
                })
        else:
            all_canceled = False

    if all_canceled and not artifacts:
        state = "canceled"
    elif artifacts and not has_pending:
        state = "completed"
    elif has_working or (artifacts and has_pending):
        state = "working"
    elif has_pending:
        state = "submitted"
    elif meeting.get("ended"):
        state = "completed"
    else:
        state = "submitted"

    history: list[dict] = []
    for u in user_items[-5:]:
        history.append({
            "role": "user",
            "messageId": u["id"],
            "parts": [{"kind": "text", "text": str(u.get("message") or "")}],
        })
    for art in artifacts[-10:]:
        history.append({
            "role": "agent",
            "messageId": art["artifactId"],
            "parts": art["parts"],
            "metadata": art["metadata"],
        })

    return {
        "id": meeting_id,
        "contextId": session_id,
        "kind": "task",
        "status": {
            "state": state,
            "timestamp": now_iso(),
        },
        "artifacts": artifacts,
        "history": history,
        "metadata": {
            "room": item_room(meeting),
            "participants": list(meeting.get("participants") or []),
            "mode": meeting.get("mode", "free"),
        },
    }


@router.get("/.well-known/agent-card.json", dependencies=[Depends(rate_limit)])
@router.get("/.well-known/agent.json", dependencies=[Depends(rate_limit)])
def a2a_agent_card(request: Request):
    """Public A2A discovery Agent Card (no secrets or private room names)."""
    return _a2a_agent_card(str(request.base_url))


@router.post("/a2a", dependencies=[Depends(rate_limit)])
async def a2a_jsonrpc(request: Request, x_api_key: str = Header(default="")):
    """A2A JSON-RPC 2.0 endpoint secured by X-API-Key with room isolation."""
    ident = key_identity(x_api_key)
    if ident is None:
        raise HTTPException(status_code=401, detail="API 키 인증 실패")

    try:
        body = await request.json()
    except Exception:
        return _a2a_jsonrpc_error(None, -32700, "Parse error: invalid JSON")

    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
        return _a2a_jsonrpc_error(body.get("id") if isinstance(body, dict) else None, -32600, "Invalid JSON-RPC 2.0 request")

    req_id = body.get("id")
    method = body["method"].strip()
    params = body.get("params") if isinstance(body.get("params"), dict) else {}
    locked_room = ident["room"]
    # message/send는 '사용자 지시'로 기록된다. 비서 키로 허용하면 비서가 사용자 승인을 대신할 수 있다.
    if ident["role"] == "agent" and method in ("message/send", "tasks/send", "tasks/cancel"):
        return _a2a_jsonrpc_error(req_id, -32003, "Forbidden: agent keys cannot act as the room owner")

    if method in ("agent/getCard", "agent/authenticatedExtendedCard"):
        return _a2a_jsonrpc_ok(req_id, _a2a_agent_card(str(request.base_url)))

    if method in ("message/send", "tasks/send"):
        msg_obj = params.get("message") if isinstance(params.get("message"), dict) else {}
        text = _a2a_extract_text(msg_obj)
        if not text:
            return _a2a_jsonrpc_error(req_id, -32602, "Invalid params: message.parts text is required")
        if len(text) > A2A_MAX_TEXT:
            return _a2a_jsonrpc_error(req_id, -32602, f"Invalid params: text is longer than {A2A_MAX_TEXT} characters")

        meta = params.get("metadata") if isinstance(params.get("metadata"), dict) else {}
        req_room = str(meta.get("room") or "").strip() or None
        if locked_room is not None:
            if req_room and normalize_room(req_room) != locked_room:
                return _a2a_jsonrpc_error(req_id, -32003, "Forbidden: cross-room access denied")
            eff_room = locked_room
        else:
            eff_room = normalize_room(req_room) if req_room else DEFAULT_ROOM

        req_target = str(meta.get("target") or "").strip().lower() or None
        if req_target and req_target not in AGENTS:
            return _a2a_jsonrpc_error(req_id, -32602, f"Invalid params: unknown target agent '{req_target}'")

        raw_ctx = str(msg_obj.get("contextId") or params.get("sessionId") or "").strip() or None
        session_id = normalize_session_id(raw_ctx) if raw_ctx else DEFAULT_SESSION_ID

        with db.store.lock:
            _ensure_state(db.store.state)
            participants = [req_target] if req_target else list(AGENTS)
            mentioned = [req_target] if req_target else [a for a in find_mentions(text) if a in participants]
            meeting_id = str(params.get("id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", meeting_id) or meeting_id in db.store.state["meetings"]:
                meeting_id = uuid.uuid4().hex
            meeting = {
                "meeting_id": meeting_id,
                "topic": text,
                "participants": participants,
                "mode": "free",
                "meeting_turns": DEFAULT_TURNS["free"],
                "target": req_target,
                "ended": False,
                "consensus": False,
                "speech_count": 0,
                "last_speaker": None,
                "passes": [],
                "claim_queue": [],
                "mentioned": mentioned,
                "last_activity": time.time(),
                "conclusion_id": None,
                "agenda_id": None,
                "agenda_title": None,
                "room": eff_room,
                "session_id": session_id,
                "mention_only": bool(req_target),
                "delegation_cycles": 0,
                "seq": db.store.state["next_seq"],
            }
            touch_session(eff_room, session_id, first_message=text)
            db.store.state["meetings"][meeting_id] = meeting
            db.store.state["items"].append(
                new_item(
                    message=text,
                    source="web",
                    status="done",
                    acked=True,
                    mode="free",
                    mentioned=mentioned,
                    meeting_id=meeting_id,
                    topic=text,
                    meeting_turns=meeting["meeting_turns"],
                    participants=participants,
                    target=req_target,
                    room=eff_room,
                    session_id=session_id,
                    sender_name="A2A Client",
                )
            )
            if req_target:
                queue_mentioned(meeting, [req_target], f"A2A 요청: {text}")
            else:
                queue_free(meeting, free_prompt(meeting, f"A2A 요청: {text}"), mentioned)
            db.store.save()
            task = _a2a_build_task(meeting, db.store.state["items"])
        return _a2a_jsonrpc_ok(req_id, task)

    if method == "tasks/get":
        task_id = str(params.get("id") or "").strip()
        if not task_id:
            return _a2a_jsonrpc_error(req_id, -32602, "Invalid params: id is required")
        with db.store.lock:
            _ensure_state(db.store.state)
            meeting = db.store.state["meetings"].get(task_id)
            if meeting is None:
                return _a2a_jsonrpc_error(req_id, -32001, "Task not found")
            if locked_room is not None and item_room(meeting) != locked_room:
                return _a2a_jsonrpc_error(req_id, -32003, "Forbidden: cross-room task access denied")
            task = _a2a_build_task(meeting, db.store.state["items"])
        return _a2a_jsonrpc_ok(req_id, task)

    if method == "tasks/cancel":
        task_id = str(params.get("id") or "").strip()
        if not task_id:
            return _a2a_jsonrpc_error(req_id, -32602, "Invalid params: id is required")
        with db.store.lock:
            _ensure_state(db.store.state)
            meeting = db.store.state["meetings"].get(task_id)
            if meeting is None:
                return _a2a_jsonrpc_error(req_id, -32001, "Task not found")
            if locked_room is not None and item_room(meeting) != locked_room:
                return _a2a_jsonrpc_error(req_id, -32003, "Forbidden: cross-room task cancel denied")
            for item in db.store.state["items"]:
                if item.get("meeting_id") == task_id and item.get("status") == "pending":
                    item["status"] = "done"
                    item["passed"] = True
                    item["cancelled"] = True
                    item["replied_at"] = now_iso()
                    mark_changed(item)
            meeting["ended"] = True
            meeting["claim_queue"] = []
            db.store.save()
            task = _a2a_build_task(meeting, db.store.state["items"])
        return _a2a_jsonrpc_ok(req_id, task)

    return _a2a_jsonrpc_error(req_id, -32601, f"Method not found: {method}")
