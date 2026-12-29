"""SQLite WAL state store for AI Office Relay (Stage 3 + Stage 4).

Designed for low-RAM hosts (e.g. 1 GB Oracle Free Tier):
- WAL mode + bounded 4 MB SQLite page cache (`PRAGMA cache_size=-4000`).
- Composite indexes on `(room, session_id, seq)` and `(room, session_id, display_seq)`
  for sub-millisecond paginated/delta feed queries even with 100k+ items.
- Automatic zero-downtime migration from legacy `state.json` (creates `.pre-sqlite.bak`
  with chmod 0600 before importing atomically).
- Incremental dirty-item writes on `save()` so a single message never rewrites all rows.
- Dedicated `html_artifacts` table for offloaded large HTML visualizations (lazy-loaded).
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import shutil
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional


def _kst_day() -> str:
    return datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d")


# json.dumps() with options builds a new encoder every call; one shared encoder is faster on every save.
_encode = json.JSONEncoder(ensure_ascii=False, separators=(",", ":")).encode


def _snapshot(item: dict) -> dict:
    """What a stored row looked like. Comparing with it is far cheaper than encoding every message on each save.

    Lists and dicts are copied because callers change them in place; texts are shared, so this costs little memory.
    """
    return {k: copy.deepcopy(v) if isinstance(v, (list, dict)) else v for k, v in item.items()}


class SQLiteStore:
    """Drop-in replacement for FileStore backed by SQLite WAL."""

    backend = "sqlite"

    def __init__(
        self,
        db_path: str | Path,
        *,
        legacy_json_path: str | Path | None = None,
        ensure_state_fn: Callable[[dict], None],
        trim_fn: Callable[[dict], None],
        empty_state_fn: Callable[[], dict],
        on_notify: Optional[Callable[[], None]] = None,
        backup_days: int = 14,
    ) -> None:
        self._db_path = Path(db_path)
        self._legacy_json_path = Path(legacy_json_path) if legacy_json_path else None
        self._ensure_state = ensure_state_fn
        self._trim = trim_fn
        self._empty_state = empty_state_fn
        self._on_notify = on_notify
        self._backup_days = max(1, int(backup_days))

        self.lock = threading.Lock()
        self.version = 1
        self._backup_day = ""
        self._backup_retry_at = 0.0
        self._saved_items: dict[str, dict] = {}
        self._saved_meta_sig: str = ""
        self._conn: Optional[sqlite3.Connection] = None

        self.state: dict[str, Any] = self._empty_state()
        self._init_db()
        self._load_or_migrate()

    @property
    def path(self) -> Path:
        return self._db_path

    @path.setter
    def path(self, new_path: str | Path) -> None:
        """Allow tests to redirect store.path cleanly to a fresh tmp_path DB."""
        p = Path(new_path)
        if p.suffix.lower() == ".json":
            p = p.with_suffix(".db")
        if p == self._db_path:
            return
        self.close()
        self._db_path = p
        self._saved_items.clear()
        self._saved_meta_sig = ""
        self._backup_day = ""
        self._init_db()

    @property
    def backup_dir(self) -> Path:
        return self._db_path.parent / "backups"

    def close(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(Exception):
                self._conn.close()
            self._conn = None

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        # SQLite gives -wal and -shm the mode of the main file, so make it private before opening.
        with contextlib.suppress(OSError):
            os.close(os.open(self._db_path, os.O_CREAT | os.O_RDWR, 0o600))
        for private in (self._db_path, *(Path(f"{self._db_path}{ext}") for ext in ("-wal", "-shm")),
                        self._legacy_json_path):
            if private is not None:
                with contextlib.suppress(OSError):
                    private.chmod(0o600)
        conn = sqlite3.connect(str(self._db_path), timeout=10.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-4000;")  # ~4 MB cache ceiling
        conn.execute("PRAGMA busy_timeout=5000;")
        self._conn = conn
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS items (
                id TEXT PRIMARY KEY,
                room TEXT NOT NULL,
                session_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                display_seq INTEGER NOT NULL,
                status TEXT NOT NULL,
                kind TEXT NOT NULL,
                payload TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_items_room_sess_seq
                ON items(room, session_id, seq);
            CREATE INDEX IF NOT EXISTS idx_items_room_sess_dseq
                ON items(room, session_id, display_seq);
            CREATE INDEX IF NOT EXISTS idx_items_status
                ON items(status);
            CREATE TABLE IF NOT EXISTS html_artifacts (
                id TEXT PRIMARY KEY,
                room TEXT NOT NULL,
                filename TEXT NOT NULL,
                content TEXT NOT NULL,
                size INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_html_artifacts_room
                ON html_artifacts(room);
            """
        )
        conn.commit()

    def _stop(self, why: str) -> RuntimeError:
        """Starting empty (or partly empty) would let the next save overwrite what is left."""
        backups = self._backups(".db")
        hint = f"최근 백업: {backups[-1]}" if backups else "백업 없음"
        return RuntimeError(
            f"대화 저장 파일을 읽을 수 없어 시작을 멈췄습니다: {self._db_path} ({why}). {hint}. "
            f"먼저 서비스를 멈추고(stop), {self._db_path.name}과 -wal, -shm 파일을 다른 곳으로 옮기고 "
            f"백업을 {self._db_path}로 복사한 뒤 시작하세요. "
            f"빈 방으로 새로 시작하려면 {self.backup_dir} 폴더도 옮기세요."
        )

    def _load_or_migrate(self) -> None:
        conn = self._connect()
        meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()
        item_rows = conn.execute("SELECT payload FROM items ORDER BY seq ASC").fetchall()

        if meta_rows or item_rows:
            loaded = self._empty_state()
            for k, v in meta_rows:
                try:
                    loaded[k] = json.loads(v)
                except ValueError as exc:  # room keys live here: never drop one silently
                    raise self._stop(f"meta '{k}': {exc}") from exc
            items_list: list[dict] = []
            for (payload_txt,) in item_rows:
                try:
                    obj = json.loads(payload_txt)
                except ValueError as exc:  # one bad message stays in the table and is only left out of view
                    print(f"[경고] 읽을 수 없는 대화 1건을 건너뜁니다: {exc}", flush=True)
                    continue
                if isinstance(obj, dict) and obj.get("id"):
                    items_list.append(obj)
                    self._saved_items[str(obj["id"])] = _snapshot(obj)
            loaded["items"] = items_list
            self._ensure_state(loaded)
            self.state = loaded
            return

        # An empty database next to its own backups means the file was lost, not that this is a new office.
        if self._backups(".db"):
            raise self._stop("대화가 비어 있는데 백업이 있음")

        # Auto-migrate legacy state.json if present and readable
        legacy = self._legacy_json_path
        if legacy and legacy.is_file():
            try:
                raw = json.loads(legacy.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    bak = legacy.with_name(f"{legacy.name}.pre-sqlite.bak")
                    if not bak.exists():
                        shutil.copyfile(legacy, bak)
                        with contextlib.suppress(OSError):
                            bak.chmod(0o600)
                    self._ensure_state(raw)
                    self.state = raw
                    self.save(notify=False)
                    print(
                        f"[sqlite] 기존 {legacy.name} -> {self._db_path.name} 자동 마이그레이션 완료 "
                        f"(항목 {len(self.state.get('items') or [])}건, 백업: {bak.name})",
                        flush=True,
                    )
                    return
                raise ValueError("형식이 다름")
            except Exception as exc:
                raise RuntimeError(
                    f"기존 대화 파일을 옮기지 못해 시작을 멈췄습니다: {legacy} ({exc}). "
                    f"백업: {self.backup_dir}. 백업을 {legacy}로 복사하거나, 새로 시작하려면 파일을 다른 곳으로 옮기세요."
                ) from exc

        self._ensure_state(self.state)

    def _backups(self, *suffixes: str) -> list[Path]:
        """Daily backups, oldest first. The .json ones were made before the move to SQLite."""
        found = [p for ext in suffixes for p in self.backup_dir.glob(f"{self._db_path.stem}-????-??-??{ext}")]
        return sorted(found, key=lambda p: p.stem)

    def _backup_daily(self) -> None:
        today = _kst_day()
        if self._backup_day == today or time.time() < self._backup_retry_at:
            return
        target = self.backup_dir / f"{self._db_path.stem}-{today}.db"
        tmp = target.with_suffix(".tmp")
        try:
            if self._db_path.exists() and not target.exists():
                self.backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                if shutil.disk_usage(self.backup_dir).free < max(self._db_path.stat().st_size * 5, 10 * 1024 * 1024):
                    raise OSError("디스크 여유 공간 부족")
                src = self._connect()
                dst = sqlite3.connect(str(tmp))
                try:
                    src.backup(dst)
                finally:
                    dst.close()
                with contextlib.suppress(OSError):
                    tmp.chmod(0o600)
                tmp.replace(target)
                backups = self._backups(".db", ".json")
                keep = set(sorted({b.stem for b in backups})[-self._backup_days:])
                for old in backups:
                    if old.stem not in keep:
                        with contextlib.suppress(OSError):
                            old.unlink()
            self._backup_day = today
        except Exception as exc:
            self._backup_retry_at = time.time() + 3600
            print(f"[경고] SQLite 백업 실패(1시간 뒤 다시 시도): {exc}", flush=True)
            with contextlib.suppress(OSError):
                tmp.unlink()

    def save(self, notify: bool = True) -> None:
        self._ensure_state(self.state)
        self._trim(self.state)
        conn = self._connect()

        items = self.state.get("items") or []
        cur_ids: set[str] = set()
        upserts: list[tuple[str, str, str, int, int, str, str, str]] = []
        saved: dict[str, dict] = {}

        for it in items:
            if not isinstance(it, dict) or not it.get("id"):
                continue
            iid = str(it["id"])
            cur_ids.add(iid)
            before = self._saved_items.get(iid)
            if before == it:
                saved[iid] = before
            else:
                saved[iid] = _snapshot(it)
                upserts.append((
                    iid,
                    str(it.get("room") or "lee").strip().lower() or "lee",
                    str(it.get("session_id") or "default").strip() or "default",
                    int(it.get("seq") or 0),
                    int(it.get("display_seq") or it.get("seq") or 0),
                    str(it.get("status") or "done"),
                    str(it.get("kind") or "chat"),
                    _encode(it),
                ))

        removed = [old_id for old_id in self._saved_items if old_id not in cur_ids]

        meta_dict = {k: v for k, v in self.state.items() if k != "items"}
        meta_json_map = {k: json.dumps(v, ensure_ascii=False, separators=(",", ":")) for k, v in meta_dict.items()}
        meta_sig = hashlib.blake2b(
            json.dumps(meta_json_map, sort_keys=True).encode("utf-8"),
            digest_size=12,
        ).hexdigest()

        with conn:
            if removed:
                conn.executemany("DELETE FROM items WHERE id = ?", [(rid,) for rid in removed])
                self._drop_unused_artifacts(conn, items)
            if upserts:
                conn.executemany(
                    "INSERT OR REPLACE INTO items "
                    "(id, room, session_id, seq, display_seq, status, kind, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    upserts,
                )
            if meta_sig != self._saved_meta_sig:
                conn.executemany(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    list(meta_json_map.items()),
                )

        self._saved_items = saved
        self._saved_meta_sig = meta_sig
        self._backup_daily()

        if notify:
            self.version += 1
            if self._on_notify:
                self._on_notify()

    # ---- Stage 4: Offloaded HTML Artifact Storage ----

    @staticmethod
    def _drop_unused_artifacts(conn: sqlite3.Connection, items: list[dict]) -> None:
        """Old messages were trimmed: drop the HTML copies that no remaining message points to."""
        used = {str(entry.get("id")) for it in items if isinstance(it, dict)
                for entry in (it.get("offloaded_html") or []) if isinstance(entry, dict)}
        stored = [row[0] for row in conn.execute("SELECT id FROM html_artifacts")]
        conn.executemany("DELETE FROM html_artifacts WHERE id = ?", [(a,) for a in stored if a not in used])

    def save_html_artifact(
        self,
        artifact_id: str,
        room: str,
        filename: str,
        content: str,
        created_at: str,
    ) -> dict[str, Any]:
        conn = self._connect()
        size = len(content.encode("utf-8"))
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO html_artifacts (id, room, filename, content, size, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (artifact_id, room, filename, content, size, created_at),
            )
        return {"id": artifact_id, "room": room, "filename": filename, "size": size, "created_at": created_at}

    def get_html_artifact(self, artifact_id: str) -> Optional[dict[str, Any]]:
        conn = self._connect()
        row = conn.execute(
            "SELECT id, room, filename, content, size, created_at FROM html_artifacts WHERE id = ?",
            (artifact_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "id": row[0],
            "room": row[1],
            "filename": row[2],
            "content": row[3],
            "size": row[4],
            "created_at": row[5],
        }

    def query_session_items(
        self,
        room: str,
        session_id: Optional[str],
        *,
        limit: Optional[int] = None,
        before_seq: Optional[int] = None,
        after_seq: Optional[int] = None,
    ) -> list[dict]:
        """Direct SQLite indexed query for paginated/delta reads."""
        conn = self._connect()
        clauses = ["room = ?"]
        params: list[Any] = [room]
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if before_seq is not None:
            clauses.append("seq < ?")
            params.append(int(before_seq))
        if after_seq is not None:
            clauses.append("(seq > ? OR display_seq > ? OR status = 'pending')")
            params.extend([int(after_seq), int(after_seq)])
        where_sql = " AND ".join(clauses)
        if limit is not None and after_seq is None:
            sql = f"SELECT payload FROM items WHERE {where_sql} ORDER BY seq DESC LIMIT ?"
            rows = conn.execute(sql, [*params, int(limit)]).fetchall()
            rows.reverse()
        else:
            sql = f"SELECT payload FROM items WHERE {where_sql} ORDER BY seq ASC"
            rows = conn.execute(sql, params).fetchall()
        out: list[dict] = []
        for (txt,) in rows:
            with contextlib.suppress(json.JSONDecodeError):
                obj = json.loads(txt)
                if isinstance(obj, dict):
                    out.append(obj)
        return out
