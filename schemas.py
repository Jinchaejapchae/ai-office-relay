"""API 요청 본문의 모양(pydantic)."""

from typing import Literal, Optional, Union

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from common import DEFAULT_ROOM, MAX_ATTACHMENTS_PER_MESSAGE, MAX_TURNS


class GoogleAuthIn(BaseModel):
    id_token: str


class SendIn(BaseModel):
    message: str = Field(default="", max_length=8000)
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)
    participants: list[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]] = Field(
        default=["muse", "pickle", "rok"], min_length=1
    )
    # free: 자유 토론(발언 수 상한), round: 순서제(턴 수)
    mode: Literal["free", "round"] = "free"
    meeting_turns: Optional[int] = Field(default=None, ge=1, le=MAX_TURNS)
    target: Optional[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]] = None
    # 진행 중 회의에 대표님이 끼어들 때 기존 meeting_id 지정
    meeting_id: Optional[str] = None
    # 말풍선 답글: 원본 메시지 id
    reply_to: Optional[str] = None
    # 회의 시작 시 선택한 안건 id
    agenda_id: Optional[str] = None
    # 방 분리 ID (기본 "lee", 예: "wife")
    room: str = Field(default=DEFAULT_ROOM, max_length=32)
    # 대화 세션 ID (기본 "default")
    session_id: Optional[str] = Field(default=None, max_length=40)
    # 발신자 표시 이름 (비우면 기본 "대표님")
    sender_name: Optional[str] = Field(default=None, max_length=40)
    # True면 @전체 또는 @에이전트로 직접 호출한 비서만 1회 응답하고 자동 연쇄 진행 안 함
    mention_only: bool = False

    @model_validator(mode="after")
    def _message_or_attachment(self):
        if not self.message.strip() and not self.attachments:
            raise ValueError("메시지 또는 첨부 파일이 필요합니다")
        return self


class WaitingTaskIn(BaseModel):
    """비서가 지금 대표님의 승인을 기다리는 작업 하나. 카드 글에 적힌 작업 번호로 찾는다."""
    id: str = Field(pattern=r"^[2-9a-hjkmnp-z]{5}$")
    action: Literal["work", "publish", "merge"]
    scope: str = Field(default="", max_length=200)
    local: bool = False  # 격리 작업 폴더에서 하는 작업


class ReplyIn(BaseModel):
    id: str
    reply: str = Field(default="", max_length=48000)
    reply_to: Optional[str] = None
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)
    consensus: bool = False
    # 자유 토론 패스: 할 말이 없으면 pass=true (reply 비워도 됨)
    pass_: bool = Field(default=False, alias="pass")
    # 이 세션에서 이 비서가 승인을 기다리는 작업 전부. 빈 목록은 "없음", 생략은 "모름"이다.
    waiting: Optional[list[WaitingTaskIn]] = Field(default=None, max_length=4)

    model_config = {"populate_by_name": True}

    @field_validator("waiting", mode="wrap")
    @classmethod
    def _bad_list_must_not_block_the_reply(cls, value, handler):
        try:
            return handler(value)
        except ValidationError:
            return None

    @model_validator(mode="after")
    def _reply_required_unless_pass(self):
        if not self.pass_ and not self.reply.strip() and not self.attachments:
            raise ValueError("패스(pass=true)가 아니면 reply가 필요합니다")
        return self


class ExtendIn(BaseModel):
    meeting_id: str
    add_turns: int = Field(default=4, ge=1, le=MAX_TURNS)


class EndIn(BaseModel):
    meeting_id: str


class CancelIn(BaseModel):
    ids: Optional[list[str]] = None
    session_id: Optional[str] = None


class ClaimIn(BaseModel):
    # meeting_id 또는 item_id 중 하나로 회의 특정
    meeting_id: Optional[str] = None
    item_id: Optional[str] = None
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]


class AckIn(BaseModel):
    ids: list[str] = Field(default_factory=list)


class ConclusionIn(BaseModel):
    """회의 결론 카드. 회의 종료 시 담당 비서가 1장 고정한다."""
    meeting_id: Optional[str] = None
    source: Optional[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]] = None
    decided: list[str] = Field(default_factory=list, max_length=50)
    held: list[str] = Field(default_factory=list, max_length=50)
    owners: dict[str, str] = Field(default_factory=dict)
    approval_needed: Union[bool, str] = False


