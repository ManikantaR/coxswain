"""The causes found for 'database is locked' give-ups, each failing on the old code.

1. First open of a db that still needs the ledger / best-streak backfill scanned every
   result event INSIDE BEGIN IMMEDIATE, with one full cost_ledger scan per event (no
   task_id index): quadratic, so the write lock was held for minutes on a big db.
2. `with _conn() as c:` only committed; the handle was never closed.
3. set_state / cas_state / create_task / log_notify wrote the row and its event in two
   transactions, so one give-up could leave a state change without its event.

    cd coxd && python test_store_lock_cause.py
(invented data only)
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-cause-")

import store  # noqa: E402

fails = 0


def check(name: str, ok: bool) -> None:
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += 0 if ok else 1


# --- 1. first-open backfill must not hold the write lock for the whole scan -----------
N = 8000
store.create_task("task-test-lock-1", "repo-test", "brief", "/tmp/wt")
now = time.time()
raw = sqlite3.connect(store.db_path())
raw.executemany("INSERT INTO events(task_id,ts,kind,data) VALUES(?,?,?,?)",
                [(f"task-test-{i % 400}", now - 1e6 + i, "result",
                  json.dumps({"cost": 0.5 + i % 7})) for i in range(N)])
raw.executemany("INSERT INTO cost_ledger(task_id,ts,delta) VALUES(?,?,?)",
                [(f"task-test-{i % 400}", now - 1e5 + i, 0.3) for i in range(N)])
raw.execute("DELETE FROM meta")  # as on a db that has not been migrated yet
raw.commit()
raw.close()
store._SCHEMA_READY.clear()

longest = 0.0
stop = threading.Event()
opened = threading.Event()


def prober() -> None:
    """Try to take the write lock every few ms; record the longest time it was refused."""
    global longest
    p = sqlite3.connect(store.db_path(), timeout=0, check_same_thread=False)
    blocked_since = None
    opened.set()
    while not stop.is_set():
        try:
            p.execute("BEGIN IMMEDIATE")
            p.rollback()
            if blocked_since is not None:
                longest = max(longest, time.monotonic() - blocked_since)
                blocked_since = None
        except sqlite3.OperationalError:
            blocked_since = blocked_since or time.monotonic()
        time.sleep(0.005)
    if blocked_since is not None:
        longest = max(longest, time.monotonic() - blocked_since)
    p.close()


th = threading.Thread(target=prober)
th.start()
opened.wait()
t0 = time.monotonic()
store._conn().close()  # first open: runs both backfills
total = time.monotonic() - t0
stop.set()
th.join()
print(f"first open took {total:.2f}s; longest write-lock refusal {longest:.2f}s")
check("first-open backfill leaves the write lock free except for its inserts", longest < 1.0)
raw = sqlite3.connect(store.db_path())
added = raw.execute("SELECT COUNT(*) FROM cost_ledger").fetchone()[0]
raw.close()
check("backfill still inserts the missing ledger rows exactly once (no overlap here)",
      added == 2 * N)
store._SCHEMA_READY.clear()
store._conn().close()
raw = sqlite3.connect(store.db_path())
check("second open does not backfill again",
      raw.execute("SELECT COUNT(*) FROM cost_ledger").fetchone()[0] == added)
raw.close()

# --- 2. `with _conn()` closes the handle ------------------------------------------------
with store._conn() as c:
    c.execute("SELECT 1")
try:
    c.execute("SELECT 1")
    closed = False
except sqlite3.ProgrammingError:
    closed = True
check("`with _conn() as c` closes the connection on exit", closed)

# --- 3. row and event are one transaction ------------------------------------------------
store.create_task("task-test-lock-2", "repo-test", "brief", "/tmp/wt")


def n_events(tid: str, kind: str) -> int:
    return sum(1 for e in store.events(tid) if e["kind"] == kind)


before = n_events("task-test-lock-2", "state")
h = sqlite3.connect(store.db_path(), timeout=0)
h.execute("BEGIN IMMEDIATE")
store.BUSY_MS, store.RETRY_BASE_S, store.RETRY_MAX_S = 50, 0.01, 0.02
store.RETRY_TRIES, store.RETRY_BUDGET_S = 2, 0.0
try:
    store.set_state("task-test-lock-2", "working", "go")
    gave_up = False
except store.LockGiveUp:
    gave_up = True
h.rollback()
h.close()
t = store.get_task("task-test-lock-2")
check("a give-up leaves neither the state change nor a half-written event",
      gave_up and t["state"] == "queued" and n_events("task-test-lock-2", "state") == before)
store.set_state("task-test-lock-2", "working", "go")
check("set_state writes the state and its event together",
      store.get_task("task-test-lock-2")["state"] == "working"
      and n_events("task-test-lock-2", "state") == before + 1)

print("all ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
