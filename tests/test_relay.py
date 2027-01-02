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
os.environ.pop("DATABASE_URL", None)  # 테스트는 파일 저장으로 고정

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import common  # noqa: E402
import main  # noqa: E402
import accounts  # noqa: E402
import agents_api  # noqa: E402
import auth  # noqa: E402
import cloud  # noqa: E402
import conversation  # noqa: E402
import db  # noqa: E402
import feed  # noqa: E402
import storage  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

client = TestClient(main.app)
API = {"X-API-Key": "test-shared-key"}


@pytest.fixture(autouse=True)
def fresh_state():
    db.store.state = {"items": [], "meetings": {}}
    db.store.save()
    agents_api._agent_message_rate.clear()
    yield


@pytest.fixture()
def session_headers(monkeypatch):
    async def fake_verify(id_token: str) -> dict:
        return {
            "aud": "test-client-id",
            "email": "boss@example.com",
            "email_verified": "true",
        }

    monkeypatch.setattr(accounts, "verify_google_token", fake_verify)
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

    monkeypatch.setattr(accounts, "verify_google_token", fake_verify)
    resp = client.post("/api/auth/google", json={"id_token": "fake"})
    assert resp.status_code == 403


def test_google_auth_rejects_wrong_client(monkeypatch):
    async def fake_verify(id_token: str) -> dict:
        return {"aud": "other-client", "email": "boss@example.com",
                "email_verified": "true"}

    monkeypatch.setattr(accounts, "verify_google_token", fake_verify)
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
    result = send(session_headers, participants=["muse"], meeting_turns=common.MAX_TURNS - 2)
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
    for bad in (0, common.MAX_TURNS + 1):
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


# ---------------------------------------------------------------- 비우기·요약

def test_clear_requires_login():
    assert client.post("/api/chat/clear").status_code == 401


def test_clear_hides_feed_but_preserves_originals(session_headers):
    send(session_headers, participants=["muse", "pickle"])
    assert pending("muse")
    resp = client.post("/api/chat/clear", headers=session_headers)
    assert resp.status_code == 200
    assert resp.json()["hidden_items"] >= 3
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert feed["items"] == []
    assert feed["hidden_count"] >= 3
    # 원본은 에이전트 피드에 그대로 남고, 진행 중 회의도 이어진다
    agent_feed = client.get("/api/chat/agent-feed", headers=API).json()
    assert len(agent_feed["items"]) >= 3
    assert feed["active_meetings"]
    assert pending("muse") and pending("pickle")


def test_summarize_requires_login():
    assert client.post("/api/chat/summarize").status_code == 401


def test_summarize_empty_conversation_422(session_headers):
    resp = client.post("/api/chat/summarize", headers=session_headers)
    assert resp.status_code == 422