class AgentMessageIn(BaseModel):
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]
    message: str = Field(default="", max_length=48000)
    reply_to: Optional[str] = None
    session_id: Optional[str] = Field(default=None, max_length=40)
    attachments: list[str] = Field(default_factory=list,
                                   max_length=MAX_ATTACHMENTS_PER_MESSAGE)


class RoomCreateIn(BaseModel):
    room: str = Field(default="", max_length=32)
    owner_email: Optional[str] = Field(default=None, max_length=200)


class RotateKeyIn(BaseModel):
    # legacy: 역할 분리 전 방 키(기본, 하위 호환), owner: 소유자 키, agent: 비서 공용 키
    role: Literal["legacy", "owner", "agent"] = "legacy"


class AgentKeyIn(BaseModel):
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]


class AgentStatusIn(BaseModel):
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]
    status: Literal["ok", "quota_exceeded", "offline"] = "ok"
    reset_at: Optional[str] = Field(default=None, max_length=64)


class UsageCountsIn(BaseModel):
    calls: int = Field(default=0, ge=0, le=10_000_000)
    input_tokens: int = Field(default=0, ge=0, le=10**12)
    output_tokens: int = Field(default=0, ge=0, le=10**12)


class UsageLimitIn(BaseModel):
    window: Literal["five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet",
                    "primary", "secondary", "daily", "monthly", "other"]
    used_percent: float = Field(ge=0, le=100)
    resets_at: Optional[str] = Field(default=None, max_length=64)


class AgentUsageIn(BaseModel):
    source: Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]
    today: UsageCountsIn = Field(default_factory=UsageCountsIn)
    this_month: UsageCountsIn = Field(default_factory=UsageCountsIn)
    limits: list[UsageLimitIn] = Field(default_factory=list, max_length=4)
    limits_at: Optional[str] = Field(default=None, max_length=64)
    # 뮤즈처럼 다른 모델로 답하는 비서: 실제로 쓴 모델의 사용량 줄 이름(그 모델의 한도를 같이 싣는다)
    via: Optional[Literal["claude", "gemini", "antigravity", "gpt"]] = None


class AgendaIn(BaseModel):
    room: Optional[str] = Field(default=None, max_length=32)
    title: str = Field(min_length=1, max_length=300)
    # 안건으로 회의 시작 시 바로 초대할 비서들 (참가자로 켜지고 @지목 전달)
    invitees: list[Literal["muse", "pickle", "rok", "click", "butjjang", "bird", "gemini", "claude", "gpt", "nabdori", "antigravity"]] = Field(default_factory=list)


class AgendaStatusIn(BaseModel):
    id: str
    status: Literal["waiting", "active", "done"]


class AgendaDeleteIn(BaseModel):
    id: str


class SessionCreateIn(BaseModel):
    title: str = Field(default="새 세션", max_length=80)
    room: Optional[str] = Field(default=None, max_length=32)


class SessionRenameIn(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    title: str = Field(min_length=1, max_length=80)
    room: Optional[str] = Field(default=None, max_length=32)


class SessionActivateIn(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    device_id: str = Field(pattern=r"^[A-Za-z0-9-]{8,64}$")
    platform: Literal["mac", "iphone", "android", "web"] = "web"
    room: Optional[str] = Field(default=None, max_length=32)


class CodingModeIn(BaseModel):
    on: bool
    target: Literal["muse_team", "claude", "antigravity"] = "muse_team"
    # 앱이 지시 글 앞에 붙이는 이름이다. 줄바꿈·태그 괄호·HTML은 받지 않는다.
    repo: str = Field(default="", max_length=100, pattern=r"^[^\x00-\x1f\x7f<>\[\]]*$")
    new_project: bool = False
    device_id: str = Field(pattern=r"^[A-Za-z0-9-]{8,64}$")
    platform: Literal["mac", "iphone", "android", "web"] = "web"
    base_rev: Optional[int] = None  # 이 기기가 마지막으로 본 rev
    undo: bool = False  # 사용자가 누른 끄기가 아니라, 답을 못 받은 자기 켜기를 되돌리는 끄기


class SessionDeleteIn(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    room: Optional[str] = Field(default=None, max_length=32)


class SkillInstallIn(BaseModel):
    catalog_id: Optional[str] = Field(default=None, max_length=80)
    github_url: Optional[str] = Field(default=None, max_length=400)
    room: Optional[str] = Field(default=None, max_length=32)


class SkillToggleIn(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    enabled: bool = True
    room: Optional[str] = Field(default=None, max_length=32)
