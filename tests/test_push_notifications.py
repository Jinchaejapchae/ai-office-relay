"""Tests for Web Push subscription, room isolation, mode filtering (all/muse/off), and 410 pruning."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main  # noqa: E402
import db  # noqa: E402
import push  # noqa: E402
import storage  # noqa: E402


def _make_client(monkeypatch, tmp_path):
    monkeypatch.setenv("RELAY_SHARED_KEY", "test-admin-key-123456")
    monkeypatch.setenv("STATE_PATH", str(tmp_path / "state.json"))
    db.store.path = tmp_path / "state.json"
    db.store.state = storage._ensure_state({})
    return TestClient(main.app)


def test_push_subscribe_mode_filtering_and_room_isolation(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    admin_hdr = {"X-API-Key": "test-admin-key-123456"}

    # Create isolated wife room
    r_room = client.post("/api/admin/rooms", json={"room": "wife"}, headers=admin_hdr)
    assert r_room.status_code == 200
    wife_owner_key = r_room.json()["owner_api_key"]
    wife_agent_key = r_room.json()["agent_api_key"]

    # Subscribe lee (mode=all), lee second device (mode=muse), and wife (mode=all)
    sub_lee_all = {"endpoint": "https://push.example/lee-all", "keys": {"p256dh": "k1", "auth": "a1"}}
    sub_lee_muse = {"endpoint": "https://push.example/lee-muse", "keys": {"p256dh": "k2", "auth": "a2"}}
    sub_wife_all = {"endpoint": "https://push.example/wife-all", "keys": {"p256dh": "k3", "auth": "a3"}}

    assert client.post("/api/push/subscribe", json={"subscription": sub_lee_all, "mode": "all"}, headers=admin_hdr).status_code == 200
    assert client.post("/api/push/subscribe", json={"subscription": sub_lee_muse, "mode": "muse"}, headers=admin_hdr).status_code == 200
    assert client.post("/api/push/subscribe", json={"subscription": sub_wife_all, "mode": "all"}, headers={"X-API-Key": wife_owner_key}).status_code == 200

    # Agent key cannot subscribe as owner
    assert client.post("/api/push/subscribe", json={"subscription": sub_wife_all, "mode": "all"}, headers={"X-API-Key": wife_agent_key}).status_code == 403

    sent = []

    def fake_send(sub_info, payload_json):
        sent.append((sub_info["endpoint"], json.loads(payload_json)))
        return 201

    monkeypatch.setattr(push, "_send_webpush_one", fake_send)

    # Claude reply in lee room -> ONLY lee-all receives it (not lee-muse, not wife)
    count1 = push.dispatch_push_notification(
        room="lee", source="claude", reply_text="클로드가 정리했어요.", item_id="i1", sync=True
    )
    assert count1 == 1
    assert [ep for ep, _ in sent] == ["https://push.example/lee-all"]
    assert sent[0][1]["title"] == "클로드 답변"

    # Muse reply in lee room -> BOTH lee-all and lee-muse receive it (still not wife)
    sent.clear()
    count2 = push.dispatch_push_notification(
        room="lee", source="muse", reply_text="뮤즈 최종 요약입니다.", item_id="i2", sync=True
    )
    assert count2 == 2
    assert {ep for ep, _ in sent} == {"https://push.example/lee-all", "https://push.example/lee-muse"}

    # Wife room reply -> ONLY wife receives it
    sent.clear()
    count3 = push.dispatch_push_notification(
        room="wife", source="gemini", reply_text="제미나이 답장입니다.", item_id="i3", sync=True
    )
    assert count3 == 1
    assert [ep for ep, _ in sent] == ["https://push.example/wife-all"]


def test_push_prunes_410_and_vapid_never_leaks_private_key(monkeypatch, tmp_path):
    client = _make_client(monkeypatch, tmp_path)
    admin_hdr = {"X-API-Key": "test-admin-key-123456"}
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "PUB_KEY_SAFE_123")
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "SUPER_SECRET_PRIV_KEY_999")
    monkeypatch.setattr(push, "_pywebpush_available", lambda: True)

    r_key = client.get("/api/push/vapid-public-key", headers=admin_hdr)
    assert r_key.status_code == 200
    body = r_key.json()
    assert body == {"enabled": True, "public_key": "PUB_KEY_SAFE_123"}
    assert "SUPER_SECRET_PRIV_KEY_999" not in r_key.text

    sub = {"endpoint": "https://push.example/dead-phone", "keys": {"p256dh": "k1", "auth": "a1"}}
    assert client.post("/api/push/subscribe", json={"subscription": sub, "mode": "all"}, headers=admin_hdr).status_code == 200
    assert len(db.store.state["push_subs"]) == 1

    # Simulate 410 Gone -> subscription auto-pruned
    monkeypatch.setattr(push, "_send_webpush_one", lambda _sub, _payload: 410)
    push.dispatch_push_notification(room="lee", source="claude", reply_text="테스트", item_id="i4", sync=True)
    assert db.store.state["push_subs"] == []

    # Unsubscribe endpoint works cleanly
    assert client.post("/api/push/subscribe", json={"subscription": sub, "mode": "all"}, headers=admin_hdr).status_code == 200
    r_unsub = client.post("/api/push/unsubscribe", json={"endpoint": sub["endpoint"]}, headers=admin_hdr)
    assert r_unsub.status_code == 200 and r_unsub.json()["removed"] == 1
