"""Value over a window (services/numbers/league_values.py and its service): the window's matchups, the
free agents' values, and the service's reads around the features service's prices (each player's
games and points, what he adds to his lineup, the ranks and tiers are the service's own since Rust
plan step 7c)."""

import asyncio
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from typestry import features

from cv_core.errors import BadRequestError, ProviderError
from schemas.common import FantasyProvider
from schemas.league_values import LeagueValuesData
from services.numbers import league_projection as lp
from services.numbers import league_projection_service as lps
from services.numbers import league_values as lv
from services.numbers import league_values_service as lvs
from tests.features_standin import serve, whole

pytestmark = pytest.mark.unit

MON = date(2026, 11, 23)
ALL = frozenset({"ATL", "BOS", "CHI", "DEN"})


def week(number, start, days):
    return lp.DatedWeek(number=number, start=start, days=tuple(frozenset(d) for d in days))


def full_week(number, start, teams=ALL):
    return week(number, start, [teams] * 7)


PRICED = {}                                      # each player's points a game and chance to play, by name


def player(name, team, value, slots=("UT",), chance=1.0, projected=True, slot=None, unplayed=False):
    PRICED[name] = (value, chance)
    return lp.ProjPlayer(name=name, team=team, slots=frozenset(slots), projected=projected, slot=slot,
                         unplayed=unplayed, player_id=nba_id(name))


def nba_id(name):
    return int.from_bytes(name.encode()[:3])


# ------------------------------- a day's seats ------------------------------- #


# ------------------------------- the window ------------------------------- #


@pytest.mark.parametrize("key, first, last, expected", [
    ("this_week", None, None, (6, 6)),
    (None, None, None, (6, 6)),                     # this week by default
    ("next_4", None, None, (6, 9)),
    ("to_playoffs", None, None, (6, 19)),
    ("playoffs", None, None, (20, 22)),
    ("rest_of_season", None, None, (6, 22)),
    ("playoffs", 8, None, (8, 8)),                  # matchups asked for win over the preset
    (None, 3, 8, (6, 8)),                           # a window under way starts at the current matchup
    (None, None, 10, (6, 10)),
])
def test_a_window_is_a_run_of_matchups(key, first, last, expected):
    assert lv.window_range(key, first, last, current=6, regular=19, final=22) == expected


def test_next_4_stops_at_the_season_s_last_matchup():
    assert lv.window_range("next_4", None, None, current=21, regular=19, final=22) == (21, 22)


@pytest.mark.parametrize("key, first, last, current, final, code", [
    (None, 9, 8, 6, 22, "LEAGUE_VALUES_BAD_WINDOW"),
    (None, 6, 23, 6, 22, "LEAGUE_VALUES_BAD_WINDOW"),
    ("whenever", None, None, 6, 22, "LEAGUE_VALUES_BAD_WINDOW"),
    (None, 1, 3, 6, 22, "LEAGUE_VALUES_WINDOW_OVER"),
    ("to_playoffs", None, None, 20, 22, "LEAGUE_VALUES_WINDOW_OVER"),
    ("this_week", None, None, 23, 22, "LEAGUE_VALUES_WINDOW_OVER"),
    ("playoffs", None, None, 6, 19, "LEAGUE_VALUES_NO_PLAYOFFS"),
])
def test_a_window_the_league_can_t_be_priced_over_says_why(key, first, last, current, final, code):
    with pytest.raises(lv.WindowError) as err:
        lv.window_range(key, first, last, current=current, regular=19, final=final)
    assert err.value.code == code


# ------------------------------- the league priced ------------------------------- #


WEEKS = [full_week(6, MON), full_week(7, MON + timedelta(7)),
         week(8, MON + timedelta(14), [ALL, ALL, set(), set(), set(), ALL, ALL]),
         full_week(9, MON + timedelta(21))]


