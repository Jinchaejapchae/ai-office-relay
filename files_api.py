"""첨부와 산출물을 올리고, 받고, 지운다."""

import hmac
import uuid
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

import db
from attachments import attachment_kind, attachment_meta, attachment_token
from auth import (
    identity_locked_room, rate_limit, require_owner_identity, require_session_or_api_key,
    room_for_identity,
)
from common import (
    ATTACHMENT_LIMITS, ATTACHMENT_TOTAL_LIMIT, MB, env_int, item_room, normalize_room, now_iso,
)
from conversation import mark_changed
from storage import _ensure_state

router = APIRouter()


@router.post("/api/chat/upload", dependencies=[Depends(rate_limit)])
async def chat_upload(request: Request, file: UploadFile = File(...),
                      room: Optional[str] = None,
                      who: str = Depends(require_session_or_api_key)):
    """파일 업로드. 원본은 Neon attachments 테이블에 영구 저장한다."""
    content_type = (file.content_type or "application/octet-stream").lower()
    kind = attachment_kind(content_type)
    limit = ATTACHMENT_LIMITS[kind]
    label = {"image": "사진", "video": "영상", "file": "파일"}[kind]
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(
            status_code=413,
            detail=f"{label}은 {limit // MB}MB까지 올릴 수 있습니다")
    if not data:
        raise HTTPException(status_code=422, detail="빈 파일입니다")
    if db.attachments_store.total_size() + len(data) > env_int(
            "ATTACHMENT_TOTAL_LIMIT_MB", ATTACHMENT_TOTAL_LIMIT // MB) * MB:
        raise HTTPException(
            status_code=413,
            detail="첨부 저장 공간이 가득 찼습니다. 오래된 첨부를 정리해 주세요")
    eff_room = room_for_identity(who, room)
    room_limit = env_int("ROOM_ATTACHMENT_LIMIT_MB", 100) * MB
    if db.attachments_store.room_size(eff_room) + len(data) > room_limit:
        raise HTTPException(
            status_code=413,
            detail="이 방의 첨부 저장 공간이 가득 찼습니다. 오래된 첨부를 정리해 주세요")
    filename = Path(file.filename or "첨부파일").name[:200] or "첨부파일"
    row = {
        "id": uuid.uuid4().hex,
        "filename": filename,
        "content_type": content_type,
        "size": len(data),
        "uploaded_by": who,
        "created_at": now_iso(),
        "room": eff_room,
    }
    db.attachments_store.put(row, data)
    meta = attachment_meta(row)
    meta["absolute_url"] = str(request.base_url).rstrip("/") + meta["url"]
    return {"ok": True, "attachment": meta}


@router.get("/api/chat/attachment/{attachment_id}",
         dependencies=[Depends(rate_limit)])
def chat_attachment(attachment_id: str, t: str = "",
                    authorization: str = Header(default=""),
                    x_api_key: str = Header(default="")):
    """첨부 서빙. 세션·API 키·첨부 서명 토큰 중 하나가 있어야 한다."""
    authorized = bool(t) and hmac.compare_digest(
        t, attachment_token(attachment_id))
    identity = None
    if not authorized:
        # 토큰이 없거나 틀리면 세션/API 키 인증으로 폴백 (실패 시 401)
        identity = require_session_or_api_key(authorization, x_api_key)
    found = db.attachments_store.get(attachment_id)
    if found is not None and identity is not None:
        locked = identity_locked_room(identity)
        if locked is not None and normalize_room(found[0].get("room")) != locked:
            raise HTTPException(status_code=403, detail="다른 방의 첨부 파일입니다")
    if found is None:
        raise HTTPException(status_code=404, detail="첨부 파일을 찾을 수 없음")
    meta, data = found
    kind = attachment_kind(meta["content_type"])
    is_html = (meta["content_type"].split(";")[0].strip() == "text/html"
               or meta["filename"].lower().endswith((".html", ".htm")))
    disposition = ("inline" if kind in ("image", "video") or is_html
                   else "attachment")
    # 한글 파일명은 RFC 5987 인코딩으로
    from urllib.parse import quote
    filename_q = quote(meta["filename"])
    headers = {
        "Content-Disposition":
            f"{disposition}; filename*=UTF-8''{filename_q}",
        "Cache-Control": "private, max-age=86400",
        "X-Content-Type-Options": "nosniff",
    }
    media_type = meta["content_type"]
    if disposition == "inline" and not is_html:
        # SVG 같은 이미지는 주소를 직접 열면 스크립트가 돌 수 있다. <img>·<video> 표시는 영향 없다.
        headers["Content-Security-Policy"] = (
            "sandbox; default-src 'none'; style-src 'unsafe-inline'; "
            "img-src data: blob:; media-src data: blob:")
    if is_html:
        # HTML 결과물은 불투명 출처(opaque origin)로 격리한다.
        # allow-same-origin이 없어 대시보드 키·쿠키에 접근할 수 없고,
        # 스크립트는 인라인만 허용해 외부 로딩을 막는다.
        media_type = "text/html; charset=utf-8"
        headers["Content-Security-Policy"] = (
            "sandbox allow-scripts; default-src 'none'; "
            "script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
            "img-src data: blob:; font-src data:; media-src data: blob:")
    return Response(content=data, media_type=media_type, headers=headers)


class ArtifactDeleteIn(BaseModel):
    artifact_id: str = Field(..., min_length=1, max_length=240)
    room: Optional[str] = Field(default=None, max_length=32)


@router.delete("/api/chat/attachment/{attachment_id}",
            dependencies=[Depends(rate_limit)])
def chat_attachment_delete(attachment_id: str,
                           who: str = Depends(require_session_or_api_key)):
    require_owner_identity(who)
    locked = identity_locked_room(who)
    if locked is not None:
        meta = db.attachments_store.meta(attachment_id)
        if meta is not None and normalize_room(meta.get("room")) != locked:
            raise HTTPException(status_code=403, detail="다른 방의 첨부 파일입니다")
    deleted_blob = db.attachments_store.delete(attachment_id)
    removed_refs = 0
    with db.store.lock:
        _ensure_state(db.store.state)
        for item in db.store.state["items"]:
            if locked is not None and item_room(item) != locked:
                continue
            atts = item.get("attachments")
            if isinstance(atts, list) and atts:
                kept = [a for a in atts if str((a or {}).get("id") or "") != attachment_id]
                if len(kept) != len(atts):
                    item["attachments"] = kept
                    mark_changed(item)
                    removed_refs += len(atts) - len(kept)
        if removed_refs:
            db.store.save()
    if not deleted_blob and not removed_refs:
        raise HTTPException(status_code=404, detail="첨부 파일을 찾을 수 없음")
    return {"ok": True, "deleted_id": attachment_id, "removed_refs": removed_refs}


@router.post("/api/chat/artifact/delete",
          dependencies=[Depends(rate_limit)])
def chat_artifact_delete(body: ArtifactDeleteIn,
                         who: str = Depends(require_session_or_api_key)):
    require_owner_identity(who)
    eff_room = room_for_identity(who, body.room)
    art_id = body.artifact_id.strip()
    if not art_id:
        raise HTTPException(status_code=422, detail="삭제할 파일 ID가 비어 있습니다")
    with db.store.lock:
        _ensure_state(db.store.state)
        deleted_map = db.store.state["deleted_artifacts"]
        cur = deleted_map.get(eff_room)
        if not isinstance(cur, list):
            cur = []
        if art_id not in cur:
            cur.append(art_id)
            if len(cur) > 500:
                cur = cur[-500:]
            deleted_map[eff_room] = cur
            db.store.save()
        result = list(cur)
    return {"ok": True, "artifact_id": art_id, "deleted_artifacts": result}
