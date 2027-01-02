"""멀티룸 격리 테스트: 방 생성/키 발급, 방 키 격리, 기본 방 하위 호환."""

import os
import sys
import tempfile

os.environ.setdefault("RELAY_SHARED_KEY", "test-shared-key")
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-client-id")
os.environ.setdefault("ALLOWED_EMAILS", "boss@example.com")
os.environ.setdefault("RATE_LIMIT_PER_MIN", "10000")
os.environ.setdefault("STATE_PATH", os.path.join(tempfile.mkdtemp(), "state.json"))
os.environ.pop("DATABASE_URL", None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402
import accounts  # noqa: E402
import agents_api  # noqa: E402
import attachments  # noqa: E402
import auth  # noqa: E402
import db  # noqa: E402
import storage  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ADMIN = {"X-API-Key": "test-shared-key"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_SHARED_KEY", "test-shared-key")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("ALLOWED_EMAILS", "boss@example.com")
    monkeypatch.delenv("ROOM_API_KEYS", raising=False)
    monkeypatch.delenv("ROOM_BY_EMAIL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    db.store = storage.FileStore(str(tmp_path / "state.json"), db._store_notify)
    db.attachments_store = attachments.FileAttachments(str(tmp_path / "attachments.json"))
    agents_api._agent_message_rate.clear()
    return TestClient(main.app)


def make_room(client, room, owner=None):
    body = {"room": room}
    if owner:
        body["owner_email"] = owner
    resp = client.post("/api/admin/rooms", json=body, headers=ADMIN)
    assert resp.status_code == 200, resp.text
    return resp.json()["api_key"]


def send_room(client, key, message, **kw):
    payload = {"message": message, "participants": ["claude"]}
    payload.update(kw)
    resp = client.post("/api/chat/send", json=payload,
                       headers={"X-API-Key": key})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_admin_room_create_list_rotate_delete(client):
    # 관리자 키 없이는 생성 불가
    assert client.post("/api/admin/rooms", json={"room": "alice"}).status_code == 401
    key = make_room(client, "alice", "alice@example.com")
    assert len(key) >= 32
    # 원문 키는 저장되지 않고 해시만 남는다
    stored = db.store.state["rooms"]["alice"]
    assert key not in str(stored)
    assert stored["key_hash"] == auth._key_hash(key)
    # 중복/기본 방/잘못된 이름 거부
    assert client.post("/api/admin/rooms", json={"room": "alice"},
                       headers=ADMIN).status_code == 409
    assert client.post("/api/admin/rooms", json={"room": "lee"},
                       headers=ADMIN).status_code == 422
    assert client.post("/api/admin/rooms", json={"room": "나쁜 이름!"},
                       headers=ADMIN).status_code == 422
    # 목록에는 키/해시가 없다
    rooms = client.get("/api/admin/rooms", headers=ADMIN).json()["rooms"]
    assert {r["room"] for r in rooms} == {"lee", "alice"}
    assert "key" not in str(rooms) and "hash" not in str(rooms)
    # 키 교체: 옛 키 무효, 새 키 유효
    new_key = client.post("/api/admin/rooms/alice/rotate-key",
                          headers=ADMIN).json()["api_key"]
    assert client.get("/api/chat/signal?source=claude",
                      headers={"X-API-Key": key}).status_code == 401
    assert client.get("/api/chat/signal?source=claude",
                      headers={"X-API-Key": new_key}).status_code == 200
    # 삭제: 키 폐기, 데이터는 보존
    send_room(client, new_key, "앨리스 메모")
    assert client.delete("/api/admin/rooms/alice", headers=ADMIN).status_code == 200
    assert client.get("/api/chat/signal?source=claude",
                      headers={"X-API-Key": new_key}).status_code == 401
    assert any(i["message"] == "앨리스 메모" for i in db.store.state["items"])


def test_room_key_isolation_signal_pending_feed_reply(client):
    alice = make_room(client, "alice")
    bob = make_room(client, "bob")
    send_room(client, alice, "앨리스 비밀")
    send_room(client, bob, "밥 비밀")
    ha, hb = {"X-API-Key": alice}, {"X-API-Key": bob}

    for headers, mine, other in ((ha, "앨리스 비밀", "밥 비밀"),
                                 (hb, "밥 비밀", "앨리스 비밀")):
        sig = client.get("/api/chat/signal?source=claude", headers=headers).json()
        assert sig == {"has_pending": True, "count": 1}
        pend = client.get("/api/chat/pending?source=claude", headers=headers).json()
        texts = [i["message"] for i in pend["items"]]
        assert any(mine in t for t in texts)
        assert not any(other in t for t in texts)
        assert all(i["room"] in ("alice", "bob") for i in pend["items"])
        ctx = " ".join(c["text"] for c in pend["context"])
        assert mine in ctx and other not in ctx
        feed = client.get("/api/chat/feed?room=lee", headers=headers).json()
        assert feed["room"] in ("alice", "bob")
        assert other not in str(feed["items"])
        agent_feed = client.get("/api/chat/agent-feed", headers=headers).json()
        assert other not in str(agent_feed["items"])

    # 상대 방 항목에 reply/claim 불가
    bob_item = client.get("/api/chat/pending?source=claude", headers=hb).json()["items"][0]
    assert client.post("/api/chat/reply", headers=ha,
                       json={"id": bob_item["id"], "reply": "끼어들기"}).status_code == 403
    assert client.post("/api/chat/claim", headers=ha,
                       json={"item_id": bob_item["id"],
                             "source": "claude"}).status_code == 403
    # 자기 방 reply는 정상
    alice_item = client.get("/api/chat/pending?source=claude", headers=ha).json()["items"][0]
    assert client.post("/api/chat/reply", headers=ha,
                       json={"id": alice_item["id"], "reply": "앨리스 답"}).status_code == 200


def test_agent_message_and_conclusion_stay_in_room(client):
    alice = make_room(client, "alice")
    bob = make_room(client, "bob")
    ha, hb = {"X-API-Key": alice}, {"X-API-Key": bob}
    r = client.post("/api/chat/agent-message", headers=ha,
                    json={"source": "claude", "message": "앨리스 방 인사"})
    assert r.status_code == 200
    bob_feed = client.get("/api/chat/agent-feed", headers=hb).json()
    assert "앨리스 방 인사" not in str(bob_feed["items"])
    alice_feed = client.get("/api/chat/agent-feed", headers=ha).json()
    assert "앨리스 방 인사" in str(alice_feed["items"])

    # conclusion: 방 키로 자기 방에 기록, 상대 회의에는 불가
    bob_meeting = send_room(client, bob, "밥 회의")["meeting_id"]
    assert client.post("/api/chat/conclusion", headers=ha, json={
        "meeting_id": bob_meeting, "decided": ["남의 결론"]}).status_code == 403
    r = client.post("/api/chat/conclusion", headers=ha,
                    json={"decided": ["앨리스 결론"]})
    assert r.status_code == 200
    assert "앨리스 결론" not in str(
        client.get("/api/chat/agent-feed", headers=hb).json()["items"])


def test_default_room_backward_compat(client):
    alice = make_room(client, "alice")
    # 기존 공유 키로 기본 방에 보내고 뮤즈가 받는다
    r = client.post("/api/chat/send", headers=ADMIN, json={
        "message": "기본 방 지시", "participants": ["muse"]})
    assert r.status_code == 200
    send_room(client, alice, "앨리스 지시", participants=["muse"])
    pend = client.get("/api/chat/pending?source=muse", headers=ADMIN).json()
    assert [i["room"] for i in pend["items"]] == ["lee"]
    feed = client.get("/api/chat/feed", headers=ADMIN).json()
    assert feed["room"] == "lee"
    assert "앨리스 지시" not in str(feed["items"])
    # 기본 방 비우기가 다른 방을 숨기지 않는다
    assert client.post("/api/chat/clear", headers=ADMIN).status_code == 200
    alice_feed = client.get("/api/chat/feed",
                            headers={"X-API-Key": alice}).json()
    assert "앨리스 지시" in str(alice_feed["items"])


def test_owner_email_login_locked_to_room(client, monkeypatch):
    make_room(client, "alice", "alice@example.com")
    bob = make_room(client, "bob")
    send_room(client, bob, "밥 비밀")

    async def fake_verify(id_token):
        return {"aud": "test-client-id", "email": "alice@example.com",
                "email_verified": "true"}

    monkeypatch.setattr(accounts, "verify_google_token", fake_verify)
    resp = client.post("/api/auth/google", json={"id_token": "fake"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["room"] == "alice"
    headers = {"Authorization": f"Bearer {resp.json()['session_token']}"}
    feed = client.get("/api/chat/feed?room=bob", headers=headers).json()
    assert feed["room"] == "alice"
    assert "밥 비밀" not in str(feed["items"])


def test_agenda_ack_extend_end_summarize_isolation(client):
    alice = make_room(client, "alice")
    bob = make_room(client, "bob")
    ha, hb = {"X-API-Key": alice}, {"X-API-Key": bob}
    agenda = client.post("/api/chat/agenda", headers=ha,
                         json={"title": "앨리스 안건"}).json()["agenda"]
    assert agenda["room"] == "alice"
    bob_feed = client.get("/api/chat/feed", headers=hb).json()
    assert bob_feed["agendas"] == []
    assert client.post("/api/chat/agenda/status", headers=hb,
                       json={"id": agenda["id"], "status": "done"}).status_code == 403
    assert client.post("/api/chat/agenda/delete", headers=hb,
                       json={"id": agenda["id"]}).status_code == 403

    bob_meeting = send_room(client, bob, "밥 회의")["meeting_id"]
    assert client.post("/api/chat/end", headers=ha,
                       json={"meeting_id": bob_meeting}).status_code == 403
    assert client.post("/api/chat/extend", headers=ha,
                       json={"meeting_id": bob_meeting}).status_code == 403
    # 개입(send meeting_id)도 불가
    assert client.post("/api/chat/send", headers=ha, json={
        "message": "끼어들기", "meeting_id": bob_meeting}).status_code == 403

    # ack: 상대 방 항목은 ack되지 않는다
    bob_item = client.get("/api/chat/pending?source=claude", headers=hb).json()["items"][0]
    client.post("/api/chat/ack", headers=ha, json={"ids": [bob_item["id"]]})
    stored = next(i for i in db.store.state["items"] if i["id"] == bob_item["id"])
    assert not stored["acked"]

    # summarize: 자기 방 전문만
    send_room(client, alice, "앨리스 요약 대상")
    r = client.post("/api/chat/summarize", headers=ha)
    assert r.status_code == 200
    item = next(i for i in db.store.state["items"] if i["id"] == r.json()["id"])
    assert item["room"] == "alice"
    assert "밥 회의" not in item["message"]


def test_attachment_room_isolation(client):
    alice = make_room(client, "alice")
    bob = make_room(client, "bob")
    ha, hb = {"X-API-Key": alice}, {"X-API-Key": bob}
    up = client.post("/api/chat/upload", headers=ha,
                     files={"file": ("memo.txt", b"alice file", "text/plain")})
    assert up.status_code == 200, up.text
    att = up.json()["attachment"]
    assert att["room"] == "alice"
    # 상대 방 키로는 조회/삭제/첨부 불가
    assert client.get(f"/api/chat/attachment/{att['id']}",
                      headers=hb).status_code == 403
    assert client.delete(f"/api/chat/attachment/{att['id']}",
                         headers=hb).status_code == 403
    assert client.post("/api/chat/send", headers=hb, json={
        "message": "남의 첨부", "participants": ["claude"],
        "attachments": [att["id"]]}).status_code == 403
    # 자기 방에서는 정상
    assert client.get(f"/api/chat/attachment/{att['id']}",
                      headers=ha).status_code == 200
    send_room(client, alice, "첨부 포함", attachments=[att["id"]])


def test_room_registry_persists_in_state_file(client, tmp_path):
    key = make_room(client, "alice", "alice@example.com")
    # 같은 상태 파일을 다시 읽어도 방 키 인증이 유지된다
    db.store = storage.FileStore(str(tmp_path / "state.json"), db._store_notify)
    assert auth.room_for_api_key(key) == "alice"
    assert client.get("/api/chat/signal?source=claude",
                      headers={"X-API-Key": key}).status_code == 200
