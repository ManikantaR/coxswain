"""Periodic worktree pruner — reclaim disk space from old terminal task worktrees.

Removes worktrees (and local `coxd/<id>` branches) under `worktree.root()` only for
tasks in an explicit terminal allow-list (`landed`, `failed`) once they are at least
`min_age_s` old (default 2 days). Never touches active/pending/human-gated states
(even if manually archived), never touches `clone-*`/`scratch-*` or unknown dirs, and
never calls `rmtree` directly.
"""
from __future__ import annotations

import time
from pathlib import Path

import store
import worktree

TERMINAL_STATES = frozenset({"landed", "failed"})
DEFAULT_MIN_AGE_S = 2 * 86400
_SKIP_PREFIXES = ("clone-", "scratch-")


def _age_clock(task: dict) -> float | None:
    """Return the epoch timestamp used to measure task age."""
    for key in ("updated", "created", "archived_at"):
        val = task.get(key)
        if val is not None:
            return float(val)
    return None


def _decide(task: dict, now: float, min_age_s: float = DEFAULT_MIN_AGE_S) -> str:
    """Return 'remove' or 'keep' for a task matching a worktree directory.

    Only terminal states ('landed', 'failed') are eligible for removal — even when a
    task was manually archived via `store.archive_task`, non-terminal states such as
    'active' or 'needs_human' are always kept.
    """
    if task.get("state") not in TERMINAL_STATES:
        return "keep"
    ts = _age_clock(task)
    if ts is None or (now - ts) < min_age_s:
        return "keep"
    return "remove"


def sweep(now: float | None = None, min_age_s: float = DEFAULT_MIN_AGE_S) -> dict:
    """Sweep `worktree.root()` and remove worktrees of old terminal tasks."""
    now_ts = time.time() if now is None else float(now)
    root = worktree.root()
    counts = {"removed": 0, "kept": 0, "skipped": 0, "untracked": 0, "errors": 0}
    if not root.is_dir():
        return counts

    root_resolved = root.resolve()
    by_wt: dict[Path, dict] = {}
    for t in store.list_tasks():
        wt_str = t.get("worktree")
        if not wt_str:
            continue
        try:
            wt_resolved = Path(wt_str).resolve()
        except OSError:
            continue
        if not wt_resolved.is_relative_to(root_resolved):
            continue
        by_wt.setdefault(wt_resolved, t)

    repos_to_prune: set[Path] = set()
    try:
        entries = sorted(root.iterdir())
    except OSError as e:
        print(f"[prune] cannot list worktree root {root}: {e}")
        counts["errors"] += 1
        return counts

    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        if entry.name.startswith(_SKIP_PREFIXES):
            counts["skipped"] += 1
            continue
        try:
            entry_resolved = entry.resolve()
        except OSError as e:
            print(f"[prune] cannot resolve {entry}: {e}")
            counts["errors"] += 1
            continue
        if not entry_resolved.is_relative_to(root_resolved):
            counts["skipped"] += 1
            continue

        task = by_wt.get(entry_resolved)
        if task is None:
            print(f"[prune] untracked dir (no matching task): {entry}")
            counts["untracked"] += 1
            continue

        tid = task["id"]
        try:
            if _decide(task, now_ts, min_age_s) != "remove":
                counts["kept"] += 1
                continue
            repo_path_str = (task.get("repo_path") or "").strip()
            if not repo_path_str:
                print(f"[prune] skipping {tid}: empty repo_path ({entry})")
                counts["skipped"] += 1
                continue

            repo_path = Path(repo_path_str)
            worktree.remove(repo_path, entry, f"coxd/{tid}")
            repos_to_prune.add(repo_path)
            if entry.exists():
                print(f"[prune] dir still exists after git remove (unregistered?): {entry}")
            ts = _age_clock(task) or now_ts
            age_days = round((now_ts - ts) / 86400, 2)
            store.append_event(tid, "worktree-pruned", {
                "path": str(entry),
                "state": task["state"],
                "age_days": age_days,
            })
            counts["removed"] += 1
        except Exception as e:  # noqa: BLE001 - one failing task must not stop the sweep
            print(f"[prune] failed for {tid} ({entry}): {e}")
            counts["errors"] += 1

    for repo_path in sorted(repos_to_prune):
        try:
            worktree.prune(repo_path)
        except Exception as e:  # noqa: BLE001 - best-effort git worktree prune
            print(f"[prune] worktree.prune failed for {repo_path}: {e}")

    return counts
