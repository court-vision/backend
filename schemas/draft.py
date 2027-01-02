"""Draft Lab schemas: draft sessions and their picks, and the ranked, cap-aware
board (rows + recommendations) those picks are scored against."""

from datetime import date, datetime
from typing import List, Literal, Optional

from pydantic import Field, model_validator

from cv_core.sports import SportKey

from .common import ApiModel, BaseRequest, BaseResponse, CategoryDefResp

OUR_ID = "Our id for the player: the NBA's in basketball (nba.players.id), ESPN's in any other sport"

DraftKind = Literal["live", "manual", "mock", "import"]
DraftStatus = Literal["active", "completed", "abandoned"]
DraftType = Literal["snake", "auction"]
Availability = Literal["likely", "tossup", "gone"]
PickSource = Literal["manual", "espn_sync", "import", "keeper", "mock", "dime"]
# What a client may claim a pick's provenance is. `mock` is missing on purpose:
# it asserts the autopicker made the pick, which the room's undo rules and the
# recap both read, so it is written by the server or not at all. So is `dime`:
# Dime made the pick in the user's mock seat (services/dime/draft.py).
ClientPickSource = Literal["manual", "espn_sync", "import", "keeper"]
MockUntil = Literal["my_turn", "end"]
ScoringFormat = Literal["points", "categories"]
MockStopReason = Literal["my_turn", "end", "pool_exhausted", "cap_blocked"]
# What the mock seats take players by
MockQueue = Literal["adp", "espn_rank", "cv_value"]
# Which of ESPN's two boards a rank or an auction value is read from (services.drafts.draft_market)
RankType = Literal["standard", "roto"]
# What orders the pick cards, and whose projection the pool was valued from
RankSource = Literal["cv", "espn"]
# Whose board a finished room is graded against, and why
GradeBasis = Literal["espn", "cv"]
RoomBasisReason = Literal[
    "espn_league", "league_less_room", "linked_espn_draft", "provider_not_espn", "no_market_snapshot",
]
GradeBasisReason = Literal[RoomBasisReason, "no_auction_values"]
# Whose board orders a room's rows, and why: the same rule, or the caller's own choice
RankBasis = Literal["espn", "cv", "my_team"]
RankBasisReason = Literal[
    "espn_league", "league_less_room", "linked_espn_draft", "caller_chose_cv",
    "caller_chose_my_team", "provider_not_espn", "no_market_snapshot",
]


# ------------------------------- Sessions ------------------------------- #
#                          ------- Incoming -------                          #


class DraftKeeper(ApiModel):
    """One pre-designated keeper. Identity is whatever the client knows; the
    room resolves it the same way a pick is resolved."""

    player_id: Optional[int] = Field(default=None, description=OUR_ID)
    espn_player_id: Optional[int] = None
    name: Optional[str] = None
    round: Optional[int] = Field(default=None, ge=1, description="Round the keeper costs, when the league assigns one")
    overall_pick: Optional[int] = Field(
        default=None,
        description=(
            "Computed on read, ignored on input: the pick this keeper consumes — the caller's "
            "slot in `round`, once the session has a slot and a pick order."
        ),
    )


class DraftSessionCreate(BaseRequest):
    """Everything omitted here is prefilled from the team's synced league.

    `my_slot` is the exception. A room that follows an ESPN draft can go without:
    the draft says which seat is yours on the first INIT. In any other room only
    the user knows.
    """

    team_id: Optional[int] = Field(default=None, ge=1, description="Owned team whose league settings the room uses; omit for generic settings")
    kind: DraftKind = Field(
        default="manual",
        description=(
            "Where the picks come from. `live`: an ESPN draft. With a `team_id` it is that team's own "
            "draft (the team needs a synced ESPN league) and the room is linked to it at once; without "
            "one the room is `league_pending`: it links to the ESPN draft the Draft Tap connects to, "
            "reads that league's settings and adds your team there on the first INIT. `mock`: an ESPN "
            "mock lobby, linked on the first INIT it reconciles with. `manual`: the caller enters every pick."
        ),
    )
    name: Optional[str] = Field(default=None, max_length=80, description="A label of the caller's choosing")
    draft_type: Optional[DraftType] = Field(default=None, description="Defaults to the league's draft type, else snake")
    pick_order: Optional[List[int]] = Field(default=None, description="Provider team ids in first-round order; defaults to the league's")
    my_slot: Optional[int] = Field(default=None, ge=1, description="1-based slot the caller drafts from")
    rounds: Optional[int] = Field(
        default=None, ge=1, le=40,
        description="Defaults to the league's draftable roster spots (starters plus bench, IR excluded), else to those "
                    "of ESPN's default league in the sport (13 in basketball)",
    )
    keepers: List[DraftKeeper] = []
    sport: Optional[SportKey] = Field(
        default=None,
        description="What a room with no team drafts: basketball unless it says. Rejected with a `team_id`, whose "
                    "league has one",
    )
    scoring_format: Optional[ScoringFormat] = Field(
        default=None,
        description=(
            "What a room with no team drafts for: `points` (the default) or `categories`, the "
            "sport's standard ones (the 9-cat in basketball). Rejected with a `team_id` — a room that has a league takes that "
            "league's format, and the team's `scoring_preview` is how that one is overridden."
        ),
    )

    @model_validator(mode="after")
    def _format_only_without_a_team(self) -> "DraftSessionCreate":
        if self.scoring_format is not None and self.team_id is not None:
            raise ValueError(
                "scoring_format is only for a room with no team; a room with one drafts for its "
                "league's format (set the team's scoring_preview to override that)"
            )
        if self.sport is not None and self.team_id is not None:
            raise ValueError("sport is only for a room with no team; a room with one drafts its league's")
        return self


class DraftSessionUpdate(BaseRequest):
    """Partial update — only the fields present are written."""

    status: Optional[DraftStatus] = None
    name: Optional[str] = Field(default=None, max_length=80, description="A label of the caller's choosing; empty clears it")
    espn_league_id: Optional[int] = Field(
        default=None,
        ge=1,
        description=(
            "Link the room to one ESPN draft (a real league's id, or a mock lobby's). Exclusive: "
            "one active room per ESPN draft, so linking to a draft another active room already "
            "follows is refused with that room's id. An explicit null unlinks."
        ),
    )
    draft_type: Optional[DraftType] = None
    pick_order: Optional[List[int]] = None
    my_slot: Optional[int] = Field(default=None, ge=1)
    rounds: Optional[int] = Field(default=None, ge=1, le=40)
    keepers: Optional[List[DraftKeeper]] = None
    punts: Optional[List[str]] = Field(
        default=None,
        max_length=12,
        description=(
            "Category keys this room concedes (e.g. `[\"ft_pct\", \"tov\"]`). Every key must be one "
            "of the league's own rankable categories; a points-scored room has none to punt."
        ),
    )

    @model_validator(mode="after")
    def _at_least_one_field(self) -> "DraftSessionUpdate":
        if not self.model_fields_set:
            raise ValueError("no fields to update")
        return self


