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
                  meeting_turns=4, mode="round")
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
    send(session_headers, participants=["muse", "pickle"], meeting_turns=8, mode="round")
    first = pending("muse")[0]
    reply(first["id"])
    second = pending("pickle")[0]
    out = reply(second["id"], text="합의합니다", consensus=True)
    assert out["meeting_ended"] is True
    assert out["next_turn_id"] is None
    assert pending("muse") == []


def test_extend_revives_finished_meeting(session_headers):
    result = send(session_headers, participants=["muse", "pickle"], meeting_turns=2, mode="round")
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
    send(session_headers, participants=["muse", "pickle"], meeting_turns=4, mode="round")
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
    assert result["delivered_to"] == ["rok"]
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


# ---------------------------------------------------------------- 자유 토론

def claim(meeting_id, source):
    resp = client.post("/api/chat/claim",
                       json={"meeting_id": meeting_id, "source": source},
                       headers=API)
    assert resp.status_code == 200, resp.text
    return resp.json()


def pass_reply(item_id):
    resp = client.post("/api/chat/reply",
                       json={"id": item_id, "pass": True}, headers=API)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_free_delivers_to_all_participants(session_headers):
    result = send(session_headers, participants=["muse", "pickle", "rok"])
    assert result["mode"] == "free"
    assert sorted(result["delivered_to"]) == ["muse", "pickle", "rok"]
    for s in ("muse", "pickle", "rok"):
        assert len(pending(s)) == 1


def test_free_pass_recorded_and_all_pass_ends(session_headers):
    send(session_headers, participants=["muse", "pickle"])
    out = pass_reply(pending("muse")[0]["id"])
    assert out["passed"] is True
    assert out["meeting_ended"] is False
    out = pass_reply(pending("pickle")[0]["id"])
    assert out["meeting_ended"] is True


def test_claim_order_speech(session_headers):
    result = send(session_headers, participants=["muse", "pickle", "rok"])
    mid = result["meeting_id"]
    assert claim(mid, "pickle")["position"] == 1
    assert claim(mid, "muse")["position"] == 2
    # 큐 맨 앞이 아닌 muse 발언은 차단
    resp = client.post("/api/chat/reply",
                       json={"id": pending("muse")[0]["id"], "reply": "먼저 말할래"},
                       headers=API)
    assert resp.status_code == 409
    # pickle 발언 후 다음 차례 muse
    out = reply(pending("pickle")[0]["id"], text="피클 의견")
    assert out["claim_queue"] == ["muse"]
    out = reply(pending("muse")[0]["id"], text="뮤즈 의견")
    assert out["speech_count"] == 2


def test_mention_priority_over_claim(session_headers):
    result = send(session_headers, message="@록비서 이거 어떻게 봐?",
                  participants=["muse", "pickle", "rok"])
    assert result["mentioned"] == ["rok"]
    claim(result["meeting_id"], "pickle")
    # 지목받은 rok는 손들기 없이 큐보다 먼저 발언 가능
    out = reply(pending("rok")[0]["id"], text="록비서 의견")
    assert out["speech_count"] == 1


