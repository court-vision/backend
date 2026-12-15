"""
Unit tests for the streaming line (the Analysis desk plan, step 3).

services/streaming_line_service.py is run with its reads faked and the features service's line
answered (`rust_line`): what it is asked, and the rows and notes made of its answer. The line itself
(the lanes, who holds them, what each player adds) is the service's own since Rust plan step 7c.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core.errors import BadRequestError
from schemas.common import FantasyProvider
from schemas.lineup_editor import AcquisitionState
from schemas.streaming_line import StreamingLineData
from services import league_projection as lp
from services import league_projection_service as lps
from services import league_values_service as lvs
from services import streaming_line_service as sls

pytestmark = pytest.mark.unit

TUE = date(2026, 12, 1)
EVERYONE = frozenset({"ATL", "BOS", "DEN"})


def proj(name, team, value, timeline=(), slot=None):
    return lp.ProjPlayer(name=name, team=team, value=value, slots=frozenset({"UT"}), timeline=tuple(timeline),
                         slot=slot)


# ------------------------------- the service's pieces ------------------------------- #


def test_the_slots_are_the_league_s_active_ones_by_id():
    payload = {"settings": {"rosterSettings": {"lineupSlotCounts": {"0": 1, "5": 1, "11": 3, "12": 3, "13": 1,
                                                                    "4": 0}}}}
    assert sls.slot_counts(payload) == {0: 1, 5: 1, 11: 3}


def test_each_matchup_gets_its_own_adds():
    per_day = AcquisitionState(per="game_day", per_game_day=1, matchup_used=2, season_limit=None)
    # the current matchup: 6 game days less 2 used and 1 scheduled; a later one its whole 7
    assert sls.matchup_adds(per_day, 6, 6, 6, 1, None) == 3
    assert sls.matchup_adds(per_day, 7, 6, 7, 0, None) == 7
    flat = AcquisitionState(per="matchup", limit=4, matchup_used=1)
    assert sls.matchup_adds(flat, 6, 6, None, 0, None) == 3
    assert sls.matchup_adds(flat, 7, 6, None, 0, 2) == 2          # the season cap binds
    assert sls.matchup_adds(AcquisitionState(per="matchup"), 6, 6, None, 0, None) is None
    assert sls.matchup_adds(None, 6, 6, 7, 0, None) is None
    assert sls.matchup_adds(flat, 6, 6, None, 9, None) == 0


def test_the_pool_leaves_out_the_out_and_dates_a_waiver_claim():
    fa = lambda pid, injury=None, status="free_agent", until=None: SimpleNamespace(
        player_id=pid, injury_status=injury, acquisition_status=status, waivers_until=until,
        valid_positions=["PG", "G", "UT1"])
    p = proj("X", "ATL", 10)
    out = sls.free_agents_for([(fa(1), p), (fa(2, "OUT"), p), (fa(3, status="waivers", until=TUE), p),
                               (fa(4, status="waivers"), p)])
    assert [(f.espn_id, f.available_on) for f in out] == [(1, None), (3, TUE + timedelta(1))]
    assert 11 in out[0].slots and 0 in out[0].slots


def _league_info(provider=FantasyProvider.ESPN):
    return SimpleNamespace(provider=provider, league_id=7, year=2027)


def test_a_window_s_line_weighs_each_matchup_by_its_pickups_games():
    assert sls.window_rate([(20.0, 6.0), (10.0, 2.0), (None, 0.0)]) == 17.5
    assert sls.window_rate([(None, 0.0)]) is None and sls.window_rate([]) is None
    # 10 over six games and 30 over two make 15; the low ends alone (none, then 20) would make 20
    assert sls.window_band([(10.0, 6.0, None, 0.0), (30.0, 2.0, 20.0, 1.0)]) == (15.0, 15.0)


GAME_DAY_ADDS = AcquisitionState(per="game_day", per_game_day=1)


def _fake(monkeypatch, listed, *, acq=GAME_DAY_ADDS):
    from services import acquisitions, roster_protection, stream_lane_service
    from services.espn_service import EspnService
    from services.lineup_read_service import ParsedEntry
    from services.stream_lane_service import LaneDay, PendingPickup

    weeks = [lp.DatedWeek(number=n, start=TUE - timedelta(1) + timedelta(7 * (n - 6)), days=(EVERYONE,) * 7)
             for n in range(6, 11)]
    payload = {"settings": {"name": "Dreamers", "scheduleSettings": {"matchupPeriodCount": 9, "playoffTeamCount": 2},
                            "rosterSettings": {"lineupSlotCounts": {"11": 2, "12": 2, "13": 1}}},
               "status": {"currentMatchupPeriod": 6}, "teams": [{"id": 1}, {"id": 2}]}
    entries = [(1, "Atlas", (ParsedEntry(101, "Star", "ATL", 11, (11, 12), False, "ACTIVE", False),
                             ParsedEntry(102, "Depth", "BOS", 12, (11, 12), False, "DAY_TO_DAY", False),
                             ParsedEntry(103, "Hurt", "DEN", 13, (11, 12, 13), True, "OUT", False))),
               (2, "Bricks", (ParsedEntry(201, "Other", "ATL", 11, (11, 12), False, "ACTIVE", False),))]

    async def read(league_info):
        return payload

    async def free(league_info, count=lvs.FREE_AGENTS_READ):
        return listed

    async def direct(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def game_days(year, start, end):
        return (end - start).days + 1

    async def soft(team_id):
        return frozenset({101})

    def lane_days(start, end, base_period, base_date):
        return [LaneDay(p, base_date + timedelta(p - base_period), EVERYONE,
                        datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc) + timedelta(p)) for p in range(start, end + 1)]

    roster = (proj("Star", "ATL", 30, slot="UT"), proj("Depth", "BOS", 8, slot="BE"), proj("Hurt", "DEN", 25, slot="IR"))
    asked = []

    async def rust(kind, league, weeks, today, league_info, *, check=None, line=None, **kwargs):
        asked.append({"kind": kind, "league": league, "line": line, **kwargs})
        answer = rust_line(line, league.rosters[0].players)
        if check is not None:
            check(answer)
        return answer
    monkeypatch.setattr(lps, "read_points_league", read)
    monkeypatch.setattr(lvs, "read_free_agents", free)
    monkeypatch.setattr(EspnService, "resolve_team", staticmethod(lambda info, teams: teams[0]))
    monkeypatch.setattr(lps, "parse_inputs", lambda payload, mine: ([], [], entries))
    monkeypatch.setattr(lps, "value_players", lambda rosters, info, today: (
        (lp.Roster(1, "Atlas", roster),), SimpleNamespace(as_of=TUE)))
    monkeypatch.setattr(lvs, "value_free_agents", lambda fas, info, snap, rostered: [
        (f, proj(f.name, f.team, f.avg_points)) for f in fas])
    monkeypatch.setattr(lps, "dated_calendar", lambda: tuple(weeks))
    monkeypatch.setattr(sls, "run_db", direct)
    monkeypatch.setattr(lps, "rust_answer", rust)
    monkeypatch.setattr(acquisitions, "matchup_game_days", game_days)
    monkeypatch.setattr(acquisitions, "parse_acquisitions", lambda payload, team: acq)
    monkeypatch.setattr(roster_protection, "ids_soft", soft)
    monkeypatch.setattr(stream_lane_service, "_days", lane_days)
    monkeypatch.setattr(stream_lane_service, "_pending_pickups", lambda team_id: [
        PendingPickup(1, 3, TUE + timedelta(2), 900, 102)])
    return asked


def rust_line(line, roster, *, holder=102, line_value=20.0, as_of="2026-12-01"):
    """The service's answer to `line` (the body `line_body` sends): each matchup with days a lane
    `holder` holds and streams at `line_value` a game over every day, when there are free agents;
    each of your players at his value a game."""
    matchups = []
    for m in line["matchups"]:
        n = len(m["days"]) if line["free_agents"] else 0
        matchups.append({
            "days": len(m["days"]), "adds": m["adds"], "base": 100.0,
            "lanes": [{"lane": 1, "holder": holder, "total": 100.0 + 12.0 * n, "gain": 12.0 * n, "adds": 1,
                       "optimal": True}] if n else [],
            "worth_running": 1 if n else 0, "line": line_value if n else None, "line_low": None,
            "games": float(n), "low_games": 0.0, "streamed": [holder] if n else [],
            "worth": [[p["espn_id"], 0.0 if p["espn_id"] == holder else 10.0] for p in line["players"]]})
    return {"matchups": matchups, "solves": 9,
            "players": [{"espn_id": p.espn_id, "player_id": p.player_id, "nba_team": p.team, "per_game": p.value,
                         "projected": True} for p in roster],
            "engine": {"version": 7, "as_of": as_of}, "ms": 40.0}


def _fa(pid, name, team, avg):
    return SimpleNamespace(player_id=pid, name=name, team=team, avg_points=avg, injury_status=None,
                           acquisition_status="free_agent", waivers_until=None, valid_positions=["PG", "UT1"])


def test_the_service_asks_the_line_matchup_by_matchup_and_reads_it_into_rows(monkeypatch):
    asked = _fake(monkeypatch, [_fa(901, "Streamer", "DEN", 20.0)])
    # Tuesday, after the day's first tip: the current matchup plans Wednesday to Sunday
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    out = asyncio.run(sls.streaming_line(5, _league_info(), window="next_4", today=TUE, now=now))
    StreamingLineData.model_validate(out)
    assert (out["key"], out["first_matchup"], out["last_matchup"]) == ("next_4", 6, 9)
    [ask] = asked
    assert ask["kind"] == "league_line" and ask["context"] == {"caller": "streaming_line", "window": "6-9"}
    line = ask["line"]
    # 7 game days, one add scheduled in the current matchup; the rest get the league's 7
    assert [m["adds"] for m in line["matchups"]] == [6, 7, 7, 7]
    assert line["matchups"][0]["days"][0] == "2026-12-02" and len(line["matchups"][0]["days"]) == 5
    # Star is protected, Hurt is on IR: neither may hold a lane
    assert [(p["espn_id"], p["protected"], p["on_ir"]) for p in line["players"]] == [
        (101, True, False), (102, False, False), (103, False, True)]
    assert [f["espn_id"] for f in line["free_agents"]] == [901] and line["rehold_after"] == 2
    m6, m7 = out["matchups"][:2]
    assert (m6["start"], m6["end"], m6["days"]) == ("2026-12-02", "2026-12-06", 5)
    assert (m6["adds"], m7["adds"]) == (6, 7)
    assert [ln["holder"] for ln in m6["lanes"]] == ["Depth"]
    assert m6["worth_running"] == 1 and (m6["line"], m6["games"]) == (20.0, 5.0) and m6["proven"]
    assert m6["streamed"] == [{"name": "Depth", "espn_id": 102}]
    assert not any(m["playoffs"] for m in out["matchups"])
    rows = {r["name"]: r for r in out["players"]}
    assert rows["Star"]["protected"] and rows["Hurt"]["on_ir"] and rows["Hurt"]["below_line"] is None
    assert (rows["Depth"]["per_game"], rows["Depth"]["below_line"], rows["Star"]["below_line"]) == (8.0, True, False)
    assert rows["Depth"]["streamed_in"] == [6, 7, 8, 9] and rows["Star"]["streamed_in"] == []
    assert rows["Depth"]["injury_status"] == "DAY_TO_DAY" and rows["Star"]["injury_status"] is None
    assert rows["Star"]["by_matchup"] == [10.0] * 4 and rows["Star"]["worth"] == 40.0
    assert out["line"] == 20.0 and out["projection_as_of"] == "2026-12-01"
    assert out["players"][0]["name"] == "Star"
    assert out["free_agents_read"] == 1 and out["notes"][-1].startswith("The line assumes")
    final = asyncio.run(sls.streaming_line(5, _league_info(), window="playoffs", today=TUE, now=now))
    assert [(m["matchup"], m["playoffs"], m["adds"], m["days"]) for m in final["matchups"]] == [(10, True, 7, 7)]


def test_the_service_refuses_a_long_window_and_a_league_it_can_t_read(monkeypatch):
    _fake(monkeypatch, [_fa(901, "Streamer", "DEN", 20.0)])
    with pytest.raises(BadRequestError) as err:
        asyncio.run(sls.streaming_line(5, _league_info(), first_matchup=6, last_matchup=10, today=TUE))
    assert err.value.error_code == "LEAGUE_STREAMING_LINE_TOO_LONG"
    with pytest.raises(BadRequestError) as err:
        asyncio.run(sls.streaming_line(5, _league_info(), window="rest_of_season", today=TUE))
    assert err.value.error_code == "LEAGUE_STREAMING_LINE_TOO_LONG"
    with pytest.raises(BadRequestError) as err:
        asyncio.run(sls.streaming_line(5, _league_info(FantasyProvider.YAHOO), today=TUE))
    assert err.value.error_code == "LEAGUE_PROJECTION_ESPN_ONLY"


def test_without_free_agents_there_is_no_line_and_the_notes_say_so(monkeypatch):
    _fake(monkeypatch, None, acq=None)
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    out = asyncio.run(sls.streaming_line(5, _league_info(), today=TUE, now=now))
    assert out["line"] is None and all(r["below_line"] is None for r in out["players"])
    assert out["matchups"][0]["start"] == "2026-12-01"               # before today's first tip: today counts
    assert any(n.startswith("ESPN's free agent list didn't load") for n in out["notes"])
    assert any(n.startswith("Court Vision couldn't read this league's add limits") for n in out["notes"])


def _service_on(monkeypatch):
    from pydantic import SecretStr

    from core.settings import settings
    from services import fantasy_client as fc
    from services import optimizer_shadows

    async def direct(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(settings, "features_token", SecretStr("t0ken"))
    monkeypatch.setattr(sls.oc, "FEATURES_SERVER_ENDPOINT", "http://features.test:8080")
    monkeypatch.setattr(optimizer_shadows, "_rows", __import__("collections").deque())
    monkeypatch.setattr(fc, "league_weights", lambda info: {"pts": 1.0})
    monkeypatch.setattr(lps, "run_db", direct)


def test_the_line_goes_to_the_service_as_it_takes_it_and_its_prices_are_the_rows(monkeypatch):
    from cv_core.errors import ServiceUnavailableError
    from structlog.testing import capture_logs

    real = lps.rust_answer
    _fake(monkeypatch, [_fa(901, "Streamer", "DEN", 20.0)])
    monkeypatch.setattr(lps, "rust_answer", real)
    _service_on(monkeypatch)
    now = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    asked = []
    # another morning than the stored snapshot's, so the rows show which prices they read
    shown = [{"espn_id": 101, "player_id": None, "nba_team": "ATL", "per_game": 30.0, "projected": True},
             {"espn_id": 102, "player_id": None, "nba_team": "BOS", "per_game": 9.04, "projected": True},
             {"espn_id": 103, "player_id": None, "nba_team": "DEN", "per_game": 25.0, "projected": True}]
    answers = []

    def post(path, body, timeout):
        asked.append((path, body, timeout))
        answer = {**rust_line(body["line"], (), as_of="2026-11-30"), "players": shown}
        answers.append(answer)
        return answer

    monkeypatch.setattr(sls.oc, "post", post)
    rust = asyncio.run(sls.streaming_line(5, _league_info(), window="next_4", today=TUE, now=now))
    [(path, body, timeout)] = asked
    assert path == "/v1/league/line" and timeout.read == 20.0
    league, line = body["league"], body["line"]
    assert [r["league_team_id"] for r in league["rosters"]] == [1] and league["mine"] == 1
    assert [p["espn_id"] for p in line["players"]] == [101, 102, 103]
    assert [(p["protected"], p["on_ir"]) for p in line["players"]] == [(True, False), (False, False), (False, True)]
    assert [f["espn_id"] for f in line["free_agents"]] == [901] == [f["espn_id"] for f in league["free_agents"]]
    assert len(line["matchups"]) == 4 and line["matchups"][0]["days"][0] == "2026-12-02"
    assert line["matchups"][0]["adds"] == 6 and line["rehold_after"] == 2
    # the rows read the engine's prices; the lines are the service's
    rows = {r["name"]: r for r in rust["players"]}
    assert rows["Depth"]["per_game"] == 9.0 and rust["projection_as_of"] == "2026-11-30"
    assert [m["line"] for m in rust["matchups"]] == [20.0] * 4

    # an answer that names other players: logged, and the line is an error (no Python line behind it)
    shown[:] = shown[:2]
    with capture_logs() as logs, pytest.raises(ServiceUnavailableError):
        asyncio.run(sls.streaming_line(5, _league_info(), window="next_4", today=TUE, now=now))
    failed = [e for e in logs if e["event"] == "optimizer_answer_failed"]
    assert failed[0]["endpoint"] == "league_line" and "roster" in failed[0]["detail"]
