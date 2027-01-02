"""구글 로그인과 로그아웃, 대표님 호칭."""

import re
import time
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

import db
from auth import (
    _session_key, allowed_emails, make_session_token, rate_limit, require_owner_identity,
    require_session, require_session_or_api_key, room_for_identity, room_owner_emails,
)
from common import DEFAULT_ROOM, NAMES, SESSION_TTL_SECONDS, env, normalize_room, now_iso
from schemas import GoogleAuthIn
from storage import _ensure_state

router = APIRouter()


async def verify_google_token(id_token: str) -> dict:
    """Google tokeninfo 엔드포인트로 ID 토큰 검증. 테스트에서 monkeypatch 대상."""
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            "https://oauth2.googleapis.com/tokeninfo", params={"id_token": id_token}
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Google 토큰 검증 실패")
    return resp.json()


def _email_local_id(email: Optional[str]) -> str:
    raw = str(email or "").strip()
    if "@" not in raw or raw.startswith("api_key:"):
        return ""
    local = raw.split("@", 1)[0].strip()
    local = re.sub(r"[\r\n\t]+", "", local)
    return local[:32]


def _sanitize_nickname(raw: Optional[str]) -> str:
    text = " ".join(str(raw or "").split()).strip()
    text = text.lstrip("@").strip()
    return text[:24]


def room_default_owner_name(room: str, email: Optional[str] = None) -> str:
    _ensure_state(db.store.state)
    r = normalize_room(room)
    from_email = _email_local_id(room_owner_email(r, email))
    if from_email:
        return from_email
    entry = (db.store.state.get("room_nicknames") or {}).get(r)
    if isinstance(entry, dict):
        gid = _email_local_id(f"{entry.get('google_id') or ''}@x") if entry.get("google_id") else ""
        if gid:
            return gid
    room_meta = (db.store.state.get("rooms") or {}).get(r)
    if isinstance(room_meta, dict):
        owner_em = _email_local_id(room_meta.get("owner_email"))
        if owner_em:
            return owner_em
    if r == DEFAULT_ROOM:
        allowed = sorted(allowed_emails())
        if allowed:
            first_id = _email_local_id(allowed[0])
            if first_id:
                return first_id
    return NAMES["web"] if r == DEFAULT_ROOM else "사용자"


def room_custom_nickname(room: str) -> str:
    _ensure_state(db.store.state)
    r = normalize_room(room)
    entry = (db.store.state.get("room_nicknames") or {}).get(r)
    if isinstance(entry, dict):
        return _sanitize_nickname(entry.get("nickname"))
    return ""


def owner_display_name(room: str, email: Optional[str] = None) -> str:
    custom = room_custom_nickname(room)
    if custom:
        return custom
    return room_default_owner_name(room, email=email)


def room_owner_email(room: str, email: Optional[str]) -> Optional[str]:
    """이 방 주인의 이메일일 때만 돌려준다. 관리자가 초대한 방을 들여다볼 때 관리자 ID가 그 방 이름이 되지 않게 한다."""
    if not _email_local_id(email):
        return None
    return email if room_for_identity(str(email)) == normalize_room(room) else None


def record_room_google_id(room: str, email: Optional[str]) -> None:
    gid = _email_local_id(room_owner_email(room, email))
    if not gid:
        return
    with db.store.lock:
        _ensure_state(db.store.state)
        r = normalize_room(room)
        nicks = db.store.state.setdefault("room_nicknames", {})
        cur = nicks.get(r) if isinstance(nicks.get(r), dict) else {}
        if cur.get("google_id") == gid:
            return
        updated = dict(cur)
        updated["google_id"] = gid
        updated.setdefault("nickname", "")
        updated["updated_at"] = now_iso()
        nicks[r] = updated
        db.store.save(notify=False)


class NicknameIn(BaseModel):
    nickname: str = Field(default="", max_length=32)
    room: Optional[str] = Field(default=None, max_length=32)


@router.post("/api/chat/profile/nickname", dependencies=[Depends(rate_limit)])
def chat_set_nickname(body: NicknameIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    eff_room = room_for_identity(email, body.room)
    nick = _sanitize_nickname(body.nickname)
    gid = _email_local_id(room_owner_email(eff_room, email))
    with db.store.lock:
        _ensure_state(db.store.state)
        nicks = db.store.state.setdefault("room_nicknames", {})
        cur = nicks.get(eff_room) if isinstance(nicks.get(eff_room), dict) else {}
        updated = dict(cur)
        updated["nickname"] = nick
        if gid:
            updated["google_id"] = gid
        updated["updated_at"] = now_iso()
        nicks[eff_room] = updated
        db.store.save()
    return {
        "ok": True,
        "room": eff_room,
        "nickname": nick,
        "owner_name": owner_display_name(eff_room, email=email),
        "default_name": room_default_owner_name(eff_room, email=email),
    }


@router.post("/api/auth/google", dependencies=[Depends(rate_limit)])
async def auth_google(body: GoogleAuthIn):
    info = await verify_google_token(body.id_token)
    if info.get("aud") != env("GOOGLE_CLIENT_ID"):
        raise HTTPException(status_code=401, detail="클라이언트 ID 불일치")
    email = (info.get("email") or "").lower()
    if info.get("email_verified") not in (True, "true"):
        raise HTTPException(status_code=401, detail="이메일 미인증 계정")
    if email not in allowed_emails() and email not in room_owner_emails():
        raise HTTPException(status_code=403, detail="허용되지 않은 계정")
    eff_room = room_for_identity(email)
    record_room_google_id(eff_room, email)
    return {"session_token": make_session_token(email), "email": email,
            "room": eff_room, "owner_name": owner_display_name(eff_room, email=email)}


class LogoutIn(BaseModel):
    push_endpoint: str = Field(default="", max_length=2048)


@router.post("/api/auth/logout", dependencies=[Depends(rate_limit)])
def auth_logout(body: LogoutIn, authorization: str = Header(default=""), email: str = Depends(require_session)):
    """이 기기의 토큰과 알림 등록만 끊는다. 같은 계정의 다른 기기는 그대로 둔다."""
    room = room_for_identity(email)
    now = int(time.time())
    with db.store.lock:
        _ensure_state(db.store.state)
        # 토큰은 어차피 24시간 안에 만료되므로 그만큼만 기억하면 된다
        revoked = {k: exp for k, exp in db.store.state["revoked_sessions"].items() if exp > now}
        revoked[_session_key(authorization)] = now + SESSION_TTL_SECONDS
        db.store.state["revoked_sessions"] = revoked
        before = len(db.store.state["push_subs"])
        if body.push_endpoint:
            db.store.state["push_subs"] = [
                s for s in db.store.state["push_subs"]
                if not (normalize_room(s.get("room")) == room and s.get("endpoint") == body.push_endpoint)
            ]
        db.store.save(notify=False)
        return {"ok": True, "push_removed": before - len(db.store.state["push_subs"])}
