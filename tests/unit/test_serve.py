"""
The container's launcher: one server heard on IPv4 (Railway's public proxy) and
on IPv6 (its private network), and still starting where there is no IPv6.
"""

import errno
import http.client
import logging
import signal
import socket
import threading
import time

import pytest
import uvicorn

import serve

pytestmark = pytest.mark.unit


def _ipv6_loopback() -> bool:
    if not socket.has_ipv6:
        return False
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as s:
            s.bind(("::1", 0))
        return True
    except OSError:
        return False


needs_ipv6 = pytest.mark.skipif(not _ipv6_loopback(), reason="this host has no IPv6 loopback")


@pytest.fixture
def sockets():
    opened = serve.open_sockets(0)
    yield opened
    for sock in opened:
        sock.close()


async def _app(scope, receive, send):
    assert scope["type"] == "http"
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"pong"})


def _get(host: str, port: int) -> tuple[int, bytes]:
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request("GET", "/ping")
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


@needs_ipv6
def test_both_families_listen_on_one_port(sockets):
    assert [s.family for s in sockets] == [socket.AF_INET, socket.AF_INET6]
    v4, v6 = sockets
    assert v4.getsockname()[0] == "0.0.0.0"
    assert v6.getsockname()[0] == "::"
    assert v4.getsockname()[1] == v6.getsockname()[1] != 0


@needs_ipv6
def test_the_ipv6_listener_leaves_ipv4_to_the_other_socket(sockets):
    # Dual-stack would make the second bind fail on Linux, where the container runs.
    assert sockets[1].getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1


