"""AI 비서실 릴레이 서버.

대표님(web)과 비서 11명(muse, pickle, rok, click, butjjang, bird, gemini, claude, gpt, nabdori, antigravity)이 한 방에서 대화하는 중계 서버.
회의 방식은 자유 토론(free, 기본)과 순서제(round)를 지원한다.
자유 토론: 지시가 선택된 비서 전원에게 전달되고, 각 비서는 답하거나
패스할 수 있다. 지목(@졸리 등) 우선 전달, 연속 발언 차단, 합의·상한 종료.

- 에이전트 API(signal/pending/reply/claim/agent-feed/agent-message/conclusion): X-API-Key 헤더 인증 (RELAY_SHARED_KEY)
  conclusion은 회의 결론 카드(결정된 것/보류된 것/담당자/승인 필요 여부) 기록용.
  pending 응답에는 최근 대화 맥락(context, 최근 20개)이 함께 실린다.
  agent-message는 pending 없이 비서가 먼저 발언할 때 쓴다(대표님 초대 인사 등).
- 대시보드 API(send/feed/ack/extend/end/clear/summarize): Google 로그인 후 발급된 세션 토큰 인증
- 첨부 파일(upload/attachment): 사진 10MB·영상 50MB·일반 파일 20MB 상한.
  원본은 Neon Postgres attachments 테이블(bytea)에 영구 저장하고,
  대표님 세션·비서 API 키·첨부별 서명 토큰 중 하나로만 서빙한다.
  Render 디스크에는 저장하지 않는다(재배포 시 유실).
- 상태 저장: DATABASE_URL 있으면 Neon Postgres(영구), 없으면 JSON 파일 폴백
- 비밀값은 전부 환경변수. 코드·채팅에 평문 금지.
"""

import asyncio
import base64
import contextlib
import difflib
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import threading
import time
import uuid
import zipfile
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Literal, Optional, Union

import httpx
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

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


_APPROVAL_WAIT_MARKERS = (
    "로컬 작업 승인 대기",
    "승인 · 바로 실행",
    "권한 승인이 필요합니다",
    "진행해도 괜찮을지",
)


def _is_waiting_for_user_approval(text: str) -> bool:
    body = text or ""
    return any(m in body for m in _APPROVAL_WAIT_MARKERS)


def _normalize_reply_text(text: str) -> str:
    cleaned = re.sub(r"[\W_]+", "", (text or "").lower())
    return cleaned


def is_repeated_reply(source: str, reply_text: str, exclude_id: str, room: Optional[str] = None) -> bool:
    """Return True if `source` already gave the same or near-duplicate substantive reply recently."""
    norm = _normalize_reply_text(reply_text)
    if len(norm) < 6:
        return False
    cur_approval = _is_waiting_for_user_approval(reply_text)
    target_room = normalize_room(room) if room is not None else None
    recent = store.state["items"][-60:]
    seen_user_msg = False
    for prev in reversed(recent):
        if prev.get("id") == exclude_id:
            continue
        if target_room is not None and item_room(prev) != target_room:
            continue
        if prev.get("source") == "web":
            seen_user_msg = True
            continue
        if prev.get("source") != source or prev.get("status") != "done" or prev.get("passed"):
            continue
        if prev.get("kind") not in (None, "chat"):
            continue
        prev_reply = prev.get("reply") or ""
        prev_norm = _normalize_reply_text(prev_reply)
        if prev_norm == norm:
            return True
        if not seen_user_msg:
            if cur_approval and _is_waiting_for_user_approval(prev_reply):
                return True
            if len(norm) >= 24 and len(prev_norm) >= 24:
                if difflib.SequenceMatcher(None, prev_norm[:500], norm[:500]).ratio() >= 0.78:
                    return True
    return False


def append_repeat_confirmation(source: str, meeting: Optional[dict], room: Optional[str] = None) -> dict:
    """Record a visible confirmation card asking the user when an agent repeats the same answer 2+ times."""
    name = NAMES.get(source, source)
    notice = new_item(
        source=source,
        kind="conclusion",
        status="done",
        acked=False,
        room=normalize_room(room) if room else item_room(meeting),
        meeting_id=meeting["meeting_id"] if meeting else None,
        topic=meeting["topic"] if meeting else None,
        participants=meeting["participants"] if meeting else [source],
        agenda_id=meeting.get("agenda_id") if meeting else None,
        conclusion={
            "decided": [],
            "held": [f"{name}가 같은 답변을 2번 이상 반복해 자동 진행을 잠시 멈췄습니다."],
            "owners": [name],
            "approval_needed": f"{name}의 같은 답변이 반복됐어요. 계속 진행할지, 방향을 바꿀지 대표님이 알려주세요.",
        },
    )
    store.state["items"].append(notice)
    return notice


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def allowed_emails() -> set[str]:
    return {e.strip().lower() for e in env("ALLOWED_EMAILS").split(",") if e.strip()}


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


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# store.version은 켤 때마다 1부터 센다. 재시작 전과 번호가 겹쳐 앱이 옛 피드를 새것으로 알지 않게 ETag에 붙인다.
_BOOT_ID = secrets.token_hex(4)


# ---------------------------------------------------------------- 상태 저장

def _empty_state() -> dict:
    return {"items": [], "meetings": {}, "agendas": [], "rooms": {},
            "agent_status": {}, "agent_usage": {},
            "cleared_before_seq": 0, "cleared_at": None, "next_seq": 1,
            "guide_downloads": {"total": 0, "days": {}}}


def env_int(name: str, default: int) -> int:
    try:
        return max(1, int(env(name, str(default))))
    except ValueError:
        return default


# 마지막으로 전체를 훑은 items 목록과 그때의 길이. 피드 한 번에 여러 번 불려도 한 번만 훑는다.
_ensured_items: tuple[Optional[list], int] = (None, -1)


def _ensure_state(state: dict) -> dict:
    """기존 저장 데이터 마이그레이션. 원본은 보존하고 새 필드만 채운다."""
    state.setdefault("items", [])
    state.setdefault("meetings", {})
    state.setdefault("agendas", [])
    # 멀티룸 레지스트리: {room: {key_hash, owner_email, created_at}}
    # 방 키 원문은 저장하지 않고 sha256 해시만 둔다.
    if not isinstance(state.get("rooms"), dict):
        state["rooms"] = {}
    # 비서 상태: {room: {source: {status, reset_at, updated_at}}}
    if not isinstance(state.get("agent_status"), dict):
        state["agent_status"] = {}
    # 모델 사용량: {room: {source: {today, this_month, limits, limits_at, updated_at}}}
    if not isinstance(state.get("agent_usage"), dict):
        state["agent_usage"] = {}
    state.setdefault("sessions_by_room", {})
    # 마지막으로 연 세션: {room: {session_id, device_id, platform, at}}
    if not isinstance(state.get("active_session"), dict):
        state["active_session"] = {}
    # Coding ON/OFF: {room: {on, target, repo, new_project, device_id, platform, at, rev}}
    if not isinstance(state.get("coding_mode"), dict):
        state["coding_mode"] = {}
    if not isinstance(state.get("push_subs"), list):
        state["push_subs"] = []
    # 로그아웃한 로그인 토큰: {서명의 sha256: 원래 만료 시각}
    if not isinstance(state.get("revoked_sessions"), dict):
        state["revoked_sessions"] = {}
    if not isinstance(state.get("room_policies"), dict):
        state["room_policies"] = {}
    if not isinstance(state.get("room_skills"), dict):
        state["room_skills"] = {}
    if not isinstance(state.get("room_nicknames"), dict):
        state["room_nicknames"] = {}
    if not isinstance(state.get("deleted_artifacts"), dict):
        state["deleted_artifacts"] = {}
    state.setdefault("cleared_by_session", {})
    state.setdefault("cleared_before_seq", 0)
    state.setdefault("cleared_at", None)
    # 설치 가이드 PDF 다운로드 카운터(공개 집계). 기존 저장 데이터에는 없을 수 있다.
    downloads = state.setdefault("guide_downloads", {"total": 0, "days": {}})
    if not isinstance(downloads, dict):
        downloads = state["guide_downloads"] = {"total": 0, "days": {}}
    try:
        downloads["total"] = int(downloads.get("total") or 0)
    except (TypeError, ValueError):
        downloads["total"] = 0
    if not isinstance(downloads.get("days"), dict):
        downloads["days"] = {}
    global _ensured_items
    items = state["items"]
    count = len(items)
    if not state.get("next_seq") or _ensured_items[0] is not items or _ensured_items[1] != count:
        next_seq = state.get("next_seq") or 1
        for idx, item in enumerate(items, start=1):
            item.setdefault("seq", idx)
            item.setdefault("display_seq", item["seq"])
            item.setdefault("reply_to", None)
            item.setdefault("reply_quote", None)
            item.setdefault("agenda_id", None)
            item.setdefault("attachments", [])
            item.setdefault("session_id", DEFAULT_SESSION_ID)
            next_seq = max(next_seq, item["display_seq"] + 1, item["seq"] + 1)
        # 피드는 잠금 없이 여기로 온다. 훑는 사이 다른 요청이 올린 번호를 낮추면 같은 번호가 두 번 나간다.
        if next_seq > (state.get("next_seq") or 0):
            state["next_seq"] = next_seq
        _ensured_items = (items, count)
    for agenda in state["agendas"]:
        agenda.setdefault("status", "waiting")
        agenda.setdefault("meeting_id", None)
        agenda.setdefault("invitees", [])
        # 목록에서 지우기(soft delete): 데이터는 보존하고 표시만 숨긴다
        agenda.setdefault("hidden", False)
        agenda.setdefault("hidden_at", None)
    return state


def _trim(state: dict) -> None:
    """방별 상한 초과 시 오래된 done+acked부터 정리. pending은 절대 지우지 않는다.

    한 방의 대화가 다른 방 항목을 밀어내지 않도록 방 단위로 센다.
    """
    by_room: dict[str, list[dict]] = {}
    for i in state["items"]:
        by_room.setdefault(item_room(i), []).append(i)
    max_items = env_int("ROOM_MAX_ITEMS", MAX_ITEMS)
    drop_ids = set()
    for room_items in by_room.values():
        if len(room_items) > max_items:
            removable = [i for i in room_items
                         if i["status"] == "done" and i.get("acked")]
            excess = len(room_items) - max_items
            drop_ids.update(i["id"] for i in removable[:excess])
    if drop_ids:
        state["items"] = [i for i in state["items"] if i["id"] not in drop_ids]


class FileStore:
    """JSON 파일 원자적 저장 (DATABASE_URL 없을 때 폴백)."""

    backend = "file"

    def __init__(self, path: str):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.version = 1
        self._backup_day = ""
        self._backup_retry_at = 0.0
        self.backup_dir = self.path.parent / "backups"
        self.state = _empty_state()
        if self.path.exists() or self._backups():
            try:
                self.state = self._load(self.path)
            except (ValueError, OSError) as exc:
                # 빈 상태로 시작하면 다음 저장이 남은 데이터까지 덮어쓴다. 멈추고 복구 방법을 알린다.
                backup = next((b for b in reversed(self._backups()) if self._readable(b)), None)
                hint = f"최근 백업: {backup}" if backup else "백업 없음"
                raise RuntimeError(
                    f"대화 저장 파일을 읽을 수 없어 시작을 멈췄습니다: {self.path} ({exc}). "
                    f"{hint}. 먼저 서비스를 멈추고(stop), 원본을 다른 이름으로 옮기고 백업을 {self.path}로 복사한 뒤 시작하세요. "
                    f"빈 방으로 새로 시작하려면 {self.backup_dir} 폴더도 옮기세요."
                ) from exc
        _ensure_state(self.state)

    def _backups(self) -> list[Path]:
        return sorted(self.backup_dir.glob(f"{self.path.stem}-????-??-??.json"))

    @staticmethod
    def _load(path: Path) -> dict:
        """읽어서 쓸 수 있는 상태를 돌려준다. 내용이 깨졌으면 ValueError."""
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if not (isinstance(state, dict) and isinstance(state.get("items", []), list)
                    and isinstance(state.get("meetings", {}), dict)):
                raise ValueError("형식이 다름")
            return _ensure_state(state)
        except (TypeError, AttributeError, KeyError, RecursionError) as exc:
            raise ValueError(f"형식이 다름: {exc}") from exc

    def _readable(self, path: Path) -> bool:
        try:
            self._load(path)
            return True
        except (ValueError, OSError):
            return False

    def _backup_daily(self) -> None:
        """그날(KST) 첫 저장 직전의 파일을 하루 한 번 남긴다. 실패해도 대화 저장은 계속한다."""
        today = kst_day()
        if self._backup_day == today or time.time() < self._backup_retry_at:
            return
        target = self.backup_dir / f"{self.path.stem}-{today}.json"
        tmp = target.with_suffix(".tmp")
        try:
            if self.path.exists() and not target.exists():
                if not self._readable(self.path):
                    raise OSError("지금 저장 파일이 깨져 있어 백업하지 않음")
                self.backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                # 백업 때문에 디스크가 차서 대화 저장이 막히지 않게 여유가 있을 때만 남긴다
                if shutil.disk_usage(self.backup_dir).free < self.path.stat().st_size * 5:
                    raise OSError("디스크 여유 공간 부족")
                shutil.copyfile(self.path, tmp)
                tmp.chmod(0o600)
                tmp.replace(target)
                for old in self._backups()[:-env_int("STATE_BACKUP_DAYS", 14)]:
                    old.unlink()
            self._backup_day = today
        except OSError as exc:
            self._backup_retry_at = time.time() + 3600
            print(f"[경고] 대화 백업 실패(1시간 뒤 다시 시도): {exc}", flush=True)
            with contextlib.suppress(OSError):
                tmp.unlink()

    def save(self, notify: bool = True) -> None:
        _ensure_state(self.state)
        _trim(self.state)
        tmp = self.path.with_suffix(".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")
        self._backup_daily()
        tmp.replace(self.path)
        if notify:
            self.version += 1
            event_hub.notify("state")
            cloud_responder.trigger()


class PostgresStore:
    """Neon Postgres 단일 행 JSONB 저장. 재배포·재시작해도 대화가 남는다.

    state(id=1, data jsonb, updated_at) 한 행에 전체 상태를 upsert한다.
    단일 인스턴스 전제: 프로세스 내 lock이 쓰기를 직렬화하고,
    upsert 자체가 원자적이라 중간 상태가 저장되지 않는다.
    """

    backend = "postgres"

    def __init__(self, database_url: str):
        import psycopg  # 지연 임포트: 파일 폴백 시 패키지 없어도 동작
        from psycopg.types.json import Jsonb

        self._psycopg = psycopg
        self._Jsonb = Jsonb
        self.url = database_url
        self.lock = threading.Lock()
        self.version = 1
        self._conn = None
        self.state = _empty_state()
        conn = self._get_conn()
        conn.execute(
            "CREATE TABLE IF NOT EXISTS state ("
            "id integer PRIMARY KEY, "
            "data jsonb NOT NULL, "
            "updated_at timestamptz NOT NULL DEFAULT now())"
        )
        row = conn.execute("SELECT data FROM state WHERE id = 1").fetchone()
        if row and isinstance(row[0], dict):
            self.state = row[0]
        _ensure_state(self.state)

    def _connect(self):
        return self._psycopg.connect(self.url, autocommit=True, connect_timeout=10)

    def _get_conn(self):
        if self._conn is None or getattr(self._conn, "closed", True):
            self._conn = self._connect()
        return self._conn

    def _reset_conn(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def save(self, notify: bool = True) -> None:
        _ensure_state(self.state)
        _trim(self.state)
        sql = (
            "INSERT INTO state (id, data, updated_at) VALUES (1, %s, now()) "
            "ON CONFLICT (id) DO UPDATE "
            "SET data = EXCLUDED.data, updated_at = now()"
        )
        params = (self._Jsonb(self.state),)
        try:
            self._get_conn().execute(sql, params)
        except Exception:
            # Reconnect once if Neon idle-closed the pooled TCP/TLS socket
            self._reset_conn()
            self._get_conn().execute(sql, params)
        if notify:
            self.version += 1
            event_hub.notify("state")
            cloud_responder.trigger()


class EventHub:
    """Thread-safe in-memory SSE fan-out hub for sub-100ms push updates."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
        self._seq = 0

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=32)
        with self._lock:
            self._subs.add((loop, q))
        return q

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, q: asyncio.Queue) -> None:
        with self._lock:
            self._subs.discard((loop, q))

    def notify(self, kind: str = "state") -> None:
        with self._lock:
            self._seq += 1
            payload = {"seq": self._seq, "kind": kind, "at": now_iso()}
            subs = list(self._subs)
        for loop, q in subs:
            def _push(queue=q, msg=payload):
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    queue.put_nowait(msg)
                except asyncio.QueueFull:
                    pass
            try:
                loop.call_soon_threadsafe(_push)
            except RuntimeError:
                pass


event_hub = EventHub()

CLOUD_SENSITIVE_RE = re.compile(
    r"(메일|이메일|전송|결제|송금|이체|구매|삭제|지워|게시|포스팅|예약|비밀번호|패스워드|토큰|api\s*키|계좌|주민번호)",
    re.IGNORECASE,
)
CLOUD_PERSONAS = {
    "gemini": "제미나이(Gemini). 맡은 일은 자료 찾기와 요약, 긴 문서와 영상 살펴보기, 다른 비서의 답 검토",
    "antigravity": "안티그래비티(Antigravity). 맡은 일은 빠른 조율, 구현 아이디어 정리, 기술 검토",
}


class CloudResponder:
    """24/7 in-process cloud responder for agents configured in CLOUD_AGENTS when GEMINI_API_KEY is set."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self.last_error: Optional[str] = None
        self.last_model: Optional[str] = None

    def enabled_agents(self) -> list[str]:
        if not env("GEMINI_API_KEY"):
            return []
        raw = env("CLOUD_AGENTS", "gemini,antigravity")
        return [a.strip() for a in raw.split(",") if a.strip() in CLOUD_PERSONAS]

    def trigger(self) -> None:
        agents = self.enabled_agents()
        if not agents:
            return
        threading.Thread(target=self._dispatch, args=(agents,), daemon=True).start()

    def _dispatch(self, agents: list[str]) -> None:
        to_run: list[tuple[str, dict]] = []
        with store.lock:
            for item in store.state["items"]:
                if item.get("status") != "pending":
                    continue
                # 서버 API 키로 답하는 클라우드 응답자는 기본 방과
                # 환경변수로 설정한 방까지만. 동적 발급 방은 각자
                # 비서 세션이 답한다(남의 방에 서버 키로 답하지 않음).
                if item_room(item) in dynamic_rooms():
                    continue
                src = item.get("source")
                if src not in agents:
                    continue
                item_id = item.get("id") or ""
                with self._lock:
                    if item_id in self._in_flight:
                        continue
                    self._in_flight.add(item_id)
                to_run.append((src, dict(item)))
        for src, item in to_run:
            t = threading.Thread(target=self._handle_one, args=(src, item), daemon=True)
            t.start()

    def _model_candidates(self) -> list[str]:
        custom = env("CLOUD_GEMINI_MODEL")
        base = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"]
        if custom and custom not in base:
            return [custom, *base]
        if custom:
            return [custom, *[m for m in base if m != custom]]
        return base

    def _call_gemini(self, source: str, item: dict, ctx_lines: list[str]) -> Optional[str]:
        api_key = env("GEMINI_API_KEY")
        if not api_key:
            return None
        system = (
            f"너는 AI 비서실에 참여 중인 비서 '{CLOUD_PERSONAS[source]}'이다.\n"
            "규칙: 1) 한국어로 짧고 다정하게(2~4문장) 답하고 근거를 짧게 적어라. "
            "2) 메일·결제·삭제·게시·예약·민감 정보 요청은 절대 자동 실행하지 말고 사용자 확인을 요청해라. "
            "3) 코드블록으로 전체를 감싸지 말고 채팅방에 바로 올릴 자연스러운 문장으로 답해라."
        )
        parts = []
        if ctx_lines:
            parts.append("최근 대화:\n" + "\n".join(ctx_lines[-6:]))
        if item.get("topic"):
            parts.append(f"회의 주제: {item['topic']}")
        parts.append("답할 내용:\n" + str(item.get("message") or ""))
        user_prompt = "\n\n".join(parts)
        for model in self._model_candidates():
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                with httpx.Client(timeout=30.0) as hc:
                    resp = hc.post(
                        url,
                        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                        json={
                            "systemInstruction": {"parts": [{"text": system}]},
                            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                        },
                    )
                if resp.status_code != 200:
                    err = f"{source}/{model}: HTTP {resp.status_code}"
                    self.last_error = err
                    print(f"[cloud-responder] {err}: {resp.text[:180]}", flush=True)
                    continue
                data = resp.json()
                cands = data.get("candidates") or [{}]
                p_list = (cands[0].get("content") or {}).get("parts") or []
                text = "".join(str(x.get("text") or "") for x in p_list if not x.get("thought")).strip()
                if text:
                    self.last_model = model
                    self.last_error = None
                    return text[:1500]
            except Exception as exc:
                self.last_error = f"{source}/{model}: {type(exc).__name__}"
                print(f"[cloud-responder] {self.last_error}: {exc}", flush=True)
        return None

    def _handle_one(self, source: str, item: dict) -> None:
        item_id = item["id"]
        try:
            msg = str(item.get("message") or "")
            mentioned = find_mentions(msg)
            if mentioned and source not in mentioned and source not in (item.get("mentioned") or []):
                chat_reply(ReplyIn(id=item_id, **{"pass": True}), ident={"room": None, "role": "admin", "source": None})
                return
            if CLOUD_SENSITIVE_RE.search(msg):
                chat_reply(ReplyIn(
                    id=item_id,
                    reply="메일·결제·삭제·게시·예약이나 민감 정보가 포함된 요청은 바로 실행하지 않아요. 진행해도 괜찮을지 한 번만 확인해 주세요! (근거: 비서실 안전 규칙)",
                ), ident={"room": None, "role": "admin", "source": None})
                return
            if item.get("meeting_id") and item.get("mode") == "free":
                try:
                    claim = chat_claim(ClaimIn(meeting_id=item["meeting_id"], source=source), ident={"room": None, "role": "admin", "source": None})
                    if claim.get("position", 1) > 1 and source not in (item.get("mentioned") or []):
                        # Wait cleanly until position 1 finishes and triggers next dispatch.
                        return
                except Exception as exc:
                    self.last_error = f"{source}/claim: {exc}"
                    return
            ctx = recent_context(agenda_id=item.get("agenda_id"), room=item_room(item))
            ctx_lines = [f"- {c.get('name', '?')}: {str(c.get('text') or '')[:180]}" for c in ctx]
            reply_text = self._call_gemini(source, item, ctx_lines)
            if reply_text:
                chat_reply(ReplyIn(id=item_id, reply=reply_text), ident={"room": None, "role": "admin", "source": None})
        except Exception as exc:
            self.last_error = f"{source}/handle: {type(exc).__name__}: {str(exc)[:120]}"
            print(f"[cloud-responder] {self.last_error}", flush=True)
        finally:
            with self._lock:
                self._in_flight.discard(item_id)


cloud_responder = CloudResponder()


from sqlite_store import SQLiteStore  # noqa: E402


def _store_notify() -> None:
    event_hub.notify("state")
    cloud_responder.trigger()


def make_store():
    database_url = env("DATABASE_URL")
    if database_url:
        try:
            return PostgresStore(database_url)
        except Exception as exc:  # 연결 실패 시 서비스 중단 대신 파일 폴백
            print(f"[경고] Postgres 연결 실패, 파일 저장으로 폴백: {exc}")
    state_path = env("STATE_PATH", "/tmp/ai-office-state.json")
    backend = env("STATE_BACKEND", "").strip().lower()
    if backend == "sqlite" or state_path.lower().endswith(".db"):
        db_path = Path(state_path) if state_path.lower().endswith(".db") else Path(state_path).with_suffix(".db")
        legacy_json = Path(state_path) if not state_path.lower().endswith(".db") else db_path.with_suffix(".json")
        return SQLiteStore(
            db_path,
            legacy_json_path=legacy_json,
            ensure_state_fn=_ensure_state,
            trim_fn=_trim,
            empty_state_fn=_empty_state,
            on_notify=_store_notify,
            backup_days=env_int("STATE_BACKUP_DAYS", 14),
        )
    return FileStore(state_path)


HTML_ARTIFACT_OFFLOAD_RE = re.compile(
    r"```(?:html|htm)(?:[:\s]+([^\n`]+))?\n([\s\S]*?)\n```",
    re.IGNORECASE,
)


def _html_artifact_dir() -> Path:
    base = Path(getattr(store, "path", env("STATE_PATH", "/tmp/ai-office-state.json"))).parent
    return base / "html_artifacts"


def save_offloaded_html(room: str, filename: str, content: str) -> dict:
    """Persist large HTML visualization content in SQLite (or local dir fallback) for lazy loading."""
    norm_room = normalize_room(room)
    art_id = "ha_" + hashlib.sha256(f"{norm_room}:{filename}:{content}".encode("utf-8")).hexdigest()[:20]
    created_at = now_iso()
    if hasattr(store, "save_html_artifact"):
        return store.save_html_artifact(art_id, norm_room, filename, content, created_at)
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
    if hasattr(store, "get_html_artifact"):
        return store.get_html_artifact(artifact_id)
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


store = make_store()

# ---------------------------------------------------------------- 첨부 저장

def attachment_kind(content_type: str) -> str:
    if content_type.startswith("image/"):
        return "image"
    if content_type.startswith("video/"):
        return "video"
    return "file"


def attachment_token(attachment_id: str) -> str:
    """첨부별 서명 토큰. img/video 태그는 헤더를 못 실어 URL 토큰으로 인증한다."""
    return hmac.new(session_secret(), f"attachment:{attachment_id}".encode(),
                    hashlib.sha256).hexdigest()[:32]


def attachment_meta(row: dict) -> dict:
    return {
        "id": row["id"],
        "filename": row["filename"],
        "content_type": row["content_type"],
        "size": row["size"],
        "kind": attachment_kind(row["content_type"]),
        "room": normalize_room(row.get("room")),
        "url": f"/api/chat/attachment/{row['id']}?t={attachment_token(row['id'])}",
    }


class FileAttachments:
    """DATABASE_URL이 없을 때의 첨부 저장. 오라클 서버도 이것을 쓴다.

    STATE_PATH 옆 attachments.json에는 이름·크기 같은 정보만 두고, 내용은 attachments/ 폴더에
    파일로 둔다. 내용까지 JSON에 두면 모든 첨부가 메모리에 올라가고, 하나 올릴 때마다 전부 다시 쓴다.
    예전 방식으로 저장된 항목(JSON 안의 data)은 그대로 읽는다.
    """

    def __init__(self, path: str):
        self.path = Path(path)
        self.lock = threading.Lock()
        self.blob_dir = self.path.parent / "attachments"
        self.rows: dict[str, dict] = {}
        if self.path.exists():
            try:
                self.rows = json.loads(self.path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                self.rows = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.rows, ensure_ascii=False),
                       encoding="utf-8")
        with contextlib.suppress(OSError):
            tmp.chmod(0o600)
        tmp.replace(self.path)

    def _blob(self, attachment_id: str) -> Path:
        # 파일 이름은 해시로 만든다. id에 무엇이 들어 있어도 폴더 밖을 가리킬 수 없다.
        return self.blob_dir / hashlib.sha256(attachment_id.encode()).hexdigest()

    def put(self, row: dict, data: bytes) -> None:
        with self.lock:
            self.blob_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            blob = self._blob(row["id"])
            tmp = blob.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(blob)
            self.rows[row["id"]] = dict(row)
            self._save()

    def get(self, attachment_id: str) -> Optional[tuple[dict, bytes]]:
        row = self.rows.get(attachment_id)
        if row is None:
            return None
        meta = {k: row.get(k) for k in
                ("id", "filename", "content_type", "size", "created_at",
                 "uploaded_by", "room")}
        if "data" in row:
            return meta, base64.b64decode(row["data"])
        try:
            return meta, self._blob(attachment_id).read_bytes()
        except OSError:
            return None

    def meta(self, attachment_id: str) -> Optional[dict]:
        row = self.rows.get(attachment_id)
        if row is None:
            return None
        return {k: row.get(k) for k in
                ("id", "filename", "content_type", "size", "created_at",
                 "uploaded_by", "room")}

    def total_size(self) -> int:
        return sum(r["size"] for r in self.rows.values())

    def room_size(self, room: str) -> int:
        return sum(r["size"] for r in self.rows.values()
                   if normalize_room(r.get("room")) == normalize_room(room))

    def delete(self, attachment_id: str) -> bool:
        with self.lock:
            if attachment_id not in self.rows:
                return False
            del self.rows[attachment_id]
            self._save()
            with contextlib.suppress(OSError):
                self._blob(attachment_id).unlink()
            return True


