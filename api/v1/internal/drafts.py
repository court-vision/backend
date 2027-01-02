"""
Draft Lab routes: draft sessions, their picks, and the board scored for either.

A session (`usr.draft_sessions` + `usr.draft_picks`) is the room's state; the
board (`GET /drafts/{session_id}/board`) is derived from it on every read and
never stored: picks come from the session, so undo and corrections are a single
source of truth.
"""

from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query

from api.deps import (
    OwnedDraftSessionContext,
    UserContext,
    get_db_user,
    get_owned_session,
    load_session_league_info,
)
from core.responses import respond
from schemas.draft import (
    DraftBoardResp,
    DraftImportResponse,
    DraftRecapResp,
    DraftInitSyncRequest,
    DraftInitSyncResponse,
    DraftPickCreate,
    DraftPickDeleteResponse,
    DraftPickResponse,
    DraftSessionCreate,
    DraftSessionDeleteResponse,
    DraftSessionListResponse,
    DraftSessionResponse,
    DraftSessionUpdate,
    MockAdvanceRequest,
    MockAdvanceResponse,
)
from services.drafts.draft_board_service import BoardSession, DraftBoardService, playoff_weight_of
from services.drafts.draft_import_service import DraftImportService
from services.drafts.draft_mock_service import DraftMockService
from services.drafts.draft_recap_service import DraftRecapService
from services.drafts.draft_service import DraftService
from services.drafts.draft_adoption_service import DraftAdoptionService
from services.drafts.draft_sync_service import DraftSyncService
from services.scoring.resolver import resolve_scoring_for_room

router = APIRouter(prefix="/drafts", tags=["Drafts"])


_PLAYOFF_WEIGHT_DOC = (
    "How many regular-season games one game in the league's fantasy-playoff weeks counts as "
    "in Court Vision's value: 1 (playoffs weigh nothing extra) to 4, snapped to 1, 1.5, 2, 3 "
    "or 4. Default 2. Moves `cv_rank`, `season_games` and the recommendations; ESPN's order "
    "never moves with it. `meta.playoffs` names the weeks and echoes the weight used."
)


@router.post(
    "",
    response_model=DraftSessionResponse,
    summary="Start a draft session",
    description=(
        "Creates a draft room. With a `team_id`, everything the provider already told us is "
        "prefilled from that team's synced league: draft type, pick order, rounds (the league's "
        "draftable roster spots, starters plus bench) and the keeper allowance. Omit `team_id` for "
        "generic settings: a snake of the sport's standard league, 13 rounds in basketball.\n\n"
        "A `live` room without a `team_id` is `league_pending`: for a league joined minutes before "
        "its draft. It opens on the generic settings and, when the Draft Tap connects, links to "
        "that ESPN draft, syncs the league and adds your team there (`sync/init`).\n\n"
        "`kind` says where the picks come from. `live` follows the team's own ESPN draft and is "
        "linked to it at once — one active live room per league, so a second is refused with the "
        "first's id. `mock` follows an ESPN mock lobby and links to the first one it reconciles "
        "with. `manual` follows nothing.\n\n"
        "`my_slot` is never prefilled. A room that follows an ESPN draft can go without it: ESPN says "
        "which seat is yours when the Draft Tap connects. In any other room only the caller knows."
    ),
    responses={
        200: {"description": "Session created"},
        400: {"description": "Slot outside the draft, a live room without a synced ESPN league, or a sport "
                             "without draft rooms (SPORT_NOT_SUPPORTED)"},
        404: {"description": "No such team, or it does not belong to the caller"},
        409: {"description": "An active room already follows that ESPN draft (`existing_session_id`)"},
        422: {"description": "Invalid session fields"},
    },
)
async def create_draft_session(req: DraftSessionCreate, user: UserContext = Depends(get_db_user)):
    return respond(await DraftService.create_session(user.user_id, req))


@router.get(
    "",
    response_model=DraftSessionListResponse,
    summary="List the caller's draft sessions",
    description="Newest first, each with its pick count and whose turn is next. Picks themselves are on the detail route.",
    responses={200: {"description": "Sessions retrieved (empty list before the first draft)"}},
)
async def list_draft_sessions(user: UserContext = Depends(get_db_user)):
    return respond(await DraftService.list_sessions(user.user_id))


@router.get(
    "/{session_id}",
    response_model=DraftSessionResponse,
    summary="Get one draft session with its picks",
    responses={
        200: {"description": "Session retrieved"},
        404: {"description": "No such session, or it does not belong to the caller"},
    },
)
async def get_draft_session(session: OwnedDraftSessionContext = Depends(get_owned_session)):
    return respond(await DraftService.get_session(session.session_id))


