"""안건 추가, 상태 바꾸기, 지우기."""

import uuid

from fastapi import APIRouter, Depends, HTTPException

import db
from auth import (
    identity_locked_room, rate_limit, require_owner_identity, require_session_or_api_key,
    room_for_identity,
)
from common import env_int, item_room, now_iso
from conversation import find_agenda, set_agenda_status, visible_agendas
from schemas import AgendaDeleteIn, AgendaIn, AgendaStatusIn
from storage import _ensure_state

router = APIRouter()


@router.post("/api/chat/agenda", dependencies=[Depends(rate_limit)])
def chat_agenda_add(body: AgendaIn,
                    who: str = Depends(require_session_or_api_key)):
    require_owner_identity(who)
    title = body.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="안건 제목이 비어 있습니다")
    eff_room = room_for_identity(who, body.room)
    with db.store.lock:
        _ensure_state(db.store.state)
        room_agendas = [a for a in db.store.state["agendas"]
                        if item_room(a) == eff_room and not a.get("hidden")]
        if len(room_agendas) >= env_int("ROOM_MAX_AGENDAS", 200):
            raise HTTPException(status_code=413,
                                detail="이 방의 안건 상한에 도달했습니다")
        agenda = {
            "id": uuid.uuid4().hex,
            "title": title,
            "status": "waiting",
            "meeting_id": None,
            "created_at": now_iso(),
            "updated_at": now_iso(),
            "created_by": who,
            "invitees": list(dict.fromkeys(body.invitees)),
            "hidden": False,
            "hidden_at": None,
            "room": eff_room,
        }
        db.store.state["agendas"].append(agenda)
        db.store.save()
    return {"ok": True, "agenda": agenda, "agendas": visible_agendas(eff_room)}


@router.post("/api/chat/agenda/status", dependencies=[Depends(rate_limit)])
def chat_agenda_status(body: AgendaStatusIn,
                       who: str = Depends(require_session_or_api_key)):
    require_owner_identity(who)
    with db.store.lock:
        agenda = find_agenda(body.id)
        if agenda is None:
            raise HTTPException(status_code=404, detail="안건을 찾을 수 없음")
        locked = identity_locked_room(who)
        if locked is not None and item_room(agenda) != locked:
            raise HTTPException(status_code=403, detail="다른 방의 안건입니다")
        set_agenda_status(agenda, body.status)
        db.store.save()
    return {"ok": True, "agenda": agenda,
            "agendas": visible_agendas(item_room(agenda))}


@router.post("/api/chat/agenda/delete", dependencies=[Depends(rate_limit)])
def chat_agenda_delete(body: AgendaDeleteIn,
                       who: str = Depends(require_session_or_api_key)):
    require_owner_identity(who)
    """안건을 목록에서만 지운다(soft delete).

    안건 레코드와 그 대화 메시지는 서버에 그대로 보존하고,
    hidden 플래그로 목록 표시에서만 숨긴다.
    """
    with db.store.lock:
        agenda = find_agenda(body.id)
        if agenda is None:
            raise HTTPException(status_code=404, detail="안건을 찾을 수 없음")
        locked = identity_locked_room(who)
        if locked is not None and item_room(agenda) != locked:
            raise HTTPException(status_code=403, detail="다른 방의 안건입니다")
        agenda["hidden"] = True
        agenda["hidden_at"] = now_iso()
        agenda["hidden_by"] = who
        agenda["updated_at"] = now_iso()
        db.store.save()
    return {"ok": True, "hidden_id": agenda["id"],
            "agendas": visible_agendas(item_room(agenda))}
