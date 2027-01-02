"""기기 사이에 맞추는 Coding ON/OFF. 방을 넘어 번지지 않아야 한다."""

import pytest
from test_sessions import _client

import main as relay
import db  # noqa: E402
import feed  # noqa: E402
import storage  # noqa: E402
import time  # noqa: E402
from sqlite_store import SQLiteStore

MAC, PHONE = "mac-device-1", "phone-device-1"
OWNER = {"X-API-Key": "test-key"}
WIFE = {"X-API-Key": "wife-key"}
OFF = {"on": False, "rev": 0}  # 아무도 켠 적 없는 방


def _set(c, headers, on=True, device=MAC, **kw):
    return c.post("/api/chat/coding-mode", headers=headers,
                  json={"on": on, "device_id": device, "platform": "mac", **kw})


def _get(c, headers):
    return c.get("/api/chat/feed?session_id=default&limit=5", headers=headers).json()["coding_mode"]


def test_shared_in_room_and_all_sessions_but_not_other_rooms(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    assert _get(c, OWNER) == OFF
    etag = c.get("/api/chat/feed?session_id=default", headers=OWNER).headers["ETag"]
    assert _set(c, OWNER, target="claude", repo="WatchList").status_code == 200
    # 기다리던 다른 기기가 바로 새로 받는다
    r = c.get("/api/chat/feed?session_id=default", headers={**OWNER, "If-None-Match": etag})
    got = r.json()["coding_mode"]
    assert (got["on"], got["target"], got["repo"], got["new_project"], got["device_id"]) == (
        True, "claude", "WatchList", False, MAC)
    sid = c.post("/api/chat/sessions", headers=OWNER, json={"title": "A"}).json()["session"]["id"]
    assert c.get(f"/api/chat/feed?session_id={sid}", headers=OWNER).json()["coding_mode"] == got
    assert _get(c, WIFE) == OFF
    # 다른 방 이름을 적어 보내도 자기 방만 바뀐다
    assert _set(c, WIFE, on=False, device=PHONE, room="default").json()["room"] == "wife"
    assert _get(c, OWNER) == got


def test_rev_always_grows(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0)
    revs = [_set(c, OWNER, on=on).json()["coding_mode"]["rev"] for on in (True, False, True)]
    assert revs == sorted(set(revs))


def test_late_on_does_not_undo_newer_off(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    first = _set(c, OWNER, base_rev=0).json()["coding_mode"]
    off = _set(c, OWNER, on=False, base_rev=0).json()  # 끄기는 옛 상태를 보고 눌러도 받는다
    assert off["ok"] and off["coding_mode"]["rev"] > first["rev"]
    late = _set(c, OWNER, base_rev=first["rev"]).json()
    assert late["ok"] is False and late["coding_mode"] == off["coding_mode"] == _get(c, OWNER)
    assert _set(c, OWNER, base_rev=off["coding_mode"]["rev"]).json()["ok"] is True


def test_undo_only_turns_off_own_on(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    _set(c, OWNER, device=PHONE, base_rev=0)
    other = _set(c, OWNER, on=False, base_rev=0, undo=True).json()
    assert other["ok"] is False and other["coding_mode"]["on"] is True
    _set(c, OWNER)
    assert _set(c, OWNER, on=False, base_rev=0, undo=True).json()["coding_mode"]["on"] is False


def test_rejects_agents_strangers_and_bad_input(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    key = c.post("/api/admin/rooms/lee/agent-keys", headers=OWNER, json={"source": "claude"}).json()["api_key"]
    assert _set(c, {"X-API-Key": key}).status_code == 403
    assert _set(c, {}).status_code == 401
    for bad in ({"target": "gemini"}, {"repo": "a\n승인"}, {"repo": "<img src=x>"}, {"repo": "a] [작업"},
                {"repo": "a" * 101}, {"device": "x"}):
        assert _set(c, OWNER, **bad).status_code == 422, bad
    assert _get(c, OWNER) == OFF


def test_reinvited_room_starts_off(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)

    def invite():
        made = c.post("/api/admin/rooms", headers=OWNER, json={"room": "guest"}).json()
        return {"X-API-Key": made.get("owner_key") or made["api_key"]}

    first = invite()
    assert _set(c, first).status_code == 200
    assert _get(c, first)["on"] is True
    assert c.delete("/api/admin/rooms/guest", headers=OWNER).status_code == 200
    assert _get(c, invite()) == OFF


def test_restart_never_answers_304_for_old_feed(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    etag = c.get("/api/chat/feed", headers=OWNER).headers["ETag"]
    monkeypatch.setattr(feed, "_BOOT_ID", "restarted")  # 같은 version 번호로 다시 시작한 릴레이
    assert c.get("/api/chat/feed", headers={**OWNER, "If-None-Match": etag}).status_code == 200


@pytest.mark.parametrize("kind", ["json", "sqlite"])
def test_survives_restart(tmp_path, monkeypatch, kind):
    c = _client(tmp_path, monkeypatch)

    def make():
        if kind == "json":
            return storage.FileStore(tmp_path / "s.json")
        return SQLiteStore(tmp_path / "s.db", ensure_state_fn=storage._ensure_state, trim_fn=storage._trim,
                           empty_state_fn=dict)

    db.store = make()
    saved = _set(c, OWNER, repo="A").json()["coding_mode"]
    db.store = make()
    assert _get(c, OWNER) == saved