class PostgresAttachments:
    """Neon Postgres attachments 테이블. 원본 바이너리(bytea) 영구 저장."""

    def __init__(self, database_url: str):
        import psycopg

        self._psycopg = psycopg
        self.url = database_url
        with self._connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS attachments ("
                "id text PRIMARY KEY, "
                "filename text NOT NULL, "
                "content_type text NOT NULL, "
                "size bigint NOT NULL, "
                "data bytea NOT NULL, "
                "uploaded_by text NOT NULL DEFAULT '', "
                "created_at timestamptz NOT NULL DEFAULT now())"
            )
            conn.execute(
                "ALTER TABLE attachments ADD COLUMN IF NOT EXISTS "
                "room text NOT NULL DEFAULT 'lee'")

    def _connect(self):
        return self._psycopg.connect(self.url, autocommit=True, connect_timeout=10)

    def put(self, row: dict, data: bytes) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO attachments "
                "(id, filename, content_type, size, data, uploaded_by, room) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (row["id"], row["filename"], row["content_type"],
                 row["size"], data, row["uploaded_by"],
                 normalize_room(row.get("room"))),
            )

    def get(self, attachment_id: str) -> Optional[tuple[dict, bytes]]:
        with self._connect() as conn:
            found = conn.execute(
                "SELECT id, filename, content_type, size, data, uploaded_by, "
                "created_at, room FROM attachments WHERE id = %s",
                (attachment_id,),
            ).fetchone()
        if found is None:
            return None
        meta = {"id": found[0], "filename": found[1],
                "content_type": found[2], "size": found[3],
                "uploaded_by": found[5], "room": found[7],
                "created_at": found[6].isoformat() if found[6] else None}
        return meta, bytes(found[4])

    def meta(self, attachment_id: str) -> Optional[dict]:
        with self._connect() as conn:
            found = conn.execute(
                "SELECT id, filename, content_type, size, uploaded_by, "
                "created_at, room FROM attachments WHERE id = %s",
                (attachment_id,),
            ).fetchone()
        if found is None:
            return None
        return {"id": found[0], "filename": found[1],
                "content_type": found[2], "size": found[3],
                "uploaded_by": found[4], "room": found[6],
                "created_at": found[5].isoformat() if found[5] else None}

    def total_size(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(size), 0) FROM attachments").fetchone()
        return int(row[0]) if row else 0

    def room_size(self, room: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(size), 0) FROM attachments "
                "WHERE room = %s", (normalize_room(room),)).fetchone()
        return int(row[0]) if row else 0

    def delete(self, attachment_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM attachments WHERE id = %s", (attachment_id,))
            return cur.rowcount > 0


def make_attachments():
    if isinstance(store, PostgresStore):
        try:
            return PostgresAttachments(store.url)
        except Exception as exc:
            print(f"[경고] 첨부 테이블 초기화 실패, 파일 저장으로 폴백: {exc}")
    state_path = Path(env("STATE_PATH", "/tmp/ai-office-state.json"))
    return FileAttachments(str(state_path.with_name("attachments.json")))


attachments_store = make_attachments()


def resolve_attachments(ids: list[str], room: Optional[str] = None) -> list[dict]:
    """첨부 id 목록 검증 후 메타데이터로 변환. 없는 id는 404.

    room이 주어지면 다른 방 첨부는 붙일 수 없다(방 격리).
    """
    if len(ids) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise HTTPException(
            status_code=422,
            detail=f"첨부는 메시지당 최대 {MAX_ATTACHMENTS_PER_MESSAGE}개까지입니다")
    resolved = []
    for attachment_id in ids:
        row = attachments_store.meta(attachment_id)
        if row is None:
            raise HTTPException(status_code=404,
                                detail="첨부 파일을 찾을 수 없음")
        if room is not None and normalize_room(row.get("room")) != normalize_room(room):
            raise HTTPException(status_code=403, detail="다른 방의 첨부 파일입니다")
        resolved.append(attachment_meta(row))
    return resolved


def attachment_context(metas: list[dict]) -> str:
    if not metas:
        return ""
    lines = []
    for m in metas:
        kb = max(1, round(m["size"] / 1024))
        lines.append(f"[첨부] {m['filename']} ({m['kind']}, {kb}KB) {m['url']}")
    return "\n" + "\n".join(lines)

# ---------------------------------------------------------------- 요청 제한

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


# ---------------------------------------------------------------- 인증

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
    _ensure_state(store.state)
    return store.state["rooms"]


def default_room_keys() -> dict:
    """기본 방의 역할 키 해시. {owner_key_hash, agent_keys: {source: hash}}"""
    info = store.state.get("default_room_keys")
    if not isinstance(info, dict):
        info = store.state["default_room_keys"] = {}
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


def agent_status_for(room: Optional[str]) -> dict:
    """방의 비서 상태 {source: {status, reset_at, updated_at}}."""
    if room is None:
        return {}
    _ensure_state(store.state)
    return dict(store.state["agent_status"].get(normalize_room(room)) or {})


# 비서가 마지막으로 signal/pending을 확인한 시각. 자주 바뀌므로 메모리에만 둔다
# (재시작하면 비서가 다시 확인할 때 채워진다). 방 None은 모든 방을 보는 키다.
PRESENCE_IDLE_SECONDS = 360   # 5분 주기로 확인하는 비서까지 포함
PRESENCE_BUSY_SECONDS = 900   # 일감을 받아 가면 답할 때까지 다시 확인하지 않는다
_agent_presence: dict[tuple[Optional[str], str], float] = {}


def note_agent_presence(room: Optional[str], source: str, has_work: bool) -> None:
    window = PRESENCE_BUSY_SECONDS if has_work else PRESENCE_IDLE_SECONDS
    _agent_presence[(room, source)] = time.monotonic() + window


def online_agents(room: str) -> list[str]:
    """지금 이 방의 지시를 받아 갈 수 있는 비서들."""
    now = time.monotonic()
    return sorted({source for (seen_room, source), until in list(_agent_presence.items())
                   if until > now and seen_room in (None, normalize_room(room))})


def feed_agent_status(room: str) -> dict:
    """화면용 비서 상태. 한도 소진 보고가 먼저고, 나머지는 실제 접속 여부를 따른다.

    대화 기록으로 판단하면 답이 아직 없는 새 세션에서 모두 미연결로 보인다.
    """
    online = online_agents(room)
    # 예전에 보고한 ok는 지금 접속해 있을 때만 믿는다
    status = {source: entry for source, entry in agent_status_for(room).items()
              if entry.get("status") != "ok" or source in online}
    for source in online:
        if (status.get(source) or {}).get("status") not in ("ok", "quota_exceeded"):
            status[source] = {"status": "ok", "reset_at": None, "updated_at": None}
    return status


def _usage_iso(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


USAGE_STALE_SECONDS = 36 * 3600


def feed_agent_usage(room: str) -> dict:
    """화면용 모델 사용량. 하루 반 넘게 보고가 없던 것은 빼고, 초기화 시각이 지난 한도는 0%로 보인다."""
    _ensure_state(store.state)
    now = datetime.now(timezone.utc)
    out = {}
    for source, entry in (store.state["agent_usage"].get(normalize_room(room)) or {}).items():
        try:
            updated = datetime.fromisoformat(entry.get("updated_at") or "")
        except ValueError:
            continue
        if (now - updated).total_seconds() > USAGE_STALE_SECONDS:
            continue
        limits = []
        for lim in entry.get("limits") or []:
            reset = lim.get("resets_at")
            if reset:
                try:
                    passed = datetime.fromisoformat(reset) <= now
                except ValueError:
                    continue
                if passed:
                    # 초기화 시각이 지나면 빼지 않고 다 남은 것으로 보여 준다(다음 답에서 새 값이 온다).
                    lim = {**lim, "used_percent": 0.0, "resets_at": None}
            limits.append(lim)
        out[source] = {**entry, "limits": limits}
    return out


def set_agent_status(room: str, source: str, status: str,
                     reset_at: Optional[str] = None) -> dict:
    """비서 상태 기록. 한도 소진으로 새로 바뀌면 방에 고정 문구로 한 번 안내한다.

    store.lock 안에서 호출할 것. 초기화 시각을 모르면 추측하지 않는다.
    """
    _ensure_state(store.state)
    room = normalize_room(room)
    room_status = store.state["agent_status"].setdefault(room, {})
    prev = room_status.get(source) or {}
    entry = {"status": status, "reset_at": reset_at,
             "updated_at": now_iso()}
    room_status[source] = entry
    if status == "quota_exceeded" and (
            prev.get("status") != "quota_exceeded"
            or prev.get("reset_at") != reset_at):
        if reset_at:
            text = (f"사용량 한도가 가득 찼습니다. "
                    f"다음 초기화는 {reset_at}입니다.")
        else:
            text = ("사용량 한도가 가득 찼습니다. "
                    "초기화 시각은 확인되지 않았습니다.")
        store.state["items"].append(new_item(
            message="", source=source, kind="quota_notice", status="done",
            acked=True, reply=text, replied_at=now_iso(), room=room,
            participants=[source]))
    return entry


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
    return _session_key(authorization) in (store.state.get("revoked_sessions") or {})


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



async def verify_google_token(id_token: str) -> dict:
    """Google tokeninfo 엔드포인트로 ID 토큰 검증. 테스트에서 monkeypatch 대상."""
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(
            "https://oauth2.googleapis.com/tokeninfo", params={"id_token": id_token}
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Google 토큰 검증 실패")
    return resp.json()


# ---------------------------------------------------------------- 스키마

class GoogleAuthIn(BaseModel):
    id_token: str


class SendIn(BaseModel):
    message: str = Field(default="", max_length=8000)
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)
    participants: list[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]] = Field(
        default=["muse", "pickle", "rok"], min_length=1
    )
    # free: 자유 토론(발언 수 상한), round: 순서제(턴 수)
    mode: Literal["free", "round"] = "free"
    meeting_turns: Optional[int] = Field(default=None, ge=1, le=MAX_TURNS)
    target: Optional[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]] = None
    # 진행 중 회의에 대표님이 끼어들 때 기존 meeting_id 지정
    meeting_id: Optional[str] = None
    # 말풍선 답글: 원본 메시지 id
    reply_to: Optional[str] = None
    # 회의 시작 시 선택한 안건 id
    agenda_id: Optional[str] = None
    # 방 분리 ID (기본 "lee", 예: "wife")
    room: str = Field(default=DEFAULT_ROOM, max_length=32)
    # 대화 세션 ID (기본 "default")
    session_id: Optional[str] = Field(default=None, max_length=40)
    # 발신자 표시 이름 (비우면 기본 "대표님")
    sender_name: Optional[str] = Field(default=None, max_length=40)
    # True면 @전체 또는 @에이전트로 직접 호출한 비서만 1회 응답하고 자동 연쇄 진행 안 함
    mention_only: bool = False

    @model_validator(mode="after")
    def _message_or_attachment(self):
        if not self.message.strip() and not self.attachments:
            raise ValueError("메시지 또는 첨부 파일이 필요합니다")
        return self


class WaitingTaskIn(BaseModel):
    """비서가 지금 대표님의 승인을 기다리는 작업 하나. 카드 글에 적힌 작업 번호로 찾는다."""
    id: str = Field(pattern=r"^[2-9a-hjkmnp-z]{5}$")
    action: Literal["work", "publish", "merge"]
    scope: str = Field(default="", max_length=200)
    local: bool = False  # 격리 작업 폴더에서 하는 작업


class ReplyIn(BaseModel):
    id: str
    reply: str = Field(default="", max_length=48000)
    reply_to: Optional[str] = None
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)
    consensus: bool = False
    # 자유 토론 패스: 할 말이 없으면 pass=true (reply 비워도 됨)
    pass_: bool = Field(default=False, alias="pass")
    # 이 세션에서 이 비서가 승인을 기다리는 작업 전부. 빈 목록은 "없음", 생략은 "모름"이다.
    waiting: Optional[list[WaitingTaskIn]] = Field(default=None, max_length=4)

    model_config = {"populate_by_name": True}

    @field_validator("waiting", mode="wrap")
    @classmethod
    def _bad_list_must_not_block_the_reply(cls, value, handler):
        try:
            return handler(value)
        except ValidationError:
            return None

    @model_validator(mode="after")
    def _reply_required_unless_pass(self):
        if not self.pass_ and not self.reply.strip() and not self.attachments:
            raise ValueError("패스(pass=true)가 아니면 reply가 필요합니다")
        return self


class ExtendIn(BaseModel):
    meeting_id: str
    add_turns: int = Field(default=4, ge=1, le=MAX_TURNS)


class EndIn(BaseModel):
    meeting_id: str


class CancelIn(BaseModel):
    ids: Optional[list[str]] = None
    session_id: Optional[str] = None


class ClaimIn(BaseModel):
    # meeting_id 또는 item_id 중 하나로 회의 특정
    meeting_id: Optional[str] = None
    item_id: Optional[str] = None
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]


class AckIn(BaseModel):
    ids: list[str] = Field(default_factory=list)


class ConclusionIn(BaseModel):
    """회의 결론 카드. 회의 종료 시 담당 비서가 1장 고정한다."""
    meeting_id: Optional[str] = None
    source: Optional[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]] = None
    decided: list[str] = Field(default_factory=list, max_length=50)
    held: list[str] = Field(default_factory=list, max_length=50)
    owners: dict[str, str] = Field(default_factory=dict)
    approval_needed: Union[bool, str] = False


class AgentMessageIn(BaseModel):
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]
    message: str = Field(default="", max_length=48000)
    reply_to: Optional[str] = None
    session_id: Optional[str] = Field(default=None, max_length=40)
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)


class RoomCreateIn(BaseModel):
    room: str = Field(default="", max_length=32)
    owner_email: Optional[str] = Field(default=None, max_length=200)


class RotateKeyIn(BaseModel):
    # legacy: 역할 분리 전 방 키(기본, 하위 호환), owner: 소유자 키, agent: 비서 공용 키
    role: Literal["legacy", "owner", "agent"] = "legacy"


class AgentKeyIn(BaseModel):
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]


class AgentStatusIn(BaseModel):
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]
    status: Literal["ok", "quota_exceeded", "offline"] = "ok"
    reset_at: Optional[str] = Field(default=None, max_length=64)


