"""Usage limit → park at waiting_quota → resume the same session when the window resets.

Standalone (coxd has no pytest harness). Throwaway home:
    cd coxd && COXD_HOME=$(mktemp -d) ../.venv/bin/python test_quota.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from types import SimpleNamespace as NS

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-quota-")

import quota  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402

fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


now = time.time()
# detection
check("rejected → resets_at", quota.rejected_reset_at(NS(status="rejected", resets_at=1793168400))
      == 1793168400.0)
check("allowed → None", quota.rejected_reset_at(NS(status="allowed", resets_at=1)) is None)
check("rejected without time → fallback",
      quota.rejected_reset_at(NS(status="rejected", resets_at=None)) > now + 1000)
check("429 result → fallback", quota.reset_from_result(NS(api_error_status=429, result="")) > now)
check("CLI text with epoch",
      quota.reset_from_result(NS(api_error_status=None, is_error=True,
                                 result="Claude AI usage limit reached|1793168400"))
      == 1793168400.0)
check("summary that MENTIONS a usage limit → None (not an error)",
      quota.reset_from_result(NS(api_error_status=None, is_error=False,
                                 result="Cards now show a usage limit badge; resumes 14:05"))
      is None)
check("error result saying usage limit, no epoch → fallback wait",
      (quota.reset_from_result(NS(api_error_status=None, is_error=True,
                                  result="Claude usage limit reached")) or 0) > now)
check("normal result → None", quota.reset_from_result(NS(api_error_status=None, result="ok"))
      is None)

# park / block / release
store.create_task("s1", "repo", "brief", "/wt")
store.set_session("s1", "sess-1")
store.create_task("n1", "repo", "brief", "/wt")
r = quota.park("s1", now + 600, "implement")
check("park → waiting_quota", store.get_task("s1")["state"] == "waiting_quota")
check("resume_at = reset + buffer", now + 600 + quota.RESUME_BUFFER_S <= r <= now + 600 + 151)
check("factory blocked while waiting", quota.blocked_until() == r)
check("not released early", quota.release_due("retry") == [])
quota.park("n1", now - 1000, "implement")  # already past its time
released = quota.release_due("retry")
check("past-due released", released == ["n1"])
check("no session → fresh retry reason", store.get_task("n1")["reason"] == "retry")
store.set_resume_at("s1", now - 1)
quota.release_due("retry")
t = store.get_task("s1")
check("with session → queued for quota resume",
      t["state"] == "queued" and t["reason"] == quota.QUOTA_RESUME and t["resume_at"] is None)
store.set_state("n1", "landed")

# runner: a task that hits the limit is parked, nothing else starts, then it resumes
store.set_state("s1", "landed")
store.create_task("q1", "repo", "brief", "/wt")
store.create_task("q2", "repo", "brief", "/wt")
calls: list[tuple] = []


async def fake_run_task(tid, *a, **k):
    calls.append(("run", tid))
    store.set_session(tid, "sess-" + tid)
    if tid == "q1":
        raise quota.QuotaWait(time.time() + 2, "implement")
    store.set_state(tid, "pr_ready")


async def fake_resume(tid, wm, rm, effort, after_quota=False):
    calls.append(("resume", tid, after_quota))
    store.set_state(tid, "pr_ready")


supervisor.loop.run_task = fake_run_task
supervisor._run_one_resume = fake_resume
quota.RESUME_BUFFER_S = 0
quota.random.uniform = lambda a, b: 0


async def run_until(pred, timeout: float) -> None:
    t = asyncio.create_task(supervisor._runner(1, "w", "r", "medium"))
    end = time.monotonic() + timeout
    while time.monotonic() < end and not pred():
        await asyncio.sleep(0.1)
    t.cancel()
    try:
        await t
    except asyncio.CancelledError:
        pass


asyncio.run(run_until(lambda: store.get_task("q1")["state"] == "waiting_quota", 30))
check("q1 parked", store.get_task("q1")["state"] == "waiting_quota")
check("q2 NOT started while blocked", ("run", "q2") not in calls)
asyncio.run(run_until(lambda: ("run", "q2") in calls, 30))
check("q1 resumed its session after reset", ("resume", "q1", True) in calls)
check("q2 ran after the block lifted", ("run", "q2") in calls)

# --- "Try now": release a parked task early (#234) --------------------------------
import board  # noqa: E402
import status  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402


def mk(tid, state="queued", session=None):
    store.create_task(tid, "owner/repo", "do it", "/tmp/wt-" + tid)
    if session:
        store.set_session(tid, session)
    if state != "queued":
        store.set_state(tid, state)


for old in store.waiting_quota_tasks():
    store.set_resume_at(old["id"], None)
    store.set_state(old["id"], "pr_ready")
mk("rel1", session="sess-1")
mk("rel2")
mk("rel3")
quota.park("rel1", time.time() + 86400, "work")
quota.park("rel2", time.time() + 86400, "work")
check("parked a day out blocks the factory", quota.blocked_until() is not None)
check("status shows the block", "Quota blocked until: 20" in status.render("owner/repo"))
check("release_now ignores a non-waiting task", quota.release_now("rel3") == [])
check("release_now(one) marks only that task", quota.release_now("rel1") == ["rel1"])
check("other task still blocks", quota.blocked_until() is not None)
check("release_now(None) marks all", sorted(quota.release_now()) == ["rel1", "rel2"])
check("block lifted at once", quota.blocked_until() is None)
check("state untouched until the supervisor pass",
      store.get_task("rel1")["state"] == "waiting_quota")
quota.release_due("auto-retry-on-restart")
check("session task resumes its session",
      store.get_task("rel1")["state"] == "queued"
      and store.get_task("rel1")["reason"] == quota.QUOTA_RESUME)
check("sessionless task is retried fresh",
      store.get_task("rel2")["reason"] == "auto-retry-on-restart")
# still exhausted: it re-parks with a fresh reset, never needs_human
quota.park("rel1", time.time() + 3600, "work")
t1 = store.get_task("rel1")
check("re-park after a failed try",
      t1["state"] == "waiting_quota" and t1["resume_at"] > time.time())
check("re-park is not needs_human", t1["state"] != "needs_human")

mk("rel4")
quota.park("rel4", time.time() + 86400, "work")
cl = TestClient(board.app, base_url="http://localhost:8791")
check("factory payload exposes quota_blocked_until",
      cl.get("/api/factory").json().get("quota_blocked_until") is not None)
check("endpoint: unknown task 404",
      cl.post("/api/task/nope-x/release-quota", json={}).status_code == 404)
check("endpoint: non-waiting task 400",
      cl.post("/api/task/rel3/release-quota", json={}).status_code == 400)
r = cl.post("/api/task/rel4/release-quota", json={})
check("endpoint: waiting task 200, releases only it",
      r.status_code == 200 and r.json()["released"] == ["rel4"])
check("endpoint: other parked task still waits",
      store.get_task("rel1")["resume_at"] > time.time())
r = cl.post("/api/task/rel1/release-quota", json={"all": True})
check("endpoint: all=true releases every parked task",
      r.status_code == 200 and sorted(r.json()["released"]) == ["rel1", "rel4"])
check("endpoint: block lifted", quota.blocked_until() is None)

print("OK" if not fails else f"{fails} FAILED")
raise SystemExit(1 if fails else 0)
