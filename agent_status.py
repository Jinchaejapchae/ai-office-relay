"""비서의 접속 상태, 한도, 모델 사용량."""

import time
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

import db
from auth import agent_visible_room, enforce_agent_source, rate_limit, require_agent_identity
from common import DEFAULT_ROOM, normalize_room, now_iso
from conversation import new_item
from schemas import AgentStatusIn, AgentUsageIn
from storage import _ensure_state

router = APIRouter()


def agent_status_for(room: Optional[str]) -> dict:
    """방의 비서 상태 {source: {status, reset_at, updated_at}}."""
    if room is None:
        return {}
    _ensure_state(db.store.state)
    return dict(db.store.state["agent_status"].get(normalize_room(room)) or {})


# 비서가 마지막으로 signal/pending을 확인한 시각. 자주 바뀌므로 메모리에만 둔다
# (재시작하면 비서가 다시 확인할 때 채워진다). 방 None은 모든 방을 보는 키다.
PRESENCE_IDLE_SECONDS = 360   # 5분 주기로 확인하는 비서까지 포함
PRESENCE_BUSY_SECONDS = 900   # 일감을 받아 가면 답할 때까지 다시 확인하지 않는다
_agent_presence: dict[tuple[Optional[str], str], float] = {}


def note_agent_presence(room: Optional[str], source: str, has_work: bool) -> None:
    window = PRESENCE_BUSY_SECONDS if has_work else PRESENCE_IDLE_SECONDS
    _agent_presence[(room, source)] = time.monotonic() + window


def online_agents(room: str) -> list[str]:
    """지금 이 방의 지시를 받아 갈 수 있는 비서들."""
    now = time.monotonic()
    return sorted({source for (seen_room, source), until in list(_agent_presence.items())
                   if until > now and seen_room in (None, normalize_room(room))})


def feed_agent_status(room: str) -> dict:
    """화면용 비서 상태. 한도 소진 보고가 먼저고, 나머지는 실제 접속 여부를 따른다.

    대화 기록으로 판단하면 답이 아직 없는 새 세션에서 모두 미연결로 보인다.
    """
    online = online_agents(room)
    # 예전에 보고한 ok는 지금 접속해 있을 때만 믿는다
    status = {source: entry for source, entry in agent_status_for(room).items()
              if entry.get("status") != "ok" or source in online}
    for source in online:
        if (status.get(source) or {}).get("status") not in ("ok", "quota_exceeded"):
            status[source] = {"status": "ok", "reset_at": None, "updated_at": None}
    return status


def _usage_iso(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


USAGE_STALE_SECONDS = 36 * 3600


def feed_agent_usage(room: str) -> dict:
    """화면용 모델 사용량. 하루 반 넘게 보고가 없던 것은 빼고, 초기화 시각이 지난 한도는 0%로 보인다."""
    _ensure_state(db.store.state)
    now = datetime.now(timezone.utc)
    out = {}
    for source, entry in (db.store.state["agent_usage"].get(normalize_room(room)) or {}).items():
        try:
            updated = datetime.fromisoformat(entry.get("updated_at") or "")
        except ValueError:
            continue
        if (now - updated).total_seconds() > USAGE_STALE_SECONDS:
            continue
        limits = []
        for lim in entry.get("limits") or []:
            reset = lim.get("resets_at")
            if reset:
                try:
                    passed = datetime.fromisoformat(reset) <= now
                except ValueError:
                    continue
                if passed:
                    # 초기화 시각이 지나면 빼지 않고 다 남은 것으로 보여 준다(다음 답에서 새 값이 온다).
                    lim = {**lim, "used_percent": 0.0, "resets_at": None}
            limits.append(lim)
        out[source] = {**entry, "limits": limits}
    return out


def set_agent_status(room: str, source: str, status: str,
                     reset_at: Optional[str] = None) -> dict:
    """비서 상태 기록. 한도 소진으로 새로 바뀌면 방에 고정 문구로 한 번 안내한다.

    store.lock 안에서 호출할 것. 초기화 시각을 모르면 추측하지 않는다.
    """
    _ensure_state(db.store.state)
    room = normalize_room(room)
    room_status = db.store.state["agent_status"].setdefault(room, {})
    prev = room_status.get(source) or {}
    entry = {"status": status, "reset_at": reset_at,
             "updated_at": now_iso()}
    room_status[source] = entry
    if status == "quota_exceeded" and (
            prev.get("status") != "quota_exceeded"
            or prev.get("reset_at") != reset_at):
        if reset_at:
            text = (f"사용량 한도가 가득 찼습니다. "
                    f"다음 초기화는 {reset_at}입니다.")
        else:
            text = ("사용량 한도가 가득 찼습니다. "
                    "초기화 시각은 확인되지 않았습니다.")
        db.store.state["items"].append(new_item(
            message="", source=source, kind="quota_notice", status="done",
            acked=True, reply=text, replied_at=now_iso(), room=room,
            participants=[source]))
    return entry


@router.post("/api/chat/agent-usage", dependencies=[Depends(rate_limit)])
def chat_agent_usage(body: AgentUsageIn,
                     ident: dict = Depends(require_agent_identity)):
    """비서가 자기 모델 사용량(오늘·이달 횟수와 토큰, CLI가 알려 준 한도)을 보고한다.

    모델 메뉴 옆에 보이는 숫자다. 보고한 방(비서 키의 방)에서만 보인다.
    """
    source = enforce_agent_source(ident, body.source)
    room = agent_visible_room(ident["room"], source) or DEFAULT_ROOM
    entry = {
        "today": body.today.model_dump(),
        "this_month": body.this_month.model_dump(),
        "limits": [{"window": lim.window, "used_percent": round(lim.used_percent, 1),
                    "resets_at": _usage_iso(lim.resets_at)} for lim in body.limits],
        "limits_at": _usage_iso(body.limits_at),
        "updated_at": now_iso(),
    }
    if body.via:
        entry["via"] = body.via
    with db.store.lock:
        _ensure_state(db.store.state)
        db.store.state["agent_usage"].setdefault(normalize_room(room), {})[source] = entry
        db.store.save()
    return {"ok": True, "room": room, "source": source}


@router.post("/api/chat/agent-status", dependencies=[Depends(rate_limit)])
def chat_agent_status(body: AgentStatusIn,
                      ident: dict = Depends(require_agent_identity)):
    """비서가 자기 상태(특히 한도 소진)를 보고한다.

    status=quota_exceeded, reset_at=ISO-8601(모르면 생략). 한도 소진으로
    새로 바뀌면 방에 고정 문구 안내가 한 번 게시되고, 대시보드 피드의
    agent_status에 노출된다.
    """
    source = enforce_agent_source(ident, body.source)
    reset_at = None
    if body.reset_at:
        try:
            parsed = datetime.fromisoformat(
                body.reset_at.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=422,
                                detail="reset_at은 ISO-8601 형식이어야 합니다")
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        reset_at = parsed.astimezone(timezone.utc).isoformat()
    visible_room = agent_visible_room(ident["room"], source)
    room = visible_room or DEFAULT_ROOM
    if body.status == "offline":
        _agent_presence.pop((visible_room, source), None)
    elif body.status == "ok":
        note_agent_presence(visible_room, source, False)
    with db.store.lock:
        entry = set_agent_status(room, source, body.status, reset_at)
        db.store.save()
    return {"ok": True, "room": room, "source": source, **entry}
