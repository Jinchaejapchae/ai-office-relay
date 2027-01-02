"""비서(워커)가 부르는 API: 할 일 받기, 맡기, 답하기, 먼저 말하기."""

import time
from collections import defaultdict, deque
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException

import db
from accounts import owner_display_name, room_custom_nickname
from agent_status import agent_status_for, note_agent_presence, set_agent_status
from approvals import record_waiting_tasks
from attachments import attachment_context
from auth import (
    _rate_lock, agent_visible_room, enforce_agent_source, rate_limit, require_agent_identity,
    require_session_or_api_key, room_for_identity,
)
from common import (
    DEFAULT_ROOM, DEFAULT_SESSION_ID, NAMES, find_mentions, item_room, item_session_id,
    normalize_room, normalize_session_id, now_iso,
)
from conversation import (
    _is_waiting_for_user_approval, append_repeat_confirmation, claim_wait_seconds, end_meeting,
    find_agenda, free_prompt, is_repeated_reply, new_item, queue_free,
    queue_mentioned, queue_turn, resolve_attachments, resolve_reply, set_agenda_status,
    touch_display, visible_items,
)
from html_artifacts import offload_reply_html
from push import dispatch_push_notification
from rooms import room_local_exec_policy
from schemas import AgentMessageIn, ClaimIn, ConclusionIn, ReplyIn
from sessions import touch_session, visible_sessions
from skills import room_active_skills

router = APIRouter()


@router.get("/api/chat/signal", dependencies=[Depends(rate_limit)])
def chat_signal(
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"],
    ident: dict = Depends(require_agent_identity),
):
    source = enforce_agent_source(ident, source)
    target_room = agent_visible_room(ident["room"], source)
    count = sum(
        1
        for i in db.store.state["items"]
        if i["source"] == source and i["status"] == "pending"
        and (target_room is None or item_room(i) == target_room)
    )
    note_agent_presence(target_room, source, count > 0)
    return {"has_pending": count > 0, "count": count}


CONTEXT_LIMIT = 20


def recent_context(limit: int = CONTEXT_LIMIT, agenda_id=None, room: Optional[str] = None, session_id: Optional[str] = None) -> list[dict]:
    """최근 대화 맥락. 비서가 직전 발언들을 보고 답할 수 있게 pending에 동봉.

    대표님 지시와 비서 발언(요약 카드 포함)만 담고, 패스·답변 대기는 제외한다.
    """
    target_room = normalize_room(room) if room is not None else None
    target_session = normalize_session_id(session_id) if session_id is not None else None
    messages = []
    for i in visible_items():
        if target_room is not None and item_room(i) != target_room:
            continue
        if target_session is not None and item_session_id(i) != target_session:
            continue
        if agenda_id is not None and i.get("agenda_id") != agenda_id:
            continue
        if i["source"] == "web":
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": "web", "name": room_custom_nickname(item_room(i)) or i.get("sender_name") or NAMES["web"],
                "at": i["created_at"], "text": i["message"],
                "attachments": i.get("attachments", []),
            })
        elif i.get("kind") == "conclusion" and i.get("conclusion"):
            c = i["conclusion"]
            parts = []
            if c.get("decided"):
                parts.append("결정: " + "; ".join(c["decided"]))
            if c.get("held"):
                parts.append("보류: " + "; ".join(c["held"]))
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": i["source"], "name": "결론 카드",
                "at": i["created_at"], "text": " / ".join(parts),
            })
        elif i.get("reply") or i.get("attachments"):
            messages.append({
                "id": i["id"], "reply_to": i.get("reply_to"),
                "source": i["source"],
                "name": "요약" if i.get("kind") == "summary"
                        else NAMES.get(i["source"], i["source"]),
                "at": i.get("replied_at"), "text": i.get("reply") or "",
                "attachments": i.get("attachments", []),
            })
    return messages[-limit:]


