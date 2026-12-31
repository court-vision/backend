"""
What the AI spend report and the caps editor send and take (services/dime/spend_report.py).

The data platform's dashboard reads `GET /v1/internal/jobs/ai/spend` and writes
`PUT /v1/internal/jobs/ai/caps`, both with the pipeline token. What is said here of a
field or a word is what that side reads beside its type (api/contract.py). Money is in
millionths of a dollar (micros) everywhere except a cap's `monthly_usd`, which is
the dollars typed into the dashboard. Days are UTC, the calendar the monthly caps
reset on.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal, Optional

from pydantic import Field

from cv_core.flows import Words
from schemas.common import ApiModel, BaseRequest, BaseResponse

type AiLine = Annotated[
    Literal["desk", "autopilot", "analyst"],
    Field(description="A line of AI spend, each with a monthly cap"),
    Words({
        "desk": "Dime's chat, its draft room and the user's replies in a check-in",
        "autopilot": "the check-ins Dime starts itself",
        "analyst": "the live rankings' morning reads",
    }),
]
type AiCapLine = Annotated[
    Literal["desk", "autopilot", "analyst", "app"],
    Field(description="What a cap can be set on"),
    Words({
        "desk": "Dime's chat, its draft room and the user's replies in a check-in",
        "autopilot": "the check-ins Dime starts itself",
        "analyst": "the live rankings' morning reads",
        "app": "the whole app's spend, on every line together (migration 0056): a cap only, no ledger row is on it",
    }),
]
type AiFeature = Annotated[
    Literal["chat", "draft", "checkin_reply", "checkin", "analyst", "unlinked"],
    Field(description="What spent a row of the ledger"),
    Words({
        "chat": "a message to Dime on the AI desk",
        "draft": "a note in Dime's draft room (the desk's budget)",
        "checkin_reply": "the user's reply inside a check-in's conversation (the desk's budget)",
        "checkin": "a check-in Dime started itself (the autopilot budget); `detail` is its kind",
        "analyst": "one of the live rankings' analyst reads",
        "unlinked": "desk spend whose turn is gone (a deleted chat) or was never written",
    }),
]


class AiCapView(ApiModel):
    """One cap as it stands: the number in force, what applies with no row, and the row."""

    cap_micros: Optional[int] = Field(None, description="In force; null: no cap of the user's own on this line")
    default_cap_micros: Optional[int] = Field(None, description="What applies with no row; null: none")
    cap_set: bool = Field(False, description="A row from the dashboard sets it")
    updated_at: Optional[datetime] = None
    updated_by: Optional[str] = None


class AiSpendLine(AiCapView):
    """One line's month so far."""

    line: AiLine
    spent_micros: int = Field(..., description="This month, settled turns and reads")
    open_micros: int = Field(..., description="This month, reservations not settled: running now, or died "
                                              "mid-call (counted at their ceiling)")


class AiSpendApp(AiCapView):
    """The whole app's month so far against its cap: every line together."""

    spent_micros: int = Field(..., description="This month on every line, settled")
    open_micros: int = Field(..., description="This month on every line, reservations not settled")


class AiSpendRow(ApiModel):
    """The ledger over the window, summed per UTC day, line, feature, user and team."""

    day: date
    line: AiLine
    feature: AiFeature
    detail: Optional[str] = Field(None, description="A check-in's kind: morning, weekly, pre_lock, night, event")
    user_id: Optional[int] = None
    team_id: Optional[int] = None
    cost_micros: int = Field(..., description="Settled and open together, as the caps count it")
    open_micros: int
    entries: int


class AiUsageRow(ApiModel):
    """What each call's own record says it used, per UTC day, feature and model: the AI
    desk's turns and the analyst's reads. Spend whose record is gone (a deleted chat) or
    never written (an open reservation) is in the ledger only."""

    day: date
    feature: AiFeature
    model: str
    records: int = Field(..., description="Turns, or analyst reads")
    model_calls: int
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    cost_micros: int


class AiUserLine(AiCapView):
    spent_micros: int = Field(..., description="This month, settled and open")