class DraftPickCreate(BaseRequest):
    """One pick. The player is identified by whatever the client has; the
    service resolves our id -> ESPN id -> normalized name, in that order."""

    player_id: Optional[int] = Field(default=None, description=OUR_ID)
    espn_player_id: Optional[int] = None
    player_name: Optional[str] = Field(default=None, max_length=255)
    espn_team_id: Optional[int] = Field(
        default=None,
        ge=1,
        description=(
            "The ESPN team that made the pick (an id from `pick_order`), when the pick came from "
            "ESPN. Sets `slot` by lookup rather than by the snake geometry — a traded pick or an "
            "auction pick lands in the seat that actually made it."
        ),
    )
    overall_pick: Optional[int] = Field(default=None, ge=1, description="Defaults to the session's next unused pick")
    by_me: bool = Field(default=False, description="Drafted by the caller (counts against position caps and fills the roster zone)")
    source: ClientPickSource = Field(
        default="manual",
        description=(
            "`keeper` records a pick spent before the draft started (at the pick its round costs): "
            "it leaves the board like any pick but never counts as the draft front — and it is "
            "checked against the session's designated keepers before it is written.\n\n"
            "`mock` is not accepted here: it means the autopicker made the pick, and only the "
            "server may say that."
        ),
    )
    bid: Optional[float] = Field(default=None, ge=0, description="Auction price (v2; ignored by snake drafts)")

    @model_validator(mode="after")
    def _identifies_a_player(self) -> "DraftPickCreate":
        if self.player_id is None and self.espn_player_id is None and not self.player_name:
            raise ValueError("a pick needs player_id, espn_player_id or player_name")
        return self


#                          ------- Outgoing -------                          #


class DraftPickResp(ApiModel):
    overall_pick: int
    round: Optional[int] = Field(default=None, description="1-based round; None for auction drafts")
    slot: Optional[int] = Field(
        default=None,
        description=(
            "1-based seat in pick_order that made the pick: the ESPN team's seat when the pick's "
            "team is known, else derived from the pick number (snake drafts only)"
        ),
    )
    player_id: Optional[int] = Field(default=None, description=OUR_ID + "; null until the pick resolves to one")
    espn_player_id: Optional[int] = None
    espn_team_id: Optional[int] = Field(default=None, description="The ESPN team that made the pick, when ESPN said")
    player_name: Optional[str] = None
    position: Optional[str] = Field(
        default=None, description="His primary position on ESPN (PG, SG, SF, PF or C); null while ESPN's market has no word on him"
    )
    by_me: bool = False
    source: PickSource = "manual"
    bid: Optional[float] = None
    created_at: Optional[datetime] = None


class DraftSessionResp(ApiModel):
    id: int
    sport: SportKey = Field(default="nba", description="What the room drafts: its league's, or the one it was made for")
    team_id: Optional[int] = None
    league_id: Optional[int] = None
    kind: DraftKind
    status: DraftStatus
    name: Optional[str] = None
    espn_league_id: Optional[int] = Field(
        default=None,
        description="The ESPN draft this room follows; null until a mock or league-pending room links to one",
    )
    league_pending: bool = Field(
        default=False,
        description=(
            "A live room started without a team: on the first INIT it adopts the ESPN league the "
            "Draft Tap connected to (settings synced, your team added) and this turns false. Until "
            "then its teams, scoring and rounds are the placeholders it was created with."
        ),
    )
    draft_type: DraftType
    pick_order: List[int] = []
    my_slot: Optional[int] = None
    rounds: Optional[int] = None
    keepers: List[DraftKeeper] = []
    punts: List[str] = Field(
        default=[],
        description="Category keys this room concedes; they weigh 0 in the board's fit column",
    )
    scoring_format: Optional[ScoringFormat] = Field(
        default=None,
        description=(
            "The format a league-less room drafts for; null when the room takes its league's "
            "format instead (or when a league-less room drafts for points, the default)"
        ),
    )
    league_size: Optional[int] = Field(default=None, description="Teams in the draft: len(pick_order) when known")
    keeper_count: Optional[int] = Field(default=None, description="Keepers the league allows, from its draft settings")
    total_picks: Optional[int] = Field(default=None, description="league_size x rounds, when both are known")
    pick_count: int = Field(default=0, description="Picks recorded so far")
    next_overall_pick: int = Field(
        default=1,
        description=(
            "The number a new pick takes by default: the lowest unused one, so an undo is "
            "re-fillable in place. Not necessarily where the draft front is — see my_next_pick."
        ),
    )
    my_next_pick: Optional[int] = Field(
        default=None,
        description=(
            "Next overall pick belonging to my_slot, counted from the draft front rather than "
            "from a hole an undo left (snake drafts with a slot confirmed)"
        ),
    )
    picks_until_my_turn: Optional[int] = Field(
        default=None,
        description="Picks between the draft front and my turn; 0 means I am on the clock",
    )
    picks: List[DraftPickResp] = Field(default=[], description="Populated on the detail route; empty in list responses")
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class DraftSessionResponse(BaseResponse):
    """One draft session."""
    data: Optional[DraftSessionResp] = None


class DraftSessionListResponse(BaseResponse):
    """Every draft session the caller owns, newest first."""
    data: List[DraftSessionResp] = []


class DraftSessionDeleteResponse(BaseResponse):
    """The id of the session that was deleted."""
    data: Optional[int] = None


class DraftPickResponse(BaseResponse):
    """The pick that was just recorded."""
    data: Optional[DraftPickResp] = None


class DraftPickDeleteResponse(BaseResponse):
    """The overall pick number that was undone."""
    data: Optional[int] = None


# ------------------------------ Live sync ------------------------------- #


class DraftInitSyncRequest(BaseRequest):
    """The base64 body of the ESPN draft room's `INIT <base64>` frame.

    The room posts it on every connect, so this endpoint is idempotent: picks it
    already holds are skipped, not re-recorded.
    """

    payload: str = Field(
        min_length=24,
        max_length=1_000_000,
        description="Base64 of the room's INIT snapshot (a leading `INIT ` prefix and whitespace are tolerated)",
    )


class DraftSyncConflict(ApiModel):
    """One INIT pick that disagrees with what the session already has — reported,
    never applied. The fix is a resync (INIT is authoritative) or a manual undo."""

    pick_number: int
    espn_player_id: int
    reason: Literal["pick_number_taken", "player_already_drafted"]
    held_at: Optional[int] = Field(default=None, description="Where the player is already recorded (player_already_drafted)")
    held_espn_player_id: Optional[int] = Field(default=None, description="Who already holds this pick number (pick_number_taken)")
    message: str


