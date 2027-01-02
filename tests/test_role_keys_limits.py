"""역할별 키, 방별 제한, 한도 상태, HTML sandbox 테스트."""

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
    monkeypatch.setenv("ALLOWED_EMAILS", "boss@example.com")
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "10000")
    monkeypatch.delenv("ROOM_API_KEYS", raising=False)
    monkeypatch.delenv("ROOM_BY_EMAIL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    for name in ("ROOM_RATE_LIMIT_PER_MIN", "ROOM_MAX_ITEMS",
                 "ROOM_ATTACHMENT_LIMIT_MB", "ROOM_MAX_AGENDAS",
                 "ROOM_MAX_SESSIONS"):
        monkeypatch.delenv(name, raising=False)
    db.store = storage.FileStore(str(tmp_path / "state.json"), db._store_notify)
    db.attachments_store = attachments.FileAttachments(str(tmp_path / "attachments.json"))
    agents_api._agent_message_rate.clear()
    auth._rate.clear()
    return TestClient(main.app)


def make_room(client, room="alice"):
    resp = client.post("/api/admin/rooms", json={"room": room}, headers=ADMIN)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_role_keys_separate_owner_and_agent(client):
    keys = make_room(client)
    owner = {"X-API-Key": keys["owner_api_key"]}
    agent = {"X-API-Key": keys["agent_api_key"]}
    assert keys["owner_api_key"] != keys["agent_api_key"]
    assert "운영자가 대화 내용을 열람" in keys["operator_notice"]

    # 소유자 키: 지시 가능, 비서 행동 불가
    r = client.post("/api/chat/send", headers=owner,
                    json={"message": "지시", "participants": ["claude"]})
    assert r.status_code == 200, r.text
    assert client.get("/api/chat/signal?source=claude",
                      headers=owner).status_code == 403
    assert client.post("/api/chat/agent-message", headers=owner,
                       json={"source": "claude",
                             "message": "사칭"}).status_code == 403

    # 비서 키: 폴링·답변 가능, 소유자 행동(지시·종료·비우기) 불가
    pend = client.get("/api/chat/pending?source=claude", headers=agent)
    assert pend.status_code == 200
    item = pend.json()["items"][0]
    assert client.post("/api/chat/reply", headers=agent,
                       json={"id": item["id"], "reply": "답"}).status_code == 200
    assert client.post("/api/chat/send", headers=agent,
                       json={"message": "승인합니다",
                             "participants": ["claude"]}).status_code == 403
    assert client.post("/api/chat/clear", headers=agent).status_code == 403
    assert client.post("/api/chat/end", headers=agent,
                       json={"meeting_id": item["meeting_id"]}).status_code == 403


def test_per_agent_key_fixes_sender(client):
    keys = make_room(client)
    owner = {"X-API-Key": keys["owner_api_key"]}
    client.post("/api/chat/send", headers=owner,
                json={"message": "둘 다 답해", "participants": ["claude", "gemini"]})
    issued = client.post("/api/admin/rooms/alice/agent-keys", headers=ADMIN,
                         json={"source": "claude"})
    assert issued.status_code == 200, issued.text
    claude_key = {"X-API-Key": issued.json()["api_key"]}

    # 자기 이름으로는 동작, 다른 비서 이름으로는 거부
    assert client.get("/api/chat/signal?source=claude",
                      headers=claude_key).status_code == 200
    assert client.get("/api/chat/signal?source=gemini",
                      headers=claude_key).status_code == 403
    assert client.post("/api/chat/agent-message", headers=claude_key,
                       json={"source": "gemini",
                             "message": "사칭"}).status_code == 403
    gemini_item = next(i for i in db.store.state["items"]
                       if i["source"] == "gemini" and i["status"] == "pending")
    assert client.post("/api/chat/reply", headers=claude_key,
                       json={"id": gemini_item["id"],
                             "reply": "대신 답"}).status_code == 403


def test_legacy_key_compat_and_revoke(client):
    keys = make_room(client)
    legacy = {"X-API-Key": keys["api_key"]}
    # 기존 방 키는 사람·비서 양쪽 하위 호환
    assert client.post("/api/chat/send", headers=legacy,
                       json={"message": "옛 방식",
                             "participants": ["claude"]}).status_code == 200
    assert client.get("/api/chat/signal?source=claude",
                      headers=legacy).status_code == 200
    # 폐기 후에는 역할 키만 동작
    assert client.post("/api/admin/rooms/alice/revoke-legacy-key",
                       headers=ADMIN).status_code == 200
    assert client.get("/api/chat/signal?source=claude",
                      headers=legacy).status_code == 401
    assert client.get("/api/chat/signal?source=claude",
                      headers={"X-API-Key": keys["agent_api_key"]}).status_code == 200
    # 역할 키 교체
    rotated = client.post("/api/admin/rooms/alice/rotate-key", headers=ADMIN,
                          json={"role": "owner"}).json()
    assert client.post("/api/chat/send",
                       headers={"X-API-Key": keys["owner_api_key"]},
                       json={"message": "옛 소유자 키",
                             "participants": ["claude"]}).status_code == 401
    assert client.post("/api/chat/send",
                       headers={"X-API-Key": rotated["api_key"]},
                       json={"message": "새 소유자 키",
                             "participants": ["claude"]}).status_code == 200