def priced_league(**over):
    """Three teams with two UT seats, matchups 6 and 7 regular, 8-9 one two-week final for
    the top two. Atlas carries a third player who only plays when a starter's team is idle."""
    rosters = (
        lp.Roster(1, "Atlas", (player("A1", "ATL", 20), player("A2", "BOS", 10),
                               player("A3", "CHI", 5, slot="BE"))),
        lp.Roster(2, "Bricks", (player("B1", "CHI", 25), player("B2", "DEN", 15))),
        lp.Roster(3, "Cookers", (player("C1", "ATL", 12, projected=False),)),
    )
    data = dict(rosters=rosters, standings=(), schedule=(), periods={8: (8, 9)}, current_matchup=6,
                regular_season_matchups=7, playoff_teams=2, roster_slots={"UT": 2, "BE": 1}, mine=1)
    data.update(over)
    return lp.League(**data)


# ------------------------------- the service ------------------------------- #


def _league_info(provider=FantasyProvider.ESPN):
    return SimpleNamespace(provider=provider, league_id=7, year=2027)


def test_a_yahoo_team_is_told_values_are_espn_only():
    with pytest.raises(BadRequestError) as err:
        asyncio.run(lvs.league_values(_league_info(FantasyProvider.YAHOO)))
    assert err.value.error_code == "LEAGUE_PROJECTION_ESPN_ONLY"


def test_a_free_agent_list_that_doesn_t_load_is_none(monkeypatch):
    from services.leagues.espn_service import EspnService

    async def refuse(league_info, count, league_now=None):
        raise ProviderError("espn", "down", error_code="PROVIDER_ERROR")

    monkeypatch.setattr(EspnService, "get_free_agents", staticmethod(refuse))
    info = SimpleNamespace(league_id=7, model_copy=lambda update: SimpleNamespace(league_id=7))
    assert asyncio.run(lvs.read_free_agents(info)) is None


def test_a_free_agent_the_live_projection_does_not_carry_is_marked_unprojected(monkeypatch):
    from services.numbers import live_projection
    from services.leagues.providers import identity

    monkeypatch.setattr(identity, "nba_ids_by_espn_id", lambda ids: {201: 1, 204: 4, 205: 5})
    snapshot = live_projection.LiveSnapshot(as_of=MON, players={
        1: live_projection.LivePlayer(player_id=1, name="Live", espn_id=201, name_normalized="live", team="DEN")})
    fa = lambda pid, name, team, avg, injury=None, source="rolling": SimpleNamespace(
        player_id=pid, name=name, team=team, avg_points=avg, injury_status=injury, value_source=source,
        valid_positions=["PG", "G", "UT1", "UT2"])
    listed = [fa(201, "Live", "DEN", 20.0), fa(202, "Stored", "BOS", 15.0), fa(203, "Hurt", "CHI", 18.0, "OUT"),
              fa(101, "Rostered", "ATL", 30.0), fa(204, "Idle", "ORL", 42.1, source="baseline"),
              fa(205, "Debut", "MIA", 25.0)]
    out = lvs.value_free_agents(listed, snapshot, {101})
    assert [f.name for f, _ in out] == ["Live", "Stored", "Hurt", "Idle", "Debut"]   # ESPN's stale rostered one left out
    live, stored, hurt, idle, debut = (p for _, p in out)
    assert (live.team, live.projected, live.player_id) == ("DEN", True, 1)
    assert live.slots == {"PG", "G", "UT"} and lv.positions(live.slots) == ["PG"]
    # one the morning's projection doesn't carry plays no games: no stored average stands in
    # (Rust plan step 7e), whatever ESPN lists him at
    for p, nba in ((stored, None), (hurt, None), (idle, 4), (debut, 5)):
        assert (p.projected, p.player_id) == (False, nba)
    # with no snapshot this morning nobody is priced
    assert not any(p.projected for _, p in lvs.value_free_agents(listed, None, {101}))


