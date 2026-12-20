"""
The draft recap, worked out by the features service ("Facts in Python, processing in Rust",
step 5b).

`services.draft_recap_service` read a room's board inputs and its picks and worked the recap out in
Python: the ladder (`DraftBoardService.rank_pool`), each pick's value against the board and against
ESPN's, the seats' grades and the projected standings (`services.draft_recap.build_recap`). Here
the backend only reads and lays out, the way the board does since step 5a:

- `fetch` reads the room's board facts (`draft_board_engine.fetch_facts`) and its picks in full.
- `request_of` writes them as one request (`fantasy::recap::RecapRequest`): the board's own request,
  each ranked player's auction value added, the picks, and whose pricing grades the seats (the
  board's own rule about whose board the room is, `draft_recap.grade_basis_for`).
- The service values the pool on the board's ladder and answers every pick, seat and standing
  (`fantasy::recap::recap`).
- `response_of` lays the answer out: the picks' own columns, names and ESPN ids, the meta.

`recap` is the whole trip. It raises `fantasy_client.unavailable()` when the service can't answer,
and `DraftRecapService.get_recap` then works the recap out in Python as before. That fallback goes
with the Python twins in step 5d.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Mapping

from pydantic import ValidationError

from core.compute import run_cpu
from db import base as db_base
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
from services import draft_board_engine, fantasy_client
from services.draft_board_engine import BoardFacts
from services.draft_board_service import BoardSession
from services.draft_market import rank_type_for
from services.draft_recap import RecapPick, grade_basis_for
from services.draft_service import DraftService
from services.player_value_service import PlayerValueService
from services.scoring.category_value import rankable_categories

if TYPE_CHECKING:  # pragma: no cover
    from api.deps import OwnedDraftSessionContext
    from services.scoring.resolver import ResolvedScoring

KIND = "draft_recap"


def read_picks(session_id: int) -> list[RecapPick]:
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
        for pick in DraftService._picks_of(session_id)
    ]


def fetch(session_id: int) -> tuple[BoardFacts, list[RecapPick]]:
    """One trip to the database: the board's facts and the picks. Sync: call through `run_db`."""
    return draft_board_engine.fetch_facts(frozenset(), session_id), read_picks(session_id)


def ordered(picks: list[RecapPick]) -> list[RecapPick]:
    """The picks in the order the recap lists them, which is the order the service answers in."""
    return sorted(picks, key=lambda p: p.overall_pick)


