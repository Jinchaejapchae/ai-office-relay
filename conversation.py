"""대화 항목을 만들고, 다음에 누가 말할지 정한다."""

import difflib
import re
import uuid
from typing import Optional

from fastapi import HTTPException

import db
from attachments import attachment_meta
from common import (
    DEFAULT_ROOM, DEFAULT_SESSION_ID, MAX_ATTACHMENTS_PER_MESSAGE, NAMES, env, item_room,
    item_session_id, normalize_room, normalize_session_id, now_iso,
)
from storage import _ensure_state

_APPROVAL_WAIT_MARKERS = (
    "로컬 작업 승인 대기",
    "승인 · 바로 실행",
    "권한 승인이 필요합니다",
    "진행해도 괜찮을지",
)


def _is_waiting_for_user_approval(text: str) -> bool:
    body = text or ""
    return any(m in body for m in _APPROVAL_WAIT_MARKERS)


def _normalize_reply_text(text: str) -> str:
    cleaned = re.sub(r"[\W_]+", "", (text or "").lower())
    return cleaned


def is_repeated_reply(source: str, reply_text: str, exclude_id: str, room: Optional[str] = None) -> bool:
    """Return True if `source` already gave the same or near-duplicate substantive reply recently."""
    norm = _normalize_reply_text(reply_text)
    if len(norm) < 6:
        return False
    cur_approval = _is_waiting_for_user_approval(reply_text)
    target_room = normalize_room(room) if room is not None else None
    recent = db.store.state["items"][-60:]
    seen_user_msg = False
    for prev in reversed(recent):
        if prev.get("id") == exclude_id:
            continue
        if target_room is not None and item_room(prev) != target_room:
            continue
        if prev.get("source") == "web":
            seen_user_msg = True
            continue
        if prev.get("source") != source or prev.get("status") != "done" or prev.get("passed"):
            continue
        if prev.get("kind") not in (None, "chat"):
            continue
        prev_reply = prev.get("reply") or ""
        prev_norm = _normalize_reply_text(prev_reply)
        if prev_norm == norm:
            return True
        if not seen_user_msg:
            if cur_approval and _is_waiting_for_user_approval(prev_reply):
                return True
            if len(norm) >= 24 and len(prev_norm) >= 24:
                if difflib.SequenceMatcher(None, prev_norm[:500], norm[:500]).ratio() >= 0.78:
                    return True
    return False


def append_repeat_confirmation(source: str, meeting: Optional[dict], room: Optional[str] = None) -> dict:
    """Record a visible confirmation card asking the user when an agent repeats the same answer 2+ times."""
    name = NAMES.get(source, source)
    notice = new_item(
        source=source,
        kind="conclusion",
        status="done",
        acked=False,
        room=normalize_room(room) if room else item_room(meeting),
        meeting_id=meeting["meeting_id"] if meeting else None,
        topic=meeting["topic"] if meeting else None,
        participants=meeting["participants"] if meeting else [source],
        agenda_id=meeting.get("agenda_id") if meeting else None,
        conclusion={
            "decided": [],
            "held": [f"{name}가 같은 답변을 2번 이상 반복해 자동 진행을 잠시 멈췄습니다."],
            "owners": [name],
            "approval_needed": f"{name}의 같은 답변이 반복됐어요. 계속 진행할지, 방향을 바꿀지 대표님이 알려주세요.",
        },
    )
    db.store.state["items"].append(notice)
    return notice


def resolve_attachments(ids: list[str], room: Optional[str] = None) -> list[dict]:
    """첨부 id 목록 검증 후 메타데이터로 변환. 없는 id는 404.

    room이 주어지면 다른 방 첨부는 붙일 수 없다(방 격리).
    """
    if len(ids) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise HTTPException(
            status_code=422,
            detail=f"첨부는 메시지당 최대 {MAX_ATTACHMENTS_PER_MESSAGE}개까지입니다")
    resolved = []
    for attachment_id in ids:
        row = db.attachments_store.meta(attachment_id)
        if row is None:
            raise HTTPException(status_code=404,
                                detail="첨부 파일을 찾을 수 없음")
        if room is not None and normalize_room(row.get("room")) != normalize_room(room):
            raise HTTPException(status_code=403, detail="다른 방의 첨부 파일입니다")
        resolved.append(attachment_meta(row))
    return resolved


def new_item(**kwargs) -> dict:
    _ensure_state(db.store.state)
    seq = db.store.state["next_seq"]
    db.store.state["next_seq"] = seq + 1
    item = {
        "id": uuid.uuid4().hex,
        "seq": seq,
        "display_seq": seq,
        "message": "",
        "source": "web",
        "kind": "chat",  # chat | summary (요약 카드) | conclusion (결론 카드)
        "status": "done",
        "reply": None,
        "passed": False,
        "mentioned": [],
        "mode": "free",
        "created_at": now_iso(),
        "replied_at": None,
        "acked": False,
        "meeting_id": None,
        "topic": None,
        "turn_index": None,
        "meeting_turns": None,
        "participants": [],
        "target": None,
        "conclusion": None,
        "reply_to": None,
        "reply_quote": None,
        "agenda_id": None,
        "attachments": [],
        "room": DEFAULT_ROOM,
        "session_id": DEFAULT_SESSION_ID,
        "sender_name": None,
    }
    item.update(kwargs)
    item["room"] = normalize_room(item.get("room"))
    item["session_id"] = normalize_session_id(item.get("session_id"))
    return item


