"""상수와, 상태를 쓰지 않는 작은 함수. 다른 모듈이 함께 쓴다."""

import os
import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Optional

AGENTS = ("muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity")
NAMES = {"web": "대표님", "muse": "졸리", "pickle": "피클", "rok": "록비서",
         "click": "클릭", "butjjang": "붓짱", "bird": "버드", "gemini": "제미나이",
         "claude": "클로드", "gpt": "챗지피티", "nabdori": "납돌이", "antigravity": "안티그래비티"}
MAX_TURNS = 999
DEFAULT_TURNS = {"free": 999, "round": 999}
MAX_ITEMS = 1000
SESSION_TTL_SECONDS = 24 * 60 * 60
KST = timezone(timedelta(hours=9))

# 첨부 크기 상한 (무료 DB 0.5GB 보호)
MB = 1024 * 1024
ATTACHMENT_LIMITS = {"image": 10 * MB, "video": 50 * MB, "file": 20 * MB}
ATTACHMENT_TOTAL_LIMIT = 400 * MB  # 전체 첨부 합계 상한
MAX_ATTACHMENTS_PER_MESSAGE = 10

MENTION_PATTERNS = {
    "muse": re.compile(r"@(졸리|뮤즈|muse)\b", re.IGNORECASE),
    "pickle": re.compile(r"@(피클|pickle)\b", re.IGNORECASE),
    "rok": re.compile(r"@(록비서|rok)\b", re.IGNORECASE),
    "click": re.compile(r"@(클릭|click)\b", re.IGNORECASE),
    "butjjang": re.compile(r"@(붓짱|butjjang)\b", re.IGNORECASE),
    "bird": re.compile(r"@(버드|bird)\b", re.IGNORECASE),
    "gemini": re.compile(r"@(제미나이|gemini)\b", re.IGNORECASE),
    "claude": re.compile(r"@(클로드|claude)\b", re.IGNORECASE),
    "gpt": re.compile(r"@(챗지피티|gpt|chatgpt)\b", re.IGNORECASE),
    "nabdori": re.compile(r"@(납돌이|nabdori)\b", re.IGNORECASE),
    "antigravity": re.compile(r"@(안티그래비티|안티|antigravity)\b", re.IGNORECASE),
}


ALL_MENTION_PATTERN = re.compile(r"@(전체|모두|all)\b", re.IGNORECASE)
CORE_ALL_AGENTS = ("muse", "gemini", "claude", "antigravity")
DEFAULT_ROOM = "lee"
DEFAULT_SESSION_ID = "default"
DEFAULT_SESSION_TITLE = "기본 회의실"


def _clean_id(raw: str, limit: int) -> str:
    return re.sub(r"[^a-z0-9_-]", "", raw.strip().lower())[:limit]


# 피드 한 번에 수천 번 불린다. 짧은 값만 기억해서, 요청에 실린 긴 글자가 메모리에 쌓이지 않게 한다.
_clean_short_id = lru_cache(maxsize=2048)(_clean_id)


def _normalize_id(raw: Optional[str], limit: int) -> str:
    raw = raw or ""
    return _clean_short_id(raw, limit) if len(raw) <= 64 else _clean_id(raw, limit)


def normalize_room(room: Optional[str]) -> str:
    return _normalize_id(room, 32) or DEFAULT_ROOM


def item_room(obj: Optional[dict]) -> str:
    if not isinstance(obj, dict):
        return DEFAULT_ROOM
    return normalize_room(obj.get("room"))


def normalize_session_id(session_id: Optional[str]) -> str:
    return _normalize_id(session_id, 40) or DEFAULT_SESSION_ID


def item_session_id(obj: Optional[dict]) -> str:
    if not isinstance(obj, dict):
        return DEFAULT_SESSION_ID
    return normalize_session_id(obj.get("session_id"))


def find_mentions(text: str) -> list[str]:
    found = [a for a in AGENTS if MENTION_PATTERNS[a].search(text or "")]
    if ALL_MENTION_PATTERN.search(text or ""):
        for a in CORE_ALL_AGENTS:
            if a not in found:
                found.append(a)
    return found


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


_warned_session_secret = False


def session_secret() -> bytes:
    """로그인 토큰·첨부 링크 서명 키.

    SESSION_SECRET이 없으면 예전처럼 RELAY_SHARED_KEY를 쓰는데, 그러면 공용 키를 가진
    누구나 아무 이메일의 로그인 토큰을 만들 수 있다. 바꾸면 기존 로그인과 예전 첨부
    링크가 한 번 끊기므로 자동으로 바꾸지 않고 경고만 남긴다.
    """
    global _warned_session_secret
    secret = env("SESSION_SECRET")
    if not secret:
        if not _warned_session_secret:
            _warned_session_secret = True
            print("[경고] SESSION_SECRET이 없어 RELAY_SHARED_KEY로 로그인 토큰을 서명합니다. "
                  "공용 키를 가진 쪽이 로그인 토큰을 만들 수 있으니 SESSION_SECRET을 따로 넣어 주세요.",
                  flush=True)
        secret = env("RELAY_SHARED_KEY")
    return secret.encode()


def env_int(name: str, default: int) -> int:
    try:
        return max(1, int(env(name, str(default))))
    except ValueError:
        return default


def kst_day() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d")
