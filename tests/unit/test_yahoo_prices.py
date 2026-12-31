"""
Yahoo free agents and matchup rosters priced by the pricing engine (Rust plan step 7e), as ESPN's
are: players by normalized name (`services.numbers.stream_rank.name_prices`; Yahoo ids share no namespace
with ESPN's), each one's per-game price under the league's scoring, and a matchup player's
projected points his expected points on the matchup's days left. A player the engine doesn't
price has none: no stored average stands in. The ESPN-shaped reads are in test_espn_avg_points.
"""

import asyncio
from datetime import date

import pytest

from cv_core.errors import ServiceUnavailableError
from services.numbers import optimizer_client, stream_rank
from services.scoring.resolver import resolve_scoring
from services.numbers.stream_rank import PlayerPrices, RosterPrices
from services.leagues.yahoo.matchups import YahooMatchupService
from services.leagues.yahoo.rosters import YahooRosterService

POINTS = resolve_scoring(None)
CATEGORY = resolve_scoring(None, preview="categories")
DAYS = [date(2026, 12, 18), date(2026, 12, 19)]


async def _direct(name, fn, *args, **kwargs):
    return fn(*args, **kwargs)


# ---- stream_rank.name_prices ----------------------------------------------------------------


@pytest.fixture
def engine(monkeypatch):
    seen = {}

    async def player_prices(league_info, nba_ids, **kwargs):
        seen.update(ids=sorted(nba_ids), **kwargs)
        return {1641705: PlayerPrices(52.5, (41.0, None))}

    monkeypatch.setattr(stream_rank, "run_db", _direct)
    def by_name_and_team(players):
        seen.setdefault("players", []).append(list(players))
        return {n: i for n, i in {"victor wembanyama": 1641705, "role player": 7}.items()
                if n in {name for name, _ in players}}

    monkeypatch.setattr("services.leagues.providers.identity.nba_ids_by_name_and_team", by_name_and_team)
    monkeypatch.setattr(stream_rank, "player_prices", player_prices)
    return seen


@pytest.mark.unit
def test_names_are_priced_by_their_nba_ids_under_the_league_s_scoring(engine):
    prices = asyncio.run(stream_rank.name_prices(
        [("victor wembanyama", "SA"), ("role player", "BOS"), ("nobody", None), ("", "LAL")], CATEGORY,
        days=DAYS, context={"caller": "test"}))

    # each name goes with its team, so a name two players share resolves by the team
    assert engine["players"] == [[("nobody", None), ("role player", "BOS"), ("victor wembanyama", "SA")]]
    assert engine["ids"] == [7, 1641705] and engine["days"] == DAYS and engine["context"] == {"caller": "test"}
    assert engine["scoring"]["categories"] and prices.value_kind == "cat_value"
    assert prices.nba_ids == {"victor wembanyama": 1641705, "role player": 7}
    assert (prices.per_game("victor wembanyama"), prices.night("victor wembanyama"), prices.left("victor wembanyama")) \
        == (52.5, 41.0, 41.0)
    # not priced, or no NBA id: none
    assert (prices.per_game("role player"), prices.left("role player"), prices.per_game("nobody")) == (None, 0.0, None)


@pytest.mark.unit
def test_no_names_ask_nothing_and_a_failed_id_read_is_the_engine_s_failure(engine, monkeypatch):
    assert asyncio.run(stream_rank.name_prices([], POINTS)) == RosterPrices("fpts", {}, {}) and engine == {}

    def down(players):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("services.leagues.providers.identity.nba_ids_by_name_and_team", down)
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(stream_rank.name_prices([("victor wembanyama", "SAS")], POINTS))


# ---- the Yahoo reads ------------------------------------------------------------------------


def _yahoo_player(pid, name, team, position, slot, status=None):
    details = [{"player_id": str(pid)}, {"name": {"full": name}}, {"editorial_team_abbr": team},
               {"eligible_positions": [{"position": position}]}]
    if status:
        details.append({"status": status})
    return {"player": [details, {"selected_position": [{"position": slot}]}]}


ROSTER = {"fantasy_content": {"team": [{"roster": {"0": {"players": {
    "0": _yahoo_player(1, "Victor Wembanyama", "SA", "C", "C"),
    "1": _yahoo_player(2, "Role Player", "BOS", "PG", "BN"),
    "count": 2,
}}}}]}}


@pytest.fixture
def yahoo(monkeypatch):
    seen = {"asked": []}

    async def provider_get(provider, url, **kwargs):
        return ROSTER

    async def name_prices(players, resolved, *, days=(), today=None, context=None):
        seen["asked"].append((list(players), resolved, list(days), context))
        if isinstance(seen.get("answer"), Exception):
            raise seen["answer"]
        return RosterPrices("fpts", {"victor wembanyama": 1641705, "role player": 7},
                            {"victor wembanyama": PlayerPrices(52.5, (41.0, 44.5))})

    monkeypatch.setattr("services.leagues.yahoo.matchups.provider_get", provider_get)
    monkeypatch.setattr("services.leagues.yahoo.matchups.run_db", _direct)
    monkeypatch.setattr("services.leagues.yahoo.matchups.get_remaining_games", lambda team: 2)
    def by_name_and_team(players):
        seen["fallback"] = list(players)
        return {"victor wembanyama": 1641705}

    monkeypatch.setattr("services.leagues.yahoo.matchups.nba_ids_by_name_and_team", by_name_and_team)
    monkeypatch.setattr(stream_rank, "name_prices", name_prices)
    return seen