def session_attachments(room: Optional[str] = None, session_id: Optional[str] = None, limit: int = 30) -> list[dict]:
    """해당 방·세션에 업로드된 모든 첨부파일 목록(최신순 최대 limit건, 중복 제거).

    CONTEXT_LIMIT(20개 메시지)을 넘어간 과거 사진·파일도 세션 동안 계속 비서가 찾아볼 수 있게 한다.
    """
    target_room = normalize_room(room) if room is not None else None
    target_session = normalize_session_id(session_id) if session_id is not None else None
    seen: set[str] = set()
    out: list[dict] = []
    for i in visible_items():
        if target_room is not None and item_room(i) != target_room:
            continue
        if target_session is not None and item_session_id(i) != target_session:
            continue
        atts = i.get("attachments") or []
        if not isinstance(atts, list):
            continue
        for att in atts:
            if not isinstance(att, dict):
                continue
            aid = str(att.get("id") or "").strip()
            if not aid or aid in seen:
                continue
            seen.add(aid)
            out.append({
                "id": aid,
                "filename": att.get("filename") or "attachment",
                "content_type": att.get("content_type") or "application/octet-stream",
                "kind": att.get("kind") or "file",
                "size": att.get("size") or 0,
                "url": f"/api/chat/attachment/{aid}",
                "source": i.get("source") or "web",
                "created_at": i.get("replied_at") or i.get("created_at") or "",
            })
    return out[-limit:]


@router.get("/api/chat/session-attachments", dependencies=[Depends(rate_limit)])
def chat_session_attachments(
    room: Optional[str] = None,
    session_id: Optional[str] = None,
    email: str = Depends(require_session_or_api_key),
):
    eff_room = room_for_identity(email, room)
    eff_session = normalize_session_id(session_id) if session_id else DEFAULT_SESSION_ID
    return {
        "ok": True,
        "room": eff_room,
        "session_id": eff_session,
        "attachments": session_attachments(room=eff_room, session_id=eff_session),
    }


@router.get("/api/chat/pending", dependencies=[Depends(rate_limit)])
def chat_pending(
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"],
    ident: dict = Depends(require_agent_identity),
):
    source = enforce_agent_source(ident, source)
    target_room = agent_visible_room(ident["room"], source)
    items = [
        {
            **i,
            "local_exec": room_local_exec_policy(item_room(i)),
            "active_skills": room_active_skills(item_room(i)),
            "owner_name": owner_display_name(item_room(i)),
        }
        for i in db.store.state["items"]
        if i["source"] == source and i["status"] == "pending"
        and (target_room is None or item_room(i) == target_room)
    ]
    note_agent_presence(target_room, source, bool(items))
    # 지목받은 항목 우선
    items.sort(key=lambda i: 0 if source in i.get("mentioned", []) else 1)
    eff_room = item_room(items[0]) if items else (target_room or DEFAULT_ROOM)
    eff_session = item_session_id(items[0]) if items else DEFAULT_SESSION_ID
    return {"items": items, "context": recent_context(
        agenda_id=items[0].get("agenda_id") if items else None,
        room=eff_room,
        session_id=item_session_id(items[0]) if items else None),
        "session_attachments": session_attachments(room=eff_room, session_id=eff_session),
        "sessions": visible_sessions(eff_room)}


@router.post("/api/chat/claim", dependencies=[Depends(rate_limit)])
def chat_claim(body: ClaimIn, ident: dict = Depends(require_agent_identity)):
    """발언권 신청(손들기). 먼저 신청한 순서대로 큐 형성."""
    body.source = enforce_agent_source(ident, body.source)
    room_guard = ident["room"]
    with db.store.lock:
        meeting = None
        if body.meeting_id:
            meeting = db.store.state["meetings"].get(body.meeting_id)
        elif body.item_id:
            item = next((i for i in db.store.state["items"] if i["id"] == body.item_id),
                        None)
            if item:
                meeting = db.store.state["meetings"].get(item["meeting_id"] or "")
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        if room_guard is not None and item_room(meeting) != room_guard:
            raise HTTPException(status_code=403, detail="다른 방의 회의입니다")
        if meeting.get("mode") != "free":
            raise HTTPException(status_code=422, detail="순서제 회의에서는 손들기가 없습니다")
        if meeting["ended"]:
            raise HTTPException(status_code=409, detail="이미 종료된 회의입니다")
        if body.source not in meeting["participants"]:
            raise HTTPException(status_code=403, detail="참가 비서가 아닙니다")
        queue = meeting.setdefault("claim_queue", [])
        if body.source not in queue:
            queue.append(body.source)
        meeting["last_activity"] = time.time()
        db.store.save()
        return {"ok": True, "claim_queue": list(queue),
                "position": queue.index(body.source) + 1}


