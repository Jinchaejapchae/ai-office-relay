"""지금 쓰는 대화 저장소와 첨부 저장소를 고른다.

다른 모듈은 `db.store`, `db.attachments_store`로 쓴다. 시험이 저장소를 바꿔 끼울 수 있게 이름을 가져다 두지 않는다.
"""

from pathlib import Path
from typing import Callable

from attachments import FileAttachments, PostgresAttachments
from common import env, env_int
from events import event_hub
from sqlite_store import SQLiteStore
from storage import FileStore, PostgresStore, _empty_state, _ensure_state, _trim

# 상태가 바뀔 때마다 부를 함수. cloud.py가 자기 것을 넣는다.
on_change: list[Callable[[], None]] = []


def _store_notify() -> None:
    event_hub.notify("state")
    for fn in on_change:
        fn()


def make_store():
    database_url = env("DATABASE_URL")
    if database_url:
        try:
            return PostgresStore(database_url, _store_notify)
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
    return FileStore(state_path, _store_notify)


store = make_store()


def make_attachments():
    if isinstance(store, PostgresStore):
        try:
            return PostgresAttachments(store.url)
        except Exception as exc:
            print(f"[경고] 첨부 테이블 초기화 실패, 파일 저장으로 폴백: {exc}")
    state_path = Path(env("STATE_PATH", "/tmp/ai-office-state.json"))
    return FileAttachments(str(state_path.with_name("attachments.json")))


attachments_store = make_attachments()
