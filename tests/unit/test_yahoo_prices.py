"""
Yahoo free agents and matchup rosters priced by the pricing engine (Rust plan step 7e), as ESPN's
are: players by normalized name (`services.stream_rank.name_prices`; Yahoo ids share no namespace
with ESPN's), each one's per-game price under the league's scoring, and a matchup player's
projected points his expected points on the matchup's days left. A player the engine doesn't
price has none: no stored average stands in. The ESPN-shaped reads are in test_espn_avg_points.
"""

import asyncio
from datetime import date

import pytest

from core.errors import ServiceUnavailableError
from services import optimizer_client, stream_rank
from services.scoring.resolver import resolve_scoring
from services.stream_rank import PlayerPrices, RosterPrices
from services.yahoo.matchups import YahooMatchupService
from services.yahoo.rosters import YahooRosterService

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
    monkeypatch.setattr("services.providers.identity.nba_ids_by_name",
                        lambda names: {n: i for n, i in {"victor wembanyama": 1641705, "role player": 7}.items()
                                       if n in names})
    monkeypatch.setattr(stream_rank, "player_prices", player_prices)
    return seen


@pytest.mark.unit
def test_names_are_priced_by_their_nba_ids_under_the_league_s_scoring(engine):
    prices = asyncio.run(stream_rank.name_prices(["victor wembanyama", "role player", "nobody", ""], CATEGORY,
                                                 days=DAYS, context={"caller": "test"}))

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

    def down(names):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr("services.providers.identity.nba_ids_by_name", down)
    with pytest.raises(ServiceUnavailableError):
        asyncio.run(stream_rank.name_prices(["victor wembanyama"], POINTS))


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

    async def name_prices(names, resolved, *, days=(), today=None, context=None):
        seen["asked"].append((list(names), resolved, list(days), context))
        if isinstance(seen.get("answer"), Exception):
            raise seen["answer"]
        return RosterPrices("fpts", {"victor wembanyama": 1641705, "role player": 7},
                            {"victor wembanyama": PlayerPrices(52.5, (41.0, 44.5))})

    monkeypatch.setattr("services.yahoo.matchups.provider_get", provider_get)
    monkeypatch.setattr("services.yahoo.matchups.run_db", _direct)
    monkeypatch.setattr("services.yahoo.matchups.get_remaining_games", lambda team: 2)
    monkeypatch.setattr("services.yahoo.matchups.nba_ids_by_name", lambda names: {"victor wembanyama": 1641705})
    monkeypatch.setattr(stream_rank, "name_prices", name_prices)
    return seen


def _roster():
    return asyncio.run(YahooMatchupService._fetch_roster_for_matchup("t.1", "token", "season", POINTS, DAYS))


@pytest.mark.unit
def test_a_matchup_roster_is_priced_by_the_engine_on_the_days_left(yahoo):
    wemby, role = _roster()

    (names, resolved, days, context) = yahoo["asked"][0]
    assert names == ["victor wembanyama", "role player"] and resolved is POINTS and days == DAYS
    assert context == {"caller": "yahoo_matchup"}
    assert (wemby.avg_points, wemby.projected_points, wemby.nba_player_id, wemby._value_source) \
        == (52.5, 85.5, 1641705, "engine")
    # the engine doesn't price him: none, and his NBA id still
    assert (role.avg_points, role.projected_points, role.nba_player_id, role._value_source) == (0.0, 0.0, 7, None)
    assert (wemby.team, wemby.lineup_slot, role.lineup_slot, wemby.games_remaining) == ("SAS", "C", "BE", 2)


@pytest.mark.unit
def test_a_matchup_roster_the_engine_can_t_price_is_read_without_figures(yahoo):
    yahoo["answer"] = optimizer_client.unavailable()
    wemby, role = _roster()
    assert (wemby.avg_points, wemby.projected_points, wemby._value_source) == (0.0, 0.0, None)
    assert (wemby.nba_player_id, role.nba_player_id) == (1641705, None)          # read on their own


@pytest.mark.unit
def test_the_yahoo_price_read_is_soft_and_asks_by_normalized_name(monkeypatch):
    asked = []

    async def name_prices(names, resolved, *, days=(), today=None, context=None):
        asked.append((list(names), context))
        raise RuntimeError("features down")

    monkeypatch.setattr(stream_rank, "name_prices", name_prices)
    assert asyncio.run(YahooRosterService._name_prices(["Víctor Wembanyama"], POINTS, caller="free_agents")) is None
    assert asked == [(["victor wembanyama"], {"caller": "yahoo_free_agents"})]
