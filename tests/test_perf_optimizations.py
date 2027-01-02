"""Performance & resource optimization tests (ETag/304, SafeGZip, silent ack)."""

import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main as relay
import db  # noqa: E402
import events  # noqa: E402
import storage  # noqa: E402


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RELAY_SHARED_KEY", "test-key")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    db.store = storage.FileStore(tmp_path / "state.json", db._store_notify)
    return TestClient(relay.app)


def test_feed_etag_and_304_not_modified(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    h = {"X-API-Key": "test-key"}

    r1 = c.get("/api/chat/feed?session_id=default", headers=h)
    assert r1.status_code == 200
    etag = r1.headers.get("etag")
    assert etag and etag.startswith('W/"lee:default:')

    # Unchanged state -> 304 Not Modified with empty body
    r2 = c.get("/api/chat/feed?session_id=default", headers={**h, "If-None-Match": etag})
    assert r2.status_code == 304
    assert r2.content == b""

    # Mutate state -> ETag changes -> 200 OK with new data
    s = c.post("/api/chat/send", headers=h, json={
        "message": "성능 테스트 메시지",
        "participants": ["muse"],
        "mention_only": True,
    })
    assert s.status_code == 200

    r3 = c.get("/api/chat/feed?session_id=default", headers={**h, "If-None-Match": etag})
    assert r3.status_code == 200
    assert r3.headers.get("etag") != etag
    assert any(i.get("message") == "성능 테스트 메시지" for i in r3.json()["items"])


def test_ack_does_not_broadcast_sse_storm(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    h = {"X-API-Key": "test-key"}

    c.post("/api/chat/send", headers=h, json={
        "message": "ack 테스트",
        "participants": ["muse"],
        "mention_only": True,
    })
    pend = c.get("/api/chat/pending?source=muse", headers=h).json()["items"]
    assert len(pend) == 1
    item_id = pend[0]["id"]
    c.post("/api/chat/reply", headers=h, json={"id": item_id, "reply": "답변 완료"})

    seq_before = events.event_hub._seq
    ver_before = db.store.version

    # First ack persists acked=True silently (no SSE storm, no version bump)
    r1 = c.post("/api/chat/ack", headers=h, json={"ids": [item_id]})
    assert r1.status_code == 200
    assert events.event_hub._seq == seq_before
    assert db.store.version == ver_before

    # Second duplicate ack is a pure no-op
    r2 = c.post("/api/chat/ack", headers=h, json={"ids": [item_id]})
    assert r2.status_code == 200
    assert events.event_hub._seq == seq_before


def test_gzip_compresses_large_feed_response(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    h = {"X-API-Key": "test-key"}
    c.post("/api/chat/send", headers=h, json={
        "message": "가나다라마바사아자차카타파하 " * 40,
        "participants": ["muse"],
        "mention_only": True,
    })
    r = c.get("/api/chat/feed", headers={**h, "Accept-Encoding": "gzip"})
    assert r.status_code == 200
    assert r.headers.get("content-encoding") == "gzip"
    assert len(r.json()["items"]) >= 1


def test_large_html_reply_accepted(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    h = {"X-API-Key": "test-key"}
    c.post("/api/chat/send", headers=h, json={
        "message": "@클로드 FT-IR 검량선 HTML 만들어줘",
        "participants": ["claude"],
        "mention_only": True,
    })
    pend = c.get("/api/chat/pending?source=claude", headers=h).json()["items"]
    item_id = pend[0]["id"]
    big_html = "요약입니다.\n\n```html:결과물.html\n<!doctype html><html><body>" + ("<p>data</p>" * 2000) + "</body></html>\n```"
    assert len(big_html) > 20000
    r = c.post("/api/chat/reply", headers=h, json={"id": item_id, "reply": big_html})
    assert r.status_code == 200
    assert r.json()["ok"] is True