class DraftLeagueAdoption(ApiModel):
    """What a league-pending room took from the ESPN draft it connected to."""

    team_id: int = Field(description="Your team in that league, in `usr.teams` — created now unless it already existed")
    league_id: Optional[int] = Field(default=None, description="The synced league row; null if ESPN's settings could not be read")
    espn_league_id: int
    espn_team_id: int
    team_name: str
    league_name: Optional[str] = None
    team_created: bool = Field(description="False when the team was already on your account")


class DraftInitSyncResp(ApiModel):
    session: DraftSessionResp
    espn_league_id: int = Field(description="The ESPN league id decoded from the INIT frame")
    espn_team_id: int = Field(description="The connecting user's ESPN team id (INIT.teamId) — what `by_me` is counted against")
    draft_state: int = Field(description="ESPN's draft state code from the snapshot (0 = not started)")
    draft_type: DraftType
    made: int = Field(description="Picks made in the INIT snapshot")
    inserted: int = Field(description="Picks newly recorded from this INIT")
    skipped: int = Field(description="Picks the session already held (a normal reconnect)")
    conflicts: List[DraftSyncConflict] = []
    warnings: List[str] = Field(default=[], description="Header disagreements on a session that already has picks (not applied)")
    espn_front: int = Field(description="Next pick number to assign — one past the last made pick; what the live path numbers from")
    header_applied: bool = Field(description="Whether pick order / slot / rounds / type were written from INIT (only on an empty session). An empty `my_slot` is filled on any session with the same pick order, and alone it doesn't count here")
    position_limits: dict[str, int] = Field(default={}, description="Hard per-position caps decoded from the room (display; the league's own are authoritative)")
    league_adopted: Optional[DraftLeagueAdoption] = Field(
        default=None,
        description="Set when this INIT turned a league-pending room into a room on a real league (see `session.league_pending`)",
    )
    league_adoption_error: Optional[str] = Field(
        default=None,
        description=(
            "Why a league-pending room could not adopt its league this time (ESPN unreachable, a "
            "private league with no ESPN connection on the account, …). Picks still sync; the room "
            "keeps its placeholder settings and tries again on the next connect."
        ),
    )


class DraftInitSyncResponse(BaseResponse):
    """The reconciled session plus a report of what the INIT changed."""
    data: Optional[DraftInitSyncResp] = None


# ------------------------------- Mock mode ------------------------------- #


class MockAdvanceRequest(BaseRequest):
    """How far to play the draft forward."""

    until: MockUntil = Field(
        default="my_turn",
        description=(
            "`my_turn`: run the other seats up to — not including — your next pick, so the room "
            "lands on the clock at your pick. When you have no turn left, it "
            "runs to the end, which is how a mock finishes on this button alone.\n\n"
            "`end`: run every remaining pick, yours included — the autopicker plays your seat "
            "exactly as it plays the others, and those picks are recorded as yours."
        ),
    )


class MockAdvanceResp(ApiModel):
    """What the autopicker did, and the room it left behind."""

    session: DraftSessionResp = Field(
        description=(
            "The room after the advance, with every pick — the newly simulated ones are those "
            "with `from_pick <= overall_pick` (and `< stopped_at`, when the run stopped short)"
        ),
    )
    picks_made: int = Field(description="Picks the autopicker recorded on this call")
    until: MockUntil
    from_pick: int = Field(description="The pick the autopicker started at — the draft front when it was called")
    stopped_at: Optional[int] = Field(
        default=None,
        description=(
            "The first pick the autopicker did not make: your next pick under `my_turn`, or the "
            "pick it could not fill when the pool or a cap stopped it. Null when it ran the "
            "draft out."
        ),
    )
    stopped_reason: MockStopReason = Field(
        description=(
            "`my_turn`/`end`: it reached where it was going. `pool_exhausted`: nothing draftable "
            "was left. `cap_blocked`: players were left, but every one would break the seat on "
            "the clock's hard position caps — the autopicker stops rather than breach one."
        ),
    )
    completed: bool = Field(description="The session auto-completed on this advance")
    fallback: bool = Field(
        description=(
            "The seats drafted by CV value because the season has no market snapshot yet, not "
            "by ESPN's list. True exactly when `market_as_of` is null."
        ),
    )
    market_as_of: Optional[date] = Field(
        default=None, description="Day of the ESPN list the seats drafted from (`drafted_by`)"
    )
    drafted_by: MockQueue = Field(
        description=(
            "What the seats took players by. `adp`: ESPN's average draft position, before opening "
            "night. `espn_rank`: ESPN's rank that morning, in a draft held in season, when ADP is "
            "still the preseason's. `cv_value`: Court Vision's value (`fallback`)."
        ),
    )


class MockAdvanceResponse(BaseResponse):
    """The advanced room."""
    data: Optional[MockAdvanceResp] = None


# --------------------------------- Board --------------------------------- #


