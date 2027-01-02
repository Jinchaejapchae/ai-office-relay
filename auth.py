"""누가 부르는지 확인하고, 너무 자주 부르면 막는다."""

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from collections import defaultdict, deque
from typing import Optional

from fastapi import Header, HTTPException, Request

import db
from common import DEFAULT_ROOM, SESSION_TTL_SECONDS, env, env_int, normalize_room, session_secret
from storage import _ensure_state


def allowed_emails() -> set[str]:
    return {e.strip().lower() for e in env("ALLOWED_EMAILS").split(",") if e.strip()}


_rate: dict[str, deque] = defaultdict(deque)
_rate_lock = threading.Lock()
_RATE_MAX_BUCKETS = 2000
_rate_pruned_at = 0.0


def _prune_buckets(now: float) -> None:
    """1분 넘게 조용한 통은 버린다. 없는 주소를 계속 바꿔 부르면 메모리가 끝없이 늘기 때문이다."""
    global _rate_pruned_at
    if len(_rate) <= _RATE_MAX_BUCKETS or now - _rate_pruned_at < 10:
        return
    _rate_pruned_at = now
    for key in [k for k, bucket in _rate.items() if not bucket or bucket[-1] <= now - 60]:
        del _rate[key]


def _check_bucket(key: str, limit: int, now: float) -> None:
    bucket = _rate[key]
    while bucket and bucket[0] <= now - 60:
        bucket.popleft()
    if len(bucket) >= limit:
        retry_after = max(1, int(bucket[0] + 60 - now))
        raise HTTPException(
            status_code=429,
            detail="요청 제한 초과",
            headers={"Retry-After": str(retry_after)},
        )
    bucket.append(now)


def rate_limit(request: Request) -> None:
    """IP·경로 제한 + 방별 제한(한 방이 서버 전체를 채우지 못하게)."""
    now = time.time()
    with _rate_lock:
        _prune_buckets(now)
        _check_bucket(
            f"{request.client.host if request.client else '?'}:{request.url.path}",
            env_int("RATE_LIMIT_PER_MIN", 300), now)
        room = _room_for_rate(request)
        if room is not None:
            _check_bucket(f"room:{room}",
                          env_int("ROOM_RATE_LIMIT_PER_MIN", 600), now)


def admin_key_configured() -> bool:
    """RELAY_ADMIN_KEY가 있으면 방 관리·앱 배포는 그 키로만 한다.

    RELAY_SHARED_KEY는 여러 비서가 나눠 쓰는 키라서, 그 키 하나로 방 발급·키 교체·
    앱 업데이트 파일 교체까지 되면 비서 한 곳만 새어도 서버 전체가 넘어간다.
    """
    return bool(env("RELAY_ADMIN_KEY"))


def is_admin_key(x_api_key: str) -> bool:
    """관리자 전용 키인지. RELAY_ADMIN_KEY가 없으면 예전처럼 RELAY_SHARED_KEY가 관리자다."""
    if not x_api_key:
        return False
    expected = env("RELAY_ADMIN_KEY") or env("RELAY_SHARED_KEY")
    return bool(expected) and hmac.compare_digest(x_api_key, expected)


def require_api_key(x_api_key: str = Header(default="")) -> None:
    """방 키 교체·비서 키 발급·방 삭제 같은 관리자 행동."""
    if key_identity(x_api_key) is None:
        raise HTTPException(status_code=401, detail="API 키 인증 실패")
    if not is_admin_key(x_api_key):
        raise HTTPException(status_code=403, detail="관리자 키가 필요합니다")


def _key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def dynamic_rooms() -> dict:
    """관리자 API로 만든 방 레지스트리. {room: {key_hash, owner_email, created_at}}"""
    _ensure_state(db.store.state)
    return db.store.state["rooms"]


def default_room_keys() -> dict:
    """기본 방의 역할 키 해시. {owner_key_hash, agent_keys: {source: hash}}"""
    info = db.store.state.get("default_room_keys")
    if not isinstance(info, dict):
        info = db.store.state["default_room_keys"] = {}
    return info


