"""The name of a schema says who writes it, and Postgres refuses the rest (migration 0102, cv_core/service_role.py)."""

import os

import psycopg2
import pytest
from cv_core.service_role import as_role

from db.base import db

pytestmark = pytest.mark.integration

THE_LEAGUE_S = ("league_copies", "league_copy_days", "lineup_snapshots", "lineup_snapshot_players", "move_outcomes",
                "daily_matchup_scores")


def as_the_service(sql: str, role: str = "backend") -> list[tuple]:
    """Sends it on a connection in the service's role."""
    connection = psycopg2.connect(os.environ["DATABASE_URL"], options=as_role(role))
    try:
        cursor = connection.cursor()
        cursor.execute(sql)
        return cursor.fetchall() if cursor.description else []
    finally:
        connection.close()      # nothing it wrote is kept


def as_the_owner(sql: str) -> list[tuple]:
    return db.execute_sql(sql).fetchall()


@pytest.mark.parametrize("sql", [
    "INSERT INTO nba.players (id, name, name_normalized) VALUES (1641705, 'Victor Wembanyama', 'victor wembanyama')",
    "DELETE FROM league.lineup_snapshots",
    "UPDATE league.league_copies SET version = 0",
    "DELETE FROM ops.metric_points",
    "CREATE TABLE usr.of_our_own (id int)",
])
def test_a_write_to_another_service_s_tables_is_refused(sql):
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        as_the_service(sql)


def test_it_writes_its_own_and_reads_the_others():
    as_the_service("DELETE FROM usr.team_holds WHERE false")
    for table in ("nba.players", "league.move_outcomes", "ops.metric_days"):
        as_the_service(f"SELECT * FROM {table} LIMIT 1")


def test_the_facts_about_leagues_stand_together():
    assert {name for name, in as_the_owner("SELECT tablename FROM pg_tables WHERE schemaname = 'league'")} == set(THE_LEAGUE_S)


def test_every_table_has_its_one_writer():
    """A table that is new has its rights too, so this fails for one made in another way than by a migration."""
    writers = as_the_owner("""
        SELECT schemaname, string_agg(DISTINCT role, ', ')
        FROM pg_tables, unnest(ARRAY['backend', 'data_platform', 'features']) role
        WHERE schemaname IN ('nba', 'league', 'usr') AND tablename <> 'notification_log'
          AND has_table_privilege(role, format('%%I.%%I', schemaname, tablename), 'INSERT')
        GROUP BY schemaname ORDER BY schemaname""")
    assert writers == [("league", "data_platform"), ("nba", "data_platform"), ("usr", "backend")]
    without = as_the_owner("""
        SELECT schemaname || '.' || tablename FROM pg_tables
        WHERE (schemaname IN ('nba', 'league') AND NOT has_table_privilege('data_platform', format('%%I.%%I', schemaname, tablename), 'INSERT'))
           OR (schemaname = 'usr' AND NOT has_table_privilege('backend', format('%%I.%%I', schemaname, tablename), 'INSERT'))""")
    assert without == []


def test_what_features_may_do():
    assert as_the_owner("SELECT has_schema_privilege('features', 'usr', 'USAGE'), has_schema_privilege('features', 'league', 'USAGE'), "
                        "has_table_privilege('features', 'nba.players', 'SELECT')") == [(False, False, True)]


def test_the_database_reads_only_what_says_how_much_its_machine_takes():
    (memory,), = as_the_service("SELECT ops.machine_file('/proc/meminfo')", "data_platform")
    assert memory.startswith("MemTotal:")
    assert as_the_service("SELECT ops.machine_file('/sys/fs/cgroup/no.such.file')", "data_platform") == [(None,)]
    for path in ("/etc/passwd", "/proc/self/environ", "/sys/fs/cgroup/../../../etc/passwd", "PG_VERSION"):
        with pytest.raises(psycopg2.errors.InsufficientPrivilege, match="none of the files"):
            as_the_service(f"SELECT ops.machine_file('{path}')", "data_platform")
    with pytest.raises(psycopg2.errors.InsufficientPrivilege, match="permission denied for function"):
        as_the_service("SELECT ops.machine_file('/proc/meminfo')")
