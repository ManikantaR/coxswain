"""/api/health and the Orchestrator health panel.

    cd coxd && python test_board_health.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-board-health-")
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import sqlite3  # noqa: E402

import board  # noqa: E402
import store  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

fails = 0


def check(name: str, ok: bool) -> None:
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += 0 if ok else 1


client = TestClient(board.app, base_url="http://localhost:8791")
keys = {"restarts_24h", "restarts_7d", "last_restart_ts", "last_restart_reason",
        "lock_waits_24h", "lock_giveups_24h", "last_crash_reason", "warn"}

r = client.get("/api/health")
d = r.json()
check("/api/health 200 with all keys", r.status_code == 200 and keys <= set(d))
check("empty store: zero counts, no warning", d["restarts_24h"] == 0 and d["warn"] is False)

store.record_health("restart", "start")
store.record_health("lock_wait", "database is locked")
d = client.get("/api/health").json()
check("restart counted", d["restarts_24h"] == 1 and d["last_restart_reason"] == "start")
check("lock wait counted, still no warning", d["lock_waits_24h"] == 1 and d["warn"] is False)

store.record_health("lock_giveup", "database is locked")
store.record_health("crash", "RuntimeError: boom")
d = client.get("/api/health").json()
check("give-up turns warn on", d["lock_giveups_24h"] == 1 and d["warn"] is True)
check("last crash reason exposed", d["last_crash_reason"] == "RuntimeError: boom")
check("factory payload carries health",
      client.get("/api/factory").json()["health"]["warn"] is True)
later = store.health_summary(now=time.time() + 2 * 86400)
check("old give-ups age out", later["lock_giveups_24h"] == 0)

# A write that outlasts the (shrunken) retry budget gives up; the panel shows it.
store.create_task("task-test-1", "repo-test", "brief", "/tmp/wt")
store.BUSY_MS, store.RETRY_TRIES, store.RETRY_BUDGET_S = 100, 2, 0.3
store.RETRY_BASE_S = store.RETRY_MAX_S = 0.05
before = client.get("/api/health").json()["lock_giveups_24h"]
holder = sqlite3.connect(store.db_path(), timeout=0)
holder.execute("BEGIN IMMEDIATE")
try:
    store.set_state("task-test-1", "working", "x")
    raised = False
except sqlite3.OperationalError:
    raised = True
holder.rollback()
holder.close()
d = client.get("/api/health").json()
check("write past the budget raises", raised)
check("give-up counted on /api/health", d["lock_giveups_24h"] == before + 1 and d["warn"])

html = client.get("/").text
check("panel markup present", "Orchestrator health" in html and 'id=shealth' in html
      and "renderHealth" in html)

print("all ok" if not fails else f"{fails} failed")
sys.exit(1 if fails else 0)
