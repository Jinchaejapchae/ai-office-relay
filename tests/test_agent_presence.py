"""새 세션에서도 비서 접속 상태가 맞게 보이는지 테스트."""

import agent_status  # noqa: E402
import db  # noqa: E402
import time  # noqa: E402
import pytest
from test_role_keys_limits import ADMIN, client, make_room  # noqa: F401


@pytest.fixture(autouse=True)
def clean_presence():
    agent_status._agent_presence.clear()
    yield
    agent_status._agent_presence.clear()


def poll(client, source, headers=ADMIN):
    r = client.get(f"/api/chat/signal?source={source}", headers=headers)
    assert r.status_code == 200, r.text


def feed(client, headers=ADMIN, session_id="default", etag=None):
    h = {**headers, **({"If-None-Match": etag} if etag else {})}
    return client.get(f"/api/chat/feed?session_id={session_id}", headers=h)


def test_new_session_shows_polling_agents_connected(client):
    for source in ("muse", "gemini", "claude", "antigravity"):
        poll(client, source)
    sid = client.post("/api/chat/sessions", headers=ADMIN,
                      json={"title": "새 세션"}).json()["session"]["id"]
    data = feed(client, session_id=sid).json()
    assert data["items"] == []
    assert {k: v["status"] for k, v in data["agent_status"].items()} == {
        "muse": "ok", "gemini": "ok", "claude": "ok", "antigravity": "ok"}
    assert "gpt" not in data["agent_status"]


def test_stopped_agent_expires_and_etag_changes(client, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    before = feed(client).headers["etag"]
    poll(client, "claude")
    r = feed(client, etag=before)
    assert r.status_code == 200
    # 같은 비서가 다시 확인해도 화면은 다시 받지 않는다
    clock[0] += 30
    poll(client, "claude")
    assert feed(client, etag=r.headers["etag"]).status_code == 304
    clock[0] += agent_status.PRESENCE_IDLE_SECONDS + 1
    gone = feed(client, etag=r.headers["etag"])
    assert gone.status_code == 200
    assert "claude" not in gone.json()["agent_status"]


def test_working_agent_stays_connected_longer(client, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    client.post("/api/chat/send", headers=ADMIN,
                json={"message": "오래 걸리는 일", "participants": ["claude"]})
    poll(client, "claude")
    clock[0] += agent_status.PRESENCE_IDLE_SECONDS + 1
    assert feed(client).json()["agent_status"]["claude"]["status"] == "ok"
    clock[0] += agent_status.PRESENCE_BUSY_SECONDS
    assert "claude" not in feed(client).json()["agent_status"]


def test_room_agent_only_online_in_its_room(client):
    alice, bob = make_room(client, "alice"), make_room(client, "bob")
    poll(client, "muse", {"X-API-Key": alice["agent_api_key"]})
    poll(client, "claude")  # 관리자 키의 비서는 모든 방을 본다
    a = feed(client, {"X-API-Key": alice["owner_api_key"]}).json()["agent_status"]
    b = feed(client, {"X-API-Key": bob["owner_api_key"]}).json()["agent_status"]
    assert set(a) == {"muse", "claude"}
    assert set(b) == {"claude"}


def test_reported_quota_wins_over_presence(client):
    client.post("/api/chat/agent-status", headers=ADMIN,
                json={"source": "claude", "status": "quota_exceeded"})
    poll(client, "claude")
    assert feed(client).json()["agent_status"]["claude"]["status"] == "quota_exceeded"
    # 화면용 값이 저장된 상태를 바꾸지 않는다
    poll(client, "gemini")
    feed(client)
    assert "gemini" not in db.store.state["agent_status"]["lee"]


def test_offline_report_shows_until_next_poll(client):
    poll(client, "claude")
    client.post("/api/chat/agent-status", headers=ADMIN,
                json={"source": "claude", "status": "offline"})
    assert feed(client).json()["agent_status"]["claude"]["status"] == "offline"
    poll(client, "claude")
    assert feed(client).json()["agent_status"]["claude"]["status"] == "ok"


def test_old_ok_report_expires(client, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    client.post("/api/chat/agent-status", headers=ADMIN,
                json={"source": "gemini", "status": "ok"})
    assert feed(client).json()["agent_status"]["gemini"]["status"] == "ok"
    clock[0] += agent_status.PRESENCE_IDLE_SECONDS + 1
    assert "gemini" not in feed(client).json()["agent_status"]