class DraftBoardRow(ApiModel):
    player_id: int = Field(
        description=OUR_ID + ": the id terminal panels expect"
    )
    espn_id: Optional[int] = None
    name: str
    team: Optional[str] = Field(
        default=None,
        description=(
            "Current team's abbreviation. In basketball (nba.player_profiles) falling back to last season's "
            "stats team; None when neither knows him (a rookie before his profile syncs)"
        ),
    )
    position: Optional[str] = Field(
        default=None, description="NBA-style position (G, F, C, F-C, ...). Null in any other sport")
    primary_position: Optional[str] = Field(
        default=None,
        description=(
            "ESPN primary position (PG/SG/SF/PF/C, or the sport's own) — what hard position caps are "
            "counted against. In basketball from the market snapshot: None until it carries the player."
        ),
    )
    positions: Optional[List[str]] = Field(
        default=None,
        description=(
            "ESPN lineup slots the player is eligible for, verbatim and authoritative "
            "(a pure centre is simply not F-eligible). None until the market snapshot carries them."
        ),
    )
    injury_status: Optional[str] = Field(
        default=None, description="ESPN injury status (OUT, DAY_TO_DAY, ...); None when active or unknown"
    )
    cv_rank: Optional[int] = Field(
        default=None,
        description=(
            "Rank by CV value over the full pool, picked players included — a pre-draft big "
            "board rank that stays stable (and comparable to market_rank) as picks remove rows. "
            "None for market-only rows, which carry no value to rank."
        ),
    )
    value: Optional[float] = Field(
        default=None,
        description=(
            "League-scored per-game value: fantasy points under the league's weights, or the "
            "fpts-scale category value. None for a market-only row — a player ESPN ranks but "
            "neither a projection nor last season's baseline can value (a rookie, before projections)."
        ),
    )
    value_source: Literal["projection", "baseline", "season", "live", "market"] = Field(
        description=(
            "projection: a per-game projection for the coming season (`meta.projection_source` "
            "says whose). baseline: last season's per-game averages. In a draft held after "
            "opening night (`meta.in_season`) both are blended with this season's games "
            "(`season_gp`). season: nothing projects him and he had no qualifying last season, "
            "so this season's games alone value him (in season only, and only with enough of "
            "them). live: Court Vision's live projection, repriced every morning of the season "
            "(`meta.in_season.live_as_of`): his line in a game he plays from here on, and the "
            "games he is expected to play. market: no stat line at all — the row exists because "
            "ESPN drafts him."
        ),
    )
    board_rank: Optional[int] = Field(
        default=None,
        description=(
            "The row's place on the board `meta.rank_basis` names — ESPN's published rank for "
            "the league's format in an ESPN room, `cv_rank` on Court Vision's board, `room_rank` "
            "on `my_team`. Rows come back in this order. None for a player the basis does not "
            "rank; those trail every ranked row, ordered by the other opinion, and are never "
            "given a number that looks like ESPN's."
        ),
    )
    room_score: Optional[float] = Field(
        default=None,
        description=(
            "Court Vision's value for *this roster*, in season-value points: value over the "
            "league's replacement level, plus what the room's punts add, minus the starts this "
            "roster could not use (lineup congestion). The number the recommendation cards "
            "decompose, on every row it was computed for. None for drafted, cap-blocked and "
            "market-only rows."
        ),
    )
    room_rank: Optional[int] = Field(
        default=None,
        description=(
            "Rank by `room_score` among the players the caller can still draft — the `my_team` "
            "board's order. Like `fit_rank` and unlike `cv_rank`, it moves with every pick."
        ),
    )
    over: Optional[float] = Field(
        default=None,
        description=(
            "In a sport where no lineup slot takes everybody: his season's value over that of the last "
            "starter the league has at his position, before anybody is drafted, which is what `cv_rank` goes "
            "by there. Null in basketball, where it goes by the season's value."
        ),
    )
    season_value: Optional[float] = Field(
        default=None,
        description=(
            "What he is worth over his season, in a sport where a game isn't worth the same to everybody (a "
            "starter's 28 games are not a hitter's 140): `value` over `season_games`, each of a two-way player's "
            "kinds over its own games. Null in basketball."
        ),
    )
    value_season: Optional[str] = Field(
        default=None,
        description=(
            "Set only when a baseline `value` came from an OLDER season than the board's own "
            "previous one, e.g. `2024-25` on a 2026-27 board — a player who missed last season "
            "entirely is valued off the most recent one he played, and that value is a year "
            "staler than every other row. None for everyone valued from last season, and for "
            "projection and market-only rows."
        ),
    )
    last_season_gp: Optional[int] = Field(default=None, description="Games played last season; None for rookies")
    projected_gp: Optional[int] = Field(default=None, description="Projected games this season, when a projection exists")
    season_games: Optional[float] = Field(
        default=None,
        description=(
            "The games Court Vision's value is built on: projected games (65 when nothing projects "
            "him) spread over his team's schedule, with games in the league's fantasy-playoff weeks "
            "counted `meta.playoffs.weight` times and games after the fantasy season not at all, "
            "renormalized so the league-average player keeps his games. Roto counts every game once."
        ),
    )
    playoff_games: Optional[int] = Field(
        default=None,
        description=(
            "Games his current NBA team plays in the league's fantasy-playoff weeks "
            "(`meta.playoffs.weeks`). None when his team or the season calendar is unknown, and "
            "in roto leagues, which have no playoffs."
        ),
    )
    playoff_light_games: Optional[int] = Field(
        default=None,
        description=(
            "Of `playoff_games`, those on light nights — 7 or fewer NBA games — when a "
            "daily-lineup manager can nearly always start him."
        ),
    )
    playoff_games_by_week: Optional[List[int]] = Field(
        default=None, description="`playoff_games` split by playoff week, in `meta.playoffs.weeks` order"
    )
    fpts_avg: Optional[float] = Field(
        default=None,
        description="Per-game fantasy points under the platform default formula (familiar scale, tiebreak); None for market-only rows",
    )
    season_gp: Optional[int] = Field(
        default=None,
        description=(
            "In a draft held after opening night (`meta.in_season`): games he has played this "
            "season, which is how much this season counts in his value. None before opening "
            "night, and for a player who hasn't played."
        ),
    )
    season_fpts_avg: Optional[float] = Field(
        default=None,
        description=(
            "In a draft held after opening night: this season's fantasy points per game under "
            "the platform default formula, unblended (compare `fpts_avg`, the blended line's)."
        ),
    )
    market_rank: Optional[int] = Field(
        default=None,
        description=(
            "ESPN editorial draft rank from the latest snapshot, taken from the board that "
            "matches the league's format — see `meta.market_rank_type`. Falls back to the "
            "points board on snapshots written before the category board was captured. In a "
            "draft held in season with ESPN's ranks stored that morning "
            "(`meta.live_ranks.espn_as_of`), it is that morning's rank instead: the one ESPN's "
            "own room shows today, null for a player ESPN no longer ranks."
        ),
    )
    adp: Optional[float] = Field(
        default=None,
        description=(
            "Average draft position across real ESPN drafts. Unlike `market_rank` this is NOT "
            "format-specific: ESPN publishes one crowd average, sampled from the reference "
            "league's own format (points). A category room should read it as a rough "
            "availability signal, not as its own format's ADP."
        ),
    )
    auction_value: Optional[float] = Field(
        default=None,
        description="ESPN editorial auction value from the same board as `market_rank`",
    )
    market_delta: Optional[int] = Field(
        default=None,
        description="market_rank − cv_rank; positive means the market ranks the player worse than CV does (a bargain)",
    )
    move_1d: Optional[int] = Field(
        default=None,
        description=(
            "In season: places he gained on Court Vision's stored standard board for this "
            "format (`meta.live_ranks.board`) since the previous stored morning "
            "(`meta.live_ranks.day`); negative is a fall. Null when he was not ranked then, when "
            "no board is near enough, and before opening night. A room with scoring of its own "
            "ranks players a little differently: the move is the standard board's."
        ),
    )
    move_7d: Optional[int] = Field(
        default=None,
        description="The same since the stored board about a week back (`meta.live_ranks.week`)",
    )
    rank_reason: Optional[str] = Field(
        default=None,
        description=(
            "In season, on the live projection: one line on why he is ranked where he is this "
            "morning, from what the projection read about him. An absence and when he is "
            "expected back, a note in force, or, for a player who moved at least five places, "
            "the minutes he has been playing lately when they moved the same way. Null when "
            "none of those applies."
        ),
    )
    espn_rank_since: Optional[date] = Field(
        default=None,
        description=(
            "In season: the stored morning ESPN's rank became `market_rank`, so how long ESPN "
            "has left it alone. Null when `market_rank` is the preseason snapshot's."
        ),
    )
    espn_rank_since_first_stored: bool = Field(
        default=False,
        description=(
            "True when ESPN has held the rank since the first morning its ranks were stored: "
            "the rank is at least as old as `espn_rank_since`, and may be older."
        ),
    )
    fit_value: Optional[float] = Field(
        default=None,
        description=(
            "Category leagues only: `value` re-scored for *this* roster — the same per-category z's "
            "weighted by how far the roster trails an average team, with punted categories at zero. "
            "None for points leagues and for rows with no stat line to score."
        ),
    )
    fit_rank: Optional[int] = Field(
        default=None,
        description=(
            "Rank by `fit_value` among the players still available. Unlike `cv_rank` this moves "
            "with every pick — it is a statement about the roster, not about the player."
        ),
    )
    availability: Optional[Availability] = Field(
        default=None,
        description=(
            "Whether the player is likely to survive to the caller's next pick (the pick after "
            "that, when the caller is on the clock): `likely`, `tossup` or `gone`, from the gap "
            "between ADP (or market rank) and that pick, and in season between `market_rank` and "
            "that pick, ADP being the preseason's. None without a confirmed slot or market "
            "data. Deliberately a bucket, not a probability — ESPN publishes a point estimate, "
            "and a percentage would imply a calibration we do not have."
        ),
    )
    cap_blocked: bool = Field(
        default=False,
        description=(
            "Drafting this player would exceed a hard per-position roster cap "
            "(league position_limits vs the caller's current roster). Shown greyed with a CAP badge, never hidden."
        ),
    )

    # Populated for category leagues only (None for points leagues).
    categories: Optional[dict[str, Optional[float]]] = Field(
        default=None,
        description="Per-game value per category; rates are 0-1 fractions (None when the player has no attempts)",
    )
    category_z: Optional[dict[str, float]] = Field(
        default=None,
        description=(
            "Signed contribution per category (positive is always good; TOV is inverted): the "
            "player's expected weekly total, games included, against the league's draftable "
            "cohort, with each category's week-to-week noise in the denominator (G-score). Roto "
            "uses season totals and no noise term."
        ),
    )
    score: Optional[float] = Field(
        default=None, description="Sum of `category_z`; what `value` is mapped from and `cv_rank` is ordered by"
    )


