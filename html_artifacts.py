"""비서가 만든 큰 HTML을 따로 두고, 열 때만 내려준다."""

import hashlib
import json
import re
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

import db
from auth import identity_locked_room, rate_limit, require_session_or_api_key
from common import env, env_int, item_room, normalize_room, now_iso

router = APIRouter()


HTML_ARTIFACT_OFFLOAD_RE = re.compile(
    r"```(?:html|htm)(?:[:\s]+([^\n`]+))?\n([\s\S]*?)\n```",
    re.IGNORECASE,
)


def _html_artifact_dir() -> Path:
    base = Path(getattr(db.store, "path", env("STATE_PATH", "/tmp/ai-office-state.json"))).parent
    return base / "html_artifacts"


def save_offloaded_html(room: str, filename: str, content: str) -> dict:
    """Persist large HTML visualization content in SQLite (or local dir fallback) for lazy loading."""
    norm_room = normalize_room(room)
    art_id = "ha_" + hashlib.sha256(f"{norm_room}:{filename}:{content}".encode("utf-8")).hexdigest()[:20]
    created_at = now_iso()
    if hasattr(db.store, "save_html_artifact"):
        return db.store.save_html_artifact(art_id, norm_room, filename, content, created_at)
    adir = _html_artifact_dir()
    adir.mkdir(parents=True, exist_ok=True)
    meta = {
        "id": art_id,
        "room": norm_room,
        "filename": filename,
        "size": len(content.encode("utf-8")),
        "created_at": created_at,
    }
    (adir / f"{art_id}.html").write_text(content, encoding="utf-8")
    (adir / f"{art_id}.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta


def load_offloaded_html(artifact_id: str) -> Optional[dict]:
    if not re.fullmatch(r"ha_[0-9a-f]{16,32}", artifact_id or ""):
        return None
    if hasattr(db.store, "get_html_artifact"):
        return db.store.get_html_artifact(artifact_id)
    adir = _html_artifact_dir()
    html_p = adir / f"{artifact_id}.html"
    meta_p = adir / f"{artifact_id}.json"
    if not html_p.is_file() or not meta_p.is_file():
        return None
    try:
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        meta["content"] = html_p.read_text(encoding="utf-8")
        return meta
    except Exception:
        return None


def offload_reply_html(item: dict) -> None:
    """Offload large ```html:... blocks (>= threshold) into dedicated artifact store while keeping reply intact for legacy clients."""
    reply = item.get("reply")
    if not isinstance(reply, str) or "```" not in reply:
        return
    threshold = env_int("HTML_ARTIFACT_OFFLOAD_BYTES", 5000)
    if threshold <= 0 or len(reply.encode("utf-8")) < threshold:
        return
    room = item_room(item)
    offloaded: list[dict] = []
    for idx, match in enumerate(HTML_ARTIFACT_OFFLOAD_RE.finditer(reply), 1):
        raw_name = (match.group(1) or "").strip() or f"시각화_{idx}.html"
        body = match.group(2) or ""
        if len(body.encode("utf-8")) < threshold:
            continue
        meta = save_offloaded_html(room, raw_name, body)
        offloaded.append({
            "id": meta["id"],
            "filename": meta["filename"],
            "size": meta["size"],
        })
    if offloaded:
        item["offloaded_html"] = offloaded


def compact_item_for_feed(item: dict) -> dict:
    """Replace offloaded large HTML code block bodies with lightweight placeholder markers when compact_html=1."""
    offloaded = item.get("offloaded_html")
    reply = item.get("reply")
    if not offloaded or not isinstance(reply, str):
        return item
    threshold = env_int("HTML_ARTIFACT_OFFLOAD_BYTES", 5000)
    by_name = {entry.get("filename"): entry for entry in offloaded if isinstance(entry, dict)}
    idx_counter = [0]

    def _sub(match: re.Match) -> str:
        idx_counter[0] += 1
        raw_name = (match.group(1) or "").strip() or f"시각화_{idx_counter[0]}.html"
        body = match.group(2) or ""
        if len(body.encode("utf-8")) < threshold:
            return match.group(0)
        entry = by_name.get(raw_name) or (offloaded[idx_counter[0] - 1] if idx_counter[0] - 1 < len(offloaded) else None)
        if not entry:
            return match.group(0)
        return f"```html:{raw_name}\n<!-- ai-office-html-artifact:{entry['id']} -->\n```"

    compacted = HTML_ARTIFACT_OFFLOAD_RE.sub(_sub, reply)
    if compacted == reply:
        return item
    copy = dict(item)
    copy["reply"] = compacted
    return copy


@router.get("/api/chat/html-artifact/{artifact_id}", dependencies=[Depends(rate_limit)])
def get_html_artifact(
    artifact_id: str,
    email: str = Depends(require_session_or_api_key),
):
    """Lazy-load an offloaded HTML visualization block with strict room isolation."""
    locked = identity_locked_room(email)
    record = load_offloaded_html(artifact_id)
    if record is None:
        raise HTTPException(status_code=404, detail="시각화 아티팩트를 찾을 수 없습니다")
    if locked is not None and normalize_room(record.get("room")) != locked:
        raise HTTPException(status_code=403, detail="다른 방의 시각화 아티팩트입니다")
    return JSONResponse(
        content={
            "ok": True,
            "id": record["id"],
            "filename": record["filename"],
            "size": record["size"],
            "content": record["content"],
        },
        headers={"Cache-Control": "private, max-age=86400"},
    )
