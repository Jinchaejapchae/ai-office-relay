"""앱이 받는 대화 목록과 실시간 알림(SSE)."""

import asyncio
import json
import secrets
from typing import Optional

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

import db
from accounts import (
    _email_local_id, owner_display_name, record_room_google_id, room_custom_nickname,
    room_default_owner_name, room_owner_email,
)
from agent_status import feed_agent_status, feed_agent_usage, online_agents
from approvals import feed_approvals
from auth import (
    rate_limit, require_agent_key, require_session_or_api_key, room_for_identity,
    session_revoked,
)
from common import (
    DEFAULT_ROOM, item_room, item_session_id, normalize_room, normalize_session_id, now_iso,
)
from conversation import cleared_floor, is_visible, visible_agendas
from events import event_hub
from html_artifacts import compact_item_for_feed
from rooms import OPERATOR_NOTICE, room_local_exec_policy
from sessions import count_archived_sessions, feed_active_session, visible_sessions
from storage import _ensure_state

router = APIRouter()


# store.version은 켤 때마다 1부터 센다. 재시작 전과 번호가 겹쳐 앱이 옛 피드를 새것으로 알지 않게 ETag에 붙인다.
_BOOT_ID = secrets.token_hex(4)


@router.get("/api/chat/events")
async def chat_events(request: Request, email: str = Depends(require_session_or_api_key)):
    """Server-Sent Events 실시간 푸시 스트림 (상태 변경 즉시 <100ms 통지)."""
    loop = asyncio.get_running_loop()
    q = event_hub.subscribe(loop)

    async def stream():
        try:
            yield f"event: ready\ndata: {json.dumps({'ok': True, 'at': now_iso()})}\n\n"
            while True:
                if await request.is_disconnected() or session_revoked(request.headers.get("authorization", "")):
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield f"event: update\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            event_hub.unsubscribe(loop, q)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


def feed_payload(
    agent: bool = False,
    room: Optional[str] = None,
    session_id: Optional[str] = None,
    *,
    limit: Optional[int] = None,
    before_seq: Optional[int] = None,
    after_seq: Optional[int] = None,
    compact_html: bool = False,
    include_archived: bool = False,
    identity_email: Optional[str] = None,
) -> dict:
    _ensure_state(db.store.state)
    target_room = normalize_room(room) if room is not None else None
    target_session = (
        normalize_session_id(session_id)
        if session_id is not None and session_id.strip().lower() != "all"
        else None
    )
    # 안건 대화는 화면 비우기와 무관하게 보존·복원된다(안건별 분리 표시).
    # 일반 대화(agenda_id 없음)만 비우기 기준선을 따른다.
    all_items = db.store.state["items"]
    room_items = (all_items if target_room is None
                  else [i for i in all_items if item_room(i) == target_room])
    vis_items = [i for i in room_items if is_visible(i)]
    if agent:
        shown_items = room_items
    else:
        vis_ids = {i["id"] for i in vis_items}
        shown_items = [i for i in room_items if i["id"] in vis_ids or i.get("agenda_id")]
    if target_session is not None:
        shown_items = [i for i in shown_items if item_session_id(i) == target_session]
    meetings = (
        {k: v for k, v in db.store.state["meetings"].items() if item_room(v) == target_room}
        if target_room is not None else db.store.state["meetings"]
    )
    if target_session is not None:
        meetings = {k: v for k, v in meetings.items() if item_session_id(v) == target_session}
    active = [
        {
            "meeting_id": m["meeting_id"],
            "topic": m["topic"],
            "participants": m["participants"],
            "mode": m.get("mode", "free"),
            "meeting_turns": m["meeting_turns"],
            "speech_count": m.get("speech_count", 0),
            "claim_queue": m.get("claim_queue", []),
            "mentioned": m.get("mentioned", []),
            "waiting_for_claim": (
                m.get("mode") == "free" and not m.get("claim_queue")
                and not m.get("mentioned")
            ),
            "ended": m["ended"],
            "consensus": m["consensus"],
            "agenda_id": m.get("agenda_id"),
            "agenda_title": m.get("agenda_title"),
        }
        for m in meetings.values()
        if not m["ended"]
    ]
    for entry in active:
        m = meetings[entry["meeting_id"]]
        entry["conclusion_missing"] = not m.get("conclusion_id")
    conclusions = [i for i in shown_items
                   if i.get("kind") == "conclusion" and i.get("conclusion")]
    latest_conclusion = None
    if conclusions:
        last = conclusions[-1]
        latest_conclusion = {
            "id": last["id"],
            "meeting_id": last["meeting_id"],
            "source": last["source"],
            "created_at": last["created_at"],
            **last["conclusion"],
        }
    ended = [
        {
            "meeting_id": m["meeting_id"],
            "topic": m["topic"],
            "participants": m["participants"],
            "mode": m.get("mode", "free"),
            "consensus": m["consensus"],
            "conclusion_missing": not m.get("conclusion_id"),
            "agenda_id": m.get("agenda_id"),
            "agenda_title": m.get("agenda_title"),
        }
        for m in meetings.values() if m["ended"] and (
            agent or m.get("seq", 0) >= db.store.state.get("cleared_before_seq", 0))
    ]
    total_session_items = len(shown_items)
    has_more = False
    is_delta = False
    eff_limit = max(1, min(int(limit), 500)) if limit is not None else None

    if after_seq is not None:
        is_delta = True
        a_seq = int(after_seq)
        page_items = [
            i for i in shown_items
            if int(i.get("seq") or 0) > a_seq
            or int(i.get("display_seq") or 0) > a_seq
            or i.get("status") == "pending"
        ]
    elif before_seq is not None:
        b_seq = int(before_seq)
        older = [i for i in shown_items if int(i.get("seq") or 0) < b_seq]
        take = eff_limit or 50
        has_more = len(older) > take
        page_items = older[-take:]
    elif eff_limit is not None:
        has_more = len(shown_items) > eff_limit
        page_items = shown_items[-eff_limit:]
    else:
        page_items = shown_items

    if compact_html:
        page_items = [compact_item_for_feed(i) for i in page_items]

    oldest_seq = min((int(i.get("seq") or 0) for i in page_items), default=None)
    newest_seq = max(
        (max(int(i.get("seq") or 0), int(i.get("display_seq") or 0)) for i in shown_items),
        default=(int(db.store.state.get("next_seq", 1)) - 1),
    )

    eff_room = target_room or DEFAULT_ROOM
    sessions = visible_sessions(eff_room, precomputed_visible=vis_items, include_archived=include_archived)
    return {"items": page_items, "active_meetings": active,
            "latest_conclusion": latest_conclusion,
            "ended_meetings": ended[-5:],
            "agendas": visible_agendas(target_room),
            "cleared_at": db.store.state.get("cleared_at"),
            "cleared_before_seq": cleared_floor(target_room, target_session),
            "hidden_count": len(room_items) - len(vis_items),
            "total_items": len(room_items),
            "total_session_items": total_session_items,
            "has_more": has_more,
            "oldest_seq": oldest_seq,
            "newest_seq": newest_seq,
            "delta": is_delta,
            "agent_status": feed_agent_status(eff_room),
            "agent_usage": feed_agent_usage(eff_room),
            "approvals": feed_approvals(shown_items),
            "operator_notice": OPERATOR_NOTICE,
            "room": eff_room,
            "owner_name": owner_display_name(eff_room, email=identity_email),
            "owner_nickname": room_custom_nickname(eff_room),
            "owner_default_name": room_default_owner_name(eff_room, email=identity_email),
            "local_exec": room_local_exec_policy(eff_room),
            "session_id": target_session,
            "sessions": sessions,
            "active_session": feed_active_session(eff_room, sessions),
            # 이 칸이 아예 없으면 앱은 이 기능을 모르는 예전 릴레이로 보고 기기 안에만 저장한다
            "coding_mode": db.store.state["coding_mode"].get(eff_room) or {"on": False, "rev": 0},
            "archived_sessions_count": count_archived_sessions(eff_room),
            "deleted_artifacts": list((db.store.state.get("deleted_artifacts") or {}).get(eff_room, []))}


