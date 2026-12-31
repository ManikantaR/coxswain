"""Usage limit → park at waiting_quota → resume the same session when the window resets.

Standalone (coxd has no pytest harness). Throwaway home:
    cd coxd && COXD_HOME=$(mktemp -d) ../.venv/bin/python test_quota.py
"""
from __future__ import annotations

import asyncio
import math
import os
import sys
import tempfile
import time
from pathlib import Path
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

# --- Usage limits snapshot (note_windows / note_agy_limits / usage_limits) --------
_prev_home = os.environ["COXD_HOME"]
with tempfile.TemporaryDirectory(prefix="coxd-limits-") as _ld:
    os.environ["COXD_HOME"] = _ld
    _lpath = Path(_ld) / "usage-limits.json"
    _t0 = 1_800_000_000.0

    # No file -> None
    check("usage_limits missing file -> None", quota.usage_limits(_t0) is None)

    # Broken file -> None
    _lpath.write_text("not json", encoding="utf-8")
    check("usage_limits broken json -> None", quota.usage_limits(_t0) is None)
    _lpath.unlink()

    # Bad inputs before any valid write: change nothing, do not raise, leave no file
    for _label, _bad_info in (
        ("no raw attr", NS()),
        ("raw not dict", NS(raw="nope")),
        ("missing unifiedWindows", NS(raw={"other": 1})),
        ("unifiedWindows not dict", NS(raw={"unifiedWindows": []})),
        ("partial window missing resetsAt",
         NS(raw={"unifiedWindows": {"five_hour": {"utilization": 0.2}}})),
        ("string utilization",
         NS(raw={"unifiedWindows": {"five_hour": {"utilization": "0.2", "resetsAt": _t0 + 600}}})),
        ("bool utilization",
         NS(raw={"unifiedWindows": {"five_hour": {"utilization": True, "resetsAt": _t0 + 600}}})),
        ("bool resetsAt",
         NS(raw={"unifiedWindows": {"five_hour": {"utilization": 0.2, "resetsAt": True}}})),
        ("NaN utilization",
         NS(raw={"unifiedWindows": {"five_hour": {
             "utilization": math.nan, "resetsAt": _t0 + 600}}})),
        ("negative utilization",
         NS(raw={"unifiedWindows": {"five_hour": {"utilization": -0.1, "resetsAt": _t0 + 600}}})),
        ("negative resetsAt",
         NS(raw={"unifiedWindows": {"five_hour": {"utilization": 0.2, "resetsAt": -5}}})),
    ):
        quota.note_windows(_bad_info, now=_t0)
        check(f"note_windows ignores {_label}", not _lpath.exists())

    # Good data for both windows is kept with seen time, and leaves no temp file behind
    _good_info = NS(raw={"unifiedWindows": {
        "five_hour": {"utilization": 0.18, "resetsAt": _t0 + 3600},
        "seven_day": {"utilization": 0.42, "resetsAt": _t0 + 86400},
    }})
    quota.note_windows(_good_info, now=_t0)
    check("write leaves no temp file behind", list(Path(_ld).iterdir()) == [_lpath])
    _ul = quota.usage_limits(_t0 + 10)
    check("good data both windows kept with seen",
          _ul is not None
          and _ul["claude"]["five_hour"] == {
              "used_pct": 18.0, "resets_at": _t0 + 3600, "seen": _t0}
          and _ul["claude"]["seven_day"] == {
              "used_pct": 42.0, "resets_at": _t0 + 86400, "seen": _t0})

    # Bad inputs after valid write do not alter stored file
    _before_bytes = _lpath.read_bytes()
    quota.note_windows(NS(raw={"unifiedWindows": {
        "five_hour": {"utilization": "bad", "resetsAt": _t0 + 9000},
        "seven_day": {"utilization": math.nan, "resetsAt": _t0 + 9000},
    }}), now=_t0 + 50)
    check("bad note_windows leaves existing file unchanged", _lpath.read_bytes() == _before_bytes)

    # One valid window + one bad window: only the valid one updates
    quota.note_windows(NS(raw={"unifiedWindows": {
        "five_hour": {"utilization": 0.55, "resetsAt": _t0 + 7200},
        "seven_day": {"utilization": -0.5, "resetsAt": _t0 + 90000},
    }}), now=_t0 + 60)
    _ul2 = quota.usage_limits(_t0 + 60)
    check("partial valid updates only five_hour and keeps seven_day",
          _ul2 is not None
          and _ul2["claude"]["five_hour"] == {
              "used_pct": 55.0, "resets_at": _t0 + 7200, "seen": _t0 + 60}
          and _ul2["claude"]["seven_day"] == {
              "used_pct": 42.0, "resets_at": _t0 + 86400, "seen": _t0})

    # Passed resets_at gives used_pct=None
    _ul_past = quota.usage_limits(_t0 + 7200)
    check("passed resets_at gives used_pct=None",
          _ul_past is not None
          and _ul_past["claude"]["five_hour"]["used_pct"] is None
          and _ul_past["claude"]["seven_day"]["used_pct"] == 42.0)

    # Later note_windows replaces earlier values (and slack > 1 clamps to 100)
    quota.note_windows(NS(raw={"unifiedWindows": {
        "five_hour": {"utilization": 1.02, "resetsAt": _t0 + 18000},
        "seven_day": {"utilization": 0.71, "resetsAt": _t0 + 172800},
    }}), now=_t0 + 120)
    _ul3 = quota.usage_limits(_t0 + 120)
    check("later note_windows replaces earlier values and clamps slack",
          _ul3 is not None
          and _ul3["claude"]["five_hour"] == {
              "used_pct": 100.0, "resets_at": _t0 + 18000, "seen": _t0 + 120}
          and _ul3["claude"]["seven_day"] == {
              "used_pct": 71.0, "resets_at": _t0 + 172800, "seen": _t0 + 120})

    # agy writer keeps claude intact and allows null resets_at
    quota.note_agy_limits({
        "five_hour": {"left_pct": 80.0, "resets_at": None},
        "weekly": {"left_pct": 35.0, "resets_at": _t0 + 100000},
    }, now=_t0 + 150)
    _ul4 = quota.usage_limits(_t0 + 150)
    check("note_agy_limits keeps claude and stores agy with null resets_at",
          _ul4 is not None
          and _ul4["claude"]["five_hour"]["used_pct"] == 100.0
          and _ul4["agy"]["five_hour"] == {
              "used_pct": 20.0, "resets_at": None, "seen": _t0 + 150}
          and _ul4["agy"]["weekly"] == {
              "used_pct": 65.0, "resets_at": _t0 + 100000, "seen": _t0 + 150})
    check("no temp files left after agy write", list(Path(_ld).iterdir()) == [_lpath])
os.environ["COXD_HOME"] = _prev_home

print("OK" if not fails else f"{fails} FAILED")
raise SystemExit(1 if fails else 0)
