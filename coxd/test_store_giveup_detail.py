"""A lock wait / give-up is recorded with the store function name, how long it waited and,
when the holder is a write in the same process, which function held the lock. No task content.

    cd coxd && python test_store_giveup_detail.py
(invented data only)
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-giveup-")

import store  # noqa: E402

fails = 0


def check(name: str, ok: bool) -> None:
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += 0 if ok else 1


SECRET = "do-not-log-this-brief-text"
store.create_task("task-test-gu-1", "repo-test", SECRET, "/tmp/wt")
store.BUSY_MS = 100
store.RETRY_TRIES, store.RETRY_BUDGET_S = 2, 0.0
store.RETRY_BASE_S, store.RETRY_MAX_S = 0.02, 0.05


def rows(kind: str) -> list[str]:
    c = sqlite3.connect(store.db_path())
    try:
        return [r[0] for r in c.execute("SELECT detail FROM health_events WHERE kind=?", (kind,))]
    finally:
        c.close()


# 1. lock held by another process-like connection (no in-process holder)
h = sqlite3.connect(store.db_path(), timeout=0)
h.execute("BEGIN IMMEDIATE")
err = None
try:
    store.set_state("task-test-gu-1", "working", SECRET)
except store.LockGiveUp as e:
    err = e
h.rollback()
h.close()
store._flush_health()  # the rows could not be written while the lock was held: queued, then landed
check("give-up raises LockGiveUp (still an OperationalError)",
      isinstance(err, store.LockGiveUp) and isinstance(err, sqlite3.OperationalError))
check("LockGiveUp carries the function name and the wait",
      err is not None and err.fn_name == "set_state" and err.waited_s >= 0)
gu, lw = rows("lock_giveup"), rows("lock_wait")
check("one lock_giveup row names the function and the wait",
      len(gu) == 1 and "fn=set_state" in gu[0] and "waited=" in gu[0])
check("lock_wait rows name the function too", lw and all("fn=set_state" in d for d in lw))
check("no holder is claimed when the holder is another process",
      all("holder=" not in d for d in gu + lw))
check("no task content or ids in any health row",
      not any(SECRET in d or "task-test-gu-1" in d for d in gu + lw))

# 2. holder in the same process: a store write that is slow while it holds the lock
started = threading.Event()


@store._retry_writes
def slow_holder() -> None:
    with store._conn() as c:
        c.execute("INSERT INTO notify_log(ts,title) VALUES(?,?)", (time.time(), "t"))
        started.set()
        time.sleep(1.5)


th = threading.Thread(target=slow_holder)
th.start()
started.wait()
try:
    store.set_state("task-test-gu-1", "working", "go")
except store.LockGiveUp:
    pass
th.join()
store._flush_health()
gu2 = rows("lock_giveup")
check("the same-process holder is named, with how long it held",
      len(gu2) == 2 and "holder=slow_holder" in gu2[-1] and "held=" in gu2[-1])
check("the holder registry is empty again afterwards", store._holder() is None)

print("all ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