class UsageCountsIn(BaseModel):
    calls: int = Field(default=0, ge=0, le=10_000_000)
    input_tokens: int = Field(default=0, ge=0, le=10**12)
    output_tokens: int = Field(default=0, ge=0, le=10**12)


class UsageLimitIn(BaseModel):
    window: Literal["five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet",
                    "primary", "secondary", "daily", "monthly", "other"]
    used_percent: float = Field(ge=0, le=100)
    resets_at: Optional[str] = Field(default=None, max_length=64)


class AgentUsageIn(BaseModel):
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]
    today: UsageCountsIn = Field(default_factory=UsageCountsIn)
    this_month: UsageCountsIn = Field(default_factory=UsageCountsIn)
    limits: list[UsageLimitIn] = Field(default_factory=list, max_length=4)
    limits_at: Optional[str] = Field(default=None, max_length=64)
    # 뮤즈처럼 다른 모델로 답하는 비서: 실제로 쓴 모델의 사용량 줄 이름(그 모델의 한도를 같이 싣는다)
    via: Optional[Literal["claude", "gemini", "antigravity", "gpt"]] = None


class AgendaIn(BaseModel):
    room: Optional[str] = Field(default=None, max_length=32)
    title: str = Field(min_length=1, max_length=300)
    # 안건으로 회의 시작 시 바로 초대할 비서들 (참가자로 켜지고 @지목 전달)
    invitees: list[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]] = Field(default_factory=list)


class AgendaStatusIn(BaseModel):
    id: str
    status: Literal["waiting", "active", "done"]


class AgendaDeleteIn(BaseModel):
    id: str


class SessionCreateIn(BaseModel):
    title: str = Field(default="새 세션", max_length=80)
    room: Optional[str] = Field(default=None, max_length=32)


