"""A write refused past every retry is never lost silently: write_or_defer queues it,
flush_deferred lands it exactly once, and every caller that used to swallow the error
(loop error event, notify log, agy cleanup event, landed streak/deploy-failed, egress)
now defers. A supervisor step that hits a give-up ends with `store-locked: <function>`.

    cd coxd && python test_store_defer.py
(invented data only)
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-defer-")

import agy_handoff  # noqa: E402
import egress  # noqa: E402
import landed  # noqa: E402
import loop  # noqa: E402
import notify  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402

fails = 0


def check(name: str, ok: bool) -> None:
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += 0 if ok else 1


store.create_task("task-test-df-1", "repo-test", "brief", "/tmp/wt")
store.BUSY_MS = 50
store.RETRY_TRIES, store.RETRY_BUDGET_S = 2, 0.0
store.RETRY_BASE_S, store.RETRY_MAX_S = 0.01, 0.02


def lock() -> sqlite3.Connection:
    h = sqlite3.connect(store.db_path(), timeout=0)
    h.execute("BEGIN IMMEDIATE")
    return h


def unlock(h: sqlite3.Connection) -> None:
    h.rollback()
    h.close()


def count(tid: str, kind: str) -> int:
    return sum(1 for e in store.events(tid) if e["kind"] == kind)


# 1. the primitive
h = lock()
ok = store.write_or_defer(store.append_event, "task-test-df-1", "note", {"n": 1})
check("write_or_defer returns False and queues when the lock outlives the retries",
      ok is False and store.deferred_count() == 1)
check("flush while still locked keeps it queued, does not raise",
      store.flush_deferred() == 0 and store.deferred_count() == 1)
unlock(h)
check("flush after release lands it", store.flush_deferred() == 1 and store.deferred_count() == 0)
check("it landed exactly once", count("task-test-df-1", "note") == 1)
check("a second flush does not repeat it",
      store.flush_deferred() == 0 and count("task-test-df-1", "note") == 1)
check("write_or_defer lands directly when the db is free",
      store.write_or_defer(store.append_event, "task-test-df-1", "note", {"n": 2}) is True
      and count("task-test-df-1", "note") == 2)

# 2. order is kept: a write after a deferred one waits behind it
h = lock()
store.write_or_defer(store.append_event, "task-test-df-1", "ord", {"n": 1})
unlock(h)
store.write_or_defer(store.append_event, "task-test-df-1", "ord", {"n": 2})
ords = [e["data"]["n"] for e in store.events("task-test-df-1") if e["kind"] == "ord"]
check("earlier deferred writes land before later ones", ords == [1, 2])

# 3. callers that used to swallow the failure
h = lock()
loop._record_failure_text("task-test-df-1", "login expired")
check("loop error event is deferred", store.deferred_count() == 1)
notify._config = lambda: {"ntfy_topic": "t"}
notify._ntfy = lambda *a, **k: None
notify.notify("t", "m", "default", task_id="task-test-df-1", reason="r")
check("notify log is deferred", store.deferred_count() == 2)
agy_handoff.remote_head = lambda *a, **k: None
agy_handoff.delete_handoff_branch({"id": "task-test-df-1", "lane": "agy-handoff",
                                   "repo_path": "/tmp/x"})
check("agy cleanup event is deferred", store.deferred_count() == 3)
egress.record("task-test-df-1", "blocked.example.invalid", 443, "observe", [])
check("egress event is deferred", store.deferred_count() == 4)
unlock(h)
check("all four land after release", store.flush_deferred() == 4)
check("each exactly once",
      count("task-test-df-1", "error") == 1 and count("task-test-df-1", "notify-sent") == 1
      and count("task-test-df-1", "agy-branch-cleanup") == 1
      and count("task-test-df-1", egress.EVENT_KIND) == 1)

# 4. landed: the streak is replayed, not lost
t = {"id": "task-test-df-1", "repo": "repo-test", "pr_url": "https://example.invalid/pull/1",
     "greenlight_tier": "GREEN", "greenlight_reasons": "[]", "repo_path": ""}
landed._pr_facts = lambda *a, **k: (True, [])
h = lock()
landed._record_streak(t, "o/r")
check("landed streak is deferred on a give-up", store.deferred_count() == 1)
unlock(h)
store.flush_deferred()
check("landed streak lands once after release", count("task-test-df-1", "streak") == 1)

# 5. supervisor step that hits a give-up
async def boom(*a, **k):
    raise store.LockGiveUp("database is locked", "set_session", 61.0)


loop.run_task = boom
loop._alert_needs_human = lambda tid: None
store.set_state("task-test-df-1", "working", "go")
h = lock()  # the failure path's own writes meet the same lock: they are deferred, not lost
asyncio.run(supervisor._run_one("task-test-df-1", "m", "m", "low"))
check("failure path with the db still locked defers its writes", store.deferred_count() == 2)
unlock(h)
store.flush_deferred()
tk = store.get_task("task-test-df-1")
check("step stops with a clear reason, not success",
      tk["state"] == "needs_human" and tk["reason"] == "store-locked: set_session")
check("the error event is recorded", count("task-test-df-1", "error") == 2)

print("all ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
