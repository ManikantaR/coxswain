"""store-locked is retried once; a deferred park is a compare-and-set; replay overflow safe.

    cd coxd && python test_store_defer_park.py
(invented data only)
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-park-")

import loop  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402
import triage  # noqa: E402

fails = 0


def check(name: str, ok: bool) -> None:
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += 0 if ok else 1


# 1. store-locked: one automatic retry, no page before it, then it is spent
store.create_task("task-test-pk-1", "repo-test", "brief", "/tmp/wt")
store.set_state("task-test-pk-1", "needs_human", "store-locked: set_state")
t = store.get_task("task-test-pk-1")
check("triage marks store-locked retryable", triage.triage(t["reason"])["retry"] is True)
check("retry pending before the retry is used", triage.retry_pending(t))
store.append_event("task-test-pk-1", triage.AUTO_RETRY_EVENT, {})
check("a second give-up has no retry left (so it pages once)",
      not triage.retry_pending(store.get_task("task-test-pk-1")))

# 2. deferred park is a compare-and-set
alerts: list[str] = []
loop._alert_needs_human = alerts.append
store.create_task("task-test-pk-2", "repo-test", "brief", "/tmp/wt")
store.set_state("task-test-pk-2", "working", "go")
store.BUSY_MS, store.RETRY_TRIES, store.RETRY_BUDGET_S = 50, 1, 0.0
import sqlite3  # noqa: E402

h = sqlite3.connect(store.db_path(), timeout=0)
h.execute("BEGIN IMMEDIATE")
supervisor._park_needs_human("task-test-pk-2", "store-locked: set_state")
h.rollback()
h.close()
store.cas_state("task-test-pk-2", "working", "queued", "resumed")  # moved meanwhile
store.flush_deferred()
tk = store.get_task("task-test-pk-2")
check("a resumed task keeps its newer state", tk["state"] == "queued" and not alerts)
store.create_task("task-test-pk-3", "repo-test", "brief", "/tmp/wt")
store.set_state("task-test-pk-3", "working", "go")
h = sqlite3.connect(store.db_path(), timeout=0)
h.execute("BEGIN IMMEDIATE")
supervisor._park_needs_human("task-test-pk-3", "store-locked: set_state")
h.rollback()
h.close()
store.flush_deferred()
check("a landed replay parks and makes exactly one alert decision",
      store.get_task("task-test-pk-3")["state"] == "needs_human" and alerts == ["task-test-pk-3"])

# 3. overflow while the head is being replayed
seen: list[int] = []
store.DEFERRED_MAX = 3


def mk(i: int):
    def w() -> None:
        if i == 0:  # while replaying the oldest, an overflow drops it from the queue
            # queue is non-empty and mid-replay, so this is queued behind the others
            store.write_or_defer(lambda: seen.append(99))
        seen.append(i)
    return w


with store._DEFERRED_LOCK:
    store._DEFERRED[:] = [(f"w{i}", mk(i), (), {}) for i in range(3)]
store.flush_deferred()
check("overflow during replay drops no unreplayed entry; each ran once, in order",
      [x for x in seen if x != 99] == [0, 1, 2] and store.deferred_count() == 0)

print("all ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