class SessionRenameIn(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    title: str = Field(min_length=1, max_length=80)
    room: Optional[str] = Field(default=None, max_length=32)


class SessionActivateIn(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    device_id: str = Field(pattern=r"^[A-Za-z0-9-]{8,64}$")
    platform: Literal["mac", "iphone", "android", "web"] = "web"
    room: Optional[str] = Field(default=None, max_length=32)


class CodingModeIn(BaseModel):
    on: bool
    target: Literal["muse_team", "claude", "antigravity"] = "muse_team"
    # 앱이 지시 글 앞에 붙이는 이름이다. 줄바꿈·태그 괄호·HTML은 받지 않는다.
    repo: str = Field(default="", max_length=100, pattern=r"^[^\x00-\x1f\x7f<>\[\]]*$")
    new_project: bool = False
    device_id: str = Field(pattern=r"^[A-Za-z0-9-]{8,64}$")
    platform: Literal["mac", "iphone", "android", "web"] = "web"
    base_rev: Optional[int] = None  # 이 기기가 마지막으로 본 rev
    undo: bool = False  # 사용자가 누른 끄기가 아니라, 답을 못 받은 자기 켜기를 되돌리는 끄기


class SessionDeleteIn(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    room: Optional[str] = Field(default=None, max_length=32)


# ---------------------------------------------------------------- 앱

# API 문서(/docs, /openapi.json)는 공개 서버에서 전체 API 지도를 보여 주므로 기본으로 끈다.
_api_docs = env("ENABLE_API_DOCS").lower() in ("1", "true", "yes")
app = FastAPI(title="AI 비서실 릴레이",
              docs_url="/docs" if _api_docs else None,
              redoc_url="/redoc" if _api_docs else None,
              openapi_url="/openapi.json" if _api_docs else None)

class SafeGZipMiddleware:
    """Compress JSON payloads >= 500B while bypassing SSE streaming (/api/chat/events)."""

    def __init__(self, app, minimum_size: int = 500) -> None:
        self.app = app
        self._gzip = GZipMiddleware(app, minimum_size=minimum_size)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("path") == "/api/chat/events":
            await self.app(scope, receive, send)
            return
        await self._gzip(scope, receive, send)


app.add_middleware(SafeGZipMiddleware, minimum_size=500)

_origins = [o.strip() for o in env("ALLOWED_ORIGINS").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins or ["http://localhost:8000"],
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key", "If-None-Match"],
    expose_headers=["ETag"],
)


def new_item(**kwargs) -> dict:
    _ensure_state(store.state)
    seq = store.state["next_seq"]
    store.state["next_seq"] = seq + 1
    item = {
        "id": uuid.uuid4().hex,
        "seq": seq,
        "display_seq": seq,
        "message": "",
        "source": "web",
        "kind": "chat",  # chat | summary (요약 카드) | conclusion (결론 카드)
        "status": "done",
        "reply": None,
        "passed": False,
        "mentioned": [],
        "mode": "free",
        "created_at": now_iso(),
        "replied_at": None,
        "acked": False,
        "meeting_id": None,
        "topic": None,
        "turn_index": None,
        "meeting_turns": None,
        "participants": [],
        "target": None,
        "conclusion": None,
        "reply_to": None,
        "reply_quote": None,
        "agenda_id": None,
        "attachments": [],
        "room": DEFAULT_ROOM,
        "session_id": DEFAULT_SESSION_ID,
        "sender_name": None,
    }
    item.update(kwargs)
    item["room"] = normalize_room(item.get("room"))
    item["session_id"] = normalize_session_id(item.get("session_id"))
    return item


def find_item(item_id: Optional[str]) -> Optional[dict]:
    if not item_id:
        return None
    return next((i for i in store.state["items"] if i["id"] == item_id), None)


def item_text(item: dict) -> str:
    if item["source"] == "web":
        return item.get("message") or ""
    if item.get("kind") == "conclusion" and item.get("conclusion"):
        c = item["conclusion"]
        parts = []
        if c.get("decided"):
            parts.append("결정: " + "; ".join(c["decided"]))
        if c.get("held"):
            parts.append("보류: " + "; ".join(c["held"]))
        return " / ".join(parts)
    return item.get("reply") or item.get("message") or ""


def resolve_reply(reply_to: Optional[str],
                  room: Optional[str] = None) -> tuple[Optional[str], Optional[dict]]:
    """reply_to 검증 + 인용 스냅샷. 원본이 화면에서 숨겨져도 인용은 남는다.

    room이 주어지면 다른 방 메시지는 인용할 수 없다(방 격리).
    """
    if not reply_to:
        return None, None
    original = find_item(reply_to)
    if original is None:
        raise HTTPException(status_code=404, detail="답글 원본 메시지를 찾을 수 없음")
    if room is not None and item_room(original) != normalize_room(room):
        raise HTTPException(status_code=403, detail="다른 방의 메시지입니다")
    text = " ".join(item_text(original).split())
    quote = {
        "id": original["id"],
        "source": original["source"],
        "name": NAMES.get(original["source"], original["source"]),
        "text": text[:200] + ("…" if len(text) > 200 else ""),
    }
    return reply_to, quote


def quote_context(quote: Optional[dict]) -> str:
    if not quote:
        return ""
    return f"\n[답글 대상] {quote['name']}: {quote['text']}"


def cleared_floor(room: Optional[str], session_id: Optional[str]) -> int:
    """이 화면에 걸린 비우기 기준선. 다른 기기에서 비운 것도 증분으로 받는 화면이 알아챈다."""
    floors = [store.state.get("cleared_before_seq", 0)]
    if room is not None:
        floors.append((store.state.get("cleared_by_room") or {}).get(room, 0))
        if session_id is not None:
            floors.append((store.state.get("cleared_by_session") or {}).get(f"{room}:{session_id}", 0))
    return max(floors)


def is_visible(item: dict) -> bool:
    """화면 비우기 이후 표시 여부. 원본 삭제가 아니라 표시 기준선이다."""
    global_floor = store.state.get("cleared_before_seq", 0)
    room = item_room(item)
    sid = item_session_id(item)
    room_floor = (store.state.get("cleared_by_room") or {}).get(room, 0)
    sess_floor = (store.state.get("cleared_by_session") or {}).get(f"{room}:{sid}", 0)
    return item.get("display_seq", item.get("seq", 0)) >= max(global_floor, room_floor, sess_floor)


def ensure_room_sessions(room: str) -> list[dict]:
    _ensure_state(store.state)
    r = normalize_room(room)
    by_room = store.state.setdefault("sessions_by_room", {})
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


def visible_items() -> list[dict]:
    _ensure_state(store.state)
    return [i for i in store.state["items"] if is_visible(i)]


def touch_display(item: dict) -> None:
    """비우기 전에 만들어진 pending이 비운 뒤 답변되면 화면에 보이게 한다."""
    _ensure_state(store.state)
    item["display_seq"] = store.state["next_seq"]
    store.state["next_seq"] += 1


def mark_changed(item: dict) -> None:
    """바뀐 항목을 증분 피드(after_seq)로 받는 화면에도 내려보낸다. 비운 항목은 되살리지 않는다(안건 대화는 비워도 보인다)."""
    if is_visible(item) or item.get("agenda_id"):
        touch_display(item)


def visible_agendas(room: Optional[str] = None) -> list[dict]:
    """목록에 표시할 안건. 숨김(soft delete) 안건은 데이터만 보존한다.

    room이 주어지면 그 방 안건만(방 없는 옛 안건은 기본 방 소속).
    """
    _ensure_state(store.state)
    out = [a for a in store.state["agendas"] if not a.get("hidden")]
    if room is not None:
        out = [a for a in out if item_room(a) == normalize_room(room)]
    return out


def find_agenda(agenda_id: Optional[str]) -> Optional[dict]:
    if not agenda_id:
        return None
    _ensure_state(store.state)
    return next((a for a in store.state["agendas"]
                 if a["id"] == agenda_id and not a.get("hidden")), None)


def set_agenda_status(agenda: Optional[dict], status: str,
                      meeting_id: Optional[str] = None) -> None:
    if agenda is None:
        return
    agenda["status"] = status
    if meeting_id:
        agenda["meeting_id"] = meeting_id
    agenda["updated_at"] = now_iso()


def claim_wait_seconds() -> float:
    try:
        return float(env("CLAIM_WAIT_SECONDS", "60"))
    except ValueError:
        return 60.0


def queue_turn(meeting: dict, turn_index: int, message: str) -> dict:
    """순서제(round) 전용: 다음 차례 비서에게 턴 큐잉."""
    participants = meeting["participants"]
    assignee = participants[(turn_index - 1) % len(participants)]
    item = new_item(
        message=message,
        source=assignee,
        status="pending",
        mode="round",
        meeting_id=meeting["meeting_id"],
        topic=meeting["topic"],
        turn_index=turn_index,
        meeting_turns=meeting["meeting_turns"],
        participants=participants,
        target=meeting.get("target"),
        agenda_id=meeting.get("agenda_id"),
        room=item_room(meeting),
        session_id=item_session_id(meeting),
    )
    store.state["items"].append(item)
    return item


def has_pending(meeting_id: str, source: str) -> bool:
    return any(
        i["meeting_id"] == meeting_id
        and i["source"] == source
        and i["status"] == "pending"
        for i in store.state["items"]
    )


def queue_free(meeting: dict, message: str, mentioned: list[str]) -> list[dict]:
    """자유 토론: 선택된 비서 전원에게 전달 (이미 pending 있으면 지목만 갱신)."""
    created = []
    for agent in meeting["participants"]:
        if has_pending(meeting["meeting_id"], agent):
            if agent in mentioned:
                for i in store.state["items"]:
                    if (
                        i["meeting_id"] == meeting["meeting_id"]
                        and i["source"] == agent
                        and i["status"] == "pending"
                    ):
                        i["mentioned"] = sorted(set(i.get("mentioned", [])) | {agent})
            continue
        item = new_item(
            message=message,
            source=agent,
            status="pending",
            mode="free",
            mentioned=[agent] if agent in mentioned else [],
            meeting_id=meeting["meeting_id"],
            topic=meeting["topic"],
            turn_index=meeting.get("speech_count", 0) + 1,
            meeting_turns=meeting["meeting_turns"],
            participants=meeting["participants"],
            target=meeting.get("target"),
            agenda_id=meeting.get("agenda_id"),
            room=item_room(meeting),
            session_id=item_session_id(meeting),
        )
        store.state["items"].append(item)
        created.append(item)
    return created


def queue_mentioned(meeting: Optional[dict], mentioned: list[str],
                    prompt: str) -> list[dict]:
    """@지목 호출: 차례와 관계없이 지목받은 비서에게 pending 호출을 만든다.

    이미 pending이 있으면 새로 만들지 않고 지목 표시만 갱신한다.
    meeting이 None이면 회의 밖 단독 호출로 만든다.
    """
    created = []
    meeting_id = meeting["meeting_id"] if meeting else None
    for agent in mentioned:
        existing = [
            i for i in store.state["items"]
            if i["meeting_id"] == meeting_id
            and i["source"] == agent
            and i["status"] == "pending"
        ]
        if existing:
            for i in existing:
                i["mentioned"] = sorted(set(i.get("mentioned", [])) | {agent})
            continue
        item = new_item(
            message=prompt,
            source=agent,
            status="pending",
            mode=meeting.get("mode", "free") if meeting else "free",
            mentioned=[agent],
            meeting_id=meeting_id,
            topic=meeting["topic"] if meeting else None,
            turn_index=(meeting.get("speech_count", 0) + 1) if meeting else None,
            meeting_turns=meeting["meeting_turns"] if meeting else None,
            participants=meeting["participants"] if meeting else [agent],
            target=meeting.get("target") if meeting else None,
            agenda_id=meeting.get("agenda_id") if meeting else None,
            room=item_room(meeting),
            session_id=item_session_id(meeting),
        )
        store.state["items"].append(item)
        created.append(item)
    return created


def free_prompt(meeting: dict, context: str) -> str:
    return (
        f"[자유 토론 발언 {meeting.get('speech_count', 0)}/{meeting['meeting_turns']}] "
        f"주제: {meeting['topic']}\n{context}\n"
        "규칙: 할 말이 있으면 먼저 POST /api/chat/claim 으로 손을 드세요. "
        "발언권 큐 맨 앞이거나 지목(@비서)받았을 때 발언할 수 있습니다. "
        "할 말이 없으면 pass=true로 패스하세요. "
        "발언할 때는 직전 의견에 무엇을 보태는지와 결론 후보 한 줄을 함께 제시하세요. "
        "합의에 도달하면 consensus=true를 보내고, 회의 종료 후 결론 카드"
        "(POST /api/chat/conclusion)를 남기세요."
    )


def end_meeting(meeting: dict, consensus: bool = False) -> None:
    meeting["ended"] = True
    set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                      meeting["meeting_id"])
    if consensus:
        meeting["consensus"] = True
    meeting["claim_queue"] = []
    # 남은 pending은 패스 처리로 정리
    for i in store.state["items"]:
        if i["meeting_id"] == meeting["meeting_id"] and i["status"] == "pending":
            i["status"] = "done"
            i["passed"] = True
            i["replied_at"] = now_iso()
            mark_changed(i)


APP_VERSION = "2026.12.16-mention-call-sessions"


@app.get("/healthz")
def healthz():
    return {
        "ok": True,
        "storage": store.backend,
        "version": APP_VERSION,
        "cloud_agents": cloud_responder.enabled_agents(),
        "cloud_model": cloud_responder.last_model,
        "cloud_last_error": cloud_responder.last_error,
    }


# ---------------------------------------------------------------- 공개 카운터
# 설치 가이드 PDF 다운로드 수. 로그인 없이 읽고 올릴 수 있는 공개 집계이며,
# 대화 상태와 같은 저장소(Postgres JSONB 또는 파일 폴백)에 영구 보존된다.

def kst_day() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d")


def guide_download_stats() -> dict:
    downloads = store.state["guide_downloads"]
    days = downloads.get("days") or {}
    day = kst_day()
    return {"total": int(downloads.get("total") or 0),
            "today": int(days.get(day) or 0), "day": day}


@app.get("/api/public/guide-downloads")
def guide_downloads_get():
    """설치 가이드 다운로드 누적·오늘 수 (공개, 인증 없음)."""
    with store.lock:
        _ensure_state(store.state)
        return {"ok": True, **guide_download_stats()}


@app.post("/api/public/guide-downloads", dependencies=[Depends(rate_limit)])
def guide_downloads_hit():
    """다운로드 1회 집계. 누적과 KST 날짜별로 1씩 올린다."""
    with store.lock:
        _ensure_state(store.state)
        downloads = store.state["guide_downloads"]
        day = kst_day()
        days = downloads.setdefault("days", {})
        downloads["total"] = int(downloads.get("total") or 0) + 1
        days[day] = int(days.get(day) or 0) + 1
        if len(days) > 400:
            for old in sorted(days)[:-400]:
                days.pop(old, None)
        store.save()
        return {"ok": True, **guide_download_stats()}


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
    _ensure_state(store.state)
    r = normalize_room(room)
    from_email = _email_local_id(room_owner_email(r, email))
    if from_email:
        return from_email
    entry = (store.state.get("room_nicknames") or {}).get(r)
    if isinstance(entry, dict):
        gid = _email_local_id(f"{entry.get('google_id') or ''}@x") if entry.get("google_id") else ""
        if gid:
            return gid
    room_meta = (store.state.get("rooms") or {}).get(r)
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
    _ensure_state(store.state)
    r = normalize_room(room)
    entry = (store.state.get("room_nicknames") or {}).get(r)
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
    with store.lock:
        _ensure_state(store.state)
        r = normalize_room(room)
        nicks = store.state.setdefault("room_nicknames", {})
        cur = nicks.get(r) if isinstance(nicks.get(r), dict) else {}
        if cur.get("google_id") == gid:
            return
        updated = dict(cur)
        updated["google_id"] = gid
        updated.setdefault("nickname", "")
        updated["updated_at"] = now_iso()
        nicks[r] = updated
        store.save(notify=False)


class NicknameIn(BaseModel):
    nickname: str = Field(default="", max_length=32)
    room: Optional[str] = Field(default=None, max_length=32)


@app.post("/api/chat/profile/nickname", dependencies=[Depends(rate_limit)])
def chat_set_nickname(body: NicknameIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    eff_room = room_for_identity(email, body.room)
    nick = _sanitize_nickname(body.nickname)
    gid = _email_local_id(room_owner_email(eff_room, email))
    with store.lock:
        _ensure_state(store.state)
        nicks = store.state.setdefault("room_nicknames", {})
        cur = nicks.get(eff_room) if isinstance(nicks.get(eff_room), dict) else {}
        updated = dict(cur)
        updated["nickname"] = nick
        if gid:
            updated["google_id"] = gid
        updated["updated_at"] = now_iso()
        nicks[eff_room] = updated
        store.save()
    return {
        "ok": True,
        "room": eff_room,
        "nickname": nick,
        "owner_name": owner_display_name(eff_room, email=email),
        "default_name": room_default_owner_name(eff_room, email=email),
    }


@app.post("/api/auth/google", dependencies=[Depends(rate_limit)])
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


@app.post("/api/auth/logout", dependencies=[Depends(rate_limit)])
def auth_logout(body: LogoutIn, authorization: str = Header(default=""), email: str = Depends(require_session)):
    """이 기기의 토큰과 알림 등록만 끊는다. 같은 계정의 다른 기기는 그대로 둔다."""
    room = room_for_identity(email)
    now = int(time.time())
    with store.lock:
        _ensure_state(store.state)
        # 토큰은 어차피 24시간 안에 만료되므로 그만큼만 기억하면 된다
        revoked = {k: exp for k, exp in store.state["revoked_sessions"].items() if exp > now}
        revoked[_session_key(authorization)] = now + SESSION_TTL_SECONDS
        store.state["revoked_sessions"] = revoked
        before = len(store.state["push_subs"])
        if body.push_endpoint:
            store.state["push_subs"] = [
                s for s in store.state["push_subs"]
                if not (normalize_room(s.get("room")) == room and s.get("endpoint") == body.push_endpoint)
            ]
        store.save(notify=False)
        return {"ok": True, "push_removed": before - len(store.state["push_subs"])}


# ---------------------------------------------------------------- 방 관리 (관리자 전용)
# RELAY_SHARED_KEY가 관리자 키다. 방 키 원문은 발급 응답에서 한 번만 보여주고
# 서버에는 sha256 해시만 저장한다.

OPERATOR_NOTICE = (
    "이 비서실은 서버 운영자가 대화 내용을 열람할 수 있는 구조입니다. "
    "민감한 정보는 올리지 마세요.")


@app.post("/api/admin/rooms", dependencies=[Depends(rate_limit),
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
    with store.lock:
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
        store.save(notify=False)
    return {"ok": True, "room": room, "owner_email": owner,
            "api_key": legacy_key,
            "owner_api_key": owner_key,
            "agent_api_key": agent_key,
            "operator_notice": OPERATOR_NOTICE,
            "note": "키는 지금 한 번만 표시됩니다. owner_api_key는 사람 전용, "
                    "agent_api_key는 비서 전용입니다. api_key(legacy)는 "
                    "하위 호환용이니 역할 키로 옮긴 뒤 폐기해 주세요."}


@app.get("/api/admin/rooms", dependencies=[Depends(rate_limit),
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


@app.post("/api/admin/rooms/{room}/rotate-key",
          dependencies=[Depends(rate_limit), Depends(require_api_key)])
def admin_rotate_room_key(room: str, body: Optional[RotateKeyIn] = None):
    room = normalize_room(room)
    role = body.role if body else "legacy"
    field = {"legacy": "key_hash", "owner": "owner_key_hash",
             "agent": "agent_key_hash"}[role]
    with store.lock:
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
        store.save(notify=False)
    return {"ok": True, "room": room, "role": role, "api_key": api_key,
            "note": "이 키는 지금 한 번만 표시됩니다. 옛 키는 즉시 무효입니다."}


@app.post("/api/admin/rooms/{room}/agent-keys",
          dependencies=[Depends(rate_limit), Depends(require_api_key)])
def admin_issue_agent_key(room: str, body: AgentKeyIn):
    """비서별 전용 키 발급. 발신자가 키에서 결정돼 다른 비서를 사칭할 수 없다."""
    room = normalize_room(room)
    with store.lock:
        info = default_room_keys() if room == DEFAULT_ROOM else dynamic_rooms().get(room)
        if info is None:
            raise HTTPException(status_code=404, detail="동적 방이 아닙니다")
        api_key = secrets.token_urlsafe(32)
        info.setdefault("agent_keys", {})[body.source] = _key_hash(api_key)
        store.save(notify=False)
    return {"ok": True, "room": room, "source": body.source,
            "api_key": api_key,
            "note": "이 키는 지금 한 번만 표시됩니다. 해당 비서 세션에만 넣어 주세요."}


@app.delete("/api/admin/rooms/{room}/agent-keys/{source}",
            dependencies=[Depends(rate_limit), Depends(require_api_key)])
def admin_revoke_agent_key(room: str, source: str):
    """비서 한 곳의 키만 폐기한다. 새어 나간 비서 하나만 끊을 때 쓴다."""
    room = normalize_room(room)
    with store.lock:
        info = default_room_keys() if room == DEFAULT_ROOM else dynamic_rooms().get(room)
        if info is None or source not in (info.get("agent_keys") or {}):
            raise HTTPException(status_code=404, detail="그 비서 키가 없습니다")
        info["agent_keys"].pop(source, None)
        store.save(notify=False)
    return {"ok": True, "room": room, "source": source, "agent_key_revoked": True}


@app.post("/api/admin/rooms/{room}/revoke-legacy-key",
          dependencies=[Depends(rate_limit), Depends(require_api_key)])
def admin_revoke_legacy_key(room: str):
    """역할 분리 전 방 키 폐기. 이후 소유자/비서 키만 동작한다."""
    room = normalize_room(room)
    with store.lock:
        info = dynamic_rooms().get(room)
        if info is None:
            raise HTTPException(status_code=404, detail="동적 방이 아닙니다")
        info.pop("key_hash", None)
        store.save(notify=False)
    return {"ok": True, "room": room, "legacy_key_revoked": True}


@app.delete("/api/admin/rooms/{room}",
            dependencies=[Depends(rate_limit), Depends(require_api_key)])
def admin_delete_room(room: str):
    """방 키를 폐기한다. 대화 데이터는 보존된다."""
    room = normalize_room(room)
    with store.lock:
        if dynamic_rooms().pop(room, None) is None:
            raise HTTPException(status_code=404, detail="동적 방이 아닙니다")
        # 같은 이름으로 다시 초대한 사람이 앞사람의 Coding ON을 물려받지 않게 한다
        store.state.get("coding_mode", {}).pop(room, None)
        store.save(notify=False)
    return {"ok": True, "room": room, "key_revoked": True}


@app.post("/api/chat/send", dependencies=[Depends(rate_limit)])
def chat_send(body: SendIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    locked = identity_locked_room(email)
    eff_room = room_for_identity(
        email, body.room if "room" in body.model_fields_set else None)
    with store.lock:
        _ensure_state(store.state)
        message = body.message.strip() or "(첨부 파일)"
        # 대표님 개입: 진행 중 회의에 끼어들기
        if body.meeting_id:
            meeting = store.state["meetings"].get(body.meeting_id)
            if meeting is None:
                raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
            if locked is not None and item_room(meeting) != locked:
                raise HTTPException(status_code=403, detail="다른 방의 회의입니다")
            reply_to, reply_quote = resolve_reply(body.reply_to,
                                                  room=item_room(meeting))
            attached = resolve_attachments(body.attachments,
                                           room=item_room(meeting))
            # 중간 합류: 개입 시 선택된 참가자 토글과 @지목된 비서를
            # 진행 중 회의 참가자로 추가한다 (기존 참가자는 유지).
            # participants를 명시하지 않은 개입은 기본값으로 기존 회의를
            # 오염시키지 않도록 @지목만 합류시킨다.
            selected = (list(body.participants)
                        if "participants" in body.model_fields_set else [])
            wanted = list(dict.fromkeys(
                selected + find_mentions(body.message)))
            added_participants = [a for a in wanted
                                  if a not in meeting["participants"]]
            meeting["participants"] = (list(meeting["participants"])
                                       + added_participants)
            mentioned = [a for a in find_mentions(body.message)
                         if a in meeting["participants"]]
            store.state["items"].append(
                new_item(
                    message=message, source="web", status="done", acked=True,
                    mode=meeting.get("mode", "free"), mentioned=mentioned,
                    meeting_id=meeting["meeting_id"], topic=meeting["topic"],
                    meeting_turns=meeting["meeting_turns"],
                    participants=meeting["participants"],
                    target=meeting.get("target"),
                    reply_to=reply_to, reply_quote=reply_quote,
                    agenda_id=meeting.get("agenda_id"),
                    attachments=attached,
                    room=item_room(meeting),
                    session_id=item_session_id(meeting),
                    sender_name=(body.sender_name or "").strip() or None,
                )
            )
            touch_session(item_room(meeting), item_session_id(meeting))
            meeting["ended"] = False
            set_agenda_status(find_agenda(meeting.get("agenda_id")), "active",
                              meeting["meeting_id"])
            meeting["last_speaker"] = None  # 대표님 개입 후 연속 발언 제한 해제
            meeting["passes"] = []
            meeting["mentioned"] = mentioned
            meeting["delegation_cycles"] = 0
            meeting["delegated_by"] = None
            meeting["delegated_targets"] = []
            meeting["last_activity"] = time.time()
            if body.mention_only:
                meeting["mention_only"] = True
            if meeting.get("mention_only"):
                called = list(dict.fromkeys(mentioned)) if mentioned else ["muse"]
                for a in called:
                    if a not in meeting["participants"]:
                        meeting["participants"].append(a)
                meeting["mentioned"] = list(called)
                queue_mentioned(
                    meeting,
                    called,
                    f"대표님: {message}" + quote_context(reply_quote)
                    + attachment_context(attached),
                )
            elif meeting.get("mode") == "free":
                queue_free(meeting, free_prompt(
                    meeting, f"대표님: {message}" + quote_context(reply_quote)
                    + attachment_context(attached)),
                    mentioned)
            elif mentioned:
                # 순서제 회의에서도 대표님 @지목은 차례와 관계없이 바로 호출한다
                queue_mentioned(meeting, mentioned, (
                    f"대표님이 회의 중 직접 지목했습니다: {message}"
                    + quote_context(reply_quote)
                    + attachment_context(attached)
                    + "\n차례를 기다리지 말고 바로 답해 주세요. "
                    "합의에 도달하면 consensus=true를 보내세요."
                ))
            store.save()
            return {"meeting_id": meeting["meeting_id"], "interjected": True,
                    "mentioned": mentioned, "reply_to": reply_to,
                    "participants": list(meeting["participants"]),
                    "added_participants": added_participants,
                    "agenda_id": meeting.get("agenda_id")}

        reply_to, reply_quote = resolve_reply(body.reply_to, room=eff_room)
        attached = resolve_attachments(body.attachments, room=eff_room)
        agenda = None
        if body.agenda_id:
            agenda = find_agenda(body.agenda_id)
            if agenda is None:
                raise HTTPException(status_code=404, detail="안건을 찾을 수 없음")
            if item_room(agenda) != eff_room:
                raise HTTPException(status_code=403, detail="다른 방의 안건입니다")
        participants = list(dict.fromkeys(body.participants))
        if body.target:
            participants = [body.target]
        invitees = []
        if agenda and not body.target:
            invitees = [a for a in agenda.get("invitees", [])
                        if a in AGENTS]
            participants = list(dict.fromkeys(participants + invitees))
        turns = body.meeting_turns or DEFAULT_TURNS[body.mode]
        meeting_id = uuid.uuid4().hex
        mentioned = [a for a in find_mentions(body.message) if a in participants]
        # 초대 비서는 @지목받은 것으로 전달돼 바로 합류한다
        mentioned = list(dict.fromkeys(mentioned + invitees))
        meeting = {
            "meeting_id": meeting_id,
            "topic": message,
            "participants": participants,
            "mode": body.mode,
            "meeting_turns": turns,
            "target": body.target,
            "ended": False,
            "consensus": False,
            "speech_count": 0,
            "last_speaker": None,
            "passes": [],
            "claim_queue": [],
            "mentioned": mentioned,
            "last_activity": time.time(),
            "conclusion_id": None,
            "agenda_id": agenda["id"] if agenda else None,
            "agenda_title": agenda["title"] if agenda else None,
            "room": eff_room,
            "session_id": normalize_session_id(body.session_id),
            "mention_only": bool(body.mention_only),
            "delegation_cycles": 0,
            "seq": store.state["next_seq"],
        }
        touch_session(meeting["room"], meeting["session_id"], first_message=message)
        set_agenda_status(agenda, "active", meeting_id)
        store.state["meetings"][meeting_id] = meeting
        store.state["items"].append(
            new_item(
                message=message, source="web", status="done", acked=True,
                mode=body.mode, mentioned=mentioned,
                meeting_id=meeting_id, topic=message,
                meeting_turns=turns, participants=participants,
                target=body.target,
                reply_to=reply_to, reply_quote=reply_quote,
                agenda_id=agenda["id"] if agenda else None,
                attachments=attached,
                room=meeting["room"],
                session_id=meeting["session_id"],
                sender_name=(body.sender_name or "").strip() or None,
            )
        )
        if body.mode == "free":
            agenda_line = f"\n[안건] {agenda['title']}" if agenda else ""
            if invitees:
                agenda_line += "\n[초대] " + " ".join(
                    f"@{NAMES[a]}" for a in invitees) + " 님, 이 안건 회의에 초대됐습니다. 바로 합류해 주세요."
            if body.mention_only:
                explicit = [body.target] if body.target else list(dict.fromkeys(find_mentions(body.message)))
                called = explicit if explicit else ["muse"]
                for a in called:
                    if a not in meeting["participants"]:
                        meeting["participants"].append(a)
                meeting["mentioned"] = list(called)
                created = queue_mentioned(
                    meeting,
                    called,
                    f"대표님 지시: {message}" + agenda_line
                    + quote_context(reply_quote) + attachment_context(attached),
                )
            else:
                created = queue_free(
                    meeting,
                    free_prompt(meeting, f"대표님 지시: {message}"
                                + agenda_line + quote_context(reply_quote)
                                + attachment_context(attached)),
                    mentioned,
                )
            store.save()
            return {"meeting_id": meeting_id, "mode": "free",
                    "delivered_to": [i["source"] for i in created],
                    "mentioned": mentioned, "reply_to": reply_to,
                    "agenda_id": agenda["id"] if agenda else None}
        if turns > 1:
            prompt = (
                f"[자동 회의 1/{turns}] 주제: {message}\n"
                f"참가자: {', '.join(participants)}. 첫 의견을 내주세요. "
                "합의에 도달했다고 판단하면 reply와 함께 consensus=true를 보내세요."
            )
        else:
            prompt = message
        if agenda:
            prompt += f"\n[안건] {agenda['title']}"
        if invitees:
            prompt += "\n[초대] " + " ".join(
                f"@{NAMES[a]}" for a in invitees) + " 님, 이 안건 회의에 초대됐습니다."
        prompt += quote_context(reply_quote)
        prompt += attachment_context(attached)
        first = queue_turn(meeting, 1, prompt)
        store.save()
    return {"meeting_id": meeting_id, "mode": "round",
            "first_turn_id": first["id"], "assignee": first["source"],
            "reply_to": reply_to,
            "agenda_id": agenda["id"] if agenda else None}


@app.get("/api/chat/signal", dependencies=[Depends(rate_limit)])
def chat_signal(
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"],
    ident: dict = Depends(require_agent_identity),
):
    source = enforce_agent_source(ident, source)
    target_room = agent_visible_room(ident["room"], source)
    count = sum(
        1
        for i in store.state["items"]
        if i["source"] == source and i["status"] == "pending"
        and (target_room is None or item_room(i) == target_room)
    )
    note_agent_presence(target_room, source, count > 0)
    return {"has_pending": count > 0, "count": count}


@app.get("/api/chat/events")
async def chat_events(request: Request, email: str = Depends(require_session_or_api_key)):
    """Server-Sent Events 실시간 푸시 스트림 (상태 변경 즉시 <100ms 통지)."""
    loop = asyncio.get_running_loop()
    q = event_hub.subscribe(loop)

    async def stream():
        try:
            yield f"event: ready\ndata: {json.dumps({'ok': True, 'at': now_iso()})}\n\n"
            while True:
                if await request.is_disconnected() or session_revoked(request.headers.get("authorization", "")):
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield f"event: update\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            event_hub.unsubscribe(loop, q)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


CONTEXT_LIMIT = 20


def recent_context(limit: int = CONTEXT_LIMIT, agenda_id=None, room: Optional[str] = None, session_id: Optional[str] = None) -> list[dict]:
    """최근 대화 맥락. 비서가 직전 발언들을 보고 답할 수 있게 pending에 동봉.

    대표님 지시와 비서 발언(요약 카드 포함)만 담고, 패스·답변 대기는 제외한다.
    """
    target_room = normalize_room(room) if room is not None else None
    target_session = normalize_session_id(session_id) if session_id is not None else None
    messages = []
    for i in visible_items():
        if target_room is not None and item_room(i) != target_room:
            continue
        if target_session is not None and item_session_id(i) != target_session:
            continue
        if agenda_id is not None and i.get("agenda_id") != agenda_id:
            continue
        if i["source"] == "web":
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": "web", "name": room_custom_nickname(item_room(i)) or i.get("sender_name") or NAMES["web"],
                "at": i["created_at"], "text": i["message"],
                "attachments": i.get("attachments", []),
            })
        elif i.get("kind") == "conclusion" and i.get("conclusion"):
            c = i["conclusion"]
            parts = []
            if c.get("decided"):
                parts.append("결정: " + "; ".join(c["decided"]))
            if c.get("held"):
                parts.append("보류: " + "; ".join(c["held"]))
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": i["source"], "name": "결론 카드",
                "at": i["created_at"], "text": " / ".join(parts),
            })
        elif i.get("reply") or i.get("attachments"):
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": i["source"],
                "name": "요약" if i.get("kind") == "summary"
                        else NAMES.get(i["source"], i["source"]),
                "at": i.get("replied_at"), "text": i.get("reply") or "",
                "attachments": i.get("attachments", []),
            })
    return messages[-limit:]


def session_attachments(room: Optional[str] = None, session_id: Optional[str] = None, limit: int = 30) -> list[dict]:
    """해당 방·세션에 업로드된 모든 첨부파일 목록(최신순 최대 limit건, 중복 제거).

    CONTEXT_LIMIT(20개 메시지)을 넘어간 과거 사진·파일도 세션 동안 계속 비서가 찾아볼 수 있게 한다.
    """
    target_room = normalize_room(room) if room is not None else None
    target_session = normalize_session_id(session_id) if session_id is not None else None
    seen: set[str] = set()
    out: list[dict] = []
    for i in visible_items():
        if target_room is not None and item_room(i) != target_room:
            continue
        if target_session is not None and item_session_id(i) != target_session:
            continue
        atts = i.get("attachments") or []
        if not isinstance(atts, list):
            continue
        for att in atts:
            if not isinstance(att, dict):
                continue
            aid = str(att.get("id") or "").strip()
            if not aid or aid in seen:
                continue
            seen.add(aid)
            out.append({
                "id": aid,
                "filename": att.get("filename") or "attachment",
                "content_type": att.get("content_type") or "application/octet-stream",
                "kind": att.get("kind") or "file",
                "size": att.get("size") or 0,
                "url": f"/api/chat/attachment/{aid}",
                "source": i.get("source") or "web",
                "created_at": i.get("replied_at") or i.get("created_at") or "",
            })
    return out[-limit:]


@app.get("/api/chat/session-attachments", dependencies=[Depends(rate_limit)])
def chat_session_attachments(
    room: Optional[str] = None,
    session_id: Optional[str] = None,
    email: str = Depends(require_session_or_api_key),
):
    eff_room = room_for_identity(email, room)
    eff_session = normalize_session_id(session_id) if session_id else DEFAULT_SESSION_ID
    return {
        "ok": True,
        "room": eff_room,
        "session_id": eff_session,
        "attachments": session_attachments(room=eff_room, session_id=eff_session),
    }


@app.get("/api/chat/pending", dependencies=[Depends(rate_limit)])
def chat_pending(
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"],
    ident: dict = Depends(require_agent_identity),
):
    source = enforce_agent_source(ident, source)
    target_room = agent_visible_room(ident["room"], source)
    items = [
        {
            **i,
            "local_exec": room_local_exec_policy(item_room(i)),
            "active_skills": room_active_skills(item_room(i)),
            "owner_name": owner_display_name(item_room(i)),
        }
        for i in store.state["items"]
        if i["source"] == source and i["status"] == "pending"
        and (target_room is None or item_room(i) == target_room)
    ]
    note_agent_presence(target_room, source, bool(items))
    # 지목받은 항목 우선
    items.sort(key=lambda i: 0 if source in i.get("mentioned", []) else 1)
    eff_room = item_room(items[0]) if items else (target_room or DEFAULT_ROOM)
    eff_session = item_session_id(items[0]) if items else DEFAULT_SESSION_ID
    return {"items": items, "context": recent_context(
        agenda_id=items[0].get("agenda_id") if items else None,
        room=eff_room,
        session_id=item_session_id(items[0]) if items else None),
        "session_attachments": session_attachments(room=eff_room, session_id=eff_session),
        "sessions": visible_sessions(eff_room)}


@app.post("/api/chat/claim", dependencies=[Depends(rate_limit)])
def chat_claim(body: ClaimIn, ident: dict = Depends(require_agent_identity)):
    """발언권 신청(손들기). 먼저 신청한 순서대로 큐 형성."""
    body.source = enforce_agent_source(ident, body.source)
    room_guard = ident["room"]
    with store.lock:
        meeting = None
        if body.meeting_id:
            meeting = store.state["meetings"].get(body.meeting_id)
        elif body.item_id:
            item = next((i for i in store.state["items"] if i["id"] == body.item_id),
                        None)
            if item:
                meeting = store.state["meetings"].get(item["meeting_id"] or "")
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        if room_guard is not None and item_room(meeting) != room_guard:
            raise HTTPException(status_code=403, detail="다른 방의 회의입니다")
        if meeting.get("mode") != "free":
            raise HTTPException(status_code=422, detail="순서제 회의에서는 손들기가 없습니다")
        if meeting["ended"]:
            raise HTTPException(status_code=409, detail="이미 종료된 회의입니다")
        if body.source not in meeting["participants"]:
            raise HTTPException(status_code=403, detail="참가 비서가 아닙니다")
        queue = meeting.setdefault("claim_queue", [])
        if body.source not in queue:
            queue.append(body.source)
        meeting["last_activity"] = time.time()
        store.save()
        return {"ok": True, "claim_queue": list(queue),
                "position": queue.index(body.source) + 1}


def _free_reply(body: ReplyIn, item: dict, meeting: dict) -> dict:
    source = item["source"]
    queue = meeting.setdefault("claim_queue", [])
    mentioned = meeting.get("mentioned", [])

    if body.pass_:
        item["status"] = "done"
        item["passed"] = True
        item["replied_at"] = now_iso()
        touch_display(item)
        if source in queue:
            queue.remove(source)
        if source in mentioned:
            mentioned.remove(source)
        passes = meeting.setdefault("passes", [])
        if source not in passes:
            passes.append(source)
        # 마지막 발언자를 제외한 전원이 패스하면 토론 종료
        others = [p for p in meeting["participants"]
                  if p != meeting.get("last_speaker")]
        if others and all(p in passes for p in others) and not queue:
            end_meeting(meeting)
        meeting["last_activity"] = time.time()
        return {"ok": True, "passed": True, "duplicate": False,
                "claim_queue": list(queue),
                "meeting_ended": meeting["ended"]}

    # 연속 발언 차단: 직전 발언자는 다른 발언/대표님 개입 전 재발언 불가
    if (len(meeting["participants"]) > 1
            and meeting.get("last_speaker") == source):
        raise HTTPException(
            status_code=409,
            detail="연속 발언은 허용되지 않습니다. 다른 비서 발언이나 대표님 개입 후 발언하세요",
        )
    # 발언권: 지목 우선 > 손들기 큐 맨 앞 > 큐 비고 대기 시간 경과 시 자유 발언
    # 1:1(참가자 1명)은 손들기 없이 바로 발언
    if len(meeting["participants"]) == 1 or source in mentioned:
        pass  # 지목받으면 큐보다 우선
    elif queue:
        if queue[0] != source:
            raise HTTPException(
                status_code=409,
                detail=f"발언권 대기 중입니다. 현재 차례: {queue[0]}",
            )
    else:
        waited = time.time() - meeting.get("last_activity", 0)
        if waited < claim_wait_seconds():
            raise HTTPException(
                status_code=409,
                detail="먼저 손들기(claim)를 하거나 대기 시간이 지난 뒤 발언하세요",
            )

    item["status"] = "done"
    item["reply"] = body.reply
    item["replied_at"] = now_iso()
    offload_reply_html(item)
    touch_display(item)
    if source in queue:
        queue.remove(source)
    meeting["speech_count"] = meeting.get("speech_count", 0) + 1
    meeting["last_speaker"] = source
    meeting["passes"] = []
    meeting["last_activity"] = time.time()
    if meeting.get("mention_only"):
        if source in mentioned:
            mentioned.remove(source)
        meeting["mentioned"] = list(mentioned)
        repeated = is_repeated_reply(source, body.reply or "", item["id"], room=item_room(item))
        delegated: list[str] = []
        if repeated:
            meeting["delegated_by"] = None
            meeting["delegated_targets"] = []
        elif source == "muse":
            # Lead (Muse) can delegate at most ONCE per user turn to prevent Muse <-> worker ping-pong loops.
            cycles = int(meeting.get("delegation_cycles") or 0)
            if cycles < 1:
                delegated = [a for a in find_mentions(body.reply) if a != "muse"]
            if delegated:
                meeting["delegation_cycles"] = cycles + 1
                for a in delegated:
                    if a not in meeting["participants"]:
                        meeting["participants"].append(a)
                meeting["mentioned"] = list(dict.fromkeys(list(mentioned) + delegated))
                meeting["delegated_by"] = "muse"
                meeting["delegated_targets"] = list(delegated)
                queue_mentioned(
                    meeting,
                    delegated,
                    f"뮤즈(비서실장) 지시: {body.reply}"
                    + attachment_context(item.get("attachments", [])),
                )
            else:
                meeting["delegated_by"] = None
                meeting["delegated_targets"] = []
        elif meeting.get("delegated_by") == "muse":
            # When all workers delegated by Muse finish reporting, wake Muse ONCE to summarize —
            # unless the worker is already waiting for direct user approval (approval card/buttons shown).
            targets = list(meeting.get("delegated_targets") or [])
            still_pending = any(
                i["meeting_id"] == meeting["meeting_id"]
                and i["status"] == "pending"
                and i["source"] in targets
                for i in store.state["items"]
            )
            if not still_pending:
                meeting["delegated_by"] = None
                meeting["delegated_targets"] = []
                if not _is_waiting_for_user_approval(body.reply or ""):
                    if "muse" not in meeting["participants"]:
                        meeting["participants"].append("muse")
                    meeting["mentioned"] = list(dict.fromkeys(list(meeting["mentioned"]) + ["muse"]))
                    queue_mentioned(
                        meeting,
                        ["muse"],
                        f"담당 비서({NAMES.get(source, source)}) 보고 완료: {body.reply}\n"
                        "위 보고를 정리해 대표님께 간결하게 보고하거나, 결정이 필요한 사항을 물어봐 주세요. "
                        "불필요하게 @비서 이름을 다시 붙이지 마세요.",
                    )
        return {"ok": True, "passed": False, "duplicate": False,
                "repeated_reply": repeated, "ask_user": False,
                "speech_count": meeting["speech_count"],
                "claim_queue": list(queue), "mentioned": list(meeting["mentioned"]),
                "delegated": delegated,
                "meeting_ended": meeting["ended"]}
    # 발언 속 지목은 다음 발언 우선권으로
    new_mentioned = [a for a in find_mentions(body.reply)
                     if a in meeting["participants"] and a != source]
    meeting["mentioned"] = new_mentioned

    repeated = is_repeated_reply(source, body.reply or "", item["id"], room=item_room(item))
    if repeated:
        end_meeting(meeting)
        append_repeat_confirmation(source, meeting, room=item_room(item))
    elif body.consensus:
        end_meeting(meeting, consensus=True)
    elif meeting["speech_count"] >= meeting["meeting_turns"]:
        end_meeting(meeting)
    else:
        # 후속 발언 기회: 발언자 제외 전원에게 전달
        context = (f"직전 발언({source}): {body.reply}"
                   + attachment_context(item.get("attachments", [])))
        targets = [p for p in meeting["participants"] if p != source] \
            or meeting["participants"]
        saved = meeting["participants"]
        meeting["participants"] = targets
        queue_free(meeting, free_prompt(meeting, context), new_mentioned)
        meeting["participants"] = saved
    return {"ok": True, "passed": False, "duplicate": False,
            "repeated_reply": repeated, "ask_user": repeated,
            "speech_count": meeting["speech_count"],
            "claim_queue": list(queue), "mentioned": new_mentioned,
            "meeting_ended": meeting["ended"]}


APPROVAL_SOURCES = ("claude", "antigravity")  # 저장소 작업과 격리 작업을 하는 비서


def record_waiting_tasks(item: dict, waiting: Optional[list[WaitingTaskIn]]) -> None:
    """비서가 알려 준 승인 대기 작업을 그 카드가 적힌 글에 기록한다.

    앱이 대화 글을 읽고 짐작하지 않도록, 실제로 작업을 들고 있는 비서의 말만 따른다.
    """
    source = item["source"]
    if waiting is None or source not in APPROVAL_SOURCES:
        return
    room, session = item_room(item), item_session_id(item)
    mine = [i for i in store.state["items"]
            if i["source"] == source and item_room(i) == room and item_session_id(i) == session]
    now_waiting = {task.id for task in waiting}
    known = set()
    for it in mine:
        approval = it.get("approval")
        if approval:
            approval["waiting"] = approval["id"] in now_waiting
            known.add(approval["id"])
    for task in waiting:
        if task.id in known:
            continue
        # 나중 글이 번호를 인용할 수 있으니 번호가 처음 나온 글이 카드다
        label = f"작업 번호 `#{task.id}`"
        card = next((i for i in mine if label in (i.get("reply") or "")), None)
        if card:
            card["approval"] = {**task.model_dump(), "waiting": True}


def feed_approvals(items: list[dict]) -> list[dict]:
    """승인을 기다리는 카드. busy면 그 비서가 답하는 중이라 지금 누르면 앞선 말과 합쳐진다.

    앱은 이 목록만 본다. 대화 항목에 붙은 approval은 카드가 처리돼도 앱에 다시 전해지지 않는다.
    """
    answering = {(item_room(i), item_session_id(i), i["source"]) for i in items if i["status"] == "pending"}
    return [
        {"item_id": i["id"], "session_id": item_session_id(i), "source": i["source"],
         **{k: i["approval"][k] for k in ("id", "action", "scope", "local")},
         "busy": (item_room(i), item_session_id(i), i["source"]) in answering}
        for i in items if (i.get("approval") or {}).get("waiting")
    ]


@app.post("/api/chat/reply", dependencies=[Depends(rate_limit)])
def chat_reply(body: ReplyIn, ident: dict = Depends(require_agent_identity)):
    room_guard = ident["room"]
    with store.lock:
        item = next((i for i in store.state["items"] if i["id"] == body.id), None)
        if item is None:
            raise HTTPException(status_code=404, detail="항목을 찾을 수 없음")
        if room_guard is not None and item_room(item) != room_guard:
            raise HTTPException(status_code=403, detail="다른 방의 항목입니다")
        enforce_agent_source(ident, item["source"])
        if (agent_status_for(item_room(item)).get(item["source"]) or {}
                ).get("status") == "quota_exceeded":
            set_agent_status(item_room(item), item["source"], "ok")
        if item["status"] == "done":
            if body.waiting is not None:
                record_waiting_tasks(item, body.waiting)
                store.save()
            return {"ok": True, "duplicate": True, "next_turn_id": None}

        if body.reply_to:
            item["reply_to"], item["reply_quote"] = resolve_reply(
                body.reply_to, room=item_room(item))
        if body.attachments:
            item["attachments"] = resolve_attachments(
                body.attachments, room=item_room(item))
        meeting = store.state["meetings"].get(item["meeting_id"] or "")
        if meeting and meeting.get("mode") == "free" and not meeting["ended"]:
            result = _free_reply(body, item, meeting)
            record_waiting_tasks(item, body.waiting)
            store.save()
            return result

        item["status"] = "done"
        item["reply"] = body.reply
        item["replied_at"] = now_iso()
        record_waiting_tasks(item, body.waiting)
        offload_reply_html(item)
        touch_display(item)

        repeated = is_repeated_reply(item["source"], body.reply or "", item["id"], room=item_room(item))
        next_item = None
        if repeated:
            if meeting and not meeting["ended"]:
                end_meeting(meeting)
            append_repeat_confirmation(item["source"], meeting, room=item_room(item))
        elif meeting and not meeting["ended"]:
            turn_index = item["turn_index"] or 1
            if body.consensus:
                meeting["ended"] = True
                meeting["consensus"] = True
                set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                                  meeting["meeting_id"])
            elif turn_index >= meeting["meeting_turns"]:
                meeting["ended"] = True
                set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                                  meeting["meeting_id"])
            else:
                has_pending = any(
                    i["meeting_id"] == meeting["meeting_id"] and i["status"] == "pending"
                    for i in store.state["items"]
                )
                if not has_pending:
                    next_index = turn_index + 1
                    prompt = (
                        f"[자동 회의 {next_index}/{meeting['meeting_turns']}] "
                        f"주제: {meeting['topic']}\n"
                        f"직전 의견({item['source']}): {body.reply}\n"
                        "흐름을 이어서 보완·반박·결론을 내주세요. "
                        "직전 의견에 무엇을 보태는지와 결론 후보 한 줄을 함께 제시하세요. "
                        "합의에 도달하면 consensus=true를 보내세요."
                    )
                    next_item = queue_turn(meeting, next_index, prompt)
        store.save()
    if not body.pass_ and (body.reply or "").strip():
        dispatch_push_notification(
            room=item_room(item),
            source=item["source"],
            reply_text=body.reply or "",
            item_id=item["id"],
            session_id=item_session_id(item),
        )
    return {
        "ok": True,
        "duplicate": False,
        "repeated_reply": repeated,
        "ask_user": repeated,
        "next_turn_id": next_item["id"] if next_item else None,
        "next_assignee": next_item["source"] if next_item else None,
        "meeting_ended": bool(meeting and meeting["ended"]),
    }