def key_identity(x_api_key: str) -> Optional[dict]:
    """API 키 → {room, role, source}. role: admin|owner|agent|legacy.

    - admin: RELAY_SHARED_KEY (기존 동작 그대로, 전 방)
    - owner: 방 소유자(사람) 키. 지시·승인 등 사람 행동 전용
    - agent: 비서 키. source가 있으면 그 비서로 발신자가 고정된다
    - legacy: 역할 분리 전에 발급된 방 키/환경변수 방 키. 하위 호환으로
      사람·비서 양쪽을 허용하되, 역할 키로 교체 후 폐기하는 것을 권장한다
    """
    if not x_api_key:
        return None
    admin = env("RELAY_ADMIN_KEY")
    if admin and hmac.compare_digest(x_api_key, admin):
        return {"room": None, "role": "admin", "source": None}
    expected = env("RELAY_SHARED_KEY")
    if expected and hmac.compare_digest(x_api_key, expected):
        return {"room": None, "role": "admin", "source": None}
    for room, key in room_api_keys().items():
        if hmac.compare_digest(x_api_key, key):
            return {"room": room, "role": "legacy", "source": None}
    digest = _key_hash(x_api_key)
    # 기본 방(lee)도 비서별 키를 받을 수 있다. 공용 키를 비서들에게서 거둘 수 있게 하려고.
    default_info = default_room_keys()
    for source, stored in (default_info.get("agent_keys") or {}).items():
        if stored and hmac.compare_digest(digest, stored):
            return {"room": DEFAULT_ROOM, "role": "agent", "source": source}
    stored = default_info.get("owner_key_hash")
    if stored and hmac.compare_digest(digest, stored):
        return {"room": DEFAULT_ROOM, "role": "owner", "source": None}
    for room, info in dynamic_rooms().items():
        info = info or {}
        room = normalize_room(room)
        checks = (("legacy", info.get("key_hash"), None),
                  ("owner", info.get("owner_key_hash"), None),
                  ("agent", info.get("agent_key_hash"), None))
        for role, stored, source in checks:
            if stored and hmac.compare_digest(digest, stored):
                return {"room": room, "role": role, "source": source}
        for source, stored in (info.get("agent_keys") or {}).items():
            if stored and hmac.compare_digest(digest, stored):
                return {"room": room, "role": "agent", "source": source}
    return None


def room_for_api_key(x_api_key: str) -> Optional[str]:
    """방 키면 그 방 이름을 반환(역할 무관, 하위 호환용)."""
    ident = key_identity(x_api_key)
    return ident["room"] if ident else None


def has_room_keys() -> bool:
    return bool(room_api_keys() or dynamic_rooms())


def require_agent_identity(x_api_key: str = Header(default="")) -> dict:
    """비서 전용 엔드포인트 인증. 사람(소유자) 키로는 비서를 사칭할 수 없다."""
    ident = key_identity(x_api_key)
    if ident is None:
        raise HTTPException(status_code=401, detail="API 키 인증 실패")
    if ident["role"] == "owner":
        raise HTTPException(status_code=403,
                            detail="소유자 키로는 비서 행동을 할 수 없습니다")
    return ident


def require_agent_key(x_api_key: str = Header(default="")) -> Optional[str]:
    """RELAY_SHARED_KEY면 None(기본 방/관리자), 방 키면 잠긴 방 이름을 반환."""
    return require_agent_identity(x_api_key)["room"]


def enforce_agent_source(ident: dict, source: Optional[str]) -> str:
    """비서별 키면 발신자를 키에서 결정한다. 다른 비서 이름 사용은 거부."""
    bound = ident.get("source")
    if bound:
        if source and source != bound:
            raise HTTPException(
                status_code=403,
                detail=f"이 키는 {bound} 전용입니다. 발신자를 바꿀 수 없습니다")
        return bound
    return source or "muse"