@router.patch(
    "/{session_id}",
    response_model=DraftSessionResponse,
    summary="Update a draft session",
    description=(
        "Partial update — only the fields present in the body are written. Used for confirming or "
        "correcting `my_slot`, editing pre-designated `keepers`, setting the `punts` this room is "
        "drafting around, and closing the room (`status: completed`, which stamps `completed_at` "
        "the first time).\n\n"
        "`punts` must be categories this league actually scores; a points-scored room has none, "
        "and an empty list clears the build.\n\n"
        "Changing `draft_type` or `pick_order` re-derives the round and slot of every recorded "
        "pick. A change that would leave the session inconsistent — a slot outside the new pick "
        "order, or a draft resized shorter than the picks already recorded — is refused."
        "\n\n`name` renames the room. `espn_league_id` links it to one ESPN draft (a real league's "
        "id, or a mock lobby's): exclusive — one active room per draft, refused with the other "
        "room's id otherwise — and an explicit null unlinks."
    ),
    responses={
        200: {"description": "Session updated"},
        400: {
            "description": (
                "Slot outside the draft, a draft resized shorter than its recorded picks, or "
                "punts this league cannot score"
            )
        },
        404: {"description": "No such session, or it does not belong to the caller"},
        409: {"description": "Another active room already follows that ESPN draft (`existing_session_id`)"},
        422: {"description": "Empty or invalid update"},
    },
)
async def update_draft_session(
    req: DraftSessionUpdate, session: OwnedDraftSessionContext = Depends(get_owned_session)
):
    return respond(await DraftService.update_session(session.session_id, req))


@router.delete(
    "/{session_id}",
    response_model=DraftSessionDeleteResponse,
    summary="Delete a draft session",
    description=(
        "Removes the room and every pick recorded in it. There is no undo: a finished draft is "
        "better closed (`status: completed`) than deleted."
    ),
    responses={
        200: {"description": "Session deleted"},
        404: {"description": "No such session, or it does not belong to the caller"},
    },
)
async def delete_draft_session(session: OwnedDraftSessionContext = Depends(get_owned_session)):
    return respond(await DraftService.delete_session(session.session_id))


@router.get(
    "/{session_id}/board",
    response_model=DraftBoardResp,
    summary="Get the draft board for a session",
    description=(
        "The room's board: every draftable player valued for this league, with pick state taken "
        "from the session, and with recommendations for the caller's next "
        "pick — every component of the score visible (`season_value`, `vorp`, `punts`, "
        "`injury`, `congestion`), all in season-value points. Every row the caller "
        "can still draft carries the same number as `room_score`, and its place by it as "
        "`room_rank`; `board=my_team` returns the rows in that order.\n\n"
        "Players the league's hard position caps have made undraftable for the caller are flagged "
        "`cap_blocked` (shown greyed, never hidden) and are excluded from the recommendations.\n\n"
        "`roster` lists the caller's drafted players with primary position, eligible slots and NBA "
        "team — what the roster zone needs to fill lineup slots, count caps and flag stacking.\n\n"
        "Category leagues additionally carry `fit_value`/`fit_rank` — the board re-scored for this "
        "roster's needs, with the session's `punts` at zero weight — and `meta.category_need`, "
        "which says how far the roster trails an average team in each category. The punts are "
        "part of the score (`punts`); the needs are shown on every recommendation as "
        "`category_fit` and deliberately left out of it.\n\n"
        "Rows with market data carry `availability` (`likely`/`tossup`/`gone`) for the caller's "
        "next pick — the pick after that while the caller is on the clock. In a draft held in "
        "season it goes by ESPN's rank that morning, not by the preseason's ADP.\n\n"
        "Rows come back in the order `meta.rank_basis` names: ESPN's published rank for the "
        "league's format in an ESPN room (a league ESPN runs, a room with no league, or one "
        "following an ESPN draft), with `board_rank` as each row's place and players ESPN does "
        "not rank trailing in CV order; Court Vision's rank for a league elsewhere, or while no "
        "market snapshot exists; `room_rank` when `board=my_team` asked for it. "
        "`meta.rank_basis_reason` says which.\n\n"
        "`rank_source` chooses what orders the recommendations: Court Vision's room-aware pick "
        "(the default), or the best remaining on ESPN's board. Every component is computed "
        "either way, so switching views never changes the numbers on a card — only which of "
        "the two opinions put it at the top."
    ),
    responses={
        200: {"description": "Board retrieved successfully (empty data with a message before any season data exists)"},
        404: {"description": "No such session, or it does not belong to the caller"},
        503: {"description": "The features service couldn't work the board out (PRICING_UNAVAILABLE)"},
    },
)
async def get_draft_session_board(
    board: Literal["espn", "cv", "my_team"] = Query(
        default="espn",
        description=(
            "Whose rankings order the rows. `espn` (the default) is ESPN's published draft rank "
            "for this league's format — the order an ESPN draft room shows — wherever the room can "
            "have it; `cv` is Court Vision's ranking, the opt-in; `my_team` is that ranking "
            "re-ordered for the caller's roster (`room_rank`: value over replacement under the "
            "room's punts, less the starts the roster could not use), which moves with every "
            "pick. `meta.rank_basis` says which actually ran and "
            "`meta.rank_basis_reason` why."
        ),
    ),
    rank_source: Literal["cv", "espn"] = Query(
        default="cv",
        description=(
            "What orders `recommendations`. `cv` (the default) is Court Vision's room-aware "
            "pick — value over replacement with the room's punts and lineup congestion applied; `espn` takes the best "
            "remaining on ESPN's own board for this league's format. Every component is "
            "computed either way, so switching never changes a card's numbers, only which "
            "opinion put it on top. `espn` falls back to `cv` when no market snapshot exists; "
            "`meta.rank_source` says which actually ran."
        ),
    ),
    playoff_weight: Optional[float] = Query(
        default=None,
        ge=1.0,
        le=4.0,
        description=_PLAYOFF_WEIGHT_DOC,
    ),
    session: OwnedDraftSessionContext = Depends(get_owned_session),
):
    # `get_owned_session` already loaded the league, so scoring resolution is pure.
    scoring = resolve_scoring_for_room(session.league, session.scoring_format, session.sport)
    return respond(await DraftBoardService.get_board(
        scoring, session=BoardSession.of(
            session, rank_source=rank_source, board_source=board,
            playoff_weight=playoff_weight_of(playoff_weight),
        )
    ))


