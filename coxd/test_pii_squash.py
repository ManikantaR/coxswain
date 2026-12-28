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


def make(tid: str, msg_a: str, remote: bool = True, push: bool = False,
         pre_push: bool = False):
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
    if pre_push:  # a clean commit that is already published
        (repo / "p.txt").write_text("published\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "published work")
        git(repo, "push", "-q", "origin", f"coxd/{tid}")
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
subject = git(repo, "log", "-1", "--format=%s", f"coxd/{tid}")
check("message is first commit's", subject == "add fixture")
check("event has count only", '"commits": 2' in evs(tid) and HIT not in evs(tid))
check("second call is a noop", ship.squash_unpushed(tid) == "noop")

# --- whole branch already on the remote: nothing to squash, nothing rewritten
tid = "task-test-2"
repo = make(tid, "add fixture", push=True)
before = git(repo, "rev-parse", f"coxd/{tid}")
check("fully pushed -> noop", ship.squash_unpushed(tid) == "noop")
check("branch untouched", git(repo, "rev-parse", f"coxd/{tid}") == before)
check("hit is in pushed history", ship.hit_in_pushed_history(tid))

# --- only commits after the push are squashed; origin's commits stay as they are
tid = "task-test-2b"
repo = make(tid, "add fixture", pre_push=True)
tip = git(repo, "rev-parse", f"coxd/{tid}~2")  # the published commit
check("partial: squashed", ship.squash_unpushed(tid) == "squashed")
check("partial: parent is origin's tip", git(repo, "rev-parse", f"coxd/{tid}~1") == tip)
check("partial: scan clean", not hits(repo, tid))
check("partial: history before the push is clean", not ship.hit_in_pushed_history(tid))
check("partial: event has count only", "pii-squash" in evs(tid) and HIT not in evs(tid))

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
git(repo, "update-ref", "refs/remotes/origin/main", git(repo, "rev-parse", "main"))
check("no remote squashes", ship.squash_unpushed(tid) == "squashed" and count(repo, tid) == 1)

# --- resume_task wiring (the real scan runs in the stubbed ship tail)
state = {"title": "t", "body": "b", "err": False}
ran: list[str] = []


async def fake_resume_fix(*a, **k):
    store.set_state(a[0], "working", None)
    if k.get("outcome") is not None:
        k["outcome"]["is_error"] = state["err"]
    return False


async def fake_tail(tid, wt, *a, **k):
    ran.append(tid)
    t = store.get_task(tid)
    r = ship._pii_gate(tid, t, Path(t["repo_path"]), f"coxd/{tid}", Path(t["worktree"]))
    if r == "pii-block":
        return loop._terminal(tid, "needs_human", await loop._pii_reason(tid))
    return loop._terminal(tid, "pr_ready", None)


loop._resume_fix = fake_resume_fix
loop._gate_review_ship = fake_tail
loop._terminal = lambda tid, st, reason: (store.set_state(tid, st, reason), st)[1]
loop.registry.get_or_scout = lambda repo, wt: {}
loop.roles.resolve = lambda *a, **k: {
    "worker_model": "m", "review_model": "m", "worker_effort": "e",
    "review_effort": "e", "rereview_model": "m", "rereview_effort": "e"}
loop.registry.load = lambda r: {}
ship.registry.load = lambda r: {}
ship._pr_title = lambda t: state["title"]
ship._greenlight = lambda t, wt: ("", "", [])
ship._build_body = lambda t, wt, h="", **kw: state["body"]


def stop_and_claim(tid: str, reason: str = "pii-block") -> None:
    """Stop at needs_human, then the board's queue and the supervisor's claim — the claim
    clears the reason, as in real use."""
    store.set_state(tid, "needs_human", reason)
    store.set_state(tid, "queued", "human-resume")
    assert store.cas_state(tid, "queued", "fixing", None)


def resume(tid: str) -> tuple[str, str | None]:
    stop_and_claim(tid)
    ran.clear()
    out = asyncio.run(loop.resume_task(tid, "fix it"))
    return out, store.get_task(tid)["reason"]


# never pushed
tid = "task-test-8"
repo = make(tid, "add fixture")
out, reason = resume(tid)
check("resume: squashed then gate passes", out == "pr_ready" and ran == [tid]
      and count(repo, tid) == 1 and not hits(repo, tid))

# on origin, hit only in a commit added after the push, fixed later
tid = "task-test-9"
repo = make(tid, "add fixture", pre_push=True)
pub = git(repo, "rev-parse", f"coxd/{tid}~2")
out, reason = resume(tid)
check("partial push: resume passes", out == "pr_ready" and ran == [tid] and not hits(repo, tid))
check("partial push: origin's commits unchanged",
      git(repo, "ls-remote", "origin", f"refs/heads/coxd/{tid}").split()[0] == pub
      and git(repo, "rev-parse", f"coxd/{tid}~1") == pub)

# hit in the pushed history: owner-only block, nothing rewritten
tid = "task-test-10"
repo = make(tid, "add fixture", push=True)
before = git(repo, "rev-parse", f"coxd/{tid}")
out, reason = resume(tid)
check("pushed hit: pii-block-pushed", out == "needs_human" and reason == "pii-block-pushed")
check("pushed hit: nothing rewritten", git(repo, "rev-parse", f"coxd/{tid}") == before)

# hit only in the PR title / body, then fixed
tid = "task-test-11"
repo = make(tid, "add fixture", pre_push=True)
git(repo, "reset", "-q", "--hard", f"coxd/{tid}~2")  # back to the clean published commit
for field in ("title", "body"):
    state[field] = f"see {HIT}"
    out, reason = resume(tid)
    check(f"pr {field} hit: ordinary pii-block", out == "needs_human" and reason == "pii-block")
    state[field] = "clean"
    out, reason = resume(tid)
    check(f"pr {field} fixed: resume passes", out == "pr_ready" and ran == [tid])
state.update(title="t", body="b")

# origin's tip is not an ancestor of HEAD: no rewrite, the gate still runs
tid = "task-test-12"
repo = make(tid, "add fixture", pre_push=True)
git(repo, "reset", "-q", "--hard", "main")  # diverge: drop the published commit
(repo / "fx.txt").write_text(f"id {HIT}\n")
git(repo, "add", "-A")
git(repo, "commit", "-qm", "again")
(repo / "fx.txt").write_text("id fixed\n")
git(repo, "add", "-A")
git(repo, "commit", "-qm", "fix again")
before = git(repo, "rev-parse", f"coxd/{tid}")
out, reason = resume(tid)
check("diverged: not rewritten", git(repo, "rev-parse", f"coxd/{tid}") == before)
check("diverged: gate ran, ordinary block", ran == [tid] and out == "needs_human"
      and reason == "pii-block")
check("diverged: skip event", "origin-not-ancestor" in evs(tid))

# a worker error stops the resume before any squash
tid = "task-test-13"
repo = make(tid, "add fixture")
state["err"] = True
out, reason = resume(tid)
state["err"] = False
check("worker error: stops with worker-error",
      out == "needs_human" and reason == "worker-error" and not ran)
check("worker error: no squash", count(repo, tid) == 2)

# a non-pii-block resume never squashes
tid = "task-test-14"
repo = make(tid, "add fixture")
stop_and_claim(tid, "gate-red")
asyncio.run(loop.resume_task(tid, "retry"))
check("other reasons untouched", count(repo, tid) == 2)

# the reason is gone by the time resume_task runs (this is what the old check missed)
tid = "task-test-15"
repo = make(tid, "add fixture")
stop_and_claim(tid)
check("claim cleared the reason", store.get_task(tid)["reason"] is None)
check("history still says pii-block", loop._last_stop_was_pii_block(tid))

# parked for the usage limit during the fix, then resumed: still squashes
tid = "task-test-16"
repo = make(tid, "add fixture")
stop_and_claim(tid)
store.set_state(tid, "waiting_quota", "usage-limit")
store.set_state(tid, "queued", "quota-resume")
store.cas_state(tid, "queued", "fixing", None)
ran.clear()
out = asyncio.run(loop.resume_task(tid, "continue"))
check("usage-limit park: still squashes", out == "pr_ready" and count(repo, tid) == 1
      and not hits(repo, tid))

# stopped at pii-block, later reached pr_ready, then resumed with a note: no squash
tid = "task-test-17"
repo = make(tid, "add fixture")
store.set_state(tid, "needs_human", "pii-block")
store.set_state(tid, "pr_ready", None)
store.set_state(tid, "queued", "human-resume")
store.cas_state(tid, "queued", "fixing", None)
asyncio.run(loop.resume_task(tid, "tweak", human_note=True))
check("after pr_ready: no squash", count(repo, tid) == 2)

# pii-block-pushed, review-findings: never squash
for n, reason in (("18", "pii-block-pushed"), ("19", "review-findings"), ("20", "gate-red")):
    tid = f"task-test-{n}"
    repo = make(tid, "add fixture", push=(reason == "pii-block-pushed"))
    before = git(repo, "rev-parse", f"coxd/{tid}")
    stop_and_claim(tid, reason)
    ran.clear()
    asyncio.run(loop.resume_task(tid, "retry"))
    check(f"{reason}: no squash", count(repo, tid) == 2
          and git(repo, "rev-parse", f"coxd/{tid}") == before)

print("FAILED" if fails else "all ok")
sys.exit(1 if fails else 0)
