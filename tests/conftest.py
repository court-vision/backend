"""
Root conftest for backend tests.

IMPORTANT: Environment variables must be set before ANY backend module is imported.
- db/base.py calls parse(DATABASE_URL) at module import time
- core/settings.py instantiates Settings() at module import time
Both require DATABASE_URL, CLERK_JWKS_URL, CLERK_SECRET_KEY, and PIPELINE_API_TOKEN.
"""

import os
from datetime import date

import pytest
from freezegun import freeze_time

# Set defaults BEFORE any backend imports.
os.environ.setdefault("DATABASE_URL", "postgresql://cv:cv@localhost:5432/cv_test")
os.environ.setdefault("CLERK_JWKS_URL", "https://fake.clerk.dev/.well-known/jwks.json")
os.environ.setdefault("CLERK_SECRET_KEY", "sk_test_fake")
os.environ.setdefault("PIPELINE_API_TOKEN", "test-token")
# Deterministic season for the suite (settings would derive it from today's date)
os.environ.setdefault("NBA_SEASON", "2025-26")


# ---- Module-level read caches ----

@pytest.fixture(autouse=True)
def empty_public_read_caches():
    """The public read caches and the percentile pool live at module level; an
    entry left by one test would answer for the next test's stubs or rows."""
    from core import public_read_cache
    from services.nba.player_service import reset_percentile_pool_cache

    public_read_cache.clear_all()
    reset_percentile_pool_cache()
    yield
    public_read_cache.clear_all()
    reset_percentile_pool_cache()

# ---- What is measured ----

@pytest.fixture
def measured():
    """What the test measures, as the points that the metrics proxy would get."""
    from metrics_client import recording

    with recording() as points:
        yield points


@pytest.fixture
def finished_requests(monkeypatch):
    """The requests the app finishes during the test, as (server span, the spans under it). The tracer provider is the
    process's own, as in the app, whoever installed it first."""
    from core import tracing
    from db.base import db
    from services.measures import request_metrics

    tracing.init_tracing(request_metrics.finished, service_name="api", version="test", database=db)
    taken = []
    monkeypatch.setattr(tracing._rollup, "_sink", lambda server, spans: taken.append((server, spans)))
    return taken


# ---- Per-process caches ----

@pytest.fixture(autouse=True)
def empty_category_value_cache():
    """Category pools and scores are cached per process (services.scoring.player_value_service);
    one test's stubbed or seeded pool must never be served to the next. Looked up in
    sys.modules so a test that never imports the service does not import it here."""
    import sys

    def clear():
        module = sys.modules.get("services.scoring.player_value_service")
        if module is not None:
            module.PlayerValueService.clear_category_cache()

    clear()
    yield
    clear()


@pytest.fixture(autouse=True)
def empty_nba_read_holds():
    """The latest rolling snapshot date (cv_core.db.models.nba.player_rolling_stats) and the ESPN id ->
    NBA id memo (services.leagues.providers.identity) are held per process; one test's rows must never
    answer for the next. Looked up in sys.modules, as above."""
    import sys

    def clear():
        rolling = sys.modules.get("cv_core.db.models.nba.player_rolling_stats")
        if rolling is not None:
            rolling.clear_latest_date_hold()
        identity = sys.modules.get("services.leagues.providers.identity")
        if identity is not None:
            identity.clear_espn_id_memo()

    clear()
    yield
    clear()


@pytest.fixture(autouse=True)
def empty_draft_live_cache():
    """The stored boards' facts beside an in-season draft board are cached per process
    (services.drafts.draft_live); one test's seeded days must never answer for the next."""
    import sys

    def clear():
        module = sys.modules.get("services.drafts.draft_live")
        if module is not None:
            module.clear_cache()

    clear()
    yield
    clear()