def _free_reply(body: ReplyIn, item: dict, meeting: dict) -> dict:
    source = item["source"]
    queue = meeting.setdefault("claim_queue", [])
    mentioned = meeting.get("mentioned", [])

    if body.pass_:
        item["status"] = "done"
        item["passed"] = True
        item["replied_at"] = now_iso()
        touch_display(item)
        if source in queue:
            queue.remove(source)
        if source in mentioned:
            mentioned.remove(source)
        passes = meeting.setdefault("passes", [])
        if source not in passes:
            passes.append(source)
        # 마지막 발언자를 제외한 전원이 패스하면 토론 종료
        others = [p for p in meeting["participants"]
                  if p != meeting.get("last_speaker")]
        if others and all(p in passes for p in others) and not queue:
            end_meeting(meeting)
        meeting["last_activity"] = time.time()
        return {"ok": True, "passed": True, "duplicate": False,
                "claim_queue": list(queue),
                "meeting_ended": meeting["ended"]}

    # 연속 발언 차단: 직전 발언자는 다른 발언/대표님 개입 전 재발언 불가
    if (len(meeting["participants"]) > 1
            and meeting.get("last_speaker") == source):
        raise HTTPException(
            status_code=409,
            detail="연속 발언은 허용되지 않습니다. 다른 비서 발언이나 대표님 개입 후 발언하세요",
        )
    # 발언권: 지목 우선 > 손들기 큐 맨 앞 > 큐 비고 대기 시간 경과 시 자유 발언
    # 1:1(참가자 1명)은 손들기 없이 바로 발언
    if len(meeting["participants"]) == 1 or source in mentioned:
        pass  # 지목받으면 큐보다 우선
    elif queue:
        if queue[0] != source:
            raise HTTPException(
                status_code=409,
                detail=f"발언권 대기 중입니다. 현재 차례: {queue[0]}",
            )
    else:
        waited = time.time() - meeting.get("last_activity", 0)
        if waited < claim_wait_seconds():
            raise HTTPException(
                status_code=409,
                detail="먼저 손들기(claim)를 하거나 대기 시간이 지난 뒤 발언하세요",
            )

    item["status"] = "done"
    item["reply"] = body.reply
    item["replied_at"] = now_iso()
    offload_reply_html(item)
    touch_display(item)
    if source in queue:
        queue.remove(source)
    meeting["speech_count"] = meeting.get("speech_count", 0) + 1
    meeting["last_speaker"] = source
    meeting["passes"] = []
    meeting["last_activity"] = time.time()
    if meeting.get("mention_only"):
        if source in mentioned:
            mentioned.remove(source)
        meeting["mentioned"] = list(mentioned)
        repeated = is_repeated_reply(source, body.reply or "", item["id"], room=item_room(item))
        delegated: list[str] = []
        if repeated:
            meeting["delegated_by"] = None
            meeting["delegated_targets"] = []
        elif source == "muse":
            # Lead (Muse) can delegate at most ONCE per user turn to prevent Muse <-> worker ping-pong loops.
            cycles = int(meeting.get("delegation_cycles") or 0)
            if cycles < 1:
                delegated = [a for a in find_mentions(body.reply) if a != "muse"]
            if delegated:
                meeting["delegation_cycles"] = cycles + 1
                for a in delegated:
                    if a not in meeting["participants"]:
                        meeting["participants"].append(a)
                meeting["mentioned"] = list(dict.fromkeys(list(mentioned) + delegated))
                meeting["delegated_by"] = "muse"
                meeting["delegated_targets"] = list(delegated)
                queue_mentioned(
                    meeting,
                    delegated,
                    f"뮤즈(비서실장) 지시: {body.reply}"
                    + attachment_context(item.get("attachments", [])),
                )
            else:
                meeting["delegated_by"] = None
                meeting["delegated_targets"] = []
        elif meeting.get("delegated_by") == "muse":
            # When all workers delegated by Muse finish reporting, wake Muse ONCE to summarize —
            # unless the worker is already waiting for direct user approval (approval card/buttons shown).
            targets = list(meeting.get("delegated_targets") or [])
            still_pending = any(
                i["meeting_id"] == meeting["meeting_id"]
                and i["status"] == "pending"
                and i["source"] in targets
                for i in db.store.state["items"]
            )
            if not still_pending:
                meeting["delegated_by"] = None
                meeting["delegated_targets"] = []
                if not _is_waiting_for_user_approval(body.reply or ""):
                    if "muse" not in meeting["participants"]:
                        meeting["participants"].append("muse")
                    meeting["mentioned"] = list(dict.fromkeys(list(meeting["mentioned"]) + ["muse"]))
                    queue_mentioned(
                        meeting,
                        ["muse"],
                        f"담당 비서({NAMES.get(source, source)}) 보고 완료: {body.reply}\n"
                        "위 보고를 정리해 대표님께 간결하게 보고하거나, 결정이 필요한 사항을 물어봐 주세요. "
                        "불필요하게 @비서 이름을 다시 붙이지 마세요.",
                    )
        return {"ok": True, "passed": False, "duplicate": False,
                "repeated_reply": repeated, "ask_user": False,
                "speech_count": meeting["speech_count"],
                "claim_queue": list(queue), "mentioned": list(meeting["mentioned"]),
                "delegated": delegated,
                "meeting_ended": meeting["ended"]}
    # 발언 속 지목은 다음 발언 우선권으로
    new_mentioned = [a for a in find_mentions(body.reply)
                     if a in meeting["participants"] and a != source]
    meeting["mentioned"] = new_mentioned

    repeated = is_repeated_reply(source, body.reply or "", item["id"], room=item_room(item))
    if repeated:
        end_meeting(meeting)
        append_repeat_confirmation(source, meeting, room=item_room(item))
    elif body.consensus:
        end_meeting(meeting, consensus=True)
    elif meeting["speech_count"] >= meeting["meeting_turns"]:
        end_meeting(meeting)
    else:
        # 후속 발언 기회: 발언자 제외 전원에게 전달
        context = (f"직전 발언({source}): {body.reply}"
                   + attachment_context(item.get("attachments", [])))
        targets = [p for p in meeting["participants"] if p != source] \
            or meeting["participants"]
        saved = meeting["participants"]
        meeting["participants"] = targets
        queue_free(meeting, free_prompt(meeting, context), new_mentioned)
        meeting["participants"] = saved
    return {"ok": True, "passed": False, "duplicate": False,
            "repeated_reply": repeated, "ask_user": repeated,
            "speech_count": meeting["speech_count"],
            "claim_queue": list(queue), "mentioned": new_mentioned,
            "meeting_ended": meeting["ended"]}


