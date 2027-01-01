"""
Draft Lab board: every draftable player, valued by one league's scoring, plus
recommendations for the caller's next pick with every component visible.

The features service works the board out ("Facts in Python, processing in
Rust", steps 5a and 5d: `fantasy::draft::board`, asked by
`services.drafts.draft_board_engine`). It values the pool by the league's scoring and
ranks it, weighs the league's playoff weeks, and for the room works out the
category fit, the lineup congestion, the room score, the pick cards with every
term visible, and whether a player will still be there at the caller's next
turn. No Python works any of that out since step 5d: when the service isn't set
up, can't answer, or answers something that can't be laid out, the board is an
error (503 `PRICING_UNAVAILABLE`).

What is here is what only the backend can do: read the room's facts, and say
where the draft has got to. `services.drafts.draft_board_engine` writes them as one
request and lays the answer out in rows.

- Pool:   ESPN's published per-game projections (nba.player_projections, latest
          snapshot) where present, union each player's final previous-season
          row for everyone else (`_read_priors`). Players ESPN drafts that
          neither can value are on the board from the day ESPN ranks them, with
          `value: null` and `value_source: market`, and upgrade in place when
          projections land.

          The baseline walks back: a player with no qualifying row in last
          season is valued off the most recent season he did play, and the row
          carries that season in `value_season` so the room can see a value is a
          year older than the rest of the board. Without it a player who missed
          a whole season had no value at all and sorted below the entire pool —
          going into 2026-27 that was four of ESPN's top 70.
- Market: ESPN editorial draft rank / auction value and crowd ADP from
          nba.draft_market (latest snapshot), joined by player id
          (`_read_market`). ESPN ranks the pool twice in the same payload —
          STANDARD for points leagues, ROTO for category leagues — and the
          board reads whichever matches the resolved format, so a category room
          is never handed the points board (they disagree by a mean of 28
          places over ESPN's own top 150).
- Position: `default_position_id` (ESPN primary, 1-based) and `eligible_slot_ids`
          (0-based lineup slots) off the same snapshot. The two id spaces are
          kept apart: primary position drives caps, eligibility drives the
          lineup matching and which seats a player can fill.
- Caps:   hard per-position roster caps from usr.leagues.position_limits go
          with the request; the service marks the candidates the caller can no
          longer draft (flagged, never hidden, and never recommended).
- Picks:  the room's recorded picks (`_read_picks`): who is drafted, by which
          seat, and which pick numbers are spent, which is where the draft has
          got to (`_with_geometry`).
- In season: this season's rows, today's injury report and the dated calendar
          (`_season_reads`). The service prices an in-season board from the
          pricing engine's own state.

`cv_rank` is the service's place for a player over the FULL pool, picked players
included, so it reads as a pre-draft big-board rank: it stays stable as picks
remove rows and remains comparable to market_rank all draft long.

The board's own row order is the backend's to apply. `board` chooses it —
`espn` by default, `cv` as the opt-in for a drafter who would rather draft off
Court Vision's rankings outright, `my_team` for those same rankings re-ordered
for the caller's roster — and `rank_basis` (services.drafts.draft_market.rank_basis_for)
says what actually ran: ESPN's published rank in the gutter of every ESPN room
— a league ESPN runs, a room with no league at all, or one following an ESPN
draft — with CV's rank beside it; CV's order when asked for, for a room whose
league lives elsewhere, or while no snapshot exists. Rows come back already in
that order (`_sort_rows`), `board_rank` naming each row's place. Players the
basis does not rank trail every ranked one in the other opinion's order with no
number of their own, and a rookie ESPN ranks that no stat line can value sits at
his ESPN rank instead of below the whole pool.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from typing import TYPE_CHECKING, Iterable, Mapping, Optional

from cv_core.nba_calendar import nba_date_et
from db.models.drafts import DraftPick, DraftSession
from cv_core.db.models.nba.draft_market import DraftMarket
from cv_core.db.models.nba.player_profiles import PlayerProfile
from cv_core.db.models.nba.player_projections import PlayerProjection
from cv_core.db.models.nba.players import Player
from schemas.draft import DraftBoardResp, DraftBoardRow, DraftType, RankBasis, RankSource
from cv_core import schedule_service
from services.drafts import draft_in_season, draft_live
from services.scoring.fantasy_weeks import NON_STARTING_SLOTS as _NON_STARTING_SLOTS
from services.scoring.fantasy_weeks import week_from_calendar
from services.drafts.draft_service import draft_front, next_pick_for_slot, resolve_lagging_picks
from services.scoring.category_rank import PoolRow
from services.scoring.models import StatLine
from services.scoring.points import DEFAULT_POINTS
from services.scoring.pool import baseline_season, load_baseline_pool
from cv_core.sports import NBA, SportKey
from cv_core.espn_vocab import POSITION_MAP

if TYPE_CHECKING:  # pragma: no cover
    from services.leagues.owned_teams import OwnedDraftSessionContext
    from services.scoring.resolver import ResolvedScoring

# How much a game in the league's fantasy-playoff weeks counts against one in the
# regular season (the drafter's λ), and the steps the room offers.
DEFAULT_PLAYOFF_WEIGHT = 2.0
PLAYOFF_WEIGHTS: tuple[float, ...] = (1.0, 1.5, 2.0, 3.0, 4.0)


def playoff_weight_of(raw: object) -> float:
    """A requested λ, snapped to the offered steps; anything unreadable is the default."""
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_PLAYOFF_WEIGHT
    return min(PLAYOFF_WEIGHTS, key=lambda w: (abs(w - value), w))


@dataclass(frozen=True)
class BoardSession:
    """The draft-session facts the board needs, detached from the ORM.

    The last three are derived from the session's own picks and so are unknown
    until they have been read: `_with_geometry` fills them in between the fetch
    and the build. Everything that computes them lives in `draft_service` and
    is guarded by the replay harness — this never re-derives the arithmetic.
    """

    session_id: Optional[int] = None
    my_slot: Optional[int] = None
    rounds: Optional[int] = None
    league_size: Optional[int] = None
    draft_type: DraftType = "snake"
    punts: tuple[str, ...] = ()
    rank_source: RankSource = "cv"          # what orders recommendations
    # whose rankings the caller asked to order the rows
    board_source: RankBasis = "espn"
    # How much a game in the league's fantasy-playoff weeks counts against one in
    # the regular season: the drafter's λ, 1 (off) to 4. ESPN's order never moves with it.
    playoff_weight: float = DEFAULT_PLAYOFF_WEIGHT
    espn_league_id: Optional[int] = None    # the ESPN draft the room follows, when it does
    draft_front: Optional[int] = None       # one past the last pick made on the clock
    my_next_pick: Optional[int] = None      # my next turn, counted from the front
    my_following_pick: Optional[int] = None  # and the turn after that

    @classmethod
    def of(
        cls, ctx: "OwnedDraftSessionContext", rank_source: RankSource = "cv", board_source: RankBasis = "espn",
        playoff_weight: float = DEFAULT_PLAYOFF_WEIGHT,
    ) -> "BoardSession":
        return cls(
            session_id=ctx.session_id,
            my_slot=ctx.my_slot,
            rounds=ctx.rounds,
            league_size=ctx.league_size,
            draft_type=ctx.draft_type,
            punts=tuple(ctx.punts),
            rank_source=rank_source,
            board_source=board_source,
            playoff_weight=playoff_weight,
            espn_league_id=ctx.espn_league_id,
        )


@dataclass(frozen=True)
class _SeasonReads:
    """What `_season_reads` returns for a draft held in season."""

    first_day: date                                     # the first day counted
    rows: list[PoolRow]                                 # this season's per-game lines
    as_of: Optional[date]                               # the newest of them
    injuries: dict[int, draft_in_season.LiveInjury]     # today's flags, and what each is out with
    calendar: tuple[draft_in_season.DatedWeek, ...]     # the whole season, dated
    season_end: Optional[date] = None                   # the regular season's last day


@dataclass(frozen=True)
class _Picks:
    """What `_read_picks` returns: a room's recorded picks."""

    session_picked: frozenset[int] = frozenset()        # drafted by anyone
    session_mine: frozenset[int] = frozenset()          # drafted by the caller
    session_unlisted: tuple[int, ...] = ()              # the caller's picks of players our tables don't have yet
    used_picks: tuple[int, ...] = ()                    # pick numbers recorded in the session
    keeper_picks: tuple[int, ...] = ()                  # the subset spent before the draft started
    seat_players: dict[int, frozenset[int]] = field(default_factory=dict)   # seat -> its players


