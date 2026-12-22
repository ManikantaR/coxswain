"""A 'database is locked' that outlives the store retries must not end the supervisor loops,
and a crash outside the loops is recorded for the health panel.

    cd coxd && python test_supervisor_loop_survives_lock.py
(invented data only; the lock is simulated by a failing store._conn.)
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-lockloop-")

import cli  # noqa: E402
import quota  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402

fails = 0


def check(name, cond):
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


store.create_task("task-test-1", "repo-test", "brief", "/tmp/wt")
store.RETRY_TRIES = 2          # tiny budget so the give-up is quick
store.RETRY_BASE_S = 0.01
store.RETRY_MAX_S = 0.02
store.RETRY_BUDGET_S = 0.0

real_conn = store._conn
locked = [True]


def conn(busy_ms=None):
    if locked[0] and busy_ms is None:  # health bookkeeping (busy_ms=250) still gets through
        raise sqlite3.OperationalError("database is locked")
    return real_conn(busy_ms)


calls = []
real_release = quota.release_due


def counting_release(*a, **kw):
    calls.append(1)
    return real_release(*a, **kw)


real_sleep = asyncio.sleep


async def fast_sleep(_s):
    await real_sleep(0.01)


async def main() -> None:
    task = asyncio.create_task(supervisor._runner(1, "w", "r", "e"))
    for _ in range(300):
        if len(calls) >= 3:
            break
        await real_sleep(0.02)
    check("runner ticked at least twice while locked", len(calls) >= 2)
    check("runner is still alive after the lock gave up", not task.done())
    locked[0] = False
    n = len(calls)
    for _ in range(300):
        if len(calls) > n:
            break
        await real_sleep(0.02)
    check("runner keeps going once the lock clears", len(calls) > n and not task.done())
    task.cancel()
    try:
        await task
        cancelled = False
    except asyncio.CancelledError:
        cancelled = True
    check("cancelling the runner still propagates CancelledError", cancelled)


store._conn = conn
quota.release_due = counting_release
supervisor._auto_retry_scan = lambda *a, **kw: None
supervisor.asyncio.sleep = fast_sleep  # same module object as asyncio: restored below
try:
    asyncio.run(main())
finally:
    supervisor.asyncio.sleep = real_sleep
    store._conn = real_conn
    quota.release_due = real_release

h = store.health_summary()
check("lock_wait health recorded", h["lock_waits_24h"] >= 2)
check("give-up recorded", h["lock_giveups_24h"] >= 1)
c = real_conn()
n_runner = c.execute("SELECT COUNT(*) FROM health_events WHERE kind='lock_wait' "
                     "AND detail LIKE 'runner:%'").fetchone()[0]
c.close()
check("runner's own lock_wait row recorded", n_runner >= 2)

# A non-lock error is still not swallowed by the guard.
async def boom_tick(*a, **kw):
    raise RuntimeError("not a lock")


orig_tick = supervisor._runner_tick
supervisor._runner_tick = boom_tick
try:
    asyncio.run(supervisor._runner(1, "w", "r", "e"))
    raised = False
except RuntimeError:
    raised = True
finally:
    supervisor._runner_tick = orig_tick
check("non-lock errors still end the runner", raised)

# Crash recording: _serve_all records once and marks the exception; cli.main skips it.
async def bad_loop(*a, **kw):
    raise RuntimeError("loop blew up")


async def never(*a, **kw):
    await real_sleep(3600)


class FakeServer:
    serve = staticmethod(never)


saved = {k: getattr(supervisor, k) for k in ("_runner",)}
supervisor._runner = bad_loop
for name in ("_cleanup_loop", "_agy_queue_loop", "_ci_hold_loop", "_prune_loop",
             "_auto_archive_loop", "_post_grade_loop"):
    saved[name] = getattr(supervisor, name)
    setattr(supervisor, name, never)
saved["watchdog.run"], saved["intake.run"] = supervisor.watchdog.run, supervisor.intake.run
supervisor.watchdog.run = supervisor.intake.run = never


def crashes() -> int:
    c = real_conn()
    try:
        return c.execute("SELECT COUNT(*) FROM health_events WHERE kind='crash' "
                         "AND detail LIKE 'RuntimeError:%'").fetchone()[0]
    finally:
        c.close()


async def serve_stub(**kw):
    await supervisor._serve_all(FakeServer(), 1, "w", "r", "e")

real_serve = supervisor.serve
supervisor.serve = serve_stub
try:
    try:
        cli.main(["serve"])
    except RuntimeError:
        pass
    check("crash from a loop recorded exactly once with the class", crashes() == 1)

    async def early_fail(**kw):  # fails before _serve_all (e.g. startup)
        raise RuntimeError("startup")

    supervisor.serve = early_fail
    try:
        cli.main(["serve"])
    except RuntimeError:
        pass
    check("crash outside _serve_all recorded by cli.main", crashes() == 2)
finally:
    supervisor.serve = real_serve
    for k, v in saved.items():
        if k.endswith(".run"):
            setattr(getattr(supervisor, k.split(".")[0]), "run", v)
        else:
            setattr(supervisor, k, v)

print("all ok" if not fails else f"{fails} failed")
sys.exit(1 if fails else 0)