@router.post("/api/chat/reply", dependencies=[Depends(rate_limit)])
def chat_reply(body: ReplyIn, ident: dict = Depends(require_agent_identity)):
    room_guard = ident["room"]
    with db.store.lock:
        item = next((i for i in db.store.state["items"] if i["id"] == body.id), None)
        if item is None:
            raise HTTPException(status_code=404, detail="항목을 찾을 수 없음")
        if room_guard is not None and item_room(item) != room_guard:
            raise HTTPException(status_code=403, detail="다른 방의 항목입니다")
        enforce_agent_source(ident, item["source"])
        if (agent_status_for(item_room(item)).get(item["source"]) or {}
                ).get("status") == "quota_exceeded":
            set_agent_status(item_room(item), item["source"], "ok")
        if item["status"] == "done":
            if body.waiting is not None:
                record_waiting_tasks(item, body.waiting)
                db.store.save()
            return {"ok": True, "duplicate": True, "next_turn_id": None}

        if body.reply_to:
            item["reply_to"], item["reply_quote"] = resolve_reply(
                body.reply_to, room=item_room(item))
        if body.attachments:
            item["attachments"] = resolve_attachments(
                body.attachments, room=item_room(item))
        meeting = db.store.state["meetings"].get(item["meeting_id"] or "")
        if meeting and meeting.get("mode") == "free" and not meeting["ended"]:
            result = _free_reply(body, item, meeting)
            record_waiting_tasks(item, body.waiting)
            db.store.save()
            return result

        item["status"] = "done"
        item["reply"] = body.reply
        item["replied_at"] = now_iso()
        record_waiting_tasks(item, body.waiting)
        offload_reply_html(item)
        touch_display(item)

        repeated = is_repeated_reply(item["source"], body.reply or "", item["id"], room=item_room(item))
        next_item = None
        if repeated:
            if meeting and not meeting["ended"]:
                end_meeting(meeting)
            append_repeat_confirmation(item["source"], meeting, room=item_room(item))
        elif meeting and not meeting["ended"]:
            turn_index = item["turn_index"] or 1
            if body.consensus:
                meeting["ended"] = True
                meeting["consensus"] = True
                set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                                  meeting["meeting_id"])
            elif turn_index >= meeting["meeting_turns"]:
                meeting["ended"] = True
                set_agenda_status(find_agenda(meeting.get("agenda_id")), "done",
                                  meeting["meeting_id"])
            else:
                has_pending = any(
                    i["meeting_id"] == meeting["meeting_id"] and i["status"] == "pending"
                    for i in db.store.state["items"]
                )
                if not has_pending:
                    next_index = turn_index + 1
                    prompt = (
                        f"[자동 회의 {next_index}/{meeting['meeting_turns']}] "
                        f"주제: {meeting['topic']}\n"
                        f"직전 의견({item['source']}): {body.reply}\n"
                        "흐름을 이어서 보완·반박·결론을 내주세요. "
                        "직전 의견에 무엇을 보태는지와 결론 후보 한 줄을 함께 제시하세요. "
                        "합의에 도달하면 consensus=true를 보내세요."
                    )
                    next_item = queue_turn(meeting, next_index, prompt)
        db.store.save()
    if not body.pass_ and (body.reply or "").strip():
        dispatch_push_notification(
            room=item_room(item),
            source=item["source"],
            reply_text=body.reply or "",
            item_id=item["id"],
            session_id=item_session_id(item),
        )
    return {
        "ok": True,
        "duplicate": False,
        "repeated_reply": repeated,
        "ask_user": repeated,
        "next_turn_id": next_item["id"] if next_item else None,
        "next_assignee": next_item["source"] if next_item else None,
        "meeting_ended": bool(meeting and meeting["ended"]),
    }


