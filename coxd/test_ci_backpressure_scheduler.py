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


def _stub_ship(monkeypatch, shipped):
    import ship
    monkeypatch.setattr(ship, "ship", lambda tid: (shipped.append(tid), ("no-changes", None))[1])
    monkeypatch.setattr(loop, "_terminal", lambda tid, st, why: st)
    monkeypatch.setattr(ci_triage, "repo_slug", lambda p: None)


def test_ship_tail_parks_when_held_then_resumes_into_ship(monkeypatch):
    store.create_task("a1", "repo-a", "b", "/wt", repo_path=PATH_A)
    store.set_state("a1", "reviewing")
    shipped = []
    _stub_ship(monkeypatch, shipped)
    _set_hold(A, True)
    events = []

    out = asyncio.run(loop._ship_tail("a1", None, lambda k, d=None: events.append(k)))
    assert out == "queued" and shipped == []
    t = store.get_task("a1")
    assert (t["state"], t["reason"]) == ("queued", cb.CI_HOLD_RESUME)
    assert events == ["ci-hold"] and cb.is_waiting("a1")

    _set_hold(A, False)
    asyncio.run(loop.ship_resume("a1"))
    assert shipped == ["a1"] and not cb.is_waiting("a1")


def test_ship_tail_not_held_ships_immediately(monkeypatch):
    store.create_task("b1", "repo-b", "b", "/wt", repo_path=PATH_B)
    shipped = []
    _stub_ship(monkeypatch, shipped)
    _set_hold(A, True)  # a different repo is held
    asyncio.run(loop._ship_tail("b1", None, lambda *a, **k: None))
    assert shipped == ["b1"]


def test_parked_tasks_free_slots_for_other_repos(monkeypatch):
    """Concurrency 2, two held repos: parking releases the slot, so repo C still starts;
    when A's hold lifts it resumes into ship (run_task is NOT run again)."""
    PATH_C = "/srv/acme-test/repo-c"
    cb._SLUGS[PATH_C] = "acme-test/repo-c"
    for tid, repo, path in (("a1", "repo-a", PATH_A), ("b1", "repo-b", PATH_B),
                            ("c1", "repo-c", PATH_C)):
        store.create_task(tid, repo, "b", "/wt", repo_path=path)
    shipped, worked = [], []
    _stub_ship(monkeypatch, shipped)
    monkeypatch.setattr(loop, "_terminal", lambda tid, st, why: st)

    async def fake_run_task(tid, *a, **k):  # the work is done; straight to the ship tail
        worked.append(tid)
        if tid == "c1":
            await asyncio.sleep(30)
            return "x"
        _set_hold(A if tid == "a1" else B, True)  # CI queue got deep during the work
        return await loop._ship_tail(tid, None, lambda k_, d=None: None)

    monkeypatch.setattr(loop, "run_task", fake_run_task)

    async def main():
        r = asyncio.create_task(supervisor._runner(2, "w", "r", "m"))
        await asyncio.sleep(1.5)
        parked = {t: (store.get_task(t)["state"], store.get_task(t)["reason"])
                  for t in ("a1", "b1")}
        c_running = "c1" in supervisor._running
        _set_hold(A, False)
        await asyncio.sleep(1.5)
        r.cancel()
        for t in list(supervisor._running.values()):
            t.cancel()
        await asyncio.sleep(0)
        return parked, c_running

    parked, c_running = asyncio.run(main())
    assert worked.count("c1") == 1 and c_running
    assert parked["a1"] == ("queued", cb.CI_HOLD_RESUME)
    assert shipped == ["a1"]                      # resumed into ship after release
    assert worked.count("a1") == 1                # work not redone
    assert store.get_task("b1")["state"] == "queued"  # still held


def test_stale_waiting_mark_cleared_on_stop_and_retry():
    store.create_task("a9", "repo-a", "b", "/wt", repo_path=PATH_A)
    store.set_state("a9", "queued", cb.CI_HOLD_RESUME)
    cb.mark_waiting("a9", True)
    assert cb.is_waiting("a9")
    store.set_state("a9", "needs_human", "stopped-by-user")  # stopped
    assert not cb.is_waiting("a9")
    cb.mark_waiting("a9", True)
    store.set_state("a9", "queued", None)  # retried
    assert not cb.is_waiting("a9")