@pytest.fixture(autouse=True)
def empty_matchup_pairs():
    """The matchup read remembers each team's last pairing per process (services.leagues.espn_trim);
    one test's pairing must never trim the next test's read."""
    import sys

    def clear():
        module = sys.modules.get("services.leagues.espn_trim")
        if module is not None:
            module.forget_pairs()

    clear()
    yield
    clear()


@pytest.fixture(autouse=True)
def no_kept_lineups():
    """Finished days read from ESPN's history are kept per process (services.leagues.lineup_snapshot_service)."""
    import sys

    yield
    module = sys.modules.get("services.leagues.lineup_snapshot_service")
    if module is not None:
        module._kept.clear()


# ---- The stored live projection ----

@pytest.fixture(autouse=True)
def no_live_projection(request, monkeypatch):
    """The Breakouts list and Dime's projection notes read the morning's stored live projection,
    kept per process (`live_projection.kept`), and the days hurt players return read its notes. Outside the database-backed suite a test sees none
    unless it stubs its own (`live_snapshot` below), so no unit test reaches for a database through
    it; and one test's kept read never answers for the next."""
    from services.nba import return_days
    from services.numbers import live_projection

    live_projection.forget()
    if not request.node.get_closest_marker("integration"):
        monkeypatch.setattr(live_projection, "kept", lambda season, day: None)
        monkeypatch.setattr(return_days, "_noted", lambda player_ids, today: {})
    yield
    live_projection.forget()


@pytest.fixture
def live_snapshot(monkeypatch):
    """`live_snapshot(players, as_of=...)` makes those the morning's stored projection
    (`live_projection.kept`): `players` are `live_projection.LivePlayer`s."""
    from services.numbers import live_projection

    def apply(players, as_of=None):
        snapshot = live_projection.LiveSnapshot(
            as_of=as_of or date(2026, 11, 4), players={p.player_id: p for p in players})
        monkeypatch.setattr(live_projection, "kept", lambda season, day: snapshot)
        return snapshot

    return apply


# ---- Dime's holds ----

@pytest.fixture(autouse=True)
def no_team_holds(request, monkeypatch):
    """Every fill and lane plan reads the team's holds (services/moves/steering.py). Outside the
    database-backed suite a test sees none unless it stubs its own, so no unit test reaches
    for a database through them."""
    if request.node.get_closest_marker("integration"):
        yield
        return
    from services.moves import steering

    async def none(team_id, today=None):
        return []

    monkeypatch.setattr(steering, "live_rows", none)
    yield


# ---- The live matchup's kept provider reads ----

@pytest.fixture(autouse=True)
def no_kept_matchups():
    """The live matchup keeps its provider read per process for a few seconds
    (services/leagues/matchup_hold.py); one test's must never answer for the next."""
    import sys

    def clear():
        module = sys.modules.get("services.leagues.matchup_hold")
        if module is not None:
            module.clear()

    clear()
    yield
    clear()


@pytest.fixture
def league_at(monkeypatch):
    """The mark every team's league is at (services/leagues/league_reader.py), which what is kept of it goes by: `league_at.mark`,
    another one after a move or a change of the league."""
    from types import SimpleNamespace

    from services.leagues import league_reader

    at = SimpleNamespace(mark="version 12, moved None")

    async def mark(team_id):
        return at.mark

    monkeypatch.setattr(league_reader, "mark", mark)
    return at


# ---- The teams overview's kept answers ----

@pytest.fixture(autouse=True)
def no_kept_overviews():
    """The teams overview keeps its answer, each team's week and each league's projection per
    process (services/desks/team_overview_service.py); one test's must never answer for the next."""
    import sys

    def clear():
        module = sys.modules.get("services.desks.team_overview_service")
        if module is not None:
            module.clear()

    clear()
    yield
    clear()


# ---- ESPN's pro schedule (a per-game-day add limit's matchup total) ----