AGENT_MESSAGE_LIMIT_PER_MIN = 5
_agent_message_rate: dict[str, deque] = defaultdict(deque)


def check_agent_message_rate(source: str) -> None:
    """같은 비서의 주도 발언 스팸 방지: 분당 5회."""
    now = time.time()
    with _rate_lock:
        bucket = _agent_message_rate[source]
        while bucket and bucket[0] <= now - 60:
            bucket.popleft()
        if len(bucket) >= AGENT_MESSAGE_LIMIT_PER_MIN:
            retry_after = max(1, int(bucket[0] + 60 - now))
            raise HTTPException(
                status_code=429,
                detail="주도 발언은 분당 5회까지입니다",
                headers={"Retry-After": str(retry_after)},
            )
        bucket.append(now)


@router.post("/api/chat/agent-message", dependencies=[Depends(rate_limit)])
def chat_agent_message(body: AgentMessageIn, ident: dict = Depends(require_agent_identity)):
    """비서 주도 발언. pending이 없어도 먼저 말을 걸 수 있다.

    대표님이 방에서 "대화에 참여해"라고 초대하셨을 때 참여 인사를 남기는 용도.
    진행 중 회의가 있고 발언자가 참가자면 회의 발언으로 연결해 발언 수를
    올리고, 없으면 단독 발언으로 기록한다. 피드에는 기존 reply 말풍선과
    같은 형태로 표시된다.
    """
    body.source = enforce_agent_source(ident, body.source)
    if not body.message.strip() and not body.attachments:
        raise HTTPException(status_code=422, detail="message가 비어 있습니다")
    check_agent_message_rate(body.source)
    with db.store.lock:
        room_guard = agent_visible_room(ident["room"], body.source)
        active = [
            m for m in db.store.state["meetings"].values()
            if not m["ended"] and body.source in m["participants"]
            and (room_guard is None or item_room(m) == room_guard)
        ]
        meeting = max(active, key=lambda m: m.get("last_activity", 0),
                      default=None)
        mentioned = [a for a in find_mentions(body.message) if a != body.source]
        if meeting:
            mentioned = [a for a in mentioned if a in meeting["participants"]]
        eff_room = item_room(meeting) if meeting else (room_guard or DEFAULT_ROOM)
        eff_session = (
            normalize_session_id(body.session_id)
            if body.session_id
            else (item_session_id(meeting) if meeting else DEFAULT_SESSION_ID)
        )
        reply_to, reply_quote = resolve_reply(body.reply_to, room=eff_room)
        attached = resolve_attachments(body.attachments, room=eff_room)
        touch_session(eff_room, eff_session)
        item = new_item(
            message="", source=body.source, status="done",
            room=eff_room,
            session_id=eff_session,
            reply=body.message, replied_at=now_iso(), mentioned=mentioned,
            mode=meeting.get("mode", "free") if meeting else "free",
            meeting_id=meeting["meeting_id"] if meeting else None,
            topic=meeting["topic"] if meeting else None,
            meeting_turns=meeting["meeting_turns"] if meeting else None,
            participants=meeting["participants"] if meeting else [body.source],
            target=meeting.get("target") if meeting else None,
            reply_to=reply_to, reply_quote=reply_quote,
            agenda_id=meeting.get("agenda_id") if meeting else None,
            attachments=attached,
        )
        db.store.state["items"].append(item)
        if (agent_status_for(eff_room).get(body.source) or {}
                ).get("status") == "quota_exceeded":
            set_agent_status(eff_room, body.source, "ok")
        meeting_ended = False
        speech_count = None
        if meeting:
            meeting["speech_count"] = meeting.get("speech_count", 0) + 1
            speech_count = meeting["speech_count"]
            meeting["last_speaker"] = body.source
            meeting["passes"] = []
            meeting["mentioned"] = mentioned
            meeting["last_activity"] = time.time()
            if (meeting.get("mode") == "free"
                    and speech_count >= meeting["meeting_turns"]):
                end_meeting(meeting)
                meeting_ended = True
        if mentioned and not meeting_ended:
            # 비서 발언 속 @지목도 바로 호출로 이어지게 한다
            queue_mentioned(meeting, mentioned, (
                f"{NAMES[body.source]} 님이 지목했습니다:\n{body.message}"
                + attachment_context(attached)
                + "\n바로 답해 주세요."
            ))
        db.store.save()
    if (body.message or "").strip():
        dispatch_push_notification(
            room=item_room(item),
            source=body.source,
            reply_text=body.message,
            item_id=item["id"],
            session_id=item_session_id(item),
        )
    return {"ok": True, "id": item["id"], "reply_to": reply_to,
            "meeting_id": meeting["meeting_id"] if meeting else None,
            "speech_count": speech_count, "meeting_ended": meeting_ended}