@router.post(
    "/{session_id}/picks",
    response_model=DraftPickResponse,
    summary="Record a pick",
    description=(
        "Appends a pick. `overall_pick` defaults to the session's lowest unused number, so the "
        "normal path is to post the player alone; passing it explicitly is how a correction lands "
        "in a hole an undo left. The player is resolved our id → ESPN id → normalized name, and a "
        "pick whose player our tables don't have yet is still recorded with the provider identity. "
        "A player already in the session cannot be recorded a second time — undo the earlier pick "
        "to correct it.\n\n"
        "`source: keeper` records a keeper at the pick its round costs (the session's `keepers` "
        "carry that number as `overall_pick`). A keeper pick leaves the board like any other but "
        "never counts as the draft front: whose-turn arithmetic steps over it, so it is checked "
        "against the session's designated keepers rather than taken on trust. `source: mock` is "
        "rejected here — it claims the autopicker made the pick, which only the server may say."
    ),
    responses={
        200: {"description": "Pick recorded"},
        400: {"description": "Pick past the end of the draft"},
        404: {"description": "No such session/player, or the session does not belong to the caller"},
        409: {"description": "That pick number is already recorded, or that player already is"},
        422: {"description": "A pick that identifies no player"},
    },
)
async def add_draft_pick(
    req: DraftPickCreate, session: OwnedDraftSessionContext = Depends(get_owned_session)
):
    return respond(await DraftService.add_pick(session.session_id, req))


@router.delete(
    "/{session_id}/picks/{overall_pick}",
    response_model=DraftPickDeleteResponse,
    summary="Undo a pick",
    description=(
        "Removes one pick by its overall number. The number becomes the next default, so a "
        "mis-entered pick is re-recorded in place.\n\n"
        "A room that follows an ESPN draft may only undo what Court Vision recorded itself — a "
        "hand-entered pick or the autopicker's. A pick ESPN reported is ESPN's record: removing it "
        "here would change nothing on their side and the next sync would restore it, so it is "
        "refused with `DRAFT_PICK_NOT_UNDOABLE`. The room that hears ESPN say a pick was undone "
        "names the player in `undone_on_espn`, and then ESPN's pick goes too, while it is still his.\n\n"
        "`and_later` takes the draft back to where the pick was made: every later pick goes with it, all "
        "or none, keepers left out."
    ),
    responses={
        200: {"description": "Pick undone"},
        400: {"description": "The pick is ESPN's, not this room's, to undo"},
        404: {"description": "No such session or pick, or the session does not belong to the caller"},
    },
)
async def remove_draft_pick(
    overall_pick: int,
    undone_on_espn: Optional[int] = Query(
        None,
        description="ESPN's draft room says its commissioner undid this pick, and the room follows it: the ESPN id "
        "of the player whose pick it was. When the number is another player's by now, there is nothing to undo (404)",
    ),
    and_later: bool = Query(False, description="Undo every pick made after it as well"),
    session: OwnedDraftSessionContext = Depends(get_owned_session),
):
    return respond(await DraftService.remove_pick(session.session_id, overall_pick, undone_on_espn, and_later))