def _fake_reads(monkeypatch, listed, today_left=None, unplayed=()):
    """What `league_values` reads, and the features service pricing it (`rust_priced`, at the values
    the league's players carry here). Returns what the service is asked."""
    from services.numbers import fantasy_client
    from services.leagues.espn_service import EspnService
    from services.leagues.lineup_read_service import ParsedEntry

    payload = {"settings": {"name": "Dreamers", "scheduleSettings": {"matchupPeriodCount": 7, "playoffTeamCount": 2,
                                                                     "matchupPeriods": {"8": [8, 9]}},
                            "rosterSettings": {"lineupSlotCounts": {"11": 2, "12": 1}}},
               "status": {"currentMatchupPeriod": 6}, "teams": [{"id": 1}]}

    async def read(league_info, league_now=None):
        return payload

    async def free(league_info, count=lvs.FREE_AGENTS_READ, league_now=None):
        return listed

    async def direct(name, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def left(today, facts=None):
        return today_left

    league = priced_league()
    free_agents = []

    def value(fas, snap, rostered, *_):
        free_agents[:] = [player(f.name, f.team, f.avg_points, slots=("PG", "UT"), projected=False,
                                 chance=0.0 if f.name in unplayed else 1.0, unplayed=f.name in unplayed)
                          for f in fas]
        return list(zip(fas, free_agents))

    entries = [(r.league_team_id, r.team_name,
                tuple(ParsedEntry(100 * r.league_team_id + i, p.name, p.team, 0, (11, 12), False,
                                  "ACTIVE" if i else "DAY_TO_DAY", False)
                      for i, p in enumerate(r.players)))
               for r in league.rosters]
    monkeypatch.setattr(lps, "read_points_league", read)
    monkeypatch.setattr(lvs, "read_free_agents", free)
    monkeypatch.setattr(EspnService, "resolve_team", staticmethod(lambda info, teams: {"id": 1}))
    monkeypatch.setattr(lps, "parse_inputs", lambda payload, mine, *_: ([], [], entries))
    monkeypatch.setattr(lps, "value_players", lambda rosters, today, *_, **__: (league.rosters, None))
    monkeypatch.setattr(lps, "dated_calendar", lambda *_: tuple(WEEKS))
    monkeypatch.setattr(lps, "games_left_today", left)
    monkeypatch.setattr(lvs, "run_db", direct)
    monkeypatch.setattr(lps, "run_db", direct)
    monkeypatch.setattr(fantasy_client, "league_weights", lambda info: {"pts": 1.0, "reb": 1.2})
    monkeypatch.setattr(lvs, "value_free_agents", value)
    monkeypatch.setattr(lvs.PlayerInjury, "get_injured_players", lambda: [
        SimpleNamespace(player_id=nba_id("A1"), status="Out", expected_return=date(2027, 1, 20)),
        SimpleNamespace(player_id=nba_id("B1"), status="Out", expected_return=None),
        SimpleNamespace(player_id=nba_id("A2"), status="Out", expected_return=date(2027, 1, 5))])   # ESPN's roster has him active
    return serve(monkeypatch, {
        features.LEAGUE_VALUES: lambda body: rust_priced(league, free_agents, body["window"])})


EDGE = {"total": -12.5, "ahead": 4, "tiers": 10, "best": 1, "worst": 7}
TIER = {"tier": 1, "you": 781.0, "rank": 1, "average": 640.0, "vs_average": 141.0, "median": 630.0, "best": 781.0,
        "worst": 520.0, "teams": 8}
TRACK = {"id": "lineup", "higher": True, "you": 3456.2, "median": 3400.0, "line": 3380.5, "best": 3900.1,
         "worst": 2800.0, "rank": 3, "teams": 8}


def rust_priced(league, free_agents, window):
    """The service's answer: each player at his value a game for four games at his chance, ranked by
    that (the pricing itself is the features service's own)."""
    rows = [p for r in league.rosters for p in r.players] + list(free_agents)
    worth = {id(p): round(4 * PRICED[p.name][1] * PRICED[p.name][0], 1) for p in rows}
    rank = {id(p): n for n, p in enumerate(sorted(rows, key=lambda p: -worth[id(p)]), 1)}

    def price(p, started):
        value, chance = PRICED[p.name]
        return {"per_game": value, "team_games": 4, "games": 4.0 * chance, "value": worth[id(p)],
                "season_games": 20.0 * chance, "season_value": 5 * worth[id(p)], "started": started,
                "window_rank": rank[id(p)], "season_rank": rank[id(p)], "projected": p.projected,
                "unplayed": p.unplayed, "team": p.team}

    return whole(features.LeagueValues, {
        "rostered": [[price(p, worth[id(p)]) for p in r.players] for r in league.rosters],
        "free_agents": [price(p, None) for p in free_agents], "final_matchup": 8, "season_end": "2027-04-11",
        "window": {"key": window["key"], "first_matchup": window["first"], "last_matchup": window["last"],
                   "weeks": [window["first"]], "days": 7, "incomplete_weeks": []},
        "starters": 10, "edge": EDGE, "tracks": [TRACK], "lineup_tiers": [TIER], "engine": {"as_of": MON.isoformat()}, "ms": 1.0})


def _fa(pid, name, team, avg, status="free_agent"):
    return SimpleNamespace(player_id=pid, name=name, team=team, avg_points=avg, injury_status=None,
                           acquisition_status=status)


def test_a_free_agent_who_hasn_t_played_counts_for_no_games_and_is_named(monkeypatch):
    listed = [_fa(901, "Streamer", "BOS", 18.0), _fa(902, "Idle", "ORL", 42.1)]
    _fake_reads(monkeypatch, listed, unplayed={"Idle"})
    out = asyncio.run(lvs.league_values(_league_info(), window="next_4", today=MON + timedelta(1)))
    idle = next(p for p in out["players"] if p["name"] == "Idle")
    assert (idle["games"], idle["value"], idle["projected"]) == (0.0, 0.0, False)
    assert idle["window_rank"] == max(p["window_rank"] for p in out["players"])
    assert "Idle hasn't played this season, so he counts for no games." in out["notes"]


def test_the_notes_count_the_unprojected_apart_from_the_unplayed():
    window = whole(features.PricedWindow)
    assert lvs.notes_for(window, MON, 2, 150, 1, ["Kevin Porter Jr."]) == [
        "2 players had no live projection, so they count for no games.",
        "Kevin Porter Jr. hasn't played this season, so he counts for no games."]
    assert lvs.notes_for(window, MON, 0, 150, 1, ["A", "B"]) == [
        "A and B haven't played this season, so they count for no games."]
    assert lvs.notes_for(window, MON, 0, 150, 1, ["A", "B", "C", "D", "E"])[0].startswith("A, B, C and 2 more haven't")
    assert lvs.notes_for(window, MON, 0, 150, 1) == []


def test_the_service_refuses_a_window_with_its_code_and_prices_rosters_alone_without_free_agents(monkeypatch):
    _fake_reads(monkeypatch, None)
    with pytest.raises(BadRequestError) as err:
        asyncio.run(lvs.league_values(_league_info(), first_matchup=2, last_matchup=3, today=MON))
    assert err.value.error_code == "LEAGUE_VALUES_WINDOW_OVER" and err.value.status_code == 400
    out = asyncio.run(lvs.league_values(_league_info(), first_matchup=7, today=MON))
    assert out["window"]["key"] is None and (out["window"]["first_matchup"], out["window"]["last_matchup"]) == (7, 7)
    assert out["free_agents_read"] is None and out["ranked_players"] == 6
    assert all(p["league_team_id"] is not None for p in out["players"])
    assert any(n.startswith("ESPN's free agent list didn't load") for n in out["notes"])


def test_where_the_points_come_from_is_the_service_s_answer(monkeypatch):
    _fake_reads(monkeypatch, [])
    out = LeagueValuesData(**asyncio.run(lvs.league_values(_league_info(), today=MON)))
    assert out.starters == 10 and out.edge.model_dump() == EDGE
    assert [t.model_dump() for t in out.tracks] == [TRACK]
    assert [t.model_dump() for t in out.lineup_tiers] == [TIER]


def test_a_hurt_player_says_when_he_is_expected_back(monkeypatch):
    _fake_reads(monkeypatch, [])
    out = LeagueValuesData(**asyncio.run(lvs.league_values(_league_info(), today=MON)))
    assert {p.name: (p.injury_status, p.expected_return) for p in out.players if p.name[0] in "AB"} == {
        "A1": ("DAY_TO_DAY", "2027-01-20"), "A2": (None, None), "A3": (None, None),
        "B1": ("DAY_TO_DAY", None), "B2": (None, None)}


def test_tonight_s_games_under_way_reach_the_pricing(monkeypatch):
    asked = _fake_reads(monkeypatch, [], today_left={"ATL": 0.0})
    asyncio.run(lvs.league_values(_league_info(), today=MON))
    [(route, body)] = asked
    assert route is features.LEAGUE_VALUES and body["league"]["today_left"] == {"ATL": 0.0}   # ATL's Monday game is over
    assert body["window"] == {"key": "this_week", "first": 6, "last": 6}
