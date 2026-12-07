"""Harden a repo's `.git` directory before `git worktree add` runs as root.

Re-applies `harden_git_dir` (deploy/git-perms.sh) after root's fetch updates
`FETCH_HEAD`; that also ensures `.git/worktrees` is a real directory, group-writable
(2775), so the worker user can create/write its per-worktree admin dir. Symlinks
planted by the worker are replaced, never followed (see git-perms.sh).
"""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import sandbox

log = logging.getLogger(__name__)

_DEFAULT_LIB = "/usr/local/bin/coxd-git-perms.sh"
_FALLBACK_LIB = Path(__file__).resolve().parent.parent / "deploy" / "git-perms.sh"

# harden_git_dir also creates .git/worktrees (real dir, root:<worker group>, 2775).
_HARDEN_SCRIPT = 'set -e; . "$1"; harden_git_dir "$2" "$3"'


class GitPermsError(RuntimeError):
    """The hardening script failed; the message carries its stderr."""


def _is_root() -> bool:
    return os.geteuid() == 0


def _lib_path() -> Path | None:
    primary = Path(os.environ.get("COXD_GIT_PERMS") or _DEFAULT_LIB)
    if primary.is_file():
        return primary
    if _FALLBACK_LIB.is_file():
        return _FALLBACK_LIB
    return None


def harden(
    repo_path: Path | str,
    runner: Callable[..., Any] = subprocess.run,
    *,
    _force: bool = False,
) -> bool:
    """Re-harden `<repo_path>/.git` and prepare `.git/worktrees` for the worker user."""
    if not _force and not _is_root():
        log.debug("skipping gitperms.harden: not running as root")
        return False
    u = sandbox.user()
    if not u:
        log.debug("skipping gitperms.harden: COXD_WORKER_USER is unset")
        return False
    gitdir = Path(repo_path) / ".git"
    if gitdir.is_symlink():
        log.warning("skipping gitperms.harden: %s is a symlink", gitdir)
        return False
    if not gitdir.is_dir():
        log.debug("skipping gitperms.harden: %s is not a directory", gitdir)
        return False
    lib = _lib_path()
    if lib is None:
        log.debug("skipping gitperms.harden: git-perms.sh not found")
        return False
    try:
        runner(
            ["sh", "-c", _HARDEN_SCRIPT, "sh", str(lib), str(gitdir), u],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as e:
        err = e.stderr
        if isinstance(err, bytes):
            err = err.decode("utf-8", "replace")
        raise GitPermsError(
            f"git-perms hardening of {gitdir} failed (exit {e.returncode}): "
            f"{(err or '').strip() or '<no stderr>'}"
        ) from e
    return True