def find_item(item_id: Optional[str]) -> Optional[dict]:
    if not item_id:
        return None
    return next((i for i in db.store.state["items"] if i["id"] == item_id), None)


def item_text(item: dict) -> str:
    if item["source"] == "web":
        return item.get("message") or ""
    if item.get("kind") == "conclusion" and item.get("conclusion"):
        c = item["conclusion"]
        parts = []
        if c.get("decided"):
            parts.append("결정: " + "; ".join(c["decided"]))
        if c.get("held"):
            parts.append("보류: " + "; ".join(c["held"]))
        return " / ".join(parts)
    return item.get("reply") or item.get("message") or ""


def resolve_reply(reply_to: Optional[str],
                  room: Optional[str] = None) -> tuple[Optional[str], Optional[dict]]:
    """reply_to 검증 + 인용 스냅샷. 원본이 화면에서 숨겨져도 인용은 남는다.

    room이 주어지면 다른 방 메시지는 인용할 수 없다(방 격리).
    """
    if not reply_to:
        return None, None
    original = find_item(reply_to)
    if original is None:
        raise HTTPException(status_code=404, detail="답글 원본 메시지를 찾을 수 없음")
    if room is not None and item_room(original) != normalize_room(room):
        raise HTTPException(status_code=403, detail="다른 방의 메시지입니다")
    text = " ".join(item_text(original).split())
    quote = {
        "id": original["id"],
        "source": original["source"],
        "name": NAMES.get(original["source"], original["source"]),
        "text": text[:200] + ("…" if len(text) > 200 else ""),
    }
    return reply_to, quote


def quote_context(quote: Optional[dict]) -> str:
    if not quote:
        return ""
    return f"\n[답글 대상] {quote['name']}: {quote['text']}"


def cleared_floor(room: Optional[str], session_id: Optional[str]) -> int:
    """이 화면에 걸린 비우기 기준선. 다른 기기에서 비운 것도 증분으로 받는 화면이 알아챈다."""
    floors = [db.store.state.get("cleared_before_seq", 0)]
    if room is not None:
        floors.append((db.store.state.get("cleared_by_room") or {}).get(room, 0))
        if session_id is not None:
            floors.append((db.store.state.get("cleared_by_session") or {}).get(f"{room}:{session_id}", 0))
    return max(floors)


def is_visible(item: dict) -> bool:
    """화면 비우기 이후 표시 여부. 원본 삭제가 아니라 표시 기준선이다."""
    global_floor = db.store.state.get("cleared_before_seq", 0)
    room = item_room(item)
    sid = item_session_id(item)
    room_floor = (db.store.state.get("cleared_by_room") or {}).get(room, 0)
    sess_floor = (db.store.state.get("cleared_by_session") or {}).get(f"{room}:{sid}", 0)
    return item.get("display_seq", item.get("seq", 0)) >= max(global_floor, room_floor, sess_floor)


def visible_items() -> list[dict]:
    _ensure_state(db.store.state)
    return [i for i in db.store.state["items"] if is_visible(i)]


def touch_display(item: dict) -> None:
    """비우기 전에 만들어진 pending이 비운 뒤 답변되면 화면에 보이게 한다."""
    _ensure_state(db.store.state)
    item["display_seq"] = db.store.state["next_seq"]
    db.store.state["next_seq"] += 1


def mark_changed(item: dict) -> None:
    """바뀐 항목을 증분 피드(after_seq)로 받는 화면에도 내려보낸다. 비운 항목은 되살리지 않는다(안건 대화는 비워도 보인다)."""
    if is_visible(item) or item.get("agenda_id"):
        touch_display(item)


def visible_agendas(room: Optional[str] = None) -> list[dict]:
    """목록에 표시할 안건. 숨김(soft delete) 안건은 데이터만 보존한다.

    room이 주어지면 그 방 안건만(방 없는 옛 안건은 기본 방 소속).
    """
    _ensure_state(db.store.state)
    out = [a for a in db.store.state["agendas"] if not a.get("hidden")]
    if room is not None:
        out = [a for a in out if item_room(a) == normalize_room(room)]
    return out


def find_agenda(agenda_id: Optional[str]) -> Optional[dict]:
    if not agenda_id:
        return None
    _ensure_state(db.store.state)
    return next((a for a in db.store.state["agendas"]
                 if a["id"] == agenda_id and not a.get("hidden")), None)


def set_agenda_status(agenda: Optional[dict], status: str,
                      meeting_id: Optional[str] = None) -> None:
    if agenda is None:
        return
    agenda["status"] = status
    if meeting_id:
        agenda["meeting_id"] = meeting_id
    agenda["updated_at"] = now_iso()


def claim_wait_seconds() -> float:
    try:
        return float(env("CLAIM_WAIT_SECONDS", "60"))
    except ValueError:
        return 60.0


