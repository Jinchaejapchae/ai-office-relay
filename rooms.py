"""방 만들기와 방 키(관리자), 방별 로컬 작업 허용 설정.

RELAY_SHARED_KEY가 관리자 키다. 방 키 원문은 발급 응답에서 한 번만 보여주고
서버에는 sha256 해시만 저장한다.
"""

import re
import secrets
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import db
from auth import (
    _key_hash, default_room_keys, dynamic_rooms, rate_limit, require_admin, require_api_key,
    require_owner_identity, require_session_or_api_key, room_api_keys, room_for_identity,
)
from common import DEFAULT_ROOM, normalize_room, now_iso
from schemas import AgentKeyIn, RoomCreateIn, RotateKeyIn
from storage import _ensure_state

router = APIRouter()


OPERATOR_NOTICE = (
    "이 비서실은 서버 운영자가 대화 내용을 열람할 수 있는 구조입니다. "
    "민감한 정보는 올리지 마세요.")


@router.post("/api/admin/rooms", dependencies=[Depends(rate_limit),
                                         Depends(require_admin)])
def admin_create_room(body: RoomCreateIn):
    owner = (body.owner_email or "").strip().lower() or None
    if owner and ("@" not in owner or "." not in owner.split("@", 1)[1]):
        raise HTTPException(status_code=422, detail="owner_email 형식 오류")
    raw_room = (body.room or "").strip().lower()
    if not raw_room:
        if not owner:
            raise HTTPException(status_code=422,
                                detail="방 이름 또는 초대할 이메일을 입력해 주세요")
        local = owner.split("@", 1)[0]
        raw_room = re.sub(r"[^a-z0-9_-]+", "-", local).strip("-_")[:32]
    room = normalize_room(raw_room)
    if not raw_room or room != raw_room or room == DEFAULT_ROOM:
        raise HTTPException(status_code=422,
                            detail="방 이름은 영문 소문자·숫자·-·_ 만 가능합니다")
    with db.store.lock:
        if room in dynamic_rooms() or room in room_api_keys():
            raise HTTPException(status_code=409, detail="이미 있는 방입니다")
        if owner:
            for existing_room, existing_info in dynamic_rooms().items():
                if ((existing_info or {}).get("owner_email") or "").strip().lower() == owner:
                    raise HTTPException(
                        status_code=409,
                        detail=f"이미 초대된 이메일입니다 (방: {existing_room})",
                    )
        legacy_key = secrets.token_urlsafe(32)
        owner_key = secrets.token_urlsafe(32)
        agent_key = secrets.token_urlsafe(32)
        dynamic_rooms()[room] = {
            # legacy 키는 하위 호환용. 역할 키로 옮긴 뒤 revoke-legacy-key로 폐기 권장
            "key_hash": _key_hash(legacy_key),
            "owner_key_hash": _key_hash(owner_key),
            "agent_key_hash": _key_hash(agent_key),
            "agent_keys": {},
            "owner_email": owner,
            "created_at": now_iso(),
        }
        db.store.save(notify=False)
    return {"ok": True, "room": room, "owner_email": owner,
            "api_key": legacy_key,
            "owner_api_key": owner_key,
            "agent_api_key": agent_key,
            "operator_notice": OPERATOR_NOTICE,
            "note": "키는 지금 한 번만 표시됩니다. owner_api_key는 사람 전용, "
                    "agent_api_key는 비서 전용입니다. api_key(legacy)는 "
                    "하위 호환용이니 역할 키로 옮긴 뒤 폐기해 주세요."}


@router.get("/api/admin/rooms", dependencies=[Depends(rate_limit),
                                        Depends(require_admin)])
def admin_list_rooms():
    default_info = default_room_keys()
    rooms = [{"room": DEFAULT_ROOM, "kind": "default", "owner_email": None,
              "owner_active": bool(default_info.get("owner_key_hash")),
              "agent_sources": sorted((default_info.get("agent_keys") or {}).keys())}]
    rooms += [{"room": r, "kind": "env", "owner_email": None}
              for r in sorted(room_api_keys())]
    rooms += [{"room": normalize_room(r), "kind": "dynamic",
               "owner_email": (info or {}).get("owner_email"),
               "created_at": (info or {}).get("created_at"),
               "legacy_active": bool((info or {}).get("key_hash")),
               "owner_active": bool((info or {}).get("owner_key_hash")),
               "agent_active": bool((info or {}).get("agent_key_hash")),
               "agent_sources": sorted(((info or {}).get("agent_keys")
                                        or {}).keys())}
              for r, info in sorted(dynamic_rooms().items())]
    return {"rooms": rooms, "operator_notice": OPERATOR_NOTICE}


@router.post("/api/admin/rooms/{room}/rotate-key",
          dependencies=[Depends(rate_limit), Depends(require_api_key)])
