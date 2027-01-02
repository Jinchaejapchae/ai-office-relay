"""관리자 키 분리, 기본 방 비서별 키, 문서 끄기, 첨부 sandbox 테스트."""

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

SHARED = {"X-API-Key": "test-shared-key"}
ADMIN = {"X-API-Key": "test-admin-key"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_SHARED_KEY", "test-shared-key")
    monkeypatch.setenv("ALLOWED_EMAILS", "boss@example.com")
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "10000")
    monkeypatch.delenv("RELAY_ADMIN_KEY", raising=False)
    monkeypatch.delenv("ROOM_API_KEYS", raising=False)
    monkeypatch.delenv("ROOM_BY_EMAIL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    db.store = storage.FileStore(str(tmp_path / "state.json"), db._store_notify)
    db.attachments_store = attachments.FileAttachments(str(tmp_path / "attachments.json"))
    agents_api._agent_message_rate.clear()
    auth._rate.clear()
    return TestClient(main.app)


def test_without_admin_key_shared_key_is_still_admin(client):
    assert client.post("/api/admin/rooms", json={"room": "alice"},
                       headers=SHARED).status_code == 200


def test_admin_key_takes_over_admin_endpoints(client, monkeypatch):
    monkeypatch.setenv("RELAY_ADMIN_KEY", "test-admin-key")
    r = client.post("/api/admin/rooms", json={"room": "alice"}, headers=SHARED)
    assert r.status_code == 403
    assert client.get("/api/admin/rooms", headers=SHARED).status_code == 403
    assert client.post("/api/admin/rooms/lee/agent-keys", json={"source": "claude"},
                       headers=SHARED).status_code == 403
    assert client.post("/api/admin/app-release/android", headers=SHARED,
                       data={"version": "1"},
                       files={"file": ("a.apk", b"x")}).status_code == 403
    assert client.post("/api/admin/rooms", json={"room": "alice"},
                       headers=ADMIN).status_code == 200
    # 공용 키의 대화 기능은 그대로
    assert client.get("/api/chat/signal?source=claude", headers=SHARED).status_code == 200
    assert client.get("/api/chat/signal?source=claude", headers=ADMIN).status_code == 200


def test_default_room_agent_key_is_bound_to_source(client):
    r = client.post("/api/admin/rooms/lee/agent-keys", json={"source": "claude"},
                    headers=SHARED)
    assert r.status_code == 200, r.text
    key = {"X-API-Key": r.json()["api_key"]}
    assert client.get("/api/chat/signal?source=claude", headers=key).status_code == 200
    # 다른 비서 이름은 못 쓴다
    assert client.get("/api/chat/signal?source=gemini", headers=key).status_code == 403
    # 비서 키로 사람 행동·관리자 행동 불가
    assert client.post("/api/chat/send", headers=key,
                       json={"message": "x", "participants": ["claude"]}).status_code == 403
    assert client.post("/api/chat/room-policy", headers=key,
                       json={"local_exec": "allow"}).status_code == 403
    assert client.post("/api/admin/rooms", json={"room": "bob"}, headers=key).status_code == 403
    listed = client.get("/api/admin/rooms", headers=SHARED).json()["rooms"][0]
    assert listed["room"] == "lee" and listed["agent_sources"] == ["claude"]
    # 폐기하면 바로 끊긴다
    assert client.delete("/api/admin/rooms/lee/agent-keys/claude",
                         headers=SHARED).status_code == 200
    assert client.get("/api/chat/signal?source=claude", headers=key).status_code == 401


def test_default_room_owner_key(client):
    r = client.post("/api/admin/rooms/lee/rotate-key", json={"role": "owner"}, headers=SHARED)
    assert r.status_code == 200, r.text
    owner = {"X-API-Key": r.json()["api_key"]}
    assert client.post("/api/chat/send", headers=owner,
                       json={"message": "지시", "participants": ["claude"]}).status_code == 200
    assert client.get("/api/chat/signal?source=claude", headers=owner).status_code == 403
    assert client.post("/api/admin/rooms/lee/rotate-key", json={"role": "legacy"},
                       headers=SHARED).status_code == 422


def test_api_docs_are_off(client):
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_inline_svg_is_sandboxed(client):
    up = client.post("/api/chat/upload", headers=SHARED,
                     files={"file": ("x.svg", b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>",
                                     "image/svg+xml")})
    assert up.status_code == 200, up.text
    got = client.get(up.json()["attachment"]["url"])
    assert got.status_code == 200
    assert got.headers["content-security-policy"].startswith("sandbox")
