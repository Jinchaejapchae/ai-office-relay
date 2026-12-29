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


def _item_sig(item: dict) -> str:
    """Fast deterministic fingerprint for dirty-row tracking without full-DB rewrites."""
    raw = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.blake2b(raw.encode("utf-8"), digest_size=12).hexdigest()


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
        self._saved_item_sigs: dict[str, str] = {}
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
        self._saved_item_sigs.clear()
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
        with contextlib.suppress(OSError):
            self._db_path.chmod(0o600)

    def _load_or_migrate(self) -> None:
        conn = self._connect()
        meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()
        item_rows = conn.execute("SELECT payload FROM items ORDER BY seq ASC").fetchall()

        if meta_rows or item_rows:
            loaded = self._empty_state()
            for k, v in meta_rows:
                with contextlib.suppress(json.JSONDecodeError):
                    loaded[k] = json.loads(v)
            items_list: list[dict] = []
            for (payload_txt,) in item_rows:
                with contextlib.suppress(json.JSONDecodeError):
                    obj = json.loads(payload_txt)
                    if isinstance(obj, dict) and obj.get("id"):
                        items_list.append(obj)
                        self._saved_item_sigs[str(obj["id"])] = _item_sig(obj)
            loaded["items"] = items_list
            self._ensure_state(loaded)
            self.state = loaded
            return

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
            except Exception as exc:
                print(f"[경고] 기존 state.json 마이그레이션 실패(빈 SQLite로 시작): {exc}", flush=True)

        self._ensure_state(self.state)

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
                backups = sorted(self.backup_dir.glob(f"{self._db_path.stem}-*.db"))
                for old in backups[:-self._backup_days]:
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
        new_sigs: dict[str, str] = {}

        for it in items:
            if not isinstance(it, dict) or not it.get("id"):
                continue
            iid = str(it["id"])
            cur_ids.add(iid)
            sig = _item_sig(it)
            new_sigs[iid] = sig
            if self._saved_item_sigs.get(iid) != sig:
                upserts.append((
                    iid,
                    str(it.get("room") or "lee").strip().lower() or "lee",
                    str(it.get("session_id") or "default").strip() or "default",
                    int(it.get("seq") or 0),
                    int(it.get("display_seq") or it.get("seq") or 0),
                    str(it.get("status") or "done"),
                    str(it.get("kind") or "chat"),
                    json.dumps(it, ensure_ascii=False, separators=(",", ":")),
                ))

        removed = [old_id for old_id in self._saved_item_sigs if old_id not in cur_ids]

        meta_dict = {k: v for k, v in self.state.items() if k != "items"}
        meta_json_map = {k: json.dumps(v, ensure_ascii=False, separators=(",", ":")) for k, v in meta_dict.items()}
        meta_sig = hashlib.blake2b(
            json.dumps(meta_json_map, sort_keys=True).encode("utf-8"),
            digest_size=12,
        ).hexdigest()

        with conn:
            if removed:
                conn.executemany("DELETE FROM items WHERE id = ?", [(rid,) for rid in removed])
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

        self._saved_item_sigs = new_sigs
        self._saved_meta_sig = meta_sig
        self._backup_daily()

        if notify:
            self.version += 1
            if self._on_notify:
                self._on_notify()

    # ---- Stage 4: Offloaded HTML Artifact Storage ----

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