@router.post("/api/chat/conclusion", dependencies=[Depends(rate_limit)])
def chat_conclusion(body: ConclusionIn,
                    ident: dict = Depends(require_agent_identity)):
    """회의 결론 카드 기록. 피드 상단에 최신 카드 1장이 고정 표시된다."""
    body.source = enforce_agent_source(ident, body.source)
    locked_room = ident["room"]
    decided = [d.strip() for d in body.decided if d.strip()]
    held = [h.strip() for h in body.held if h.strip()]
    owners = {k.strip(): v.strip() for k, v in body.owners.items()
              if k.strip() and v.strip()}
    if not decided and not held:
        raise HTTPException(status_code=422,
                            detail="결정된 것 또는 보류된 것이 필요합니다")
    with db.store.lock:
        meeting = None
        if body.meeting_id:
            meeting = db.store.state["meetings"].get(body.meeting_id)
            if meeting is None:
                raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
            if (isinstance(locked_room, str)
                    and item_room(meeting) != locked_room):
                raise HTTPException(status_code=403, detail="다른 방의 회의입니다")
        conclusion = {
            "decided": decided,
            "held": held,
            "owners": owners,
            "approval_needed": body.approval_needed,
        }
        item = new_item(
            message="", source=body.source or "muse", kind="conclusion",
            status="done", acked=True, conclusion=conclusion,
            meeting_id=meeting["meeting_id"] if meeting else None,
            topic=meeting["topic"] if meeting else None,
            participants=meeting["participants"] if meeting else [],
            agenda_id=meeting.get("agenda_id") if meeting else None,
            room=(item_room(meeting) if meeting
                  else (locked_room if isinstance(locked_room, str)
                        else DEFAULT_ROOM)),
            session_id=item_session_id(meeting) if meeting else DEFAULT_SESSION_ID,
        )
        db.store.state["items"].append(item)
        if meeting:
            meeting["conclusion_id"] = item["id"]
        db.store.save()
    return {"ok": True, "id": item["id"],
            "latest_conclusion": {"id": item["id"],
                                  "meeting_id": item["meeting_id"],
                                  "source": item["source"],
                                  "created_at": item["created_at"],
                                  **conclusion}}
