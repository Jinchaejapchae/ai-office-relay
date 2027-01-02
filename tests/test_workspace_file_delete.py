"""Tests for permanent attachment deletion (disk + feed pruning) and generated artifact deletion."""

import os
import sys
import tempfile

os.environ.setdefault("RELAY_SHARED_KEY", "ADMIN_TEST_KEY")
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-client-id")
os.environ.setdefault("ALLOWED_EMAILS", "boss@example.com")
os.environ.setdefault("RATE_LIMIT_PER_MIN", "10000")
os.environ.setdefault("STATE_PATH", os.path.join(tempfile.mkdtemp(), "state.json"))
os.environ.pop("DATABASE_URL", None)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from fastapi.testclient import TestClient  # noqa: E402

import main as relay  # noqa: E402
import agents_api  # noqa: E402
import attachments  # noqa: E402
import auth  # noqa: E402
import db  # noqa: E402
import storage  # noqa: E402


def _reset_state(monkeypatch, tmp_path):
    monkeypatch.setenv("RELAY_SHARED_KEY", "ADMIN_TEST_KEY")
    monkeypatch.setenv("ALLOWED_EMAILS", "boss@example.com")
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "10000")
    monkeypatch.delenv("ROOM_API_KEYS", raising=False)
    monkeypatch.delenv("ROOM_BY_EMAIL", raising=False)
    monkeypatch.setattr(db, "store", storage.FileStore(str(tmp_path / "state.json"), db._store_notify))
    monkeypatch.setattr(db, "attachments_store", attachments.FileAttachments(str(tmp_path / "attachments.json")))
    agents_api._agent_message_rate.clear()
    auth._rate.clear()
    return TestClient(relay.app)


def test_delete_attachment_prunes_feed_and_session_attachments(monkeypatch, tmp_path):
    client = _reset_state(monkeypatch, tmp_path)
    headers = {"X-API-Key": "ADMIN_TEST_KEY"}

    # Upload an image
    up = client.post(
        "/api/chat/upload",
        headers=headers,
        files={"file": ("sample.png", b"\x89PNG\r\n\x1a\nfake", "image/png")},
    )
    assert up.status_code == 200, up.text
    att_id = up.json()["attachment"]["id"]

    # Send a chat message referencing the attachment
    sent = client.post(
        "/api/chat/send",
        headers=headers,
        json={"message": "사진 확인해줘", "attachments": [att_id], "participants": ["muse"]},
    )
    assert sent.status_code == 200, sent.text

    # Before delete: present in feed & session-attachments
    feed_before = client.get("/api/chat/feed", headers=headers).json()
    assert any(
        a["id"] == att_id
        for it in feed_before["items"]
        for a in (it.get("attachments") or [])
    )
    sess_before = client.get("/api/chat/session-attachments", headers=headers).json()
    assert any(a["id"] == att_id for a in sess_before["attachments"])

    # Permanent delete
    dl = client.delete(f"/api/chat/attachment/{att_id}", headers=headers)
    assert dl.status_code == 200, dl.text
    assert dl.json()["ok"] is True
    assert dl.json()["removed_refs"] >= 1

    # After delete: gone from binary download, feed, and session-attachments
    assert client.get(f"/api/chat/attachment/{att_id}", headers=headers).status_code == 404
    feed_after = client.get("/api/chat/feed", headers=headers).json()
    assert not any(
        a["id"] == att_id
        for it in feed_after["items"]
        for a in (it.get("attachments") or [])
    )
    sess_after = client.get("/api/chat/session-attachments", headers=headers).json()
    assert not any(a["id"] == att_id for a in sess_after["attachments"])

    # Second delete returns 404
    assert client.delete(f"/api/chat/attachment/{att_id}", headers=headers).status_code == 404


def test_delete_generated_artifact_is_room_scoped_and_in_feed(monkeypatch, tmp_path):
    client = _reset_state(monkeypatch, tmp_path)
    admin = {"X-API-Key": "ADMIN_TEST_KEY"}

    # Create a second family room
    created = client.post("/api/admin/rooms", headers=admin, json={"owner_email": "wife@example.com"})
    assert created.status_code == 200, created.text
    wife_key = created.json()["owner_api_key"]
    wife = {"X-API-Key": wife_key}

    r1 = client.post("/api/chat/artifact/delete", headers=admin, json={"artifact_id": "art-123-0"})
    assert r1.status_code == 200, r1.text
    assert "art-123-0" in r1.json()["deleted_artifacts"]

    # Visible in admin feed, NOT leaked to wife room
    admin_feed = client.get("/api/chat/feed", headers=admin).json()
    assert "art-123-0" in admin_feed["deleted_artifacts"]

    wife_feed = client.get("/api/chat/feed", headers=wife).json()
    assert "art-123-0" not in wife_feed["deleted_artifacts"]

    # Wife can delete in her own room independently
    r2 = client.post("/api/chat/artifact/delete", headers=wife, json={"artifact_id": "art-wife-1"})
    assert r2.status_code == 200
    assert "art-wife-1" in client.get("/api/chat/feed", headers=wife).json()["deleted_artifacts"]
    assert "art-wife-1" not in client.get("/api/chat/feed", headers=admin).json()["deleted_artifacts"]
