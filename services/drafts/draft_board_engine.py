"""
The Draft lab's board, worked out by the features service ("Facts in Python, processing in Rust",
steps 5a and 5d).

The backend reads a room's facts and lays the answer out; the service works the whole board out:
the pool blended with this season, the pricing engine's projection over it, the ladder, the playoff
weeks, category fit, lineup congestion, the room score and the pick cards.

- `fetch_facts` reads what only the backend can (`services.drafts.draft_board_service`): the pool before
  this season's games (a projection, else each player's last season), this season's rows, ESPN's
  market snapshot, names and teams, the room's picks, the calendar, and in season today's injury
  report and the stored daily boards. It does not read the stored live projection's lines: the
  features service prices an in-season board from the pricing engine's own state in process.
- `request_of` writes them as one request (`typestry.features.DraftRequest`).
- The service answers with every number the Draft lab shows and the cards' sentences
  (`typestry.features.DraftAnswer`, which its contract holds it to: `fantasy_client.answer`).
- A sport whose players' seasons the service has itself (baseball) is asked the same way with none of
  them sent: `services.drafts.priced_board` reads what there is to read for it.
- `response_of` lays the answer out in rows: names, ESPN ids, positions, ESPN's ranks and ADP, the
  stored boards' moves, the reason beside a rank (`services.drafts.draft_live.reason_of`), the order the
  room asked for.

`board` is the whole trip, and `DraftBoardService.get_board` is that trip. No Python works a board
out since step 5d: when the service isn't set up, can't answer, or answers something that can't be
laid out, `board` raises `fantasy_client.unavailable()` (503 `PRICING_UNAVAILABLE`), and the Draft
lab and Dime's draft tools get that error.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Mapping, Optional

from pydantic import ValidationError
from typestry import features

from core.compute import run_cpu
from core.settings import settings
from cv_core.nba_calendar import EASTERN
from cv_core.sports import NBA, Sport
from db import base as db_base
from schemas.common import ApiStatus, CategoryDefResp
from schemas.draft import (
    CategoryNeedResp,
    DraftBoardMeta,
    DraftBoardResp,
    DraftBoardRow,
    DraftCongestionResp,
    DraftInSeasonResp,
    DraftLineupResp,
    DraftLiveRanksResp,
    DraftPlayoffsResp,
    DraftRecommendation,
    DraftRosterEntry,
    DraftStackResp,
    RecommendationComponent,
)
from services.drafts import draft_in_season, draft_live
from services.numbers import fantasy_client, live_projection
from services.drafts.draft_board_service import BoardFacts, BoardSession, DraftBoardService
from services.drafts.draft_market import market_auction_of, market_rank_of, rank_basis_for, rank_type_for
from services.drafts.draft_service import rounds_from_roster_slots
from services.scoring.player_value_service import PlayerValueService
from services.nba.rankings_service import GAME_ONLY_KEYS
from services.scoring.category_value import rankable_categories
from services.scoring.models import StatLine
from services.sports import facts_for

if TYPE_CHECKING:  # pragma: no cover
    from services.scoring.resolver import ResolvedScoring

KIND = features.DRAFT_BOARD.name
# Every stat a line carries, by its canonical key (the service's `StatLine`)
LINE_KEYS = StatLine.field_names()
# How far down a board of players that weren't sent goes, by our rank or by ESPN's: a sport values
# everybody who may play, and twenty teams of thirty rounds draft this many
PRICED_ROWS = 600


def fetch_facts(
    my_ids: frozenset[int], session_id: Optional[int] = None, *, graded: bool = False, sport: Sport = NBA,
) -> BoardFacts:
    """One trip to the database. Sync: call through `run_db`. `graded` is for the recap: ESPN's list is
    then the one the room was drafted off, not this morning's."""
    if facts_for(sport).draft_seasons == "priced":
        from services.drafts import priced_board
        return priced_board.fetch_facts(facts_for(sport), my_ids, session_id, graded=graded)
    season = settings.nba_season
    picks = DraftBoardService._read_picks(session_id)
    priors = DraftBoardService._read_priors(season)
    reads = DraftBoardService._season_reads(session_id, season)
    market, market_as_of = DraftBoardService._read_market(season)
    ranks_day = reads.first_day if reads is not None else None
    if graded and session_id is not None:
        ranks_day = DraftBoardService._draft_day(session_id, season)
    ranks = draft_live.load(season, ranks_day) if ranks_day is not None else None

    # Everyone the board may show: the pool, this season's players, whoever the pricing engine
    # values this morning, everyone ESPN ranks, and everyone drafted
    wanted = set(priors.pool) | set(my_ids) | set(market) | picks.session_picked
    if ranks is not None:
        wanted |= {pid for board in ranks.boards.values() for pid in board.espn}
    if reads is not None:
        wanted |= {row.id for row in reads.rows if int(row.gp or 0) >= 1}
        if reads.calendar:
            wanted |= live_projection.carried(season, reads.first_day)
    positions, names, current_team = DraftBoardService._read_people(wanted)
    return BoardFacts(
        season=season, picks=picks, priors=priors, market=market, market_as_of=market_as_of,
        positions=positions, names=names, current_team=current_team,
        calendar=reads.calendar if reads is not None else DraftBoardService._dated_calendar(),
        reads=reads, ranks=ranks,
    )