@app.post("/api/chat/extend", dependencies=[Depends(rate_limit)])
def chat_extend(body: ExtendIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    with store.lock:
        meeting = store.state["meetings"].get(body.meeting_id)
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        locked = identity_locked_room(email)
        if locked is not None and item_room(meeting) != locked:
            raise HTTPException(status_code=403, detail="다른 방의 회의입니다")
        new_total = meeting["meeting_turns"] + body.add_turns
        if new_total > MAX_TURNS:
            raise HTTPException(
                status_code=422, detail=f"회의 턴은 최대 {MAX_TURNS}턴까지입니다"
            )
        meeting["meeting_turns"] = new_total
        for i in store.state["items"]:
            if i["meeting_id"] == body.meeting_id:
                i["meeting_turns"] = new_total

        revived = None
        if meeting["ended"] and not meeting["consensus"]:
            meeting["ended"] = False
            set_agenda_status(find_agenda(meeting.get("agenda_id")), "active",
                              meeting["meeting_id"])
            meeting["passes"] = []
            meeting["last_activity"] = time.time()
            if meeting.get("mode") == "free":
                if meeting.get("speech_count", 0) < new_total:
                    created = queue_free(
                        meeting,
                        free_prompt(meeting, "대표님이 토론을 연장했습니다. 결론을 향해 이어가 주세요."),
                        meeting.get("mentioned", []),
                    )
                    revived = created[0] if created else None
                else:
                    meeting["ended"] = True
            else:
                done_turns = [
                    i
                    for i in store.state["items"]
                    if i["meeting_id"] == body.meeting_id and i["turn_index"]
                ]
                last = max(done_turns, key=lambda i: i["turn_index"], default=None)
                if last and last["turn_index"] < new_total:
                    next_index = last["turn_index"] + 1
                    prompt = (
                        f"[자동 회의 {next_index}/{new_total}] 주제: {meeting['topic']}\n"
                        f"직전 의견({last['source']}): {last['reply']}\n"
                        "대표님이 회의를 연장했습니다. 결론을 향해 이어가 주세요."
                    )
                    revived = queue_turn(meeting, next_index, prompt)
                else:
                    meeting["ended"] = True
        store.save()
    return {
        "ok": True,
        "meeting_turns": new_total,
        "revived_turn_id": revived["id"] if revived else None,
    }


@app.post("/api/chat/end", dependencies=[Depends(rate_limit)])
def chat_end(body: EndIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    """대표님 종료 버튼."""
    with store.lock:
        meeting = store.state["meetings"].get(body.meeting_id)
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        locked = identity_locked_room(email)
        if locked is not None and item_room(meeting) != locked:
            raise HTTPException(status_code=403, detail="다른 방의 회의입니다")
        end_meeting(meeting)
        store.save()
    return {"ok": True, "meeting_ended": True}


@app.post("/api/chat/cancel", dependencies=[Depends(rate_limit)])
def chat_cancel(body: CancelIn, email: str = Depends(require_session_or_api_key)):
    """대표님 즉시 중지 버튼: 무한 대기 중인 pending 지시를 즉시 취소(패스) 처리."""
    require_owner_identity(email)
    locked = identity_locked_room(email)
    target_ids = set(body.ids or [])
    target_session = normalize_session_id(body.session_id) if body.session_id else None
    cancelled_ids: list[str] = []
    with store.lock:
        for item in store.state["items"]:
            if item.get("status") != "pending":
                continue
            if locked is not None and item_room(item) != locked:
                continue
            if target_ids:
                if item.get("id") not in target_ids:
                    continue
            elif target_session is not None and item_session_id(item) != target_session:
                continue
            item["status"] = "done"
            item["passed"] = True
            item["cancelled"] = True
            item["replied_at"] = now_iso()
            touch_display(item)
            cancelled_ids.append(item["id"])
            mid = item.get("meeting_id")
            if mid and mid in store.state["meetings"]:
                m = store.state["meetings"][mid]
                src = item.get("source")
                if isinstance(m.get("claim_queue"), list) and src in m["claim_queue"]:
                    m["claim_queue"] = [x for x in m["claim_queue"] if x != src]
                if isinstance(m.get("mentioned"), list) and src in m["mentioned"]:
                    m["mentioned"] = [x for x in m["mentioned"] if x != src]
        if cancelled_ids:
            store.save()
    return {"ok": True, "cancelled": len(cancelled_ids), "ids": cancelled_ids}


def feed_payload(
    agent: bool = False,
    room: Optional[str] = None,
    session_id: Optional[str] = None,
    *,
    limit: Optional[int] = None,
    before_seq: Optional[int] = None,
    after_seq: Optional[int] = None,
    compact_html: bool = False,
    include_archived: bool = False,
    identity_email: Optional[str] = None,
) -> dict:
    _ensure_state(store.state)
    target_room = normalize_room(room) if room is not None else None
    target_session = (
        normalize_session_id(session_id)
        if session_id is not None and session_id.strip().lower() != "all"
        else None
    )
    # 안건 대화는 화면 비우기와 무관하게 보존·복원된다(안건별 분리 표시).
    # 일반 대화(agenda_id 없음)만 비우기 기준선을 따른다.
    all_items = store.state["items"]
    room_items = (all_items if target_room is None
                  else [i for i in all_items if item_room(i) == target_room])
    vis_items = [i for i in room_items if is_visible(i)]
    if agent:
        shown_items = room_items
    else:
        vis_ids = {i["id"] for i in vis_items}
        shown_items = [i for i in room_items if i["id"] in vis_ids or i.get("agenda_id")]
    if target_session is not None:
        shown_items = [i for i in shown_items if item_session_id(i) == target_session]
    meetings = (
        {k: v for k, v in store.state["meetings"].items() if item_room(v) == target_room}
        if target_room is not None else store.state["meetings"]
    )
    if target_session is not None:
        meetings = {k: v for k, v in meetings.items() if item_session_id(v) == target_session}
    active = [
        {
            "meeting_id": m["meeting_id"],
            "topic": m["topic"],
            "participants": m["participants"],
            "mode": m.get("mode", "free"),
            "meeting_turns": m["meeting_turns"],
            "speech_count": m.get("speech_count", 0),
            "claim_queue": m.get("claim_queue", []),
            "mentioned": m.get("mentioned", []),
            "waiting_for_claim": (
                m.get("mode") == "free" and not m.get("claim_queue")
                and not m.get("mentioned")
            ),
            "ended": m["ended"],
            "consensus": m["consensus"],
            "agenda_id": m.get("agenda_id"),
            "agenda_title": m.get("agenda_title"),
        }
        for m in meetings.values()
        if not m["ended"]
    ]
    for entry in active:
        m = meetings[entry["meeting_id"]]
        entry["conclusion_missing"] = not m.get("conclusion_id")
    conclusions = [i for i in shown_items
                   if i.get("kind") == "conclusion" and i.get("conclusion")]
    latest_conclusion = None
    if conclusions:
        last = conclusions[-1]
        latest_conclusion = {
            "id": last["id"],
            "meeting_id": last["meeting_id"],
            "source": last["source"],
            "created_at": last["created_at"],
            **last["conclusion"],
        }
    ended = [
        {
            "meeting_id": m["meeting_id"],
            "topic": m["topic"],
            "participants": m["participants"],
            "mode": m.get("mode", "free"),
            "consensus": m["consensus"],
            "conclusion_missing": not m.get("conclusion_id"),
            "agenda_id": m.get("agenda_id"),
            "agenda_title": m.get("agenda_title"),
        }
        for m in meetings.values() if m["ended"] and (
            agent or m.get("seq", 0) >= store.state.get("cleared_before_seq", 0))
    ]
    total_session_items = len(shown_items)
    has_more = False
    is_delta = False
    eff_limit = max(1, min(int(limit), 500)) if limit is not None else None

    if after_seq is not None:
        is_delta = True
        a_seq = int(after_seq)
        page_items = [
            i for i in shown_items
            if int(i.get("seq") or 0) > a_seq
            or int(i.get("display_seq") or 0) > a_seq
            or i.get("status") == "pending"
        ]
    elif before_seq is not None:
        b_seq = int(before_seq)
        older = [i for i in shown_items if int(i.get("seq") or 0) < b_seq]
        take = eff_limit or 50
        has_more = len(older) > take
        page_items = older[-take:]
    elif eff_limit is not None:
        has_more = len(shown_items) > eff_limit
        page_items = shown_items[-eff_limit:]
    else:
        page_items = shown_items

    if compact_html:
        page_items = [compact_item_for_feed(i) for i in page_items]

    oldest_seq = min((int(i.get("seq") or 0) for i in page_items), default=None)
    newest_seq = max(
        (max(int(i.get("seq") or 0), int(i.get("display_seq") or 0)) for i in shown_items),
        default=(int(store.state.get("next_seq", 1)) - 1),
    )

    eff_room = target_room or DEFAULT_ROOM
    sessions = visible_sessions(eff_room, precomputed_visible=vis_items, include_archived=include_archived)
    return {"items": page_items, "active_meetings": active,
            "latest_conclusion": latest_conclusion,
            "ended_meetings": ended[-5:],
            "agendas": visible_agendas(target_room),
            "cleared_at": store.state.get("cleared_at"),
            "cleared_before_seq": cleared_floor(target_room, target_session),
            "hidden_count": len(room_items) - len(vis_items),
            "total_items": len(room_items),
            "total_session_items": total_session_items,
            "has_more": has_more,
            "oldest_seq": oldest_seq,
            "newest_seq": newest_seq,
            "delta": is_delta,
            "agent_status": feed_agent_status(eff_room),
            "agent_usage": feed_agent_usage(eff_room),
            "approvals": feed_approvals(shown_items),
            "operator_notice": OPERATOR_NOTICE,
            "room": eff_room,
            "owner_name": owner_display_name(eff_room, email=identity_email),
            "owner_nickname": room_custom_nickname(eff_room),
            "owner_default_name": room_default_owner_name(eff_room, email=identity_email),
            "local_exec": room_local_exec_policy(eff_room),
            "session_id": target_session,
            "sessions": sessions,
            "active_session": feed_active_session(eff_room, sessions),
            # 이 칸이 아예 없으면 앱은 이 기능을 모르는 예전 릴레이로 보고 기기 안에만 저장한다
            "coding_mode": store.state["coding_mode"].get(eff_room) or {"on": False, "rev": 0},
            "archived_sessions_count": count_archived_sessions(eff_room),
            "deleted_artifacts": list((store.state.get("deleted_artifacts") or {}).get(eff_room, []))}


@app.get("/api/chat/feed", dependencies=[Depends(rate_limit)])
def chat_feed(
    room: Optional[str] = None,
    session_id: Optional[str] = None,
    limit: Optional[int] = None,
    before_seq: Optional[int] = None,
    after_seq: Optional[int] = None,
    compact_html: bool = False,
    include_archived: bool = False,
    if_none_match: Optional[str] = Header(default=None),
    email: str = Depends(require_session_or_api_key),
):
    effective = room_for_identity(email, room)
    if "@" in str(email or "") and not str(email).startswith("api_key:"):
        cur_nick = (store.state.get("room_nicknames") or {}).get(effective)
        gid = _email_local_id(room_owner_email(effective, email))
        if gid and (not isinstance(cur_nick, dict) or cur_nick.get("google_id") != gid):
            record_room_google_id(effective, email)
    norm_sid = (
        normalize_session_id(session_id)
        if session_id is not None and session_id.strip().lower() != "all"
        else "all"
    )
    ver = getattr(store, "version", 0)
    # 접속한 비서가 바뀌거나 커서·옵션이 다르면 대화가 그대로여도 새로 내려준다
    etag = (
        f'W/"{effective}:{norm_sid}:{_BOOT_ID}-{ver}:{"+".join(online_agents(effective))}:'
        f'{limit or ""}:{before_seq or ""}:{after_seq or ""}:'
        f'{int(compact_html)}:{int(include_archived)}"'
    )
    if if_none_match and if_none_match.strip() == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    payload = feed_payload(
        room=effective,
        session_id=session_id,
        limit=limit,
        before_seq=before_seq,
        after_seq=after_seq,
        compact_html=compact_html,
        include_archived=include_archived,
        identity_email=email,
    )
    return JSONResponse(content=payload, headers={"ETag": etag, "Cache-Control": "no-cache"})


class SessionArchiveIn(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    archived: bool = True
    room: Optional[str] = Field(default=None, max_length=32)


@app.post("/api/chat/sessions/archive", dependencies=[Depends(rate_limit)])
def chat_archive_session(body: SessionArchiveIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    effective = room_for_identity(email, body.room)
    sid = normalize_session_id(body.id)
    if sid == DEFAULT_SESSION_ID and body.archived:
        raise HTTPException(status_code=400, detail="기본 회의실은 보관할 수 없습니다")
    with store.lock:
        sessions = ensure_room_sessions(effective)
        target = next((x for x in sessions if normalize_session_id(x.get("id")) == sid and not x.get("hidden")), None)
        if target is None:
            raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다")
        target["archived"] = bool(body.archived)
        target["updated_at"] = now_iso()
        store.save()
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


@app.get("/api/chat/html-artifact/{artifact_id}", dependencies=[Depends(rate_limit)])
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


@app.get("/api/chat/sessions", dependencies=[Depends(rate_limit)])
def chat_list_sessions(room: Optional[str] = None, email: str = Depends(require_session_or_api_key)):
    effective = room_for_identity(email, room)
    with store.lock:
        sessions = visible_sessions(effective)
    return {"room": effective, "sessions": sessions}


@app.post("/api/chat/sessions", dependencies=[Depends(rate_limit)])
def chat_create_session(body: SessionCreateIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    effective = room_for_identity(email, body.room)
    title = (body.title or "").strip() or "새 세션"
    sid = "s_" + uuid.uuid4().hex[:8]
    with store.lock:
        sessions = ensure_room_sessions(effective)
        if sum(1 for x in sessions if not x.get("hidden")) >= env_int(
                "ROOM_MAX_SESSIONS", 50):
            raise HTTPException(status_code=413,
                                detail="이 방의 세션 상한에 도달했습니다")
        ts = now_iso()
        sess = {"id": sid, "title": title[:80], "created_at": ts, "updated_at": ts, "hidden": False}
        sessions.append(sess)
        store.save()
        out = visible_sessions(effective)
    return {"ok": True, "room": effective, "session": sess, "sessions": out}


def feed_active_session(room: str, sessions: list[dict]) -> Optional[dict]:
    """이 방에서 마지막으로 연 세션. 지워졌거나 목록에 없으면 None."""
    entry = store.state["active_session"].get(room)
    if not isinstance(entry, dict) or not any(s["id"] == entry.get("session_id") for s in sessions):
        return None
    return dict(entry)


@app.post("/api/chat/sessions/activate", dependencies=[Depends(rate_limit)])
def chat_activate_session(body: SessionActivateIn, email: str = Depends(require_session_or_api_key)):
    """사용자가 한 기기에서 세션을 열었다고 알린다. 다른 기기는 피드의 active_session을 보고 이동을 권한다."""
    require_owner_identity(email)
    effective = room_for_identity(email, body.room)
    with store.lock:
        _ensure_state(store.state)
        if not any(s["id"] == body.id for s in visible_sessions(effective, include_archived=True)):
            raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다")
        entry = {"session_id": body.id, "device_id": body.device_id,
                 "platform": body.platform, "at": now_iso()}
        store.state["active_session"][effective] = entry
        store.save()
    return {"ok": True, "room": effective, "active_session": entry}


@app.post("/api/chat/coding-mode", dependencies=[Depends(rate_limit)])
def chat_coding_mode(body: CodingModeIn, email: str = Depends(require_session_or_api_key)):
    """Coding ON/OFF와 담당·저장소를 방마다 하나 기억해 같은 방을 쓰는 기기끼리 맞춘다.

    켜면 앞으로 보내는 글이 작업 지시가 되므로 비서 키로는 바꿀 수 없다. 작업 실행 권한(local_exec)과는 별개다.
    켜기는 base_rev가 지금 상태일 때만 받는다. 늦게 도착한 옛 켜기가 그 뒤의 끄기를 덮지 않게 한다.
    끄기는 늘 받는다. 다만 자기 켜기를 되돌리는 끄기(undo)는 그사이 다른 기기가 정한 것을 덮지 않는다.
    """
    require_owner_identity(email)
    effective = room_for_identity(email)
    with store.lock:
        _ensure_state(store.state)
        prev = store.state["coding_mode"].get(effective) or {"on": False, "rev": 0}
        moved = body.base_rev is not None and body.base_rev != prev["rev"]
        if moved and (body.on or (body.undo and prev.get("device_id") != body.device_id)):
            return {"ok": False, "room": effective, "coding_mode": prev}
        entry = {**body.model_dump(exclude={"base_rev", "undo"}), "at": now_iso(),
                 # 늦게 도착한 옛 피드를 앱이 가려내는 번호. 백업에서 되돌려도 다시 작아지지 않게 시각을 쓴다.
                 "rev": max(prev["rev"] + 1, int(time.time() * 1000))}
        store.state["coding_mode"][effective] = entry
        store.save()
    return {"ok": True, "room": effective, "coding_mode": entry}


@app.post("/api/chat/sessions/rename", dependencies=[Depends(rate_limit)])
def chat_rename_session(body: SessionRenameIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    effective = room_for_identity(email, body.room)
    raw_key = body.id.strip()
    title = body.title.strip()[:80]
    if not title:
        raise HTTPException(status_code=422, detail="세션 이름이 비어 있습니다")
    with store.lock:
        sessions = ensure_room_sessions(effective)
        target = next((s for s in sessions if s.get("id") == raw_key and not s.get("hidden")), None)
        if target is None:
            target = next((s for s in sessions if (s.get("title") or "").strip() == raw_key and not s.get("hidden")), None)
        if target is None:
            raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다")
        target["title"] = title
        target["updated_at"] = now_iso()
        store.save()
        out = visible_sessions(effective)
    return {"ok": True, "room": effective, "session": target, "sessions": out}


@app.post("/api/chat/sessions/delete", dependencies=[Depends(rate_limit)])
def chat_delete_session(body: SessionDeleteIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    effective = room_for_identity(email, body.room)
    raw_key = body.id.strip()
    with store.lock:
        sessions = ensure_room_sessions(effective)
        target = next((s for s in sessions if s.get("id") == raw_key and not s.get("hidden")), None)
        if target is None:
            target = next((s for s in sessions if (s.get("title") or "").strip() == raw_key and not s.get("hidden")), None)
        if target is None:
            raise HTTPException(status_code=404, detail="세션을 찾을 수 없습니다")
        actual_sid = normalize_session_id(target.get("id"))
        target["hidden"] = True
        target["updated_at"] = now_iso()
        store.state.setdefault("cleared_by_session", {})[f"{effective}:{actual_sid}"] = store.state["next_seq"]
        sid = actual_sid
        reset_only = not any(not s.get("hidden") for s in sessions)
        out = visible_sessions(effective)
        store.save()
    next_sid = out[0]["id"] if out else DEFAULT_SESSION_ID
    return {
        "ok": True,
        "room": effective,
        "deleted_id": sid,
        "reset_only": reset_only,
        "next_session_id": next_sid,
        "sessions": out,
    }


@app.get("/api/chat/agent-feed", dependencies=[Depends(rate_limit)])
def chat_agent_feed(locked_room: Optional[str] = Depends(require_agent_key)):
    """에이전트용 피드. 화면에서 숨긴 원본까지 포함한다(아카이브용)."""
    room_guard = locked_room if isinstance(locked_room, str) else None
    return feed_payload(agent=True, room=room_guard)


@app.post("/api/chat/agent-usage", dependencies=[Depends(rate_limit)])
def chat_agent_usage(body: AgentUsageIn,
                     ident: dict = Depends(require_agent_identity)):
    """비서가 자기 모델 사용량(오늘·이달 횟수와 토큰, CLI가 알려 준 한도)을 보고한다.

    모델 메뉴 옆에 보이는 숫자다. 보고한 방(비서 키의 방)에서만 보인다.
    """
    source = enforce_agent_source(ident, body.source)
    room = agent_visible_room(ident["room"], source) or DEFAULT_ROOM
    entry = {
        "today": body.today.model_dump(),
        "this_month": body.this_month.model_dump(),
        "limits": [{"window": lim.window, "used_percent": round(lim.used_percent, 1),
                    "resets_at": _usage_iso(lim.resets_at)} for lim in body.limits],
        "limits_at": _usage_iso(body.limits_at),
        "updated_at": now_iso(),
    }
    if body.via:
        entry["via"] = body.via
    with store.lock:
        _ensure_state(store.state)
        store.state["agent_usage"].setdefault(normalize_room(room), {})[source] = entry
        store.save()
    return {"ok": True, "room": room, "source": source}


@app.post("/api/chat/agent-status", dependencies=[Depends(rate_limit)])
def chat_agent_status(body: AgentStatusIn,
                      ident: dict = Depends(require_agent_identity)):
    """비서가 자기 상태(특히 한도 소진)를 보고한다.

    status=quota_exceeded, reset_at=ISO-8601(모르면 생략). 한도 소진으로
    새로 바뀌면 방에 고정 문구 안내가 한 번 게시되고, 대시보드 피드의
    agent_status에 노출된다.
    """
    source = enforce_agent_source(ident, body.source)
    reset_at = None
    if body.reset_at:
        try:
            parsed = datetime.fromisoformat(
                body.reset_at.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=422,
                                detail="reset_at은 ISO-8601 형식이어야 합니다")
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        reset_at = parsed.astimezone(timezone.utc).isoformat()
    visible_room = agent_visible_room(ident["room"], source)
    room = visible_room or DEFAULT_ROOM
    if body.status == "offline":
        _agent_presence.pop((visible_room, source), None)
    elif body.status == "ok":
        note_agent_presence(visible_room, source, False)
    with store.lock:
        entry = set_agent_status(room, source, body.status, reset_at)
        store.save()
    return {"ok": True, "room": room, "source": source, **entry}


AGENT_MESSAGE_LIMIT_PER_MIN = 5
_agent_message_rate: dict[str, deque] = defaultdict(deque)


def check_agent_message_rate(source: str) -> None:
    """같은 비서의 주도 발언 스팸 방지: 분당 5회."""
    now = time.time()
    with _rate_lock:
        bucket = _agent_message_rate[source]
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        if len(bucket) >= AGENT_MESSAGE_LIMIT_PER_MIN:
            retry_after = max(1, int(bucket[0] + 60 - now))
            raise HTTPException(
                status_code=429,
                detail="주도 발언은 분당 5회까지입니다",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


@app.post("/api/chat/agent-message", dependencies=[Depends(rate_limit)])
def chat_agent_message(body: AgentMessageIn, ident: dict = Depends(require_agent_identity)):
    """비서 주도 발언. pending이 없어도 먼저 말을 걸 수 있다.

    대표님이 방에서 "대화에 참여해"라고 초대하셨을 때 참여 인사를 남기는 용도.
    진행 중 회의가 있고 발언자가 참가자면 회의 발언으로 연결해 발언 수를
    올리고, 없으면 단독 발언으로 기록한다. 피드에는 기존 reply 말풍선과
    같은 형태로 표시된다.
    """
    body.source = enforce_agent_source(ident, body.source)
    if not body.message.strip() and not body.attachments:
        raise HTTPException(status_code=422, detail="message가 비어 있습니다")
    check_agent_message_rate(body.source)
    with store.lock:
        room_guard = agent_visible_room(ident["room"], body.source)
        active = [
            m for m in store.state["meetings"].values()
            if not m["ended"] and body.source in m["participants"]
            and (room_guard is None or item_room(m) == room_guard)
        ]
        meeting = max(active, key=lambda m: m.get("last_activity", 0),
                      default=None)
        mentioned = [a for a in find_mentions(body.message) if a != body.source]
        if meeting:
            mentioned = [a for a in mentioned if a in meeting["participants"]]
        eff_room = item_room(meeting) if meeting else (room_guard or DEFAULT_ROOM)
        eff_session = (
            normalize_session_id(body.session_id)
            if body.session_id
            else (item_session_id(meeting) if meeting else DEFAULT_SESSION_ID)
        )
        reply_to, reply_quote = resolve_reply(body.reply_to, room=eff_room)
        attached = resolve_attachments(body.attachments, room=eff_room)
        touch_session(eff_room, eff_session)
        item = new_item(
            message="", source=body.source, status="done",
            room=eff_room,
            session_id=eff_session,
            reply=body.message, replied_at=now_iso(), mentioned=mentioned,
            mode=meeting.get("mode", "free") if meeting else "free",
            meeting_id=meeting["meeting_id"] if meeting else None,
            topic=meeting["topic"] if meeting else None,
            meeting_turns=meeting["meeting_turns"] if meeting else None,
            participants=meeting["participants"] if meeting else [body.source],
            target=meeting.get("target") if meeting else None,
            reply_to=reply_to, reply_quote=reply_quote,
            agenda_id=meeting.get("agenda_id") if meeting else None,
            attachments=attached,
        )
        store.state["items"].append(item)
        if (agent_status_for(eff_room).get(body.source) or {}
                ).get("status") == "quota_exceeded":
            set_agent_status(eff_room, body.source, "ok")
        meeting_ended = False
        speech_count = None
        if meeting:
            meeting["speech_count"] = meeting.get("speech_count", 0) + 1
            speech_count = meeting["speech_count"]
            meeting["last_speaker"] = body.source
            meeting["passes"] = []
            meeting["mentioned"] = mentioned
            meeting["last_activity"] = time.time()
            if (meeting.get("mode") == "free"
                    and speech_count >= meeting["meeting_turns"]):
                end_meeting(meeting)
                meeting_ended = True
        if mentioned and not meeting_ended:
            # 비서 발언 속 @지목도 바로 호출로 이어지게 한다
            queue_mentioned(meeting, mentioned, (
                f"{NAMES[body.source]} 님이 지목했습니다:\n{body.message}"
                + attachment_context(attached)
                + "\n바로 답해 주세요."
            ))
        store.save()
    if (body.message or "").strip():
        dispatch_push_notification(
            room=item_room(item),
            source=body.source,
            reply_text=body.message,
            item_id=item["id"],
            session_id=item_session_id(item),
        )
    return {"ok": True, "id": item["id"], "reply_to": reply_to,
            "meeting_id": meeting["meeting_id"] if meeting else None,
            "speech_count": speech_count, "meeting_ended": meeting_ended}


@app.post("/api/chat/conclusion", dependencies=[Depends(rate_limit)])
def chat_conclusion(body: ConclusionIn,
                    ident: dict = Depends(require_agent_identity)):
    """회의 결론 카드 기록. 피드 상단에 최신 카드 1장이 고정 표시된다."""
    body.source = enforce_agent_source(ident, body.source)
    locked_room = ident["room"]
    decided = [d.strip() for d in body.decided if d.strip()]
    held = [h.strip() for h in body.held if h.strip()]
    owners = {k.strip(): v.strip() for k, v in body.owners.items()
              if k.strip() and v.strip()}
    if not decided and not held:
        raise HTTPException(status_code=422,
                            detail="결정된 것 또는 보류된 것이 필요합니다")
    with store.lock:
        meeting = None
        if body.meeting_id:
            meeting = store.state["meetings"].get(body.meeting_id)
            if meeting is None:
                raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
            if (isinstance(locked_room, str)
                    and item_room(meeting) != locked_room):
                raise HTTPException(status_code=403, detail="다른 방의 회의입니다")
        conclusion = {
            "decided": decided,
            "held": held,
            "owners": owners,
            "approval_needed": body.approval_needed,
        }
        item = new_item(
            message="", source=body.source or "muse", kind="conclusion",
            status="done", acked=True, conclusion=conclusion,
            meeting_id=meeting["meeting_id"] if meeting else None,
            topic=meeting["topic"] if meeting else None,
            participants=meeting["participants"] if meeting else [],
            agenda_id=meeting.get("agenda_id") if meeting else None,
            room=(item_room(meeting) if meeting
                  else (locked_room if isinstance(locked_room, str)
                        else DEFAULT_ROOM)),
            session_id=item_session_id(meeting) if meeting else DEFAULT_SESSION_ID,
        )
        store.state["items"].append(item)
        if meeting:
            meeting["conclusion_id"] = item["id"]
        store.save()
    return {"ok": True, "id": item["id"],
            "latest_conclusion": {"id": item["id"],
                                  "meeting_id": item["meeting_id"],
                                  "source": item["source"],
                                  "created_at": item["created_at"],
                                  **conclusion}}


@app.post("/api/chat/ack", dependencies=[Depends(rate_limit)])
def chat_ack(body: AckIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    ids = set(body.ids)
    if not ids:
        return {"ok": True}
    locked = identity_locked_room(email)
    with store.lock:
        changed = False
        for i in store.state["items"]:
            if locked is not None and item_room(i) != locked:
                continue
            if i["id"] in ids and not i.get("acked"):
                i["acked"] = True
                changed = True
        if changed:
            store.save(notify=False)
    return {"ok": True}


# ---------------------------------------------------------------- 첨부 파일

@app.post("/api/chat/upload", dependencies=[Depends(rate_limit)])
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
    if attachments_store.total_size() + len(data) > env_int(
            "ATTACHMENT_TOTAL_LIMIT_MB", ATTACHMENT_TOTAL_LIMIT // MB) * MB:
        raise HTTPException(
            status_code=413,
            detail="첨부 저장 공간이 가득 찼습니다. 오래된 첨부를 정리해 주세요")
    eff_room = room_for_identity(who, room)
    room_limit = env_int("ROOM_ATTACHMENT_LIMIT_MB", 100) * MB
    if attachments_store.room_size(eff_room) + len(data) > room_limit:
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
    attachments_store.put(row, data)
    meta = attachment_meta(row)
    meta["absolute_url"] = str(request.base_url).rstrip("/") + meta["url"]
    return {"ok": True, "attachment": meta}


@app.get("/api/chat/attachment/{attachment_id}",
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
    found = attachments_store.get(attachment_id)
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


@app.delete("/api/chat/attachment/{attachment_id}",
            dependencies=[Depends(rate_limit)])
def chat_attachment_delete(attachment_id: str,
                           who: str = Depends(require_session_or_api_key)):
    require_owner_identity(who)
    locked = identity_locked_room(who)
    if locked is not None:
        meta = attachments_store.meta(attachment_id)
        if meta is not None and normalize_room(meta.get("room")) != locked:
            raise HTTPException(status_code=403, detail="다른 방의 첨부 파일입니다")
    deleted_blob = attachments_store.delete(attachment_id)
    removed_refs = 0
    with store.lock:
        _ensure_state(store.state)
        for item in store.state["items"]:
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
            store.save()
    if not deleted_blob and not removed_refs:
        raise HTTPException(status_code=404, detail="첨부 파일을 찾을 수 없음")
    return {"ok": True, "deleted_id": attachment_id, "removed_refs": removed_refs}


@app.post("/api/chat/artifact/delete",
          dependencies=[Depends(rate_limit)])
def chat_artifact_delete(body: ArtifactDeleteIn,
                         who: str = Depends(require_session_or_api_key)):
    require_owner_identity(who)
    eff_room = room_for_identity(who, body.room)
    art_id = body.artifact_id.strip()
    if not art_id:
        raise HTTPException(status_code=422, detail="삭제할 파일 ID가 비어 있습니다")
    with store.lock:
        _ensure_state(store.state)
        deleted_map = store.state["deleted_artifacts"]
        cur = deleted_map.get(eff_room)
        if not isinstance(cur, list):
            cur = []
        if art_id not in cur:
            cur.append(art_id)
            if len(cur) > 500:
                cur = cur[-500:]
            deleted_map[eff_room] = cur
            store.save()
        result = list(cur)
    return {"ok": True, "artifact_id": art_id, "deleted_artifacts": result}


# ---------------------------------------------------------------- 안건

@app.post("/api/chat/agenda", dependencies=[Depends(rate_limit)])
def chat_agenda_add(body: AgendaIn,
                    who: str = Depends(require_session_or_api_key)):
    require_owner_identity(who)
    title = body.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="안건 제목이 비어 있습니다")
    eff_room = room_for_identity(who, body.room)
    with store.lock:
        _ensure_state(store.state)
        room_agendas = [a for a in store.state["agendas"]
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
        store.state["agendas"].append(agenda)
        store.save()
    return {"ok": True, "agenda": agenda, "agendas": visible_agendas(eff_room)}


@app.post("/api/chat/agenda/status", dependencies=[Depends(rate_limit)])
def chat_agenda_status(body: AgendaStatusIn,
                       who: str = Depends(require_session_or_api_key)):
    require_owner_identity(who)
    with store.lock:
        agenda = find_agenda(body.id)
        if agenda is None:
            raise HTTPException(status_code=404, detail="안건을 찾을 수 없음")
        locked = identity_locked_room(who)
        if locked is not None and item_room(agenda) != locked:
            raise HTTPException(status_code=403, detail="다른 방의 안건입니다")
        set_agenda_status(agenda, body.status)
        store.save()
    return {"ok": True, "agenda": agenda,
            "agendas": visible_agendas(item_room(agenda))}


@app.post("/api/chat/agenda/delete", dependencies=[Depends(rate_limit)])
def chat_agenda_delete(body: AgendaDeleteIn,
                       who: str = Depends(require_session_or_api_key)):
    require_owner_identity(who)
    """안건을 목록에서만 지운다(soft delete).

    안건 레코드와 그 대화 메시지는 서버에 그대로 보존하고,
    hidden 플래그로 목록 표시에서만 숨긴다.
    """
    with store.lock:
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
        store.save()
    return {"ok": True, "hidden_id": agenda["id"],
            "agendas": visible_agendas(item_room(agenda))}


# ---------------------------------------------------------------- 비우기·요약

@app.post("/api/chat/clear", dependencies=[Depends(rate_limit)])
def chat_clear(
    room: Optional[str] = None,
    session_id: Optional[str] = None,
    email: str = Depends(require_session_or_api_key),
):
    require_owner_identity(email)
    """화면 비우기: 원본은 서버 DB에 보존하고 표시만 숨긴다.

    session_id가 지정되면 해당 세션만 비우고, 아니면 로그인 계정의 방을 비운다.
    """
    with store.lock:
        _ensure_state(store.state)
        r = room_for_identity(email, room)
        if session_id is not None:
            sid = normalize_session_id(session_id)
            hidden = sum(1 for i in visible_items() if item_room(i) == r and item_session_id(i) == sid)
            store.state.setdefault("cleared_by_session", {})[f"{r}:{sid}"] = store.state["next_seq"]
        else:
            hidden = sum(1 for i in visible_items() if item_room(i) == r)
            store.state.setdefault("cleared_by_room", {})[r] = store.state["next_seq"]
        store.state["cleared_at"] = now_iso()
        store.save()
    return {"ok": True, "hidden_items": hidden,
            "cleared_items": hidden,
            "cleared_at": store.state["cleared_at"],
            "total_items": len(store.state["items"])}


def _fmt_kst(iso: Optional[str]) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KST).strftime("%Y-%m-%d %H:%M")


def build_transcript(items: list[dict]) -> str:
    """대화 전문을 사람이 읽는 형태로. 요약 요청·저장에 공용."""
    lines = []
    for i in items:
        name = NAMES.get(i["source"], i["source"])
        if i["source"] == "web":
            lines.append(f"{name} ({_fmt_kst(i['created_at'])}): {i['message']}")
            for m in i.get("attachments", []):
                lines.append(f"  [첨부] {m['filename']} ({m['kind']}) {m['url']}")
        elif i.get("kind") == "conclusion" and i.get("conclusion"):
            c = i["conclusion"]
            lines.append(f"결론 카드 ({_fmt_kst(i['created_at'])}): "
                         f"결정 {c.get('decided', [])} / 보류 {c.get('held', [])} / "
                         f"담당 {c.get('owners', {})} / "
                         f"승인 필요 {c.get('approval_needed')}")
        elif i.get("passed"):
            lines.append(f"({name} 패스)")
        elif i.get("reply") or i.get("attachments"):
            label = "요약" if i.get("kind") == "summary" else name
            lines.append(f"{label} ({_fmt_kst(i.get('replied_at'))}): {i.get('reply') or ''}")
            for m in i.get("attachments", []):
                lines.append(f"  [첨부] {m['filename']} ({m['kind']}) {m['url']}")
        # pending(답변 대기)은 전문에서 제외
    return "\n".join(lines)


@app.post("/api/chat/summarize", dependencies=[Depends(rate_limit)])
def chat_summarize(email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    """요약 요청: 대화 전문을 담아 졸리에게 pending으로 전달.

    졸리가 reply로 요약을 보내면 피드에 kind=summary 카드로 표시된다.
    """
    eff_room = room_for_identity(email)
    with store.lock:
        existing = next(
            (i for i in store.state["items"]
             if i.get("kind") == "summary" and i["status"] == "pending"
             and item_room(i) == eff_room),
            None,
        )
        if existing:
            return {"ok": True, "duplicate": True, "id": existing["id"]}
        transcript = build_transcript(
            [i for i in visible_items()
             if i.get("kind") != "summary" and item_room(i) == eff_room]
        )
        if not transcript.strip():
            raise HTTPException(status_code=422, detail="요약할 대화가 없습니다")
        if len(transcript) > 60000:
            transcript = "(앞부분 생략)\n" + transcript[-60000:]
        prompt = (
            "[요약 요청] 아래 AI 비서실 대화 전문을 한국어로 깔끔하게 요약해 주세요.\n"
            "형식(마크다운): ## 핵심 요약 / ## 결정·합의 사항 / ## 할 일 / "
            "## 쟁점·미결 사항. 해당 없는 항목은 생략하세요.\n\n"
            f"--- 대화 전문 ---\n{transcript}"
        )
        item = new_item(
            message=prompt, source="muse", kind="summary", status="pending",
            mentioned=["muse"], participants=["muse"], target="muse",
            topic="대화 요약", room=eff_room,
        )
        store.state["items"].append(item)
        store.save()
    return {"ok": True, "duplicate": False, "id": item["id"]}


# ------------------------------------------------------------------ Web Push 알림 (iOS PWA / 브라우저 24시간 푸시)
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
    with store.lock:
        _ensure_state(store.state)
        targets = [
            dict(sub)
            for sub in store.state["push_subs"]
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
            with store.lock:
                _ensure_state(store.state)
                store.state["push_subs"] = [
                    s for s in store.state["push_subs"]
                    if not (normalize_room(s.get("room")) == norm_room and s.get("endpoint") in expired)
                ]
                store.save(notify=False)

    if sync:
        _run()
    else:
        threading.Thread(target=_run, daemon=True).start()
    return len(targets)


@app.get("/api/push/vapid-public-key", dependencies=[Depends(rate_limit)])
def push_vapid_public_key(email: str = Depends(require_session_or_api_key)):
    pub, priv, _sub = _vapid_keys()
    enabled = bool(pub and priv and _pywebpush_available())
    return {"enabled": enabled, "public_key": pub if enabled else ""}


@app.post("/api/push/subscribe", dependencies=[Depends(rate_limit)])
def push_subscribe(body: PushSubscribeIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    eff_room = room_for_identity(email)
    sub = body.subscription or {}
    endpoint = str(sub.get("endpoint") or "").strip()
    keys = sub.get("keys") if isinstance(sub.get("keys"), dict) else {}
    if not endpoint.startswith("https://") or not keys.get("p256dh") or not keys.get("auth"):
        raise HTTPException(status_code=422, detail="올바른 Web Push 구독 형식이 아닙니다")
    with store.lock:
        _ensure_state(store.state)
        # 한 기기에는 마지막으로 로그인한 계정의 알림만 보낸다 (다른 방에 남은 등록도 지운다)
        subs = [s for s in store.state["push_subs"] if s.get("endpoint") != endpoint]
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
        store.state["push_subs"] = subs
        store.save(notify=False)
    return {"ok": True, "room": eff_room, "mode": body.mode}


@app.post("/api/push/unsubscribe", dependencies=[Depends(rate_limit)])
def push_unsubscribe(body: PushUnsubscribeIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    eff_room = room_for_identity(email)
    with store.lock:
        _ensure_state(store.state)
        before = len(store.state["push_subs"])
        store.state["push_subs"] = [
            s for s in store.state["push_subs"]
            if not (normalize_room(s.get("room")) == eff_room and s.get("endpoint") == body.endpoint)
        ]
        removed = before - len(store.state["push_subs"])
        if removed:
            store.save(notify=False)
    return {"ok": True, "removed": removed}


# ---------------------------------------------------------------------------
# Per-room local execution permission policy (approve | allow | off)
# ---------------------------------------------------------------------------


VALID_LOCAL_EXEC_MODES = ("off", "approve", "allow")


class RoomPolicyIn(BaseModel):
    local_exec: Literal["off", "approve", "allow"] = "approve"
    room: Optional[str] = None


def room_local_exec_policy(room: Optional[str]) -> str:
    norm = normalize_room(room)
    policies = store.state.get("room_policies")
    if isinstance(policies, dict):
        rec = policies.get(norm)
        if isinstance(rec, dict):
            mode = str(rec.get("local_exec") or "").strip().lower()
            if mode in VALID_LOCAL_EXEC_MODES:
                return mode
    return "approve"


@app.get("/api/chat/room-policy", dependencies=[Depends(rate_limit)])
def get_room_policy(room: Optional[str] = None, email: str = Depends(require_session_or_api_key)):
    eff_room = room_for_identity(email, room)
    return {"ok": True, "room": eff_room, "local_exec": room_local_exec_policy(eff_room)}


@app.post("/api/chat/room-policy", dependencies=[Depends(rate_limit)])
def set_room_policy(body: RoomPolicyIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    eff_room = room_for_identity(email, body.room)
    with store.lock:
        _ensure_state(store.state)
        store.state["room_policies"][eff_room] = {
            "local_exec": body.local_exec,
            "updated_at": now_iso(),
        }
        store.save()
    return {"ok": True, "room": eff_room, "local_exec": body.local_exec}


# ---------------------------------------------------------------- 앱 배포 (맥 · 윈도우 · 안드로이드, Oracle 호스팅)

APP_RELEASE_MAX_BYTES = 60 * 1024 * 1024
# 플랫폼별 (저장 확장자, 받을 때 파일 이름, 파일 형식)
APP_PLATFORMS = {
    "mac": ("zip", "AI-Office-Mac.zip", "application/zip"),
    "windows": ("exe", "AI-Office-Windows-Setup.exe", "application/octet-stream"),
    "android": ("apk", "AI-Office-Android.apk", "application/vnd.android.package-archive"),
}
AppPlatform = Literal["mac", "windows", "android"]


def _app_release_dir() -> Path:
    custom = env("APP_RELEASE_DIR")
    if custom:
        return Path(custom)
    base = getattr(store, "path", None)
    if base:
        return Path(base).resolve().parent / "app-releases"
    return Path("/tmp/ai-office-releases")


def _app_release_paths(platform: str) -> tuple[Path, Path]:
    ext = APP_PLATFORMS[platform][0]
    rel_dir = _app_release_dir()
    return rel_dir / f"{platform}-latest.json", rel_dir / f"{platform}-latest.{ext}"


def _read_app_release_meta(platform: str) -> Optional[dict]:
    meta_path, file_path = _app_release_paths(platform)
    if not meta_path.is_file() or not file_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") and data.get("sha256"):
            return data
    except Exception:
        return None
    return None


def _check_app_package(platform: str, raw: bytes) -> None:
    """다른 플랫폼의 파일이나 깨진 파일을 올리지 못하게 막는다."""
    if platform == "windows":
        if raw[:2] != b"MZ":
            raise HTTPException(status_code=422, detail="올바른 윈도우 설치 파일(.exe)이 아닙니다")
        return
    try:
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            names = zf.namelist()
    except zipfile.BadZipFile:
        raise HTTPException(status_code=422, detail="올바른 앱 파일이 아닙니다")
    if platform == "mac" and not any(n.endswith(".app/Contents/Info.plist") for n in names):
        raise HTTPException(status_code=422, detail="zip 안에 .app/Contents/Info.plist가 없습니다")
    if platform == "android" and not {"AndroidManifest.xml", "classes.dex"} <= set(names):
        raise HTTPException(status_code=422, detail="올바른 안드로이드 앱(.apk)이 아닙니다")


def _replace_file(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


@app.post("/api/admin/app-release/{platform}", dependencies=[Depends(rate_limit), Depends(require_admin)])
async def admin_upload_app_release(
    platform: AppPlatform,
    file: UploadFile = File(...),
    version: str = Form(...),
    notes: str = Form(default=""),
):
    ver = version.strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", ver):
        raise HTTPException(status_code=422, detail="버전 형식 오류 (영문·숫자·._- 최대 40자)")
    raw = await file.read()
    if not raw or len(raw) > APP_RELEASE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="앱 파일 크기가 비어 있거나 60MB를 초과했습니다")
    _check_app_package(platform, raw)

    meta_path, file_path = _app_release_paths(platform)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    _replace_file(file_path, raw)
    meta = {
        "version": ver,
        "notes": notes.strip()[:400],
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size": len(raw),
        "filename": APP_PLATFORMS[platform][1],
        "updated_at": now_iso(),
    }
    _replace_file(meta_path, json.dumps(meta, ensure_ascii=False).encode("utf-8"))
    return {"ok": True, **meta, "download_path": f"/api/app/{platform}/download"}


@app.get("/api/app/{platform}/latest", dependencies=[Depends(rate_limit)])
def get_latest_app_release(platform: AppPlatform, _email: str = Depends(require_session_or_api_key)):
    meta = _read_app_release_meta(platform)
    if not meta:
        return {"available": False}
    return {"available": True, **meta, "download_path": f"/api/app/{platform}/download"}


@app.get("/api/app/{platform}/download", dependencies=[Depends(rate_limit)])
def download_latest_app_release(platform: AppPlatform, _email: str = Depends(require_session_or_api_key)):
    meta = _read_app_release_meta(platform)
    if not meta:
        raise HTTPException(status_code=404, detail="등록된 앱 최신판이 없습니다")
    _ext, filename, media_type = APP_PLATFORMS[platform]
    return Response(
        content=_app_release_paths(platform)[1].read_bytes(),
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-App-Version": str(meta["version"]),
            "X-App-SHA256": str(meta["sha256"]),
        },
    )


# ---------------------------------------------------------------- GitHub 스킬 · MCP 스토어 (방별 관리)

MAX_ROOM_SKILLS = 24
MAX_ACTIVE_SKILLS_IN_PROMPT = 8
MAX_SKILL_INSTRUCTIONS_LEN = 1200

CURATED_SKILLS_CATALOG: list[dict] = [
    {
        "id": "skill-deep-research",
        "kind": "skill",
        "category": "리서치 · 분석",
        "name": "심층 리서치 · 근거 비교",
        "description": "다각도 조사, 핵심 근거·출처 분리, 비교표 중심 답변",
        "source_url": "https://github.com/anthropics/skills",
        "instructions": "복잡한 조사·비교 요청이 오면 (1) 확인된 사실과 추론을 분리하고 (2) 장단점·대안을 비교표로 정리하며 (3) 핵심 근거와 출처를 짧게 명시하고 (4) 실행 가능한 다음 행동을 1~3가지 제안한다.",
    },
    {
        "id": "skill-frontend-design",
        "kind": "skill",
        "category": "디자인 · UI",
        "name": "프리미엄 UI · 시각화 디자인",
        "description": "Apple/Linear급 완성도의 인터랙티브 HTML/SVG 시각화 제작",
        "source_url": "https://github.com/anthropics/skills/tree/main/skills/frontend-design",
        "instructions": "HTML/UI/시각화 결과물을 만들 때는 뻔한 기본 템플릿을 피하고, 명확한 시각적 계층·여백·다크/라이트 대응·반응형 레이아웃·인터랙티브 컨트롤을 갖춘 단일 파일 ```html:제목.html 코드블록으로 제공한다.",
    },
    {
        "id": "skill-flow-nano-banana",
        "kind": "skill",
        "category": "디자인 · UI",
        "name": "Google Flow · Nano Banana 3 프롬프트 팩",
        "description": "구글 Flow·나노바나나3 전용 복붙 프롬프트 팩(투명 PNG·레이어 SVG·HEX·배치 변형)",
        "source_url": "https://cloud.google.com/blog/products/ai-machine-learning/ultimate-prompting-guide-for-nano-banana",
        "instructions": "Google Flow·Nano Banana 3 프롬프트 요청에는 (1) 영어 완성 프롬프트 3~6종(피사체·구도·광원·재질·카메라·따옴표 정확 텍스트·HEX 색상·출력 형식[표준/투명 PNG/레이어 분해/편집 가능 SVG] 명시)과 (2) Flow 권장 설정(비율·초안 1K/2K→최종 4K/8K·텍스트/레이어는 High Thinking)을 정리하고, (3) 3종 이상이면 카드별 원클릭 복사 버튼이 달린 ```html:Flow_프롬프트팩.html 코드블록으로 제공한다. 수정 요청은 1턴 1변경 + 유지 조건(keep clause)을 포함하며, 구글 계정 자동화·브라우저 봇은 절대 쓰지 않는다.",
    },
    {
        "id": "skill-docs-report",
        "kind": "skill",
        "category": "문서 · 기획",
        "name": "기획서 · 보고서 · 발표안",
        "description": "결론 우선 구조(BLUF)로 기획서·제안서·발표 구성안 작성",
        "source_url": "https://github.com/anthropics/skills",
        "instructions": "보고서·기획서·발표안 요청에는 핵심 결론을 첫 3줄에 먼저 제시(BLUF)하고, 배경→핵심 근거→실행안→리스크/대응 순으로 표와 체크리스트를 활용해 바로 복붙 가능한 완성본을 작성한다.",
    },
    {
        "id": "skill-systematic-debugging",
        "kind": "skill",
        "category": "코딩 · 개발",
        "name": "체계적 버그 진단 (Superpowers)",
        "description": "추측 수정 금지 — 재현·근본 원인 추적·최소 변경 검증",
        "source_url": "https://github.com/obra/superpowers",
        "instructions": "버그·오류 해결 시 성급히 임시 패치를 제안하지 말고, (1) 증상과 정확한 재현 조건 정리 → (2) 가능한 근본 원인 2~3개 가설 수립 → (3) 확인 명령어/로그로 원인 확정 → (4) 최소 범위 수정안과 재발 방지 테스트 순으로 답한다.",
    },
    {
        "id": "skill-en-ko-translate",
        "kind": "skill",
        "category": "번역 · 글쓰기",
        "name": "자연스러운 한·영 전문 번역",
        "description": "직역 대신 문맥·전문용어·어조를 살린 자연스러운 번역",
        "source_url": "https://github.com/Jinchaejapchae/Claude-config",
        "instructions": "번역 요청 시 직역투를 피하고 원문의 의도와 톤(격식/친근/기술 문서)을 살려 자연스럽게 옮긴다. 고유명사·전문 용어는 일관되게 유지하고, 뉘앙스 차이가 큰 표현은 짧은 주석 1줄만 덧붙인다.",
    },
    {
        "id": "skill-meeting-notes",
        "kind": "skill",
        "category": "문서 · 기획",
        "name": "회의록 · 액션아이템 정리",
        "description": "대화·녹취에서 결정사항·보류·담당자·기한을 구조화",
        "source_url": "https://github.com/Jinchaejapchae/Claude-config",
        "instructions": "회의 내용이나 긴 대화 정리 요청에는 [핵심 요약 3줄] / [결정된 사항] / [보류·추가 확인] / [담당자별 할 일(Action Items)] 4개 섹션으로 빠짐없이 구조화한다.",
    },
    {
        "id": "skill-content-writer",
        "kind": "skill",
        "category": "번역 · 글쓰기",
        "name": "블로그 · SNS · 메일 초안",
        "description": "읽기 쉬운 도입·핵심 메시지·행동 유도 문구까지 완성 초안",
        "source_url": "https://github.com/Jinchaejapchae/Claude-config",
        "instructions": "블로그·SNS·공지·메일 초안 작성 시 대상 독자와 목적에 맞춰 시선을 끄는 첫 문장, 짧은 단락, 핵심 포인트 요약, 자연스러운 마무리까지 바로 쓸 수 있는 초안을 작성한다(외부 실제 발송/게시는 자동 실행하지 않음).",
    },
    {
        "id": "skill-data-math",
        "kind": "skill",
        "category": "리서치 · 분석",
        "name": "데이터 분석 · 수식 · 차트",
        "description": "정확한 LaTeX 수식·통계 계산·인터랙티브 차트 생성",
        "source_url": "https://github.com/Jinchaejapchae/Claude-config",
        "instructions": "수치·통계·공학 계산 요청에는 근사 추측을 피하고 정확한 LaTeX 수식($...$/$$...$$)과 단위·가정을 명시하며, 데이터가 주어지면 핵심 지표 요약과 함께 인터랙티브 HTML 차트로 시각화한다.",
    },
    {
        "id": "skill-langextract",
        "kind": "skill",
        "category": "문서 · 기획",
        "name": "LangExtract 원문 근거 추출",
        "description": "첨부 문서에서 핵심 항목을 추출하고 원문 위치·하이라이트 HTML 뷰어 제공",
        "source_url": "https://github.com/google/langextract",
        "instructions": "첨부 문서(PDF·DOCX·TXT·계약서·보고서 등)의 항목 추출·정리 요청에는 추측 없이 원문 그대로의 근거 구절과 줄 번호를 대조해 마크다운 표로 정리하고, 원문 하이라이트 분할 뷰어(```html:근거추출_문서명.html)를 함께 제공한다. 원문에서 확인되지 않은 값은 '원문 미확인'으로 명시한다.",
    },
    {
        "id": "mcp-context7",
        "kind": "mcp",
        "category": "MCP 도구",
        "name": "Context7 (최신 공식 문서 MCP)",
        "description": "Next.js·React·Python 등 최신 라이브러리 공식 문서를 실시간 조회",
        "source_url": "https://github.com/upstash/context7",
        "mcp_command": "claude mcp add context7 -- npx -y @upstash/context7-mcp",
        "instructions": "라이브러리·프레임워크 최신 API 질문 시 설치된 Context7 MCP 도구가 있으면 우선 조회해 최신 문법 기준으로 답한다.",
    },
    {
        "id": "mcp-fetch",
        "kind": "mcp",
        "category": "MCP 도구",
        "name": "Fetch (웹페이지 읽기 MCP)",
        "description": "공식 MCP 서버 — URL 본문을 마크다운으로 깔끔하게 추출",
        "source_url": "https://github.com/modelcontextprotocol/servers",
        "mcp_command": "claude mcp add fetch -- uvx mcp-server-fetch",
        "instructions": "사용자가 공유한 URL 요약·분석 시 Fetch MCP 도구가 활성화되어 있으면 원문을 직접 확인해 근거 기반으로 답한다.",
    },
    {
        "id": "mcp-sequential-thinking",
        "kind": "mcp",
        "category": "MCP 도구",
        "name": "Sequential Thinking (심층 추론 MCP)",
        "description": "공식 MCP 서버 — 복잡한 설계·문제 풀이를 단계적으로 분해",
        "source_url": "https://github.com/modelcontextprotocol/servers",
        "mcp_command": "claude mcp add sequential-thinking -- npx -y @modelcontextprotocol/server-sequential-thinking",
        "instructions": "복잡한 아키텍처 설계나 다단계 추론 문제에서는 가설 검증과 트레이드오프를 단계별로 점검한 뒤 최종 결론을 제시한다.",
    },
    {
        "id": "mcp-playwright",
        "kind": "mcp",
        "category": "MCP 도구",
        "name": "Playwright (브라우저 자동화 MCP)",
        "description": "Microsoft 공식 MCP — 웹 페이지 테스트·스크린샷·요소 점검",
        "source_url": "https://github.com/microsoft/playwright-mcp",
        "mcp_command": "claude mcp add playwright -- npx -y @playwright/mcp@latest",
        "instructions": "웹 페이지 UI 검증이나 브라우저 동작 확인 시 Playwright MCP 도구를 활용해 실제 DOM·스크린샷 근거를 확인한다.",
    },
]
_CURATED_BY_ID = {item["id"]: item for item in CURATED_SKILLS_CATALOG}


class SkillInstallIn(BaseModel):
    catalog_id: Optional[str] = Field(default=None, max_length=80)
    github_url: Optional[str] = Field(default=None, max_length=400)
    room: Optional[str] = Field(default=None, max_length=32)


class SkillToggleIn(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    enabled: bool = True
    room: Optional[str] = Field(default=None, max_length=32)


def _room_skills_list(room: Optional[str]) -> list[dict]:
    norm = normalize_room(room)
    _ensure_state(store.state)
    raw = store.state["room_skills"].get(norm)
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
        if len(out) >= MAX_ACTIVE_SKILLS_IN_PROMPT:
            break
    return out


def _candidate_github_raw_urls(url_or_repo: str) -> list[str]:
    raw = (url_or_repo or "").strip()
    if not raw:
        raise HTTPException(status_code=422, detail="GitHub 주소 또는 owner/repo를 입력해 주세요")

    # Shorthand: owner/repo
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", raw):
        owner, repo = raw.split("/", 1)
        repo = repo.removesuffix(".git")
        return [
            f"https://raw.githubusercontent.com/{owner}/{repo}/main/SKILL.md",
            f"https://raw.githubusercontent.com/{owner}/{repo}/master/SKILL.md",
            f"https://raw.githubusercontent.com/{owner}/{repo}/main/README.md",
            f"https://raw.githubusercontent.com/{owner}/{repo}/master/README.md",
        ]

    from urllib.parse import urlparse
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in ("github.com", "raw.githubusercontent.com"):
        raise HTTPException(status_code=422, detail="https://github.com 또는 raw.githubusercontent.com 주소만 허용됩니다")

    parts = [seg for seg in parsed.path.split("/") if seg]
    if host == "raw.githubusercontent.com":
        if len(parts) < 4:
            raise HTTPException(status_code=422, detail="올바른 raw GitHub 파일 주소가 아닙니다")
        return [raw]

    if len(parts) < 2:
        raise HTTPException(status_code=422, detail="GitHub 저장소 주소(owner/repo)를 확인해 주세요")
    owner, repo = parts[0], parts[1].removesuffix(".git")
    rest = parts[2:]
    if len(rest) >= 3 and rest[0] == "blob":
        branch = rest[1]
        sub = "/".join(rest[2:])
        return [f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{sub}"]
    if len(rest) >= 3 and rest[0] == "tree":
        branch = rest[1]
        sub = "/".join(rest[2:]).rstrip("/")
        return [
            f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{sub}/SKILL.md",
            f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{sub}/README.md",
        ]
    return [
        f"https://raw.githubusercontent.com/{owner}/{repo}/main/SKILL.md",
        f"https://raw.githubusercontent.com/{owner}/{repo}/master/SKILL.md",
        f"https://raw.githubusercontent.com/{owner}/{repo}/main/README.md",
        f"https://raw.githubusercontent.com/{owner}/{repo}/master/README.md",
    ]


def _parse_skill_markdown(raw_md: str, fallback_name: str, source_url: str) -> dict:
    text = (raw_md or "").replace("\r\n", "\n").strip()
    name = fallback_name
    desc = ""
    body = text
    fm = re.match(r"^---\n([\s\S]*?)\n---\n?", text)
    if fm:
        header = fm.group(1)
        body = text[fm.end():].strip()
        m_name = re.search(r"^name:\s*(.+)$", header, re.MULTILINE)
        m_desc = re.search(r"^description:\s*(.+)$", header, re.MULTILINE)
        if m_name:
            name = m_name.group(1).strip().strip("\"'")[:80] or name
        if m_desc:
            desc = m_desc.group(1).strip().strip("\"'")[:200]
    if not desc:
        for line in body.splitlines():
            clean = line.strip().lstrip("#").strip()
            if clean and not clean.startswith("![") and not clean.startswith("<"):
                desc = clean[:200]
                break
    slug = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")[:40] or uuid.uuid4().hex[:8]
    return {
        "id": f"gh-{slug}",
        "kind": "skill",
        "category": "GitHub 설치",
        "name": name,
        "description": desc or "GitHub에서 가져온 스킬",
        "source_url": source_url,
        "instructions": body[:MAX_SKILL_INSTRUCTIONS_LEN],
    }


async def fetch_github_skill(url_or_repo: str) -> dict:
    candidates = _candidate_github_raw_urls(url_or_repo)
    last_status = 404
    async with httpx.AsyncClient(timeout=10, follow_redirects=False) as client:
        for url in candidates:
            try:
                resp = await client.get(url, headers={"User-Agent": "ai-office-relay/1.0"})
            except Exception:
                continue
            last_status = resp.status_code
            if resp.status_code == 200 and resp.text.strip():
                raw_text = resp.text[:32768]
                # Derive readable fallback name from URL path
                segs = [p for p in url.split("/") if p]
                fallback = segs[-2] if len(segs) >= 2 and segs[-1].lower().endswith(".md") else segs[-1]
                canonical = url_or_repo.strip()
                if not canonical.startswith("http"):
                    canonical = f"https://github.com/{canonical}"
                return _parse_skill_markdown(raw_text, fallback, canonical)
    raise HTTPException(
        status_code=404,
        detail=f"GitHub에서 SKILL.md 또는 README.md를 찾지 못했습니다 (HTTP {last_status}). 공개 저장소 주소인지 확인해 주세요.",
    )


@app.get("/api/chat/skills", dependencies=[Depends(rate_limit)])
def get_room_skills(room: Optional[str] = None, email: str = Depends(require_session_or_api_key)):
    eff_room = room_for_identity(email, room)
    return {
        "ok": True,
        "room": eff_room,
        "catalog": CURATED_SKILLS_CATALOG,
        "installed": _room_skills_list(eff_room),
    }


@app.post("/api/chat/skills/install", dependencies=[Depends(rate_limit)])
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

    with store.lock:
        _ensure_state(store.state)
        cur = list(store.state["room_skills"].get(eff_room) or [])
        cur = [x for x in cur if isinstance(x, dict) and x.get("id") != skill_rec["id"]]
        if len(cur) >= MAX_ROOM_SKILLS:
            raise HTTPException(status_code=400, detail=f"방당 최대 {MAX_ROOM_SKILLS}개까지 설치할 수 있습니다")
        cur.append(skill_rec)
        store.state["room_skills"][eff_room] = cur
        store.save()
    return {"ok": True, "room": eff_room, "skill": skill_rec, "installed": cur}


@app.post("/api/chat/skills/toggle", dependencies=[Depends(rate_limit)])
def toggle_room_skill(body: SkillToggleIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    eff_room = room_for_identity(email, body.room)
    with store.lock:
        _ensure_state(store.state)
        cur = list(store.state["room_skills"].get(eff_room) or [])
        found = False
        for rec in cur:
            if isinstance(rec, dict) and rec.get("id") == body.id:
                rec["enabled"] = bool(body.enabled)
                found = True
                break
        if not found:
            raise HTTPException(status_code=404, detail="설치된 스킬을 찾지 못했습니다")
        store.state["room_skills"][eff_room] = cur
        store.save()
    return {"ok": True, "room": eff_room, "id": body.id, "enabled": bool(body.enabled), "installed": cur}


@app.delete("/api/chat/skills/{skill_id}", dependencies=[Depends(rate_limit)])
def delete_room_skill(skill_id: str, room: Optional[str] = None, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    eff_room = room_for_identity(email, room)
    with store.lock:
        _ensure_state(store.state)
        cur = list(store.state["room_skills"].get(eff_room) or [])
        nxt = [x for x in cur if isinstance(x, dict) and x.get("id") != skill_id]
        if len(nxt) == len(cur):
            raise HTTPException(status_code=404, detail="설치된 스킬을 찾지 못했습니다")
        store.state["room_skills"][eff_room] = nxt
        store.save()
    return {"ok": True, "room": eff_room, "deleted": skill_id, "installed": nxt}


# ---------------------------------------------------------------------------
# A2A (Agent2Agent) Standard Protocol Compatibility
# Spec reference: https://github.com/a2aproject/A2A
# ---------------------------------------------------------------------------

A2A_PROTOCOL_VERSION = "0.2.5"
A2A_MAX_TEXT = 8000  # /api/chat/send와 같은 상한


def _a2a_agent_card(base_url: str) -> dict:
    """Build a public, zero-secret A2A Agent Card for this AI Office Relay."""
    clean_base = (base_url or "").rstrip("/")
    skills = [
        {
            "id": "office-free-discussion",
            "name": "Multi-Agent Free Discussion",
            "description": "Coordinate Muse, Claude, Gemini, and Antigravity in a shared AI Office room.",
            "tags": ["multi-agent", "coordination", "discussion"],
            "examples": ["주제를 정리하고 각 비서 의견을 모아줘"],
        },
        {
            "id": "grounded-doc-extract",
            "name": "LangExtract Grounded Document Extraction",
            "description": "Extract structured facts from attached documents with verified source quotes and line numbers.",
            "tags": ["extraction", "grounding", "documents"],
            "examples": ["첨부 계약서에서 핵심 조항과 금액을 원문 근거 추출해줘"],
        },
        {
            "id": "visualization-html",
            "name": "Interactive HTML Visualization",
            "description": "Generate self-contained interactive HTML/SVG/Canvas visual reports and dashboards.",
            "tags": ["visualization", "html", "report"],
            "examples": ["비교 분석 결과를 인터랙티브 대시보드로 그려줘"],
        },
    ]
    return {
        "name": "AI Office Multi-Agent Relay",
        "description": "Multi-assistant collaboration hub supporting Muse, Claude, Gemini, and Antigravity over A2A JSON-RPC 2.0.",
        "url": f"{clean_base}/a2a" if clean_base else "/a2a",
        "version": "1.0.0",
        "protocolVersion": A2A_PROTOCOL_VERSION,
        "provider": {
            "organization": "AI Office",
            "url": clean_base or "https://github.com/Jinchaejapchae/ai-office",
        },
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "stateTransitionHistory": False,
        },
        "securitySchemes": {
            "apiKeyHeader": {
                "type": "apiKey",
                "in": "header",
                "name": "X-API-Key",
            }
        },
        "security": [{"apiKeyHeader": []}],
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain", "text/markdown", "text/html"],
        "skills": skills,
    }


def _a2a_jsonrpc_ok(req_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _a2a_jsonrpc_error(req_id, code: int, message: str, data=None) -> dict:
    err: dict = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _a2a_extract_text(message_obj: dict) -> str:
    if not isinstance(message_obj, dict):
        return ""
    parts = message_obj.get("parts")
    if not isinstance(parts, list):
        return str(message_obj.get("text") or "").strip()
    texts: list[str] = []
    for p in parts:
        if not isinstance(p, dict):
            continue
        kind = str(p.get("kind") or p.get("type") or "").lower()
        if kind == "text" or ("text" in p and kind == ""):
            t = str(p.get("text") or "").strip()
            if t:
                texts.append(t)
    return "\n".join(texts).strip()


def _a2a_build_task(meeting: dict, items: list[dict]) -> dict:
    meeting_id = meeting["meeting_id"]
    session_id = item_session_id(meeting)
    child_items = [
        i for i in items
        if i.get("meeting_id") == meeting_id and i.get("source") != "web"
    ]
    user_items = [
        i for i in items
        if i.get("meeting_id") == meeting_id and i.get("source") == "web"
    ]

    artifacts: list[dict] = []
    has_pending = False
    has_working = False
    all_canceled = bool(child_items)
    for it in child_items:
        st = it.get("status")
        if st == "pending":
            has_pending = True
            all_canceled = False
            if it.get("claimed_by"):
                has_working = True
        elif st == "done":
            if not it.get("cancelled"):
                all_canceled = False
            reply_txt = str(it.get("reply") or "").strip()
            if reply_txt and not it.get("passed"):
                artifacts.append({
                    "artifactId": it["id"],
                    "name": f"{it.get('source', 'agent')}-reply",
                    "parts": [{"kind": "text", "text": reply_txt}],
                    "metadata": {
                        "source": it.get("source"),
                        "replied_at": it.get("replied_at"),
                    },
                })
        else:
            all_canceled = False

    if all_canceled and not artifacts:
        state = "canceled"
    elif artifacts and not has_pending:
        state = "completed"
    elif has_working or (artifacts and has_pending):
        state = "working"
    elif has_pending:
        state = "submitted"
    elif meeting.get("ended"):
        state = "completed"
    else:
        state = "submitted"

    history: list[dict] = []
    for u in user_items[-5:]:
        history.append({
            "role": "user",
            "messageId": u["id"],
            "parts": [{"kind": "text", "text": str(u.get("message") or "")}],
        })
    for art in artifacts[-10:]:
        history.append({
            "role": "agent",
            "messageId": art["artifactId"],
            "parts": art["parts"],
            "metadata": art["metadata"],
        })

    return {
        "id": meeting_id,
        "contextId": session_id,
        "kind": "task",
        "status": {
            "state": state,
            "timestamp": now_iso(),
        },
        "artifacts": artifacts,
        "history": history,
        "metadata": {
            "room": item_room(meeting),
            "participants": list(meeting.get("participants") or []),
            "mode": meeting.get("mode", "free"),
        },
    }


@app.get("/.well-known/agent-card.json", dependencies=[Depends(rate_limit)])
@app.get("/.well-known/agent.json", dependencies=[Depends(rate_limit)])
def a2a_agent_card(request: Request):
    """Public A2A discovery Agent Card (no secrets or private room names)."""
    return _a2a_agent_card(str(request.base_url))


@app.post("/a2a", dependencies=[Depends(rate_limit)])
async def a2a_jsonrpc(request: Request, x_api_key: str = Header(default="")):
    """A2A JSON-RPC 2.0 endpoint secured by X-API-Key with room isolation."""
    ident = key_identity(x_api_key)
    if ident is None:
        raise HTTPException(status_code=401, detail="API 키 인증 실패")

    try:
        body = await request.json()
    except Exception:
        return _a2a_jsonrpc_error(None, -32700, "Parse error: invalid JSON")

    if not isinstance(body, dict) or body.get("jsonrpc") != "2.0" or not isinstance(body.get("method"), str):
        return _a2a_jsonrpc_error(body.get("id") if isinstance(body, dict) else None, -32600, "Invalid JSON-RPC 2.0 request")

    req_id = body.get("id")
    method = body["method"].strip()
    params = body.get("params") if isinstance(body.get("params"), dict) else {}
    locked_room = ident["room"]
    # message/send는 '사용자 지시'로 기록된다. 비서 키로 허용하면 비서가 사용자 승인을 대신할 수 있다.
    if ident["role"] == "agent" and method in ("message/send", "tasks/send", "tasks/cancel"):
        return _a2a_jsonrpc_error(req_id, -32003, "Forbidden: agent keys cannot act as the room owner")

    if method in ("agent/getCard", "agent/authenticatedExtendedCard"):
        return _a2a_jsonrpc_ok(req_id, _a2a_agent_card(str(request.base_url)))

    if method in ("message/send", "tasks/send"):
        msg_obj = params.get("message") if isinstance(params.get("message"), dict) else {}
        text = _a2a_extract_text(msg_obj)
        if not text:
            return _a2a_jsonrpc_error(req_id, -32602, "Invalid params: message.parts text is required")
        if len(text) > A2A_MAX_TEXT:
            return _a2a_jsonrpc_error(req_id, -32602, f"Invalid params: text is longer than {A2A_MAX_TEXT} characters")

        meta = params.get("metadata") if isinstance(params.get("metadata"), dict) else {}
        req_room = str(meta.get("room") or "").strip() or None
        if locked_room is not None:
            if req_room and normalize_room(req_room) != locked_room:
                return _a2a_jsonrpc_error(req_id, -32003, "Forbidden: cross-room access denied")
            eff_room = locked_room
        else:
            eff_room = normalize_room(req_room) if req_room else DEFAULT_ROOM

        req_target = str(meta.get("target") or "").strip().lower() or None
        if req_target and req_target not in AGENTS:
            return _a2a_jsonrpc_error(req_id, -32602, f"Invalid params: unknown target agent '{req_target}'")

        raw_ctx = str(msg_obj.get("contextId") or params.get("sessionId") or "").strip() or None
        session_id = normalize_session_id(raw_ctx) if raw_ctx else DEFAULT_SESSION_ID

        with store.lock:
            _ensure_state(store.state)
            participants = [req_target] if req_target else list(AGENTS)
            mentioned = [req_target] if req_target else [a for a in find_mentions(text) if a in participants]
            meeting_id = str(params.get("id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", meeting_id) or meeting_id in store.state["meetings"]:
                meeting_id = uuid.uuid4().hex
            meeting = {
                "meeting_id": meeting_id,
                "topic": text,
                "participants": participants,
                "mode": "free",
                "meeting_turns": DEFAULT_TURNS["free"],
                "target": req_target,
                "ended": False,
                "consensus": False,
                "speech_count": 0,
                "last_speaker": None,
                "passes": [],
                "claim_queue": [],
                "mentioned": mentioned,
                "last_activity": time.time(),
                "conclusion_id": None,
                "agenda_id": None,
                "agenda_title": None,
                "room": eff_room,
                "session_id": session_id,
                "mention_only": bool(req_target),
                "delegation_cycles": 0,
                "seq": store.state["next_seq"],
            }
            touch_session(eff_room, session_id, first_message=text)
            store.state["meetings"][meeting_id] = meeting
            store.state["items"].append(
                new_item(
                    message=text,
                    source="web",
                    status="done",
                    acked=True,
                    mode="free",
                    mentioned=mentioned,
                    meeting_id=meeting_id,
                    topic=text,
                    meeting_turns=meeting["meeting_turns"],
                    participants=participants,
                    target=req_target,
                    room=eff_room,
                    session_id=session_id,
                    sender_name="A2A Client",
                )
            )
            if req_target:
                queue_mentioned(meeting, [req_target], f"A2A 요청: {text}")
            else:
                queue_free(meeting, free_prompt(meeting, f"A2A 요청: {text}"), mentioned)
            store.save()
            task = _a2a_build_task(meeting, store.state["items"])
        return _a2a_jsonrpc_ok(req_id, task)

    if method == "tasks/get":
        task_id = str(params.get("id") or "").strip()
        if not task_id:
            return _a2a_jsonrpc_error(req_id, -32602, "Invalid params: id is required")
        with store.lock:
            _ensure_state(store.state)
            meeting = store.state["meetings"].get(task_id)
            if meeting is None:
                return _a2a_jsonrpc_error(req_id, -32001, "Task not found")
            if locked_room is not None and item_room(meeting) != locked_room:
                return _a2a_jsonrpc_error(req_id, -32003, "Forbidden: cross-room task access denied")
            task = _a2a_build_task(meeting, store.state["items"])
        return _a2a_jsonrpc_ok(req_id, task)

    if method == "tasks/cancel":
        task_id = str(params.get("id") or "").strip()
        if not task_id:
            return _a2a_jsonrpc_error(req_id, -32602, "Invalid params: id is required")
        with store.lock:
            _ensure_state(store.state)
            meeting = store.state["meetings"].get(task_id)
            if meeting is None:
                return _a2a_jsonrpc_error(req_id, -32001, "Task not found")
            if locked_room is not None and item_room(meeting) != locked_room:
                return _a2a_jsonrpc_error(req_id, -32003, "Forbidden: cross-room task cancel denied")
            for item in store.state["items"]:
                if item.get("meeting_id") == task_id and item.get("status") == "pending":
                    item["status"] = "done"
                    item["passed"] = True
                    item["cancelled"] = True
                    item["replied_at"] = now_iso()
                    mark_changed(item)
            meeting["ended"] = True
            meeting["claim_queue"] = []
            store.save()
            task = _a2a_build_task(meeting, store.state["items"])
        return _a2a_jsonrpc_ok(req_id, task)

    return _a2a_jsonrpc_error(req_id, -32601, f"Method not found: {method}")

