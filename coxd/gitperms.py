"""Harden a repo's `.git` directory before `git worktree add` runs as root.

Re-applies `harden_git_dir` (deploy/git-perms.sh) after root's fetch updates
`FETCH_HEAD` and ensures `.git/worktrees` exists and is group-writable (2775)
so the worker user can create/write its per-worktree admin dir.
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

_HARDEN_SCRIPT = (
    'set -e; . "$1"; harden_git_dir "$2" "$3"; '
    'wg="${COXD_GIT_WORKER_GROUP:-$3}"; '
    'mkdir -p "$2/worktrees"; chgrp "$wg" "$2/worktrees"; chmod 2775 "$2/worktrees"'
)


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
    if not gitdir.is_dir():
        log.debug("skipping gitperms.harden: %s is not a directory", gitdir)
        return False
    lib = _lib_path()
    if lib is None:
        log.debug("skipping gitperms.harden: git-perms.sh not found")
        return False
    runner(
        ["sh", "-c", _HARDEN_SCRIPT, "sh", str(lib), str(gitdir), u],
        check=True,
        capture_output=True,
    )
    return True
