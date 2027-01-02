"""기기 사이 "이 세션으로 이동" 안내에 쓰는 마지막으로 연 세션 기록."""

from test_sessions import _client

MAC, PHONE = "mac-device-1", "phone-device-1"
OWNER = {"X-API-Key": "test-key"}
WIFE = {"X-API-Key": "wife-key"}


def _activate(c, headers, sid, device=MAC, platform="mac"):
    return c.post("/api/chat/sessions/activate", headers=headers,
                  json={"id": sid, "device_id": device, "platform": platform})


def _active(c, headers):
    return c.get("/api/chat/feed?session_id=default&limit=5", headers=headers).json()["active_session"]


def test_last_opened_session_is_shared_per_room(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    assert _active(c, OWNER) is None
    sid = c.post("/api/chat/sessions", headers=OWNER, json={"title": "A"}).json()["session"]["id"]
    etag = c.get("/api/chat/feed?session_id=default", headers=OWNER).headers["ETag"]
    assert _activate(c, OWNER, sid).status_code == 200
    # 열기만 해도 기다리던 화면이 새로 받는다
    r = c.get("/api/chat/feed?session_id=default", headers={**OWNER, "If-None-Match": etag})
    assert r.status_code == 200
    got = r.json()["active_session"]
    assert (got["session_id"], got["device_id"], got["platform"]) == (sid, MAC, "mac") and got["at"]
    _activate(c, OWNER, "default", PHONE, "iphone")
    assert _active(c, OWNER)["device_id"] == PHONE
    # 다른 방에는 보이지 않고, 다른 방의 세션도 열었다고 할 수 없다
    assert _active(c, WIFE) is None
    assert _activate(c, WIFE, sid).status_code == 404


def test_deleted_session_is_not_offered(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    sid = c.post("/api/chat/sessions", headers=OWNER, json={"title": "A"}).json()["session"]["id"]
    _activate(c, OWNER, sid)
    c.post("/api/chat/sessions/delete", headers=OWNER, json={"id": sid})
    assert _active(c, OWNER) is None
    assert _activate(c, OWNER, sid).status_code == 404


def test_activate_rejects_agents_and_bad_input(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    key = c.post("/api/admin/rooms/lee/agent-keys", headers=OWNER, json={"source": "claude"}).json()["api_key"]
    assert _activate(c, {"X-API-Key": key}, "default").status_code == 403
    assert _activate(c, OWNER, "default", device="x").status_code == 422
    assert _activate(c, OWNER, "default", platform="tv").status_code == 422
    assert c.post("/api/chat/sessions/activate", json={"id": "default", "device_id": MAC}).status_code == 401


def test_default_room_returns_when_only_archived_sessions_remain(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    sid = c.post("/api/chat/sessions", headers=OWNER, json={"title": "A"}).json()["session"]["id"]
    c.post("/api/chat/sessions/archive", headers=OWNER, json={"id": sid})
    r = c.post("/api/chat/sessions/delete", headers=OWNER, json={"id": "default"}).json()
    assert [s["id"] for s in r["sessions"]] == ["default"]
    feed = c.get("/api/chat/feed?session_id=default", headers=OWNER).json()
    assert [s["id"] for s in feed["sessions"]] == ["default"] and feed["archived_sessions_count"] == 1
