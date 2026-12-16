"""CI back-pressure in the scheduler (_runner, _auto_retry_scan) and loop._ship_tail.

Invented repos/slugs; no network; no cancel/rerun API exists to be called.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-ci-hold-sched-"))

import ci_backpressure as cb  # noqa: E402
import ci_triage  # noqa: E402
import loop  # noqa: E402
import pytest  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402

PATH_A, PATH_B = "/srv/acme-test/repo-a", "/srv/acme-test/repo-b"
A, B = "acme-test/repo-a", "acme-test/repo-b"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("COXD_HOME", str(tmp_path))
    cb.reset()
    cb._SLUGS.update({PATH_A: A, PATH_B: B})
    supervisor._running.clear()
    monkeypatch.setattr(supervisor, "_last_started_repo", None)
    yield
    cb.reset()


def _set_hold(slug, held, now=None):
    cb._load()[slug] = {"held": held, "queued": 8, "oldest_min": 50, "since": 1.0,
                        "seen": now or time.time()}


def _run_runner(monkeypatch, secs=0.3):
    started = []

    async def fake_run_one(tid, *a, **k):
        started.append(tid)
        await asyncio.sleep(30)

    monkeypatch.setattr(supervisor, "_run_one", fake_run_one)

    async def main():
        r = asyncio.create_task(supervisor._runner(4, "w", "r", "m"))
        await asyncio.sleep(secs)
        r.cancel()
        for t in list(supervisor._running.values()):
            t.cancel()
        await asyncio.sleep(0)

    asyncio.run(main())
    return started


def test_held_repo_skipped_others_run(monkeypatch):
    store.create_task("a1", "repo-a", "b", "/wt", repo_path=PATH_A)
    store.create_task("b1", "repo-b", "b", "/wt", repo_path=PATH_B)
    _set_hold(A, True)
    assert _run_runner(monkeypatch) == ["b1"]
    assert store.get_task("a1")["state"] == "queued"


def test_held_task_starts_after_release(monkeypatch):
    store.create_task("a1", "repo-a", "b", "/wt", repo_path=PATH_A)
    _set_hold(A, True)
    assert _run_runner(monkeypatch) == []
    _set_hold(A, False)
    supervisor._running.clear()
    assert _run_runner(monkeypatch) == ["a1"]


def test_auto_retry_skips_held_repo(monkeypatch):
    store.create_task("a1", "repo-a", "b", "/wt", repo_path=PATH_A)
    store.set_state("a1", "needs_human", "hook-timeout")
    monkeypatch.setattr(supervisor.triage, "due", lambda t, now: True)
    monkeypatch.setattr(supervisor, "_ownership_ready", lambda: True)
    _set_hold(A, True)
    assert supervisor._auto_retry_scan("w", "r", "m") == []
    _set_hold(A, False)
    assert supervisor._auto_retry_scan("w", "r", "m") == ["a1"]


def test_ship_tail_waits_then_ships(monkeypatch):
    import ship
    store.create_task("a1", "repo-a", "b", "/wt", repo_path=PATH_A)
    store.set_state("a1", "reviewing")
    shipped, events = [], []
    monkeypatch.setattr(loop, "_CI_HOLD_POLL_S", 0.05)
    monkeypatch.setattr(ship, "ship", lambda tid: (shipped.append(tid), ("no-changes", None))[1])
    monkeypatch.setattr(loop, "_terminal", lambda tid, st, why: st)
    monkeypatch.setattr(ci_triage, "repo_slug", lambda p: None)
    _set_hold(A, True)

    def emit(kind, data=None):
        events.append(kind)

    async def main():
        task = asyncio.create_task(loop._ship_tail("a1", None, emit))
        await asyncio.sleep(0.2)
        assert shipped == [] and cb.is_waiting("a1")
        assert store.get_task("a1")["state"] == "reviewing"  # nothing claimed/shipped yet
        _set_hold(A, False)
        await asyncio.wait_for(task, 5)

    asyncio.run(main())
    assert shipped == ["a1"] and not cb.is_waiting("a1")
    assert events.count("ci-hold") == 1 and "ci-hold-release" in events


def test_ship_tail_not_held_ships_immediately(monkeypatch):
    import ship
    store.create_task("b1", "repo-b", "b", "/wt", repo_path=PATH_B)
    shipped = []
    monkeypatch.setattr(ship, "ship", lambda tid: (shipped.append(tid), ("no-changes", None))[1])
    monkeypatch.setattr(loop, "_terminal", lambda tid, st, why: st)
    _set_hold(A, True)  # a different repo is held
    asyncio.run(loop._ship_tail("b1", None, lambda *a, **k: None))
    assert shipped == ["b1"]


def test_hold_wait_is_cancellable(monkeypatch):
    store.create_task("a1", "repo-a", "b", "/wt", repo_path=PATH_A)
    monkeypatch.setattr(loop, "_CI_HOLD_POLL_S", 0.05)
    _set_hold(A, True)

    async def main():
        task = asyncio.create_task(loop._await_ci_release("a1", PATH_A, lambda *a, **k: None))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert not cb.is_waiting("a1")