def queue_turn(meeting: dict, turn_index: int, message: str) -> dict:
    """순서제(round) 전용: 다음 차례 비서에게 턴 큐잉."""
    participants = meeting["participants"]
    assignee = participants[(turn_index - 1) % len(participants)]
    item = new_item(
        message=message,
        source=assignee,
        status="pending",
        mode="round",
        meeting_id=meeting["meeting_id"],
        topic=meeting["topic"],
        turn_index=turn_index,
        meeting_turns=meeting["meeting_turns"],
        participants=participants,
        target=meeting.get("target"),
        agenda_id=meeting.get("agenda_id"),
        room=item_room(meeting),
        session_id=item_session_id(meeting),
    )
    db.store.state["items"].append(item)
    return item


def has_pending(meeting_id: str, source: str) -> bool:
    return any(
        i["meeting_id"] == meeting_id
        and i["source"] == source
        and i["status"] == "pending"
        for i in db.store.state["items"]
    )


def queue_free(meeting: dict, message: str, mentioned: list[str]) -> list[dict]:
    """자유 토론: 선택된 비서 전원에게 전달 (이미 pending 있으면 지목만 갱신)."""
    created = []
    for agent in meeting["participants"]:
        if has_pending(meeting["meeting_id"], agent):
            if agent in mentioned:
                for i in db.store.state["items"]:
                    if (
                        i["meeting_id"] == meeting["meeting_id"]
                        and i["source"] == agent
                        and i["status"] == "pending"
                    ):
                        i["mentioned"] = sorted(set(i.get("mentioned", [])) | {agent})
            continue
        item = new_item(
            message=message,
            source=agent,
            status="pending",
            mode="free",
            mentioned=[agent] if agent in mentioned else [],
            meeting_id=meeting["meeting_id"],
            topic=meeting["topic"],
            turn_index=meeting.get("speech_count", 0) + 1,
            meeting_turns=meeting["meeting_turns"],
            participants=meeting["participants"],
            target=meeting.get("target"),
            agenda_id=meeting.get("agenda_id"),
            room=item_room(meeting),
            session_id=item_session_id(meeting),
        )
        db.store.state["items"].append(item)
        created.append(item)
    return created


def queue_mentioned(meeting: Optional[dict], mentioned: list[str],
                    prompt: str) -> list[dict]:
    """@지목 호출: 차례와 관계없이 지목받은 비서에게 pending 호출을 만든다.

    이미 pending이 있으면 새로 만들지 않고 지목 표시만 갱신한다.
    meeting이 None이면 회의 밖 단독 호출로 만든다.
    """
    created = []
    meeting_id = meeting["meeting_id"] if meeting else None
    for agent in mentioned:
        existing = [
            i for i in db.store.state["items"]
            if i["meeting_id"] == meeting_id
            and i["source"] == agent
            and i["status"] == "pending"
        ]
        if existing:
            for i in existing:
                i["mentioned"] = sorted(set(i.get("mentioned", [])) | {agent})
            continue
        item = new_item(
            message=prompt,
            source=agent,
            status="pending",
            mode=meeting.get("mode", "free") if meeting else "free",
            mentioned=[agent],
            meeting_id=meeting_id,
            topic=meeting["topic"] if meeting else None,
            turn_index=(meeting.get("speech_count", 0) + 1) if meeting else None,
            meeting_turns=meeting["meeting_turns"] if meeting else None,
            participants=meeting["participants"] if meeting else [agent],
            target=meeting.get("target") if meeting else None,
            agenda_id=meeting.get("agenda_id") if meeting else None,
            room=item_room(meeting),
            session_id=item_session_id(meeting),
        )
        db.store.state["items"].append(item)
        created.append(item)
    return created


def free_prompt(meeting: dict, context: str) -> str:
    return (
        f"[자유 토론 발언 {meeting.get('speech_count', 0)}/{meeting['meeting_turns']}] "
        f"주제: {meeting['topic']}\n{context}\n"
        "규칙: 할 말이 있으면 먼저 POST /api/chat/claim 으로 손을 드세요. "
        "발언권 큐 맨 앞이거나 지목(@비서)받았을 때 발언할 수 있습니다. "
        "할 말이 없으면 pass=true로 패스하세요. "
        "발언할 때는 직전 의견에 무엇을 보태는지와 결론 후보 한 줄을 함께 제시하세요. "
        "합의에 도달하면 consensus=true를 보내고, 회의 종료 후 결론 카드"
        "(POST /api/chat/conclusion)를 남기세요."
    )


def end_meeting(meeting: dict, consensus: bool = False) -> None:
    meeting["ended"] = True
    set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                      meeting["meeting_id"])
    if consensus:
        meeting["consensus"] = True
    meeting["claim_queue"] = []
    # 남은 pending은 패스 처리로 정리
    for i in db.store.state["items"]:
        if i["meeting_id"] == meeting["meeting_id"] and i["status"] == "pending":
            i["status"] = "done"
            i["passed"] = True
            i["replied_at"] = now_iso()
            mark_changed(i)
