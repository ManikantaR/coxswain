"""Tests for coxd/autoarchive.py — auto-archive of landed cards after N hours.

Invented ids only. Runs under pytest.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-autoarchive-init-"))

import autoarchive  # noqa: E402
import store  # noqa: E402

H = 3600


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("COXD_HOME", str(tmp_path))
    monkeypatch.delenv("COXD_AUTO_ARCHIVE_LANDED_HOURS", raising=False)


def _mk(tid: str, state: str, age_h: float, *, bump_updated: bool = False) -> None:
    """Create a task in `state` whose state event is `age_h` hours old."""
    store.create_task(tid, "acme-widgets", "brief", f"/tmp/wt-{tid}")
    store.set_state(tid, state, "test")
    ts = time.time() - age_h * H
    with sqlite3.connect(store.db_path()) as c:
        c.execute("UPDATE events SET ts=? WHERE task_id=? AND kind='state'", (ts, tid))
        c.execute("UPDATE tasks SET updated=? WHERE id=?",
                  (time.time() if bump_updated else ts, tid))


def _archived(tid: str):
    return store.get_task(tid).get("archived_at")


def test_23h_stays_25h_archives(capsys) -> None:
    _mk("task-test-1", "landed", 23)
    _mk("task-test-2", "landed", 25)
    assert autoarchive.sweep() == ["task-test-2"]
    assert not _archived("task-test-1")
    assert _archived("task-test-2")
    lines = [ln for ln in capsys.readouterr().out.splitlines() if "[auto-archive]" in ln]
    assert len(lines) == 1 and "task-test-2" in lines[0]


@pytest.mark.parametrize("state", ["needs_human", "pr_ready", "failed", "waiting_quota",
                                   "waiting_agy", "working", "queued"])
def test_other_states_untouched(state) -> None:
    _mk("task-test-3", state, 100)
    assert autoarchive.sweep() == []
    assert not _archived("task-test-3")


def test_zero_disables(monkeypatch) -> None:
    monkeypatch.setenv("COXD_AUTO_ARCHIVE_LANDED_HOURS", "0")
    _mk("task-test-4", "landed", 100)
    assert autoarchive.sweep() == []
    assert not _archived("task-test-4")


def test_unparsable_disables(monkeypatch) -> None:
    monkeypatch.setenv("COXD_AUTO_ARCHIVE_LANDED_HOURS", "soon")
    _mk("task-test-5", "landed", 100)
    assert autoarchive.sweep() == []


def test_custom_hours(monkeypatch) -> None:
    monkeypatch.setenv("COXD_AUTO_ARCHIVE_LANDED_HOURS", "1")
    _mk("task-test-6", "landed", 2)
    _mk("task-test-7", "landed", 0.5)
    assert autoarchive.sweep() == ["task-test-6"]


def test_already_archived_not_rearchived() -> None:
    _mk("task-test-8", "landed", 100)
    store.archive_task("task-test-8")
    first = _archived("task-test-8")
    assert autoarchive.sweep() == []
    assert _archived("task-test-8") == first


def test_recent_updated_bump_does_not_defer() -> None:
    _mk("task-test-9", "landed", 30, bump_updated=True)
    assert autoarchive.sweep() == ["task-test-9"]


def test_unarchived_landed_card_stays_visible() -> None:
    _mk("task-test-10", "landed", 100)
    store.archive_task("task-test-10")
    store.unarchive_task("task-test-10")
    assert autoarchive.sweep() == []
    assert not _archived("task-test-10")
    # ...until another full window passes after the unarchive
    assert autoarchive.sweep(now=time.time() + 25 * H) == ["task-test-10"]


def test_fallback_to_updated_without_state_events() -> None:
    _mk("task-test-11", "landed", 30)
    _mk("task-test-12", "landed", 1)
    with sqlite3.connect(store.db_path()) as c:
        c.execute("DELETE FROM events WHERE kind='state'")
        c.execute("UPDATE tasks SET updated=? WHERE id='task-test-11'", (time.time() - 30 * H,))
    assert autoarchive.sweep() == ["task-test-11"]


def test_relanded_uses_latest_landed_event() -> None:
    _mk("task-test-13", "landed", 100)
    store.set_state("task-test-13", "working", "reopen")
    store.set_state("task-test-13", "landed", "again")  # fresh event, now
    assert autoarchive.sweep() == []
    assert not _archived("task-test-13")


def test_archive_only_state_guard() -> None:
    _mk("task-test-14", "pr_ready", 1)
    assert store.archive_task("task-test-14", only_state="landed") is False
    assert not _archived("task-test-14")