@dataclass
class _Priors:
    """What `_read_priors` returns: the pool before this season's games."""

    pool: dict[int, PoolRow]
    source: dict[int, str]                              # player id -> projection | baseline
    value_season: dict[int, str]
    last_season_gp: dict[int, int]
    projected_gp: dict[int, Optional[int]]
    game_rates: dict[int, tuple[float, float]]
    projections_as_of: Optional[date]
    projection_source: Optional[RankSource]             # None with no projection at all


@dataclass
class BoardFacts:
    """Everything a board reads from the database, before any of it is worked on."""

    season: str
    picks: _Picks
    priors: _Priors
    market: Mapping[int, Mapping] = field(default_factory=dict)    # player id -> market + position fields
    market_as_of: Optional[date] = None
    positions: dict[int, Optional[str]] = field(default_factory=dict)       # nba_api coarse position
    names: dict[int, tuple[str, Optional[int]]] = field(default_factory=dict)   # id -> (name, espn_id)
    current_team: dict[int, Optional[str]] = field(default_factory=dict)
    # The whole season, dated. Empty when the calendar could not be read.
    calendar: tuple[draft_in_season.DatedWeek, ...] = ()
    # A draft held in season: its first day, this season's rows and today's injuries (never the
    # stored live projection). None for the preseason valuation.
    reads: Optional[_SeasonReads] = None
    # The stored daily boards of a draft held in season, ESPN's ranks and auction values among them:
    # this morning's, or for a recap those of the day it was drafted.
    ranks: Optional[draft_live.StoredRanks] = None
    # A sport whose players' seasons the features service has (`services.drafts.priced_board`): none of
    # them are sent, and who a player is comes from his sport's table, not off the market snapshot.
    priced: bool = False
    primary: dict[int, str] = field(default_factory=dict)           # his first position
    slots: dict[int, list[str]] = field(default_factory=dict)       # those he can start in
    hurt: dict[int, str] = field(default_factory=dict)              # his injury flag; no key when he is well


