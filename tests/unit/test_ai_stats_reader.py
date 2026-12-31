"""
The connection query_stats runs on (services/dime/stats/reader.py): the
dedicated ask_reader pool when its URL is set, the main pool in a read-only
transaction when it is not. What each path does on a database is in
tests/integration/test_ai_stats_views_integration.py.
"""

import pytest
from peewee import OperationalError

from core.settings import Settings
from services.dime.stats import reader as reader_module
from cv_core.errors import DatabaseUnavailableError
from services.dime.stats.reader import StatsReader, StatsQueryTimeout, _sqlstate, reader_url


@pytest.mark.unit
def test_the_setting_is_off_by_default():
    assert Settings.model_fields["ask_reader_database_url"].default is None


@pytest.mark.unit
def test_without_a_url_the_reader_uses_the_main_pool():
    r = StatsReader(None)
    assert r.mode == "main_pool"
    assert r.pool is None


@pytest.mark.unit
def test_with_a_url_the_reader_has_a_small_bounded_pool():
    r = StatsReader("postgresql://ask_reader:secret@db.example:5432/cv")
    assert r.mode == "ask_reader"
    pool = r.pool
    assert pool is not None
    assert pool.database == "cv"
    assert pool._max_connections == reader_module.MAX_CONNECTIONS == 4
    params = pool.connect_params
    assert params["user"] == "ask_reader"
    assert params["connect_timeout"] == 5 and params["keepalives"] == 1
    assert f"statement_timeout={reader_module.STATEMENT_TIMEOUT_MS}" in params["options"]
    assert "default_transaction_read_only=on" in params["options"]
    assert reader_module.STATEMENT_TIMEOUT_MS == 2000


@pytest.mark.unit
def test_the_reader_takes_only_the_role_and_password_from_its_url():
    # The production failure of Nov 3: the reader's URL kept naming a public proxy after it was deleted
    url = reader_url("postgresql://ask_reader:secret@old-proxy.example:41234/old",
                     "postgresql://postgres:owner@postgres.internal:5432/cv")
    assert url == "postgresql://ask_reader:secret@postgres.internal:5432/cv"
    pool = StatsReader(url).pool
    assert pool is not None and pool.database == "cv"
    assert (pool.connect_params["host"], pool.connect_params["port"]) == ("postgres.internal", 5432)
    assert (pool.connect_params["user"], pool.connect_params["password"]) == ("ask_reader", "secret")


@pytest.mark.unit
def test_a_password_among_the_main_urls_options_never_reaches_the_reader():
    # Peewee reads the options after the address, so it would sign in as the main account
    url = reader_url("postgresql://ask_reader:secret@old-proxy.example:41234/old",
                     "postgresql://postgres.internal:5432/cv?user=postgres&password=owner&sslmode=require")
    pool = StatsReader(url).pool
    assert pool is not None
    assert (pool.connect_params["user"], pool.connect_params["password"]) == ("ask_reader", "secret")
    assert pool.connect_params["sslmode"] == "require"


@pytest.mark.unit
def test_no_reader_url_leaves_the_reader_on_the_main_pool():
    assert reader_url(None, "postgresql://postgres:owner@postgres.internal:5432/cv") is None
    assert reader_url("", "postgresql://postgres:owner@postgres.internal:5432/cv") is None


@pytest.mark.unit
def test_a_reader_that_cannot_connect_is_logged_as_an_error(monkeypatch):
    lines = []
    monkeypatch.setattr(reader_module, "log", type("Log", (), {
        "error": staticmethod(lambda event, **kw: lines.append(("error", event, kw))),
        "warning": staticmethod(lambda event, **kw: lines.append(("warning", event, kw))),
        "info": staticmethod(lambda event, **kw: None),
    }))
    r = StatsReader("postgresql://ask_reader:secret@db.example:5432/cv")

    def refuse(*_a, **_k):
        raise OperationalError('connection to server at "db.example" failed')

    monkeypatch.setattr(r.pool, "connect", refuse)
    with pytest.raises(DatabaseUnavailableError):
        r._run_dedicated("SELECT 1", ())
    assert [(level, event) for level, event, _ in lines] == [
        ("warning", "ai_stats_reader_retry"), ("error", "ai_stats_reader_unavailable")]
    assert "db.example" not in str(lines)


@pytest.mark.unit
def test_a_statement_timeout_is_read_from_the_drivers_sqlstate():
    class Driver(Exception):
        pgcode = "57014"

    inner = Driver("canceling statement due to statement timeout")
    # Peewee re-raises the driver's error as its own, with the original as args[0].
    assert _sqlstate(OperationalError(inner, *inner.args)) == "57014"
    assert _sqlstate(OperationalError("no code")) is None


@pytest.mark.unit
def test_the_timeout_error_tells_the_model_how_to_narrow():
    err = StatsQueryTimeout()
    assert err.error_code == "STATS_QUERY_TIMEOUT"
    assert "2 s" in err.message and "fewer players" in err.message


@pytest.mark.unit
def test_the_process_reader_is_built_once(monkeypatch):
    monkeypatch.setattr(reader_module, "_reader", None)
    first = reader_module.get_reader()
    assert reader_module.get_reader() is first
    assert first.mode == "main_pool"  # the suite sets no ASK_READER_DATABASE_URL