class DraftRosterEntry(ApiModel):
    """A player the caller has drafted, with what the roster zone needs to place
    him: primary position for caps, eligible slots for the lineup, NBA team for
    stacking. The session's picks say when he was taken."""

    player_id: int
    name: str
    team: Optional[str] = None
    primary_position: Optional[str] = None
    positions: Optional[List[str]] = None
    value: Optional[float] = None
    value_source: Literal["projection", "baseline", "season", "live", "market"] = "baseline"
    injury_status: Optional[str] = None
    projected_gp: Optional[int] = Field(default=None, description="As on his board row: projected games this season")
    categories: Optional[dict[str, Optional[float]]] = Field(
        default=None, description="As on his board row: per-game stats in the league's categories. Null in a points league"
    )
    season_value: Optional[float] = Field(default=None, description="As on his board row. Null in basketball")
    season_games: Optional[float] = Field(
        default=None, description="As on his board row: the games `season_value` is over. Null in basketball")


class CategoryNeedResp(ApiModel):
    """One category's standing on the caller's roster, and what fit does about it.

    `need` is in standard deviations of a k-pick sum: positive means the roster
    is *behind* an average team after the same number of picks. It is not a
    probability and does not claim to be one.
    """

    key: str
    label: str
    mine: float = Field(description="Summed per-category z the caller's drafted players hold")
    pace: float = Field(description="What an average team holds after the same number of picks")
    need: float = Field(description="(pace - mine) / spread, clamped to +/-2; positive means behind")
    weight: float = Field(description="What fit multiplies this category by; 0 when punted")
    punted: bool
    my_rank: Optional[int] = Field(
        default=None,
        description=(
            "Where this roster stands in the category among the teams in the draft, 1 = most. "
            "Counted on what the rosters hold right now, unscaled. None until the other seats "
            "can be read (no confirmed slot, or nobody else has drafted)."
        ),
    )
    seats: Optional[int] = Field(
        default=None, description="Teams `my_rank` is out of, the caller included"
    )


class DraftStackResp(ApiModel):
    """Roster players sharing one NBA team's schedule."""

    team: str
    count: int
    player_ids: List[int] = Field(description="The players on that team, best first")


class DraftCongestionResp(ApiModel):
    """Lineup congestion on the caller's roster: starter value that would sit on
    nights more rostered players play than the league can start, measured on
    every week of the calendar the league scores."""

    benched_per_week: float = Field(description="Starter value the roster benches per sampled fantasy week")
    benched_season: float = Field(description="`benched_per_week` scaled to `season_weeks`")
    sample_weeks: List[int] = Field(
        default=[],
        description=(
            "Fantasy week numbers measured — every week the league scores, so the weeks after "
            "its playoffs are left out; empty when no calendar could be read"
        ),
    )
    season_weeks: int = Field(
        default=0,
        description="Weeks `benched_season` covers (the measured weeks); 0 when no calendar could be read",
    )
    slots: int = Field(
        default=0,
        description=(
            "Active lineup slots the matching fills; 0 when the league's slots are unknown, "
            "which zeroes every penalty"
        ),
    )
    stacks: List[DraftStackResp] = Field(
        default=[], description="NBA teams with two or more roster players, largest first"
    )
    no_team: List[int] = Field(
        default=[], description="Roster players with no team on file: never benched, never penalized"
    )
    evaluated: int = Field(
        default=0,
        description=(
            "Candidates the congestion term was measured for: everyone the caller can still "
            "draft, or 0 when there is no lineup or calendar to measure against"
        ),
    )


class DraftedPlayer(ApiModel):
    """One of the caller's drafted players: his id, or the pick that took him when our tables don't
    have him yet."""

    player_id: Optional[int] = None
    pick: Optional[int] = Field(default=None, description="The overall pick; set only without a `player_id`")


class DraftSeatResp(ApiModel):
    """One lineup slot and who fills it."""

    slot: str
    holder: Optional[DraftedPlayer] = Field(default=None, description="None: the slot is open")


class DraftOpenSlotResp(ApiModel):
    slot: str
    count: int


class DraftCapResp(ApiModel):
    """The caller's players at one capped primary position."""

    position: str
    count: int
    limit: int


class DraftLineupResp(ApiModel):
    """The caller's drafted players in the league's lineup, best first at the most specific slot
    each can play. A slot is open only when no arrangement of them fills it."""

    seats: List[DraftSeatResp] = Field(
        description="Every slot but IR, the bench last; empty when the league's lineup is unknown")
    overflow: List[DraftedPlayer] = Field(description="Players no slot is left for")
    open: List[DraftOpenSlotResp] = Field(description="Starting slots still empty, the bench left out")
    caps: List[DraftCapResp] = Field(description="Every position the league caps, in position order")


