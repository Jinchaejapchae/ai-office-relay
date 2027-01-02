"""Tests for per-room local_exec policy (approve/allow/off) and multi-room attachment upload."""

from __future__ import annotations

import io
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main  # noqa: E402
import db  # noqa: E402
import storage  # noqa: E402


def _make_client(monkeypatch, tmp_path):
    monkeypatch.setenv("RELAY_SHARED_KEY", "test-admin-key-123456")
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    db.store.path = tmp_path / "state.json"
    db.store.state = storage._ensure_state({})
    db.attachments_store.base_dir = tmp_path / "attachments"
    db.attachments_store.base_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(main.app)


def test_room_policy_defaults_isolation_and_pending_propagation(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    admin_hdr = {"X-API-Key": "test-admin-key-123456"}

    r_room = client.post("/api/admin/rooms", json={"room": "fairyeo23"}, headers=admin_hdr)
    assert r_room.status_code == 200
    owner_hdr = {"X-API-Key": r_room.json()["owner_api_key"]}
    agent_hdr = {"X-API-Key": r_room.json()["agent_api_key"]}

    # Default policy is "approve"
    r_def = client.get("/api/chat/room-policy", headers=owner_hdr)
    assert r_def.status_code == 200
    assert r_def.json() == {"ok": True, "room": "fairyeo23", "local_exec": "approve"}

    # Agent key cannot modify owner policy
    assert client.post("/api/chat/room-policy", json={"local_exec": "allow"}, headers=agent_hdr).status_code == 403

    # Fairyeo23 owner enables "allow" -> does not affect lee room
    r_set = client.post("/api/chat/room-policy", json={"local_exec": "allow"}, headers=owner_hdr)
    assert r_set.status_code == 200
    assert r_set.json()["local_exec"] == "allow"

    assert client.get("/api/chat/room-policy", headers=admin_hdr).json()["local_exec"] == "approve"
    assert client.get("/api/chat/feed", headers=owner_hdr).json()["local_exec"] == "allow"
    assert client.get("/api/chat/feed", headers=admin_hdr).json()["local_exec"] == "approve"

    # Pending items carry their room's local_exec policy
    send_r = client.post(
        "/api/chat/send",
        json={"message": "@안티그래비티 영상 편집해줘", "participants": ["muse", "antigravity"], "mode": "free", "mention_only": True},
        headers=owner_hdr,
    )
    assert send_r.status_code == 200
    pend = client.get("/api/chat/pending?source=antigravity", headers=admin_hdr)
    assert pend.status_code == 200
    items = pend.json()["items"]
    assert len(items) == 1
    assert items[0]["room"] == "fairyeo23"
    assert items[0]["local_exec"] == "allow"


def test_upload_attachment_to_target_room_and_isolation(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    admin_hdr = {"X-API-Key": "test-admin-key-123456"}

    r_room = client.post("/api/admin/rooms", json={"room": "fairyeo23"}, headers=admin_hdr)
    assert r_room.status_code == 200
    owner_hdr = {"X-API-Key": r_room.json()["owner_api_key"]}

    # Admin/poller uploads an edited file targeted to fairyeo23 room
    up = client.post(
        "/api/chat/upload?room=fairyeo23",
        files={"file": ("edited.mp4", io.BytesIO(b"FAKE_MP4_DATA"), "video/mp4")},
        headers=admin_hdr,
    )
    assert up.status_code == 200
    att = up.json()["attachment"]
    att_id = att["id"]

    # Fairyeo23 owner can download it; room-locked key cannot spoof another room on upload
    dl = client.get(f"/api/chat/attachment/{att_id}", headers=owner_hdr)
    assert dl.status_code == 200
    assert dl.content == b"FAKE_MP4_DATA"

    # Fairyeo23 owner passing ?room=lee still stays locked to fairyeo23
    up2 = client.post(
        "/api/chat/upload?room=lee",
        files={"file": ("note.txt", io.BytesIO(b"hello"), "text/plain")},
        headers=owner_hdr,
    )
    assert up2.status_code == 200
    row2 = db.attachments_store.get(up2.json()["attachment"]["id"])
    assert row2 is not None and row2[0]["room"] == "fairyeo23"
