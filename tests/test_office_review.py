"""12-29 점검에서 고친 것: 비서 키의 사용자 사칭, 증분 피드 누락, SQLite 복구 안전장치, 첨부 저장."""

import json
import os
import sqlite3
import time

import pytest

import common  # noqa: E402
import main
from a2a import A2A_MAX_TEXT  # noqa: E402
import accounts  # noqa: E402
import attachments  # noqa: E402
import auth  # noqa: E402
import db  # noqa: E402
import storage  # noqa: E402
from sqlite_store import SQLiteStore
from test_role_keys_limits import ADMIN, client, make_room  # noqa: F401


def key(value):
    return {"X-API-Key": value}


def a2a(client, headers, method, params):
    return client.post("/a2a", headers=headers,
                       json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).json()


def a2a_text(text, **extra):
    return {"message": {"parts": [{"kind": "text", "text": text}]}, "metadata": {"target": "claude"}, **extra}


# ---------------------------------------------------------------- A2A

def test_agent_key_cannot_speak_as_owner_through_a2a(client):
    room = make_room(client, "alice")
    agent, owner = key(room["agent_api_key"]), key(room["owner_api_key"])
    for method in ("message/send", "tasks/send"):
        assert a2a(client, agent, method, a2a_text("승인"))["error"]["code"] == -32003
    assert not [i for i in db.store.state["items"] if i["source"] == "web"]

    task = a2a(client, owner, "message/send", a2a_text("안녕"))["result"]
    assert a2a(client, agent, "tasks/cancel", {"id": task["id"]})["error"]["code"] == -32003
    assert a2a(client, agent, "tasks/get", {"id": task["id"]})["result"]["id"] == task["id"]


def test_a2a_limits_text_and_task_id(client):
    long_text = "가" * (A2A_MAX_TEXT + 1)
    assert a2a(client, ADMIN, "message/send", a2a_text(long_text))["error"]["code"] == -32602
    task = a2a(client, ADMIN, "message/send", a2a_text("안녕", id="x" * 5000))["result"]
    assert len(task["id"]) <= 64
    assert a2a(client, ADMIN, "message/send", a2a_text("안녕", id="my-task.1"))["result"]["id"] == "my-task.1"


# ---------------------------------------------------------------- 증분 피드

def feed(client, **params):
    return client.get("/api/chat/feed", headers=ADMIN, params={"session_id": "default", **params}).json()


def ask(client, text="질문"):
    sent = client.post("/api/chat/send", headers=ADMIN, json={
        "message": text, "participants": ["claude"], "target": "claude", "mention_only": True})
    assert sent.status_code == 200, sent.text
    return sent.json()["meeting_id"]


@pytest.mark.parametrize("how", ["end", "a2a"])
def test_delta_feed_reports_closed_items(client, how):
    meeting = ask(client)
    seq = feed(client)["newest_seq"]
    if how == "end":
        assert client.post("/api/chat/end", headers=ADMIN, json={"meeting_id": meeting}).status_code == 200
    else:
        assert "result" in a2a(client, ADMIN, "tasks/cancel", {"id": meeting})
    changed = feed(client, after_seq=seq)["items"]
    assert [i["status"] for i in changed] == ["done"], "답변 대기 말풍선이 화면에 계속 남는다"


def test_ending_a_meeting_does_not_bring_back_cleared_items(client):
    meeting = ask(client)
    client.post("/api/chat/clear?session_id=default", headers=ADMIN)
    client.post("/api/chat/end", headers=ADMIN, json={"meeting_id": meeting})
    assert feed(client)["items"] == []


def test_feed_tells_other_devices_about_a_clear(client):
    ask(client)
    assert feed(client)["cleared_before_seq"] == 0
    client.post("/api/chat/clear?session_id=default", headers=ADMIN)
    floor = feed(client)["cleared_before_seq"]
    assert floor > 0
    assert feed(client, session_id="other")["cleared_before_seq"] == 0
    client.post("/api/chat/clear", headers=ADMIN)
    assert feed(client, session_id="other")["cleared_before_seq"] >= floor


def test_deleted_attachment_reaches_delta_feed(client):
    up = client.post("/api/chat/upload", headers=ADMIN, files={"file": ("a.txt", b"hello", "text/plain")})
    aid = up.json()["attachment"]["id"]
    client.post("/api/chat/send", headers=ADMIN, json={
        "message": "봐 줘", "attachments": [aid], "participants": ["claude"], "target": "claude"})
    seq = feed(client)["newest_seq"]
    assert client.delete(f"/api/chat/attachment/{aid}", headers=ADMIN).status_code == 200
    mine = [i for i in feed(client, after_seq=seq)["items"] if i["source"] == "web"]
    assert len(mine) == 1 and mine[0]["attachments"] == []