class DraftPlayoffsResp(ApiModel):
    """The league's fantasy-playoff weeks and how much the CV value weighs them."""

    weeks: List[int] = Field(description="Calendar week numbers of the playoffs, in order")
    rounds: List[List[int]] = Field(default_factory=list, description="The weeks of each playoff round")
    label: str = Field(description="Human label, e.g. `weeks 20-23`")
    source: Literal["league", "espn_default", "yahoo_weeks_assumed"] = Field(
        description=(
            "league: read from the league's synced schedule settings. espn_default: the league "
            "has none (league-less room, unsynced league), so ESPN's default shape — two "
            "two-week rounds ending the week before the NBA's last. yahoo_weeks_assumed: Yahoo's "
            "playoff start week, read as this calendar's week number."
        ),
    )
    weight: float = Field(description="λ: how many regular-season games one playoff-week game counts as")
    weights: List[float] = Field(description="The weights the caller may ask for (`playoff_weight`)")
    games_min: int = Field(description="Fewest playoff-week games any NBA team plays")
    games_max: int = Field(description="Most playoff-week games any NBA team plays")
    games_mean: float = Field(description="Average playoff-week games across the 30 teams")


class DraftInSeasonResp(ApiModel):
    """A draft held after opening night, and what the board valued differently for it."""

    games_from: date = Field(
        description="The first day counted: values and lineup congestion cover the games from here on"
    )
    season_as_of: Optional[date] = Field(
        default=None, description="The newest of this season's stat rows the values were blended with"
    )
    model: str = Field(
        default="season-blend-1",
        description=(
            "What built the values. three-part-1: the live projection, repriced every morning "
            "(skill per minute with a weight per stat, minutes by who is out, a chance for each "
            "game left); a game he misses is charged at the gap to a replacement, and no injury "
            "term is added on top. season-blend-1: the projection blended with this season's "
            "games by `prior_games`, his projected share of the games left; what a board shows "
            "on a morning with no fresh live projection. season-lines-1: in baseball, each player's "
            "season so far and what was projected of him, over the games his team has left"
        ),
    )
    live_as_of: Optional[date] = Field(
        default=None,
        description="The morning of the live projection the board read; null when it is built on the blend",
    )
    live: int = Field(default=0, description="Players valued by the live projection (`value_source` live)")
    prior_games: int = Field(
        description=(
            "On the blend: how many of this season's games the projection (or last season's "
            "line) counts as, so a player with this many games played is valued half on this "
            "season. The live projection weighs each stat on its own instead"
        ),
    )
    blended: int = Field(description="Players whose value took this season's games")
    season_only: int = Field(description="Players valued off this season alone (`value_source` season)")
    injured: int = Field(
        description="Players with an injury flag on today's report, which replaces the market snapshot's flags"
    )
    injured_since_projection: int = Field(
        description=(
            "Of them, those the market snapshot listed healthy and the live projection does not "
            "value: their injury term applies even where their games are projected, since an "
            "October projection couldn't know"
        ),
    )


class DraftLiveRanksResp(ApiModel):
    """The stored daily boards an in-season board's moves and ESPN ranks were read from."""

    board: Literal["points", "categories"] = Field(
        description=(
            "Which of Court Vision's two standard boards the rows' moves are measured on: the "
            "one for this room's format"
        ),
    )
    as_of: Optional[date] = Field(
        default=None,
        description=(
            "The stored board the moves are measured to: this morning's, or the newest within "
            "three days. Null when none is that near, and every move is then null."
        ),
    )
    day: Optional[date] = Field(
        default=None, description="The earlier board `move_1d` is measured from; null when none is near enough"
    )
    week: Optional[date] = Field(
        default=None, description="The earlier board `move_7d` is measured from; null when none is near enough"
    )
    espn_as_of: Optional[date] = Field(
        default=None,
        description=(
            "The morning of ESPN's ranks on the rows (`market_rank`, `auction_value`, "
            "`espn_rank_since`). Null when none is stored within three days: the rows then carry "
            "the preseason snapshot's ranks (`market_as_of`)."
        ),
    )


