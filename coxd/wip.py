"""Local work-in-progress commit for a task a human put on hold (board Hold).

Before a running task's worktree is left alone, anything uncommitted is saved as ONE clearly
marked commit so it is not lost or mixed into a later run by accident. Never pushed.
Runs like the gate and autofix: worker user via sandbox.wrap, scrubbed env, the repo's
configured git identity. Any failure leaves the worktree exactly as it was (no reset, no
checkout) — the caller records it and holds anyway.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import envscrub
import gitident
import sandbox

COMMIT_MSG = "WIP: held by user (coxd) - local only, not pushed"
TIMEOUT_S = 60


def _git(wt: Path, args: list[str], env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(sandbox.wrap(["git", *args]), cwd=str(wt), capture_output=True,
                          text=True, env=env, timeout=TIMEOUT_S)


def commit_wip(worktree: str | Path | None, repo_path: str | Path | None) -> tuple[bool, str]:
    """Commit uncommitted work in `worktree` locally. Returns (ok, detail); a clean tree
    is ok ("nothing to commit"). On failure nothing is reset or checked out."""
    if not worktree or not Path(worktree).is_dir():
        return False, "worktree missing"
    wt = Path(worktree)
    try:
        env = envscrub.scrubbed_env({})
        st = _git(wt, ["status", "--porcelain"], env)
        if st.returncode != 0:
            return False, "git status failed"
        if not st.stdout.strip():
            return True, "nothing to commit"
        ident = gitident.identity(repo_path)
        if ident is None:
            return False, "no git identity"
        env = {**env, "GIT_AUTHOR_NAME": ident[0], "GIT_AUTHOR_EMAIL": ident[1],
               "GIT_COMMITTER_NAME": ident[0], "GIT_COMMITTER_EMAIL": ident[1]}
        add = _git(wt, ["add", "-A"], env)
        res = add if add.returncode != 0 else _git(
            wt, ["commit", "--no-verify", "-q", "-m", COMMIT_MSG], env)
        if res.returncode != 0:
            return False, "git commit failed"
        return True, "committed"
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{type(e).__name__}"