@router.post(
    "/{session_id}/sync/init",
    response_model=DraftInitSyncResponse,
    summary="Reconcile a session with the ESPN draft room's INIT frame",
    description=(
        "Decodes the ESPN draft room's INIT snapshot and folds it into this session. On a session "
        "with no picks yet it sets the pick order, slot, rounds and draft type from the room; on one "
        "that has picks it fills in an empty slot, if its pick order is the same, and only reports the rest. Then "
        "it records every pick the room has made, at that pick's ESPN number, skipping the ones "
        "already recorded and reporting (never overwriting) any that disagree.\n\n"
        "Idempotent by design: the room's tab posts this on every connect, so a reconnect re-posts "
        "the whole snapshot and only the newly-made picks are inserted.\n\n"
        "A `league_pending` room (a live room started without a team) links to the ESPN draft "
        "this INIT came from and then adopts its league: the league's settings are synced and "
        "your team in it is added to your account, as the add-team flow would, and the room takes "
        "the league's scoring and roster. `league_adopted` reports it; when ESPN cannot be read "
        "`league_adoption_error` says why and the next connect tries again."
    ),
    responses={
        200: {"description": "Reconciled — see `inserted`, `skipped`, `conflicts`, `warnings`"},
        400: {"description": "The payload is not a decodable INIT frame"},
        404: {"description": "No such session, or it does not belong to the caller"},
        409: {"description": "The ESPN room belongs to a different league than this session"},
    },
)
async def sync_draft_init(
    req: DraftInitSyncRequest, session: OwnedDraftSessionContext = Depends(get_owned_session)
):
    resp = await DraftSyncService.sync_init(session.session_id, req)
    # A league-pending room (live, no team) adopts the league it just linked to.
    return respond(await DraftAdoptionService.adopt_after_init(session.session_id, session.user_id, resp))


@router.post(
    "/{session_id}/mock/advance",
    response_model=MockAdvanceResponse,
    summary="Run the mock autopicker",
    description=(
        "Plays the draft forward from where it stands. `until: my_turn` runs the other seats up "
        "to — not including — your next pick, so the room lands on the clock at your pick; "
        "with no turn of yours left it runs to the end, which is how a mock "
        "finishes on that button alone. `until: end` runs every remaining pick, yours included, "
        "and completes the session.\n\n"
        "Each seat takes the best available by ADP (ESPN's editorial rank where there is no ADP), "
        "or in season by ESPN's rank that morning (`drafted_by`), "
        "with a small preference for reaching a few names down the board, and never past a hard "
        "position cap — if every remaining player would break the caps of the seat on the clock, "
        "the run stops and says so rather than breaching one. There is no roster-need modelling: "
        "the other seats are a clock, not opponents, and neither is your own seat under `end`. "
        "Stop at your turn and read the board if you want the pick made well.\n\n"
        "Deterministic: every pick is seeded from `(session_id, overall_pick)`, so advancing a "
        "room turn by turn produces exactly the draft advancing it in one call would, and a mock "
        "replays identically. A different room drafts differently, on purpose.\n\n"
        "Mock rooms only, and only ones following nothing. A manual or live room is tracking a "
        "real draft, and a mock room already linked to an ESPN lobby takes its picks from there — "
        "simulating over either would be fiction. Picks are recorded `source: mock` and undo one "
        "by one like any other.\n\n"
        "Before ESPN publishes a market snapshot for the season the seats fall back to CV value "
        "and the response says so (`fallback`).\n\n"
        "The seats' picks are decided by the features service. When it can't answer, nothing is "
        "simulated and the room is as it was (503). The board for the pick the room lands on is "
        "its own read, with its own 503: the picks an advance recorded stay recorded."
    ),
    responses={
        200: {"description": "Advanced — see `picks_made`, `stopped_at`, `stopped_reason`, `fallback`"},
        400: {"description": "No pick order or round count, an auction room, or no slot to stop at"},
        404: {"description": "No such session, or it does not belong to the caller"},
        409: {"description": "Not a mock room, a mock room already following an ESPN draft, or a draft that is not active"},
        422: {"description": "`until` is neither `my_turn` nor `end`"},
        503: {"description": "The features service couldn't decide the picks (PRICING_UNAVAILABLE); nothing was written"},
    },
)
async def advance_mock_draft(
    req: MockAdvanceRequest, session: OwnedDraftSessionContext = Depends(get_owned_session)
):
    return respond(await DraftMockService.advance(session.session_id, req))