# ---- what both the request and the rows read off the facts ----------------------------------


def _stored(scoring: "ResolvedScoring", facts: BoardFacts) -> draft_live.BoardRanks:
    """The stored daily board of this league's format; an empty one before opening night."""
    return facts.ranks.board(scoring.is_categories) if facts.ranks is not None else draft_live.BoardRanks()


def _espn_now(scoring: "ResolvedScoring", facts: BoardFacts) -> Optional[Mapping[int, draft_live.EspnNow]]:
    """ESPN's ranks and auction values this morning (for a recap, the morning of the draft), which take
    the place of the preseason snapshot's in season."""
    stored = _stored(scoring, facts)
    return stored.espn if stored.espn_as_of is not None else None


def _espn_rank(player_id: int, market: Mapping, espn_now: Optional[Mapping], rank_type: str) -> Optional[int]:
    if espn_now is None:
        return market_rank_of(market, rank_type)
    return espn_now[player_id].rank if player_id in espn_now else None


def _espn_auction(
    player_id: int, market: Mapping, espn_now: Optional[Mapping], rank_type: str,
) -> Optional[float]:
    """His auction value on the list his rank is from (`_espn_rank`)."""
    if espn_now is None:
        return market_auction_of(market, rank_type)
    return espn_now[player_id].value if player_id in espn_now else None


def _has_market(facts: BoardFacts, espn_now: Optional[Mapping], rank_type: str) -> bool:
    return bool(espn_now) or any(market_rank_of(m, rank_type) is not None for m in facts.market.values())


def _injury_for(facts: BoardFacts, player_id: int) -> Optional[str]:
    """His injury flag: today's report in season, the market snapshot's before."""
    if facts.reads is not None:
        hurt = facts.reads.injuries.get(player_id)
        return hurt.status if hurt is not None else None
    return DraftBoardService._injury_of(facts, player_id)


# ---- the request -----------------------------------------------------------------------------


def _line(line: StatLine) -> dict[str, float]:
    return {key: float(getattr(line, key)) for key in LINE_KEYS}


