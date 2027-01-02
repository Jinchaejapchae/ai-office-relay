"""첨부 파일 저장소와 서명된 링크."""

import base64
import contextlib
import hashlib
import hmac
import json
import threading
from pathlib import Path
from typing import Optional

from common import normalize_room, session_secret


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


def attachment_context(metas: list[dict]) -> str:
    if not metas:
        return ""
    lines = []
    for m in metas:
        kb = max(1, round(m["size"] / 1024))
        lines.append(f"[첨부] {m['filename']} ({m['kind']}, {kb}KB) {m['url']}")
    return "\n" + "\n".join(lines)