@pytest.fixture(autouse=True)
def no_espn_pro_schedule(monkeypatch):
    """A per-game-day add limit counts the matchup's game days on ESPN's public pro schedule
    (services/leagues/acquisitions.py). No test reads ESPN: the read answers None (no total, as when
    ESPN can't be read), unless a test stubs `espn_game_days` itself."""
    from services.leagues import acquisitions

    async def unread(year, sport=None):
        return None

    monkeypatch.setattr(acquisitions, "espn_game_days", unread)
    acquisitions._pro_schedule.clear()
    yield


# ---- The roster lock ----

@pytest.fixture(autouse=True)
def no_roster_protections(request, monkeypatch):
    """Every add/drop, lane decision and drop suggestion reads the team's protected players
    (services/moves/roster_protection.py). Outside the database-backed suite a test sees none unless
    it stubs its own (`protect` below), so no unit test reaches for a database through them."""
    if request.node.get_closest_marker("integration"):
        yield
        return
    from services.moves import roster_protection

    async def none(team_id):
        return frozenset()

    async def no_rows(team_id):
        return []

    async def no_teams(team_ids):
        return {}

    async def no_seed(team_id, user_id):
        return []

    monkeypatch.setattr(roster_protection, "ids", none)
    monkeypatch.setattr(roster_protection, "for_team", no_rows)
    monkeypatch.setattr(roster_protection, "for_teams", no_teams)
    # A check-in's start protects a team's first draft picks once (`seed`): not in a unit test
    monkeypatch.setattr(roster_protection, "seed_for", no_seed)
    yield


@pytest.fixture
def protect(monkeypatch):
    """`protect({team_id: [espn ids]})` makes those players protected for the reads above (names
    for `for_team`/`for_teams` come from `names`, an ESPN id to name map, when given)."""
    from services.moves import roster_protection

    def apply(by_team, names=None, nba_ids=None):
        names, nba_ids = names or {}, nba_ids or {}

        async def ids(team_id):
            return frozenset(by_team.get(team_id, ()))

        def rows(team_id):
            return [roster_protection.Protected(player_id=pid, nba_player_id=nba_ids.get(pid),
                                                name=names.get(pid, f"player {pid}"), team=None)
                    for pid in by_team.get(team_id, ())]

        async def for_team(team_id):
            return rows(team_id)

        async def for_teams(team_ids):
            return {tid: rows(tid) for tid in team_ids if by_team.get(tid)}

        monkeypatch.setattr(roster_protection, "ids", ids)
        monkeypatch.setattr(roster_protection, "for_team", for_team)
        monkeypatch.setattr(roster_protection, "for_teams", for_teams)

    return apply


# ---- Reading a write back ----

@pytest.fixture(autouse=True)
def one_readback(monkeypatch):
    """The door reads ESPN again while its read-back doesn't show the write yet
    (services/leagues/write_readback.py), sleeping up to 5 s. A test reads back once unless it
    sets its own `READBACK_DELAYS_S`, so a stubbed read queue sized for one read-back
    still fits and no test waits."""
    from services.leagues import write_readback

    monkeypatch.setattr(write_readback, "READBACK_DELAYS_S", ())
    yield


# ---- Check-ins waiting on the cached prefix ----

@pytest.fixture(autouse=True)
def no_checkin_stagger(monkeypatch):
    """A check-in started soon after another waits for the prompt cache (services/dime/checkins.py
    `_stagger`). No test waits: the stagger is 0 unless a test sets its own, and no leader carries
    over from the test before."""
    import sys

    from core.settings import settings

    monkeypatch.setattr(settings, "autopilot_checkin_stagger_seconds", 0.0)
    module = sys.modules.get("services.dime.checkins")
    if module is not None:
        module.reset_stagger()
    yield
    module = sys.modules.get("services.dime.checkins")
    if module is not None:
        module.reset_stagger()


# ---- What the worker processes share (core/shared_state.py) ----