def _league(scoring: "ResolvedScoring", session: BoardSession, *, priced: bool) -> features.LeagueIn:
    cats = scoring.categories
    roto = scoring.is_categories and cats is not None and cats.win_mode == "roto"
    categories: list[features.CategoryIn] = [
        {**fantasy_client.category_of(c), "label": c.label}
        for c in (rankable_categories(scoring) if scoring.is_categories else [])]
    roster_slots = DraftBoardService._roster_slots(scoring)
    league = scoring.league
    provider = getattr(league, "provider", None) if league is not None else None
    provider = getattr(provider, "value", provider)
    periods = getattr(league, "matchup_periods", None) if league is not None else None
    league_in: features.LeagueIn = {
        "format": "roto" if roto else ("categories" if scoring.is_categories else "points"),
        # A weight on a stat no line sent carries scores nothing
        "weights": ([] if scoring.is_categories else
                    [(k, float(w)) for k, w in scoring.points.weights.items() if priced or k in LINE_KEYS]),
        "default_weights": [(k, float(w)) for k, w in scoring.sport.default_weights.items()],
        "categories": categories,
        "league_size": DraftBoardService._league_size(scoring, session),
        "rounds": session.rounds or rounds_from_roster_slots(roster_slots),
        "roster_slots": [(str(slot), int(count)) for slot, count in roster_slots.items()],
        "position_limits": {str(k): int(v) for k, v in DraftBoardService._position_limits(scoring).items()},
        "provider": str(provider) if provider is not None else None,
        "matchup_periods": dict(periods) if isinstance(periods, Mapping) else None,
        "playoff_weight": float(session.playoff_weight),
    }
    by_position = fantasy_client.sport_scoring(scoring).get("position_weights")
    if by_position:
        league_in["position_weights"] = by_position
    return league_in


def request_of(
    scoring: "ResolvedScoring", picked: frozenset[int], mine: frozenset[int], facts: BoardFacts,
    session: BoardSession, *, auction: bool = False,
) -> features.DraftRequest:
    """One room as the service takes it. `session` knows where the
    draft has got to (`DraftBoardService._with_geometry`). `auction` adds
    ESPN's auction value to each player it ranks, which only the recap prices picks on."""
    priors, reads = facts.priors, facts.reads
    rank_type = rank_type_for(scoring.is_categories)
    espn_now = _espn_now(scoring, facts)
    primary = DraftBoardService._primary_positions(facts)
    eligible = DraftBoardService._eligible_slots(facts)

    players: list[features.PriorIn] = []
    for row in priors.pool.values():
        source = priors.source.get(row.id, "baseline")
        rates = priors.game_rates.get(row.id)
        players.append({
            "player_id": row.id, "line": _line(row.line), "source": source,
            "projected_gp": priors.projected_gp.get(row.id),
            # A baseline row's stored points per game; the service works a projection's out
            "fpts_avg": float(row.fpts_avg) if source == "baseline" else None,
            "dd_rate": rates[0] if rates else None, "td_rate": rates[1] if rates else None,
            "team": row.team,
        })

    # ESPN's players first, in its order: the order the rows nobody can value come back in
    known = set(facts.names) | set(facts.positions) | set(facts.current_team) | set(priors.pool)
    people: list[features.PersonIn] = []
    for pid in [*facts.market, *sorted(known - set(facts.market))]:
        market = facts.market.get(pid, {})
        people.append({
            "player_id": pid, "current_team": facts.current_team.get(pid), "coarse": facts.positions.get(pid),
            "in_market": pid in facts.market,
            "rank": _espn_rank(pid, market, espn_now, rank_type),
            "adp": market.get("adp"), "primary": primary.get(pid), "slots": eligible.get(pid),
            "injury": DraftBoardService._injury_of(facts, pid),
        })
        if auction and (market or people[-1].get("rank") is not None):
            people[-1]["auction"] = _espn_auction(pid, market, espn_now, rank_type)

    body: features.DraftRequest = {
        "season": facts.season,
        "first_day": reads.first_day.isoformat() if reads is not None else None,
        "calendar": [{"number": int(dw.week.number), "start": dw.start.isoformat(),
                      "days": [sorted(day) for day in dw.week.days]} for dw in facts.calendar],
        "league": _league(scoring, session, priced=facts.priced),
        "players": players,
        "season_rows": ([{"player_id": row.id, "gp": int(row.gp or 0), "line": _line(row.line),
                          "fpts_avg": float(row.fpts_avg), "team": row.team} for row in reads.rows]
                        if reads is not None else []),
        "people": people,
        "live_injury": ({str(pid): hurt.status for pid, hurt in reads.injuries.items()}
                        if reads is not None else None),
        "room": {
            "my_slot": session.my_slot,
            "punts": list(session.punts),
            "rank_source": session.rank_source,
            "has_market": _has_market(facts, espn_now, rank_type),
            "front": session.draft_front,
            "my_next_pick": session.my_next_pick,
            "picked": sorted(picked | facts.picks.session_picked),
            "mine": sorted(mine | facts.picks.session_mine),
            "unlisted": list(facts.picks.session_unlisted),
            "seats": {str(seat): sorted(ids) for seat, ids in facts.picks.seat_players.items()},
        },
    }
    return fantasy_client.of_its_sport(body, scoring.sport)