class DraftBoardMeta(ApiModel):
    season: str                                 # season the board is for, e.g. "2026-27"
    format: str                                 # points | categories
    value_kind: Literal["fpts", "cat_value"]    # what the `value` column measures
    pool_size: int                              # full pool (picked included) — the cv_rank denominator
    available: int                              # rows returned: pool + market-only, minus everyone drafted
    projection_count: int                       # pool rows valued from a projection
    baseline_count: int                         # pool rows valued from last season's baseline
    market_only_count: int = 0                  # rows ESPN ranks that no stat line can value (rookies)
    projections_as_of: Optional[date] = None    # snapshot date of the projections used (None before ESPN publishes)
    projection_source: Optional[Literal["cv", "espn"]] = Field(
        default=None,
        description=(
            "Whose projection the `projection` rows were valued from: `cv` (Court Vision's own — "
            "three seasons of history, ESPN's line and curated adjustments) once the cv-projection "
            "pipeline has published, `espn` until then. None when no projection exists yet."
        ),
    )
    market_as_of: Optional[date] = None         # snapshot date of the market ranks used
    rank_source: RankSource = Field(
        default="cv",
        description="What actually ordered `recommendations` on this response",
    )
    rank_source_requested: RankSource = Field(
        default="cv",
        description=(
            "What the caller asked for. Differs from `rank_source` only when `espn` was asked "
            "for and no market snapshot exists yet, which falls back to `cv`."
        ),
    )
    market_rank_type: RankType = Field(
        default="standard",
        description=(
            "Which of ESPN's two boards `market_rank` and `auction_value` come from: `standard` "
            "for points leagues, `roto` for category leagues. They are separate opinions — over "
            "ESPN's own top 150 they disagree by a mean of 28 places."
        ),
    )
    rank_basis: RankBasis = Field(
        default="cv",
        description=(
            "Whose rank orders the rows and fills `board_rank`. `espn` in an ESPN room: a league "
            "ESPN runs, a room with no league at all, or one following an ESPN draft. `cv` when the "
            "caller asked for Court Vision's rankings (`board=cv`), for a league elsewhere, or while "
            "no market snapshot exists. `my_team` when the caller asked for those rankings re-ordered "
            "for their own roster (`board=my_team`): rows in `room_rank` order. `board` asks; this "
            "is what ran."
        ),
    )
    rank_basis_reason: RankBasisReason = Field(
        default="provider_not_espn",
        description="Why `rank_basis` is what it is, in the words the room shows",
    )
    rank_basis_requested: RankBasis = Field(
        default="espn",
        description=(
            "What the caller asked `board` for. Differs from `rank_basis` only when `espn` was asked "
            "for and the room cannot have it: a league elsewhere, or no market snapshot yet."
        ),
    )
    session_id: Optional[int] = None            # set when the board was read for a draft session
    league_size: Optional[int] = None           # teams in the draft; sets replacement level with roster_slots
    roster_slots: dict[str, int] = {}           # the league's starting slots, as stored
    position_source: Literal["espn", "coarse", "none"] = Field(
        default="none",
        description=(
            "Where position data came from: espn (default_position_id on the market snapshot, "
            "exact caps), coarse (nba.players G/F/C, caps enforced per group only), none"
        ),
    )
    position_limits: dict[str, int] = {}        # the league's hard per-position caps, as stored ({"C": 4})
    categories: list[CategoryDefResp] = []      # empty for points leagues
    punts: list[str] = Field(
        default=[],
        description="Category keys this room concedes, as stored on the session",
    )
    category_need: list["CategoryNeedResp"] = Field(
        default=[],
        description=(
            "Category leagues only: where the caller's roster stands after the same number of "
            "picks, and the weight fit gives each category"
        ),
    )
    pace_source: Optional[Literal["seats", "tier"]] = Field(
        default=None,
        description=(
            "What `category_need` was measured against: `seats` reads the opposing rosters in "
            "this room, `tier` estimates an average team from the draftable pool (a room with "
            "no confirmed slot, or before enough seats have drafted). None for points leagues."
        ),
    )
    seats_drafted: int = Field(
        default=0,
        description=(
            "Opposing seats holding at least one player the pool can score. The pace reads them "
            "once there are three, so this is how far a `tier` room is from switching — not a "
            "claim that it did. Read `pace_source` for that."
        ),
    )
    settings_synced: Optional[bool] = None      # whether the league's settings were read from the provider
    unsupported: list[str] = Field(
        default=[],
        description=(
            "League scoring keys the board cannot honor: dd/td are per-game bonuses, and the "
            "aggregate projection and season-baseline lines the board is valued from cannot carry them"
        ),
    )
    lineup: Optional[DraftLineupResp] = Field(
        default=None,
        description="The caller's drafted players in the league's lineup, and its caps. Set on every board.",
    )
    congestion: Optional[DraftCongestionResp] = Field(
        default=None,
        description=(
            "Lineup congestion for the roster zone: what the roster benches on its real game "
            "nights and which NBA teams it stacks. Set on every board."
        ),
    )
    playoffs: Optional[DraftPlayoffsResp] = Field(
        default=None,
        description=(
            "The fantasy-playoff weeks behind every row's `playoff_games`, and the weight the CV "
            "value gives them. None in roto leagues and when the season calendar is unavailable."
        ),
    )
    in_season: Optional[DraftInSeasonResp] = Field(
        default=None,
        description=(
            "Set for a draft held after opening night: values blend this season's games with the "
            "projection, count only the games left, and injury flags are today's. ADP stays the "
            "last preseason snapshot (`market_as_of`), and so do ESPN's ranks unless that "
            "morning's are stored (`live_ranks.espn_as_of`). None for a draft before "
            "opening night, an imported draft, and a room whose draft started before it."
        ),
    )
    live_ranks: Optional[DraftLiveRanksResp] = Field(
        default=None,
        description=(
            "In season: the stored daily boards behind every row's `move_1d`, `move_7d` and "
            "ESPN rank. None before opening night, and while nothing near enough is stored."
        ),
    )


class RecommendationComponent(ApiModel):
    """One visible term of a recommendation score, in season-value points."""

    key: Literal["season_value", "vorp", "punts", "injury", "congestion", "category_fit"]
    label: str
    value: float
    in_score: bool = Field(
        description=(
            "Whether this term is summed into `score`. `season_value` is the base the other terms "
            "are computed from and is shown for context, not added on top of `vorp`. `category_fit` "
            "(category leagues) is what weighting categories by this roster's needs would add: "
            "information for the drafter, deliberately not part of the score. `punts` (category "
            "leagues) is how the room's conceded categories move his value over replacement."
        ),
    )
    detail: Optional[str] = Field(default=None, description="One line of why, for the room to render verbatim")


class DraftRecommendation(ApiModel):
    """One candidate for the caller's next pick, with the whole score decomposed."""

    player_id: int
    name: str
    primary_position: Optional[str] = None
    value: float = Field(description="Per-game league-scored value (the board row's `value`)")
    season_value: float = Field(description="value x projected games")
    vorp: float = Field(
        description=(
            "season_value minus the replacement level: the league's last starter still to be "
            "filled, or the lower level at a position whose own lineup seats the league cannot fill"
        )
    )
    score: float = Field(
        description=(
            "vorp + punts + injury + congestion, every term in season-value points — "
            "the board row's `room_score`. Court Vision's own number, always computed — it only "
            "*orders* this list when `source` is `cv`."
        )
    )
    source: Literal["cv", "espn"] = Field(
        default="cv",
        description=(
            "What ordered the list: `cv` (the default) the composite `score`, `espn` the best "
            "remaining on ESPN's board for the league's format. The other opinion rides along "
            "either way — `market_rank` on a CV card, `score` on an ESPN one — as the visible "
            "dissent rather than the ranking key."
        ),
    )
    market_rank: Optional[int] = Field(
        default=None,
        description="ESPN's draft rank for the league's format; None for a player ESPN does not rank",
    )
    cv_rank: Optional[int] = Field(
        default=None,
        description="Court Vision's rank over the full pool — the board's `cv_rank` for this player",
    )
    components: List[RecommendationComponent] = []
    reason: str = Field(description="One-sentence summary of the dominant terms")


class DraftBoardResp(BaseResponse):
    data: List[DraftBoardRow]
    recommendations: List[DraftRecommendation] = Field(
        default=[],
        description=(
            "Best available for the caller's next pick, best first. Cap-blocked players and rows "
            "with no value are never recommended. Empty when nothing can be valued."
        ),
    )
    roster: List[DraftRosterEntry] = Field(
        default=[],
        description="The caller's drafted players (session picks plus `mine`), in big-board order",
    )
    meta: Optional[DraftBoardMeta] = None


# --------------------------------- Recap --------------------------------- #


