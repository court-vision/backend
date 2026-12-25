"""API_WORKERS: the limits on what every worker process shares are the service's totals,
and each process takes its share; what each process has of its own stays as set."""

import pytest
from pydantic import ValidationError

from core.settings import WORKER_SHARED_LIMITS, Settings

pytestmark = pytest.mark.unit


def test_one_worker_keeps_every_limit_as_set():
    one, default = Settings(api_workers=1), Settings()
    assert default.api_workers == 1
    for name in WORKER_SHARED_LIMITS + ("cpu_max_in_flight",):
        assert getattr(one, name) == getattr(default, name)


def test_four_workers_share_the_service_wide_limits():
    four = Settings(api_workers=4, db_pool_max_connections=20, db_max_in_flight=16, db_pool_warm_connections=8,
                    espn_max_in_flight=8, yahoo_max_in_flight=8, nba_max_in_flight=4,
                    sqlmate_max_in_flight=4, email_max_in_flight=2, fantasy_writer_max_in_flight=2,
                    cpu_max_in_flight=2)
    assert (four.db_pool_max_connections, four.db_max_in_flight, four.db_pool_warm_connections) == (5, 4, 2)
    assert (four.espn_max_in_flight, four.yahoo_max_in_flight, four.nba_max_in_flight) == (2, 2, 1)
    assert four.sqlmate_max_in_flight == 1
    assert (four.email_max_in_flight, four.fantasy_writer_max_in_flight) == (1, 1)
    assert four.cpu_max_in_flight == 2          # each process has its own GIL


def test_a_share_rounds_up_and_the_pool_stays_bigger_than_its_use():
    three = Settings(api_workers=3, db_pool_max_connections=10, db_max_in_flight=9, nba_max_in_flight=1)
    assert three.db_max_in_flight == 3
    assert three.db_pool_max_connections == 4   # ceil(10/3)
    assert three.nba_max_in_flight == 1         # never 0

    four = Settings(api_workers=4, db_pool_max_connections=10, db_max_in_flight=9)
    assert four.db_max_in_flight == 3
    assert four.db_pool_max_connections == 4    # ceil(10/4) is 3, the number in use: one more


@pytest.mark.parametrize("workers,espn,theirs", [(1, 8, 4), (2, 4, 2), (3, 3, 1), (4, 2, 1), (8, 2, 1)])
def test_guests_never_hold_every_call_to_espn(workers, espn, theirs):
    """Their share rounds down, and each worker keeps one call for accounts whatever its share came to."""
    each = Settings(api_workers=workers, espn_max_in_flight=8, espn_guest_max_in_flight=4)
    assert (each.espn_max_in_flight, each.espn_guest_max_in_flight) == (espn, theirs)


def test_guests_are_held_under_a_limit_set_below_their_own():
    one = Settings(api_workers=1, espn_max_in_flight=3, espn_guest_max_in_flight=4)
    assert (one.espn_max_in_flight, one.espn_guest_max_in_flight) == (3, 2)


def test_a_warm_up_that_was_off_stays_off():
    assert Settings(api_workers=4, db_pool_warm_connections=0).db_pool_warm_connections == 0


def test_no_workers_is_refused():
    with pytest.raises(ValidationError):
        Settings(api_workers=0)


def _dockerfile_env() -> dict[str, str]:
    """The ENV the deployed image sets (Dockerfile), as KEY=VALUE pairs."""
    import re
    from pathlib import Path

    text = (Path(__file__).resolve().parents[2] / "Dockerfile").read_text().replace("\\\n", " ")
    env: dict[str, str] = {}
    for line in text.splitlines():
        if line.startswith("ENV "):
            env.update(re.findall(r"([A-Z_]+)=(\S+)", line))
    return env


def test_the_deployed_image_gives_each_of_two_workers_room_for_a_page_load(monkeypatch):
    """The Dockerfile's shape: two workers, each with 16 queries at once from a pool of 20
    and 16 ESPN reads at once (a Week desk open sends about 8, the Home overview one per
    team, and each worker now takes half the traffic), and a total that stays well inside
    Postgres's 500 connections."""
    env = _dockerfile_env()
    for name in ("API_WORKERS", "DB_MAX_IN_FLIGHT", "DB_POOL_MAX_CONNECTIONS", "DB_POOL_WARM_CONNECTIONS",
                 "ESPN_MAX_IN_FLIGHT"):
        monkeypatch.setenv(name, env[name])
    each = Settings()
    assert each.api_workers == 2
    assert (each.db_max_in_flight, each.db_pool_max_connections, each.db_pool_warm_connections) == (16, 20, 8)
    assert each.espn_max_in_flight == 16
    assert each.db_pool_max_connections * each.api_workers <= 50


def test_the_deployed_image_keeps_glibc_to_two_malloc_arenas():
    """Each thread that allocates gets its own glibc arena (up to 8 per host core) unless
    MALLOC_ARENA_MAX caps it; uncapped, a long-lived worker's memory creeps up and stays."""
    assert _dockerfile_env().get("MALLOC_ARENA_MAX") == "2"