# ---- the answer ------------------------------------------------------------------------------


def answer_ids(answer: features.DraftAnswer) -> set[int]:
    """Every player the answer names."""
    return {p["player_id"] for p in answer["players"]} | {p["player_id"] for p in answer["market_only"]}


def response_of(
    scoring: "ResolvedScoring", picked: frozenset[int], mine: frozenset[int], facts: BoardFacts,
    session: BoardSession, answer: features.DraftAnswer,
) -> DraftBoardResp:
    """The service's answer laid out as the Draft lab's board. Every number is the answer's; the
    rows carry beside it what the backend read (names, positions, ESPN's ranks, the stored boards'
    moves) and come back in the order the room asked for."""
    cat_defs = rankable_categories(scoring) if scoring.is_categories else []
    rank_type = rank_type_for(scoring.is_categories)
    removed = picked | mine | facts.picks.session_picked | facts.picks.session_mine
    mine = mine | facts.picks.session_mine

    primary = DraftBoardService._primary_positions(facts)
    eligible = DraftBoardService._eligible_slots(facts)
    limits = DraftBoardService._position_limits(scoring)
    roster_slots = DraftBoardService._roster_slots(scoring)
    league_size = DraftBoardService._league_size(scoring, session)

    stored = _stored(scoring, facts)
    espn_now = _espn_now(scoring, facts)
    today = facts.reads.first_day if facts.reads is not None else None
    hurt = facts.reads.injuries if facts.reads is not None else {}
    season_end = facts.reads.season_end if facts.reads is not None else None
    names = {pid: name for pid, (name, _espn_id) in facts.names.items()}
    espn_ids = {pid: espn_id for pid, (_name, espn_id) in facts.names.items()}

    def espn_since(player_id: int) -> tuple[Optional[date], bool]:
        now = espn_now.get(player_id) if espn_now is not None else None
        return (now.since, now.since_first_stored) if now is not None else (None, False)

    # Whose board this is: decided before a row exists, because every row's `board_rank` is that
    # decision applied to one player.
    basis, basis_reason = rank_basis_for(
        scoring.league, session.espn_league_id, _has_market(facts, espn_now, rank_type),
        requested=session.board_source,
    )

    def far_down(cv_rank: Optional[int], market_rank: Optional[int]) -> bool:
        return facts.priced and min(cv_rank or PRICED_ROWS + 1, market_rank or PRICED_ROWS + 1) > PRICED_ROWS

    rows: list[DraftBoardRow] = []
    valued = [p for p in answer["players"] if p["player_id"] in names]
    for p in valued:
        pid = p["player_id"]
        if pid in removed:
            continue
        market = facts.market.get(pid, {})
        market_rank = _espn_rank(pid, market, espn_now, rank_type)
        cv_rank, room_rank = p["cv_rank"], p["room_rank"]
        if far_down(cv_rank, market_rank):
            continue
        playoff = p["playoff"]
        move_1d, move_7d = stored.moves.get(pid, (None, None))
        since, since_first = espn_since(pid)
        source = p["value_source"]
        rows.append(DraftBoardRow(
            player_id=pid,
            espn_id=espn_ids.get(pid),
            name=names[pid],
            team=p["team"],
            position=facts.positions.get(pid),
            primary_position=primary.get(pid),
            positions=eligible.get(pid),
            injury_status=p["injury_status"],
            cv_rank=cv_rank,
            board_rank=(market_rank if basis == "espn" else cv_rank if basis == "cv" else room_rank),
            value=p["value"],
            value_source=fantasy_client.word(source),
            # The live projection's line is this season's, whatever the baseline was
            value_season=None if source == "live" else facts.priors.value_season.get(pid),
            last_season_gp=facts.priors.last_season_gp.get(pid),
            projected_gp=facts.priors.projected_gp.get(pid),
            season_games=p["season_games"],
            playoff_games=playoff["games"] if playoff else None,
            playoff_light_games=playoff["light"] if playoff else None,
            playoff_games_by_week=list(playoff["per_week"]) if playoff else None,
            fpts_avg=p["fpts_avg"],
            season_gp=p["season_gp"],
            season_fpts_avg=p["season_fpts_avg"],
            market_rank=market_rank,
            adp=market.get("adp"),
            auction_value=_espn_auction(pid, market, espn_now, rank_type),
            market_delta=p["market_delta"],
            move_1d=move_1d,
            move_7d=move_7d,
            rank_reason=(draft_live.reason_of(
                p.get("live_parts"), today,
                moved=move_7d if move_7d is not None else move_1d, names=names,
                injury=hurt[pid].injury if pid in hurt else None,
                espn_back=hurt[pid].back if pid in hurt else None, season_end=season_end,
            ) if today is not None else None),
            espn_rank_since=since,
            espn_rank_since_first_stored=since_first,
            fit_value=p["fit_value"],
            fit_rank=p["fit_rank"],
            availability=fantasy_client.word(p["availability"]),
            cap_blocked=p["cap_blocked"],
            room_rank=room_rank,
            room_score=p["room_score"],
            categories=p["categories"],
            category_z=p["category_z"],
            over=p.get("over"),
            season_value=_season_value(facts, p),
            score=p["score"],
        ))

    # Ranked players nothing can value yet: no value to rank by, only ESPN's opinion that they
    # are worth drafting
    market_only = [m for m in answer["market_only"] if m["player_id"] in names]
    for m in market_only:
        pid = m["player_id"]
        if pid in removed:
            continue
        market = facts.market.get(pid, {})
        market_rank = _espn_rank(pid, market, espn_now, rank_type)
        if far_down(None, market_rank):
            continue
        playoff = m["playoff"]
        since, since_first = espn_since(pid)
        rows.append(DraftBoardRow(
            player_id=pid,
            espn_id=espn_ids.get(pid),
            name=names[pid],
            team=m["team"],
            position=facts.positions.get(pid),
            primary_position=primary.get(pid),
            positions=eligible.get(pid),
            injury_status=m["injury_status"],
            cv_rank=None,
            board_rank=(market_rank if basis == "espn" else None),
            value=None,
            value_source="market",
            value_season=None,
            last_season_gp=None,
            projected_gp=None,
            playoff_games=playoff["games"] if playoff else None,
            playoff_light_games=playoff["light"] if playoff else None,
            playoff_games_by_week=list(playoff["per_week"]) if playoff else None,
            fpts_avg=None,
            market_rank=market_rank,
            adp=market.get("adp"),
            auction_value=_espn_auction(pid, market, espn_now, rank_type),
            market_delta=None,
            espn_rank_since=since,
            espn_rank_since_first_stored=since_first,
            fit_value=None,
            fit_rank=None,
            availability=fantasy_client.word(m["availability"]),
            cap_blocked=m["cap_blocked"],
            categories=None,
            category_z=None,
            score=None,
        ))
    DraftBoardService._sort_rows(rows, basis)

    recommendations = [
        DraftRecommendation(
            player_id=card["player_id"],
            name=names[card["player_id"]],
            primary_position=card["primary_position"],
            value=card["value"],
            season_value=card["season_value"],
            vorp=card["vorp"],
            score=card["score"],
            source=fantasy_client.word(card["source"]),
            market_rank=card["market_rank"],
            cv_rank=card["cv_rank"],
            components=[RecommendationComponent.model_validate(component) for component in card["components"]],
            reason=f"{names[card['player_id']]}: {card['reason']}",
        )
        for card in answer["recommendations"] if card["player_id"] in names
    ]

    # The caller's drafted players, with what the roster zone needs to place them. Big-board
    # order; the session's picks say when each was taken.
    roster = [
        DraftRosterEntry(
            player_id=p["player_id"], name=names[p["player_id"]], team=p["team"],
            primary_position=primary.get(p["player_id"]), positions=eligible.get(p["player_id"]),
            value=p["value"], value_source=fantasy_client.word(p["value_source"]),
            injury_status=p["injury_status"],
            projected_gp=facts.priors.projected_gp.get(p["player_id"]), categories=p["categories"],
            season_value=_season_value(facts, p), season_games=p["season_games"] if facts.priced else None,
        )
        for p in valued if p["player_id"] in mine
    ] + [
        DraftRosterEntry(
            player_id=m["player_id"], name=names[m["player_id"]], team=m["team"],
            primary_position=primary.get(m["player_id"]), positions=eligible.get(m["player_id"]),
            value=None, value_source="market", injury_status=m["injury_status"],
        )
        for m in market_only if m["player_id"] in mine
    ]
    # A drafted player neither the pool nor the market snapshot carries would otherwise be off
    # the board and absent from the roster, leaving the zone unable to place a recorded pick.
    placed = {entry.player_id for entry in roster}
    for pid in sorted(mine - placed):
        if pid not in names:
            continue
        roster.append(DraftRosterEntry(
            player_id=pid, name=names[pid], team=facts.current_team.get(pid),
            primary_position=primary.get(pid), positions=eligible.get(pid),
            value=None, value_source="baseline", injury_status=_injury_for(facts, pid),
        ))

    fit, counts, playoffs = answer["fit"], answer["counts"], answer["playoffs"]
    available = len(rows)
    if rows:
        message = f"Draft board fetched successfully ({available} available of {len(valued) + len(market_only)})"
    else:
        message = f"No {facts.season} player data yet — the board opens on last season's baseline"
    return DraftBoardResp(
        status=ApiStatus.SUCCESS,
        message=message,
        data=rows,
        recommendations=recommendations,
        roster=roster,
        meta=DraftBoardMeta(
            season=facts.season,
            format=scoring.format,
            value_kind=PlayerValueService.value_kind_for(scoring),
            pool_size=len(valued),
            available=available,
            projection_count=counts["projection"],
            baseline_count=counts["baseline"],
            market_only_count=len(market_only),
            projections_as_of=projections_as_of(facts, answer["engine"]),
            market_as_of=facts.market_as_of,
            rank_source=fantasy_client.word(answer["rank_source"]),
            rank_source_requested=session.rank_source,
            market_rank_type=rank_type,
            rank_basis=basis,
            rank_basis_reason=basis_reason,
            rank_basis_requested=session.board_source,
            session_id=session.session_id,
            league_size=league_size,
            roster_slots=roster_slots,
            position_source=("espn" if primary else ("coarse" if any(facts.positions.values()) else "none")),
            position_limits=limits,
            categories=[CategoryDefResp(**c.to_json()) for c in cat_defs],
            # The keys actually weighing zero, which for a category league is what "punted"
            # means; a points league has none to apply and simply echoes what the session stores.
            punts=(list(fit["punts"]) if fit is not None else list(session.punts)),
            category_need=[CategoryNeedResp.model_validate(need) for need in fit["needs"]] if fit is not None else [],
            pace_source=(fantasy_client.word(fit["pace_source"]) if fit is not None else None),
            seats_drafted=(fit["seats_drafted"] if fit is not None else 0),
            lineup=DraftLineupResp.model_validate(answer["lineup"]),
            congestion=_congestion(answer["congestion"]),
            playoffs=DraftPlayoffsResp.model_validate(playoffs) if playoffs is not None else None,
            settings_synced=scoring.settings_synced if scoring.league is not None else None,
            # dd/td weights score 0 against aggregate lines; name them rather than imply the
            # league's weights were fully applied.
            unsupported=([k for k in GAME_ONLY_KEYS if k in scoring.points.weights]
                         if not (scoring.is_categories or facts.priced or facts.priors.game_rates) else []),
            projection_source=facts.priors.projection_source,
            in_season=_in_season(facts, answer["in_season"]),
            live_ranks=_live_ranks(facts, scoring.is_categories),
        ),
    )


