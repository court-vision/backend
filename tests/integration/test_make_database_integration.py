"""migrations/make_database.sh, which the services that aren't written in Python make their test database with."""

import os
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import psycopg2
import pytest

from db.base import db

pytestmark = pytest.mark.integration

# Without the tables of each day's points, which are named after the day
COLUMNS = r"""
    SELECT table_schema, table_name, column_name, data_type, is_nullable, column_default FROM information_schema.columns
    WHERE table_schema IN ('nba', 'nfl', 'mlb', 'league', 'usr', 'ops') AND table_name !~ '^metric_points_\d' ORDER BY 1, 2, 3"""


@pytest.fixture
def an_empty_database():
    url = urlsplit(os.environ["DATABASE_URL"])._replace(path="/made_by_psql").geturl()
    server = psycopg2.connect(os.environ["DATABASE_URL"])
    server.autocommit = True
    server.cursor().execute("DROP DATABASE IF EXISTS made_by_psql")
    server.cursor().execute("CREATE DATABASE made_by_psql")
    yield url
    server.cursor().execute("DROP DATABASE made_by_psql WITH (FORCE)")
    server.close()


def test_it_makes_the_tables_that_the_backend_makes(an_empty_database):
    script = Path(__file__).parents[2] / "migrations" / "make_database.sh"
    subprocess.run([script, an_empty_database], check=True, timeout=120)
    made = psycopg2.connect(an_empty_database)
    try:
        cursor = made.cursor()
        cursor.execute(COLUMNS)
        assert cursor.fetchall() == db.execute_sql(COLUMNS).fetchall()
    finally:
        made.close()