def request_of(
    scoring: "ResolvedScoring", session: "OwnedDraftSessionContext", facts: BoardFacts, picks: list[RecapPick],
) -> dict[str, Any]:
    """One finished room as the service takes it (`fantasy::recap::RecapRequest`)."""
    grade_basis, _reason = grade_basis_for(
        scoring.league, session.espn_league_id, facts.market, rank_type_for(scoring.is_categories),
        session.draft_type,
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


def _check(picks: int):
    def check(answer: Mapping[str, Any]) -> None:
        """A recap's parts, one answered pick per pick sent (`fantasy_client.answer`)."""
        for key in ("picks", "seats", "standings"):
            if not isinstance(answer.get(key), list):
                raise ValueError(f"a draft recap without its {key}")
        if len(answer["picks"]) != picks:
            raise ValueError(f"a draft recap of {len(answer['picks'])} picks for {picks} sent")
        if not isinstance(answer.get("graded_by"), str):
            raise ValueError("a draft recap without what it graded by")
    return check


def response_of(
    scoring: "ResolvedScoring", session: "OwnedDraftSessionContext", facts: BoardFacts, picks: list[RecapPick],
    answer: Mapping[str, Any],
) -> DraftRecapResp:
    """The service's answer laid out as the recap's rows."""
    rank_type = rank_type_for(scoring.is_categories)
    grade_basis, grade_basis_reason = grade_basis_for(
        scoring.league, session.espn_league_id, facts.market, rank_type, session.draft_type
    )
    cat_defs = rankable_categories(scoring) if scoring.is_categories else []

    rows = []
    for pick, found in zip(ordered(picks), answer["picks"]):
        if found["overall_pick"] != pick.overall_pick or found.get("player_id") != pick.player_id:
            raise ValueError(f"the recap answered pick {found['overall_pick']} where pick {pick.overall_pick} was sent")
        # A player the pool values is named as the board names him; anyone else by the pick itself
        valued = found.get("value") is not None
        name, espn_id = facts.names.get(pick.player_id, (None, None)) if valued else (None, None)
        rows.append(RecapPickResp(
            overall_pick=pick.overall_pick,
            round=pick.round,
            slot=pick.slot,
            by_me=pick.by_me,
            source=pick.source,
            player_id=pick.player_id,
            espn_player_id=pick.espn_player_id or espn_id,
            player_name=name or pick.player_name,
            team=found.get("team"),
            value=found.get("value"),
            cv_rank=found.get("cv_rank"),
            market_rank=found.get("market_rank"),
            adp=found.get("adp"),
            surplus_cv=found.get("surplus_cv"),
            surplus_market=found.get("surplus_market"),
            value_over_slot=found.get("value_over_slot"),
            market_value=found.get("market_value"),
            surplus_espn=found.get("surplus_espn"),
            market_value_over_slot=found.get("market_value_over_slot"),
            market_value_over_bid=found.get("market_value_over_bid"),
            bid=pick.bid,
        ))

    seats = [RecapSeatResp(**seat) for seat in answer["seats"]]
    # Who sat where is the room's own fact: the seats are the seats that picked, each once, and the
    # user's is the one the room says is theirs (their slot, or with none the seat whose picks are theirs)
    slots = sorted({pick.slot for pick in picks if pick.slot is not None})
    if sorted(seat.slot for seat in seats) != slots:
        raise ValueError("a recap whose seats are not the seats that picked")
    for seat in seats:
        mine = (seat.slot == session.my_slot if session.my_slot is not None
                else any(pick.by_me for pick in picks if pick.slot == seat.slot))
        if seat.is_me != mine:
            raise ValueError(f"a recap that takes seat {seat.slot} for the wrong side")
    standings = [
        RecapStandingResp(
            slot=standing["slot"],
            categories=[RecapCategoryLine(**line) for line in standing["categories"]],
            roto_points=standing.get("roto_points"),
            roto_rank=standing.get("roto_rank"),
            season_value=standing.get("season_value"),
            value_rank=standing.get("value_rank"),
            expected_wins=standing.get("expected_wins"),
            h2h=[RecapH2HCell(**cell) for cell in standing["h2h"]],
        )
        for standing in answer["standings"]
    ]
    if sorted(standing.slot for standing in standings) != slots:
        raise ValueError("a recap whose standings are not of the seats that picked")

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
            graded_by=answer["graded_by"],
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
            projections_as_of=facts.priors.projections_as_of,
            market_as_of=facts.market_as_of,
        ),
    )


async def recap(scoring: "ResolvedScoring", session: "OwnedDraftSessionContext") -> DraftRecapResp:
    """The recap of one room, worked out by the features service. Raises
    `fantasy_client.unavailable()` (503) when the service can't answer or its answer can't be laid
    out; either is logged `optimizer_answer_failed`."""
    context = {"session_id": session.session_id}
    facts, picks = await db_base.run_db("draft_recap.facts", fetch, session.session_id)
    body = await run_cpu("draft_recap.request", request_of, scoring, session, facts, picks)
    answer = await asyncio.to_thread(fantasy_client.answer, KIND, body, context, check=_check(len(picks)))
    try:
        return await run_cpu("draft_recap.layout", response_of, scoring, session, facts, picks, answer)
    except (KeyError, TypeError, ValueError, OverflowError, ValidationError) as exc:
        raise fantasy_client.failed(KIND, exc, context) from None
