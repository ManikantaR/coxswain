"""Opening a store connection must not need the write lock once migrations ran.

Regression: every _conn() ran BEGIN IMMEDIATE for the one-time backfills, so a busy
board (SSE ticks, /api/ci, workers) hit "database is locked" and the server died.

    cd coxd && python test_store_lock.py
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-lock-")

import store  # noqa: E402

fails = 0


def check(name: str, ok: bool) -> None:
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += 0 if ok else 1


store._conn().close()  # first open: runs both migrations and writes their markers

# Another connection holds the write lock (like a worker mid-transaction).
holder = sqlite3.connect(store.db_path(), timeout=0)
holder.execute("BEGIN IMMEDIATE")

t0 = time.monotonic()
try:
    c = store._conn()
    c.execute("SELECT COUNT(*) FROM tasks").fetchone()
    c.close()
    opened = True
except sqlite3.OperationalError:
    opened = False
check("connection opens while another holds the write lock", opened)
check("opening does not wait on the lock", time.monotonic() - t0 < 2.0)
holder.rollback()
holder.close()

# Fresh db without markers still runs the migrations (slow path unchanged).
c = store._conn()
check("ledger marker present", store._migrated(c, "ledger_backfill_v1"))
check("best-streak marker present", store._migrated(c, "best_streak_backfill_v1"))
c.execute("DELETE FROM meta")
c.commit()
check("marker missing → not migrated", not store._migrated(c, "ledger_backfill_v1"))
c.close()
store._SCHEMA_READY.clear()  # a new process: the once-per-process schema flag is unset
store._conn().close()  # re-runs the slow path and re-writes markers
c = store._conn()
check("slow path re-writes markers", store._migrated(c, "ledger_backfill_v1"))
c.close()

print("all ok" if not fails else f"{fails} failed")
sys.exit(1 if fails else 0)
