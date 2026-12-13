"""gate.refresh_target is bounded: a hanging `git fetch` returns within the timeout and
falls back to the existing ref; run_in_worktree honours an optional timeout.

Standalone: COXD_HOME=$(mktemp -d) python coxd/test_fetch_timeout.py
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ.pop("COXD_WORKER_USER", None)  # run git directly, not via setpriv
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-fetchto-"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import gate  # noqa: E402
import sandbox  # noqa: E402

fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    fails += 0 if cond else 1


root = Path(tempfile.mkdtemp(prefix="coxd-fetchto-repo-"))
repo = root / "repo"
repo.mkdir()
env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
for a in (["init", "-q", "-b", "main"], ["commit", "-q", "--allow-empty", "-m", "c0"]):
    subprocess.run(["git", *a], cwd=repo, env=env, check=True, capture_output=True)

# a `git` that hangs on fetch (stands in for an unreachable remote / credential prompt)
shim = root / "bin"
shim.mkdir()
real = subprocess.run(["which", "git"], capture_output=True, text=True).stdout.strip()
(shim / "git").write_text(
    f'#!/bin/sh\nfor a in "$@"; do [ "$a" = fetch ] && exec sleep 60; done\nexec {real} "$@"\n')
(shim / "git").chmod(0o755)
old_path = os.environ["PATH"]
os.environ["PATH"] = f"{shim}:{old_path}"
try:
    t0 = time.monotonic()
    ok = gate.refresh_target(repo, {"target_branch": "main"}, timeout=1)
    dt = time.monotonic() - t0
    check("hanging fetch returns False", ok is False)
    check("hanging fetch returns within the timeout", dt < 10)
    check("fallback: base ref still resolves from the local branch",
          gate._base_ref(repo, {"target_branch": "main"}) == "main")

    t0 = time.monotonic()
    try:
        sandbox.run_in_worktree(["sleep", "30"], repo, timeout=1)
        raised = False
    except subprocess.TimeoutExpired:
        raised = True
    check("run_in_worktree timeout raises promptly", raised and time.monotonic() - t0 < 10)
finally:
    os.environ["PATH"] = old_path

check("no repo path -> False, no fetch", gate.refresh_target(None, {}) is False)
check("no remote -> False (fail open)",
      gate.refresh_target(repo, {"target_branch": "main"}) is False)
print("FAILS:", fails)
sys.exit(1 if fails else 0)
