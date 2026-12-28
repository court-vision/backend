"""Players with accents in their names, on the real tables. The sources don't agree on the accents ("Nikola
Jokić", "Nikola Jokic"), so nba.players.name_normalized is stored without them and every lookup by name folds
what it asks with the same function (cv_core.transformers.normalize_name). Migration 0092 did it for the rows
stored before."""

import asyncio
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.settings import settings
from cv_core.db.models.nba.live_player_stats import LivePlayerStats
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.players import Player
from cv_core.transformers import normalize_name
from db.base import db
from db.migrate import MIGRATIONS_DIR
from services import stream_rank
from services.matchup_days import make_nba_id_resolver
from services.matchup_service import MatchupService
from services.scoring.resolver import resolve_scoring
from services.stream_rank import PlayerPrices
from services.yahoo.rosters import YahooRosterService

pytestmark = pytest.mark.integration

JOKIC, DONCIC = 203999, 1629029
SPELLINGS = [("Nikola Jokić", "Luka Dončić"), ("Nikola Jokic", "Luka Doncic")]


def _migration(name: str) -> str:
    return (Path(MIGRATIONS_DIR) / name).read_text()


@pytest.fixture
def stored():
    """The two as the table held them before migration 0092, then the migration."""
    for pid, espn_id, name in ((JOKIC, 3112335, "Nikola Jokić"), (DONCIC, 3945274, "Luka Dončić")):
        Player.create(id=pid, espn_id=espn_id, name=name, name_normalized=name.lower())
        PlayerSeasonStats.upsert_season_stats(pid, date(2026, 12, 1), settings.nba_season, {"gp": 5, "fpts": 250})
    with db.atomic():
        db.execute_sql(_migration("0092__player_names_without_accents.sql"))


@pytest.mark.parametrize("names", SPELLINGS)
def test_a_yahoo_roster_prices_them_however_yahoo_spells_them(stored, monkeypatch, names):
    async def player_prices(league_info, nba_ids, **kwargs):
        return {pid: PlayerPrices(54.9, ()) for pid in nba_ids}

    monkeypatch.setattr(stream_rank, "player_prices", player_prices)          # the pricing engine
    rows = [{"name": name, "team": team} for name, team in zip(names, ("DEN", "LAL"))]
    prices = asyncio.run(YahooRosterService._name_prices(rows, resolve_scoring(None), caller="matchup"))
    assert prices.nba_ids == {"nikola jokic": JOKIC, "luka doncic": DONCIC}
    assert [prices.per_game(normalize_name(name)) for name in names] == [54.9, 54.9]


@pytest.mark.parametrize("names", SPELLINGS)
def test_a_roster_s_live_and_daily_lines_find_them_by_name(stored, names):
    roster = [SimpleNamespace(player_id=n, name=name) for n, name in enumerate(names, start=1)]   # Yahoo's own ids
    resolve = make_nba_id_resolver(roster)
    assert [resolve(p) for p in roster] == [JOKIC, DONCIC]

    night = date(2026, 12, 25)
    LivePlayerStats.create(player=JOKIC, game_id="0022600400", game_date=night, fpts=61, game_status=2,
                           **{stat: 0 for stat in ("pts", "reb", "ast", "stl", "blk", "tov", "min", "fgm", "fga",
                                                   "fg3m", "fg3a", "ftm", "fta")})
    _, by_name = MatchupService._live_stat_maps([1, 2], list(names), night)
    assert {name: line.fpts for name, line in by_name.items()} == {"nikola jokic": 61}


def test_the_migration_folds_a_name_as_the_code_does_and_can_be_taken_back():
    names = ["Nikola Jokić", "Egor Dëmin", "Kristaps Porziņģis", "Alperen Şengün", "Vít Krejčí", "Nikola Đurišić",
             "Yanic Konan Niederhäuser", "Shai Gilgeous-Alexander", "De'Aaron Fox", "P.J. Washington", " Bub  Carrington "]
    for pid, name in enumerate(names, start=1):
        Player.create(id=pid, name=name, name_normalized=name.lower().strip())

    def stored_names() -> list[str]:
        return [p.name_normalized for p in Player.select().order_by(Player.id)]

    with db.atomic():
        db.execute_sql(_migration("0092__player_names_without_accents.sql"))
    assert stored_names() == [normalize_name(name) for name in names]
    db.execute_sql(_migration("0092__player_names_without_accents.rollback.sql"))
    assert stored_names() == [name.lower().strip() for name in names]