class RecapPickResp(ApiModel):
    """One pick, priced against the board CV would have drafted from."""

    overall_pick: int
    round: Optional[int] = None
    slot: Optional[int] = Field(default=None, description="Seat that made the pick (index into `pick_order`)")
    by_me: bool = False
    source: PickSource
    player_id: Optional[int] = None
    espn_player_id: Optional[int] = None
    player_name: Optional[str] = None
    team: Optional[str] = None
    value: Optional[float] = Field(default=None, description="League-scored value; null for a pick nothing can score")
    cv_rank: Optional[int] = None
    market_rank: Optional[int] = Field(
        default=None,
        description=(
            "ESPN's rank for the league's format: the day the room was drafted for a draft held in "
            "season (`meta.espn_ranks_as_of`), else the last preseason snapshot's (`meta.market_as_of`)"
        ),
    )
    adp: Optional[float] = Field(
        default=None,
        description="Average draft position in real ESPN drafts, from the preseason (`meta.market_as_of`)",
    )
    surplus_cv: Optional[int] = Field(default=None, description="cv_rank − overall_pick; positive = taken later than his rank")
    surplus_market: Optional[float] = Field(default=None, description="adp − overall_pick; positive = later than ESPN's crowd")
    value_over_slot: Optional[float] = Field(
        default=None,
        description="value(player) − value(the cv-ranked player at this pick number); null in an auction",
    )
    market_value: Optional[float] = Field(
        default=None,
        description=(
            "ESPN's auction value for the league's format, from the same list as `market_rank`; null "
            "for a player ESPN does not price"
        ),
    )
    surplus_espn: Optional[int] = Field(
        default=None,
        description="market_rank − overall_pick; positive = taken later than ESPN ranks him",
    )
    market_value_over_slot: Optional[float] = Field(
        default=None,
        description=(
            "market_value(player) − market_value(the ESPN-ranked player at this pick number); "
            "null in an auction, and for a pick ESPN cannot price"
        ),
    )
    market_value_over_bid: Optional[float] = Field(
        default=None,
        description="market_value − bid; auctions only, null for a pick ESPN cannot price",
    )
    bid: Optional[float] = None


class RecapSeatResp(ApiModel):
    """One seat's draft, graded against the other seats in the same room."""

    slot: int
    espn_team_id: Optional[int] = None
    is_me: bool = False
    picks: int
    unscored: int = Field(description="Picks with no value to price — listed in `picks`, left out of the sums")
    total_value: float
    value_over_slot: Optional[float] = Field(default=None, description="Σ over the seat's priced picks; null in an auction")
    market_value_over_slot: Optional[float] = Field(
        default=None, description="Σ market_value_over_slot over the seat's ESPN-priced picks; null in an auction"
    )
    market_value_over_bid: Optional[float] = Field(
        default=None, description="Σ market_value_over_bid over the seat's ESPN-priced picks; auctions only"
    )
    unpriced: int = Field(default=0, description="Picks ESPN cannot price — listed in `picks`, left out of the ESPN sums")
    grade: Optional[str] = Field(default=None, description="Relative letter A–F; a four-seat league tops out at D")
    position: Optional[float] = Field(default=None, description="Rank among the seats, ties sharing the average position")
    best_pick: Optional[int] = None
    worst_pick: Optional[int] = None


class RecapCategoryLine(ApiModel):
    key: str
    label: str
    z_sum: float = Field(description="Summed per-category z of everyone the seat drafted")
    rank: float
    roto_points: float


class RecapH2HCell(ApiModel):
    opponent_slot: int
    won: float
    lost: float
    tied: float


class RecapStandingResp(ApiModel):
    """Where a seat's drafted roster projects to finish."""

    slot: int
    categories: List[RecapCategoryLine] = []
    roto_points: Optional[float] = None
    roto_rank: Optional[float] = None
    season_value: Optional[float] = Field(default=None, description="Points leagues: Σ value × projected games")
    value_rank: Optional[float] = None
    expected_wins: Optional[float] = Field(default=None, description="Categories won in an average matchup; a tie counts half")
    h2h: List[RecapH2HCell] = []


class RecapMeta(ApiModel):
    format: str                                 # points | categories
    value_kind: Literal["fpts", "cat_value"]
    graded_by: Literal["value_over_slot", "value", "market_value_over_slot", "market_value_over_bid"] = Field(
        description=(
            "What the seat grades rank on. Under `grade_basis: espn` a snake grades on ESPN's auction "
            "value over the ESPN-ranked player at each pick and an auction on ESPN value over the bid; "
            "under `cv` a snake grades on CV value over slot and an auction, which has no value "
            "ladder to price picks against, on total value."
        )
    )
    grade_basis: GradeBasis = Field(
        default="cv",
        description=(
            "Whose board the seats are graded against: ESPN's published board in an ESPN room, "
            "Court Vision's otherwise — the same rule as the board's `rank_basis`, plus a fall-back "
            "to `cv` when the snapshot carries no auction values to price picks with."
        ),
    )
    grade_basis_reason: Optional[GradeBasisReason] = Field(default=None, description="Why `grade_basis` is what it is")
    market_rank_type: RankType = Field(
        default="standard",
        description="Which of ESPN's two boards `market_rank` and `market_value` come from",
    )
    standings_basis: Literal["z_sum", "season_value"] = Field(
        description="Category standings sum per-player z; they approximate a roto finish, they do not simulate a season."
    )
    session_id: int
    status: DraftStatus
    complete: bool = Field(description="Whether every pick in the draft has been recorded")
    picks_made: int
    total_picks: Optional[int] = None
    unscored: int = Field(description="Picks nothing could value")
    unattributed: int = Field(description="Picks with no seat — a room that never learned its pick order")
    league_size: Optional[int] = None
    rounds: Optional[int] = None
    my_slot: Optional[int] = None
    draft_type: DraftType
    categories: List[CategoryDefResp] = []
    projections_as_of: Optional[date] = Field(
        default=None,
        description=(
            "Day of the projections the picks are priced on. In a sport whose prices are kept only as they "
            "are today (baseball), a completed draft is graded once and its grades are kept: the day that was"
        ),
    )
    market_as_of: Optional[date] = Field(
        default=None, description="Day of the preseason market snapshot, which ADP is always from"
    )
    espn_ranks_as_of: Optional[date] = Field(
        default=None,
        description=(
            "For a draft held in season, the morning of the ESPN ranks and auction values its picks are "
            "priced on: the day it was drafted, or the newest stored within three days before. Null when "
            "they are the preseason snapshot's (`market_as_of`)."
        ),
    )


class DraftRecapResp(BaseResponse):
    """The finished draft: every pick priced, every seat graded, standings projected."""

    data: List[RecapPickResp] = []
    seats: List[RecapSeatResp] = []
    standings: List[RecapStandingResp] = []
    meta: Optional[RecapMeta] = None


class DraftImportResp(ApiModel):
    session: DraftSessionResp
    espn_league_id: int
    espn_team_id: int = Field(description="The session team's ESPN team id — what `by_me` is counted against")
    draft_type: DraftType
    made: int = Field(description="Picks in the completed ESPN draft")
    inserted: int = Field(description="Picks newly recorded from this import")
    skipped: int = Field(description="Picks the session already held (a re-import)")
    conflicts: List[DraftSyncConflict] = []
    warnings: List[str] = Field(default=[], description="Header disagreements on a session that already has picks (not applied)")
    header_applied: bool = Field(description="Whether pick order / slot / rounds / type were written from ESPN (only on an empty session). An empty `my_slot` is filled on any session with the same pick order, and alone it doesn't count here")


class DraftImportResponse(BaseResponse):
    """What the import recorded, in the shape `sync/init` reports."""
    data: Optional[DraftImportResp] = None