def test_quota_status_announced_once_and_in_feed(client):
    keys = make_room(client)
    agent = {"X-API-Key": keys["agent_api_key"]}
    owner = {"X-API-Key": keys["owner_api_key"]}
    body = {"source": "claude", "status": "quota_exceeded",
            "reset_at": "2027-01-01T00:00:00+09:00"}
    r = client.post("/api/chat/agent-status", headers=agent, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["reset_at"] == "2026-12-31T15:00:00+00:00"
    # 같은 보고 반복 시 안내 중복 없음
    client.post("/api/chat/agent-status", headers=agent, json=body)
    notices = [i for i in db.store.state["items"]
               if i.get("kind") == "quota_notice"]
    assert len(notices) == 1
    assert "사용량 한도가 가득 찼습니다" in notices[0]["reply"]
    assert notices[0]["source"] == "claude"
    # 피드 노출 + 운영자 고지
    feed = client.get("/api/chat/feed", headers=owner).json()
    assert feed["agent_status"]["claude"]["status"] == "quota_exceeded"
    assert "운영자가 대화 내용을 열람" in feed["operator_notice"]
    # 잘못된 reset_at 거부, 소유자 키로는 상태 보고 불가
    assert client.post("/api/chat/agent-status", headers=agent, json={
        "source": "claude", "status": "quota_exceeded",
        "reset_at": "내일"}).status_code == 422
    assert client.post("/api/chat/agent-status", headers=owner,
                       json=body).status_code == 403
    # 비서가 다시 답하면 상태 자동 해제
    client.post("/api/chat/send", headers=owner,
                json={"message": "돌아왔니", "participants": ["claude"]})
    item = client.get("/api/chat/pending?source=claude",
                      headers=agent).json()["items"][0]
    client.post("/api/chat/reply", headers=agent,
                json={"id": item["id"], "reply": "복귀"})
    feed = client.get("/api/chat/feed", headers=owner).json()
    assert feed["agent_status"]["claude"]["status"] == "ok"


def test_room_rate_limit(client, monkeypatch):
    keys = make_room(client)
    agent = {"X-API-Key": keys["agent_api_key"]}
    monkeypatch.setenv("ROOM_RATE_LIMIT_PER_MIN", "3")
    auth._rate.clear()
    codes = [client.get("/api/chat/signal?source=claude",
                        headers=agent).status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200]
    assert 429 in codes[3:]


def test_room_storage_limits(client, monkeypatch):
    keys = make_room(client)
    owner = {"X-API-Key": keys["owner_api_key"]}
    # 안건 상한
    monkeypatch.setenv("ROOM_MAX_AGENDAS", "2")
    for n in range(2):
        assert client.post("/api/chat/agenda", headers=owner,
                           json={"title": f"안건{n}"}).status_code == 200
    assert client.post("/api/chat/agenda", headers=owner,
                       json={"title": "초과"}).status_code == 413
    # 세션 상한 (기본 세션 포함)
    monkeypatch.setenv("ROOM_MAX_SESSIONS", "2")
    assert client.post("/api/chat/sessions", headers=owner,
                       json={"title": "둘째"}).status_code == 200
    assert client.post("/api/chat/sessions", headers=owner,
                       json={"title": "셋째"}).status_code == 413
    # 첨부 방별 용량: 1MB 상한에 600KB 두 개째 거부
    monkeypatch.setenv("ROOM_ATTACHMENT_LIMIT_MB", "1")
    blob = b"x" * (600 * 1024)
    up1 = client.post("/api/chat/upload", headers=owner,
                      files={"file": ("a.bin", blob, "application/octet-stream")})
    assert up1.status_code == 200, up1.text
    up2 = client.post("/api/chat/upload", headers=owner,
                      files={"file": ("b.bin", blob, "application/octet-stream")})
    assert up2.status_code == 413


def test_html_attachment_sandboxed(client):
    keys = make_room(client)
    owner = {"X-API-Key": keys["owner_api_key"]}
    up = client.post("/api/chat/upload", headers=owner, files={
        "file": ("result.html", b"<script>alert(1)</script>", "text/html")})
    assert up.status_code == 200, up.text
    att = up.json()["attachment"]
    resp = client.get(att["url"])
    assert resp.status_code == 200
    csp = resp.headers["content-security-policy"]
    assert "sandbox allow-scripts" in csp
    assert "allow-same-origin" not in csp
    assert resp.headers["x-content-type-options"] == "nosniff"
    # 확장자만 html이어도 sandbox 적용
    up2 = client.post("/api/chat/upload", headers=owner, files={
        "file": ("page.htm", b"<p>hi</p>", "application/octet-stream")})
    resp2 = client.get(up2.json()["attachment"]["url"])
    assert "sandbox" in resp2.headers["content-security-policy"]
    assert resp2.headers["content-type"].startswith("text/html")
