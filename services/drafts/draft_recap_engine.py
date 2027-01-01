"""
The draft recap, worked out by the features service ("Facts in Python, processing in Rust",
steps 5b and 5d).

The backend only reads and lays out, the way the board does since step 5a:

- `fetch` reads the room's board facts (`draft_board_engine.fetch_facts`) and its picks in full. A
  draft held in season is priced on the list ESPN had the day it was drafted, the one its drafters
  had in front of them; a preseason one on the market snapshot.
- `request_of` writes them as one request (`typestry.features.RecapRequest`): the board's own request,
  each ranked player's auction value added, the picks, and whose pricing grades the seats (the
  board's own rule about whose board the room is, `draft_recap.grade_basis_for`).
- The service values the pool on the board's ladder and answers every pick, seat and standing
  (`typestry.features.RecapAnswer`): each pick's value against the board and against ESPN's, the seats'
  grades and the projected standings.
- `check` holds the answer to the picks sent, and `response_of` lays it out: the picks' own columns, names and ESPN
  ids, the meta.

A sport whose players' seasons the service has itself (`SportFacts.draft_seasons` says "priced") has only
today's, so what a player was worth on draft day can't be worked out again in June. A completed draft of
one is graded once, and `usr.draft_recaps` keeps the recap for as long as it is of the same draft
(`graded_as`).

`recap` is the whole trip. No Python works a recap out since step 5d: when the service isn't set
up, can't answer, or answers something that can't be laid out, `recap` raises
`fantasy_client.unavailable()` (503 `PRICING_UNAVAILABLE`), and the page and Dime's recap tool get
that error.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import date, datetime
from typing import TYPE_CHECKING, Mapping, Optional

from pydantic import ValidationError
from typestry import features

from core.compute import run_cpu
from cv_core.sports import Sport, get_sport
from db import base as db_base
from db.models.drafts import DraftRecap
from schemas.common import ApiStatus, CategoryDefResp
from schemas.draft import (
    DraftRecapResp,
    RecapCategoryLine,
    RecapH2HCell,
    RecapMeta,
    RecapPickResp,
    RecapSeatResp,
    RecapStandingResp,
)
from services.drafts import draft_board_engine
from services.numbers import fantasy_client
from services.drafts.draft_board_engine import BoardFacts
from services.drafts.draft_board_service import BoardSession
from services.drafts.draft_market import rank_type_for
from services.drafts.draft_recap import RecapPick, grade_basis_for
from services.drafts.draft_service import DraftService
from services.scoring.player_value_service import PlayerValueService
from services.scoring.category_value import rankable_categories
from services.sports import facts_for

if TYPE_CHECKING:  # pragma: no cover
    from services.leagues.owned_teams import OwnedDraftSessionContext
    from services.scoring.resolver import ResolvedScoring


def read_picks(session_id: int, sport: Sport) -> list[RecapPick]:
    """The room's picks in full, detached from the ORM. Sync: call through `run_db`."""
    return [
        RecapPick(
            overall_pick=int(pick.overall_pick),
            round=int(pick.round) if pick.round is not None else None,
            slot=int(pick.slot) if pick.slot is not None else None,
            by_me=bool(pick.by_me),
            source=pick.source,
            player_id=pick.player_id,
            espn_player_id=pick.espn_player_id,
            espn_team_id=int(pick.espn_team_id) if pick.espn_team_id is not None else None,
            player_name=pick.player_name,
            bid=float(pick.bid) if pick.bid is not None else None,
        )
        for pick in DraftService._picks_of(session_id, sport.key)
    ]


def fetch(session_id: int, sport: Sport) -> tuple[BoardFacts, list[RecapPick]]:
    """One trip to the database: the board's facts and the picks. Sync: call through `run_db`."""
    return (draft_board_engine.fetch_facts(frozenset(), session_id, graded=True, sport=sport),
            read_picks(session_id, sport))


def espn_list(scoring: "ResolvedScoring", facts: BoardFacts) -> tuple[Mapping[int, Mapping], Optional[date]]:
    """The ESPN list the room is priced on, in the snapshot's columns, and the morning it is from
    when that is a day in season (None for the preseason snapshot, whose day is `facts.market_as_of`)."""
    stored = facts.ranks.board(scoring.is_categories) if facts.ranks is not None else None
    if stored is None or stored.espn_as_of is None:
        return facts.market, None
    return ({pid: {"overall_rank": now.rank, "auction_value": now.value} for pid, now in stored.espn.items()},
            stored.espn_as_of)


def ordered(picks: list[RecapPick]) -> list[RecapPick]:
    """The picks in the order the recap lists them, which is the order the service answers in."""
    return sorted(picks, key=lambda p: p.overall_pick)


