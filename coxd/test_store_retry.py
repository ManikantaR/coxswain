"""Writes survive 'database is locked': busy_timeout + bounded retry, counted as health.

    cd coxd && python test_store_retry.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-retry-")

import store  # noqa: E402

fails = 0


def check(name: str, ok: bool) -> None:
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += 0 if ok else 1


def hold_lock(seconds: float) -> threading.Thread:
    h = sqlite3.connect(store.db_path(), timeout=0, check_same_thread=False)
    h.execute("BEGIN IMMEDIATE")
    ready = threading.Event()

    def release() -> None:
        ready.set()
        time.sleep(seconds)
        h.rollback()
        h.close()

    t = threading.Thread(target=release)
    t.start()
    ready.wait()
    return t


store.create_task("task-test-1", "repo-test", "brief", "/tmp/wt")
store.BUSY_MS = 300           # each attempt waits 0.3 s inside sqlite
store.RETRY_BASE_S = 0.1
store.RETRY_MAX_S = 0.4
store.RETRY_BUDGET_S = 0.0   # tries alone bound the test

# 1. Lock held ~2.5 s by another connection: the write waits, then succeeds, no exception.
t = hold_lock(2.5)
t0 = time.monotonic()
err = None
try:
    store.set_state("task-test-1", "working", "go")
except Exception as e:  # noqa: BLE001
    err = e
elapsed = time.monotonic() - t0
t.join()
check("write succeeds after waiting out the lock (no exception)", err is None)
check("it actually waited for the holder", elapsed >= 2.0)
check("row updated", store.get_task("task-test-1")["state"] == "working")
states = [e for e in store.events("task-test-1") if e["kind"] == "state"]
check("exactly one state event (no double append on retry)", len(states) == 1)
h = store.health_summary()
check("lock waits counted", h["lock_waits_24h"] >= 1)
check("no give-ups", h["lock_giveups_24h"] == 0)

# 2. Lock outlives the retry budget: give up with the lock error, counted.
store.RETRY_TRIES = 3
t = hold_lock(4.0)
gave_up = False
try:
    store.set_state("task-test-1", "failed", "x")
except sqlite3.OperationalError as e:
    gave_up = "locked" in str(e)
t.join()
check("gives up with OperationalError when lock outlasts retries", gave_up)
check("give-up counted", store.health_summary()["lock_giveups_24h"] == 1)
check("state unchanged after give-up", store.get_task("task-test-1")["state"] == "working")
store.RETRY_TRIES = 5

# 2b. Budget: even with few tries, retrying continues until RETRY_BUDGET_S has passed.
store.RETRY_TRIES = 1
store.RETRY_BUDGET_S = 1.5
t = hold_lock(1.0)
store.set_state("task-test-1", "working", "budget")
t.join()
check("retry budget outlasts the try count", store.get_task("task-test-1")["reason"] == "budget")
store.RETRY_TRIES = 5
store.RETRY_BUDGET_S = 0.0

# 3. Non-lock OperationalError is not retried.
calls = []


def boom():
    calls.append(1)
    raise sqlite3.OperationalError("no such table: nope")


try:
    store._retry_locked(boom)
except sqlite3.OperationalError:
    pass
check("non-lock error raised after one call", len(calls) == 1)

# 4. cas_state keeps its return value; add_cost under contention.
t = hold_lock(1.0)
ok = store.cas_state("task-test-1", "working", "gating")
store.add_cost("task-test-1", 0.5)
t.join()
check("cas_state returns True after waiting", ok is True)
check("cost recorded", abs(store.get_task("task-test-1")["cost"] - 0.5) < 1e-9)

# 5. Health windows + restart counter.
now = 2_000_000_000.0
for ts, kind, d in ((now - 100, "restart", "start"), (now - 3 * 86400, "restart", "old"),
                    (now - 10 * 86400, "restart", "ancient"), (now - 50, "crash", "ValueError: x"),
                    (now - 90000, "lock_wait", None), (now - 10, "lock_wait", None),
                    (now - 5, "lock_giveup", None)):
    store.record_health(kind, d, ts=ts)
s = store.health_summary(now=now)
check("restarts 24h", s["restarts_24h"] == 1)
check("restarts 7d", s["restarts_7d"] == 2)
check("last restart + reason",
      s["last_restart_ts"] == now - 100 and s["last_restart_reason"] == "start")
check("lock waits window", s["lock_waits_24h"] == 1)
check("give-ups window", s["lock_giveups_24h"] == 1)
check("last crash reason", s["last_crash_reason"] == "ValueError: x")
before = store.health_summary()["restarts_24h"]
store.record_health("restart", "forced")
after = store.health_summary()
check("forced restart increments the count", after["restarts_24h"] == before + 1)
check("newest restart reason shown", after["last_restart_reason"] == "forced")

print("all ok" if not fails else f"{fails} failed")
sys.exit(1 if fails else 0)
