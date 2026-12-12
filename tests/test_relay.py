"""AI 비서실 릴레이 테스트.

실행: pip install -r requirements-dev.txt && pytest -q
"""

import os
import sys
import tempfile

os.environ.setdefault("RELAY_SHARED_KEY", "test-shared-key")
os.environ.setdefault("GOOGLE_CLIENT_ID", "test-client-id")
os.environ.setdefault("ALLOWED_EMAILS", "boss@example.com")
os.environ.setdefault("RATE_LIMIT_PER_MIN", "10000")
os.environ["STATE_PATH"] = os.path.join(tempfile.mkdtemp(), "state.json")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import main  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app)
API = {"X-API-Key": "test-shared-key"}


@pytest.fixture(autouse=True)
def fresh_state():
    main.store.state = {"items": [], "meetings": {}}
    main.store.save()
    yield


@pytest.fixture()
def session_headers(monkeypatch):
    async def fake_verify(id_token: str) -> dict:
        return {
            "aud": "test-client-id",
            "email": "boss@example.com",
            "email_verified": "true",
        }

    monkeypatch.setattr(main, "verify_google_token", fake_verify)
    resp = client.post("/api/auth/google", json={"id_token": "fake"})
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['session_token']}"}


def send(headers, **kwargs):
    payload = {"message": "테스트 주제"}
    payload.update(kwargs)
    resp = client.post("/api/chat/send", json=payload, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def pending(source):
    resp = client.get(f"/api/chat/pending?source={source}", headers=API)
    assert resp.status_code == 200
    return resp.json()["items"]


def reply(item_id, text="의견입니다", consensus=False):
    resp = client.post(
        "/api/chat/reply",
        json={"id": item_id, "reply": text, "consensus": consensus},
        headers=API,
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------- 로그인 게이트

def test_feed_requires_login():
    assert client.get("/api/chat/feed").status_code == 401


def test_send_requires_login():
    assert client.post("/api/chat/send", json={"message": "x"}).status_code == 401


def test_google_auth_rejects_disallowed_email(monkeypatch):
    async def fake_verify(id_token: str) -> dict:
        return {"aud": "test-client-id", "email": "stranger@example.com",
                "email_verified": "true"}

    monkeypatch.setattr(main, "verify_google_token", fake_verify)
    resp = client.post("/api/auth/google", json={"id_token": "fake"})
    assert resp.status_code == 403


def test_google_auth_rejects_wrong_client(monkeypatch):
    async def fake_verify(id_token: str) -> dict:
        return {"aud": "other-client", "email": "boss@example.com",
                "email_verified": "true"}

    monkeypatch.setattr(main, "verify_google_token", fake_verify)
    resp = client.post("/api/auth/google", json={"id_token": "fake"})
    assert resp.status_code == 401


# ---------------------------------------------------------------- 키 인증

def test_agent_api_requires_key():
    assert client.get("/api/chat/signal?source=muse").status_code == 401
    assert client.get(
        "/api/chat/signal?source=muse", headers={"X-API-Key": "wrong"}
    ).status_code == 401


def test_signal_empty():
    resp = client.get("/api/chat/signal?source=muse", headers=API)
    assert resp.json() == {"has_pending": False, "count": 0}


# ---------------------------------------------------------------- 회의 순환

def test_meeting_rotation_muse_pickle_rok(session_headers):
    result = send(session_headers, participants=["muse", "pickle", "rok"],
                  meeting_turns=4)
    assert result["assignee"] == "muse"

    order = []
    for _ in range(4):
        found = [pending(s) for s in ("muse", "pickle", "rok")]
        current = next(items[0] for items in found if items)
        order.append(current["source"])
        out = reply(current["id"])
    assert order == ["muse", "pickle", "rok", "muse"]
    assert out["meeting_ended"] is True
    assert pending("pickle") == []


def test_consensus_ends_meeting_early(session_headers):
    send(session_headers, participants=["muse", "pickle"], meeting_turns=8)
    first = pending("muse")[0]
    reply(first["id"])
    second = pending("pickle")[0]
    out = reply(second["id"], text="합의합니다", consensus=True)
    assert out["meeting_ended"] is True
    assert out["next_turn_id"] is None
    assert pending("muse") == []


def test_extend_revives_finished_meeting(session_headers):
    result = send(session_headers, participants=["muse", "pickle"], meeting_turns=2)
    reply(pending("muse")[0]["id"])
    out = reply(pending("pickle")[0]["id"])
    assert out["meeting_ended"] is True

    resp = client.post(
        "/api/chat/extend",
        json={"meeting_id": result["meeting_id"], "add_turns": 4},
        headers=session_headers,
    )
    assert resp.status_code == 200
    assert resp.json()["meeting_turns"] == 6
    assert resp.json()["revived_turn_id"]
    # 3턴째는 다시 muse 몫
    assert pending("muse")[0]["turn_index"] == 3


def test_extend_over_max_rejected(session_headers):
    result = send(session_headers, participants=["muse"], meeting_turns=28)
    resp = client.post(
        "/api/chat/extend",
        json={"meeting_id": result["meeting_id"], "add_turns": 4},
        headers=session_headers,
    )
    assert resp.status_code == 422


def test_duplicate_reply_does_not_create_next_turn(session_headers):
    send(session_headers, participants=["muse", "pickle"], meeting_turns=4)
    first = pending("muse")[0]
    reply(first["id"])
    out = reply(first["id"], text="중복 답장")
    assert out["duplicate"] is True
    assert len(pending("pickle")) == 1  # 다음 턴은 하나만


def test_meeting_turns_out_of_range_422(session_headers):
    for bad in (0, 31):
        resp = client.post(
            "/api/chat/send",
            json={"message": "x", "meeting_turns": bad},
            headers=session_headers,
        )
        assert resp.status_code == 422


def test_one_on_one_target(session_headers):
    result = send(session_headers, target="rok", meeting_turns=1)
    assert result["assignee"] == "rok"
    item = pending("rok")[0]
    assert item["target"] == "rok"
    out = reply(item["id"])
    assert out["meeting_ended"] is True


def test_feed_and_ack(session_headers):
    send(session_headers, participants=["muse"], meeting_turns=1)
    reply(pending("muse")[0]["id"], text="답변")
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    sources = [i["source"] for i in feed["items"]]
    assert sources == ["web", "muse"]
    assert feed["items"][1]["reply"] == "답변"

    ids = [i["id"] for i in feed["items"]]
    resp = client.post("/api/chat/ack", json={"ids": ids}, headers=session_headers)
    assert resp.status_code == 200
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert all(i["acked"] for i in feed["items"])