def projections_as_of(facts: BoardFacts, engine: Optional[features.EngineState]) -> Optional[date]:
    """The day of the projections the values are from: of those sent, else the day the service's own were built
    (`as_of` is the day it prices from, which is opening day all winter)."""
    if facts.priced and engine is not None:
        built = datetime.fromisoformat(engine["built_at"]).replace(tzinfo=timezone.utc)
        return built.astimezone(EASTERN).date()
    return facts.priors.projections_as_of


def _season_value(facts: BoardFacts, p: features.DraftPlayer) -> Optional[float]:
    return p["season_value"] if facts.priced else None


def _congestion(found: features.CongestionOut) -> DraftCongestionResp:
    return DraftCongestionResp(
        benched_per_week=found["benched_per_week"],
        benched_season=found["benched_season"],
        sample_weeks=list(found["sample_weeks"]),
        season_weeks=found["season_weeks"],
        slots=found["slots"],
        stacks=[DraftStackResp(team=s["team"], count=s["count"], player_ids=list(s["player_ids"]))
                for s in found["stacks"]],
        no_team=list(found["no_team"]),
        evaluated=found["evaluated"],
    )


def _in_season(facts: BoardFacts, found: Optional[features.InSeasonOut]) -> Optional[DraftInSeasonResp]:
    """What a draft held in season valued differently; None before opening night."""
    if facts.reads is None or found is None:
        return None
    return DraftInSeasonResp(
        games_from=date.fromisoformat(found["games_from"]),
        season_as_of=facts.reads.as_of,
        model=found["model"],
        live_as_of=date.fromisoformat(found["live_as_of"]) if found["live_as_of"] else None,
        live=found["live"],
        prior_games=found["prior_games"],
        blended=found["blended"],
        season_only=found["season_only"],
        injured=len(facts.reads.injuries),
        injured_since_projection=found["injured_since_projection"],
    )


