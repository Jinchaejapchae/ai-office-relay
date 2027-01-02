"""Tests for admin Google-session room invite (email-only room creation + isolation)."""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main  # noqa: E402
import auth  # noqa: E402
import db  # noqa: E402
import storage  # noqa: E402


def _make_client(monkeypatch, tmp_path):
    monkeypatch.setenv("RELAY_SHARED_KEY", "test-admin-key-123456")
    monkeypatch.setenv("ALLOWED_EMAILS", "lee@gmail.com")
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    db.store.path = tmp_path / "state.json"
    db.store.state = storage._ensure_state({})
    return TestClient(main.app)


def test_admin_session_can_invite_by_email_only_and_list_rooms(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    lee_tok = auth.make_session_token("lee@gmail.com")
    lee_hdr = {"Authorization": f"Bearer {lee_tok}"}

    r = client.post("/api/admin/rooms", json={"owner_email": "Friend.Kim@Gmail.com"}, headers=lee_hdr)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["room"] == "friend-kim"
    assert body["owner_email"] == "friend.kim@gmail.com"

    # Duplicate email returns 409
    r_dup = client.post("/api/admin/rooms", json={"owner_email": "friend.kim@gmail.com"}, headers=lee_hdr)
    assert r_dup.status_code == 409

    # Admin session can list rooms
    r_list = client.get("/api/admin/rooms", headers=lee_hdr)
    assert r_list.status_code == 200
    rooms = {item["room"]: item for item in r_list.json()["rooms"]}
    assert "friend-kim" in rooms
    assert rooms["friend-kim"]["owner_email"] == "friend.kim@gmail.com"

    # Invited family user session is strictly forbidden from admin endpoints
    fam_tok = auth.make_session_token("friend.kim@gmail.com")
    fam_hdr = {"Authorization": f"Bearer {fam_tok}"}
    assert client.get("/api/admin/rooms", headers=fam_hdr).status_code == 403
    assert client.post("/api/admin/rooms", json={"owner_email": "other@gmail.com"}, headers=fam_hdr).status_code == 403

    # Room-locked owner key is also forbidden
    owner_hdr = {"X-API-Key": body["owner_api_key"]}
    assert client.get("/api/admin/rooms", headers=owner_hdr).status_code == 403
    assert client.post("/api/admin/rooms", json={"owner_email": "other2@gmail.com"}, headers=owner_hdr).status_code == 403


def test_empty_room_without_email_is_rejected(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    admin_hdr = {"X-API-Key": "test-admin-key-123456"}
    assert client.post("/api/admin/rooms", json={"room": ""}, headers=admin_hdr).status_code == 422
    assert client.post("/api/admin/rooms", json={}, headers=admin_hdr).status_code == 422
