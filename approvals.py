"""승인을 기다리는 작업 목록. 워커가 답할 때마다 보고하고, 앱은 이 목록만 본다."""

from typing import Optional

import db
from common import item_room, item_session_id
from schemas import WaitingTaskIn

APPROVAL_SOURCES = ("claude", "antigravity")  # 저장소 작업과 격리 작업을 하는 비서


def record_waiting_tasks(item: dict, waiting: Optional[list[WaitingTaskIn]]) -> None:
    """비서가 알려 준 승인 대기 작업을 그 카드가 적힌 글에 기록한다.

    앱이 대화 글을 읽고 짐작하지 않도록, 실제로 작업을 들고 있는 비서의 말만 따른다.
    """
    source = item["source"]
    if waiting is None or source not in APPROVAL_SOURCES:
        return
    room, session = item_room(item), item_session_id(item)
    mine = [i for i in db.store.state["items"]
            if i["source"] == source and item_room(i) == room and item_session_id(i) == session]
    now_waiting = {task.id for task in waiting}
    known = set()
    for it in mine:
        approval = it.get("approval")
        if approval:
            approval["waiting"] = approval["id"] in now_waiting
            known.add(approval["id"])
    for task in waiting:
        if task.id in known:
            continue
        # 나중 글이 번호를 인용할 수 있으니 번호가 처음 나온 글이 카드다
        label = f"작업 번호 `#{task.id}`"
        card = next((i for i in mine if label in (i.get("reply") or "")), None)
        if card:
            card["approval"] = {**task.model_dump(), "waiting": True}


def feed_approvals(items: list[dict]) -> list[dict]:
    """승인을 기다리는 카드. busy면 그 비서가 답하는 중이라 지금 누르면 앞선 말과 합쳐진다.

    앱은 이 목록만 본다. 대화 항목에 붙은 approval은 카드가 처리돼도 앱에 다시 전해지지 않는다.
    """
    answering = {(item_room(i), item_session_id(i), i["source"]) for i in items if i["status"] == "pending"}
    return [
        {"item_id": i["id"], "session_id": item_session_id(i), "source": i["source"],
         **{k: i["approval"][k] for k in ("id", "action", "scope", "local")},
         "busy": (item_room(i), item_session_id(i), i["source"]) in answering}
        for i in items if (i.get("approval") or {}).get("waiting")
    ]
