"""
Whose teams a fact from outside is about, as a step of a durable flow on Restate (Backboard row `restate-flows`).

    data platform   a look at a source, or at a night, finds verdicts, news or a schedule that has changed
    flows   Facts/take   ->  backend  /flows/facts      `take`: who hears it
    flows:  Team/{team} hears what is about its players, and the teams whose times moved look again

The data platform says what has changed in the NBA, and nothing about whose player it is. That is answered here:

- a verdict or a news item goes to the teams Dime listens on (check-ins on and Late scratches at AI, for an owner with
  CV AI access) that have the player on their roster as Dime last read it (services/dime/rosters.py);
- a schedule that moved goes to every team with a time that rests on a tip-off: its daily actions, its lineup
  (services/moves/pre_game.py), or Dime's next check-in.

It only reads, so a step that runs again says the same. What a team hears it judges for itself (services/dime/events.py).
A late scratch has a flow of its own (services/steps/late_scratch_flow.py).
"""

from __future__ import annotations

from datetime import datetime, timezone

from cv_core.db.models.nba.news import NewsItem, NewsItemPlayer
from cv_core.db.models.teams import Team
from cv_core.logging import get_logger
from db.base import run_db
from db.models.autopilot import Autopilot
from schemas.flows import CameIn, FactsAnswer, HeardByTeam, LookAtTeam, Timer
from services.moves import pre_game
from services.dime import checkins, events, rosters

log = get_logger("facts_flow")


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def take(req: CameIn) -> FactsAnswer:
    got = await run_db("facts.take", _take, req, _now())
    log.info("facts_taken", did=got.did, teams=[h.team_id for h in got.heard], timed=len(got.timed))
    return got


def _take(req: CameIn, now: datetime) -> FactsAnswer:
    did: list[str] = []
    heard: list[HeardByTeam] = []
    timed: list[Timer] = []
    if req.verdicts or req.news:
        heard = _heard(req, now)
        did.append(f"{len(req.verdicts)} verdicts and {len(req.news)} news items, heard by {len(heard)} teams")
    if req.schedule_moved:
        timed = [Timer(object="Team", key=str(team_id), due_at=now) for team_id in _on_the_schedule(now)]
        did.append(f"the schedule moved: {len(timed)} teams look again")
    return FactsAnswer(did="; ".join(did) or "nothing came in", heard=heard, timed=timed)


def _dimes() -> list[Autopilot]:
    """The teams Dime's check-ins are on for, and still their owner's."""
    return list(Autopilot.select(Autopilot)
                .join(Team, on=((Autopilot.team_id == Team.team_id) & (Autopilot.user_id == Team.user_id)))
                .where(Autopilot.paused_at.is_null()).order_by(Autopilot.team_id))


def _on_the_schedule(now: datetime) -> list[int]:
    return sorted({row.team_id_id for row in _dimes()} | set(pre_game.read(now)))


def _heard(req: CameIn, now: datetime) -> list[HeardByTeam]:
    if not events.enabled():
        return []
    listening = [row.team_id_id for row in _dimes() if events.watches(row) and checkins.allowed(row.team_id_id, row.user_id_id)]
    about = _about(req.news, now) if req.news else {}
    players = {v.player_id for v in req.verdicts} | {p for on_it in about.values() for p in on_it}
    if not listening or not players:
        return []
    out: list[HeardByTeam] = []
    for team_id, mine in sorted(rosters.having(players, listening).items()):
        out.append(HeardByTeam(team_id=team_id, heard=LookAtTeam(
            verdicts=[v for v in req.verdicts if v.player_id in mine],
            news=[item for item in req.news if about.get(item, set()) & mine])))
    return out


def _about(items: list[int], now: datetime) -> dict[int, set[int]]:
    """The players each news item is about, of the kinds Dime answers and while it is fresh."""
    out: dict[int, set[int]] = {}
    for item, player in (NewsItemPlayer.select(NewsItemPlayer.news_item, NewsItemPlayer.player)
                         .join(NewsItem, on=(NewsItemPlayer.news_item == NewsItem.id))
                         .where(NewsItem.id.in_(items), NewsItem.kind.in_(events.NEWS_KINDS),
                                NewsItem.published_at >= now - events.NEWS_FRESH).tuples()):
        out.setdefault(item, set()).add(player)
    return out