def request_of(
    scoring: "ResolvedScoring", session: "OwnedDraftSessionContext", facts: BoardFacts, picks: list[RecapPick],
) -> features.RecapRequest:
    """One finished room as the service takes it."""
    espn, _day = espn_list(scoring, facts)
    grade_basis, _reason = grade_basis_for(
        scoring.league, session.espn_league_id, espn, rank_type_for(scoring.is_categories), session.draft_type,
    )
    return {
        # The pool is valued for the room as the recap always valued it: its size and rounds, the
        # default playoff weight, nobody taken off
        "board": draft_board_engine.request_of(
            scoring, frozenset(), frozenset(), facts, BoardSession.of(session), auction=True),
        "picks": [
            {"overall_pick": p.overall_pick, "slot": p.slot, "by_me": p.by_me, "player_id": p.player_id,
             "espn_team_id": p.espn_team_id, "bid": p.bid}
            for p in ordered(picks)
        ],
        "draft_type": session.draft_type,
        "grade_basis": grade_basis,
    }


def check(session: "OwnedDraftSessionContext", picks: list[RecapPick], answer: features.RecapAnswer) -> None:
    """Raises ValueError on an answer that is not of the picks sent, or of the seats that made them."""
    if len(answer["picks"]) != len(picks):
        raise ValueError(f"a draft recap of {len(answer['picks'])} picks for {len(picks)} sent")
    for pick, found in zip(ordered(picks), answer["picks"]):
        if found["overall_pick"] != pick.overall_pick or found["player_id"] != pick.player_id:
            raise ValueError(f"the recap answered pick {found['overall_pick']} where pick {pick.overall_pick} was sent")
    # Who sat where is the room's own fact: the seats are the seats that picked, each once, and the
    # user's is the one the room says is theirs (their slot, or with none the seat whose picks are theirs)
    slots = sorted({pick.slot for pick in picks if pick.slot is not None})
    if sorted(seat["slot"] for seat in answer["seats"]) != slots:
        raise ValueError("a recap whose seats are not the seats that picked")
    for seat in answer["seats"]:
        mine = (seat["slot"] == session.my_slot if session.my_slot is not None
                else any(pick.by_me for pick in picks if pick.slot == seat["slot"]))
        if seat["is_me"] != mine:
            raise ValueError(f"a recap that takes seat {seat['slot']} for the wrong side")
    if sorted(standing["slot"] for standing in answer["standings"]) != slots:
        raise ValueError("a recap whose standings are not of the seats that picked")


def response_of(
    scoring: "ResolvedScoring", session: "OwnedDraftSessionContext", facts: BoardFacts, picks: list[RecapPick],
    answer: features.RecapAnswer,
) -> DraftRecapResp:
    """The service's answer, which `check` has passed, laid out as the recap's rows."""
    rank_type = rank_type_for(scoring.is_categories)
    espn, espn_day = espn_list(scoring, facts)
    grade_basis, grade_basis_reason = grade_basis_for(
        scoring.league, session.espn_league_id, espn, rank_type, session.draft_type
    )
    cat_defs = rankable_categories(scoring) if scoring.is_categories else []

    rows = []
    for pick, found in zip(ordered(picks), answer["picks"]):
        # A player the pool values is named as the board names him; anyone else by the pick itself
        named = facts.names.get(pick.player_id) if pick.player_id is not None and found["value"] is not None else None
        name, espn_id = named or (None, None)
        rows.append(RecapPickResp(
            overall_pick=pick.overall_pick,
            round=pick.round,
            slot=pick.slot,
            by_me=pick.by_me,
            source=pick.source,
            player_id=pick.player_id,
            espn_player_id=pick.espn_player_id or espn_id,
            player_name=name or pick.player_name,
            team=found["team"],
            value=found["value"],
            cv_rank=found["cv_rank"],
            market_rank=found["market_rank"],
            adp=found["adp"],
            surplus_cv=found["surplus_cv"],
            surplus_market=found["surplus_market"],
            value_over_slot=found["value_over_slot"],
            market_value=found["market_value"],
            surplus_espn=found["surplus_espn"],
            market_value_over_slot=found["market_value_over_slot"],
            market_value_over_bid=found["market_value_over_bid"],
            bid=pick.bid,
        ))

    seats = [RecapSeatResp.model_validate(seat) for seat in answer["seats"]]
    standings = [
        RecapStandingResp(
            slot=standing["slot"],
            categories=[RecapCategoryLine.model_validate(line) for line in standing["categories"]],
            roto_points=standing["roto_points"],
            roto_rank=standing["roto_rank"],
            season_value=standing["season_value"],
            value_rank=standing["value_rank"],
            expected_wins=standing["expected_wins"],
            h2h=[RecapH2HCell.model_validate(cell) for cell in standing["h2h"]],
        )
        for standing in answer["standings"]
    ]

    league_size = session.league_size
    total_picks = league_size * session.rounds if league_size and session.rounds else None
    made = len(rows)
    mine = next((seat.grade for seat in seats if seat.is_me), None)
    if not made:
        message = "No picks recorded yet"
    else:
        message = (f"{made} picks graded across {f'{len(seats)} seats' if seats else 'no seats'}"
                   + (f"; you drafted a {mine}" if mine else ""))
    return DraftRecapResp(
        status=ApiStatus.SUCCESS,
        message=message,
        data=rows,
        seats=seats,
        standings=standings,
        meta=RecapMeta(
            format=scoring.format,
            value_kind=PlayerValueService.value_kind_for(scoring),
            graded_by=fantasy_client.word(answer["graded_by"]),
            grade_basis=grade_basis,
            grade_basis_reason=grade_basis_reason,
            market_rank_type=rank_type,
            standings_basis="z_sum" if scoring.is_categories else "season_value",
            session_id=session.session_id,
            status=session.status,
            complete=session.status == "completed" or (total_picks is not None and made >= total_picks),
            picks_made=made,
            total_picks=total_picks,
            unscored=answer["unscored"],
            unattributed=answer["unattributed"],
            league_size=league_size,
            rounds=session.rounds,
            my_slot=session.my_slot,
            draft_type=session.draft_type,
            categories=[CategoryDefResp(**c.to_json()) for c in cat_defs],
            projections_as_of=draft_board_engine.projections_as_of(facts, answer["engine"]),
            market_as_of=facts.market_as_of,
            espn_ranks_as_of=espn_day,
        ),
    )


