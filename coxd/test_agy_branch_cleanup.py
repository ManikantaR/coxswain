"""Superseded / dequeued agy cards drop their remote coxd-agy/<id> branch.

    cd coxd && python test_agy_branch_cleanup.py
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
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-brc-")
os.environ["COXD_WORKTREES"] = tempfile.mkdtemp(prefix="coxd-brc-wt-")
os.environ.pop("COXD_WORKER_USER", None)
tempfile.tempdir = tempfile.mkdtemp(prefix="coxd-brc-tmp-")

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


root = Path(tempfile.mkdtemp(prefix="coxd-brc-git-"))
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

import ci_triage  # noqa: E402

ci_triage.repo_slug = lambda p: "acme/widgets"
GH: dict = {"rc": 0, "out": "[]"}
GH_CALLS: list = []


def fake_gh(args, timeout=0):
    GH_CALLS.append(args)
    if args[:2] == ["pr", "list"]:
        return GH["rc"], GH["out"]
    return 1, ""


agy_handoff._gh = fake_gh


def has_branch(tid):
    return bool(git(repo, "ls-remote", "origin", f"refs/heads/coxd-agy/{tid}"))


def result(tid):
    ev = [e for e in store.events(tid) if e["kind"] == "agy-branch-cleanup"]
    return ev[-1]["data"]["result"] if ev else None


def queued_agy(issue, push=True):
    n[0] += 1
    tid = f"task-sup-{n[0]}"
    if push:
        git(repo, "fetch", "-q", "origin")
        head = git(repo, "rev-parse", "origin/main")
        git(repo, "push", "-q", "origin", f"{head}:refs/heads/coxd-agy/{tid}")
    store.create_task(tid, "widgets", brief(issue), "/wt/" + tid, repo_path=str(repo),
                      intent="Add thing", lane="agy-handoff")
    return tid


# --- refresh_unblocked supersede deletes the branch
t1 = new_waiting(601)
STATES[("acme/widgets", 601)] = "CLOSED"
bump()
check("branch exists before", has_branch(t1))
check("superseded", agy_handoff.refresh_unblocked(store.get_task(t1)) == "superseded")
check("branch deleted on supersede", not has_branch(t1))
check("event recorded", result(t1) == "deleted")
_ev = next(e for e in store.events(t1) if e["kind"] == "agy-branch-cleanup")
check("event carries no identity", set(_ev["data"]) == {"branch", "result"})

# --- open PR keeps the branch
t2 = new_waiting(602)
STATES[("acme/widgets", 602)] = "CLOSED"
bump()
GH.update(rc=0, out='[{"number":1}]')
check("open-pr: still superseded",
      agy_handoff.refresh_unblocked(store.get_task(t2)) == "superseded")
check("open-pr: branch kept", has_branch(t2) and result(t2) == "kept-open-pr")
check("open-pr: queried by head branch",
      any(c[:2] == ["pr", "list"] and f"coxd-agy/{t2}" in c for c in GH_CALLS))

# --- gh failure / bad json keeps the branch
for label, rc, out in (("gh failure", 1, ""), ("bad json", 0, "nope"), ("non-list", 0, "{}")):
    tx = new_waiting(603)
    GH.update(rc=rc, out=out)
    check(f"{label}: no exception, result error", agy_handoff.delete_handoff_branch(
        store.get_task(tx)) == "error" and has_branch(tx))
GH.update(rc=0, out="[]")

# --- missing remote branch: no exception, card still archived
t3 = new_waiting(604)
git(repo, "push", "-q", "origin", "--delete", f"coxd-agy/{t3}")
check("missing branch: skipped", agy_handoff.delete_handoff_branch(store.get_task(t3)) == "skipped")

# --- push failure never raises
t4 = new_waiting(605)
real_git = agy_handoff._git


def broken_git(cwd, *a):
    if a[:1] == ("push",):
        raise subprocess.TimeoutExpired("git", 1)
    return real_git(cwd, *a)


agy_handoff._git = broken_git
check("push failure -> error, no raise",
      agy_handoff.delete_handoff_branch(store.get_task(t4)) == "error" and has_branch(t4))
STATES[("acme/widgets", 605)] = "CLOSED"
bump()
agy_handoff._git = real_git

# --- branch with unmerged agy commits is kept
t5 = new_waiting(607)
git(repo, "checkout", "-q", "-B", "agywork", "origin/main")
(repo / "agy.py").write_text("y = 1\n")
git(repo, "add", ".")
git(repo, "commit", "-m", "agy work")
git(repo, "push", "-q", "-f", "origin", f"agywork:refs/heads/coxd-agy/{t5}")
git(repo, "checkout", "-q", "main")
check("agy work: kept", agy_handoff.delete_handoff_branch(store.get_task(t5)) == "kept-agy-work"
      and has_branch(t5))

# --- non-agy lane never pushes
pushes: list = []


def spy_git(cwd, *a):
    pushes.append(a)
    return real_git(cwd, *a)


agy_handoff._git = spy_git
n[0] += 1
tp = f"task-sup-{n[0]}"
store.create_task(tp, "widgets", brief(606), "/wt/" + tp, repo_path=str(repo))
check("non-agy lane skipped", agy_handoff.delete_handoff_branch(store.get_task(tp)) == "skipped"
      and not pushes)
agy_handoff._git = real_git

# --- supervisor path
started: list = []


async def fake_one(tid, *a, **k):
    started.append(tid)


supervisor._run_one = fake_one
supervisor._run_one_resume = fake_one


async def drive():
    task = asyncio.create_task(supervisor._runner(1, "m", "m", "low"))
    await asyncio.sleep(3.5)
    task.cancel()


for _t in store.queued_tasks():
    store.set_state(_t["id"], "failed", "test-cleanup")
STATES[("acme/widgets", 607)] = "CLOSED"
q = queued_agy(607)
check("queued agy branch exists", has_branch(q))
asyncio.run(drive())
check("supervisor supersede deletes branch",
      store.get_task(q)["reason"] == "superseded" and not has_branch(q) and q not in started)

# --- board dequeue paths
c = TestClient(board.app, base_url="http://localhost:8791")
qa = queued_agy(608)
check("archive queued ok", c.post(f"/api/task/{qa}/archive").status_code == 200)
check("archive deletes branch", not has_branch(qa) and result(qa) == "deleted")
qs = queued_agy(609)
check("stop queued ok", c.post(f"/api/task/{qs}/stop").status_code == 200)
check("stop deletes branch", not has_branch(qs) and result(qs) == "deleted")
qn = queued_agy(610, push=False)
check("never-pushed card archives fine", c.post(f"/api/task/{qn}/archive").status_code == 200
      and store.get_task(qn)["reason"] == "archived-while-queued")
qo = queued_agy(611)
GH.update(rc=0, out='[{"number":9}]')
check("dequeue with open PR keeps branch", c.post(f"/api/task/{qo}/archive").status_code == 200
      and has_branch(qo))
GH.update(rc=0, out="[]")
qb = queued_agy(612)


def boom(t):
    raise RuntimeError("x")


_orig = agy_handoff.delete_handoff_branch
agy_handoff.delete_handoff_branch = boom
check("cleanup exception never fails dequeue", c.post(f"/api/task/{qb}/archive").status_code == 200)
agy_handoff.delete_handoff_branch = _orig

print("FAILED" if fails else "all ok")
sys.exit(1 if fails else 0)
