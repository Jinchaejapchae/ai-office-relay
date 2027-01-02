"""Tests for POST /api/chat/cancel (owner-only immediate stop for pending tasks)."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient  # noqa: E402

import main as relay  # noqa: E402
import auth  # noqa: E402
import db  # noqa: E402
import storage  # noqa: E402


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RELAY_SHARED_KEY", "owner-key")
    monkeypatch.setenv("ROOM_API_KEYS", "wife:wife-key")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    db.store = storage.FileStore(tmp_path / "state.json", db._store_notify)
    auth._rate.clear()
    return TestClient(relay.app)


def test_cancel_pending_by_ids_and_room_session_isolation(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    h_admin = {"X-API-Key": "owner-key"}
    h_wife = {"X-API-Key": "wife-key"}

    room_keys = c.post("/api/admin/rooms", json={"room": "alice"}, headers=h_admin).json()
    h_alice_owner = {"X-API-Key": room_keys["owner_api_key"]}
    h_alice_agent = {"X-API-Key": room_keys["agent_api_key"]}

    # Queue pending items in alice/default and wife/default
    r1 = c.post("/api/chat/send", headers=h_alice_owner, json={
        "message": "@클로드 무한대기 테스트",
        "participants": ["claude"],
        "target": "claude",
        "mention_only": True,
    })
    assert r1.status_code == 200

    r2 = c.post("/api/chat/send", headers=h_wife, json={
        "message": "@클로드 와이프 방 대기",
        "participants": ["claude"],
        "target": "claude",
        "mention_only": True,
    })
    assert r2.status_code == 200

    # Agent key cannot cancel (owner-only action -> 403)
    r_forbidden = c.post("/api/chat/cancel", headers=h_alice_agent, json={"session_id": "default"})
    assert r_forbidden.status_code == 403

    # Verify alice pending exists
    pend = c.get("/api/chat/pending?source=claude", headers=h_alice_agent).json()["items"]
    alice_ids = [i["id"] for i in pend]
    assert len(alice_ids) == 1

    # Owner cancels specific pending id
    rc = c.post("/api/chat/cancel", headers=h_alice_owner, json={"ids": alice_ids, "session_id": "default"})
    assert rc.status_code == 200
    body = rc.json()
    assert body["ok"] is True
    assert body["cancelled"] == 1
    assert body["ids"] == alice_ids

    # alice pending is now empty, while wife room pending remains untouched
    alice_feed = c.get("/api/chat/feed?session_id=default", headers=h_alice_owner).json()["items"]
    assert not any(i["status"] == "pending" for i in alice_feed)
    wife_feed = c.get("/api/chat/feed?session_id=default", headers=h_wife).json()["items"]
    assert any(i["status"] == "pending" for i in wife_feed)
