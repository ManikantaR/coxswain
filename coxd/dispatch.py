"""Dispatch a task into the store (DESIGN-V35). Manual only — nothing auto-runs.

Creates the worktree + a queued task; the `coxd serve` runner picks it up and
runs the loop. Keeps dispatch cheap and side-effect-light so it can be called
from a CLI or (later) the board's + Dispatch button.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import rules
import store
import worktree


def _slug(brief: str, limit: int = 28) -> str:
    """Task-id slug of the brief, cut at a word boundary so a truncated fragment can't
    accidentally equal a PII denylist entry. Only a single over-long first word is
    hard-cut (the PII gate scans the resulting branch name and blocks on a hit)."""
    full = re.sub(r"[^a-z0-9]+", "-", brief.lower()).strip("-")
    if len(full) <= limit:
        return full or "task"
    if full[limit] == "-":  # the cut already lands on a word end
        cut = full[:limit]
    else:
        cut = full[:limit + 1].rpartition("-")[0]
    # One very long first word: hard cut so the slug is never empty.
    return cut.strip("-") or full[:limit].strip("-") or "task"


def dispatch(repo_path: str | Path, brief: str, lane: str | None = None,
             size: str | None = None, title: str | None = None) -> str:
    repo_path = Path(repo_path).expanduser().resolve()
    if not (repo_path / ".git").exists():
        raise ValueError(f"{repo_path} is not a git repo")
    repo_name = repo_path.name
    slug = _slug(brief)
    task_id = f"{repo_name}-{slug}-{int(time.time())}"
    wt = worktree.create(repo_path, task_id)
    intent = brief  # the captain's raw one-liner — titles the PR (see ship.py)
    rb = rules.rules_block(repo_name)
    if rb:  # compounding lessons first, so the implementer reads them up front (P1)
        brief = f"{rb}\n\n{brief}"
    store.create_task(task_id, repo_name, brief, str(wt),
                      repo_path=str(repo_path), intent=intent, lane=lane, size=size,
                      title=title)
    return task_id