# ---------------------------------------------------------------- 호칭

def test_admin_viewing_guest_room_does_not_become_its_owner(client, monkeypatch):
    monkeypatch.setenv("ALLOWED_EMAILS", "boss@example.com")
    make_room(client, "alice")
    boss = {"Authorization": f"Bearer {auth.make_session_token('boss@example.com')}"}
    seen = client.get("/api/chat/feed", headers=boss, params={"room": "alice"}).json()
    assert seen["room"] == "alice"
    assert seen["owner_name"] != "boss"
    client.post("/api/chat/profile/nickname", headers=boss, json={"nickname": "", "room": "alice"})
    assert not (db.store.state["room_nicknames"].get("alice") or {}).get("google_id")
    assert client.get("/api/chat/feed", headers=boss).json()["owner_name"] == "boss"


# ---------------------------------------------------------------- SQLite

def open_store(folder):
    return SQLiteStore(folder / "state.db", legacy_json_path=folder / "state.json",
                       ensure_state_fn=storage._ensure_state, trim_fn=storage._trim,
                       empty_state_fn=storage._empty_state)


def item(n, **extra):
    return {"id": f"i{n}", "seq": n, "source": "claude", "status": "done", "acked": True,
            "room": "lee", "reply": f"답 {n}", **extra}


def test_broken_legacy_file_stops_instead_of_starting_empty(tmp_path):
    (tmp_path / "state.json").write_text('{"items": [', encoding="utf-8")
    with pytest.raises(RuntimeError, match="멈췄습니다"):
        open_store(tmp_path)
    assert (tmp_path / "state.json").read_text(encoding="utf-8") == '{"items": ['


def test_broken_meta_stops_and_is_not_overwritten(tmp_path):
    st = open_store(tmp_path)
    st.state["rooms"] = {"alice": {"key_hash": "abc"}}
    st.save()
    st.close()
    with sqlite3.connect(tmp_path / "state.db") as conn:
        conn.execute("UPDATE meta SET value = '{broken' WHERE key = 'rooms'")
    with pytest.raises(RuntimeError, match="rooms"):
        open_store(tmp_path)


def test_lost_database_does_not_fall_back_to_old_json(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({"items": [item(1)], "meetings": {}}), encoding="utf-8")
    st = open_store(tmp_path)
    st.state["items"].append(item(2))
    st.save()
    st.close()
    assert list((tmp_path / "backups").glob("state-*.db"))
    for name in ("state.db", "state.db-wal", "state.db-shm"):
        (tmp_path / name).unlink(missing_ok=True)
    with pytest.raises(RuntimeError, match="백업"):
        open_store(tmp_path)


def test_state_files_are_private(tmp_path):
    legacy = tmp_path / "state.json"
    legacy.write_text(json.dumps({"items": [item(1)], "meetings": {}}), encoding="utf-8")
    legacy.chmod(0o644)
    st = open_store(tmp_path)
    st.save()
    for name in ("state.json", "state.db", "state.db-wal", "state.db-shm"):
        assert oct(os.stat(tmp_path / name).st_mode & 0o777) == "0o600", name
    st.close()


def test_save_and_reload_round_trip(tmp_path):
    st = open_store(tmp_path)
    st.state["items"] = [item(n) for n in range(1, 4)]
    st.save()
    st.state["items"][1]["reply"] = "고친 답"
    del st.state["items"][0]
    st.save()
    st.close()
    again = open_store(tmp_path)
    assert [(i["id"], i["reply"]) for i in again.state["items"]] == [("i2", "고친 답"), ("i3", "답 3")]
    again.close()


def test_in_place_changes_inside_lists_are_saved(tmp_path):
    st = open_store(tmp_path)
    st.state["items"] = [item(1, mentioned=["claude", "gpt"], conclusion={"decided": ["a"]})]
    st.save()
    st.state["items"][0]["mentioned"].remove("gpt")
    st.state["items"][0]["conclusion"]["decided"].append("b")
    st.save()
    st.close()
    again = open_store(tmp_path)
    assert again.state["items"][0]["mentioned"] == ["claude"]
    assert again.state["items"][0]["conclusion"] == {"decided": ["a", "b"]}
    again.close()


def test_old_json_backups_share_the_same_retention(tmp_path):
    st = open_store(tmp_path)
    st._backup_days = 2
    st.backup_dir.mkdir()
    for name in ("state-2020-01-01.json", "state-2020-01-02.json", "state-2020-01-03.db"):
        (st.backup_dir / name).write_text("x", encoding="utf-8")
    st.save()
    kept = sorted(p.name for p in st.backup_dir.iterdir())
    assert kept[0] == "state-2020-01-03.db" and len(kept) == 2
    st.close()


