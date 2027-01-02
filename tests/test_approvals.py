"""승인 대기 작업: 비서가 답과 함께 알려 주고, 피드가 그대로 보여 준다."""

import pytest

from test_role_keys_limits import ADMIN, client, make_room  # noqa: F401

CARD = "계획이에요.\n\n---\n⚡ **로컬 작업 승인 대기** (`{scope}` · 작업 번호 `#{id}`)\n진행할까요?"


def ask(client, text, source="claude", session="default", headers=ADMIN):
    r = client.post("/api/chat/send", headers=headers, json={
        "message": f"@{source} {text}", "participants": [source], "target": source,
        "mention_only": True, "meeting_turns": 1, "session_id": session})
    assert r.status_code == 200, r.text
    return [i for i in feed(client, session, headers)["items"] if i["source"] == source][-1]["id"]


def answer(client, item_id, reply, headers=ADMIN, **extra):
    r = client.post("/api/chat/reply", headers=headers, json={"id": item_id, "reply": reply, **extra})
    assert r.status_code == 200, r.text
    return r.json()


def feed(client, session="default", headers=ADMIN, **params):
    r = client.get("/api/chat/feed", headers=headers, params={"session_id": session, **params})
    assert r.status_code == 200, r.text
    return r.json()


def task(id="k7q2m", action="work", scope="Repo", local=False):
    return {"id": id, "action": action, "scope": scope, "local": local}


def card(client, id="k7q2m", scope="Repo", waiting=None, **kw):
    item = ask(client, f"{scope} 고쳐줘", **kw)
    answer(client, item, CARD.format(id=id, scope=scope), waiting=waiting or [task(id, scope=scope)])
    return item


def test_card_waits_until_the_assistant_says_it_is_done(client):
    first = card(client)
    assert feed(client)["approvals"] == [{"item_id": first, "session_id": "default", "source": "claude", **task(), "busy": False}]
    press = ask(client, "승인 #k7q2m")
    assert feed(client)["approvals"][0]["busy"] is True
    answer(client, press, "끝났어요.", waiting=[])
    assert feed(client)["approvals"] == []


def test_answer_that_did_not_reach_the_task_keeps_the_card(client):
    first = card(client)
    answer(client, ask(client, "승인 부탁인데 잠깐만"), "네, 기다릴게요. 작업 번호 `#k7q2m`", waiting=[task()])
    approvals = feed(client)["approvals"]
    assert [(a["item_id"], a["busy"]) for a in approvals] == [(first, False)]


def test_next_step_replaces_the_card(client):
    card(client)
    second = ask(client, "승인 #k7q2m")
    answer(client, second, "다 했어요.\n🚀 **PR 올리기 대기** (`Repo` · 작업 번호 `#m4t6r` · `b`)",
           waiting=[task("m4t6r", "publish")])
    assert [(a["item_id"], a["action"]) for a in feed(client)["approvals"]] == [(second, "publish")]


def test_old_card_is_found_even_when_the_page_does_not_hold_it(client):
    item = ask(client, "고쳐줘")
    answer(client, item, CARD.format(id="k7q2m", scope="Repo"))  # 예전 워커는 waiting을 모른다
    assert feed(client)["approvals"] == []
    answer(client, ask(client, "안녕"), "안녕하세요", waiting=[task()])
    page = feed(client, limit=1)
    assert item not in [i["id"] for i in page["items"]]
    assert [a["item_id"] for a in page["approvals"]] == [item]


def test_reply_without_the_field_changes_nothing_and_unknown_numbers_are_dropped(client):
    first = card(client)
    answer(client, ask(client, "안녕"), "안녕하세요")
    assert [a["item_id"] for a in feed(client)["approvals"]] == [first]
    answer(client, ask(client, "또 안녕"), "네", waiting=[task("zzzzz")])
    assert feed(client)["approvals"] == []


def test_sessions_assistants_and_rooms_do_not_mix(client):
    a = card(client)
    b = card(client, id="m4t6r", source="antigravity")
    answer(client, ask(client, "안녕", session="other"), "네", waiting=[])
    assert {x["item_id"] for x in feed(client)["approvals"]} == {a, b}
    answer(client, ask(client, "안녕", source="antigravity"), "네", waiting=[])
    assert [x["item_id"] for x in feed(client)["approvals"]] == [a]
    owner = {"X-API-Key": make_room(client, "alice")["owner_api_key"]}
    assert feed(client, headers=owner)["approvals"] == []


def test_only_working_assistants_can_make_cards(client):
    item = ask(client, "고쳐줘", source="muse")
    answer(client, item, CARD.format(id="k7q2m", scope="Repo"), waiting=[task()])
    assert feed(client)["approvals"] == []


def test_late_reply_to_a_stopped_turn_still_updates_the_cards(client):
    card(client)
    press = ask(client, "승인 #k7q2m")
    assert client.post("/api/chat/cancel", headers=ADMIN, json={"ids": [press], "session_id": "default"}).status_code == 200
    assert feed(client)["approvals"][0]["busy"] is False
    assert answer(client, press, "끝", waiting=[])["duplicate"] is True
    assert feed(client)["approvals"] == []


@pytest.mark.parametrize("bad", [
    [task("K7Q2M")], [task("abc")], [task(action="rm")], [task(scope="x" * 201)], [task(scope=None)], [task()] * 5, "x"])
def test_malformed_list_is_ignored_and_the_reply_still_arrives(client, bad):
    first = card(client)
    item = ask(client, "안녕")
    answer(client, item, "답", waiting=bad)
    after = feed(client)
    assert after["items"][-1]["reply"] == "답"
    assert [a["item_id"] for a in after["approvals"]] == [first]