@router.get(
    "/{session_id}/recap",
    response_model=DraftRecapResp,
    summary="Grade a finished draft",
    description=(
        "The session's own picks, priced against the board they were drafted from — however they "
        "were recorded (by hand, from a live ESPN room, from an import, or by the autopicker).\n\n"
        "Each pick carries `value_over_slot`: what the player was worth against the player CV "
        "ranked at that pick number. `surplus_cv` and `surplus_market` say the same in rank terms, "
        "against our board and against ESPN's ADP.\n\n"
        "ESPN's ranks and prices are those of the day the room was drafted when that was in season "
        "(`meta.espn_ranks_as_of`), so the grade goes by the list the room drafted from; ADP is "
        "always the preseason's.\n\n"
        "Seats are graded A–F on the sum of their picks' `value_over_slot`, **ranked against the "
        "other seats in this room only** — a grade says who drafted best here, not how the room "
        "compares to any other league. An auction has no value ladder to price a pick number "
        "against, so those rooms grade on total value instead (`meta.graded_by`).\n\n"
        "Category leagues also project the standings: each seat's per-category z-sum ranked into "
        "roto points, plus the categories it would win against every other seat. That is an "
        "approximation from the draft, not a season simulation (`meta.standings_basis`). Points "
        "leagues get projected season value per seat.\n\n"
        "A pick whose player never resolved, or who has no line to value, is listed with a null "
        "`value` and left out of its seat's sums — never dropped, and never charged to the seat.\n\n"
        "Available before a draft finishes as well: `meta.complete` and `picks_made` say how far "
        "it got."
    ),
    responses={
        200: {"description": "Recap built (empty data with a message when the room has no picks)"},
        404: {"description": "No such session, or it does not belong to the caller"},
        503: {"description": "The features service couldn't work the recap out (PRICING_UNAVAILABLE)"},
    },
)
async def get_draft_recap(session: OwnedDraftSessionContext = Depends(get_owned_session)):
    # `get_owned_session` already loaded the league, so scoring resolution is pure.
    scoring = resolve_scoring_for_room(session.league, session.scoring_format, session.sport)
    return respond(await DraftRecapService.get_recap(scoring, session))


@router.post(
    "/{session_id}/import",
    response_model=DraftImportResponse,
    summary="Import a finished ESPN draft",
    description=(
        "Records a completed ESPN draft into this session, so a draft run without the room still "
        "gets a recap.\n\n"
        "Only after the fact: ESPN writes the picks into `mDraftDetail` when the draft completes, "
        "atomically with its `drafted` flag, and shows every slot empty until then — an unfinished "
        "draft answers 409 `DRAFT_NOT_COMPLETE` rather than importing a skeleton. While a draft is "
        "running, the tap (`/sync/init` plus live picks) is what tracks it.\n\n"
        "An empty session takes its pick order, slot, length and type from the draft; one that "
        "already holds picks keeps its own and reports the disagreements as `warnings`. Picks are "
        "recorded `source: import` (ESPN's keepers as `keeper`), and `by_me` is the team whose "
        "name matches the session team's.\n\n"
        "Idempotent: re-importing skips every pick already held and reports any that disagree "
        "instead of overwriting them. The session is marked completed either way."
    ),
    responses={
        200: {"description": "Imported — see `inserted`, `skipped`, `conflicts`, `header_applied`"},
        400: {"description": "The room has no team, the provider is not ESPN, or the team is not in the league"},
        401: {"description": "The stored ESPN credentials were rejected"},
        404: {"description": "No such session, or it does not belong to the caller"},
        409: {"description": "The draft has not finished, the room is simulated, or it follows a different ESPN draft"},
    },
)
async def import_draft(session: OwnedDraftSessionContext = Depends(get_owned_session)):
    # Credentials are hydrated here and nowhere else on the draft routes: this
    # is the only one that talks to a provider.
    league_info = await load_session_league_info(session)
    return respond(await DraftImportService.import_draft(session.session_id, league_info))
