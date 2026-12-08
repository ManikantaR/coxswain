"""Unit test for worktree._fetch — never branch from a stale base.

Standalone script like the other coxd tests (no pytest harness). Run:

    cd coxd && COXD_HOME=$(mktemp -d) ../.venv/bin/python test_worktree.py

Verifies:
  - a repo with NO remote (local scratch) skips the fetch and still creates a worktree
  - a repo whose remote fetch FAILS raises (it used to be swallowed — the NAS
    container lost its git credentials on rebuild and workers branched from a
    weeks-old clone)
  - a repo with a reachable remote fetches and creates the worktree
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-test-")
# worktree.root() reads COXD_WORKTREES; never use the real (sandbox-owned) worktree root.
os.environ["COXD_WORKTREES"] = tempfile.mkdtemp(prefix="coxd-wts-")

import worktree  # noqa: E402


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ,
                        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"})


def _repo(root: Path, name: str) -> Path:
    p = root / name
    p.mkdir()
    _git("init", "-q", "-b", "main", cwd=p)
    (p / "f.txt").write_text("x")
    _git("add", ".", cwd=p)
    _git("commit", "-q", "-m", "init", cwd=p)
    return p


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="coxd-wt-"))
    fails = 0

    scratch = _repo(root, "scratch")
    wt = worktree.create(scratch, "scratch-1")
    fails += not (wt / "f.txt").exists()
    print("no remote → worktree created:", (wt / "f.txt").exists())

    broken = _repo(root, "broken")
    _git("remote", "add", "origin", str(root / "does-not-exist.git"), cwd=broken)
    try:
        worktree.create(broken, "broken-1")
        print("FAIL: broken remote did not raise")
        fails += 1
    except RuntimeError as e:
        print("broken remote → raised:", "stale base" in str(e))
        fails += "stale base" not in str(e)

    upstream = _repo(root, "upstream")
    clone = root / "clone"
    subprocess.run(["git", "clone", "-q", str(upstream), str(clone)],
                   check=True, capture_output=True)
    wt2 = worktree.create(clone, "clone-1")
    fails += not (wt2 / "f.txt").exists()
    print("reachable remote → worktree created:", (wt2 / "f.txt").exists())

    home = Path(os.environ["COXD_HOME"]).resolve()
    saved = os.environ.pop("COXD_WORKTREES")  # root() only reads it; creates nothing
    try:
        under_home = worktree.root().resolve().is_relative_to(home)
    finally:
        os.environ["COXD_WORKTREES"] = saved
    fails += not under_home
    print("unset COXD_WORKTREES → under home:", under_home)

    work = Path(tempfile.mkdtemp(prefix="coxd-work-"))
    os.environ["COXD_WORKTREES"] = str(work)
    try:
        wt3 = worktree.create(scratch, "scratch-2")
    finally:
        os.environ["COXD_WORKTREES"] = saved
    w3 = wt3.resolve()
    outside = w3.is_relative_to(work.resolve()) and not w3.is_relative_to(home)
    fails += not (outside and (wt3 / "f.txt").exists())
    print("COXD_WORKTREES set → worktree outside home:", outside)

    demo = _repo(root, "demo-repo")
    events: list[tuple[str, Path]] = []
    orig_harden = worktree.gitperms.harden
    orig_run = worktree.subprocess.run

    def _recording_harden(repo_path: Path, *args, **kwargs):
        events.append(("harden", Path(repo_path)))
        return orig_harden(repo_path, *args, **kwargs)

    def _recording_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and cmd[:3] == ["git", "worktree", "add"]:
            events.append(("worktree_add", Path(kwargs["cwd"])))
        return orig_run(cmd, *args, **kwargs)

    worktree.gitperms.harden = _recording_harden
    worktree.subprocess.run = _recording_run
    try:
        wt_demo = worktree.create(demo, "task-test-1")
    finally:
        worktree.gitperms.harden = orig_harden
        worktree.subprocess.run = orig_run

    harden_calls = [p for kind, p in events if kind == "harden"]
    wt_indices = [i for i, (kind, _) in enumerate(events) if kind == "worktree_add"]
    harden_indices = [i for i, (kind, _) in enumerate(events) if kind == "harden"]
    order_ok = (
        (wt_demo / "f.txt").exists()
        and harden_calls == [demo]
        and len(wt_indices) == 1
        and harden_indices[0] < wt_indices[0]
    )
    fails += not order_ok
    print("harden called once before git worktree add:", order_ok)

    if os.geteuid() != 0:
        runner_calls: list = []
        saved_worker = os.environ.get("COXD_WORKER_USER")
        os.environ["COXD_WORKER_USER"] = "workerx"
        try:
            ran = worktree.gitperms.harden(
                demo, runner=lambda *a, **kw: runner_calls.append(a)
            )
        finally:
            if saved_worker is None:
                os.environ.pop("COXD_WORKER_USER", None)
            else:
                os.environ["COXD_WORKER_USER"] = saved_worker
        non_root_ok = (ran is False) and (runner_calls == [])
        fails += not non_root_ok
        print("non-root → runner not invoked:", non_root_ok)

    print("OK" if not fails else f"{fails} FAILED")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