def _roster():
    """The roster and whether the engine priced it."""
    return asyncio.run(YahooMatchupService._fetch_roster_for_matchup("t.1", "token", POINTS, DAYS))


@pytest.mark.unit
def test_a_matchup_roster_is_priced_by_the_engine_on_the_days_left(yahoo):
    (wemby, role), priced = _roster()

    (players, resolved, days, context) = yahoo["asked"][0]
    assert players == [("victor wembanyama", "SAS"), ("role player", "BOS")] and resolved is POINTS and days == DAYS
    assert priced
    assert context == {"caller": "yahoo_matchup"}
    assert (wemby.avg_points, wemby.projected_points, wemby.nba_player_id, wemby._value_source) \
        == (52.5, 85.5, 1641705, "engine")
    # the engine doesn't price him: none, and his NBA id still
    assert (role.avg_points, role.projected_points, role.nba_player_id, role._value_source) == (0.0, 0.0, 7, None)
    assert (wemby.team, wemby.lineup_slot, role.lineup_slot, wemby.games_remaining) == ("SAS", "C", "BE", 2)


@pytest.mark.unit
def test_a_matchup_roster_the_engine_can_t_price_is_read_without_figures(yahoo):
    yahoo["answer"] = optimizer_client.unavailable()
    (wemby, role), priced = _roster()
    assert not priced                                   # so the matchup says it has no projection
    assert (wemby.avg_points, wemby.projected_points, wemby._value_source) == (0.0, 0.0, None)
    assert (wemby.nba_player_id, role.nba_player_id) == (1641705, None)          # read on their own
    assert yahoo["fallback"] == [("victor wembanyama", "SAS"), ("role player", "BOS")]   # by name and team


@pytest.mark.unit
def test_the_yahoo_price_read_is_soft_and_asks_by_normalized_name(monkeypatch):
    asked = []

    async def name_prices(players, resolved, *, days=(), today=None, context=None):
        asked.append((list(players), context))
        raise RuntimeError("features down")

    monkeypatch.setattr(stream_rank, "name_prices", name_prices)
    rows = [{"name": "Víctor Wembanyama", "team": "SAS"}]
    assert asyncio.run(YahooRosterService._name_prices(rows, POINTS, caller="free_agents")) is None
    assert asked == [([("victor wembanyama", "SAS")], {"caller": "yahoo_free_agents"})]


def _yahoo_team(key, name, points):
    return {"team": [[{"team_key": key}, {"name": name}], {"team_points": {"total": str(points)}}]}


MATCHUPS = {"fantasy_content": {"team": [[{"team_key": "428.l.55.t.1"}], {"matchups": {
    "0": {"matchup": {"week": "9", "status": "midevent", "week_start": "2026-12-15", "week_end": "2026-12-21",
                      "0": {"teams": {"0": _yahoo_team("428.l.55.t.1", "Mine", 100), "1": _yahoo_team("428.l.55.t.2", "Theirs", 90),
                                      "count": 2}}}},
    "count": 1,
}}]}}


@pytest.mark.unit
@pytest.mark.parametrize("priced, available", [((True, True), True), ((True, False), False), ((False, True), False)])
def test_a_yahoo_points_matchup_without_prices_on_a_roster_says_it_has_no_projection(monkeypatch, priced, available):
    """A roster the engine couldn't price projects only its score so far, so the matchup says
    there is no projection rather than show a lopsided one."""
    from schemas.common import FantasyProvider, LeagueInfo
    from services.leagues.yahoo_service import YahooService

    answers = iter(priced)

    async def token(cls, league_info, team_id):
        return "token"

    async def provider_get(provider, url, **kwargs):
        return MATCHUPS

    async def roster(cls, team_key, access_token, scoring, days_left):
        return [], next(answers)

    monkeypatch.setattr(YahooService, "_ensure_valid_token", classmethod(token))
    monkeypatch.setattr(YahooService, "_fetch_roster_for_matchup", classmethod(roster))
    monkeypatch.setattr("services.leagues.yahoo.matchups.provider_get", provider_get)
    monkeypatch.setattr("services.leagues.yahoo.matchups.get_nba_today", lambda: date(2026, 12, 18))
    league = LeagueInfo(provider=FantasyProvider.YAHOO, league_id=1, team_name="Mine", year=2027,
                        yahoo_team_key="428.l.55.t.1")

    resp = asyncio.run(YahooService.get_matchup_data(league, scoring=POINTS))

    assert (resp.data.your_team.current_score, resp.data.opponent_team.current_score) == (100.0, 90.0)
    assert resp.data.projection_available is available