def test_html_copy_goes_away_with_its_message(tmp_path):
    st = open_store(tmp_path)
    for art in ("ha_old", "ha_new"):
        st.save_html_artifact(art, "lee", "x.html", "<p>", "now")
    st.state["items"] = [item(1, offloaded_html=[{"id": "ha_old"}]), item(2, offloaded_html=[{"id": "ha_new"}])]
    st.save()
    del st.state["items"][0]
    st.save()
    assert st.get_html_artifact("ha_old") is None
    assert st.get_html_artifact("ha_new")
    st.close()


# ---------------------------------------------------------------- 첨부와 요청 제한

def test_attachment_bytes_live_on_disk_not_in_memory(tmp_path):
    store = attachments.FileAttachments(str(tmp_path / "attachments.json"))
    row = {"id": "../../evil", "filename": "a.bin", "content_type": "x/y", "size": 5, "room": "lee"}
    store.put(row, b"12345")
    assert "data" not in store.rows["../../evil"]
    blobs = list((tmp_path / "attachments").iterdir())
    assert len(blobs) == 1
    again = attachments.FileAttachments(str(tmp_path / "attachments.json"))
    assert again.get("../../evil")[1] == b"12345"
    assert again.delete("../../evil") and not list((tmp_path / "attachments").iterdir())


def test_attachments_saved_the_old_way_still_open(tmp_path):
    (tmp_path / "attachments.json").write_text(json.dumps(
        {"a": {"id": "a", "filename": "a", "size": 2, "room": "lee", "data": "aGk="}}), encoding="utf-8")
    assert attachments.FileAttachments(str(tmp_path / "attachments.json")).get("a")[1] == b"hi"


def test_idle_rate_buckets_are_dropped(client, monkeypatch):
    monkeypatch.setattr(auth, "_RATE_MAX_BUCKETS", 10)
    monkeypatch.setattr(auth, "_rate_pruned_at", 0.0)
    old = time.time() - 120
    for n in range(50):
        auth._rate[f"9.9.9.9:/nope/{n}"].append(old)
    auth._rate["busy"].append(time.time())
    client.get("/.well-known/agent.json")
    assert "busy" in auth._rate and not [k for k in auth._rate if k.startswith("9.9.9.9")]


def test_long_ids_are_not_kept_in_memory():
    common._clean_short_id.cache_clear()
    assert common.normalize_session_id("A" * 5000) == "a" * 40
    assert common.normalize_room("B" * 5000) == "b" * 32
    assert common._clean_short_id.cache_info().currsize == 0
    assert common.normalize_room(" Wife! ") == "wife" and common.normalize_room(None) == common.DEFAULT_ROOM
    assert common._clean_short_id.cache_info().currsize == 2


def test_scan_never_lowers_a_number_taken_meanwhile():
    state = storage._empty_state()

    class Late(dict):
        def setdefault(self, key, default=None):
            state["next_seq"] = 50  # another request takes numbers while the list is being scanned
            return super().setdefault(key, default)

    state["items"] = [Late(id="a", seq=1, display_seq=1)]
    state["next_seq"] = 2
    storage._ensure_state(state)
    assert state["next_seq"] == 50


def test_ended_agenda_meeting_reaches_delta_feed_after_a_clear(client):
    agenda = client.post("/api/chat/agenda", headers=ADMIN, json={"title": "안건"}).json()
    aid = (agenda.get("agenda") or agenda)["id"]
    meeting = client.post("/api/chat/send", headers=ADMIN, json={
        "message": "시작", "participants": ["claude"], "agenda_id": aid}).json()["meeting_id"]
    client.post("/api/chat/clear?session_id=default", headers=ADMIN)
    seq = feed(client)["newest_seq"]
    client.post("/api/chat/end", headers=ADMIN, json={"meeting_id": meeting})
    assert "claude" in [i["source"] for i in feed(client, after_seq=seq)["items"] if i["status"] == "done"]


def test_owner_visit_repairs_a_wrong_saved_name(client, monkeypatch):
    monkeypatch.setenv("ROOM_BY_EMAIL", "guest@example.com:alice")
    db.store.state["room_nicknames"]["alice"] = {"google_id": "boss", "nickname": ""}
    guest = {"Authorization": f"Bearer {auth.make_session_token('guest@example.com')}"}
    client.get("/api/chat/feed", headers=guest)
    assert accounts.owner_display_name("alice") == "guest"
