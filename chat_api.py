"""대표님이 앱에서 부르는 API: 보내기, 이어 가기, 끝내기, 멈추기, 읽음, 비우기, 요약."""

import time
import uuid
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException

import db
from attachments import attachment_context
from auth import (
    identity_locked_room, rate_limit, require_owner_identity, require_session_or_api_key,
    room_for_identity,
)
from common import (
    AGENTS, DEFAULT_TURNS, KST, MAX_TURNS, NAMES, find_mentions, item_room, item_session_id,
    normalize_session_id, now_iso,
)
from conversation import (
    end_meeting, find_agenda, free_prompt, new_item, queue_free, queue_mentioned, queue_turn,
    quote_context, resolve_attachments, resolve_reply, set_agenda_status, touch_display,
    visible_items,
)
from schemas import AckIn, CancelIn, EndIn, ExtendIn, SendIn
from sessions import touch_session
from storage import _ensure_state

router = APIRouter()


@router.post("/api/chat/send", dependencies=[Depends(rate_limit)])
def chat_send(body: SendIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    locked = identity_locked_room(email)
    eff_room = room_for_identity(
        email, body.room if "room" in body.model_fields_set else None)
    with db.store.lock:
        _ensure_state(db.store.state)
        message = body.message.strip() or "(첨부 파일)"
        # 대표님 개입: 진행 중 회의에 끼어들기
        if body.meeting_id:
            meeting = db.store.state["meetings"].get(body.meeting_id)
            if meeting is None:
                raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
            if locked is not None and item_room(meeting) != locked:
                raise HTTPException(status_code=403, detail="다른 방의 회의입니다")
            reply_to, reply_quote = resolve_reply(body.reply_to,
                                                  room=item_room(meeting))
            attached = resolve_attachments(body.attachments,
                                           room=item_room(meeting))
            # 중간 합류: 개입 시 선택된 참가자 토글과 @지목된 비서를
            # 진행 중 회의 참가자로 추가한다 (기존 참가자는 유지).
            # participants를 명시하지 않은 개입은 기본값으로 기존 회의를
            # 오염시키지 않도록 @지목만 합류시킨다.
            selected = (list(body.participants)
                        if "participants" in body.model_fields_set else [])
            wanted = list(dict.fromkeys(
                selected + find_mentions(body.message)))
            added_participants = [a for a in wanted
                                  if a not in meeting["participants"]]
            meeting["participants"] = (list(meeting["participants"])
                                       + added_participants)
            mentioned = [a for a in find_mentions(body.message)
                         if a in meeting["participants"]]
            db.store.state["items"].append(
                new_item(
                    message=message, source="web", status="done", acked=True,
                    mode=meeting.get("mode", "free"), mentioned=mentioned,
                    meeting_id=meeting["meeting_id"], topic=meeting["topic"],
                    meeting_turns=meeting["meeting_turns"],
                    participants=meeting["participants"],
                    target=meeting.get("target"),
                    reply_to=reply_to, reply_quote=reply_quote,
                    agenda_id=meeting.get("agenda_id"),
                    attachments=attached,
                    room=item_room(meeting),
                    session_id=item_session_id(meeting),
                    sender_name=(body.sender_name or "").strip() or None,
                )
            )
            touch_session(item_room(meeting), item_session_id(meeting))
            meeting["ended"] = False
            set_agenda_status(find_agenda(meeting.get("agenda_id")), "active",
                              meeting["meeting_id"])
            meeting["last_speaker"] = None  # 대표님 개입 후 연속 발언 제한 해제
            meeting["passes"] = []
            meeting["mentioned"] = mentioned
            meeting["delegation_cycles"] = 0
            meeting["delegated_by"] = None
            meeting["delegated_targets"] = []
            meeting["last_activity"] = time.time()
            if body.mention_only:
                meeting["mention_only"] = True
            if meeting.get("mention_only"):
                called = list(dict.fromkeys(mentioned)) if mentioned else ["muse"]
                for a in called:
                    if a not in meeting["participants"]:
                        meeting["participants"].append(a)
                meeting["mentioned"] = list(called)
                queue_mentioned(
                    meeting,
                    called,
                    f"대표님: {message}" + quote_context(reply_quote)
                    + attachment_context(attached),
                )
            elif meeting.get("mode") == "free":
                queue_free(meeting, free_prompt(
                    meeting, f"대표님: {message}" + quote_context(reply_quote)
                    + attachment_context(attached)),
                    mentioned)
            elif mentioned:
                # 순서제 회의에서도 대표님 @지목은 차례와 관계없이 바로 호출한다
                queue_mentioned(meeting, mentioned, (
                    f"대표님이 회의 중 직접 지목했습니다: {message}"
                    + quote_context(reply_quote)
                    + attachment_context(attached)
                    + "\n차례를 기다리지 말고 바로 답해 주세요. "
                    "합의에 도달하면 consensus=true를 보내세요."
                ))
            db.store.save()
            return {"meeting_id": meeting["meeting_id"], "interjected": True,
                    "mentioned": mentioned, "reply_to": reply_to,
                    "participants": list(meeting["participants"]),
                    "added_participants": added_participants,
                    "agenda_id": meeting.get("agenda_id")}

        reply_to, reply_quote = resolve_reply(body.reply_to, room=eff_room)
        attached = resolve_attachments(body.attachments, room=eff_room)
        agenda = None
        if body.agenda_id:
            agenda = find_agenda(body.agenda_id)
            if agenda is None:
                raise HTTPException(status_code=404, detail="안건을 찾을 수 없음")
            if item_room(agenda) != eff_room:
                raise HTTPException(status_code=403, detail="다른 방의 안건입니다")
        participants = list(dict.fromkeys(body.participants))
        if body.target:
            participants = [body.target]
        invitees = []
        if agenda and not body.target:
            invitees = [a for a in agenda.get("invitees", [])
                        if a in AGENTS]
            participants = list(dict.fromkeys(participants + invitees))
        turns = body.meeting_turns or DEFAULT_TURNS[body.mode]
        meeting_id = uuid.uuid4().hex
        mentioned = [a for a in find_mentions(body.message) if a in participants]
        # 초대 비서는 @지목받은 것으로 전달돼 바로 합류한다
        mentioned = list(dict.fromkeys(mentioned + invitees))
        meeting = {
            "meeting_id": meeting_id,
            "topic": message,
            "participants": participants,
            "mode": body.mode,
            "meeting_turns": turns,
            "target": body.target,
            "ended": False,
            "consensus": False,
            "speech_count": 0,
            "last_speaker": None,
            "passes": [],
            "claim_queue": [],
            "mentioned": mentioned,
            "last_activity": time.time(),
            "conclusion_id": None,
            "agenda_id": agenda["id"] if agenda else None,
            "agenda_title": agenda["title"] if agenda else None,
            "room": eff_room,
            "session_id": normalize_session_id(body.session_id),
            "mention_only": bool(body.mention_only),
            "delegation_cycles": 0,
            "seq": db.store.state["next_seq"],
        }
        touch_session(meeting["room"], meeting["session_id"], first_message=message)
        set_agenda_status(agenda, "active", meeting_id)
        db.store.state["meetings"][meeting_id] = meeting
        db.store.state["items"].append(
            new_item(
                message=message, source="web", status="done", acked=True,
                mode=body.mode, mentioned=mentioned,
                meeting_id=meeting_id, topic=message,
                meeting_turns=turns, participants=participants,
                target=body.target,
                reply_to=reply_to, reply_quote=reply_quote,
                agenda_id=agenda["id"] if agenda else None,
                attachments=attached,
                room=meeting["room"],
                session_id=meeting["session_id"],
                sender_name=(body.sender_name or "").strip() or None,
            )
        )
        if body.mode == "free":
            agenda_line = f"\n[안건] {agenda['title']}" if agenda else ""
            if invitees:
                agenda_line += "\n[초대] " + " ".join(
                    f"@{NAMES[a]}" for a in invitees) + " 님, 이 안건 회의에 초대됐습니다. 바로 합류해 주세요."
            if body.mention_only:
                explicit = [body.target] if body.target else list(dict.fromkeys(find_mentions(body.message)))
                called = explicit if explicit else ["muse"]
                for a in called:
                    if a not in meeting["participants"]:
                        meeting["participants"].append(a)
                meeting["mentioned"] = list(called)
                created = queue_mentioned(
                    meeting,
                    called,
                    f"대표님 지시: {message}" + agenda_line
                    + quote_context(reply_quote) + attachment_context(attached),
                )
            else:
                created = queue_free(
                    meeting,
                    free_prompt(meeting, f"대표님 지시: {message}"
                                + agenda_line + quote_context(reply_quote)
                                + attachment_context(attached)),
                    mentioned,
                )
            db.store.save()
            return {"meeting_id": meeting_id, "mode": "free",
                    "delivered_to": [i["source"] for i in created],
                    "mentioned": mentioned, "reply_to": reply_to,
                    "agenda_id": agenda["id"] if agenda else None}
        if turns > 1:
            prompt = (
                f"[자동 회의 1/{turns}] 주제: {message}\n"
                f"참가자: {', '.join(participants)}. 첫 의견을 내주세요. "
                "합의에 도달했다고 판단하면 reply와 함께 consensus=true를 보내세요."
            )
        else:
            prompt = message
        if agenda:
            prompt += f"\n[안건] {agenda['title']}"
        if invitees:
            prompt += "\n[초대] " + " ".join(
                f"@{NAMES[a]}" for a in invitees) + " 님, 이 안건 회의에 초대됐습니다."
        prompt += quote_context(reply_quote)
        prompt += attachment_context(attached)
        first = queue_turn(meeting, 1, prompt)
        db.store.save()
    return {"meeting_id": meeting_id, "mode": "round",
            "first_turn_id": first["id"], "assignee": first["source"],
            "reply_to": reply_to,
            "agenda_id": agenda["id"] if agenda else None}


@router.post("/api/chat/extend", dependencies=[Depends(rate_limit)])
def chat_extend(body: ExtendIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    with db.store.lock:
        meeting = db.store.state["meetings"].get(body.meeting_id)
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        locked = identity_locked_room(email)
        if locked is not None and item_room(meeting) != locked:
            raise HTTPException(status_code=403, detail="다른 방의 회의입니다")
        new_total = meeting["meeting_turns"] + body.add_turns
        if new_total > MAX_TURNS:
            raise HTTPException(
                status_code=422, detail=f"회의 턴은 최대 {MAX_TURNS}턴까지입니다"
            )
        meeting["meeting_turns"] = new_total
        for i in db.store.state["items"]:
            if i["meeting_id"] == body.meeting_id:
                i["meeting_turns"] = new_total

        revived = None
        if meeting["ended"] and not meeting["consensus"]:
            meeting["ended"] = False
            set_agenda_status(find_agenda(meeting.get("agenda_id")), "active",
                              meeting["meeting_id"])
            meeting["passes"] = []
            meeting["last_activity"] = time.time()
            if meeting.get("mode") == "free":
                if meeting.get("speech_count", 0) < new_total:
                    created = queue_free(
                        meeting,
                        free_prompt(meeting, "대표님이 토론을 연장했습니다. 결론을 향해 이어가 주세요."),
                        meeting.get("mentioned", []),
                    )
                    revived = created[0] if created else None
                else:
                    meeting["ended"] = True
            else:
                done_turns = [
                    i
                    for i in db.store.state["items"]
                    if i["meeting_id"] == body.meeting_id and i["turn_index"]
                ]
                last = max(done_turns, key=lambda i: i["turn_index"], default=None)
                if last and last["turn_index"] < new_total:
                    next_index = last["turn_index"] + 1
                    prompt = (
                        f"[자동 회의 {next_index}/{new_total}] 주제: {meeting['topic']}\n"
                        f"직전 의견({last['source']}): {last['reply']}\n"
                        "대표님이 회의를 연장했습니다. 결론을 향해 이어가 주세요."
                    )
                    revived = queue_turn(meeting, next_index, prompt)
                else:
                    meeting["ended"] = True
        db.store.save()
    return {
        "ok": True,
        "meeting_turns": new_total,
        "revived_turn_id": revived["id"] if revived else None,
    }


@router.post("/api/chat/end", dependencies=[Depends(rate_limit)])
def chat_end(body: EndIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    """대표님 종료 버튼."""
    with db.store.lock:
        meeting = db.store.state["meetings"].get(body.meeting_id)
        if meeting is None:
            raise HTTPException(status_code=404, detail="회의를 찾을 수 없음")
        locked = identity_locked_room(email)
        if locked is not None and item_room(meeting) != locked:
            raise HTTPException(status_code=403, detail="다른 방의 회의입니다")
        end_meeting(meeting)
        db.store.save()
    return {"ok": True, "meeting_ended": True}


@router.post("/api/chat/cancel", dependencies=[Depends(rate_limit)])
def chat_cancel(body: CancelIn, email: str = Depends(require_session_or_api_key)):
    """대표님 즉시 중지 버튼: 무한 대기 중인 pending 지시를 즉시 취소(패스) 처리."""
    require_owner_identity(email)
    locked = identity_locked_room(email)
    target_ids = set(body.ids or [])
    target_session = normalize_session_id(body.session_id) if body.session_id else None
    cancelled_ids: list[str] = []
    with db.store.lock:
        for item in db.store.state["items"]:
            if item.get("status") != "pending":
                continue
            if locked is not None and item_room(item) != locked:
                continue
            if target_ids:
                if item.get("id") not in target_ids:
                    continue
            elif target_session is not None and item_session_id(item) != target_session:
                continue
            item["status"] = "done"
            item["passed"] = True
            item["cancelled"] = True
            item["replied_at"] = now_iso()
            touch_display(item)
            cancelled_ids.append(item["id"])
            mid = item.get("meeting_id")
            if mid and mid in db.store.state["meetings"]:
                m = db.store.state["meetings"][mid]
                src = item.get("source")
                if isinstance(m.get("claim_queue"), list) and src in m["claim_queue"]:
                    m["claim_queue"] = [x for x in m["claim_queue"] if x != src]
                if isinstance(m.get("mentioned"), list) and src in m["mentioned"]:
                    m["mentioned"] = [x for x in m["mentioned"] if x != src]
        if cancelled_ids:
            db.store.save()
    return {"ok": True, "cancelled": len(cancelled_ids), "ids": cancelled_ids}


@router.post("/api/chat/ack", dependencies=[Depends(rate_limit)])
def chat_ack(body: AckIn, email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    ids = set(body.ids)
    if not ids:
        return {"ok": True}
    locked = identity_locked_room(email)
    with db.store.lock:
        changed = False
        for i in db.store.state["items"]:
            if locked is not None and item_room(i) != locked:
                continue
            if i["id"] in ids and not i.get("acked"):
                i["acked"] = True
                changed = True
        if changed:
            db.store.save(notify=False)
    return {"ok": True}


@router.post("/api/chat/clear", dependencies=[Depends(rate_limit)])
def chat_clear(
    room: Optional[str] = None,
    session_id: Optional[str] = None,
    email: str = Depends(require_session_or_api_key),
):
    require_owner_identity(email)
    """화면 비우기: 원본은 서버 DB에 보존하고 표시만 숨긴다.

    session_id가 지정되면 해당 세션만 비우고, 아니면 로그인 계정의 방을 비운다.
    """
    with db.store.lock:
        _ensure_state(db.store.state)
        r = room_for_identity(email, room)
        if session_id is not None:
            sid = normalize_session_id(session_id)
            hidden = sum(1 for i in visible_items() if item_room(i) == r and item_session_id(i) == sid)
            db.store.state.setdefault("cleared_by_session", {})[f"{r}:{sid}"] = db.store.state["next_seq"]
        else:
            hidden = sum(1 for i in visible_items() if item_room(i) == r)
            db.store.state.setdefault("cleared_by_room", {})[r] = db.store.state["next_seq"]
        db.store.state["cleared_at"] = now_iso()
        db.store.save()
    return {"ok": True, "hidden_items": hidden,
            "cleared_items": hidden,
            "cleared_at": db.store.state["cleared_at"],
            "total_items": len(db.store.state["items"])}


def _fmt_kst(iso: Optional[str]) -> str:
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(KST).strftime("%Y-%m-%d %H:%M")


def build_transcript(items: list[dict]) -> str:
    """대화 전문을 사람이 읽는 형태로. 요약 요청·저장에 공용."""
    lines = []
    for i in items:
        name = NAMES.get(i["source"], i["source"])
        if i["source"] == "web":
            lines.append(f"{name} ({_fmt_kst(i['created_at'])}): {i['message']}")
            for m in i.get("attachments", []):
                lines.append(f"  [첨부] {m['filename']} ({m['kind']}) {m['url']}")
        elif i.get("kind") == "conclusion" and i.get("conclusion"):
            c = i["conclusion"]
            lines.append(f"결론 카드 ({_fmt_kst(i['created_at'])}): "
                         f"결정 {c.get('decided', [])} / 보류 {c.get('held', [])} / "
                         f"담당 {c.get('owners', {})} / "
                         f"승인 필요 {c.get('approval_needed')}")
        elif i.get("passed"):
            lines.append(f"({name} 패스)")
        elif i.get("reply") or i.get("attachments"):
            label = "요약" if i.get("kind") == "summary" else name
            lines.append(f"{label} ({_fmt_kst(i.get('replied_at'))}): {i.get('reply') or ''}")
            for m in i.get("attachments", []):
                lines.append(f"  [첨부] {m['filename']} ({m['kind']}) {m['url']}")
        # pending(답변 대기)은 전문에서 제외
    return "\n".join(lines)


@router.post("/api/chat/summarize", dependencies=[Depends(rate_limit)])
def chat_summarize(email: str = Depends(require_session_or_api_key)):
    require_owner_identity(email)
    """요약 요청: 대화 전문을 담아 졸리에게 pending으로 전달.

    졸리가 reply로 요약을 보내면 피드에 kind=summary 카드로 표시된다.
    """
    eff_room = room_for_identity(email)
    with db.store.lock:
        existing = next(
            (i for i in db.store.state["items"]
             if i.get("kind") == "summary" and i["status"] == "pending"
             and item_room(i) == eff_room),
            None,
        )
        if existing:
            return {"ok": True, "duplicate": True, "id": existing["id"]}
        transcript = build_transcript(
            [i for i in visible_items()
             if i.get("kind") != "summary" and item_room(i) == eff_room]
        )
        if not transcript.strip():
            raise HTTPException(status_code=422, detail="요약할 대화가 없습니다")
        if len(transcript) > 60000:
            transcript = "(앞부분 생략)\n" + transcript[-60000:]
        prompt = (
            "[요약 요청] 아래 AI 비서실 대화 전문을 한국어로 깔끔하게 요약해 주세요.\n"
            "형식(마크다운): ## 핵심 요약 / ## 결정·합의 사항 / ## 할 일 / "
            "## 쟁점·미결 사항. 해당 없는 항목은 생략하세요.\n\n"
            f"--- 대화 전문 ---\n{transcript}"
        )
        item = new_item(
            message=prompt, source="muse", kind="summary", status="pending",
            mentioned=["muse"], participants=["muse"], target="muse",
            topic="대화 요약", room=eff_room,
        )
        db.store.state["items"].append(item)
        db.store.save()
    return {"ok": True, "duplicate": False, "id": item["id"]}
