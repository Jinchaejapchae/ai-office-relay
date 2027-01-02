"""대화 세션 목록과, 기기끼리 맞추는 값(보던 세션, Coding ON/OFF)."""

import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import db
from auth import rate_limit, require_owner_identity, require_session_or_api_key, room_for_identity
from common import (
    DEFAULT_SESSION_ID, DEFAULT_SESSION_TITLE, env_int, item_room, item_session_id,
    normalize_room, normalize_session_id, now_iso,
)
from conversation import visible_items
from schemas import (
    CodingModeIn, SessionActivateIn, SessionCreateIn, SessionDeleteIn, SessionRenameIn,
)
from storage import _ensure_state

router = APIRouter()


def ensure_room_sessions(room: str) -> list[dict]:
    _ensure_state(db.store.state)
    r = normalize_room(room)
    by_room = db.store.state.setdefault("sessions_by_room", {})
    sessions = by_room.get(r)
    if not isinstance(sessions, list):
        sessions = []
        by_room[r] = sessions
    if not any(sess.get("id") == DEFAULT_SESSION_ID for sess in sessions):
        ts = now_iso()
        sessions.insert(0, {
            "id": DEFAULT_SESSION_ID,
            "title": DEFAULT_SESSION_TITLE,
            "created_at": ts,
            "updated_at": ts,
            "hidden": False,
        })
    return sessions


