"""
Start the API on both of Railway's networks.

Public traffic reaches this container from Railway's proxy over IPv4. Other
services reach it over the private network (`backend.railway.internal`), and
in this environment that network is IPv6 only. `uvicorn --host 0.0.0.0`
listens on IPv4 alone, so every private call was refused: the data-platform's
lineup evaluation and the projections editor's ranks, the two jobs routes it
calls with the pipeline token.

uvicorn's command line binds one address. Handed open sockets it serves all of
them, so this opens two on the same port and runs the same server on both.

The IPv4 socket is the listener the container has always had. The IPv6 one is
additional: where it cannot be opened (a host with no IPv6) the API starts
without it and says so, rather than not starting.

Several worker processes (API_WORKERS, core/settings.py) share those sockets
under uvicorn's own supervisor, which restarts a worker that dies. The schema
migrations are then applied once, here, before any worker starts; each worker
skips them. The app is loaded once here too, and each worker starts as a copy of
this process, so the workers share its memory instead of each loading their own
(`share_the_app`). One worker (the default) is the single server it always was.

Local development is unchanged: `uvicorn main:app --reload --port 8000`.
"""

from __future__ import annotations

import errno
import gc
import logging
import multiprocessing
import os
import signal
import socket  # noqa: TID251 the ones the api itself listens on
import sys

import uvicorn
from uvicorn import _subprocess
from uvicorn.supervisors import Multiprocess
from uvicorn.supervisors.multiprocess import SIGNALS

PORT = 8080
STARTUP_FAILURE = 3  # uvicorn's own exit code when the application fails to start

# What binding [::] raises on a host that has no IPv6.
NO_IPV6 = frozenset({errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, errno.EPROTONOSUPPORT})

log = logging.getLogger("uvicorn.error")


def _bound(family: socket.AddressFamily, host: str, port: int) -> socket.socket:
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            # IPv6 only: without this the wildcard would also claim IPv4 on
            # Linux, and it could not share the port with the socket above.
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.bind((host, port))
    except OSError:
        sock.close()
        raise
    return sock


def open_sockets(port: int = PORT) -> list[socket.socket]:
    """The IPv4 listener, and the IPv6 one beside it on the same port when the host has IPv6."""
    sockets = [_bound(socket.AF_INET, "0.0.0.0", port)]
    port = sockets[0].getsockname()[1]  # the port the system chose, when asked for 0
    try:
        sockets.append(_bound(socket.AF_INET6, "::", port))
    except OSError as exc:
        # The API starts either way. The IPv4 listener serves every user, and
        # refusing to start over the private one would trade a refused jobs
        # call for an outage. A host without IPv6 is expected somewhere;
        # anything else is not, and is logged as an error.
        level = logging.WARNING if exc.errno in NO_IPV6 else logging.ERROR
        log.log(level, "No IPv6 listener (%s): calls over the private network will be refused", exc)
    return sockets


def migrate_once() -> None:
    """Apply the schema migrations before the workers start, and tell them it is done."""
    from cv_core.logging import setup_logging
    from core.settings import settings
    from db.migrate import MIGRATED_ENV, apply_migrations

    setup_logging(log_level=settings.log_level, json_format=settings.log_format == "json",
                  service_name=settings.service_name, version=settings.version)
    apply_migrations(settings.database_url)
    os.environ[MIGRATED_ENV] = "1"   # the workers start with this environment


def share_the_app() -> None:
    """Load the app before the workers start, and start each as a copy of this process.

    uvicorn spawns its workers: each is a new Python that imports the app for itself, about
    190 MB apiece, nearly all of it the same code. A forked worker starts with this process's
    memory and shares every page neither of them has written since, so two workers cost little
    more than one. Railway bills the memory, not the workers.

    Forking is safe here because nothing runs yet. Importing the app opens no connection and
    starts no thread but the span exporter's, which starts itself again in a forked process; the
    DB pool, the HTTP clients, the executors and the watchdog all start in each worker's lifespan.
    Keep it so: whatever a new import starts would be started here, and dead in the workers.
    """
    from core.warmup import warm_openapi
    from main import app

    warm_openapi(app)   # each worker's own warm-up then finds it built
    # What is loaded stays loaded. Frozen, the garbage collector never visits it, and so never
    # writes to its pages: that alone would give each worker a copy of them.
    gc.collect()
    gc.freeze()
    _subprocess.spawn = multiprocessing.get_context("fork")


class _Worker:
    """The server as a forked worker runs it: with the signal handlers of a new process.

    A forked process inherits the supervisor's, which only note a signal for the supervisor's
    loop to read. The server installs its own as it starts and puts these back as it stops.
    """

    def __init__(self, server: uvicorn.Server) -> None:
        self.server = server

    def run(self, sockets: list[socket.socket] | None = None) -> None:
        for sig in SIGNALS:
            signal.signal(sig, signal.default_int_handler if sig == signal.SIGINT else signal.SIG_DFL)
        self.server.run(sockets=sockets)


def main() -> None:
    from core.settings import settings

    workers = settings.api_workers
    # Config first: it sets up the logging the lines below are written with.
    config = uvicorn.Config("main:app", access_log=False, workers=workers)
    server = uvicorn.Server(config)
    sockets = open_sockets()
    for sock in sockets:
        host, port = sock.getsockname()[:2]
        log.info("Uvicorn running on http://%s:%d", f"[{host}]" if ":" in host else host, port)
    if workers > 1:
        try:
            migrate_once()
        except Exception:
            log.exception("Schema migrations failed; no worker started")
            sys.exit(STARTUP_FAILURE)
        try:
            share_the_app()
        except Exception:
            log.exception("The app failed to load; no worker started")
            sys.exit(STARTUP_FAILURE)
        log.info("Starting %d worker processes", workers)
        Multiprocess(config, target=_Worker(server).run, sockets=sockets).run()
        return
    try:
        server.run(sockets=sockets)
    except KeyboardInterrupt:
        pass
    if not server.started:
        sys.exit(STARTUP_FAILURE)


if __name__ == "__main__":
    main()
