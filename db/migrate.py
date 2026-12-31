"""
Schema migrations, applied at application startup with yoyo-migrations.

backend/migrations/ is the single source of truth for the shared database
(nba, league, usr and ops). See migrations/README.md for the conventions, and for who may write which.
"""

from pathlib import Path

import psycopg2
from yoyo import get_backend, read_migrations
from yoyo.connections import parse_uri
from yoyo.exceptions import LockTimeout

from cv_core.logging import get_logger

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"

# Set by serve.py in the parent of several worker processes once it has applied the
# migrations, so no worker applies them again (db/base.py init_db).
MIGRATED_ENV = "COURTVISION_MIGRATIONS_APPLIED"

# Migrations whose end state already existed before the chain was introduced.
# A database created by the old create_tables() path has these applied in
# substance, so they are recorded as applied rather than executed.
ADOPTION_IDS = {"0001__baseline", "0002__create_nba_rankings_view"}

# How long a statement of a migration waits for a lock before the migration gives up. A new build's
# migrations run while the old build still serves, and an ALTER that waits behind a long transaction
# makes everybody who comes after it wait too: live stats, pages, roster moves. With this it lets go,
# nothing of that migration is applied, the new build doesn't start, and the old one goes on serving
# until the next try. A migration that knows better sets its own (SET LOCAL lock_timeout). One that isn't
# transactional has to: what it did before it gave up stays (migrations/README.md).
LOCK_TIMEOUT = "5s"

# One start migrates at a time. yoyo's own lock is a row that says so, and a start that is killed halfway leaves it behind:
# every later one then gives up on it until somebody empties the table by hand. This one belongs to the connection that
# migrates, so it goes when the process does, and whoever holds it knows that a row that stays is nobody's. Somebody can still
# be behind a row without this lock: `yoyo apply` by hand, or a build from before it. So a row has some seconds to go by itself.
START_LOCK = (0x43564D47, 0)         # "CVMG", in the space that core/locks.py describes
START_LOCK_TIMEOUT = "40s"
ROW_TIMEOUT = 30

log = get_logger()


def _with_lock_timeout(database_url: str) -> str:
    """The URL of the same database, whose sessions give up on a lock after LOCK_TIMEOUT. In the URL,
    because yoyo opens a connection of its own for each migration."""
    uri = parse_uri(database_url)
    options = f"{uri.args.get('options', '')} -c lock_timeout={LOCK_TIMEOUT}".strip()
    return uri._replace(args={**uri.args, "options": options}).uri


def _only_one(backend) -> None:
    """Hold START_LOCK for as long as this connection lives, and clear what a start that was killed left behind."""
    backend.execute(f"SET lock_timeout = '{START_LOCK_TIMEOUT}'")
    backend.execute("SELECT pg_advisory_lock(%d, %d)" % START_LOCK)
    backend.execute(f"SET lock_timeout = '{LOCK_TIMEOUT}'")
    try:
        with backend.lock(timeout=ROW_TIMEOUT):
            pass
    except LockTimeout as e:
        log.warning("migrations_were_cut_short", waited_s=ROW_TIMEOUT, said=str(e))
        backend.break_lock()


def apply_migrations(database_url: str) -> list[str]:
    """Bring the database schema up to date, and see that the service can work on it. Returns the ids applied this call."""
    migrations = read_migrations(str(MIGRATIONS_DIR))

    with get_backend(_with_lock_timeout(database_url)) as backend:
        _only_one(backend)
        with backend.lock():
            if _predates_migrations(backend):
                adopted = [m for m in migrations if m.id in ADOPTION_IDS]
                backend.mark_migrations(adopted)
                log.warning("migrations_adopted_existing_schema", ids=[m.id for m in adopted])

            pending = backend.to_apply(migrations)
            backend.apply_migrations(pending)

    applied = [m.id for m in pending]
    if applied:
        log.info("migrations_applied", ids=applied)
    _opens_as_the_service(database_url)
    return applied


def _opens_as_the_service(database_url: str) -> None:
    """One connection as the app opens them, in its role. The migrations run as the login itself, and Railway only asks a new
    build whether it answers (/ping), so a build that can't take its role would go live and then fail every request. This
    raises instead: the build doesn't start, and the one before it goes on."""
    from .base import OPTIONS

    psycopg2.connect(database_url, connect_timeout=10, options=OPTIONS).close()


def _predates_migrations(backend) -> bool:
    """True for a schema built before this chain existed (no yoyo state, but usr.users present)."""
    if backend.get_applied_migration_hashes():
        return False
    row = backend.execute("SELECT to_regclass('usr.users')").fetchone()
    return row is not None and row[0] is not None
