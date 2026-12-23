"""pii-block resume squashes never-pushed history — invented data only; hit values are
built at run time from short parts.

Standalone:  cd coxd && ../.venv/bin/python test_pii_squash.py
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-squash-")
tempfile.tempdir = tempfile.mkdtemp(prefix="coxd-tmp-")

import loop  # noqa: E402
import pii  # noqa: E402
import ship  # noqa: E402
import store  # noqa: E402

fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


HIT = "".join(["4929", "0000", "0000", "0000"])  # run-time built, Luhn-valid card-like


def git(cwd: Path, *a: str) -> str:
    r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *a],
                       cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, (a, r.stderr)
    return r.stdout.strip()


def make(tid: str, msg_a: str, remote: bool = True, push: bool = False):
    root = Path(tempfile.mkdtemp(prefix="sq-"))
    origin, repo = root / "origin.git", root / "repo"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("base\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    if remote:
        git(repo, "remote", "add", "origin", str(origin))
        git(repo, "push", "-q", "origin", "main")
        git(repo, "fetch", "-q", "origin")
        git(repo, "remote", "set-head", "origin", "main")
    git(repo, "checkout", "-q", "-b", f"coxd/{tid}")
    (repo / "fx.txt").write_text(f"id {HIT}\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", msg_a)
    (repo / "fx.txt").write_text("id fixed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "fix fixture")
    if push:
        git(repo, "push", "-q", "origin", f"coxd/{tid}")
    store.create_task(tid, "repo-test", "brief", str(repo), repo_path=str(repo))
    return repo


def hits(repo: Path, tid: str) -> list:
    items = ship._pii_items(repo, "origin/main", f"refs/heads/coxd/{tid}", "t", "b")
    return pii.scan(items, [])


def count(repo: Path, tid: str) -> int:
    return int(git(repo, "rev-list", "--count", f"origin/main..coxd/{tid}"))


def evs(tid: str) -> str:
    return json.dumps(store.events(tid), default=str)


# --- never pushed: A (hit) + B (fixed) -> one commit, scan passes
tid = "task-test-1"
repo = make(tid, "add fixture")
check("precondition: history still hits", bool(hits(repo, tid)))
tree = git(repo, "rev-parse", f"coxd/{tid}^{{tree}}")
check("squashed", ship.squash_unpushed(tid) == "squashed")
check("one commit", count(repo, tid) == 1)
check("scan passes", not hits(repo, tid))
check("tree unchanged", git(repo, "rev-parse", f"coxd/{tid}^{{tree}}") == tree)
check("message is first commit's", git(repo, "log", "-1", "--format=%s", f"coxd/{tid}") == "add fixture")
check("event has count only", '"commits": 2' in evs(tid) and HIT not in evs(tid))
check("second call is a noop", ship.squash_unpushed(tid) == "noop")

# --- already on the remote: no rewrite
tid = "task-test-2"
repo = make(tid, "add fixture", push=True)
before = git(repo, "rev-parse", f"coxd/{tid}")
check("pushed", ship.squash_unpushed(tid) == "pushed")
check("branch untouched", git(repo, "rev-parse", f"coxd/{tid}") == before)
check("skip event", "history-already-pushed" in evs(tid))

# --- message hits are dropped, clean lines kept, nothing leaks
tid = "task-test-3"
repo = make(tid, f"add fixture\n\nclean body line\nref {HIT} here\n")
check("squashed (msg)", ship.squash_unpushed(tid) == "squashed")
msg = git(repo, "log", "-1", "--format=%B", f"coxd/{tid}")
check("message scan clean", not pii.scan({"m": msg}, []))
check("clean lines kept", "add fixture" in msg and "clean body line" in msg and HIT not in msg)
check("no leak in events", HIT not in evs(tid))

# --- wholly flagged message -> generic subject
tid = "task-test-4"
repo = make(tid, HIT)
check("squashed (all flagged)", ship.squash_unpushed(tid) == "squashed")
check("fallback subject", git(repo, "log", "-1", "--format=%s", f"coxd/{tid}") == f"coxd: {tid}")

# --- single commit -> noop
tid = "task-test-5"
repo = make(tid, "add fixture")
git(repo, "reset", "-q", "--soft", "HEAD~2")
git(repo, "commit", "-qm", "only")
_r = ship.squash_unpushed(tid)
check("single commit noop", _r == "noop")

# --- ls-remote failure -> error, no rewrite
tid = "task-test-6"
repo = make(tid, "add fixture")
before = git(repo, "rev-parse", f"coxd/{tid}")
git(repo, "remote", "set-url", "origin", "/nonexistent/origin.git")
check("ls-remote failure -> error", ship.squash_unpushed(tid) == "error")
check("no rewrite on error", git(repo, "rev-parse", f"coxd/{tid}") == before)

# --- no remote at all -> treated as unpushed
tid = "task-test-7"
repo = make(tid, "add fixture", remote=False)
git(repo, "branch", "-q", "origin/main", "main") if False else None
git(repo, "update-ref", "refs/remotes/origin/main", git(repo, "rev-parse", "main"))
check("no remote squashes", ship.squash_unpushed(tid) == "squashed" and count(repo, tid) == 1)

# --- resume_task wiring
async def fake_resume_fix(*a, **k):
    store.set_state(a[0], "working", None)
    return False

ran = []


async def fake_tail(*a, **k):
    ran.append(a[0])
    return "pr_ready"

loop._resume_fix = fake_resume_fix
loop._gate_review_ship = fake_tail
loop._terminal = lambda tid, st, reason: (store.set_state(tid, st, reason), st)[1]
loop.registry.get_or_scout = lambda repo, wt: {}
loop.roles.resolve = lambda *a, **k: {"worker_model": "m", "review_model": "m", "worker_effort": "e",
                                      "review_effort": "e", "rereview_model": "m", "rereview_effort": "e"}
loop.registry.load = lambda r: {}
ship.registry.load = lambda r: {}

for tid, pushed in (("task-test-8", False), ("task-test-9", True)):
    repo = make(tid, "add fixture", push=pushed)
    store.set_state(tid, "needs_human", "pii-block")
    ran.clear()
    out = asyncio.run(loop.resume_task(tid, "fix it"))
    if pushed:
        t = store.get_task(tid)
        check("pushed: stays blocked, new reason",
              out == "needs_human" and t["reason"] == "pii-block-pushed" and not ran)
        check("pushed: not rewritten", count(repo, tid) == 2)
    else:
        check("resume: squashed then tail runs", out == "pr_ready" and ran == [tid]
              and count(repo, tid) == 1 and not hits(repo, tid))

# a non-pii-block resume never squashes
tid = "task-test-10"
repo = make(tid, "add fixture")
store.set_state(tid, "needs_human", "gate-red")
asyncio.run(loop.resume_task(tid, "retry"))
check("other reasons untouched", count(repo, tid) == 2)

print("FAILED" if fails else "all ok")
sys.exit(1 if fails else 0)
