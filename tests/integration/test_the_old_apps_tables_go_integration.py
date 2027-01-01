"""Migration 0131: the old app's tables go, and the old stats only when `nba` has each of their lines. The lineups that
users saved stay."""
import re
from datetime import date
from pathlib import Path

import pytest

from cv_core.db.models.nba.player_game_stats import PlayerGameStats
from cv_core.db.models.nba.player_season_stats import PlayerSeasonStats
from cv_core.db.models.nba.players import Player
from db.base import db

pytestmark = pytest.mark.integration

MIGRATIONS = Path(__file__).parents[2] / "migrations"
FORWARD = (MIGRATIONS / "0131__the_old_apps_tables_go.sql").read_text().replace("%", "%%")     # peewee's own placeholder
BASELINE = (MIGRATIONS / "0001__baseline.sql").read_text()
OLD = re.findall(r"^CREATE (?:TABLE stats_s2\.(?:cumulative|daily)_player_stats|VIEW stats_s2\.standings).*?;$",
                 BASELINE, re.M | re.S)
LINE = {"fpts": 50, "pts": 30, "reb": 10, "ast": 5, "stl": 1, "blk": 4, "tov": 2, "min": 33,
        "fgm": 11, "fga": 20, "fg3m": 2, "fg3a": 6, "ftm": 6, "fta": 8}
WEMBY, NIGHT = 1641705, date(2025, 12, 6)


def _there(name):
    return db.execute_sql("SELECT to_regclass(%s) IS NOT NULL", (name,)).fetchone()[0]


def _insert(table, **row):
    db.execute_sql(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))})", tuple(row.values()))


@pytest.fixture
def old_tables(integration_db):
    """The old tables as production has them, with a game and a season line of one player."""
    db.execute_sql("CREATE SCHEMA stats_s2")
    for statement in OLD:
        db.execute_sql(statement)
    named = {"id": WEMBY, "name": "Victor Wembanyama", "team": "SAS", "date": NIGHT}
    _insert("stats_s2.daily_player_stats", **named, **LINE)
    _insert("stats_s2.cumulative_player_stats", **named, **LINE, gp=20)
    Player.create(id=WEMBY, name="Victor Wembanyama", name_normalized="victor wembanyama")
    yield
    db.execute_sql("DROP SCHEMA IF EXISTS stats_s2 CASCADE")


def _copied():
    PlayerGameStats.create(player=WEMBY, game_date=NIGHT, **LINE)
    PlayerSeasonStats.create(player=WEMBY, as_of_date=NIGHT, season="2025-26", gp=20, **LINE)


def test_the_chain_leaves_the_saved_lineups_alone(integration_db):
    assert not any(map(_there, ("usr.account_automation_0049", "stats_s2.daily_player_stats")))
    assert _there("usr.lineups")
    assert db.execute_sql("SELECT count(*) FROM pg_namespace WHERE nspname = 'stats_s2'").fetchone()[0] == 0
    db.execute_sql(FORWARD)                                             # and it may run again


def test_the_old_stats_go_when_nba_has_every_line(old_tables):
    _copied()
    db.execute_sql(FORWARD)
    assert db.execute_sql("SELECT count(*) FROM pg_namespace WHERE nspname = 'stats_s2'").fetchone()[0] == 0


@pytest.mark.parametrize("lost", [PlayerGameStats, PlayerSeasonStats])
def test_they_stay_when_a_line_is_missing(old_tables, lost):
    _copied()
    lost.delete().execute()
    db.execute_sql("CREATE TABLE usr.account_automation_0049 (user_id integer)")
    db.execute_sql(FORWARD)
    assert _there("stats_s2.daily_player_stats") and _there("stats_s2.standings")
    assert not _there("usr.account_automation_0049")                    # the rest goes all the same


def test_they_stay_when_something_hangs_on_them(old_tables):
    _copied()
    db.execute_sql("CREATE VIEW public.somebodys AS SELECT id FROM stats_s2.daily_player_stats")
    db.execute_sql(FORWARD)
    assert _there("stats_s2.standings") and _there("stats_s2.daily_player_stats")
    db.execute_sql("DROP VIEW public.somebodys")