class DraftBoardService:

    @staticmethod
    async def get_board(
        scoring: "ResolvedScoring",
        picked_ids: Iterable[int] = (),
        my_ids: Iterable[int] = (),
        session: Optional[BoardSession] = None,
    ) -> DraftBoardResp:
        """The board for one league: ranked rows minus everyone already drafted,
        worked out by the features service (`services.drafts.draft_board_engine.board`).

        `picked_ids` are NBA player ids drafted by anyone; `my_ids` the subset
        (not required to be repeated in `picked_ids`) drafted by the caller,
        which is what the position-cap check counts against. When `session` is
        given, its recorded picks are unioned with both — the room's picks live
        in `usr.draft_picks`, the stateless board passes them as query params,
        and the two answer the same way.

        Raises `fantasy_client.unavailable()` (503) when the service can't
        answer: nothing else works a board out.
        """
        from services.drafts import draft_board_engine
        return await draft_board_engine.board(
            scoring, frozenset(picked_ids), frozenset(my_ids), session or BoardSession())

    # ---- one trip to the database ---------------------------------------------

    @staticmethod
    def _season_reads(session_id: Optional[int], season: str) -> Optional["_SeasonReads"]:
        """What a draft held in season reads on top of the preseason facts, or None
        when the room drafts on the preseason valuation (services.drafts.draft_in_season):
        before opening night or after the regular season, an imported room, or a
        room whose draft started before opening night. The stored live projection
        is not among them: the features service prices an in-season board from the
        pricing engine's own state."""
        first_day = DraftBoardService._counts_from(session_id, season)
        if first_day is None:
            return None
        as_of, rows = draft_in_season.load_season_rows(season)
        return _SeasonReads(first_day=first_day, rows=rows, as_of=as_of,
                            injuries=draft_in_season.load_live_injuries(nba_date_et()),
                            calendar=DraftBoardService._dated_calendar(),
                            season_end=DraftBoardService._season_span(season)[1])

    @staticmethod
    def _counts_from(session_id: Optional[int], season: str) -> Optional[date]:
        """The day a draft held in season counts from (today), or None for the preseason valuation."""
        today = schedule_service.get_nba_today()
        opening_night, season_end = DraftBoardService._season_span(season)
        kind, drafted = DraftBoardService._drafted(session_id, today)
        return draft_in_season.games_from(today, opening_night, season_end, kind=kind, started=drafted)

    @staticmethod
    def _draft_day(session_id: int, season: str) -> Optional[date]:
        """The day in season a room was drafted, whatever day it is now; None for a preseason draft."""
        opening_night, season_end = DraftBoardService._season_span(season)
        kind, drafted = DraftBoardService._drafted(session_id, schedule_service.get_nba_today())
        return draft_in_season.draft_day(opening_night, season_end, kind=kind, started=drafted)

    @staticmethod
    def _season_span(season: str) -> tuple[Optional[date], Optional[date]]:
        """Opening night and the regular season's last day; a pair of None with no calendar."""
        try:
            bounds = schedule_service.get_season_bounds(season)
        except (FileNotFoundError, ValueError):
            return None, None
        return bounds.opening_night, bounds.regular_season_end

    @staticmethod
    def _drafted(session_id: Optional[int], today: date) -> tuple[Optional[str], Optional[date]]:
        """What kind of room it is, and the fantasy day its draft happens. ESPN's day turns at the same hour in
        every sport."""
        if session_id is None:
            return None, None
        room = (DraftSession.select(DraftSession.kind, DraftSession.status, DraftSession.started_at,
                                    DraftSession.created_at)
                .where(DraftSession.id == session_id).first())
        if room is None:
            return None, None
        return room.kind, draft_in_season.drafted_on(room.started_at, room.created_at, room.status, today)

    @staticmethod
    def _read_picks(session_id: Optional[int], sport: SportKey = "nba") -> "_Picks":
        """The room's recorded picks: who is drafted, by whom, and which pick numbers are spent."""
        session_picked: set[int] = set()
        session_mine: set[int] = set()
        session_unlisted: list[int] = []
        used_picks: list[int] = []
        keeper_picks: list[int] = []
        seat_players: dict[int, set[int]] = {}
        if session_id is not None:
            picks = list(
                DraftPick.select(
                    DraftPick.player_id, DraftPick.by_me, DraftPick.espn_player_id,
                    DraftPick.player_name, DraftPick.overall_pick, DraftPick.source,
                    DraftPick.slot,
                ).where(DraftPick.session == session_id)
            )
            # A pick recorded before its player reached our tables carries
            # only the provider identity. Resolve it here, or the player would
            # be back on the board — and missing from the cap count — from the
            # day he synced, with nothing rewriting the row behind him.
            resolve_lagging_picks(picks, sport)
            for pick in picks:
                used_picks.append(int(pick.overall_pick))
                if pick.source == "keeper":
                    keeper_picks.append(int(pick.overall_pick))
                if pick.player_id is None:
                    if pick.by_me:
                        session_unlisted.append(int(pick.overall_pick))
                    continue
                session_picked.add(pick.player_id)
                if pick.by_me:
                    session_mine.add(pick.player_id)
                # Whose roster this pick joined. Seats come from `pick_order`
                # (the ESPN team that picked, where ESPN said so) and are what
                # turns the other rooms' picks from "off the board" into
                # eleven rosters the fit model can pace against.
                if pick.slot is not None:
                    seat_players.setdefault(int(pick.slot), set()).add(pick.player_id)
        return _Picks(
            session_picked=frozenset(session_picked), session_mine=frozenset(session_mine),
            session_unlisted=tuple(sorted(session_unlisted)),
            used_picks=tuple(sorted(used_picks)), keeper_picks=tuple(sorted(keeper_picks)),
            seat_players={seat: frozenset(ids) for seat, ids in seat_players.items()},
        )

    @staticmethod
    def _read_priors(season: str) -> "_Priors":
        """The pool before this season's games: a projection where one exists, each
        player's last season otherwise."""
        # walk_back: a player who missed last season is valued off the most
        # recent one he played rather than dropping off the board entirely.
        baseline = {row.id: row for row in load_baseline_pool(walk_back=True)}
        pool: dict[int, PoolRow] = dict(baseline)
        source = {pid: "baseline" for pid in baseline}
        last_season_gp = {pid: row.gp for pid, row in baseline.items()}
        # Only when it is NOT the season the board expects: the field's job is
        # to flag a value that is older than the rest, not to restate the
        # obvious for everyone who simply played last year.
        expected = baseline_season()
        value_season = {pid: row.season for pid, row in baseline.items()
                        if row.season and row.season != expected}

        # Court Vision's own projection when the cv-projection pipeline has
        # published one; ESPN's until then. Never a mix: one snapshot, one source.
        projection_source: RankSource = "cv"
        projections_as_of, projections = DraftBoardService._latest_projections(season, "cv")
        if not projections:
            projection_source = "espn"
            projections_as_of, projections = DraftBoardService._latest_projections(season, "espn")
        projected_gp: dict[int, Optional[int]] = {}
        game_rates: dict[int, tuple[float, float]] = {}
        for rec in projections:
            line = StatLine.from_row(rec)
            gp = int(rec.projected_gp) if rec.projected_gp is not None else 0
            fpts = round(DEFAULT_POINTS.score(line), 1)
            base = baseline.get(rec.player_id)
            pool[rec.player_id] = PoolRow(
                id=rec.player_id, name=rec.player.name, team=(base.team if base else None),
                gp=gp, line=line, fpts_avg=fpts, fpts_total=round(fpts * gp, 1),
                espn_id=rec.player.espn_id, name_normalized=rec.player.name_normalized,
            )
            source[rec.player_id] = "projection"
            value_season.pop(rec.player_id, None)   # a projection is for the coming season
            projected_gp[rec.player_id] = int(rec.projected_gp) if rec.projected_gp is not None else None
            raw = getattr(rec, "raw", None) or {}
            if raw.get("dd_rate") is not None or raw.get("td_rate") is not None:
                game_rates[rec.player_id] = (float(raw.get("dd_rate") or 0.0), float(raw.get("td_rate") or 0.0))

        if projection_source == "cv" and projections:
            # Court Vision's projection covers every player on a roster who has
            # a stat line, so a baseline row it did not project belongs to a
            # player who is no longer on one — retired, overseas, unsigned.
            # Valuing him off last season's line put Russell Westbrook at #80
            # two months after he retired. He leaves the valued pool; if ESPN
            # still ranks him he stays on the board as a market-only row.
            projected = {rec.player_id for rec in projections}
            for pid in [pid for pid in pool if pid not in projected]:
                del pool[pid]
                source.pop(pid, None)
                value_season.pop(pid, None)
                last_season_gp.pop(pid, None)

        return _Priors(
            pool=pool, source=source, value_season=value_season, last_season_gp=last_season_gp,
            projected_gp=projected_gp, game_rates=game_rates, projections_as_of=projections_as_of,
            projection_source=projection_source if projections else None,
        )

    @staticmethod
    def _read_market(season: str) -> tuple[dict[int, dict], Optional[date]]:
        """ESPN's latest draft-market snapshot by player id, and its day."""
        market: dict[int, dict] = {}
        market_as_of: Optional[date] = None
        for rec in DraftMarket.latest_for_season(season):
            market_as_of = rec.as_of_date
            market[rec.player_id] = {
                "overall_rank": int(rec.overall_rank) if rec.overall_rank is not None else None,
                "roto_rank": int(rec.roto_rank) if rec.roto_rank is not None else None,
                "adp": round(float(rec.adp), 2) if rec.adp is not None else None,
                "auction_value": float(rec.auction_value) if rec.auction_value is not None else None,
                "roto_auction_value": (float(rec.roto_auction_value)
                                       if rec.roto_auction_value is not None else None),
                "default_position_id": rec.default_position_id,
                "eligible_slot_ids": list(rec.eligible_slot_ids) if rec.eligible_slot_ids else None,
                "injury_status": rec.injury_status,
            }
        return market, market_as_of

    @staticmethod
    def _read_people(
        wanted: Iterable[int],
    ) -> tuple[dict[int, Optional[str]], dict[int, tuple[str, Optional[int]]], dict[int, Optional[str]]]:
        """Each wanted player's coarse position, his name and ESPN id, and where he plays now."""
        wanted = set(wanted)
        positions: dict[int, Optional[str]] = {}
        names: dict[int, tuple[str, Optional[int]]] = {}
        if wanted:
            for rec in Player.select(Player.id, Player.name, Player.position, Player.espn_id).where(
                Player.id.in_(list(wanted))
            ):
                positions[rec.id] = rec.position
                names[rec.id] = (rec.name, rec.espn_id)

        # Where each player plays now. The pool's team is last season's stats
        # row and goes stale with every offseason move; the profile is what the
        # congestion matching and the roster zone's stacks read. Raw FK values:
        # `rec.team` would fetch a team row per player.
        current_team: dict[int, Optional[str]] = {}
        if wanted:
            for rec in PlayerProfile.select(PlayerProfile.player, PlayerProfile.team).where(
                PlayerProfile.player.in_(list(wanted))
            ):
                current_team[rec.player_id] = rec.team_id
        return positions, names, current_team

    @staticmethod
    def _dated_calendar() -> tuple[draft_in_season.DatedWeek, ...]:
        """The whole season's fantasy weeks as per-day team sets, each with the date
        of its first day: where the league's playoff weeks fall, what the lineup
        congestion is measured on, and what an in-season board trims to the days
        still to come.

        The calendar is a static file the schedule service caches once per
        process, so this is not a second trip anywhere. Empty when the season's
        calendar is not on disk.
        """
        try:
            return tuple(
                draft_in_season.DatedWeek(
                    start=w["start_date"],
                    week=week_from_calendar(w["matchup_number"], w["game_span"], w["games"]),
                )
                for w in schedule_service.iter_weeks()
            )
        except FileNotFoundError:
            return ()

    @staticmethod
    def _latest_projections(season: str, source: str = "espn") -> tuple[Optional[date], list]:
        """Every player's row from the latest projection snapshot, Player joined.

        (The mirrored model's `latest_for_season` returns bare rows; the board
        also needs each player's name/espn_id, so the join lives here.)
        """
        latest = (
            PlayerProjection.select(PlayerProjection.as_of_date)
            .where((PlayerProjection.season == season) & (PlayerProjection.source == source))
            .order_by(PlayerProjection.as_of_date.desc())
            .limit(1)
            .scalar()
        )
        if latest is None:
            return None, []
        records = (
            PlayerProjection.select(PlayerProjection, Player)
            .join(Player)
            .where((PlayerProjection.season == season)
                   & (PlayerProjection.source == source)
                   & (PlayerProjection.as_of_date == latest))
        )
        return latest, list(records)

    @staticmethod
    def _with_geometry(session: BoardSession, picks: "_Picks") -> BoardSession:
        """The session, told where the draft has got to (`picks`: the room's
        recorded pick numbers, as `_read_picks` read them).

        The front is one past the last pick made *on the clock* — not the
        lowest unused number, which an undo leaves behind — and my next two
        turns are counted from it. Availability is asked against those turns,
        so getting this wrong would grade every player against the wrong pick.
        Both rules live in `draft_service`, where the replay harness checks
        them against a real draft.
        """
        if session.session_id is None:
            return session

        front = draft_front(picks.used_picks, picks.keeper_picks)
        total_picks = (
            session.league_size * session.rounds
            if (session.league_size and session.rounds) else None
        )
        my_next = next_pick_for_slot(
            front, session.my_slot, session.league_size, session.draft_type,
            skip=picks.keeper_picks, last=total_picks,
        )
        following = (
            next_pick_for_slot(
                my_next + 1, session.my_slot, session.league_size, session.draft_type,
                skip=picks.keeper_picks, last=total_picks,
            )
            if my_next is not None else None
        )
        return replace(
            session, draft_front=front, my_next_pick=my_next, my_following_pick=following
        )

    # ---- the order the rows come back in --------------------------------------

    @staticmethod
    def _sort_rows(rows: list[DraftBoardRow], basis: str) -> None:
        """One ordering for the whole board, valued and market-only rows alike,
        in place. Whoever the basis does not rank trails everyone it does, in
        the other opinion's order — never lost, never promoted."""
        if basis == "espn":
            rows.sort(key=lambda r: (r.market_rank is None, r.market_rank or 0,
                                     r.cv_rank is None, r.cv_rank or 0))
        elif basis == "my_team":
            rows.sort(key=lambda r: (r.room_rank is None, r.room_rank or 0,
                                     r.cv_rank is None, r.cv_rank or 0,
                                     r.market_rank is None, r.market_rank or 0))
        else:
            rows.sort(key=lambda r: (r.cv_rank is None, r.cv_rank or 0,
                                     r.market_rank is None, r.market_rank or 0))

    # ---- positions -------------------------------------------------------------

    @staticmethod
    def _primary_positions(facts: BoardFacts) -> dict[int, str]:
        """Player id -> ESPN primary position: as the facts name it, else from the market snapshot only.

        `default_position_id` is 1-based (1=PG ... 5=C). nba.players.position is
        nba_api-coarse and never a substitute: it goes to the features service
        beside this one, as the cap rule's fallback.
        """
        out = dict(facts.primary)
        for pid, market in facts.market.items():
            name = NBA.position(market.get("default_position_id"))
            if name:
                out[pid] = name
        return out

    @staticmethod
    def _eligible_slots(facts: BoardFacts) -> dict[int, list[str]]:
        """Player id -> ESPN lineup-slot names, verbatim, as the facts name them, else off the market snapshot.

        `eligible_slot_ids` are 0-based lineup-slot ids — a different space from
        `default_position_id` above. Bench and IR are dropped: they say nothing
        about where a player can start.
        """
        out = dict(facts.slots)
        for pid, market in facts.market.items():
            slot_ids = market.get("eligible_slot_ids")
            if not slot_ids:
                continue
            names = [POSITION_MAP.get(int(s)) for s in slot_ids if isinstance(s, int)]
            usable = [n for n in names if n and n not in _NON_STARTING_SLOTS]
            if usable:
                out[pid] = usable
        return out

    # ---- the league's shape, and a market row's flag ---------------------------

    @staticmethod
    def _position_limits(scoring: "ResolvedScoring") -> dict[str, int]:
        limits = getattr(scoring.league, "position_limits", None) if scoring.league is not None else None
        return dict(limits) if limits else {}

    @staticmethod
    def _roster_slots(scoring: "ResolvedScoring") -> dict[str, int]:
        """The lineup the room drafts for.

        A league's own, as synced. A room with no league at all — a mock, a
        manual room — fields the lineup of ESPN's default league (`Sport.usual_lineup`),
        what its mock lobbies draft for, so its roster zone has seats to
        fill and the `my_team` order has a lineup to measure against. A league
        whose settings never synced is the one case left empty: its real
        lineup is unknown, and assuming the default would say otherwise.
        """
        if scoring.league is None:
            return dict(scoring.sport.usual_lineup)
        slots = getattr(scoring.league, "roster_slots", None)
        return dict(slots) if slots else {}

    @staticmethod
    def _league_size(scoring: "ResolvedScoring", session: BoardSession) -> Optional[int]:
        """Teams in the draft: the session's pick order, else the league's."""
        if session.league_size:
            return session.league_size
        draft_settings = getattr(scoring.league, "draft_settings", None) if scoring.league is not None else None
        order = (draft_settings or {}).get("pick_order") or []
        return len(order) or None

    @staticmethod
    def _injury_of(facts: BoardFacts, player_id: int) -> Optional[str]:
        """His injury flag before the season, with "healthy" reported as nothing: as the facts have it, else the
        market row's."""
        if player_id in facts.hurt:
            return facts.hurt[player_id]
        status = facts.market.get(player_id, {}).get("injury_status")
        if not status or str(status).upper() in ("ACTIVE", "NORMAL"):
            return None
        return str(status)