def _live_ranks(facts: BoardFacts, categories: bool) -> Optional[DraftLiveRanksResp]:
    """The stored boards the rows' moves and ESPN ranks were read from; None before opening night
    and while nothing near enough is stored."""
    found = facts.ranks
    if found is None:
        return None
    stored = found.board(categories)
    return DraftLiveRanksResp(
        board="categories" if categories else "points",
        as_of=found.as_of, day=found.day, week=found.week,
        espn_as_of=stored.espn_as_of,
    )


# ---- the whole trip --------------------------------------------------------------------------


async def board(
    scoring: "ResolvedScoring", picked: frozenset[int], mine: frozenset[int], session: BoardSession,
) -> DraftBoardResp:
    """The board for one room, worked out by the features service. Raises
    `fantasy_client.unavailable()` (503) when the service can't answer or its answer can't be laid
    out; either is logged `optimizer_answer_failed`."""
    context = {"session_id": session.session_id}
    facts = await db_base.run_db("draft_board.facts", fetch_facts, mine, session.session_id, sport=scoring.sport)
    session = DraftBoardService._with_geometry(session, facts.picks)
    body = await run_cpu("draft_board.request", request_of, scoring, picked, mine, facts, session)
    answer = await asyncio.to_thread(fantasy_client.answer, features.DRAFT_BOARD, body, context)
    try:
        # A player the engine values whom nothing here named yet (it priced him since the stored
        # snapshot was written). The service valued him with no position to go by, so read who he
        # is and ask once more with him among the people: a position cap, his lineup seats and
        # his team's games then count for him as for everyone else.
        unnamed = answer_ids(answer) - set(facts.names) if not facts.priced else set()
        if unnamed:
            positions, names, current_team = await db_base.run_db(
                "draft_board.names", DraftBoardService._read_people, unnamed)
            if names:
                facts.positions.update(positions)
                facts.names.update(names)
                facts.current_team.update(current_team)
                body = await run_cpu("draft_board.request", request_of, scoring, picked, mine, facts, session)
                answer = await asyncio.to_thread(fantasy_client.answer, features.DRAFT_BOARD, body, context)
        return await run_cpu("draft_board.layout", response_of, scoring, picked, mine, facts, session, answer)
    except (KeyError, TypeError, ValueError, OverflowError, ValidationError) as exc:
        raise fantasy_client.failed_here(KIND, exc, context) from None
