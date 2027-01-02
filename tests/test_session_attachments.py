"""Tests for per-session persistent attachment listing and propagation in /api/chat/pending."""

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
    monkeypatch.setenv("ALLOWED_EMAILS", "lee@gmail.com")
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    db.store.path = tmp_path / "state.json"
    db.store.state = storage._ensure_state({})
    db.attachments_store.base_dir = tmp_path / "attachments"
    db.attachments_store.base_dir.mkdir(parents=True, exist_ok=True)
    return TestClient(main.app)


def test_session_attachments_persist_across_long_session_and_isolate_sessions(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    admin_hdr = {"X-API-Key": "test-admin-key-123456"}

    # Create two sessions: s1 and s2
    s1 = client.post("/api/chat/sessions", json={"title": "사진 세션"}, headers=admin_hdr).json()["session"]["id"]
    s2 = client.post("/api/chat/sessions", json={"title": "다른 세션"}, headers=admin_hdr).json()["session"]["id"]

    # Upload a photo in s1 and a note in s2
    up1 = client.post(
        "/api/chat/upload",
        files={"file": ("camera.jpg", io.BytesIO(b"\xff\xd8\xff\xe0FAKEJPEG"), "image/jpeg")},
        headers=admin_hdr,
    )
    assert up1.status_code == 200
    att1 = up1.json()["attachment"]["id"]

    up2 = client.post(
        "/api/chat/upload",
        files={"file": ("other.txt", io.BytesIO(b"secret other session"), "text/plain")},
        headers=admin_hdr,
    )
    assert up2.status_code == 200
    att2 = up2.json()["attachment"]["id"]

    # Send message with photo in s1, and message with note in s2
    r1 = client.post(
        "/api/chat/send",
        json={"message": "방금 찍은 사진이야", "attachments": [att1], "session_id": s1, "participants": ["muse"]},
        headers=admin_hdr,
    )
    assert r1.status_code == 200
    r2 = client.post(
        "/api/chat/send",
        json={"message": "다른 세션 파일", "attachments": [att2], "session_id": s2, "participants": ["muse"]},
        headers=admin_hdr,
    )
    assert r2.status_code == 200

    # Push 22 more messages in s1 (beyond CONTEXT_LIMIT=20)
    for n in range(22):
        client.post(
            "/api/chat/send",
            json={"message": f"대화 {n}", "session_id": s1, "participants": ["muse"]},
            headers=admin_hdr,
        )

    # Now ask Claude about the earlier photo in s1
    r_ask = client.post(
        "/api/chat/send",
        json={"message": "@클로드 아까 올린 사진 분석해줘", "session_id": s1, "participants": ["claude"], "mention_only": True},
        headers=admin_hdr,
    )
    assert r_ask.status_code == 200

    # 1. Endpoint lists s1 attachments only (still includes camera.jpg even after 22 messages!)
    r_list = client.get(f"/api/chat/session-attachments?session_id={s1}", headers=admin_hdr)
    assert r_list.status_code == 200
    listed_ids = [a["id"] for a in r_list.json()["attachments"]]
    assert att1 in listed_ids
    assert att2 not in listed_ids

    # 2. /api/chat/pending carries session_attachments for s1 (including camera.jpg)
    pend = client.get("/api/chat/pending?source=claude", headers=admin_hdr)
    assert pend.status_code == 200
    sess_atts = pend.json().get("session_attachments") or []
    sess_ids = [a["id"] for a in sess_atts]
    assert att1 in sess_ids
    assert att2 not in sess_ids