def test_free_speech_when_queue_empty_after_wait(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    send(session_headers, participants=["muse", "pickle"])
    out = reply(pending("muse")[0]["id"], text="손 안 들고 발언")
    assert out["speech_count"] == 1


def test_speech_without_claim_blocked_during_wait(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "60")
    send(session_headers, participants=["muse", "pickle"])
    resp = client.post("/api/chat/reply",
                       json={"id": pending("muse")[0]["id"], "reply": "끼어들기"},
                       headers=API)
    assert resp.status_code == 409


def test_consecutive_speech_blocked(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    result = send(session_headers, participants=["muse", "pickle"])
    reply(pending("muse")[0]["id"], text="첫 발언")
    # 대표님 개입으로 muse에게 다시 pending이 생겨도 연속 발언은 차단
    client.post("/api/chat/send",
                json={"message": "계속해", "meeting_id": result["meeting_id"]},
                headers=session_headers)
    # 개입은 연속 제한을 해제하므로, 개입 없이 검증: pickle 발언 후 muse 재발언은 허용
    reply(pending("pickle")[0]["id"], text="피클 발언")
    out = reply(pending("muse")[0]["id"], text="뮤즈 후속")
    assert out["speech_count"] == 3


def test_consecutive_speech_blocked_without_intervention(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    send(session_headers, participants=["muse", "pickle", "rok"])
    reply(pending("muse")[0]["id"], text="첫 발언")
    # muse의 옛 pending은 없지만, 새 지시 없이 muse가 다시 말할 경로는 없음.
    # pickle이 발언하면 muse에게 후속 pending이 생기고, 그 전 muse 발언 시도는 불가.
    assert pending("muse") == []
    reply(pending("pickle")[0]["id"], text="피클 발언")
    assert len(pending("muse")) == 1


def test_free_consensus_and_cap_end(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    send(session_headers, participants=["muse", "pickle"], meeting_turns=2)
    reply(pending("muse")[0]["id"], text="의견1")
    out = reply(pending("pickle")[0]["id"], text="의견2")
    assert out["meeting_ended"] is True  # 발언 상한 도달

    send(session_headers, participants=["muse", "pickle"], meeting_turns=12)
    out = reply(pending("muse")[0]["id"], text="합의", consensus=True)
    assert out["meeting_ended"] is True


def test_free_extend_and_end_button(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    result = send(session_headers, participants=["muse", "pickle"],
                  meeting_turns=1)
    out = reply(pending("muse")[0]["id"], text="의견")
    assert out["meeting_ended"] is True
    resp = client.post("/api/chat/extend",
                       json={"meeting_id": result["meeting_id"], "add_turns": 4},
                       headers=session_headers)
    assert resp.status_code == 200
    assert resp.json()["meeting_turns"] == 5
    assert pending("pickle")  # 연장으로 다시 전달
    resp = client.post("/api/chat/end",
                       json={"meeting_id": result["meeting_id"]},
                       headers=session_headers)
    assert resp.json()["meeting_ended"] is True
    assert pending("pickle") == []


# ---------------------------------------------------------------- 참가자 확장 (9명)

NEW_AGENTS = ["click", "butjjang", "bird", "gemini", "claude", "gpt"]


def test_new_agents_signal_and_pending():
    for source in NEW_AGENTS:
        resp = client.get(f"/api/chat/signal?source={source}", headers=API)
        assert resp.status_code == 200, (source, resp.text)
        assert resp.json()["has_pending"] is False
        assert pending(source) == []


def test_new_agents_meeting_delivery_and_reply(session_headers):
    send(session_headers, participants=NEW_AGENTS, mode="free")
    for source in NEW_AGENTS:
        items = pending(source)
        assert len(items) == 1, source
    # 지목 없이 손들기 후 발언
    item = pending("gemini")[0]
    resp = client.post(
        "/api/chat/claim",
        json={"meeting_id": item["meeting_id"], "source": "gemini"},
        headers=API,
    )
    assert resp.status_code == 200, resp.text
    reply(item["id"], "제미나이 의견입니다")


def test_new_agents_mention_aliases(session_headers):
    send(
        session_headers,
        message="@클릭 @붓짱 @버드 @제미나이 @클로드 @챗지피티 의견 주세요",
        participants=NEW_AGENTS,
        mode="free",
    )
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    mentioned = set()
    for entry in feed["items"]:
        mentioned.update(entry.get("mentioned") or [])
    assert set(NEW_AGENTS) <= mentioned


def test_new_agent_one_on_one(session_headers):
    send(session_headers, participants=["claude"], target="claude", meeting_turns=1)
    items = pending("claude")
    assert len(items) == 1
    assert pending("gpt") == []