@router.get("/api/chat/feed", dependencies=[Depends(rate_limit)])
def chat_feed(
    room: Optional[str] = None,
    session_id: Optional[str] = None,
    limit: Optional[int] = None,
    before_seq: Optional[int] = None,
    after_seq: Optional[int] = None,
    compact_html: bool = False,
    include_archived: bool = False,
    if_none_match: Optional[str] = Header(default=None),
    email: str = Depends(require_session_or_api_key),
):
    effective = room_for_identity(email, room)
    if "@" in str(email or "") and not str(email).startswith("api_key:"):
        cur_nick = (db.store.state.get("room_nicknames") or {}).get(effective)
        gid = _email_local_id(room_owner_email(effective, email))
        if gid and (not isinstance(cur_nick, dict) or cur_nick.get("google_id") != gid):
            record_room_google_id(effective, email)
    norm_sid = (
        normalize_session_id(session_id)
        if session_id is not None and session_id.strip().lower() != "all"
        else "all"
    )
    ver = getattr(db.store, "version", 0)
    # 접속한 비서가 바뀌거나 커서·옵션이 다르면 대화가 그대로여도 새로 내려준다
    etag = (
        f'W/"{effective}:{norm_sid}:{_BOOT_ID}-{ver}:{"+".join(online_agents(effective))}:'
        f'{limit or ""}:{before_seq or ""}:{after_seq or ""}:'
        f'{int(compact_html)}:{int(include_archived)}"'
    )
    if if_none_match and if_none_match.strip() == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    payload = feed_payload(
        room=effective,
        session_id=session_id,
        limit=limit,
        before_seq=before_seq,
        after_seq=after_seq,
        compact_html=compact_html,
        include_archived=include_archived,
        identity_email=email,
    )
    return JSONResponse(content=payload, headers={"ETag": etag, "Cache-Control": "no-cache"})


@router.get("/api/chat/agent-feed", dependencies=[Depends(rate_limit)])
def chat_agent_feed(locked_room: Optional[str] = Depends(require_agent_key)):
    """에이전트용 피드. 화면에서 숨긴 원본까지 포함한다(아카이브용)."""
    room_guard = locked_room if isinstance(locked_room, str) else None
    return feed_payload(agent=True, room=room_guard)
