"""서버가 고른 저장소는 저장할 때마다 앱(SSE)과 클라우드 비서에게 알려야 한다."""

import sys

import pytest

from test_relay import _fake_psycopg_modules
import cloud  # noqa: E402
import db  # noqa: E402
import events  # noqa: E402


@pytest.mark.parametrize("backend", ["file", "sqlite", "postgres"])
def test_every_backend_tells_the_apps_when_it_saves(backend, tmp_path, monkeypatch):
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setenv("STATE_BACKEND", "sqlite" if backend == "sqlite" else "")
    monkeypatch.setenv("DATABASE_URL", "postgresql://fake/db" if backend == "postgres" else "")
    for name, module in _fake_psycopg_modules({}).items():
        monkeypatch.setitem(sys.modules, name, module)
    told = []
    monkeypatch.setattr(events.event_hub, "notify", lambda kind: told.append(kind))
    assert cloud.cloud_responder.trigger in db.on_change
    monkeypatch.setattr(db, "on_change", [lambda: told.append("cloud")])
    store = db.make_store()
    told.clear()
    assert store.backend == backend
    store.save(notify=False)
    assert told == []
    store.save()
    assert told == ["state", "cloud"]