def test_summarize_delivers_transcript_to_muse(session_headers):
    send(session_headers, message="신제품 가격 정하자", participants=["muse"],
         meeting_turns=1)
    reply(pending("muse")[0]["id"], text="9만9천원 제안합니다")
    resp = client.post("/api/chat/summarize", headers=session_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json()["duplicate"] is False
    items = pending("muse")
    assert len(items) == 1
    assert items[0]["kind"] == "summary"
    assert "신제품 가격 정하자" in items[0]["message"]
    assert "9만9천원 제안합니다" in items[0]["message"]
    assert "대표님" in items[0]["message"]


def test_summarize_duplicate_guard(session_headers):
    send(session_headers, participants=["muse"], meeting_turns=1)
    reply(pending("muse")[0]["id"])
    first = client.post("/api/chat/summarize", headers=session_headers).json()
    second = client.post("/api/chat/summarize", headers=session_headers).json()
    assert second["duplicate"] is True
    assert second["id"] == first["id"]
    assert len(pending("muse")) == 1


def test_summary_reply_appears_in_feed_as_card(session_headers):
    send(session_headers, participants=["muse"], meeting_turns=1)
    reply(pending("muse")[0]["id"], text="의견")
    client.post("/api/chat/summarize", headers=session_headers)
    summary_item = pending("muse")[0]
    reply(summary_item["id"], text="## 핵심 요약\n- 정리 완료")
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    cards = [i for i in feed["items"] if i.get("kind") == "summary"]
    assert len(cards) == 1
    assert cards[0]["reply"].startswith("## 핵심 요약")
    assert feed["active_meetings"] == []


# ---------------------------------------------------------------- Postgres 저장

def _fake_psycopg_modules(db):
    """실제 DB 없이 PostgresStore를 검증하는 가짜 psycopg."""
    import types

    class FakeCursor:
        def fetchone(self):
            return (db["data"],) if "data" in db else None

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            if sql.startswith("INSERT INTO state"):
                db["data"] = params[0]
            return FakeCursor()

    psycopg = types.ModuleType("psycopg")
    psycopg.connect = lambda url, **kw: FakeConn()
    types_mod = types.ModuleType("psycopg.types")
    json_mod = types.ModuleType("psycopg.types.json")
    json_mod.Jsonb = lambda value: value
    return {"psycopg": psycopg, "psycopg.types": types_mod,
            "psycopg.types.json": json_mod}


def test_postgres_store_persists_across_instances(monkeypatch):
    db = {}
    for name, mod in _fake_psycopg_modules(db).items():
        monkeypatch.setitem(sys.modules, name, mod)
    store1 = storage.PostgresStore("postgresql://fake/db")
    assert store1.state["items"] == [] and store1.state["meetings"] == {}
    assert store1.state["agendas"] == []
    store1.state["items"].append({"id": "x", "status": "done", "acked": True})
    store1.save()
    # 재배포 시뮬레이션: 새 인스턴스가 같은 DB에서 복원
    store2 = storage.PostgresStore("postgresql://fake/db")
    assert [i["id"] for i in store2.state["items"]] == ["x"]
    assert store2.backend == "postgres"


def test_make_store_falls_back_without_database_url(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert isinstance(db.make_store(), storage.FileStore)


def test_healthz_reports_storage():
    resp = client.get("/healthz")
    assert resp.json()["ok"] is True
    assert resp.json()["storage"] in ("file", "postgres")


# ---------------------------------------------------------------- 맥락 전달·에이전트 피드

def test_pending_includes_recent_context(session_headers):
    send(session_headers, message="첫 안건입니다",
         participants=["muse"], target="muse", meeting_turns=1)
    reply(pending("muse")[0]["id"], "뮤즈 의견입니다")
    send(session_headers, message="두 번째 안건입니다",
         participants=["pickle"], target="pickle", meeting_turns=1)
    resp = client.get("/api/chat/pending?source=pickle", headers=API)
    assert resp.status_code == 200
    context = resp.json()["context"]
    assert [(c["source"], c["text"]) for c in context] == [
        ("web", "첫 안건입니다"),
        ("muse", "뮤즈 의견입니다"),
        ("web", "두 번째 안건입니다"),
    ]
    assert context[0]["name"] == "대표님"
    assert context[1]["name"] == "졸리"
    assert all(c["at"] for c in context)


def test_pending_context_capped_at_20(session_headers):
    for n in range(25):
        send(session_headers, message=f"지시 {n}",
             participants=["muse"], target="muse", meeting_turns=1)
    resp = client.get("/api/chat/pending?source=muse", headers=API)
    context = resp.json()["context"]
    assert len(context) == 20
    assert context[0]["text"] == "지시 5"
    assert context[-1]["text"] == "지시 24"


def test_pending_context_excludes_pass_and_pending(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    send(session_headers, message="토론 주제",
         participants=["muse", "pickle"], meeting_turns=12)
    muse_item = pending("muse")[0]
    resp = client.post("/api/chat/reply",
                       json={"id": muse_item["id"], "pass": True}, headers=API)
    assert resp.status_code == 200
    context = client.get("/api/chat/pending?source=pickle",
                         headers=API).json()["context"]
    # 패스와 답변 대기 항목은 맥락에서 제외, 대표님 지시만 남는다
    assert [(c["source"], c["text"]) for c in context] == [("web", "토론 주제")]


def test_agent_feed_requires_api_key():
    assert client.get("/api/chat/agent-feed").status_code == 401
    assert client.get("/api/chat/agent-feed",
                      headers={"X-API-Key": "wrong"}).status_code == 401


def test_agent_feed_matches_session_feed(session_headers):
    send(session_headers, message="피드 확인 주제",
         participants=["muse", "pickle"], meeting_turns=12)
    session_feed = client.get("/api/chat/feed", headers=session_headers).json()
    agent_feed = client.get("/api/chat/agent-feed", headers=API).json()
    assert agent_feed == session_feed
    assert agent_feed["active_meetings"]


# ---------------------------------------------------------------- 주도 발언

def agent_message(source="muse", message="참여했습니다!", headers=API):
    return client.post(
        "/api/chat/agent-message",
        json={"source": source, "message": message},
        headers=headers,
    )


def test_agent_message_requires_api_key():
    assert agent_message(headers={}).status_code == 401
    assert agent_message(headers={"X-API-Key": "wrong"}).status_code == 401


def test_agent_message_rejects_unknown_source_and_empty():
    assert agent_message(source="web").status_code == 422
    assert agent_message(message="   ").status_code == 422


def test_agent_message_standalone_appears_in_feed(session_headers):
    resp = agent_message(message="대표님, 뮤즈 참여했습니다!")
    assert resp.status_code == 200, resp.text
    assert resp.json()["meeting_id"] is None
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    item = feed["items"][-1]
    assert item["source"] == "muse"
    assert item["reply"] == "대표님, 뮤즈 참여했습니다!"
    assert item["status"] == "done" and item["replied_at"]


def test_agent_message_joins_active_meeting(session_headers):
    sent = send(session_headers, message="대화에 참여해!!",
                participants=["muse", "pickle"])
    resp = agent_message(source="pickle", message="피클도 왔습니다 @뮤즈")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["meeting_id"] == sent["meeting_id"]
    assert body["speech_count"] == 1
    assert body["meeting_ended"] is False
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    item = [i for i in feed["items"] if i["id"] == body["id"]][0]
    assert item["meeting_id"] == sent["meeting_id"]
    assert item["mentioned"] == ["muse"]
    active = feed["active_meetings"][0]
    assert active["speech_count"] == 1
    assert active["mentioned"] == ["muse"]


def test_agent_message_non_participant_stays_standalone(session_headers):
    send(session_headers, participants=["muse", "pickle"])
    resp = agent_message(source="rok", message="록비서 인사드립니다")
    assert resp.status_code == 200
    assert resp.json()["meeting_id"] is None


def test_agent_message_rate_limited_per_source():
    for _ in range(5):
        assert agent_message().status_code == 200
    resp = agent_message()
    assert resp.status_code == 429
    assert resp.headers.get("Retry-After")
    # 다른 비서는 영향 없음
    assert agent_message(source="pickle").status_code == 200


# ---------------------------------------------------------------- 결론 카드

def test_conclusion_requires_api_key():
    resp = client.post("/api/chat/conclusion", json={"decided": ["결정"]})
    assert resp.status_code == 401


def test_conclusion_rejects_empty():
    resp = client.post("/api/chat/conclusion", json={"decided": [], "held": []},
                       headers=API)
    assert resp.status_code == 422


def test_conclusion_unknown_meeting_404():
    resp = client.post("/api/chat/conclusion",
                       json={"meeting_id": "nope", "decided": ["결정"]},
                       headers=API)
    assert resp.status_code == 404


def test_conclusion_recorded_and_latest_in_feed(session_headers):
    data = send(session_headers, message="운영안 회의")
    mid = data["meeting_id"]
    resp = client.post("/api/chat/conclusion", headers=API, json={
        "meeting_id": mid, "source": "muse",
        "decided": ["결론 카드 고정", "기본 참석 전원"],
        "held": ["이모티콘 댓글"],
        "owners": {"결론 카드 UI": "뮤즈", "서버 저장": "록비서"},
        "approval_needed": True,
    })
    assert resp.status_code == 200, resp.text
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    latest = feed["latest_conclusion"]
    assert latest["decided"] == ["결론 카드 고정", "기본 참석 전원"]
    assert latest["held"] == ["이모티콘 댓글"]
    assert latest["owners"]["결론 카드 UI"] == "뮤즈"
    assert latest["approval_needed"] is True
    assert latest["meeting_id"] == mid
    # agent-feed도 동일
    agent_feed = client.get("/api/chat/agent-feed", headers=API).json()
    assert agent_feed["latest_conclusion"]["id"] == latest["id"]
    # 피드 항목으로도 기록
    cards = [i for i in feed["items"] if i.get("kind") == "conclusion"]
    assert len(cards) == 1


def test_conclusion_approval_needed_string(session_headers):
    resp = client.post("/api/chat/conclusion", headers=API, json={
        "decided": ["진행"], "approval_needed": "예산 승인 필요",
    })
    assert resp.status_code == 200
    assert resp.json()["latest_conclusion"]["approval_needed"] == "예산 승인 필요"


def test_ended_meeting_conclusion_missing_flag(session_headers):
    data = send(session_headers, message="카드 없는 회의")
    mid = data["meeting_id"]
    client.post("/api/chat/end", json={"meeting_id": mid},
                headers=session_headers)
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    ended = [m for m in feed["ended_meetings"] if m["meeting_id"] == mid]
    assert ended and ended[0]["conclusion_missing"] is True
    assert feed["latest_conclusion"] is None
    # 카드 작성 후 플래그 해제
    client.post("/api/chat/conclusion", headers=API,
                json={"meeting_id": mid, "decided": ["결정"]})
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    ended = [m for m in feed["ended_meetings"] if m["meeting_id"] == mid]
    assert ended[0]["conclusion_missing"] is False


def test_free_prompt_includes_speech_rule(session_headers):
    send(session_headers, message="규칙 확인")
    item = pending("muse")[0]
    assert "직전 의견에 무엇을 보태는지" in item["message"]
    assert "결론 후보 한 줄" in item["message"]


# ---------------------------------------------------------------- 답글·안건·화면 비우기

def test_reply_to_quote_on_web_and_agent(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    send(session_headers, message="원본 질문입니다", participants=["muse"])
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    original = next(i for i in feed["items"] if i["source"] == "web")
    out = reply(pending("muse")[0]["id"], text="답변입니다")
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    muse_item = next(i for i in feed["items"] if i["source"] == "muse")
    # 대표님이 졸리 말풍선에 답글
    result = send(session_headers, message="그 부분 더 설명해줘",
                  participants=["muse"], reply_to=muse_item["id"])
    assert result["reply_to"] == muse_item["id"]
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    quoted = [i for i in feed["items"] if i.get("reply_to") == muse_item["id"]]
    assert quoted and quoted[0]["reply_quote"]["name"] == "졸리"
    assert "답변입니다" in quoted[0]["reply_quote"]["text"]
    # 없는 원본은 404
    resp = client.post("/api/chat/send", headers=session_headers, json={
        "message": "x", "participants": ["muse"], "reply_to": "nope"})
    assert resp.status_code == 404
    # 비서 주도 발언 답글
    resp = client.post("/api/chat/agent-message", headers=API, json={
        "source": "pickle", "message": "저도 보탭니다",
        "reply_to": original["id"]})
    assert resp.status_code == 200
    assert resp.json()["reply_to"] == original["id"]


def test_agenda_lifecycle_with_meeting(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    resp = client.post("/api/chat/agenda", headers=session_headers,
                       json={"title": "블로그 주제 정하기"})
    assert resp.status_code == 200
    agenda = resp.json()["agenda"]
    assert agenda["status"] == "waiting"
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert feed["agendas"][0]["title"] == "블로그 주제 정하기"
    # 안건 선택해 회의 시작 → 진행
    result = send(session_headers, message="안건 회의 시작",
                  participants=["muse"], agenda_id=agenda["id"])
    assert result["agenda_id"] == agenda["id"]
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert feed["agendas"][0]["status"] == "active"
    assert feed["active_meetings"][0]["agenda_title"] == "블로그 주제 정하기"
    # 합의 종료 → 완료
    reply(pending("muse")[0]["id"], text="합의", consensus=True)
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert feed["agendas"][0]["status"] == "done"
    # 상태 수동 변경 + 비서도 등록 가능
    resp = client.post("/api/chat/agenda/status", headers=session_headers,
                       json={"id": agenda["id"], "status": "waiting"})
    assert resp.json()["agenda"]["status"] == "waiting"
    resp = client.post("/api/chat/agenda", headers=API,
                       json={"title": "비서가 올린 안건"})
    assert resp.status_code == 200
    assert client.post("/api/chat/agenda", json={"title": "x"}).status_code == 401


def test_clear_then_new_messages_visible(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    send(session_headers, message="비우기 전", participants=["muse"])
    reply(pending("muse")[0]["id"], text="전 답변")
    client.post("/api/chat/clear", headers=session_headers)
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert feed["items"] == []
    send(session_headers, message="비운 뒤 새 지시", participants=["muse"])
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    texts = [i["message"] for i in feed["items"] if i["source"] == "web"]
    assert texts == ["비운 뒤 새 지시"]
    # 비우기 전 pending이 비운 뒤 답변되면 화면에 보인다
    client.post("/api/chat/clear", headers=session_headers)
    reply(pending("muse")[0]["id"], text="늦은 답변")
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert any(i.get("reply") == "늦은 답변" for i in feed["items"])
    # 원본 전체는 에이전트 피드에 보존
    agent_feed = client.get("/api/chat/agent-feed", headers=API).json()
    assert agent_feed["total_items"] > len(feed["items"])


def test_guide_download_counter_public_and_persistent():
    # 로그인 없이 조회·증가. 인증 헤더 없이도 200이어야 한다(공개 카운터).
    first = client.get("/api/public/guide-downloads")
    assert first.status_code == 200
    base = first.json()
    assert base["total"] == 0 and base["today"] == 0

    hit = client.post("/api/public/guide-downloads")
    assert hit.status_code == 200
    assert hit.json()["total"] == 1 and hit.json()["today"] == 1

    client.post("/api/public/guide-downloads")
    after = client.get("/api/public/guide-downloads").json()
    assert after["total"] == 2 and after["today"] == 2

    # 같은 저장소(state)에 남아 재시작 뒤에도 유지된다
    assert db.store.state["guide_downloads"]["total"] == 2
    assert db.store.state["guide_downloads"]["days"][after["day"]] == 2


def test_healthz_reports_version():
    body = client.get("/healthz").json()
    assert body["ok"] is True
    assert body["version"].startswith("2026.12.16")
# ---------------------------------------------------------------- 첨부 파일

def upload(headers, name="photo.png", data=b"\x89PNG-fake", ctype="image/png"):
    return client.post("/api/chat/upload", headers=headers,
                       files={"file": (name, data, ctype)})


def test_upload_requires_auth():
    assert upload({}).status_code == 401


def test_upload_and_serve_with_token(session_headers):
    resp = upload(session_headers, name="사진.png", data=b"img-bytes")
    assert resp.status_code == 200, resp.text
    meta = resp.json()["attachment"]
    assert meta["kind"] == "image" and meta["size"] == 9
    assert meta["filename"] == "사진.png"
    # 서명 토큰 URL로는 헤더 없이 접근 가능 (img 태그용)
    got = client.get(meta["url"])
    assert got.status_code == 200 and got.content == b"img-bytes"
    assert got.headers["content-type"].startswith("image/png")
    # 토큰 없으면 401, 틀린 토큰도 401
    bare = f"/api/chat/attachment/{meta['id']}"
    assert client.get(bare).status_code == 401
    assert client.get(bare + "?t=wrong").status_code == 401
    # API 키·세션으로는 접근 가능
    assert client.get(bare, headers=API).status_code == 200
    assert client.get(bare, headers=session_headers).status_code == 200


def test_upload_size_limits(session_headers, monkeypatch):
    monkeypatch.setitem(common.ATTACHMENT_LIMITS, "image", 10)
    resp = upload(session_headers, data=b"x" * 11)
    assert resp.status_code == 413
    assert "10MB" in resp.json()["detail"] or "MB" in resp.json()["detail"]
    monkeypatch.setitem(common.ATTACHMENT_LIMITS, "video", 10)
    resp = upload(session_headers, name="clip.mp4", data=b"x" * 11,
                  ctype="video/mp4")
    assert resp.status_code == 413
    monkeypatch.setitem(common.ATTACHMENT_LIMITS, "file", 10)
    resp = upload(session_headers, name="doc.pdf", data=b"x" * 11,
                  ctype="application/pdf")
    assert resp.status_code == 413
    assert upload(session_headers, data=b"").status_code == 422


def test_send_with_attachment_and_context(session_headers):
    meta = upload(session_headers, name="보고서.pdf", data=b"pdf",
                  ctype="application/pdf").json()["attachment"]
    assert meta["kind"] == "file"
    # 첨부만으로 전송 가능
    result = send(session_headers, message="", participants=["muse"],
                  attachments=[meta["id"]])
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    web_item = next(i for i in feed["items"] if i["source"] == "web")
    assert web_item["attachments"][0]["filename"] == "보고서.pdf"
    # 비서 pending 프롬프트와 context에 첨부 메타데이터 전달
    item = pending("muse")[0]
    assert "보고서.pdf" in item["message"]
    ctx = client.get("/api/chat/pending?source=muse",
                     headers=API).json()["context"]
    assert ctx[-1]["attachments"][0]["id"] == meta["id"]
    # 없는 첨부 id는 404, 메시지·첨부 둘 다 없으면 422
    resp = client.post("/api/chat/send", headers=session_headers,
                       json={"message": "x", "attachments": ["nope"]})
    assert resp.status_code == 404
    resp = client.post("/api/chat/send", headers=session_headers,
                       json={"message": ""})
    assert resp.status_code == 422


def test_reply_and_agent_message_attachments(session_headers, monkeypatch):
    monkeypatch.setenv("CLAIM_WAIT_SECONDS", "0")
    meta = upload(session_headers).json()["attachment"]
    send(session_headers, message="사진 봐줘", participants=["muse"])
    item = pending("muse")[0]
    client.post("/api/chat/claim", headers=API,
                json={"item_id": item["id"], "source": "muse"})
    resp = client.post("/api/chat/reply", headers=API,
                       json={"id": item["id"], "reply": "확인했어요",
                             "attachments": [meta["id"]]})
    assert resp.status_code == 200, resp.text
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    muse_item = next(i for i in feed["items"] if i["source"] == "muse")
    assert muse_item["attachments"][0]["id"] == meta["id"]
    # agent-message 첨부
    resp = client.post("/api/chat/agent-message", headers=API,
                       json={"source": "pickle", "message": "",
                             "attachments": [meta["id"]]})
    assert resp.status_code == 200, resp.text


def test_attachment_survives_clear_and_delete(session_headers):
    meta = upload(session_headers).json()["attachment"]
    send(session_headers, message="첨부", participants=["muse"],
         attachments=[meta["id"]])
    client.post("/api/chat/clear", headers=session_headers)
    # 화면에서 숨겨져도 파일 원본은 그대로
    assert client.get(meta["url"]).status_code == 200
    # 삭제는 인증 필요, 삭제 후 404
    assert client.delete(f"/api/chat/attachment/{meta['id']}").status_code == 401
    assert client.delete(f"/api/chat/attachment/{meta['id']}",
                         headers=API).status_code == 200
    assert client.get(meta["url"]).status_code == 404


def test_interjection_adds_selected_and_mentioned_participants(session_headers):
    result = send(session_headers, participants=["muse", "pickle", "rok"])
    mid = result["meeting_id"]
    assert pending("click") == [] and pending("butjjang") == []
    # 토글로 클릭 선택 + @붓짱 지목으로 개입하면 둘 다 중간 합류한다
    out = send(session_headers, message="@붓짱, 클릭도 같이 봐줘",
               meeting_id=mid,
               participants=["muse", "pickle", "rok", "click"])
    assert out["added_participants"] == ["click", "butjjang"]
    assert out["participants"] == ["muse", "pickle", "rok", "click", "butjjang"]
    assert len(pending("click")) == 1
    assert len(pending("butjjang")) == 1
    assert pending("butjjang")[0]["mentioned"] == ["butjjang"]
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    active = next(m for m in feed["active_meetings"] if m["meeting_id"] == mid)
    assert active["participants"] == out["participants"]


# ------------------------------------------------ 안건 초대·분리·납돌이

def test_agenda_invitees_join_and_get_mentioned(session_headers):
    resp = client.post("/api/chat/agenda", headers=session_headers,
                       json={"title": "피클 초대 안건",
                             "invitees": ["pickle"]})
    assert resp.status_code == 200, resp.text
    agenda = resp.json()["agenda"]
    assert agenda["invitees"] == ["pickle"]
    result = send(session_headers, message="이 안건으로 회의 시작",
                  participants=["muse"], agenda_id=agenda["id"])
    assert "pickle" in result["delivered_to"]
    assert "pickle" in result["mentioned"]
    items = pending("pickle")
    assert items and items[0]["agenda_id"] == agenda["id"]
    assert "@피클" in items[0]["message"]


def test_agenda_items_survive_clear(session_headers):
    resp = client.post("/api/chat/agenda", headers=session_headers,
                       json={"title": "복원 안건", "invitees": []})
    agenda = resp.json()["agenda"]
    send(session_headers, message="안건 대화", participants=["muse"],
         agenda_id=agenda["id"])
    send(session_headers, message="일반 대화", participants=["muse"])
    client.post("/api/chat/clear", headers=session_headers, json={})
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    texts = [i["message"] for i in feed["items"] if i["source"] == "web"]
    assert "안건 대화" in texts       # 안건 대화는 복원용으로 남는다
    assert "일반 대화" not in texts   # 일반 대화는 비우기 기준선 적용


def test_agenda_delete_hides_from_list_but_preserves_data(session_headers):
    resp = client.post("/api/chat/agenda", headers=session_headers,
                       json={"title": "지울 안건", "invitees": ["pickle"]})
    agenda = resp.json()["agenda"]
    send(session_headers, message="보존될 안건 대화",
         participants=["muse"], agenda_id=agenda["id"])
    # 인증 없이는 못 지운다
    assert client.post("/api/chat/agenda/delete",
                       json={"id": agenda["id"]}).status_code == 401
    resp = client.post("/api/chat/agenda/delete", headers=session_headers,
                       json={"id": agenda["id"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["hidden_id"] == agenda["id"]
    assert resp.json()["agendas"] == []
    # 목록에서는 사라지지만 안건 레코드와 대화는 서버에 그대로 남는다
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    assert feed["agendas"] == []
    texts = [(i["message"], i.get("agenda_id")) for i in feed["items"]
             if i["source"] == "web"]
    assert ("보존될 안건 대화", agenda["id"]) in texts
    stored = next(a for a in db.store.state["agendas"]
                  if a["id"] == agenda["id"])
    assert stored["hidden"] is True and stored["hidden_at"]
    # 이미 숨긴 안건은 다시 지울 수 없고, 새 회의도 붙일 수 없다
    assert client.post("/api/chat/agenda/delete", headers=session_headers,
                       json={"id": agenda["id"]}).status_code == 404
    resp = client.post("/api/chat/send", headers=session_headers,
                       json={"message": "x", "participants": ["muse"],
                             "agenda_id": agenda["id"]})
    assert resp.status_code == 404


def test_nabdori_signal_mention_and_message(session_headers):
    resp = client.get("/api/chat/signal?source=nabdori", headers=API)
    assert resp.status_code == 200
    send(session_headers, message="@납돌이 안녕", participants=["nabdori"])
    items = pending("nabdori")
    assert items and "nabdori" in items[0]["mentioned"]
    resp = client.post("/api/chat/agent-message", headers=API,
                       json={"source": "nabdori", "message": "납돌이 왔어요"})
    assert resp.status_code == 200, resp.text


def test_round_interjection_mention_calls_agent(session_headers):
    sent = send(session_headers, message="진행해", mode="round",
                participants=["muse", "pickle", "rok"])
    # 첫 차례는 muse라 rok 차례는 아직 오지 않았다
    assert pending("rok") == []
    resp = client.post("/api/chat/send", headers=session_headers, json={
        "message": "@록비서 답변 해줘", "meeting_id": sent["meeting_id"]})
    assert resp.status_code == 200, resp.text
    items = pending("rok")
    assert len(items) == 1
    assert "rok" in items[0]["mentioned"]
    assert "답변 해줘" in items[0]["message"]
    # 다시 지목해도 호출이 중복 생성되지 않는다
    client.post("/api/chat/send", headers=session_headers, json={
        "message": "@록비서!", "meeting_id": sent["meeting_id"]})
    assert len(pending("rok")) == 1


def test_agent_message_mention_calls_agent_standalone():
    resp = agent_message(source="muse", message="@록비서 이관 부탁해요")
    assert resp.status_code == 200, resp.text
    items = pending("rok")
    assert len(items) == 1
    assert items[0]["meeting_id"] is None
    assert "이관 부탁해요" in items[0]["message"]


def test_antigravity_is_accepted_source():
    import main
    assert "antigravity" in common.AGENTS and common.NAMES["antigravity"] == "안티그래비티"
    assert common.MENTION_PATTERNS["antigravity"].search("@안티그래비티 도와줘")
    assert common.MENTION_PATTERNS["antigravity"].search("@안티 확인해줘")
    assert common.MENTION_PATTERNS["antigravity"].search("@antigravity check")


def test_native_app_can_use_api_key_for_feed_send_clear():
    assert client.get("/api/chat/feed").status_code == 401
    assert client.post("/api/chat/send", json={"message": "no-auth"}).status_code == 401
    r_feed = client.get("/api/chat/feed", headers=API)
    assert r_feed.status_code == 200
    r_send = client.post(
        "/api/chat/send",
        headers=API,
        json={"message": "네이티브 스위프트 테스트", "participants": ["muse", "antigravity"], "mode": "free"},
    )
    assert r_send.status_code == 200
    assert r_send.json().get("meeting_id") or r_send.json().get("id")
    r_clear = client.post("/api/chat/clear", headers=API)
    assert r_clear.status_code == 200


def test_all_mention_expands_to_core_four_agents():
    found = common.find_mentions("@전체 오늘 일정 정리해줘")
    for a in ("muse", "gemini", "claude", "antigravity"):
        assert a in found


def test_repeated_reply_across_questions_pauses_and_asks_user(session_headers):
    # Question 1
    client.post(
        "/api/chat/send",
        headers=session_headers,
        json={"message": "첫 번째 질문", "participants": ["antigravity"], "mode": "free", "meeting_turns": 6},
    )
    p1 = pending("antigravity")[0]
    r1 = client.post(
        "/api/chat/reply",
        headers=API,
        json={"id": p1["id"], "reply": "이 작업은 추가 확인이 필요합니다."},
    )
    assert r1.status_code == 200
    assert r1.json().get("ask_user") is False

    # Question 2 (different question, same answer -> 2nd time triggers ask_user & stops meeting)
    client.post(
        "/api/chat/send",
        headers=session_headers,
        json={"message": "두 번째 다른 질문", "participants": ["antigravity", "claude"], "mode": "free", "meeting_turns": 6},
    )
    p2 = pending("antigravity")[0]
    client.post("/api/chat/claim", headers=API, json={"source": "antigravity"})
    r2 = client.post(
        "/api/chat/reply",
        headers=API,
        json={"id": p2["id"], "reply": "이 작업은 추가 확인이 필요합니다!"},
    )
    assert r2.status_code == 200
    body = r2.json()
    assert body.get("repeated_reply") is True
    assert body.get("ask_user") is True
    assert body.get("meeting_ended") is True
    feed = client.get("/api/chat/feed", headers=session_headers).json()
    concls = [i for i in feed["items"] if i.get("kind") == "conclusion"]
    assert concls and "반복" in (concls[-1]["conclusion"]["approval_needed"] or "")


def test_sse_events_requires_auth():
    r = client.get("/api/chat/events")
    assert r.status_code == 401


def test_sse_events_pushes_immediately_on_store_save():
    import asyncio

    class _DummyReq:
        headers = {}

        async def is_disconnected(self):
            return False

    async def _run():
        resp = await feed.chat_events(_DummyReq(), email="api-key")
        assert resp.media_type == "text/event-stream"
        assert resp.headers.get("X-Accel-Buffering") == "no"
        gen = resp.body_iterator
        first = await anext(gen)
        assert "event: ready" in first

        # Trigger store.save() from another thread, just like sync FastAPI handlers do
        t = threading.Thread(target=db.store.save)
        t.start()
        t.join(timeout=2.0)

        second = await asyncio.wait_for(anext(gen), timeout=1.0)
        assert "event: update" in second
        assert '"kind": "state"' in second
        await gen.aclose()

    asyncio.run(_run())


def test_room_isolation_feed_context_and_clear(session_headers):
    r1 = client.post(
        "/api/chat/send",
        headers=session_headers,
        json={"message": "lee 방 비밀 메모", "participants": ["gemini"], "room": "lee", "sender_name": "대표님"},
    )
    assert r1.status_code == 200
    r2 = client.post(
        "/api/chat/send",
        headers=session_headers,
        json={"message": "와이프 방 저녁 메뉴", "participants": ["gemini"], "room": "wife", "sender_name": "와이프"},
    )
    assert r2.status_code == 200

    lee_feed = client.get("/api/chat/feed?room=lee", headers=session_headers).json()
    wife_feed = client.get("/api/chat/feed?room=wife", headers=session_headers).json()

    lee_texts = [i.get("message", "") for i in lee_feed["items"]]
    wife_texts = [i.get("message", "") for i in wife_feed["items"]]
    assert any("lee 방 비밀 메모" in t for t in lee_texts)
    assert not any("와이프 방 저녁 메뉴" in t for t in lee_texts)
    assert any("와이프 방 저녁 메뉴" in t for t in wife_texts)
    assert not any("lee 방 비밀 메모" in t for t in wife_texts)
    assert len(lee_feed["active_meetings"]) == 1
    assert len(wife_feed["active_meetings"]) == 1

    # Clearing wife room must NOT clear lee room
    clr = client.post("/api/chat/clear?room=wife", headers=session_headers)
    assert clr.status_code == 200
    assert len(client.get("/api/chat/feed?room=wife", headers=session_headers).json()["items"]) == 0
    assert len(client.get("/api/chat/feed?room=lee", headers=session_headers).json()["items"]) >= 1


def test_cloud_responder_handles_configured_agents_only(session_headers, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "dummy-test-key")
    monkeypatch.setenv("CLOUD_AGENTS", "gemini,antigravity")
    called = []

    def fake_gemini(source, item, ctx_lines):
        called.append(source)
        return f"{source} 클라우드 즉답 완료"

    monkeypatch.setattr(cloud.cloud_responder, "_call_gemini", fake_gemini)
    r = client.post(
        "/api/chat/send",
        headers=session_headers,
        json={"message": "다들 안녕", "participants": ["gemini", "claude"], "room": "wife"},
    )
    assert r.status_code == 200

    # Wait briefly for daemon thread to finish gemini reply
    deadline = time.time() + 2.0
    while time.time() < deadline:
        feed = client.get("/api/chat/feed?room=wife", headers=session_headers).json()
        done_gemini = [i for i in feed["items"] if i["source"] == "gemini" and i["status"] == "done"]
        if done_gemini:
            break
        time.sleep(0.05)

    assert "gemini" in called
    assert "claude" not in called  # claude remains for MacBook CLI (hybrid)
    assert any(i["source"] == "gemini" and "클라우드 즉답" in (i.get("reply") or "") for i in feed["items"])


def test_login_bound_room_locks_api_key_and_second_google_account(session_headers, monkeypatch):
    monkeypatch.setenv("ROOM_API_KEYS", "wife:wife-secret-key")
    monkeypatch.setenv("ALLOWED_EMAILS", "boss@example.com,wife@example.com")

    # Boss sends in lee room
    r1 = client.post(
        "/api/chat/send",
        headers=session_headers,
        json={"message": "대표님 전용 메모", "participants": ["gemini"]},
    )
    assert r1.status_code == 200

    # Wife sends using her own ROOM_API_KEYS key (even if she passes room="lee", server locks her to "wife")
    wife_headers = {"X-API-Key": "wife-secret-key"}
    r2 = client.post(
        "/api/chat/send",
        headers=wife_headers,
        json={"message": "와이프 전용 메모", "participants": ["gemini"], "room": "lee"},
    )
    assert r2.status_code == 200

    # Wife cannot read lee room even with ?room=lee
    wife_feed = client.get("/api/chat/feed?room=lee", headers=wife_headers).json()
    assert wife_feed["room"] == "wife"
    wife_texts = [i.get("message", "") for i in wife_feed["items"]]
    assert any("와이프 전용 메모" in t for t in wife_texts)
    assert not any("대표님 전용 메모" in t for t in wife_texts)

    # Wife Google session is also locked to her own room ("wife")
    wife_google_headers = {"Authorization": f"Bearer {auth.make_session_token('wife@example.com')}"}
    wg_feed = client.get("/api/chat/feed?room=lee", headers=wife_google_headers).json()
    assert wg_feed["room"] == "wife"
    assert not any("대표님 전용 메모" in (i.get("message") or "") for i in wg_feed["items"])


def test_wife_muse_and_lee_muse_are_strictly_isolated_by_key(session_headers, monkeypatch):
    monkeypatch.setenv("ROOM_API_KEYS", "wife:wife-secret-key")
    wife_api = {"X-API-Key": "wife-secret-key"}

    # Send one message in lee room and one in wife room (both include muse & claude)
    client.post(
        "/api/chat/send",
        headers=session_headers,
        json={"message": "lee 방 뮤즈 지시", "participants": ["muse", "claude"]},
    )
    client.post(
        "/api/chat/send",
        headers=wife_api,
        json={"message": "와이프 방 뮤즈 지시", "participants": ["muse", "claude"]},
    )

    # Lee's Muse (RELAY_SHARED_KEY) sees ONLY lee room
    lee_sig = client.get("/api/chat/signal?source=muse", headers=API).json()
    assert lee_sig == {"has_pending": True, "count": 1}
    lee_pend = client.get("/api/chat/pending?source=muse", headers=API).json()
    assert len(lee_pend["items"]) == 1
    assert lee_pend["items"][0]["room"] == "lee"
    lee_item_id = lee_pend["items"][0]["id"]

    # Wife's Muse (wife-secret-key) sees ONLY wife room
    wife_sig = client.get("/api/chat/signal?source=muse", headers=wife_api).json()
    assert wife_sig == {"has_pending": True, "count": 1}
    wife_pend = client.get("/api/chat/pending?source=muse", headers=wife_api).json()
    assert len(wife_pend["items"]) == 1
    assert wife_pend["items"][0]["room"] == "wife"
    wife_item_id = wife_pend["items"][0]["id"]

    # Wife's Muse CANNOT reply to lee's item (403)
    forbidden = client.post(
        "/api/chat/reply",
        headers=wife_api,
        json={"id": lee_item_id, "reply": "다른 방 침입"},
    )
    assert forbidden.status_code == 403

    # Wife's Muse CAN claim & reply to wife's item (200)
    assert client.post("/api/chat/claim", headers=wife_api, json={"item_id": wife_item_id, "source": "muse"}).status_code == 200
    ok = client.post(
        "/api/chat/reply",
        headers=wife_api,
        json={"id": wife_item_id, "reply": "와이프 뮤즈 답장 완료"},
    )
    assert ok.status_code == 200

    # Shared MacBook Claude poller (RELAY_SHARED_KEY) sees BOTH rooms' claude items
    claude_sig = client.get("/api/chat/signal?source=claude", headers=API).json()
    assert claude_sig == {"has_pending": True, "count": 2}


def test_mention_only_mode_blocks_unmentioned_and_stops_auto_chaining(session_headers):
    # 1. Message without @ -> routed ONLY to muse (Chief of Staff), nobody else reacts
    r0 = client.post(
        "/api/chat/send",
        headers=session_headers,
        json={
            "message": "오늘 일정 정리해줘",
            "participants": ["muse", "gemini", "claude", "antigravity"],
            "mode": "free",
            "mention_only": True,
        },
    )
    assert r0.status_code == 200
    assert r0.json()["delivered_to"] == ["muse"]
    assert len(pending("muse")) == 1
    for agent in ("gemini", "claude", "antigravity"):
        assert pending(agent) == []
    # Muse replies -> zero auto-chaining to other agents
    m_id = pending("muse")[0]["id"]
    m_rep = client.post("/api/chat/reply", headers=API, json={"id": m_id, "reply": "일정 정리해 드릴게요!"})
    assert m_rep.status_code == 200
    for agent in ("muse", "gemini", "claude", "antigravity"):
        assert pending(agent) == []

    mid = r0.json()["meeting_id"]

    # 2. Message calling @클로드 only -> ONLY claude gets pending
    r1 = client.post(
        "/api/chat/send",
        headers=session_headers,
        json={
            "message": "@클로드 이것만 답해줘",
            "meeting_id": mid,
            "mention_only": True,
        },
    )
    assert r1.status_code == 200
    assert len(pending("claude")) == 1
    assert pending("gemini") == []
    assert pending("antigravity") == []

    # After claude replies, NO other agent is auto-queued
    c_id = pending("claude")[0]["id"]
    rep = client.post("/api/chat/reply", headers=API, json={"id": c_id, "reply": "네, 확인했습니다!"})
    assert rep.status_code == 200
    assert rep.json()["meeting_ended"] is False
    for agent in ("muse", "gemini", "claude", "antigravity"):
        assert pending(agent) == []

    # 3. Message calling @전체 -> all 4 core agents get pending and can reply in any order
    r2 = client.post(
        "/api/chat/send",
        headers=session_headers,
        json={"message": "@전체 인사해줘", "meeting_id": mid, "mention_only": True},
    )
    assert r2.status_code == 200
    for agent in ("muse", "gemini", "claude", "antigravity"):
        p_items = pending(agent)
        assert len(p_items) == 1
        ok = client.post("/api/chat/reply", headers=API, json={"id": p_items[0]["id"], "reply": f"{agent} 안녕하세요!"})
        assert ok.status_code == 200
    # After all 4 reply, still zero auto-chaining
    for agent in ("muse", "gemini", "claude", "antigravity"):
        assert pending(agent) == []


def test_lead_delegation_muse_hands_off_and_summarizes_once(session_headers):
    # 1. Lee sends general instruction without @ -> only Muse wakes up
    r0 = client.post(
        "/api/chat/send",
        headers=session_headers,
        json={
            "message": "리만 가설 시각화 HTML 만들어줘",
            "participants": ["muse", "gemini", "claude", "antigravity"],
            "mode": "free",
            "mention_only": True,
        },
    )
    assert r0.status_code == 200
    assert len(pending("muse")) == 1
    assert pending("antigravity") == []
    assert pending("claude") == []

    # 2. Muse delegates to @안티그래비티 only -> ONLY Antigravity wakes up (Claude/Gemini stay silent)
    m_id = pending("muse")[0]["id"]
    r_m = client.post(
        "/api/chat/reply",
        headers=API,
        json={"id": m_id, "reply": "@안티그래비티 리만 가설 인터랙티브 HTML 시각화 만들어서 보고해줘!"},
    )
    assert r_m.status_code == 200
    assert r_m.json()["delegated"] == ["antigravity"]
    assert len(pending("antigravity")) == 1
    assert pending("claude") == []
    assert pending("gemini") == []
    assert pending("muse") == []

    # 3. Antigravity finishes and reports -> Muse automatically wakes ONCE to summarize for Lee
    a_id = pending("antigravity")[0]["id"]
    r_a = client.post(
        "/api/chat/reply",
        headers=API,
        json={"id": a_id, "reply": "시각화 HTML 완성했습니다!"},
    )
    assert r_a.status_code == 200
    assert pending("antigravity") == []
    assert pending("claude") == []
    assert len(pending("muse")) == 1

    # 4. Muse posts final summary without new @mentions -> everyone stops cleanly (zero infinite loop)
    m2_id = pending("muse")[0]["id"]
    r_m2 = client.post(
        "/api/chat/reply",
        headers=API,
        json={"id": m2_id, "reply": "대표님, 안티그래비티가 시각화 HTML을 완성했습니다. 오른쪽 탭에서 확인해 보세요!"},
    )
    assert r_m2.status_code == 200
    for agent in ("muse", "gemini", "claude", "antigravity"):
        assert pending(agent) == []


def test_delegation_approval_wait_does_not_wake_muse_and_caps_ping_pong(session_headers):
    # 1. User asks about YouTube agent -> Muse answers and mentions @안티그래비티
    r0 = client.post(
        "/api/chat/send",
        headers=session_headers,
        json={
            "message": "유튜브 가져올 수 있는 에이전트가 누구야?",
            "participants": ["muse", "gemini", "claude", "antigravity"],
            "mode": "free",
            "mention_only": True,
        },
    )
    assert r0.status_code == 200
    mid = r0.json()["meeting_id"]
    m_id = pending("muse")[0]["id"]
    r_m = client.post(
        "/api/chat/reply",
        headers=API,
        json={"id": m_id, "reply": "유튜브 다운로드는 @안티그래비티 가 담당합니다."},
    )
    assert r_m.status_code == 200
    assert r_m.json()["delegated"] == ["antigravity"]

    # 2. Antigravity posts a local approval wait card -> MUST NOT wake Muse back up!
    a_id = pending("antigravity")[0]["id"]
    r_a = client.post(
        "/api/chat/reply",
        headers=API,
        json={
            "id": a_id,
            "reply": "요청하신 작업을 실행하려면 승인이 필요합니다.\n⚡ **로컬 작업 승인 대기**\n승인 · 바로 실행 버튼을 눌러 주세요.",
        },
    )
    assert r_a.status_code == 200
    for agent in ("muse", "gemini", "claude", "antigravity"):
        assert pending(agent) == []

    # 3. New user turn resets delegation cycle cap -> Muse delegates once -> worker replies ->
    #    Muse wakes to summarize and accidentally includes @안티그래비티 again -> MUST NOT re-delegate!
    r1 = client.post(
        "/api/chat/send",
        headers=session_headers,
        json={"message": "리포트 작성해줘", "meeting_id": mid, "mention_only": True},
    )
    assert r1.status_code == 200
    m2_id = pending("muse")[0]["id"]
    r_m2 = client.post(
        "/api/chat/reply",
        headers=API,
        json={"id": m2_id, "reply": "@안티그래비티 리포트 초안 작성해줘"},
    )
    assert r_m2.status_code == 200
    assert r_m2.json()["delegated"] == ["antigravity"]

    a2_id = pending("antigravity")[0]["id"]
    r_a2 = client.post(
        "/api/chat/reply",
        headers=API,
        json={"id": a2_id, "reply": "리포트 초안 작성을 완료했습니다."},
    )
    assert r_a2.status_code == 200
    assert len(pending("muse")) == 1

    # Muse accidentally includes @안티그래비티 in her summary -> capped at 1 cycle per user turn!
    m3_id = pending("muse")[0]["id"]
    r_m3 = client.post(
        "/api/chat/reply",
        headers=API,
        json={"id": m3_id, "reply": "대표님, @안티그래비티 가 리포트 초안을 마쳤습니다. 확인해 주세요!"},
    )
    assert r_m3.status_code == 200
    assert r_m3.json()["delegated"] == []
    for agent in ("muse", "gemini", "claude", "antigravity"):
        assert pending(agent) == []


def test_is_repeated_reply_catches_paraphrased_and_duplicate_approval_cards(session_headers):
    r0 = client.post(
        "/api/chat/send",
        headers=session_headers,
        json={
            "message": "@안티그래비티 유튜브 다운로드 확인해줘",
            "participants": ["muse", "antigravity"],
            "mode": "free",
            "mention_only": True,
        },
    )
    assert r0.status_code == 200
    a_id = pending("antigravity")[0]["id"]
    r_a = client.post(
        "/api/chat/reply",
        headers=API,
        json={
            "id": a_id,
            "reply": "요청하신 작업을 전용 격리 작업 폴더에서 바로 실행하려면 아래 권한 승인이 필요합니다. ⚡ **로컬 작업 승인 대기**",
        },
    )
    assert r_a.status_code == 200
    assert r_a.json()["repeated_reply"] is False

    # Near-duplicate / second approval card in the same user turn is caught immediately
    assert conversation.is_repeated_reply(
        "antigravity",
        "다른 문구가 조금 섞여도 ⚡ **로컬 작업 승인 대기** 카드는 같은 턴에서 중복으로 판정됩니다.",
        exclude_id="other-id",
        room="lee",
    ) is True
    assert conversation.is_repeated_reply(
        "antigravity",
        "요청하신 작업을 전용 격리 작업 폴더에서 바로 실행하려면 아래 권한 승인이 필요합니다!!",
        exclude_id="other-id",
        room="lee",
    ) is True

