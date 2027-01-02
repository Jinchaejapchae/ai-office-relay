"""서버가 직접 모델 API로 답하는 비서(API 키를 넣었을 때만)."""

import re
import threading
from typing import Optional

import httpx

import db
from agents_api import chat_claim, chat_reply, recent_context
from auth import dynamic_rooms
from common import env, find_mentions, item_room
from schemas import ClaimIn, ReplyIn

CLOUD_SENSITIVE_RE = re.compile(
    r"(메일|이메일|전송|결제|송금|이체|구매|삭제|지워|게시|포스팅|예약|비밀번호|패스워드|토큰|api\s*키|계좌|주민번호)",
    re.IGNORECASE,
)
CLOUD_PERSONAS = {
    "gemini": "제미나이(Gemini). 맡은 일은 자료 찾기와 요약, 긴 문서와 영상 살펴보기, 다른 비서의 답 검토",
    "antigravity": "안티그래비티(Antigravity). 맡은 일은 빠른 조율, 구현 아이디어 정리, 기술 검토",
}


class CloudResponder:
    """24/7 in-process cloud responder for agents configured in CLOUD_AGENTS when GEMINI_API_KEY is set."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_flight: set[str] = set()
        self.last_error: Optional[str] = None
        self.last_model: Optional[str] = None

    def enabled_agents(self) -> list[str]:
        if not env("GEMINI_API_KEY"):
            return []
        raw = env("CLOUD_AGENTS", "gemini,antigravity")
        return [a.strip() for a in raw.split(",") if a.strip() in CLOUD_PERSONAS]

    def trigger(self) -> None:
        agents = self.enabled_agents()
        if not agents:
            return
        threading.Thread(target=self._dispatch, args=(agents,), daemon=True).start()

    def _dispatch(self, agents: list[str]) -> None:
        to_run: list[tuple[str, dict]] = []
        with db.store.lock:
            for item in db.store.state["items"]:
                if item.get("status") != "pending":
                    continue
                # 서버 API 키로 답하는 클라우드 응답자는 기본 방과
                # 환경변수로 설정한 방까지만. 동적 발급 방은 각자
                # 비서 세션이 답한다(남의 방에 서버 키로 답하지 않음).
                if item_room(item) in dynamic_rooms():
                    continue
                src = item.get("source")
                if src not in agents:
                    continue
                item_id = item.get("id") or ""
                with self._lock:
                    if item_id in self._in_flight:
                        continue
                    self._in_flight.add(item_id)
                to_run.append((src, dict(item)))
        for src, item in to_run:
            t = threading.Thread(target=self._handle_one, args=(src, item), daemon=True)
            t.start()

    def _model_candidates(self) -> list[str]:
        custom = env("CLOUD_GEMINI_MODEL")
        base = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"]
        if custom and custom not in base:
            return [custom, *base]
        if custom:
            return [custom, *[m for m in base if m != custom]]
        return base

    def _call_gemini(self, source: str, item: dict, ctx_lines: list[str]) -> Optional[str]:
        api_key = env("GEMINI_API_KEY")
        if not api_key:
            return None
        system = (
            f"너는 AI 비서실에 참여 중인 비서 '{CLOUD_PERSONAS[source]}'이다.\n"
            "규칙: 1) 한국어로 짧고 다정하게(2~4문장) 답하고 근거를 짧게 적어라. "
            "2) 메일·결제·삭제·게시·예약·민감 정보 요청은 절대 자동 실행하지 말고 사용자 확인을 요청해라. "
            "3) 코드블록으로 전체를 감싸지 말고 채팅방에 바로 올릴 자연스러운 문장으로 답해라."
        )
        parts = []
        if ctx_lines:
            parts.append("최근 대화:\n" + "\n".join(ctx_lines[-6:]))
        if item.get("topic"):
            parts.append(f"회의 주제: {item['topic']}")
        parts.append("답할 내용:\n" + str(item.get("message") or ""))
        user_prompt = "\n\n".join(parts)
        for model in self._model_candidates():
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                with httpx.Client(timeout=30.0) as hc:
                    resp = hc.post(
                        url,
                        headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                        json={
                            "systemInstruction": {"parts": [{"text": system}]},
                            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
                        },
                    )
                if resp.status_code != 200:
                    err = f"{source}/{model}: HTTP {resp.status_code}"
                    self.last_error = err
                    print(f"[cloud-responder] {err}: {resp.text[:180]}", flush=True)
                    continue
                data = resp.json()
                cands = data.get("candidates") or [{}]
                p_list = (cands[0].get("content") or {}).get("parts") or []
                text = "".join(str(x.get("text") or "") for x in p_list if not x.get("thought")).strip()
                if text:
                    self.last_model = model
                    self.last_error = None
                    return text[:1500]
            except Exception as exc:
                self.last_error = f"{source}/{model}: {type(exc).__name__}"
                print(f"[cloud-responder] {self.last_error}: {exc}", flush=True)
        return None

    def _handle_one(self, source: str, item: dict) -> None:
        item_id = item["id"]
        try:
            msg = str(item.get("message") or "")
            mentioned = find_mentions(msg)
            if mentioned and source not in mentioned and source not in (item.get("mentioned") or []):
                chat_reply(ReplyIn(id=item_id, **{"pass": True}), ident={"room": None, "role": "admin", "source": None})
                return
            if CLOUD_SENSITIVE_RE.search(msg):
                chat_reply(ReplyIn(
                    id=item_id,
                    reply="메일·결제·삭제·게시·예약이나 민감 정보가 포함된 요청은 바로 실행하지 않아요. 진행해도 괜찮을지 한 번만 확인해 주세요! (근거: 비서실 안전 규칙)",
                ), ident={"room": None, "role": "admin", "source": None})
                return
            if item.get("meeting_id") and item.get("mode") == "free":
                try:
                    claim = chat_claim(ClaimIn(meeting_id=item["meeting_id"], source=source), ident={"room": None, "role": "admin", "source": None})
                    if claim.get("position", 1) > 1 and source not in (item.get("mentioned") or []):
                        # Wait cleanly until position 1 finishes and triggers next dispatch.
                        return
                except Exception as exc:
                    self.last_error = f"{source}/claim: {exc}"
                    return
            ctx = recent_context(agenda_id=item.get("agenda_id"), room=item_room(item))
            ctx_lines = [f"- {c.get('name', '?')}: {str(c.get('text') or '')[:180]}" for c in ctx]
            reply_text = self._call_gemini(source, item, ctx_lines)
            if reply_text:
                chat_reply(ReplyIn(id=item_id, reply=reply_text), ident={"room": None, "role": "admin", "source": None})
        except Exception as exc:
            self.last_error = f"{source}/handle: {type(exc).__name__}: {str(exc)[:120]}"
            print(f"[cloud-responder] {self.last_error}", flush=True)
        finally:
            with self._lock:
                self._in_flight.discard(item_id)


cloud_responder = CloudResponder()
db.on_change.append(cloud_responder.trigger)