class AiSpendUser(ApiModel):
    """A user on the AI desk's allowlist, or with spend or a cap: their month on each line."""

    user_id: int
    email: str
    allowed: bool = Field(..., description="On AI_AGENT_USER_IDS")
    desk: AiUserLine
    autopilot: AiUserLine


class AiSpendTeam(ApiModel):
    team_id: int
    user_id: int
    name: str


class AiSpendReport(ApiModel):
    as_of: datetime
    month_start: date
    since: date = Field(..., description="First UTC day of the window")
    days: int
    turn_max_micros: int = Field(..., description="What one desk turn or check-in reserves before it starts")
    read_max_micros: int = Field(..., description="What one analyst read reserves before it starts")
    lines: list[AiSpendLine]
    app: AiSpendApp = Field(..., description="The cap on the whole app, over every line")
    rows: list[AiSpendRow]
    usage: list[AiUsageRow]
    users: list[AiSpendUser]
    teams: list[AiSpendTeam]


class AiSpendResp(BaseResponse):
    data: Optional[AiSpendReport] = None


class AiCapReq(BaseRequest):
    """Set a line's monthly cap (no `user_id`), the whole app's (`line` app), or one
    user's on a line; `monthly_usd` null deletes the row, so the environment's number
    applies again."""

    line: AiCapLine
    user_id: Optional[int] = Field(None, ge=1)
    monthly_usd: Optional[Decimal] = Field(None, ge=0, le=1000, max_digits=6, decimal_places=2)
    author: Optional[str] = Field(None, max_length=80)


class AiCapData(AiCapView):
    line: AiCapLine
    user_id: Optional[int] = None


class AiCapResp(BaseResponse):
    data: Optional[AiCapData] = None



# ---- The bill check (services/dime/bill.py) ----

type AiBillState = Annotated[
    Literal["ok", "no_key", "refused", "unavailable", "unreachable"],
    Field(description="Whether Anthropic's bill could be read"),
    Words({
        "ok": "Anthropic answered",
        "no_key": "ANTHROPIC_ADMIN_KEY isn't set on the backend",
        "refused": "Anthropic refused the key (401 or 403): not an Admin key, or revoked",
        "unavailable": "the organization has no Usage and Cost Analytics API (404)",
        "unreachable": "Anthropic didn't answer, or answered with an error of its own",
    }),
]


class AiBillMonth(ApiModel):
    """One calendar month (UTC): what Anthropic bills against what the ledger priced."""

    month: date = Field(..., description="Its first day")
    billed_micros: int = Field(..., description="Anthropic's cost for the whole organization, before credits")
    ours_micros: Optional[int] = Field(None, description="Of it, on this app's API key; null: the key wasn't found")
    ledger_micros: int = Field(..., description="The ledger's settled spend")
    open_micros: int = Field(0, description="The ledger's reservations still open (turns running)")


class AiBillDay(ApiModel):
    day: date
    billed_micros: int
    ours_micros: Optional[int] = None
    ledger_micros: int
    open_micros: int = 0


class AiBillKey(ApiModel):
    """An API key Anthropic billed this month, as its key list names it."""

    api_key_id: Optional[str] = Field(None, description="Null: usage made without a key (the Console)")
    name: Optional[str] = None
    hint: Optional[str] = Field(None, description="Anthropic's partial hint, like sk-ant-api03-R2D...igAA")
    ours: bool = Field(False, description="The key this app sends its model calls with")
    billed_micros: int


class AiBill(ApiModel):
    state: AiBillState
    message: Optional[str] = Field(None, description="Why the check couldn't run, in Anthropic's words when it said")
    read_at: datetime = Field(..., description="When Anthropic was read (answers are kept a few minutes)")
    refreshed_at: Optional[datetime] = Field(
        None, description="Anthropic's data_refreshed_at: its numbers are complete up to here, short after it")
    months: list[AiBillMonth] = Field(default_factory=list, description="Last month, then this month")
    days: list[AiBillDay] = Field(default_factory=list, description="Every UTC day of both months to today")
    keys: list[AiBillKey] = Field(default_factory=list, description="This month, largest first")


class AiBillResp(BaseResponse):
    data: Optional[AiBill] = None