@needs_ipv6
def test_one_server_answers_on_both(sockets):
    server = uvicorn.Server(uvicorn.Config(_app, log_level="warning", lifespan="off"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": sockets}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        port = sockets[0].getsockname()[1]
        assert _get("127.0.0.1", port) == (200, b"pong")
        assert _get("::1", port) == (200, b"pong")
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert not thread.is_alive()


@pytest.mark.parametrize(
    "error, level",
    [
        # No IPv6 on the host: expected somewhere, so a warning.
        (OSError(errno.EAFNOSUPPORT, "Address family not supported by protocol"), logging.WARNING),
        (OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address"), logging.WARNING),
        # Anything else is not expected. The API still starts; the log says so louder.
        (OSError(errno.EADDRINUSE, "Address already in use"), logging.ERROR),
    ],
)
def test_without_the_ipv6_listener_the_api_still_starts_on_ipv4(monkeypatch, caplog, error, level):
    real = serve._bound

    def no_ipv6(family, host, port):
        if family == socket.AF_INET6:
            raise error
        return real(family, host, port)

    monkeypatch.setattr(serve, "_bound", no_ipv6)
    # uvicorn's logging config stops its loggers propagating to the root one
    # caplog listens on, so listen on the launcher's logger itself.
    serve.log.addHandler(caplog.handler)
    try:
        opened = serve.open_sockets(0)
    finally:
        serve.log.removeHandler(caplog.handler)
    try:
        assert [s.family for s in opened] == [socket.AF_INET]
        (record,) = [r for r in caplog.records if "No IPv6 listener" in r.getMessage()]
        assert record.levelno == level
    finally:
        for sock in opened:
            sock.close()


def test_a_failed_bind_does_not_leak_its_socket(monkeypatch):
    closed = []

    class Refusing(socket.socket):
        def bind(self, address):
            raise OSError(98, "Address already in use")

        def close(self):
            closed.append(self)
            super().close()

    monkeypatch.setattr(serve.socket, "socket", Refusing)
    with pytest.raises(OSError):
        serve._bound(socket.AF_INET, "0.0.0.0", 0)
    assert len(closed) == 1


class _Recorder:
    """Stands in for uvicorn.Server: records what main() built and ran."""

    instances: list["_Recorder"] = []
    starts = True

    def __init__(self, config):
        self.config = config
        self.started = False
        self.sockets = None
        _Recorder.instances.append(self)

    def run(self, sockets=None):
        self.sockets = sockets
        self.started = _Recorder.starts


@pytest.fixture
def recorder(monkeypatch):
    _Recorder.instances = []
    _Recorder.starts = True
    opened: list[socket.socket] = []
    real = serve.open_sockets

    def on_a_free_port(port=serve.PORT):
        opened.extend(real(0))
        return list(opened)

    monkeypatch.setattr(serve, "open_sockets", on_a_free_port)
    monkeypatch.setattr(serve.uvicorn, "Server", _Recorder)
    yield _Recorder
    for sock in opened:
        sock.close()


def test_main_serves_the_app_on_the_open_sockets(recorder):
    serve.main()
    (server,) = recorder.instances
    assert server.config.app == "main:app"
    assert server.config.access_log is False
    assert server.sockets and server.sockets[0].family == socket.AF_INET


def test_main_exits_like_uvicorn_when_the_app_never_started(recorder):
    recorder.starts = False
    with pytest.raises(SystemExit) as exit_info:
        serve.main()
    assert exit_info.value.code == serve.STARTUP_FAILURE == 3


# ---------------------------- several workers ---------------------------- #


class _Supervisor:
    """Stands in for uvicorn's Multiprocess: records what main() handed it."""

    runs: list["_Supervisor"] = []

    def __init__(self, config, target, sockets):
        self.config, self.target, self.sockets = config, target, sockets

    def run(self):
        _Supervisor.runs.append(self)


@pytest.fixture
def several(recorder, monkeypatch):
    """API_WORKERS=4, with the migrations, the loading of the app and the supervisor recorded instead of run."""
    from cv_core import logging as core_logging
    from core.settings import settings
    from db import migrate

    migrated: list[str] = []
    monkeypatch.setattr(settings, "api_workers", 4)
    monkeypatch.setattr(migrate, "apply_migrations", lambda url: migrated.append(url) or [])
    monkeypatch.setattr(serve, "share_the_app", lambda: migrated.append("app loaded"))
    monkeypatch.setattr(core_logging, "setup_logging", lambda **kw: None)
    monkeypatch.setenv(migrate.MIGRATED_ENV, "0")      # put back as it was after the test
    monkeypatch.setattr(serve, "Multiprocess", _Supervisor)
    _Supervisor.runs = []
    return migrated


def test_several_workers_share_the_sockets_after_one_migration(several, recorder):
    import os

    from core.settings import settings
    from db.migrate import MIGRATED_ENV

    serve.main()
    (supervisor,) = _Supervisor.runs
    (server,) = recorder.instances
    assert server.config.app == "main:app"
    assert supervisor.config.workers == server.config.workers == 4
    assert supervisor.target.__self__.server is server    # each worker runs the same server
    assert supervisor.sockets[0].family == socket.AF_INET
    assert server.sockets is None                         # the parent serves nothing itself
    assert several == [settings.database_url, "app loaded"]   # each once, before the workers
    assert os.environ[MIGRATED_ENV] == "1"                # and each worker is told


def test_no_worker_starts_when_the_migrations_fail(several, monkeypatch):
    from db import migrate

    def broken(url):
        raise RuntimeError("migration 0099 failed")

    monkeypatch.setattr(migrate, "apply_migrations", broken)
    with pytest.raises(SystemExit) as exit_info:
        serve.main()
    assert exit_info.value.code == serve.STARTUP_FAILURE
    assert _Supervisor.runs == []


def test_no_worker_starts_when_the_app_fails_to_load(several, monkeypatch):
    def broken():
        raise ImportError("no such module")

    monkeypatch.setattr(serve, "share_the_app", broken)
    with pytest.raises(SystemExit) as exit_info:
        serve.main()
    assert exit_info.value.code == serve.STARTUP_FAILURE
    assert _Supervisor.runs == []


def test_a_worker_drops_the_supervisors_signal_handlers():
    """Forked, it starts with them, and they only note the signal for the supervisor's loop."""
    seen = {}

    class Server:
        def run(self, sockets):
            seen.update({sig: signal.getsignal(sig) for sig in serve.SIGNALS}, sockets=sockets)

    before = {sig: signal.getsignal(sig) for sig in serve.SIGNALS}
    try:
        for sig in serve.SIGNALS:
            signal.signal(sig, lambda *_: None)
        serve._Worker(Server()).run(sockets=["the launcher's"])
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)
    assert seen.pop("sockets") == ["the launcher's"]
    assert seen.pop(signal.SIGINT) is signal.default_int_handler
    assert set(seen.values()) == {signal.SIG_DFL}


def test_one_worker_is_the_single_server_it_always_was(recorder, monkeypatch):
    monkeypatch.setattr(serve, "Multiprocess", _Supervisor)
    _Supervisor.runs = []
    serve.main()
    (server,) = recorder.instances
    assert server.config.workers == 1
    assert server.sockets and _Supervisor.runs == []


def test_a_worker_skips_the_migrations_the_launcher_applied(monkeypatch):
    from db import base, migrate

    def must_not_run(url):
        raise AssertionError("migrations applied again")

    monkeypatch.setattr(migrate, "apply_migrations", must_not_run)
    monkeypatch.setenv(migrate.MIGRATED_ENV, "1")
    base.init_db()


# The launcher as main() runs it, around a stand-in for the app: the real one is loaded by
# `import main` in share_the_app, and this one is what the workers serve.
_WORKERS = """
import os
import sys
import types
import uvicorn
from uvicorn.supervisors import Multiprocess
import serve
from tests.unit import serve_workers_app

sockets = serve.open_sockets(0)
print(sockets[0].getsockname()[1], flush=True)
serve_workers_app.loaded_by = os.getpid()
sys.modules["main"] = types.SimpleNamespace(app=types.SimpleNamespace(openapi=dict))
serve.share_the_app()
config = uvicorn.Config("tests.unit.serve_workers_app:app", workers=2, log_level="warning", lifespan="off")
Multiprocess(config, target=serve._Worker(uvicorn.Server(config)).run, sockets=sockets).run()
"""


def _get_retrying(host: str, port: int, deadline: float) -> tuple[int, bytes]:
    while True:
        try:
            return _get(host, port)
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)


def test_two_worker_processes_answer_on_the_launchers_sockets():
    """The workers answer on the launcher's sockets, and a worker busy with one request leaves the
    next to the other: what more than one core buys a page load's burst. Each is a copy of the
    launcher, with the app it loaded."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(serve.__file__).resolve().parent
    launcher = subprocess.Popen([sys.executable, "-c", _WORKERS], cwd=root, stdout=subprocess.PIPE, text=True)
    try:
        port = int(launcher.stdout.readline())
        deadline = time.monotonic() + 20
        _get_retrying("127.0.0.1", port, deadline)          # one worker is up

        loaded_by: set[int] = set()

        def overlapping_pair() -> set[int]:
            answers: list[bytes] = []

            def ask():
                answers.append(_get_retrying("127.0.0.1", port, deadline)[1])

            first = threading.Thread(target=ask)
            first.start()
            time.sleep(0.1)                                  # the first worker is now busy for 0.2 s more
            second = threading.Thread(target=ask)
            second.start()
            first.join(10)
            second.join(10)
            assert len(answers) == 2
            loaded_by.update(int(a.split()[1]) for a in answers)
            return {int(a.split()[0]) for a in answers}

        # Until the second worker has started, both of a pair queue on the first: ask again.
        pids = overlapping_pair()
        while len(pids) < 2 and time.monotonic() < deadline:
            pids = overlapping_pair()
        assert len(pids) == 2
        assert launcher.pid not in pids
        assert all(pid != os.getpid() for pid in pids)
        assert loaded_by == {launcher.pid}                   # neither worker loaded the app itself
    finally:
        launcher.send_signal(signal.SIGTERM)
        try:
            launcher.wait(15)
        except subprocess.TimeoutExpired:
            launcher.kill()
            launcher.wait()