def admin_rotate_room_key(room: str, body: Optional[RotateKeyIn] = None):
    room = normalize_room(room)
    role = body.role if body else "legacy"
    field = {"legacy": "key_hash", "owner": "owner_key_hash",
             "agent": "agent_key_hash"}[role]
    with db.store.lock:
        if room == DEFAULT_ROOM:
            if role != "owner":
                raise HTTPException(
                    status_code=422,
                    detail="기본 방은 owner 키만 새로 만들 수 있습니다(비서 키는 agent-keys)")
            info = default_room_keys()
        else:
            info = dynamic_rooms().get(room)
        if info is None:
            raise HTTPException(status_code=404,
                                detail="동적 방이 아닙니다(환경변수 방은 env에서 교체)")
        api_key = secrets.token_urlsafe(32)
        info[field] = _key_hash(api_key)
        db.store.save(notify=False)
    return {"ok": True, "room": room, "role": role, "api_key": api_key,
            "note": "이 키는 지금 한 번만 표시됩니다. 옛 키는 즉시 무효입니다."}


@router.post("/api/admin/rooms/{room}/agent-keys",
          dependencies=[Depends(rate_limit), Depends(require_api_key)])
def admin_issue_agent_key(room: str, body: AgentKeyIn):
    """비서별 전용 키 발급. 발신자가 키에서 결정돼 다른 비서를 사칭할 수 없다."""
    room = normalize_room(room)
    with db.store.lock:
        info = default_room_keys() if room == DEFAULT_ROOM else dynamic_rooms().get(room)
        if info is None:
            raise HTTPException(status_code=404, detail="동적 방이 아닙니다")
        api_key = secrets.token_urlsafe(32)
        info.setdefault("agent_keys", {})[body.source] = _key_hash(api_key)
        db.store.save(notify=False)
    return {"ok": True, "room": room, "source": body.source,
            "api_key": api_key,
            "note": "이 키는 지금 한 번만 표시됩니다. 해당 비서 세션에만 넣어 주세요."}


@router.delete("/api/admin/rooms/{room}/agent-keys/{source}",
            dependencies=[Depends(rate_limit), Depends(require_api_key)])
def admin_revoke_agent_key(room: str, source: str):
    """비서 한 곳의 키만 폐기한다. 새어 나간 비서 하나만 끊을 때 쓴다."""
    room = normalize_room(room)
    with db.store.lock:
        info = default_room_keys() if room == DEFAULT_ROOM else dynamic_rooms().get(room)
        if info is None or source not in (info.get("agent_keys") or {}):
            raise HTTPException(status_code=404, detail="그 비서 키가 없습니다")
        info["agent_keys"].pop(source, None)
        db.store.save(notify=False)
    return {"ok": True, "room": room, "source": source, "agent_key_revoked": True}


@router.post("/api/admin/rooms/{room}/revoke-legacy-key",
          dependencies=[Depends(rate_limit), Depends(require_api_key)])
def admin_revoke_legacy_key(room: str):
    """역할 분리 전 방 키 폐기. 이후 소유자/비서 키만 동작한다."""
    room = normalize_room(room)
    with db.store.lock:
        info = dynamic_rooms().get(room)
        if info is None:
            raise HTTPException(status_code=404, detail="동적 방이 아닙니다")
        info.pop("key_hash", None)
        db.store.save(notify=False)
    return {"ok": True, "room": room, "legacy_key_revoked": True}


@router.delete("/api/admin/rooms/{room}",
            dependencies=[Depends(rate_limit), Depends(require_api_key)])
def admin_delete_room(room: str):
    """방 키를 폐기한다. 대화 데이터는 보존된다."""
    room = normalize_room(room)
    with db.store.lock:
        if dynamic_rooms().pop(room, None) is None:
            raise HTTPException(status_code=404, detail="동적 방이 아닙니다")
        # 같은 이름으로 다시 초대한 사람이 앞사람의 Coding ON을 물려받지 않게 한다
        db.store.state.get("coding_mode", {}).pop(room, None)
        db.store.save(notify=False)
    return {"ok": True, "room": room, "key_revoked": True}


VALID_LOCAL_EXEC_MODES = ("off", "approve", "allow")


class RoomPolicyIn(BaseModel):
    local_exec: Literal["off", "approve", "allow"] = "approve"
    room: Optional[str] = None


def room_local_exec_policy(room: Optional[str]) -> str:
    norm = normalize_room(room)
    policies = db.store.state.get("room_policies")
    if isinstance(policies, dict):
        rec = policies.get(norm)
        if isinstance(rec, dict):
            mode = str(rec.get("local_exec") or "").strip().lower()
            if mode in VALID_LOCAL_EXEC_MODES:
                return mode
    return "approve"


@router.get("/api/chat/room-policy", dependencies=[Depends(rate_limit)])
def get_room_policy(room: Optional[str] = None, email: str = Depends(require_session_or_api_key)):
    eff_room = room_for_identity(email, room)
    return {"ok": True, "room": eff_room, "local_exec": room_local_exec_policy(eff_room)}


@router.post("/api/chat/room-policy", dependencies=[Depends(rate_limit)])
def set_room_policy(body: RoomPolicyIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    eff_room = room_for_identity(email, body.room)
    with db.store.lock:
        _ensure_state(db.store.state)
        db.store.state["room_policies"][eff_room] = {
            "local_exec": body.local_exec,
            "updated_at": now_iso(),
        }
        db.store.save()
    return {"ok": True, "room": eff_room, "local_exec": body.local_exec}
