"""agy queue 6/8: refresh a stale base (or re-plan) when a blocked task unblocks.

    cd coxd && python test_agy_refresh.py
(real local git + bare origin; lane.plan mocked; invented data only; agy never run.)
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-refresh-")
os.environ["COXD_WORKTREES"] = tempfile.mkdtemp(prefix="coxd-refresh-wt-")
os.environ.pop("COXD_WORKER_USER", None)  # sandbox.wrap is a no-op off the NAS
tempfile.tempdir = tempfile.mkdtemp(prefix="coxd-refresh-tmp-")

import agy_handoff  # noqa: E402
import ci_triage  # noqa: E402
import gate  # noqa: E402
import lane  # noqa: E402
import loop  # noqa: E402
import notify  # noqa: E402
import registry  # noqa: E402
import store  # noqa: E402

fails = 0


def check(name, cond):
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}


def git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True,
                          env=ENV).stdout.strip()


root = Path(tempfile.mkdtemp(prefix="coxd-refresh-git-"))
origin, repo, human = root / "origin.git", root / "widgets", root / "human"
git(root, "init", "--bare", "-b", "main", str(origin))
git(root, "init", "-b", "main", str(repo))
(repo / "a.py").write_text("x = 1\n")
(repo / "c.py").write_text("z = 1\n")
git(repo, "add", ".")
git(repo, "commit", "-m", "init")
git(repo, "remote", "add", "origin", str(origin))
git(repo, "push", "origin", "main")
git(root, "clone", str(origin), str(human))
registry.save("widgets", {})
notify.notify_async = lambda *a, **k: None

# no agy invocation of any kind: fail loudly if a subprocess names it
_real_run = subprocess.run
agy_calls: list = []


def spy_run(args, *a, **kw):
    if "agy" in (args if isinstance(args, str) else " ".join(map(str, args))).split():
        agy_calls.append(args)
    return _real_run(args, *a, **kw)


subprocess.run = spy_run


def main_commit(fname, text):
    """Advance origin/main from the 'human' clone with an unrelated commit."""
    git(human, "fetch", "-q", "origin")
    git(human, "checkout", "-q", "-B", "m", "origin/main")
    (human / fname).write_text(text)
    git(human, "add", ".")
    git(human, "commit", "-m", f"change {fname}")
    git(human, "push", "-q", "origin", "m:refs/heads/main")
    return git(human, "rev-parse", "HEAD")


n = [0]
PLAN = "## Files\n- a.py\n"


def new_task(files=("a.py",), plan=PLAN):
    """An agy task parked at waiting_agy with its branch cut from current origin/main."""
    n[0] += 1
    tid = f"task-test-{n[0]}"
    git(repo, "fetch", "-q", "origin")
    base = git(repo, "rev-parse", "origin/main")
    git(repo, "push", "-q", "origin", f"{base}:refs/heads/coxd-agy/{tid}")
    wt = Path(os.environ["COXD_WORKTREES"]) / tid
    git(repo, "worktree", "add", "-q", "-b", f"coxd/{tid}", str(wt), base)
    store.create_task(tid, "widgets", "Add thing", str(wt), repo_path=str(repo),
                      intent="Add thing", lane="agy-handoff")
    store.set_plan(tid, plan, base)
    store.append_event(tid, "plan", {"plan_md": plan, "base_sha": base, "round": 1,
                                     "files": list(files)})
    store.set_state(tid, "waiting_agy", f"run agy-next {tid}")
    return tid


def remote_branch(tid):
    return git(repo, "ls-remote", "origin", f"refs/heads/coxd-agy/{tid}").split()[0]


def kinds(tid):
    return [e["kind"] for e in store.events(tid)]


# ---- untouched branch moves to main; plan_md kept -------------------------------------
t1 = new_task()
old1 = store.get_task(t1)["base_sha"]
new_main = main_commit("b.py", "y = 1\n")  # unrelated to the planned a.py
check("refreshed", agy_handoff.refresh_unblocked(store.get_task(t1)) == "refreshed")
check("remote branch == main", remote_branch(t1) == new_main)
tk = store.get_task(t1)
check("base_sha updated", tk["base_sha"] == new_main != old1)
check("plan_md kept", tk["plan_md"] == PLAN)
check("still waiting_agy", tk["state"] == "waiting_agy")
ev = [e for e in store.events(t1) if e["kind"] == "base-refreshed"]
check("base-refreshed emitted", len(ev) == 1 and ev[0]["data"]["old"] == old1
      and ev[0]["data"]["new"] == new_main)
check("second call is a no-op (up to date)",
      agy_handoff.refresh_unblocked(store.get_task(t1)) == "skipped"
      and kinds(t1).count("base-refreshed") == 1)

# ---- human commits: left alone ---------------------------------------------------------
t2 = new_task()
git(human, "fetch", "-q", "origin")
git(human, "checkout", "-q", "-B", "w", f"origin/coxd-agy/{t2}")
(human / "h.py").write_text("h = 1\n")
git(human, "add", ".")
git(human, "commit", "-q", "-m", "human work")
git(human, "push", "-q", "origin", f"w:refs/heads/coxd-agy/{t2}")
human_head = git(human, "rev-parse", "HEAD")
base2 = store.get_task(t2)["base_sha"]
main_commit("d.py", "d = 1\n")
check("human commits skipped", agy_handoff.refresh_unblocked(store.get_task(t2)) == "skipped")
check("branch untouched", remote_branch(t2) == human_head)
check("base_sha untouched", store.get_task(t2)["base_sha"] == base2)
check("no refresh event", "base-refreshed" not in kinds(t2) and "agy-replan" not in kinds(t2))

# ---- planned file changed on main: re-plan --------------------------------------------
t3 = new_task()
base3 = store.get_task(t3)["base_sha"]
main_commit("a.py", "x = 2\n")
check("replan", agy_handoff.refresh_unblocked(store.get_task(t3)) == "replan")
tk = store.get_task(t3)
check("queued with agy-replan", tk["state"] == "queued" and tk["reason"] == "agy-replan")
check("agy-replan event", "agy-replan" in kinds(t3))
check("branch not refreshed", remote_branch(t3) == base3 and "base-refreshed" not in kinds(t3))
check("replan pending marker", agy_handoff.replan_pending(t3))

# ---- re-plan run: new plan round, force-pushed branch, waiting_agy --------------------
plan_calls: list = []


async def fake_plan(brief, model, emit, effort="medium", *, worktree):
    plan_calls.append(Path(worktree))
    return lane.PlanOutcome("planned", "## Files\n- a.py\n- new.py\n", 0.01,
                            files=["a.py", "new.py"])


lane.plan = fake_plan
store.set_state(t3, "working")  # the supervisor claims the task, clearing the reason
res = asyncio.run(loop.run_task(t3))
tk = store.get_task(t3)
git(repo, "fetch", "-q", "origin")
main_now = git(repo, "rev-parse", "origin/main")
check("replan run -> waiting_agy", res == "waiting_agy" and tk["state"] == "waiting_agy")
check("planner ran once", len(plan_calls) == 1)
plans = [e for e in store.events(t3) if e["kind"] == "plan"]
check("plan round 2", len(plans) == 2 and plans[-1]["data"]["round"] == 2)
check("branch force-pushed to main", remote_branch(t3) == main_now)
check("base_sha is main", tk["base_sha"] == main_now)
check("no longer pending", not agy_handoff.replan_pending(t3))

# ---- push failure leaves everything unchanged ------------------------------------------
t4 = new_task()
base4 = store.get_task(t4)["base_sha"]
main_commit("e.py", "e = 1\n")
hook = origin / "hooks" / "pre-receive"
hook.write_text("#!/bin/sh\nexit 1\n")  # the remote rejects every push
hook.chmod(0o755)
check("push failure -> error", agy_handoff.refresh_unblocked(store.get_task(t4)) == "error")
check("base_sha unchanged on failure", store.get_task(t4)["base_sha"] == base4)
check("agy-error emitted", "agy-error" in kinds(t4) and "base-refreshed" not in kinds(t4))
hook.unlink()

# ---- notify_queue: only newly unblocked tasks are refreshed ----------------------------
t5 = new_task()
t6 = new_task()
main_commit("f.py", "f = 1\n")
state = agy_handoff._load_notify_state()
state["blocked"] = {t5: ["#99"]}  # t5 was blocked last pass; t6 was not
agy_handoff._save_notify_state(state)
agy_handoff.queue_inputs = lambda: (
    store.list_tasks(),
    {t["id"]: store.events(t["id"]) for t in store.list_tasks() if t.get("lane")},
    {}, {})
old6 = store.get_task(t6)["base_sha"]
agy_handoff.notify_queue(now=1000.0)
check("unblocked task refreshed by notify_queue", "base-refreshed" in kinds(t5))
check("never-blocked task untouched", store.get_task(t6)["base_sha"] == old6)

# ---- coxd-ready (non-agy) tasks are untouched ------------------------------------------
store.create_task("ready-1", "widgets", "b", "/wt", repo_path=str(repo))
store.set_state("ready-1", "waiting_agy")
store.set_plan("ready-1", "p", "0" * 40)
check("non-agy lane skipped", agy_handoff.refresh_unblocked(store.get_task("ready-1")) == "skipped")

# ---- agy_active helper checks ----------------------------------------------------------
check("agy_active true within window",
      agy_handoff.agy_active([{"kind": "plan", "ts": 100.0},
                              {"kind": "agy-status", "ts": 500.0}], now=1000.0))
check("agy_active false outside window",
      not agy_handoff.agy_active([{"kind": "plan", "ts": 100.0},
                                  {"kind": "agy-status", "ts": 500.0}],
                                 now=500.0 + agy_handoff.AGY_ACTIVE_WINDOW_S))
check("agy_active ignores prior round status",
      not agy_handoff.agy_active([{"kind": "agy-status", "ts": 90.0},
                                  {"kind": "plan", "ts": 100.0}], now=120.0))

# ---- postponed replan while agy is active ----------------------------------------------
t7 = new_task()
store.append_event(t7, "agy-status", {"step": 1, "action": "editing a.py"})
main_7 = main_commit("a.py", "x = 20\n")
check("postponed while agy active",
      agy_handoff.refresh_unblocked(store.get_task(t7)) == "skipped")
tk7 = store.get_task(t7)
check("stays waiting_agy", tk7["state"] == "waiting_agy")
check("no agy-replan while active", "agy-replan" not in kinds(t7))
skipped_7 = [e for e in store.events(t7) if e["kind"] == "agy-replan-skipped"]
check("one agy-replan-skipped with reason agy-active",
      len(skipped_7) == 1
      and skipped_7[0]["data"].get("reason") == "agy-active"
      and skipped_7[0]["data"].get("to") == main_7)
check("repeat call while active stays skipped",
      agy_handoff.refresh_unblocked(store.get_task(t7)) == "skipped")
check("agy-replan-skipped deduped", kinds(t7).count("agy-replan-skipped") == 1)

# Backdate plan + agy-status so status stays in round but is older than AGY_ACTIVE_WINDOW_S.
stale_ts = time.time() - agy_handoff.AGY_ACTIVE_WINDOW_S - 60.0
with store._conn() as conn:
    conn.execute("UPDATE events SET ts=? WHERE task_id=? AND kind='plan'", (stale_ts - 10.0, t7))
    conn.execute("UPDATE events SET ts=? WHERE task_id=? AND kind='agy-status'", (stale_ts, t7))
check("skipped replan is pending", agy_handoff.replan_skipped_pending(t7))
state = agy_handoff._load_notify_state()
state["blocked"] = {}  # t7 is NOT newly unblocked: the postponed replan must still be retried
agy_handoff._save_notify_state(state)
agy_handoff.notify_queue(now=2000.0)
check("stale status resumes replan via queue pass", "agy-replan" in kinds(t7))
check("replan no longer pending", not agy_handoff.replan_skipped_pending(t7))
tk7_after = store.get_task(t7)
check("queued with agy-replan after stale",
      tk7_after["state"] == "queued" and tk7_after["reason"] == "agy-replan")

# ---- salvage: agy pushed after replan was queued (no clobber, no planner spend) --------
ci_triage.repo_slug = lambda p: None
registry.get_or_scout = lambda r, w: {}
gate.run_gate = lambda wt, entry, path="full": {"passed": True, "steps": {"test": "ok"}}


async def fake_review(diff, model, emit, effort="medium", *, worktree):
    return lane.ReviewOutcome("reviewed", "approve", [], 0.02)


lane.review = fake_review

t8 = new_task()
main_8 = main_commit("a.py", "x = 30\n")
check("salvage task queued for replan",
      agy_handoff.refresh_unblocked(store.get_task(t8)) == "replan")
git(human, "fetch", "-q", "origin")
git(human, "checkout", "-q", "-B", "w", f"origin/coxd-agy/{t8}")
(human / "c.py").write_text("z = 2\n")
git(human, "add", ".")
git(human, "commit", "-q", "-m", "human work before replan")
git(human, "push", "-q", "origin", f"w:refs/heads/coxd-agy/{t8}")
agy_sha8 = git(human, "rev-parse", "HEAD")

salvage_plan_calls: list = []


async def fake_plan_no_push(brief, model, emit, effort="medium", *, worktree):
    salvage_plan_calls.append(Path(worktree))
    return lane.PlanOutcome("planned", "## Files\n- a.py\n", 0.01, files=["a.py"])


lane.plan = fake_plan_no_push
store.set_state(t8, "working")
res8 = asyncio.run(loop.run_task(t8))
tk8 = store.get_task(t8)
git(repo, "fetch", "-q", "origin")
remote_8 = remote_branch(t8)
check("salvage reaches pr_ready", res8 == "pr_ready" and tk8["state"] == "pr_ready")
check("not needs_human agy-push-error",
      not (tk8["state"] == "needs_human" and tk8.get("reason") == "agy-push-error"))
check("no agy-push-error event",
      not any(e["kind"] == "agy-error" and (e.get("data") or {}).get("stage") == "push"
              for e in store.events(t8)))
salv_8 = [e for e in store.events(t8) if e["kind"] == "agy-salvaged"]
check("agy-salvaged event recorded",
      len(salv_8) == 1
      and salv_8[0]["data"].get("remote") == agy_sha8
      and salv_8[0]["data"].get("main") == main_8
      and salv_8[0]["data"].get("branch") == f"coxd-agy/{t8}")
check("remote contains agy commit (fast-forward)",
      subprocess.run(["git", "merge-base", "--is-ancestor", agy_sha8, remote_8],
                     cwd=repo).returncode == 0)
check("remote contains main commit",
      subprocess.run(["git", "merge-base", "--is-ancestor", main_8, remote_8],
                     cwd=repo).returncode == 0)
check("remote not reset to main", remote_8 != main_8)
check("planner skipped before reset (zero planner spend)", salvage_plan_calls == [])
check("replan_pending cleared by agy-salvaged", not agy_handoff.replan_pending(t8))

# ---- salvage mid-plan race: agy pushes while planner is running ------------------------
t9 = new_task()
main_9 = main_commit("a.py", "x = 40\n")
check("race task queued for replan",
      agy_handoff.refresh_unblocked(store.get_task(t9)) == "replan")
race_agy_sha: list[str] = []


async def fake_plan_race(brief, model, emit, effort="medium", *, worktree):
    git(human, "fetch", "-q", "origin")
    git(human, "checkout", "-q", "-B", "w", f"origin/coxd-agy/{t9}")
    (human / "c.py").write_text("z = 3\n")
    git(human, "add", ".")
    git(human, "commit", "-q", "-m", "human pushed during plan")
    git(human, "push", "-q", "origin", f"w:refs/heads/coxd-agy/{t9}")
    race_agy_sha.append(git(human, "rev-parse", "HEAD"))
    return lane.PlanOutcome("planned", "## Files\n- a.py\n", 0.01, files=["a.py"])


lane.plan = fake_plan_race
store.set_state(t9, "working")
res9 = asyncio.run(loop.run_task(t9))
tk9 = store.get_task(t9)
git(repo, "fetch", "-q", "origin")
remote_9 = remote_branch(t9)
check("mid-plan race salvaged to pr_ready", res9 == "pr_ready" and tk9["state"] == "pr_ready")
check("mid-plan race emitted agy-salvaged", "agy-salvaged" in kinds(t9))
check("mid-plan race fast-forwarded agy commit",
      len(race_agy_sha) == 1
      and subprocess.run(["git", "merge-base", "--is-ancestor", race_agy_sha[0], remote_9],
                         cwd=repo).returncode == 0)
check("mid-plan race contains main commit",
      subprocess.run(["git", "merge-base", "--is-ancestor", main_9, remote_9],
                         cwd=repo).returncode == 0)

# ---- salvage conflict: agy and main edit the same line ---------------------------------
t10 = new_task()
main_commit("a.py", "x = 99\n")
check("conflict task queued for replan",
      agy_handoff.refresh_unblocked(store.get_task(t10)) == "replan")
git(human, "fetch", "-q", "origin")
git(human, "checkout", "-q", "-B", "w", f"origin/coxd-agy/{t10}")
(human / "a.py").write_text("x = 42\n")
git(human, "add", ".")
git(human, "commit", "-q", "-m", "human conflicting edit")
git(human, "push", "-q", "origin", f"w:refs/heads/coxd-agy/{t10}")
agy_sha10 = git(human, "rev-parse", "HEAD")

lane.plan = fake_plan_no_push
store.set_state(t10, "working")
res10 = asyncio.run(loop.run_task(t10))
tk10 = store.get_task(t10)
check("conflict -> needs_human agy-salvage-conflict",
      res10 == "needs_human"
      and tk10["state"] == "needs_human"
      and tk10["reason"] == "agy-salvage-conflict")
check("remote branch unchanged on conflict", remote_branch(t10) == agy_sha10)
check("merge aborted cleanly on conflict",
      subprocess.run(["git", "rev-parse", "-q", "--verify", "MERGE_HEAD"],
                     cwd=tk10["worktree"], capture_output=True).returncode != 0)

# ---- remote head = old base (ancestor of main), replan pending: planner runs ----------
import ship  # noqa: E402

spy_gate_calls: list = []
spy_review_calls: list = []
spy_ship_calls: list = []
orig_gate_fn = gate.run_gate
orig_review_fn = lane.review
orig_ship_fn = ship.ship


def spy_gate(wt, entry, path="full"):
    spy_gate_calls.append(wt)
    return orig_gate_fn(wt, entry, path)


async def spy_review(diff, model, emit, effort="medium", *, worktree):
    spy_review_calls.append(worktree)
    return await orig_review_fn(diff, model, emit, effort=effort, worktree=worktree)


def spy_ship(task_id):
    spy_ship_calls.append(task_id)
    return orig_ship_fn(task_id)


gate.run_gate = spy_gate
lane.review = spy_review
ship.ship = spy_ship

t11 = new_task()
old_base11 = store.get_task(t11)["base_sha"]
main_11 = main_commit("a.py", "x = 50\n")
check("old-base replan queued",
      agy_handoff.refresh_unblocked(store.get_task(t11)) == "replan")
old_base_plan_calls: list = []


async def fake_plan_replan(brief, model, emit, effort="medium", *, worktree):
    old_base_plan_calls.append(Path(worktree))
    return lane.PlanOutcome("planned", "## Files\n- a.py\n", 0.01, files=["a.py"])


lane.plan = fake_plan_replan
spy_gate_calls.clear()
spy_review_calls.clear()
spy_ship_calls.clear()
store.set_state(t11, "working")
res11 = asyncio.run(loop.run_task(t11))
tk11 = store.get_task(t11)
check("old-base replan -> waiting_agy",
      res11 == "waiting_agy" and tk11["state"] == "waiting_agy")
check("old-base replan ran planner", len(old_base_plan_calls) == 1)
check("old-base replan re-pointed branch at main", remote_branch(t11) == main_11)
check("old-base replan updated base_sha", tk11["base_sha"] == main_11 != old_base11)
check("old-base replan: no gate/review/ship",
      spy_gate_calls == [] and spy_review_calls == [] and spy_ship_calls == [])

# ---- real failure shape: remote head is ancestor of main, base_sha differs ------------
t12 = new_task()
old_base12 = store.get_task(t12)["base_sha"]
mid_main12 = main_commit("b.py", "y = 12\n")
git(human, "fetch", "-q", "origin")
git(human, "push", "-q", "origin", f"{mid_main12}:refs/heads/coxd-agy/{t12}")
main_12 = main_commit("a.py", "x = 60\n")  # mid_main12 is now a strict ancestor of main_12
store.cas_state(t12, "waiting_agy", "queued", agy_handoff.AGY_REPLAN)
store.append_event(
    t12, agy_handoff.AGY_REPLAN, {"from": old_base12, "to": main_12, "files": ["a.py"]},
)

old_base_plan_calls.clear()
spy_gate_calls.clear()
spy_review_calls.clear()
spy_ship_calls.clear()
store.set_state(t12, "working")
res12 = asyncio.run(loop.run_task(t12))
tk12 = store.get_task(t12)
check("ancestor remote with stale base_sha -> waiting_agy",
      res12 == "waiting_agy" and tk12["state"] == "waiting_agy")
check("ancestor remote with stale base_sha: planner ran", len(old_base_plan_calls) == 1)
check("ancestor remote with stale base_sha: branch re-pointed at main",
      remote_branch(t12) == main_12)
check("ancestor remote with stale base_sha: base_sha updated", tk12["base_sha"] == main_12)
check("ancestor remote with stale base_sha: no agy-salvaged",
      "agy-salvaged" not in kinds(t12))
check("ancestor remote with stale base_sha: no gate/review/ship",
      spy_gate_calls == [] and spy_review_calls == [] and spy_ship_calls == [])

gate.run_gate = orig_gate_fn
lane.review = orig_review_fn
ship.ship = orig_ship_fn

check("agy never invoked", agy_calls == [])
print("FAILED" if fails else "all passed")
sys.exit(1 if fails else 0)
