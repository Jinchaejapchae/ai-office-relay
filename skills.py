"""방에 설치한 스킬."""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

import db
from auth import rate_limit, require_owner_identity, require_session_or_api_key, room_for_identity
from common import normalize_room, now_iso
from schemas import SkillInstallIn, SkillToggleIn
from skill_catalog import (
    CURATED_SKILLS_CATALOG, MAX_ROOM_SKILLS, MAX_SKILL_INSTRUCTIONS_LEN, _CURATED_BY_ID,
    fetch_github_skill,
)
from storage import _ensure_state

router = APIRouter()


def _room_skills_list(room: Optional[str]) -> list[dict]:
    norm = normalize_room(room)
    _ensure_state(db.store.state)
    raw = db.store.state["room_skills"].get(norm)
    return list(raw) if isinstance(raw, list) else []


def room_active_skills(room: Optional[str]) -> list[dict]:
    out = []
    for sk in _room_skills_list(room):
        if not isinstance(sk, dict) or not sk.get("enabled", True):
            continue
        out.append({
            "id": str(sk.get("id") or ""),
            "kind": str(sk.get("kind") or "skill"),
            "name": str(sk.get("name") or ""),
            "description": str(sk.get("description") or ""),
            "instructions": str(sk.get("instructions") or "")[:MAX_SKILL_INSTRUCTIONS_LEN],
        })
    return out


@router.get("/api/chat/skills", dependencies=[Depends(rate_limit)])
def get_room_skills(room: Optional[str] = None, email: str = Depends(require_session_or_api_key)):
    eff_room = room_for_identity(email, room)
    return {
        "ok": True,
        "room": eff_room,
        "catalog": CURATED_SKILLS_CATALOG,
        "installed": _room_skills_list(eff_room),
    }


@router.post("/api/chat/skills/install", dependencies=[Depends(rate_limit)])
async def install_room_skill(body: SkillInstallIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    eff_room = room_for_identity(email, body.room)
    if body.catalog_id:
        tpl = _CURATED_BY_ID.get(body.catalog_id.strip())
        if not tpl:
            raise HTTPException(status_code=404, detail="알 수 없는 카탈로그 스킬 ID입니다")
        skill_rec = {**tpl, "enabled": True, "installed_at": now_iso()}
    elif body.github_url:
        fetched = await fetch_github_skill(body.github_url)
        skill_rec = {**fetched, "enabled": True, "installed_at": now_iso()}
    else:
        raise HTTPException(status_code=422, detail="catalog_id 또는 github_url 중 하나가 필요합니다")

    with db.store.lock:
        _ensure_state(db.store.state)
        cur = list(db.store.state["room_skills"].get(eff_room) or [])
        cur = [x for x in cur if isinstance(x, dict) and x.get("id") != skill_rec["id"]]
        if len(cur) >= MAX_ROOM_SKILLS:
            raise HTTPException(status_code=400, detail=f"방당 최대 {MAX_ROOM_SKILLS}개까지 설치할 수 있습니다")
        cur.append(skill_rec)
        db.store.state["room_skills"][eff_room] = cur
        db.store.save()
    return {"ok": True, "room": eff_room, "skill": skill_rec, "installed": cur}


@router.post("/api/chat/skills/toggle", dependencies=[Depends(rate_limit)])
def toggle_room_skill(body: SkillToggleIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    eff_room = room_for_identity(email, body.room)
    with db.store.lock:
        _ensure_state(db.store.state)
        cur = list(db.store.state["room_skills"].get(eff_room) or [])
        found = False
        for rec in cur:
            if isinstance(rec, dict) and rec.get("id") == body.id:
                rec["enabled"] = bool(body.enabled)
                found = True
                break
        if not found:
            raise HTTPException(status_code=404, detail="설치된 스킬을 찾지 못했습니다")
        db.store.state["room_skills"][eff_room] = cur
        db.store.save()
    return {"ok": True, "room": eff_room, "id": body.id, "enabled": bool(body.enabled), "installed": cur}


@router.delete("/api/chat/skills/{skill_id}", dependencies=[Depends(rate_limit)])
def delete_room_skill(skill_id: str, room: Optional[str] = None, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    eff_room = room_for_identity(email, room)
    with db.store.lock:
        _ensure_state(db.store.state)
        cur = list(db.store.state["room_skills"].get(eff_room) or [])
        nxt = [x for x in cur if isinstance(x, dict) and x.get("id") != skill_id]
        if len(nxt) == len(cur):
            raise HTTPException(status_code=404, detail="설치된 스킬을 찾지 못했습니다")
        db.store.state["room_skills"][eff_room] = nxt
        db.store.save()
    return {"ok": True, "room": eff_room, "deleted": skill_id, "installed": nxt}
