"""Multi-session management tests (per-room isolated sessions)."""

from fastapi.testclient import TestClient

import main as relay
import db  # noqa: E402
import storage  # noqa: E402


def _client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RELAY_SHARED_KEY", "test-key")
    monkeypatch.setenv("ROOM_API_KEYS", "wife:wife-key")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    db.store = storage.FileStore(tmp_path / "state.json", db._store_notify)
    return TestClient(relay.app)


def test_session_crud_isolation_and_autotitle(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    h = {"X-API-Key": "test-key"}

    # Default session exists out of the box
    r = c.get("/api/chat/sessions", headers=h)
    assert r.status_code == 200
    sessions = r.json()["sessions"]
    assert len(sessions) == 1
    assert sessions[0]["id"] == "default"

    # Send message to default session
    r = c.post("/api/chat/send", headers=h, json={
        "message": "기본 세션 첫 메시지",
        "participants": ["muse", "claude"],
        "mention_only": True,
    })
    assert r.status_code == 200

    # Create a new session with default title "새 세션"
    r = c.post("/api/chat/sessions", headers=h, json={"title": "새 세션"})
    assert r.status_code == 200
    sid = r.json()["session"]["id"]
    assert sid.startswith("s_")

    # Send message into new session -> auto-titles from first message
    r = c.post("/api/chat/send", headers=h, json={
        "message": "리만 가설 시각화 부탁해 @claude",
        "participants": ["muse", "claude"],
        "mention_only": True,
        "session_id": sid,
    })
    assert r.status_code == 200

    # Check feed isolation
    f_def = c.get("/api/chat/feed?session_id=default", headers=h).json()
    f_new = c.get(f"/api/chat/feed?session_id={sid}", headers=h).json()
    def_msgs = [i["message"] for i in f_def["items"] if i["source"] == "web"]
    new_msgs = [i["message"] for i in f_new["items"] if i["source"] == "web"]
    assert def_msgs == ["기본 세션 첫 메시지"]
    assert new_msgs == ["리만 가설 시각화 부탁해 @claude"]

    # Check auto-title applied
    s_new = next(s for s in f_new["sessions"] if s["id"] == sid)
    assert s_new["title"].startswith("리만 가설 시각화 부탁해")

    # Check pending context is isolated to sid
    pend = c.get("/api/chat/pending?source=claude", headers=h).json()
    assert len(pend["items"]) == 1
    assert pend["items"][0]["session_id"] == sid
    ctx_texts = [m["text"] for m in pend["context"]]
    assert "리만 가설 시각화 부탁해 @claude" in ctx_texts
    assert "기본 세션 첫 메시지" not in ctx_texts

    # Rename session
    r = c.post("/api/chat/sessions/rename", headers=h, json={"id": sid, "title": "리만 프로젝트"})
    assert r.status_code == 200
    assert any(s["id"] == sid and s["title"] == "리만 프로젝트" for s in r.json()["sessions"])

    # Clear only new session -> default remains intact
    r = c.post(f"/api/chat/clear?session_id={sid}", headers=h)
    assert r.status_code == 200
    assert len([i for i in c.get(f"/api/chat/feed?session_id={sid}", headers=h).json()["items"] if i["source"] == "web"]) == 0
    assert len([i for i in c.get("/api/chat/feed?session_id=default", headers=h).json()["items"] if i["source"] == "web"]) == 1

    # Delete default session while another session exists -> hides default and points to custom session
    r = c.post("/api/chat/sessions/delete", headers=h, json={"id": "default"})
    assert r.status_code == 200
    body = r.json()
    assert body["reset_only"] is False
    assert body["next_session_id"] == sid
    assert not any(s["id"] == "default" for s in body["sessions"])

    # Delete the last remaining session -> restores clean empty default session
    r = c.post("/api/chat/sessions/delete", headers=h, json={"id": sid})
    assert r.status_code == 200
    body2 = r.json()
    assert body2["reset_only"] is True
    assert body2["next_session_id"] == "default"
    assert len(body2["sessions"]) == 1
    assert body2["sessions"][0]["id"] == "default"
    assert body2["sessions"][0]["message_count"] == 0


def test_session_room_isolation_between_lee_and_wife(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    h_lee = {"X-API-Key": "test-key"}
    h_wife = {"X-API-Key": "wife-key"}

    r = c.post("/api/chat/sessions", headers=h_wife, json={"title": "와이프 비밀 세션"})
    assert r.status_code == 200
    wife_sid = r.json()["session"]["id"]

    lee_sessions = c.get("/api/chat/sessions", headers=h_lee).json()["sessions"]
    wife_sessions = c.get("/api/chat/sessions", headers=h_wife).json()["sessions"]
    assert not any(s["id"] == wife_sid for s in lee_sessions)
    assert any(s["id"] == wife_sid and s["title"] == "와이프 비밀 세션" for s in wife_sessions)


def test_muse_session_controls_via_api(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    h = {"X-API-Key": "test-key"}

    # Muse creates a named session
    r = c.post("/api/chat/sessions", headers=h, json={"title": "뮤즈 프로젝트"})
    assert r.status_code == 200
    sid = r.json()["session"]["id"]

    # Muse posts directly into that session via /api/chat/agent-message
    r = c.post("/api/chat/agent-message", headers=h, json={
        "source": "muse",
        "message": "새 세션에서 정리 시작합니다.",
        "session_id": sid,
    })
    assert r.status_code == 200

    feed = c.get(f"/api/chat/feed?session_id={sid}", headers=h).json()
    assert any(i.get("reply") == "새 세션에서 정리 시작합니다." for i in feed["items"])

    # Pending includes room sessions list for Muse awareness
    pend = c.get("/api/chat/pending?source=muse", headers=h).json()
    assert any(s["id"] == sid and s["title"] == "뮤즈 프로젝트" for s in pend["sessions"])

    # Rename & delete by exact title (handy for Muse natural-language commands)
    r = c.post("/api/chat/sessions/rename", headers=h, json={"id": "뮤즈 프로젝트", "title": "뮤즈 최종"})
    assert r.status_code == 200
    assert any(s["id"] == sid and s["title"] == "뮤즈 최종" for s in r.json()["sessions"])

    r = c.post("/api/chat/sessions/delete", headers=h, json={"id": "뮤즈 최종"})
    assert r.status_code == 200
    assert not any(s["id"] == sid for s in r.json()["sessions"])

