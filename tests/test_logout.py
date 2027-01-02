"""로그아웃: 그 기기의 토큰과 알림만 끊고 다른 기기는 그대로 둔다."""

from __future__ import annotations

import base64
import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main  # noqa: E402
import auth  # noqa: E402
import common  # noqa: E402
import db  # noqa: E402
from feed import chat_events  # noqa: E402
import storage  # noqa: E402
from sqlite_store import SQLiteStore  # noqa: E402

LEE, WIFE = "lee@gmail.com", "wife@gmail.com"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("RELAY_SHARED_KEY", "test-admin-key-123456")
    monkeypatch.setenv("ALLOWED_EMAILS", LEE)
    monkeypatch.setattr(db, "store", open_store(tmp_path / "state.db"))
    c = TestClient(main.app)
    r = c.post("/api/admin/rooms", json={"owner_email": WIFE}, headers={"X-API-Key": "test-admin-key-123456"})
    assert r.status_code == 200
    return c


def open_store(path):
    return SQLiteStore(path, ensure_state_fn=storage._ensure_state, trim_fn=storage._trim, empty_state_fn=dict)


def login(email):
    return {"Authorization": f"Bearer {auth.make_session_token(email)}"}


def subscribe(client, hdr, name):
    sub = {"endpoint": f"https://push.example/{name}", "keys": {"p256dh": "k", "auth": "a"}}
    assert client.post("/api/push/subscribe", json={"subscription": sub, "mode": "all"}, headers=hdr).status_code == 200
    return sub["endpoint"]


def endpoints():
    return {(s["room"], s["endpoint"]) for s in db.store.state["push_subs"]}


def feed(client, hdr):
    return client.get("/api/chat/feed", headers=hdr).status_code


def test_logout_ends_only_this_device(client):
    phone, pc = login(LEE), login(LEE)  # 같은 초에 로그인해도 서로 다른 토큰
    assert phone != pc
    phone_ep, pc_ep = subscribe(client, phone, "phone"), subscribe(client, pc, "pc")

    r = client.post("/api/auth/logout", json={"push_endpoint": phone_ep}, headers=phone)
    assert r.json() == {"ok": True, "push_removed": 1}
    assert feed(client, phone) == 401
    assert client.post("/api/chat/send", json={"message": "hi"}, headers=phone).status_code == 401
    assert client.post("/api/auth/logout", json={}, headers=phone).status_code == 401
    assert feed(client, pc) == 200
    assert {e for _, e in endpoints()} == {pc_ep}
    assert feed(client, login(LEE)) == 200


def test_revocation_survives_restart_and_is_forgotten_after_expiry(client, monkeypatch):
    phone = login(LEE)
    client.post("/api/auth/logout", json={}, headers=phone)
    token = phone["Authorization"].split()[1]
    assert token.rsplit(".", 1)[1] not in json.dumps(db.store.state)

    monkeypatch.setattr(db, "store", open_store(db.store.path))
    assert feed(client, phone) == 401

    db.store.state["revoked_sessions"]["old"] = int(time.time()) - 1
    client.post("/api/auth/logout", json={}, headers=login(LEE))
    assert "old" not in db.store.state["revoked_sessions"]
    assert len(db.store.state["revoked_sessions"]) == 2


def test_cannot_remove_another_rooms_notifications(client):
    wife_ep = subscribe(client, login(WIFE), "wife")
    r = client.post("/api/auth/logout", json={"push_endpoint": wife_ep}, headers=login(LEE))
    assert r.json()["push_removed"] == 0
    assert wife_ep in {e for _, e in endpoints()}


def test_shared_device_only_notifies_the_last_account(client):
    subscribe(client, login(LEE), "tablet")
    tablet = subscribe(client, login(WIFE), "tablet")
    assert [e for _, e in endpoints()] == [tablet]
    assert next(iter(endpoints()))[0] != common.DEFAULT_ROOM


def test_tokens_issued_before_the_update_still_work(client):
    import hashlib
    import hmac
    body = base64.urlsafe_b64encode(json.dumps({"email": LEE, "exp": int(time.time()) + 60}).encode()).decode().rstrip("=")
    old = {"Authorization": f"Bearer {body}.{hmac.new(common.session_secret(), body.encode(), hashlib.sha256).hexdigest()}"}
    assert feed(client, old) == 200
    client.post("/api/auth/logout", json={}, headers=old)
    assert feed(client, old) == 401


def test_logout_needs_a_login(client):
    assert client.post("/api/auth/logout", json={}).status_code == 401
    assert client.post("/api/auth/logout", json={}, headers={"X-API-Key": "test-admin-key-123456"}).status_code == 401


def test_open_live_stream_closes_after_logout(client):
    import asyncio
    phone = login(LEE)

    class Req:
        headers = {"authorization": phone["Authorization"]}

        async def is_disconnected(self):
            return False

    async def run():
        gen = (await chat_events(Req(), email=LEE)).body_iterator
        assert "ready" in await anext(gen)
        client.post("/api/auth/logout", json={}, headers=phone)
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(anext(gen), timeout=1)

    asyncio.run(run())
