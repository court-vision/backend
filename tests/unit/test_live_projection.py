"""Reading the live projection: the morning's snapshot, kept a few minutes per process."""

from datetime import date, timedelta

import pytest

from services.numbers import live_projection as live

pytestmark = pytest.mark.unit

# `live_projection.kept` as the module defines it, before the suite's stub (conftest) replaces it
_KEPT = live.kept

MON = date(2026, 11, 16)


def test_a_kept_snapshot_is_read_once(monkeypatch):
    reads = []
    monkeypatch.setattr(live, "kept", _KEPT)      # the suite stubs it (conftest); this test reads it
    monkeypatch.setattr(live, "load", lambda season, day: reads.append(day) or "snapshot")
    live.forget()
    assert live.kept("2026-27", MON) == "snapshot" and live.kept("2026-27", MON) == "snapshot"
    assert live.kept("2026-27", MON + timedelta(days=1)) == "snapshot"
    assert reads == [MON, MON + timedelta(days=1)]
    live.forget()
