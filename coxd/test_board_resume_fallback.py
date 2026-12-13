"""Board /resume no-session fallback -> fresh run with lead note in brief.

Standalone (coxd has no pytest harness). Throwaway home:
    cd coxd && COXD_HOME=$(mktemp -d) ../.venv/bin/python test_board_resume_fallback.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-resume-fb-")
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)
# envscrub.scratch_home() lives under gettempdir(); isolate from a shared /tmp dir.
tempfile.tempdir = tempfile.mkdtemp(prefix="coxd-tmp-")

import board  # noqa: E402
import lane  # noqa: E402
import loop  # noqa: E402
import notify  # noqa: E402
import store  # noqa: E402
import worktree  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

c = TestClient(board.app, base_url="http://localhost:8791")
fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


def _resume_events(tid: str) -> list[dict]:
    return [e for e in store.events(tid) if e["kind"] == "resume-request"]


# 1. needs_human with no session falls back to a fresh run
store.create_task("task-resume-fb-1", "example-repo", "fix the widget", "/wt/fb-1",
                  repo_path="/repo/example")
store.set_state("task-resume-fb-1", "needs_human", "worker-error")
r = c.post("/api/task/task-resume-fb-1/resume",
           json={"note": "retry with the cache disabled"})
body = r.json()
t1 = store.get_task("task-resume-fb-1")
evs1 = _resume_events("task-resume-fb-1")
check("needs_human no-session returns 200 fresh",
      r.status_code == 200 and body == {"ok": True, "queued": True, "fresh": True})
check("needs_human no-session queued with reason=None",
      t1 is not None and t1["state"] == "queued" and t1["reason"] is None)
check("needs_human no-session records resume-request note",
      len(evs1) == 1 and evs1[0]["data"].get("note") == "retry with the cache disabled")

# 2. needs_human with a session keeps the existing with-session path
store.create_task("task-resume-fb-2", "example-repo", "fix the widget", "/wt/fb-2",
                  repo_path="/repo/example")
store.set_session("task-resume-fb-2", "sess-resume-fb-2")
store.set_state("task-resume-fb-2", "needs_human", "gate-red")
r = c.post("/api/task/task-resume-fb-2/resume", json={"note": "check the edge case"})
body = r.json()
t2 = store.get_task("task-resume-fb-2")
evs2 = _resume_events("task-resume-fb-2")
check("needs_human with-session returns 200 without fresh",
      r.status_code == 200 and body == {"ok": True, "queued": True} and "fresh" not in body)
check("needs_human with-session queued with HUMAN_RESUME",
      t2 is not None and t2["state"] == "queued" and t2["reason"] == board.HUMAN_RESUME)
check("needs_human with-session records resume-request note",
      len(evs2) == 1 and evs2[0]["data"].get("note") == "check the edge case")

# 3. pr_ready with no session also falls back to fresh
store.create_task("task-resume-fb-3", "example-repo", "update config", "/wt/fb-3",
                  repo_path="/repo/example")
store.set_state("task-resume-fb-3", "pr_ready")
r = c.post("/api/task/task-resume-fb-3/resume", json={"note": "adjust the default"})
body = r.json()
t3 = store.get_task("task-resume-fb-3")
evs3 = _resume_events("task-resume-fb-3")
check("pr_ready no-session returns 200 fresh",
      r.status_code == 200 and body == {"ok": True, "queued": True, "fresh": True})
check("pr_ready no-session queued with reason=None",
      t3 is not None and t3["state"] == "queued" and t3["reason"] is None)
check("pr_ready no-session records resume-request note",
      len(evs3) == 1 and evs3[0]["data"].get("note") == "adjust the default")

# 4. wrong state (queued or working) -> 400, no event, no state change
for tid, st in (("task-resume-fb-4", "queued"), ("task-resume-fb-5", "working")):
    store.create_task(tid, "example-repo", "b", f"/wt/{tid}", repo_path="/repo/example")
    store.set_state(tid, st, "busy")
    r = c.post(f"/api/task/{tid}/resume", json={"note": "please retry"})
    t_after = store.get_task(tid)
    check(f"wrong state {st} -> 400",
          r.status_code == 400 and "cannot resume from state" in r.json().get("error", ""))
    check(f"wrong state {st} -> no event or state change",
          _resume_events(tid) == [] and t_after is not None
          and t_after["state"] == st and t_after["reason"] == "busy")

# 5. empty or missing note -> 400 note is required
for label, payload in (("missing note", {}), ("blank note", {"note": "   "})):
    r = c.post("/api/task/task-resume-fb-4/resume", json=payload)
    check(f"{label} -> 400",
          r.status_code == 400 and r.json().get("error") == "note is required")

# 6. unknown task -> 404
r = c.post("/api/task/task-resume-fb-unknown/resume", json={"note": "hello"})
check("unknown task -> 404", r.status_code == 404)

# 7. brief propagation on fresh run vs plain fresh task
notify.notify_async = lambda *a, **k: None
worktree.provision = lambda wt: {"ok": True}
loop.registry.load = lambda repo: {}

captured: list[dict] = []


async def fake_worker(wt, prompt, model, emit, resume=None, effort="medium", **k):
    captured.append({"prompt": prompt, "resume": resume})
    return SimpleNamespace(cost=0.0, summary="done", session_id=None,
                           is_error=True, quota_reset_at=None)


lane.run_worker = fake_worker

# No-session task with resume-request (task-resume-fb-1): note reaches run_worker
asyncio.run(loop.run_task("task-resume-fb-1"))
p_resumed = captured[-1]["prompt"]
check("run_task appends resume note to brief when no session_id",
      "fix the widget" in p_resumed
      and "# Note from the lead" in p_resumed
      and "retry with the cache disabled" in p_resumed)

# Plain fresh task: brief is unchanged
store.create_task("task-resume-fb-fresh", "example-repo", "plain task brief", "/wt/fb-fresh",
                  repo_path="/repo/example")
asyncio.run(loop.run_task("task-resume-fb-fresh"))
p_plain = captured[-1]["prompt"]
check("plain fresh task brief is unchanged", p_plain == "plain task brief")

# Task with session_id: _with_resume_note leaves brief unchanged
check("with-session task brief unchanged by _with_resume_note",
      loop._with_resume_note("orig", t2, t2["id"]) == "orig")

# plan_first + data_guard_brief both receive the augmented brief
plan_prompts: list[str] = []


async def fake_plan(brief, model, emit, worktree=None, effort=None, **k):
    plan_prompts.append(brief)
    return SimpleNamespace(outcome="planned", plan_md="1. step one", cost=0.0,
                           quota_reset_at=None, files=["a.py"])


lane.plan = fake_plan
loop.registry.load = lambda repo: {
    "plan_first": True,
    "data_globs": ["fixtures/*.csv"],
    "fixture_dir": "fixtures",
}
store.create_task("task-resume-fb-plan", "example-repo", "plan task brief", "/wt/fb-plan",
                  repo_path="/repo/example")
store.set_state("task-resume-fb-plan", "needs_human", "worker-error")
c.post("/api/task/task-resume-fb-plan/resume", json={"note": "focus on module B"})
asyncio.run(loop.run_task("task-resume-fb-plan"))
p_worker_plan = captured[-1]["prompt"]
check("plan_first receives resume note in brief",
      bool(plan_prompts) and "focus on module B" in plan_prompts[-1])
check("worker brief keeps plan + data_guard + resume note",
      "plan task brief" in p_worker_plan
      and "focus on module B" in p_worker_plan
      and "1. step one" in p_worker_plan
      and "fixtures/*.csv" in p_worker_plan)

print("OK" if not fails else f"{fails} FAILED")
raise SystemExit(1 if fails else 0)