class FakeRedis:
    """The few Redis commands core/shared_state.py sends, in memory, with expiry on
    `now` (monotonic seconds, set by the test). `fail` makes every command raise as
    a lost connection would; `calls` counts the commands that reached it."""

    def __init__(self):
        self.now = 0.0
        self.fail = False
        self.calls = 0
        self.values: dict[str, str] = {}
        self.expires: dict[str, float] = {}

    def _check(self):
        self.calls += 1
        if self.fail:
            from redis.exceptions import ConnectionError
            raise ConnectionError("redis down")

    def _live(self, key):
        at = self.expires.get(key)
        if at is not None and self.now >= at:
            self.values.pop(key, None)
            self.expires.pop(key, None)
        return self.values.get(key)

    async def ping(self):
        self._check()
        return True

    async def get(self, key):
        self._check()
        return self._live(key)

    async def set(self, key, value, nx=False, px=None):
        self._check()
        if nx and self._live(key) is not None:
            return None
        self.values[key] = str(value)
        if px is not None:
            self.expires[key] = self.now + px / 1000
        return True

    async def delete(self, *keys):
        self._check()
        gone = 0
        for key in keys:
            if self._live(key) is not None:
                gone += 1
            self.values.pop(key, None)
            self.expires.pop(key, None)
        return gone

    async def eval(self, script, numkeys, *args):
        from core import shared_state

        self._check()
        assert numkeys == 1 and script == shared_state._RELEASE
        key, token = args
        if self._live(key) == token:
            self.values.pop(key, None)
            self.expires.pop(key, None)
            return 1
        return 0

    async def aclose(self):
        pass


@pytest.fixture
def shared_redis(monkeypatch):
    """A Redis every "process" in the test shares (core/shared_state.py)."""
    from core import shared_state

    fake = FakeRedis()
    shared_state.use_client_for_tests(fake)
    yield fake
    shared_state.use_client_for_tests(None)


@pytest.fixture(autouse=True)
def no_shared_redis():
    """No test reaches a real Redis, and none inherits another's fake."""
    import sys

    module = sys.modules.get("core.shared_state")
    if module is not None:
        module.use_client_for_tests(None)
    yield


# ---- The captured draft ----

@pytest.fixture(scope="session")
def replay():
    """A real 52-pick ESPN snake draft, vendored under tests/fixtures/.

    Its provenance is in the file's own `_source`. Both the fast arithmetic
    conformance check and the end-to-end replay read it, so the two can never
    drift apart on what the draft actually was.
    """
    import json
    from pathlib import Path

    path = Path(__file__).parent / "fixtures" / "draft_replay_4team_13round.json"
    return json.loads(path.read_text())


# ---- Time-freezing fixtures ----

@pytest.fixture
def freeze_game_night():
    """9:00 PM ET on March 4, 2026 (02:00 UTC March 5). Games in progress."""
    with freeze_time("2026-03-05T02:00:00Z"):
        yield date(2026, 3, 4)


@pytest.fixture
def freeze_morning():
    """10:00 AM ET on March 4, 2026 (15:00 UTC). No games yet."""
    with freeze_time("2026-03-04T15:00:00Z"):
        yield date(2026, 3, 4)


@pytest.fixture
def freeze_post_midnight():
    """3:00 AM ET on March 5, 2026 (08:00 UTC). NBA date = March 4 (before 6 AM ET)."""
    with freeze_time("2026-03-05T08:00:00Z"):
        yield date(2026, 3, 4)


# ---- ESPN's roster filter, for fakes of EspnService.fetch_league ----

def espn_roster_filter(payload: dict, roster_for) -> dict:
    """What ESPN answers to `rosterForTeamId` (services.leagues.espn_trim): the named teams keep
    `roster`, every other team comes back without one."""
    if not roster_for:
        return payload
    wanted = {int(i) for i in roster_for}
    teams = [t if t.get("id") in wanted else {k: v for k, v in t.items() if k != "roster"}
             for t in payload.get("teams") or []]
    return {**payload, "teams": teams}
