"""대화 상태의 모양과, 파일·Postgres 저장소. SQLite는 sqlite_store.py에 있다."""

import contextlib
import json
import shutil
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from common import DEFAULT_SESSION_ID, MAX_ITEMS, env_int, item_room, kst_day


def _empty_state() -> dict:
    return {"items": [], "meetings": {}, "agendas": [], "rooms": {},
            "agent_status": {}, "agent_usage": {},
            "cleared_before_seq": 0, "cleared_at": None, "next_seq": 1,
            "guide_downloads": {"total": 0, "days": {}}}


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

    def __init__(self, path: str, on_notify: Callable[[], None] = lambda: None):
        self._on_notify = on_notify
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
            self._on_notify()


class PostgresStore:
    """Neon Postgres 단일 행 JSONB 저장. 재배포·재시작해도 대화가 남는다.

    state(id=1, data jsonb, updated_at) 한 행에 전체 상태를 upsert한다.
    단일 인스턴스 전제: 프로세스 내 lock이 쓰기를 직렬화하고,
    upsert 자체가 원자적이라 중간 상태가 저장되지 않는다.
    """

    backend = "postgres"

    def __init__(self, database_url: str, on_notify: Callable[[], None] = lambda: None):
        import psycopg  # 지연 임포트: 파일 폴백 시 패키지 없어도 동작
        from psycopg.types.json import Jsonb

        self._on_notify = on_notify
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
            self._on_notify()
