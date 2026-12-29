"""'Run only this one' — start one marked task while the factory is OFF.

Standalone (coxd has no pytest harness). Throwaway home:
    cd coxd && COXD_HOME=$(mktemp -d) ../.venv/bin/python test_run_only.py
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-runonly-")

import board  # noqa: E402
import factory  # noqa: E402
import quota  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


c = TestClient(board.app, base_url="http://localhost:8791")
started: list[str] = []


async def fake_run_one(tid, *_a, **_k):
    started.append(tid)


supervisor._run_one = fake_run_one


def tick(cap: int = 2) -> None:
    async def go():
        await supervisor._runner_tick(cap, "w", "r", "medium")
        for t in list(supervisor._running.values()):
            if isinstance(t, asyncio.Task):
                await t
    asyncio.run(go())
    supervisor._running.clear()


def mk(tid: str, repo: str = "repo-test") -> None:
    store.create_task(tid, repo, "brief", "/wt")


def ro(tid: str) -> bool:
    return bool((store.get_task(tid) or {}).get("run_only"))


def reset() -> None:
    started.clear()
    supervisor._running.clear()
    with store._conn() as cx:
        cx.execute("DELETE FROM tasks")


# --- the gate -----------------------------------------------------------------------
factory.set_paused(True)
mk("ro-task-1", "repo-a")
mk("ro-task-2", "repo-b")
r = c.post("/api/task/ro-task-2/run-only")
check("endpoint marks a queued task", r.status_code == 200 and ro("ro-task-2"))
check("factory switch untouched", factory.is_paused())
tick()
check("OFF, two queued, one marked: only the marked one starts", started == ["ro-task-2"])
check("mark kept once started (state set by the claim)", ro("ro-task-2")
      and store.get_task("ro-task-2")["state"] in store.RUN_ONLY_KEEP)
check("unmarked task still queued", store.get_task("ro-task-1")["state"] == "queued")

# cap
reset()
mk("ro-task-1", "repo-a")
mk("ro-task-2", "repo-b")
store.set_run_only("ro-task-2")
class _Busy:
    def done(self) -> bool:
        return False


supervisor._running["ro-other"] = _Busy()  # type: ignore
tick(cap=1)
check("concurrency cap holds a marked task back", started == [])
supervisor._running.clear()

# per-repo limit
reset()
mk("ro-task-1", "repo-a")
mk("ro-task-2", "repo-a")
store.set_state("ro-task-1", "working")
store.set_run_only("ro-task-2")
supervisor._running["ro-task-1"] = _Busy()  # type: ignore
tick()
check("per-repo limit holds a marked task back", started == [])

# --- usage limit --------------------------------------------------------------------
reset()
mk("ro-task-1", "repo-a")
mk("ro-task-2", "repo-b")
store.set_run_only("ro-task-2")
store.set_state("ro-task-2", "waiting_quota", "usage limit (work)")
store.set_resume_at("ro-task-2", time.time() + 3600)
tick()
check("usage-limit wait still blocks", started == [] and ro("ro-task-2"))
store.set_resume_at("ro-task-2", time.time() - 5)
tick()
check("after the reset the marked task continues, factory still OFF",
      started == ["ro-task-2"] and factory.is_paused())
check("unmarked task did not start", store.get_task("ro-task-1")["state"] == "queued")

# --- lifecycle: the mark is cleared / kept ------------------------------------------
reset()
for st in sorted(store.RUN_ONLY_KEEP):
    mk("ro-keep")
    store.set_run_only("ro-keep")
    store.set_state("ro-keep", st)
    ok = ro("ro-keep")
    check(f"mark kept in {st}", ok)
    with store._conn() as cx:
        cx.execute("DELETE FROM tasks")
for st in ("needs_human", "needs_choice", "pr_ready", "landed", "failed", "on_hold",
           "waiting_agy"):
    mk("ro-clr")
    store.set_run_only("ro-clr")
    store.set_state("ro-clr", st)
    check(f"mark cleared at {st}", not ro("ro-clr"))
    with store._conn() as cx:
        cx.execute("DELETE FROM tasks")
mk("ro-cas")
store.set_run_only("ro-cas")
store.cas_state("ro-cas", "queued", "needs_human", "x")
check("cas_state to needs_human clears", not ro("ro-cas"))
mk("ro-hold")
store.set_run_only("ro-hold")
check("hold_task clears", store.hold_task("ro-hold", ("queued",)) is not None and not ro("ro-hold"))
mk("ro-arch")
store.set_run_only("ro-arch")
store.archive_task("ro-arch")
check("archive clears", not ro("ro-arch"))
mk("ro-stop")
store.set_run_only("ro-stop")
check("Stop (queued) clears", c.post("/api/task/ro-stop/stop").status_code == 200 and not ro("ro-stop"))
mk("ro-hold2")
store.set_run_only("ro-hold2")
check("Hold endpoint clears", c.post("/api/task/ro-hold2/hold").status_code == 200
      and not ro("ro-hold2"))
mk("ro-run")
store.set_run_only("ro-run")
store.set_state("ro-run", "working")
supervisor._stopped_by_human.add("ro-run")
supervisor._hold_requests.add("ro-run")
supervisor._finish_hold("ro-run")
check("Hold of a running task clears", store.get_task("ro-run")["state"] == "on_hold"
      and not ro("ro-run"))
mk("ro-run2")
store.set_run_only("ro-run2")
store.set_state("ro-run2", "working")
supervisor._stopped_by_human.add("ro-run2")
supervisor._shutting_down = False
try:
    raise asyncio.CancelledError
except asyncio.CancelledError:
    supervisor._record_cancel("ro-run2")
check("Stop of a running task clears", store.get_task("ro-run2")["state"] == "needs_human"
      and not ro("ro-run2"))

# --- restart: the mark is on disk ---------------------------------------------------
reset()
mk("ro-task-1", "repo-a")
mk("ro-task-2", "repo-b")
store.set_run_only("ro-task-2")
store._SCHEMA_READY.clear()
check("mark survives a reopened db", ro("ro-task-2") and not ro("ro-task-1"))
tick()
check("and is honoured after the restart", started == ["ro-task-2"])
# an old db without the column gets it back (self-healing migration)
with store._conn() as cx:
    cx.execute("ALTER TABLE tasks DROP COLUMN run_only")
store._SCHEMA_READY.clear()
with store._conn() as cx:
    cols = {r[1] for r in cx.execute("PRAGMA table_info(tasks)")}
check("migration adds the column", "run_only" in cols and not ro("ro-task-2"))

# --- endpoint ------------------------------------------------------------------------
reset()
mk("ro-q")
mk("ro-h")
store.set_state("ro-h", "working")
store.hold_task("ro-h", ("working",))
mk("ro-w")
store.set_state("ro-w", "working")
mk("ro-nh")
store.set_state("ro-nh", "needs_human", "x")
store.hold_task("ro-nh", ("needs_human",))
check("404 unknown", c.post("/api/task/nope/run-only").status_code == 404)
check("400 working", c.post("/api/task/ro-w/run-only").status_code == 400)
check("400 held out of needs_human", c.post("/api/task/ro-nh/run-only").status_code == 400
      and not ro("ro-nh"))
r = c.post("/api/task/ro-h/run-only")
check("on_hold: 200, continued and marked", r.status_code == 200
      and store.get_task("ro-h")["state"] == "queued" and ro("ro-h"))
check("queued: 200", c.post("/api/task/ro-q/run-only").status_code == 200 and ro("ro-q"))
p = board._tasks_payload()
byid = {t["id"]: t for t in p["tasks"]}
check("payload: task run_only + factory count",
      byid["ro-q"]["run_only"] is True and byid["ro-w"]["run_only"] is False
      and p["factory"]["run_only_count"] == 2
      and board._factory_payload()["run_only_count"] == 2)

# --- factory ON ------------------------------------------------------------------------
factory.set_paused(False)
check("409 while the factory is ON", c.post("/api/task/ro-q/run-only").status_code == 409)
store.clear_run_only("ro-q")
mk("ro-on-1", "repo-a")
mk("ro-on-2", "repo-a")
store.set_run_only("ro-on-2")
marked = [t["id"] for t in supervisor.fair_order(store.queued_tasks())]
store.clear_run_only("ro-on-2")
plain = [t["id"] for t in supervisor.fair_order(store.queued_tasks())]
check("ON: ordering unchanged by marks", marked == plain and "ro-on-1" in plain)
factory.set_paused(True)

# --- page ------------------------------------------------------------------------------
html = c.get("/").text
check("page: button, text, banner count", 'class="pbtn runonly"' in html
      and "Running while the factory is off" in html and "foffro" in html
      and "max-width:100%" in html)

print("OK" if not fails else f"{fails} FAILED")
raise SystemExit(1 if fails else 0)