# ---- a recap that is kept ------------------------------------------------------------------------


def graded_as(scoring: "ResolvedScoring", session: "OwnedDraftSessionContext", picks: list[RecapPick]) -> str:
    """What a kept recap is the recap of: the picks, the draft's shape and the league's scoring and lineup. A pick
    corrected later, or a league that changes its categories, is another draft and is graded again."""
    league = scoring.league
    said = [
        [(p.overall_pick, p.slot, p.by_me, p.player_id, p.bid) for p in ordered(picks)],
        session.draft_type, session.pick_order, session.my_slot, session.rounds, session.espn_league_id,
        scoring.fingerprint, sorted((getattr(league, "roster_slots", None) or {}).items()),
    ]
    return hashlib.sha256(json.dumps(said, default=str).encode()).hexdigest()


def _kept(
    scoring: "ResolvedScoring", session: "OwnedDraftSessionContext", sport: Sport,
) -> Optional[DraftRecapResp]:
    """The recap the room was graded with, if it is still the same draft. Sync: call through `run_db`."""
    key = graded_as(scoring, session, read_picks(session.session_id, sport))
    row = DraftRecap.get_or_none((DraftRecap.session == session.session_id) & (DraftRecap.graded_as == key))
    try:
        return DraftRecapResp.model_validate(row.recap) if row is not None else None
    except ValidationError:         # written by a build whose recap had another shape
        return None


def _keep(session_id: int, key: str, day: date, found: DraftRecapResp) -> None:
    """Sync: call through `run_db`. Of two that graded it at once, the first stays."""
    (DraftRecap.insert(session=session_id, graded_as=key, day=day, recap=found.model_dump(mode="json"),
                       created_at=datetime.utcnow()).on_conflict_ignore().execute())


async def recap(scoring: "ResolvedScoring", session: "OwnedDraftSessionContext") -> DraftRecapResp:
    """The recap of one room: the one kept, in a sport that keeps them, else worked out by the features service.
    Raises what `worked_out` does."""
    sport = get_sport(session.sport)
    keeps = facts_for(sport).draft_seasons == "priced" and session.status == "completed"
    if keeps:
        kept = await db_base.run_db("draft_recap.kept", _kept, scoring, session, sport)
        if kept is not None:
            return kept
    picks, found = await worked_out(scoring, session)
    day = found.meta.projections_as_of if found.meta is not None else None
    if keeps and picks and day is not None:
        await db_base.run_db(
            "draft_recap.keep", _keep, session.session_id, graded_as(scoring, session, picks), day, found)
    return found


async def worked_out(
    scoring: "ResolvedScoring", session: "OwnedDraftSessionContext",
) -> tuple[list[RecapPick], DraftRecapResp]:
    """A room's picks, and its recap as the features service has it now. Raises
    `fantasy_client.unavailable()` (503) when the service can't answer or its answer can't be laid
    out; either is logged `optimizer_answer_failed`."""
    context = {"session_id": session.session_id}
    facts, picks = await db_base.run_db("draft_recap.facts", fetch, session.session_id, get_sport(session.sport))
    body = await run_cpu("draft_recap.request", request_of, scoring, session, facts, picks)
    answer = await asyncio.to_thread(fantasy_client.answer, features.DRAFT_RECAP, body, context,
                                     check=lambda found: check(session, picks, found))
    try:
        return picks, await run_cpu("draft_recap.layout", response_of, scoring, session, facts, picks, answer)
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise fantasy_client.failed_here(features.DRAFT_RECAP.name, exc, context) from None