def _is_session_auto_archived(sess: dict, now_dt: datetime, archive_days: int) -> bool:
    sid = normalize_session_id(sess.get("id"))
    if sid == DEFAULT_SESSION_ID:
        return False
    if sess.get("archived") is True:
        return True
    if sess.get("archived") is False:
        return False
    if archive_days <= 0:
        return False
    raw_ts = sess.get("updated_at") or sess.get("created_at") or ""
    if not raw_ts:
        return False
    try:
        dt = datetime.fromisoformat(str(raw_ts).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (now_dt - dt) > timedelta(days=archive_days)
    except ValueError:
        return False


def count_archived_sessions(room: str) -> int:
    r = normalize_room(room)
    sessions = ensure_room_sessions(r)
    archive_days = env_int("SESSION_ARCHIVE_DAYS", 30)
    now_dt = datetime.now(timezone.utc)
    return sum(
        1 for sess in sessions
        if not sess.get("hidden") and _is_session_auto_archived(sess, now_dt, archive_days)
    )


def visible_sessions(
    room: str,
    precomputed_visible: Optional[list[dict]] = None,
    *,
    include_archived: bool = False,
) -> list[dict]:
    r = normalize_room(room)
    sessions = ensure_room_sessions(r)
    archive_days = env_int("SESSION_ARCHIVE_DAYS", 30)
    now_dt = datetime.now(timezone.utc)
    # 모든 세션이 숨겨졌거나 보관됐으면 기본 회의실을 빈 상태로 복구
    if not any(not sess.get("hidden") and not _is_session_auto_archived(sess, now_dt, archive_days)
               for sess in sessions):
        ts = now_iso()
        default_sess = next((sess for sess in sessions if sess.get("id") == DEFAULT_SESSION_ID), None)
        if default_sess is not None:
            default_sess["hidden"] = False
            default_sess["title"] = DEFAULT_SESSION_TITLE
            default_sess["updated_at"] = ts
        else:
            sessions.insert(0, {
                "id": DEFAULT_SESSION_ID,
                "title": DEFAULT_SESSION_TITLE,
                "created_at": ts,
                "updated_at": ts,
                "hidden": False,
            })
    counts: dict[str, int] = defaultdict(int)
    source_items = precomputed_visible if precomputed_visible is not None else visible_items()
    for i in source_items:
        if item_room(i) == r and not i.get("passed"):
            counts[item_session_id(i)] += 1
    out = []
    for sess in sessions:
        if sess.get("hidden"):
            continue
        archived = _is_session_auto_archived(sess, now_dt, archive_days)
        if archived and not include_archived:
            continue
        sid = normalize_session_id(sess.get("id"))
        out.append({
            "id": sid,
            "title": sess.get("title") or (DEFAULT_SESSION_TITLE if sid == DEFAULT_SESSION_ID else "새 세션"),
            "created_at": sess.get("created_at") or now_iso(),
            "updated_at": sess.get("updated_at") or sess.get("created_at") or now_iso(),
            "message_count": counts.get(sid, 0),
            "archived": archived,
        })
    # Keep default first, others sorted by updated_at descending
    default_list = [x for x in out if x["id"] == DEFAULT_SESSION_ID]
    others = sorted([x for x in out if x["id"] != DEFAULT_SESSION_ID], key=lambda x: x["updated_at"], reverse=True)
    return default_list + others


def touch_session(room: str, session_id: str, first_message: Optional[str] = None) -> dict:
    r = normalize_room(room)
    sid = normalize_session_id(session_id)
    sessions = ensure_room_sessions(r)
    target = next((sess for sess in sessions if sess.get("id") == sid), None)
    ts = now_iso()
    if target is None:
        title = DEFAULT_SESSION_TITLE if sid == DEFAULT_SESSION_ID else "새 세션"
        target = {"id": sid, "title": title, "created_at": ts, "updated_at": ts, "hidden": False}
        sessions.append(target)
    target["hidden"] = False
    if target.get("archived"):
        target["archived"] = False
    target["updated_at"] = ts
    if first_message and sid != DEFAULT_SESSION_ID and target.get("title") in ("새 세션", "새 대화", ""):
        clean = " ".join(first_message.split())
        if clean:
            target["title"] = clean[:28] + ("…" if len(clean) > 28 else "")
    return target


class SessionArchiveIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    archived: bool = True
    room: Optional[str] = Field(default=None, max_length=32)


@router.post("/api/chat/sessions/archive", dependencies=[Depends(rate_limit)])
def chat_archive_session(body: SessionArchiveIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    effective = room_for_identity(email, body.room)
    sid = normalize_session_id(body.id)
    if sid == DEFAULT_SESSION_ID and body.archived:
        raise HTTPException(status_code=400, detail="기본 회의실은 보관할 수 없습니다")
    with db.store.lock:
        sessions = ensure_room_sessions(effective)
        target = next((x for x in sessions if normalize_session_id(x.get("id")) == sid and not x.get("hidden")), None)
        if target is None:
            raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다")
        target["archived"] = bool(body.archived)
        target["updated_at"] = now_iso()
        db.store.save()
        out = visible_sessions(effective, include_archived=False)
        arch_cnt = count_archived_sessions(effective)
    return {
        "ok": True,
        "room": effective,
        "id": sid,
        "archived": bool(body.archived),
        "sessions": out,
        "archived_sessions_count": arch_cnt,
    }


@router.get("/api/chat/sessions", dependencies=[Depends(rate_limit)])
def chat_list_sessions(room: Optional[str] = None, email: str = Depends(require_session_or_api_key)):
    effective = room_for_identity(email, room)
    with db.store.lock:
        sessions = visible_sessions(effective)
    return {"room": effective, "sessions": sessions}


@router.post("/api/chat/sessions", dependencies=[Depends(rate_limit)])
def chat_create_session(body: SessionCreateIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    effective = room_for_identity(email, body.room)
    title = (body.title or "").strip() or "새 세션"
    sid = "s_" + uuid.uuid4().hex[:8]
    with db.store.lock:
        sessions = ensure_room_sessions(effective)
        if sum(1 for x in sessions if not x.get("hidden")) >= env_int(
                "ROOM_MAX_SESSIONS", 50):
            raise HTTPException(status_code=413,
                                detail="이 방의 세션 상한에 도달했습니다")
        ts = now_iso()
        sess = {"id": sid, "title": title[:80], "created_at": ts, "updated_at": ts, "hidden": False}
        sessions.append(sess)
        db.store.save()
        out = visible_sessions(effective)
    return {"ok": True, "room": effective, "session": sess, "sessions": out}


def feed_active_session(room: str, sessions: list[dict]) -> Optional[dict]:
    """이 방에서 마지막으로 연 세션. 지워졌거나 목록에 없으면 None."""
    entry = db.store.state["active_session"].get(room)
    if not isinstance(entry, dict) or not any(s["id"] == entry.get("session_id") for s in sessions):
        return None
    return dict(entry)


@router.post("/api/chat/sessions/activate", dependencies=[Depends(rate_limit)])
def chat_activate_session(body: SessionActivateIn, email: str = Depends(require_session_or_api_key)):
    """사용자가 한 기기에서 세션을 열었다고 알린다. 다른 기기는 피드의 active_session을 보고 이동을 권한다."""
    require_owner_identity(email)
    effective = room_for_identity(email, body.room)
    with db.store.lock:
        _ensure_state(db.store.state)
        if not any(s["id"] == body.id for s in visible_sessions(effective, include_archived=True)):
            raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다")
        entry = {"session_id": body.id, "device_id": body.device_id,
                 "platform": body.platform, "at": now_iso()}
        db.store.state["active_session"][effective] = entry
        db.store.save()
    return {"ok": True, "room": effective, "active_session": entry}


@router.post("/api/chat/coding-mode", dependencies=[Depends(rate_limit)])
def chat_coding_mode(body: CodingModeIn, email: str = Depends(require_session_or_api_key)):
    """Coding ON/OFF와 담당·저장소를 방마다 하나 기억해 같은 방을 쓰는 기기끼리 맞춘다.

    켜면 앞으로 보내는 글이 작업 지시가 되므로 비서 키로는 바꿀 수 없다. 작업 실행 권한(local_exec)과는 별개다.
    켜기는 base_rev가 지금 상태일 때만 받는다. 늦게 도착한 옛 켜기가 그 뒤의 끄기를 덮지 않게 한다.
    끄기는 늘 받는다. 다만 자기 켜기를 되돌리는 끄기(undo)는 그사이 다른 기기가 정한 것을 덮지 않는다.
    """
    require_owner_identity(email)
    effective = room_for_identity(email)
    with db.store.lock:
        _ensure_state(db.store.state)
        prev = db.store.state["coding_mode"].get(effective) or {"on": False, "rev": 0}
        moved = body.base_rev is not None and body.base_rev != prev["rev"]
        if moved and (body.on or (body.undo and prev.get("device_id") != body.device_id)):
            return {"ok": False, "room": effective, "coding_mode": prev}
        entry = {**body.model_dump(exclude={"base_rev", "undo"}), "at": now_iso(),
                 # 늦게 도착한 옛 피드를 앱이 가려내는 번호. 백업에서 되돌려도 다시 작아지지 않게 시각을 쓴다.
                 "rev": max(prev["rev"] + 1, int(time.time() * 1000))}
        db.store.state["coding_mode"][effective] = entry
        db.store.save()
    return {"ok": True, "room": effective, "coding_mode": entry}


@router.post("/api/chat/sessions/rename", dependencies=[Depends(rate_limit)])
def chat_rename_session(body: SessionRenameIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    effective = room_for_identity(email, body.room)
    raw_key = body.id.strip()
    title = body.title.strip()[:80]
    if not title:
        raise HTTPException(status_code=422, detail="세션 이름이 비어 있습니다")
    with db.store.lock:
        sessions = ensure_room_sessions(effective)
        target = next((s for s in sessions if s.get("id") == raw_key and not s.get("hidden")), None)
        if target is None:
            target = next((s for s in sessions if (s.get("title") or "").strip() == raw_key and not s.get("hidden")), None)
        if target is None:
            raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다")
        target["title"] = title
        target["updated_at"] = now_iso()
        db.store.save()
        out = visible_sessions(effective)
    return {"ok": True, "room": effective, "session": target, "sessions": out}


@router.post("/api/chat/sessions/delete", dependencies=[Depends(rate_limit)])
def chat_delete_session(body: SessionDeleteIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    effective = room_for_identity(email, body.room)
    raw_key = body.id.strip()
    with db.store.lock:
        sessions = ensure_room_sessions(effective)
        target = next((s for s in sessions if s.get("id") == raw_key and not s.get("hidden")), None)
        if target is None:
            target = next((s for s in sessions if (s.get("title") or "").strip() == raw_key and not s.get("hidden")), None)
        if target is None:
            raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다")
        actual_sid = normalize_session_id(target.get("id"))
        target["hidden"] = True
        target["updated_at"] = now_iso()
        db.store.state.setdefault("cleared_by_session", {})[f"{effective}:{actual_sid}"] = db.store.state["next_seq"]
        sid = actual_sid
        reset_only = not any(not s.get("hidden") for s in sessions)
        out = visible_sessions(effective)
        db.store.save()
    next_sid = out[0]["id"] if out else DEFAULT_SESSION_ID
    return {
        "ok": True,
        "room": effective,
        "deleted_id": sid,
        "reset_only": reset_only,
        "next_session_id": next_sid,
        "sessions": out,
    }
