"""Don't re-plan / start waiting or queued cards whose work is done or covered.

    cd coxd && python test_supersede.py
(real local git + bare origin; invented data only; `gh` issue lookups mocked.)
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
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-sup-")
os.environ["COXD_WORKTREES"] = tempfile.mkdtemp(prefix="coxd-sup-wt-")
os.environ.pop("COXD_WORKER_USER", None)
tempfile.tempdir = tempfile.mkdtemp(prefix="coxd-sup-tmp-")

import agy_handoff  # noqa: E402
import board  # noqa: E402
import notify  # noqa: E402
import registry  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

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


root = Path(tempfile.mkdtemp(prefix="coxd-sup-git-"))
origin, repo, human = root / "origin.git", root / "widgets", root / "human"
git(root, "init", "--bare", "-b", "main", str(origin))
git(root, "init", "-b", "main", str(repo))
(repo / "a.py").write_text("x = 1\n")
git(repo, "add", ".")
git(repo, "commit", "-m", "init")
git(repo, "remote", "add", "origin", str(origin))
git(repo, "push", "origin", "main")
git(root, "clone", str(origin), str(human))
registry.save("widgets", {})
notify.notify_async = lambda *a, **k: None

STATES: dict = {}  # (slug, issue) -> "OPEN"/"CLOSED"/None
agy_handoff.issue_state = lambda slug, issue: STATES.get((slug, issue), "OPEN")


def main_commit(fname, text):
    git(human, "fetch", "-q", "origin")
    git(human, "checkout", "-q", "-B", "m", "origin/main")
    (human / fname).write_text(text)
    git(human, "add", ".")
    git(human, "commit", "-m", f"change {fname}")
    git(human, "push", "-q", "origin", "m:refs/heads/main")


def brief(issue, slug="acme/widgets"):
    return f"Add thing\n\nGitHub issue: https://github.com/{slug}/issues/{issue}\n"


n = [0]
PLAN = "## Files\n- a.py\n"


def new_waiting(issue, repo_name="widgets", slug="acme/widgets"):
    n[0] += 1
    tid = f"task-sup-{n[0]}"
    git(repo, "fetch", "-q", "origin")
    base = git(repo, "rev-parse", "origin/main")
    git(repo, "push", "-q", "origin", f"{base}:refs/heads/coxd-agy/{tid}")
    store.create_task(tid, repo_name, brief(issue, slug), "/wt/" + tid, repo_path=str(repo),
                      intent="Add thing", lane="agy-handoff")
    store.set_plan(tid, PLAN, base)
    store.append_event(tid, "plan", {"plan_md": PLAN, "base_sha": base, "round": 1,
                                     "files": ["a.py"]})
    store.set_state(tid, "waiting_agy", f"run agy-next {tid}")
    return tid


def other(issue, state, repo_name="widgets", slug="acme/widgets", archived=False):
    n[0] += 1
    tid = f"task-sup-{n[0]}"
    time.sleep(0.01)
    store.create_task(tid, repo_name, brief(issue, slug), "/wt/" + tid)
    store.set_state(tid, state)
    if archived:
        store.archive_task(tid)
    return tid


def kinds(tid):
    return [e["kind"] for e in store.events(tid)]


def bump():
    main_commit("a.py", f"x = {time.time()}\n")  # touches a planned file


# --- closed issue
t1 = new_waiting(501)
STATES[("acme/widgets", 501)] = "CLOSED"
bump()
check("closed issue -> superseded",
      agy_handoff.refresh_unblocked(store.get_task(t1)) == "superseded")
t = store.get_task(t1)
ev = [e for e in store.events(t1) if e["kind"] == "superseded"]
check("closed: failed/superseded + archived",
      t["state"] == "failed" and t["reason"] == "superseded" and t["archived_at"])
check("closed: event names reason", ev and ev[0]["data"]["reason"] == "issue-closed")
check("closed: no replan event", "agy-replan" not in kinds(t1))

# --- lookup failure keeps old behaviour (replan)
STATES[("acme/widgets", 502)] = None
t2 = new_waiting(502)
bump()
check("lookup failure -> still replanned",
      agy_handoff.refresh_unblocked(store.get_task(t2)) == "replan"
      and store.get_task(t2)["state"] == "queued")

# --- open issue, no newer task: replans
t3 = new_waiting(503)
bump()
check("open issue replans", agy_handoff.refresh_unblocked(store.get_task(t3)) == "replan")

# --- newer task on same issue
for i, st in ((510, "working"), (511, "landed")):
    old = new_waiting(i)
    newer = other(i, st)
    bump()
    check(f"newer {st} task -> superseded",
          agy_handoff.refresh_unblocked(store.get_task(old)) == "superseded")
    evs = [e for e in store.events(old) if e["kind"] == "superseded"]
    check(f"newer {st}: event names newer id",
          evs and evs[0]["data"] == {"reason": "newer-task", "by": newer}
          and "agy-replan" not in kinds(old))

# negative controls
for label, mk in (
    ("failed", lambda i: other(i, "failed")),
    ("archived", lambda i: other(i, "landed", archived=True)),
    ("other issue", lambda i: other(i + 1000, "working")),
    ("other repo", lambda i: other(i, "working", repo_name="gadgets")),
    ("other slug issue-prefix", lambda i: other(int(f"{i}0"), "working")),
):
    i = 520 + len(label)
    old = new_waiting(i)
    mk(i)
    bump()
    check(f"newer {label} does not supersede",
          agy_handoff.refresh_unblocked(store.get_task(old)) == "replan")
# an OLDER task never supersedes a newer one
older = other(530, "working")
mine = new_waiting(530)
check("older task does not supersede", store.newer_live_task(store.get_task(older)) is not None
      and store.newer_live_task(store.get_task(mine)) is None)

# --- supervisor path: queued fresh / replan tasks are retired, resumes are not
def queued(issue, reason=None):
    n[0] += 1
    tid = f"task-sup-{n[0]}"
    store.create_task(tid, "widgets", brief(issue), "/wt/" + tid)
    if reason:
        store.set_state(tid, "queued", reason)
    return tid


started: list = []


async def fake_one(tid, *a, **k):
    started.append(tid)


async def fake_resume(tid, *a, **k):
    started.append(tid)


supervisor._run_one = fake_one
supervisor._run_one_resume = fake_resume


async def drive():
    task = asyncio.create_task(supervisor._runner(1, "m", "m", "low"))
    await asyncio.sleep(3.5)
    task.cancel()


for _t in store.queued_tasks():  # clear replans left over from the cases above
    store.set_state(_t["id"], "failed", "test-cleanup")
STATES[("acme/widgets", 540)] = "CLOSED"
q_closed = queued(540)
q_replan = queued(540, agy_handoff.AGY_REPLAN)
q_resume = queued(540, board.HUMAN_RESUME)
store.set_session(q_resume, "sess")
asyncio.run(drive())
check("queued closed-issue task not started", q_closed not in started and q_replan not in started)
check("queued closed-issue tasks superseded",
      all(store.get_task(x)["reason"] == "superseded" for x in (q_closed, q_replan)))
check("human-resume task still started", q_resume in started)

# --- archive / stop on queued
c = TestClient(board.app, base_url="http://localhost:8791")
qa = queued(550)
check("queued tile is archivable",
      next(r for r in board._tasks_payload()["tasks"] if r["id"] == qa)["archivable"])
r = c.post(f"/api/task/{qa}/archive")
check("archive queued ok", r.status_code == 200)
check("archived queued task left the queue", qa not in [t["id"] for t in store.queued_tasks()])
check("archived queued task state", store.get_task(qa)["reason"] == "archived-while-queued")
qs = queued(551)
check("stop queued ok", c.post(f"/api/task/{qs}/stop").status_code == 200
      and qs not in [t["id"] for t in store.queued_tasks()])
wk = other(552, "working")
check("archive of active task still refused", c.post(f"/api/task/{wk}/archive").status_code == 400)
started.clear()
asyncio.run(drive())
check("dequeued tasks never start", qa not in started and qs not in started)

print("FAILED" if fails else "all ok")
sys.exit(1 if fails else 0)
