"""Google ID 기본 호칭 및 방별 닉네임 변경·초기화·격리 테스트."""

import main
from test_role_keys_limits import ADMIN, client, make_room  # noqa: F401


def test_google_id_default_and_multiple_nickname_changes(client, monkeypatch):
    monkeypatch.setenv("ALLOWED_EMAILS", "alice.dev@gmail.com")
    # Default uses Google email local part when no custom nickname is set
    f0 = client.get("/api/chat/feed", headers=ADMIN)
    assert f0.status_code == 200
    d0 = f0.json()
    assert d0["owner_default_name"] == "alice.dev"
    assert d0["owner_name"] == "alice.dev"
    assert d0["owner_nickname"] == ""

    # Change nickname multiple times — latest nickname always wins
    for nick in ("민수", "보스", "캡틴"):
        r = client.post("/api/chat/profile/nickname", headers=ADMIN, json={"nickname": nick})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["nickname"] == nick
        assert body["owner_name"] == nick
        assert body["default_name"] == "alice.dev"

    # Send message and check pending item + recent context reflect the latest nickname
    sent = client.post("/api/chat/send", headers=ADMIN, json={"message": "안녕!", "participants": ["claude"]})
    assert sent.status_code == 200
    pend = client.get("/api/chat/pending?source=claude", headers=ADMIN).json()
    assert pend["items"][0]["owner_name"] == "캡틴"
    assert any(c.get("source") == "web" and c.get("name") == "캡틴" for c in pend["context"])

    # Change nickname again mid-conversation -> existing context & pending immediately switch
    r2 = client.post("/api/chat/profile/nickname", headers=ADMIN, json={"nickname": "루나"})
    assert r2.status_code == 200
    pend2 = client.get("/api/chat/pending?source=claude", headers=ADMIN).json()
    assert pend2["items"][0]["owner_name"] == "루나"
    assert any(c.get("source") == "web" and c.get("name") == "루나" for c in pend2["context"])

    # Reset nickname to empty -> falls back to Google ID
    r3 = client.post("/api/chat/profile/nickname", headers=ADMIN, json={"nickname": ""})
    assert r3.status_code == 200
    assert r3.json()["owner_name"] == "alice.dev"
    assert r3.json()["nickname"] == ""
    f_reset = client.get("/api/chat/feed", headers=ADMIN).json()
    assert f_reset["owner_name"] == "alice.dev"


def test_nickname_room_isolation_and_agent_key_denied(client):
    alice = make_room(client, "alice")
    bob = make_room(client, "bob")

    # Agent key cannot change owner nickname
    r_denied = client.post(
        "/api/chat/profile/nickname",
        headers={"X-API-Key": alice["agent_api_key"]},
        json={"nickname": "해커"},
    )
    assert r_denied.status_code == 403

    # Owner key updates only their own room
    r_alice = client.post(
        "/api/chat/profile/nickname",
        headers={"X-API-Key": alice["owner_api_key"]},
        json={"nickname": "앨리스짱"},
    )
    assert r_alice.status_code == 200
    assert r_alice.json()["owner_name"] == "앨리스짱"

    f_alice = client.get("/api/chat/feed", headers={"X-API-Key": alice["owner_api_key"]}).json()
    f_bob = client.get("/api/chat/feed", headers={"X-API-Key": bob["owner_api_key"]}).json()
    assert f_alice["owner_name"] == "앨리스짱"
    assert f_bob["owner_name"] != "앨리스짱"