def _room_for_rate(request: Request) -> Optional[str]:
    """방별 요청 제한용 방 판정. 인증 실패 요청은 방 제한 대상이 아니다."""
    try:
        ident = key_identity(request.headers.get("x-api-key", ""))
        if ident and ident["room"]:
            return ident["room"]
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            body = auth[7:].rsplit(".", 1)[0]
            payload = json.loads(
                base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
            email = str(payload.get("email", "")).lower()
            locked = identity_locked_room(email)
            if locked:
                return locked
    except Exception:
        return None
    return None


def agent_visible_room(locked_room: Optional[str], source: str) -> Optional[str]:
    """Room scope for agent signal/pending. Wife's key is locked to wife; lee's Muse is locked to lee when ROOM_API_KEYS is set."""
    if isinstance(locked_room, str):
        return locked_room
    if source == "muse" and has_room_keys():
        return DEFAULT_ROOM
    return None


def make_session_token(email: str) -> str:
    # jti: 같은 계정이 같은 순간에 로그인해도 기기마다 토큰이 달라야 그 기기만 로그아웃할 수 있다
    payload = {"email": email, "exp": int(time.time()) + SESSION_TTL_SECONDS, "jti": secrets.token_hex(8)}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(session_secret(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def _session_key(authorization: str) -> str:
    """토큰을 그대로 저장하지 않으려고 서명 부분의 해시만 쓴다."""
    return hashlib.sha256(authorization.rsplit(".", 1)[-1].strip().encode()).hexdigest()


def session_revoked(authorization: str) -> bool:
    return _session_key(authorization) in (db.store.state.get("revoked_sessions") or {})


def require_session(authorization: str = Header(default="")) -> str:
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="로그인이 필요합니다")
    token = authorization.removeprefix("Bearer ").strip()
    try:
        body, sig = token.rsplit(".", 1)
    except ValueError:
        raise HTTPException(status_code=401, detail="세션 토큰 형식 오류")
    expected = hmac.new(session_secret(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(status_code=401, detail="세션 토큰 검증 실패")
    try:
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, json.JSONDecodeError):
        raise HTTPException(status_code=401, detail="세션 토큰 해석 실패")
    if payload.get("exp", 0) < time.time():
        raise HTTPException(status_code=401, detail="세션 만료")
    if session_revoked(authorization):
        raise HTTPException(status_code=401, detail="로그아웃한 세션입니다")
    email = payload.get("email", "").lower()
    if email not in allowed_emails() and email not in room_owner_emails():
        raise HTTPException(status_code=403, detail="허용되지 않은 계정")
    return payload["email"]


def room_api_keys() -> dict[str, str]:
    """Parse ROOM_API_KEYS='wife:secret1,guest:secret2' -> {'wife': 'secret1', ...}."""
    out: dict[str, str] = {}
    for entry in env("ROOM_API_KEYS").split(","):
        if ":" not in entry:
            continue
        room_raw, key = entry.split(":", 1)
        room = normalize_room(room_raw)
        key = key.strip()
        if room and key:
            out[room] = key
    return out


def room_by_email_map() -> dict[str, str]:
    """ROOM_BY_EMAIL 환경변수 + 동적 방 소유자 이메일을 합친 매핑."""
    out: dict[str, str] = {}
    for room, info in dynamic_rooms().items():
        em = ((info or {}).get("owner_email") or "").strip().lower()
        if em:
            out[em] = normalize_room(room)
    for entry in env("ROOM_BY_EMAIL").split(","):
        if ":" not in entry:
            continue
        em, room_raw = entry.split(":", 1)
        em = em.strip().lower()
        if em:
            out[em] = normalize_room(room_raw)
    return out


def room_owner_emails() -> set[str]:
    return set(room_by_email_map().keys())


def identity_parts(identity: str) -> tuple[Optional[str], str, Optional[str]]:
    """신원 문자열 → (방, 역할, 비서). 역할: admin|owner|agent|legacy|session."""
    if identity.startswith("room:"):
        parts = identity.split(":")
        room = normalize_room(parts[1]) if len(parts) > 1 else DEFAULT_ROOM
        role = parts[2] if len(parts) > 2 else "legacy"
        source = parts[3] if len(parts) > 3 else None
        return room, role, source
    if identity == "agent":
        return None, "admin", None
    return None, "session", None


def identity_locked_room(identity: str) -> Optional[str]:
    """이 신원이 한 방에 잠겨 있으면 그 방, 관리자(공유 키/대표 계정)면 None."""
    room, _role, _source = identity_parts(identity)
    if room is not None:
        return room
    if identity == "agent":
        return None
    em = identity.strip().lower()
    mapping = room_by_email_map()
    if em in mapping:
        return mapping[em]
    allowed = [e.strip().lower() for e in env("ALLOWED_EMAILS").split(",") if e.strip()]
    if allowed and em != allowed[0]:
        return normalize_room(em.split("@", 1)[0])
    return None


def room_for_identity(identity: str, requested_room: Optional[str] = None) -> str:
    """Resolve the effective room for a logged-in user/key. Non-primary accounts are strictly locked to their own room."""
    room, _role, _source = identity_parts(identity)
    if room is not None:
        return room
    if identity != "agent":
        em = identity.strip().lower()
        mapping = room_by_email_map()
        if em in mapping:
            return mapping[em]
        allowed = [e.strip().lower() for e in env("ALLOWED_EMAILS").split(",") if e.strip()]
        if allowed and em != allowed[0]:
            return normalize_room(em.split("@", 1)[0])
    if requested_room is not None:
        return normalize_room(requested_room)
    return DEFAULT_ROOM


def require_owner_identity(identity: str) -> None:
    """사람 행동(지시·승인·종료·비우기 등)은 비서 키로 할 수 없다.

    legacy 방 키와 관리자 키, 로그인 세션은 하위 호환으로 허용한다.
    """
    _room, role, _source = identity_parts(identity)
    if role == "agent":
        raise HTTPException(
            status_code=403,
            detail="비서 키로는 소유자 행동을 할 수 없습니다")


def require_session_or_api_key(
    authorization: str = Header(default=""),
    x_api_key: str = Header(default=""),
) -> str:
    ident = key_identity(x_api_key)
    if ident is not None:
        if ident["role"] == "admin":
            return "agent"
        suffix = "" if ident["role"] == "legacy" else f":{ident['role']}"
        if ident.get("source"):
            suffix += f":{ident['source']}"
        return f"room:{ident['room']}{suffix}"
    return require_session(authorization)


def require_admin(
    authorization: str = Header(default=""),
    x_api_key: str = Header(default=""),
) -> str:
    """관리자 인증: 공유 관리자 키(RELAY_SHARED_KEY) 또는 대표 관리자 구글 세션만 허용."""
    if x_api_key:
        ident = key_identity(x_api_key)
        if ident is None:
            raise HTTPException(status_code=401, detail="API 키 인증 실패")
        if ident["role"] != "admin" or not is_admin_key(x_api_key):
            raise HTTPException(status_code=403, detail="관리자만 방을 관리할 수 있습니다")
        return "agent"
    if authorization.startswith("Bearer "):
        email = require_session(authorization)
        if identity_locked_room(email) is not None:
            raise HTTPException(status_code=403, detail="관리자만 방을 관리할 수 있습니다")
        return email
    raise HTTPException(status_code=401, detail="관리자 인증이 필요합니다")
