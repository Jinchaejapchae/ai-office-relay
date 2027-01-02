"""Web Push 알림(아이폰 홈 화면 앱, 브라우저)."""

import json
import re
import threading
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import db
from auth import rate_limit, require_owner_identity, require_session_or_api_key, room_for_identity
from common import DEFAULT_SESSION_ID, NAMES, env, normalize_room, now_iso
from storage import _ensure_state

router = APIRouter()


class PushSubscribeIn(BaseModel):
    subscription: dict
    mode: Literal["all", "muse", "off"] = "all"


class PushUnsubscribeIn(BaseModel):
    endpoint: str = Field(min_length=1, max_length=2048)


def _vapid_keys() -> tuple[str, str, str]:
    pub = env("VAPID_PUBLIC_KEY")
    priv = env("VAPID_PRIVATE_KEY")
    sub = env("VAPID_SUBJECT", "mailto:admin@ai-office-relay.local")
    return pub, priv, sub


def _pywebpush_available() -> bool:
    try:
        import pywebpush  # noqa: F401
        return True
    except Exception:
        return False


def _clean_push_preview(text: str) -> str:
    cleaned = re.sub(r"```[\s\S]*?```", " [결과물] ", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:110] if cleaned else "새 결과물·시각화가 도착했습니다."


def _send_webpush_one(sub_info: dict, payload_json: str) -> int:
    """Send a single Web Push message. Returns HTTP status (201/200 ok, 404/410 expired, 0 skipped/error)."""
    pub, priv, subject = _vapid_keys()
    if not (pub and priv):
        return 0
    try:
        from pywebpush import webpush, WebPushException
    except Exception:
        return 0
    try:
        webpush(
            subscription_info={
                "endpoint": sub_info["endpoint"],
                "keys": sub_info["keys"],
            },
            data=payload_json,
            vapid_private_key=priv,
            vapid_claims={"sub": subject},
            ttl=300,
        )
        return 201
    except WebPushException as exc:
        resp = getattr(exc, "response", None)
        return int(getattr(resp, "status_code", 0) or 0)
    except Exception:
        return 0


def dispatch_push_notification(
    *,
    room: str,
    source: str,
    reply_text: str,
    item_id: str,
    session_id: str = DEFAULT_SESSION_ID,
    sync: bool = False,
) -> int:
    """Fan out Web Push notifications to room subscribers matching mode (all | muse). Returns dispatched count."""
    norm_room = normalize_room(room)
    with db.store.lock:
        _ensure_state(db.store.state)
        targets = [
            dict(sub)
            for sub in db.store.state["push_subs"]
            if normalize_room(sub.get("room")) == norm_room
            and (
                sub.get("mode") == "all"
                or (sub.get("mode") == "muse" and source == "muse")
            )
        ]
    if not targets:
        return 0

    sender = NAMES.get(source, source)
    payload_json = json.dumps(
        {
            "title": f"{sender} 답변",
            "body": _clean_push_preview(reply_text),
            "tag": f"reply-{item_id}",
            "source": source,
            "session_id": session_id,
        },
        ensure_ascii=False,
    )

    def _run() -> None:
        expired: list[str] = []
        for sub in targets:
            code = _send_webpush_one(sub, payload_json)
            if code in (404, 410):
                expired.append(sub["endpoint"])
        if expired:
            with db.store.lock:
                _ensure_state(db.store.state)
                db.store.state["push_subs"] = [
                    s for s in db.store.state["push_subs"]
                    if not (normalize_room(s.get("room")) == norm_room and s.get("endpoint") in expired)
                ]
                db.store.save(notify=False)

    if sync:
        _run()
    else:
        threading.Thread(target=_run, daemon=True).start()
    return len(targets)


@router.get("/api/push/vapid-public-key", dependencies=[Depends(rate_limit)])
def push_vapid_public_key(email: str = Depends(require_session_or_api_key)):
    pub, priv, _sub = _vapid_keys()
    enabled = bool(pub and priv and _pywebpush_available())
    return {"enabled": enabled, "public_key": pub if enabled else ""}


@router.post("/api/push/subscribe", dependencies=[Depends(rate_limit)])
def push_subscribe(body: PushSubscribeIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    eff_room = room_for_identity(email)
    sub = body.subscription or {}
    endpoint = str(sub.get("endpoint") or "").strip()
    keys = sub.get("keys") if isinstance(sub.get("keys"), dict) else {}
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise HTTPException(status_code=422, detail="올바른 Web Push 구독 형식이 아닙니다")
    with db.store.lock:
        _ensure_state(db.store.state)
        # 한 기기에는 마지막으로 로그인한 계정의 알림만 보낸다 (다른 방에 남은 등록도 지운다)
        subs = [s for s in db.store.state["push_subs"] if s.get("endpoint") != endpoint]
        if body.mode != "off":
            subs.append({
                "room": eff_room,
                "endpoint": endpoint,
                "keys": {"p256dh": str(keys["p256dh"]), "auth": str(keys["auth"])},
                "mode": body.mode,
                "updated_at": now_iso(),
            })
            # Cap per-room subscriptions at 20 (keep newest)
            room_subs = [s for s in subs if normalize_room(s.get("room")) == eff_room]
            if len(room_subs) > 20:
                drop = {s["endpoint"] for s in room_subs[:-20]}
                subs = [s for s in subs if not (normalize_room(s.get("room")) == eff_room and s["endpoint"] in drop)]
        db.store.state["push_subs"] = subs
        db.store.save(notify=False)
    return {"ok": True, "room": eff_room, "mode": body.mode}


@router.post("/api/push/unsubscribe", dependencies=[Depends(rate_limit)])
def push_unsubscribe(body: PushUnsubscribeIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    eff_room = room_for_identity(email)
    with db.store.lock:
        _ensure_state(db.store.state)
        before = len(db.store.state["push_subs"])
        db.store.state["push_subs"] = [
            s for s in db.store.state["push_subs"]
            if not (normalize_room(s.get("room")) == eff_room and s.get("endpoint") == body.endpoint)
        ]
        removed = before - len(db.store.state["push_subs"])
        if removed:
            db.store.save(notify=False)
    return {"ok": True, "removed": removed}
