"""Pydantic 请求/响应模型。"""

from typing import Any, Literal

from pydantic import BaseModel, Field, StrictInt

# 灯号/通道号允许整数或字符串，内部原样保留
Identifier = int | str

MAX_CUES = 5000
MAX_BRIGHTNESS = 100


class CreateSessionRequest(BaseModel):
    lights: list[Identifier] = Field(
        ..., min_length=2, max_length=8, description="2~8 个互不相同的灯号"
    )
    channels: list[Identifier] = Field(
        ..., min_length=2, max_length=8, description="与灯号同数、互不相同的通道号"
    )


class ResultRequest(BaseModel):
    lights_on: list[Identifier] = Field(
        ..., description="本轮实际亮起的灯号；同号只算一次，异值重传退回"
    )


class RoundOut(BaseModel):
    round_no: int
    lit_channels: list[Any]
    result: list[Any] | None
    recorded_at: str | None


class TicketOut(BaseModel):
    session_id: str
    round_no: int
    lit_channels: list[Any]
    remaining_tickets: int
    note: str | None = None


class SessionOut(BaseModel):
    session_id: str
    lights: list[Any]
    channels: list[Any]
    status: Literal["open", "unique", "contradiction"]
    total_rounds: int
    filled_rounds: int
    candidate_count: int
    mapping: dict[Any, Any] | None = None          # status=unique 时给出
    suspected_bad_round: int | None = None         # 推断出的误记轮（1 起，可能为空）
    rounds: list[RoundOut]


# --------------------------------------------------------------------------- #
# 提示单（cue sheet）
# --------------------------------------------------------------------------- #
class CueEntryInput(BaseModel):
    """单条提示里某盏灯的显式设置：亮度必须是 0~100 的整数。"""

    light: Identifier = Field(..., description="灯号，须为任务已登记且在核定接线内的灯")
    value: StrictInt = Field(..., ge=0, le=MAX_BRIGHTNESS,
                             description="整数亮度 0~100；0 表示该提示让此灯明确熄灭")


class CueCreateRequest(BaseModel):
    title: str | None = Field(None, max_length=200, description="提示名/备注（可选）")
    entries: list[CueEntryInput] = Field(
        default_factory=list, max_length=8,
        description="本条要改的灯设置（稀疏）；未列出的灯沿用此前最近设置，开场前全灭",
    )


class CueEntriesUpsertRequest(BaseModel):
    entries: list[CueEntryInput] = Field(
        ..., min_length=1, max_length=8,
        description="补录/更正的灯设置；同灯号以本次值为准（upsert）",
    )


class CueEntryDeleteRequest(BaseModel):
    light: Identifier = Field(..., description="要删去设置的灯号（按原始类型提交）")


class ChannelLevel(BaseModel):
    """核定接线下一个通道（及其所接灯）的亮度。"""

    channel: Identifier
    light: Identifier | None = None
    brightness: int = Field(..., ge=0, le=MAX_BRIGHTNESS)


class LockRequest(BaseModel):
    """舞监提交“刚查到的整套亮度”。

    支持两种等价形式：
    * ``{"brightness": {"101": 40, "102": 20}}`` —— 通道号字符串 -> 亮度；
    * ``{"brightness": [{"channel": 101, "brightness": 40}, ...]}`` —— 数组形式，
      可保留 int/str 通道号的类型区别。
    必须覆盖核定接线的全部通道；与服务端当前值不一致即 409 退回。
    """

    brightness: dict[str, Any] | list[dict[str, Any]]
    locked_by: str | None = Field(None, max_length=64, description="锁定人标识（可选）")


class WiringPair(BaseModel):
    light: Any
    channel: Any


class EntryOut(BaseModel):
    light: Any
    value: int


class LockInfoOut(BaseModel):
    cue_no: int
    locked_at: str
    locked_by: str | None = None
    snapshot: list[ChannelLevel] = Field(
        ..., description="锁定时固定的整套通道出光（锁定只固定这一条）"
    )


class CueOut(BaseModel):
    session_id: str
    cue_no: int
    title: str | None
    entries: list[EntryOut] = Field(..., description="该提示显式填写的稀疏灯设置")
    created_at: str
    updated_at: str


class CueSheetOut(BaseModel):
    session_id: str
    task_status: Literal["open", "unique", "contradiction"]
    wiring: list[WiringPair] = Field(..., description="开通提示单时固化的核定接线（灯→通道）")
    cue_count: int
    max_cues: int = MAX_CUES
    locked_cue_nos: list[int]
    created_at: str | None = None
    updated_at: str | None = None


class CueListOut(BaseModel):
    session_id: str
    cue_count: int
    max_cues: int = MAX_CUES
    wiring: list[WiringPair]
    cues: list[CueOut]


class EntryDeleteOut(BaseModel):
    session_id: str
    cue_no: int
    light: Any
    removed_value: int | None = Field(
        ..., description="被删设置的原亮度；该提示本就没有此灯设置时为 null（幂等）"
    )


class BrightnessOut(BaseModel):
    """跳到某条提示查到的全场通道亮度（提示单查询的核心返回）。"""

    session_id: str
    cue_no: int
    title: str | None = None
    source: Literal["sheet", "locked"] = Field(
        ..., description="当前出光来源：sheet=按提示单继承计算；locked=该条已锁定，固定为锁定快照"
    )
    locked: bool
    drift: bool = Field(
        False,
        description="已锁定且提示单之后被改动：锁定快照与当前提示单重算值不一致（锁定预览已过期）",
    )
    channels: list[ChannelLevel] = Field(
        ..., description="当前实际出光的全场各通道亮度（锁定时为锁定快照）"
    )
    by_channel: dict[str, int] = Field(
        ..., description="通道号字符串 -> 亮度，可直接作为锁定提交的 brightness"
    )
    sheet_channels: list[ChannelLevel] = Field(
        ..., description="按当前提示单重算的该条亮度（锁定时用于过期比对；未锁定时与 channels 相同）"
    )
    lock: LockInfoOut | None = None
