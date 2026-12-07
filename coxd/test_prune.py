"""Tests for coxd/prune.py — safe worktree pruning for old terminal tasks.

Standalone:
    cd coxd && .venv/bin/python test_prune.py
Also runs under pytest (invented ids/names only).
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-prune-init-"))

import prune  # noqa: E402
import store  # noqa: E402
import worktree  # noqa: E402

DAY = 86400
NON_TERMINAL_STATES = (
    "active",
    "queued",
    "planning",
    "provisioning",
    "working",
    "gating",
    "fixing",
    "reviewing",
    "shipping",
    "ci-watching",
    "pr_ready",
    "needs_human",
    "waiting_quota",
    "waiting_agy",
    "needs_choice",
)


@contextmanager
def _isolated_env():
    prev_home = os.environ.get("COXD_HOME")
    prev_wt = os.environ.get("COXD_WORKTREES")
    prev_remove = worktree.remove
    prev_prune = worktree.prune
    with tempfile.TemporaryDirectory(prefix="coxd-prune-home-") as home_dir, \
         tempfile.TemporaryDirectory(prefix="coxd-prune-wts-") as wt_dir:
        os.environ["COXD_HOME"] = home_dir
        os.environ["COXD_WORKTREES"] = wt_dir
        removed: list[tuple[Path, Path, str]] = []
        pruned: list[Path] = []
        worktree.remove = (  # type: ignore[assignment]
            lambda rp, wt, br: removed.append((rp, wt, br))
        )
        worktree.prune = lambda rp: pruned.append(rp)  # type: ignore[assignment]
        try:
            yield Path(wt_dir), removed, pruned
        finally:
            worktree.remove = prev_remove
            worktree.prune = prev_prune
            if prev_home is None:
                os.environ.pop("COXD_HOME", None)
            else:
                os.environ["COXD_HOME"] = prev_home
            if prev_wt is None:
                os.environ.pop("COXD_WORKTREES", None)
            else:
                os.environ["COXD_WORKTREES"] = prev_wt


def _backdate_updated(tid: str, updated_ts: float) -> None:
    with sqlite3.connect(store.db_path()) as conn:
        conn.execute("UPDATE tasks SET updated=? WHERE id=?", (updated_ts, tid))


def _mk_task(
    tid: str,
    wt_path: Path,
    state: str,
    updated_ts: float,
    *,
    repo_path: str = "/repo/acme-widgets",
    create_dir: bool = True,
    archived: bool = False,
) -> Path:
    if create_dir:
        wt_path.mkdir(parents=True, exist_ok=True)
    store.create_task(tid, "acme-widgets", "brief", str(wt_path), repo_path=repo_path)
    store.set_state(tid, state, "test-reason")
    if archived:
        store.archive_task(tid)
    _backdate_updated(tid, updated_ts)
    return wt_path


def test_decide_pure() -> None:
    now = 1_700_000_000.0
    old = now - 3 * DAY
    fresh = now - 1 * DAY

    assert prune._decide({"state": "landed", "updated": old}, now) == "remove"
    assert prune._decide({"state": "failed", "updated": old}, now) == "remove"
    assert prune._decide({"state": "landed", "updated": fresh}, now) == "keep"
    assert prune._decide({"state": "landed", "updated": None, "created": old}, now) == "remove"
    assert prune._decide(
        {"state": "landed", "updated": None, "created": None, "archived_at": old}, now,
    ) == "remove"
    for st in NON_TERMINAL_STATES:
        assert prune._decide({"state": st, "updated": old, "archived_at": old}, now) == "keep", st


def test_sweep_terminal_and_recent_tasks() -> None:
    with _isolated_env() as (wt_root, removed, pruned):
        now = time.time()
        old = now - 3 * DAY
        fresh = now - 1 * DAY

        _mk_task("task-test-landed-old", wt_root / "task-test-landed-old", "landed", old)
        _mk_task("task-test-failed-old", wt_root / "task-test-failed-old", "failed", old)
        _mk_task("task-test-landed-new", wt_root / "task-test-landed-new", "landed", fresh)
        _mk_task(
            "task-test-arch-landed",
            wt_root / "task-test-arch-landed",
            "landed",
            old,
            archived=True,
        )

        res = prune.sweep(now=now)

        removed_branches = {br for _, _, br in removed}
        assert removed_branches == {
            "coxd/task-test-landed-old",
            "coxd/task-test-failed-old",
            "coxd/task-test-arch-landed",
        }
        assert res["removed"] == 3
        assert res["kept"] == 1
        assert pruned == [Path("/repo/acme-widgets")]

        for tid in ("task-test-landed-old", "task-test-failed-old", "task-test-arch-landed"):
            evs = [e for e in store.events(tid) if e["kind"] == "worktree-pruned"]
            assert len(evs) == 1, tid
            assert evs[0]["data"]["path"] == str(wt_root / tid)
        assert not [
            e for e in store.events("task-test-landed-new") if e["kind"] == "worktree-pruned"
        ]
        # Unregistered / mock-leftover dirs are never rmtree'd.
        assert (wt_root / "task-test-landed-old").exists()


def test_sweep_never_removes_non_terminal_or_archived_needs_human() -> None:
    with _isolated_env() as (wt_root, removed, pruned):
        now = time.time()
        old = now - 5 * DAY

        for i, state in enumerate(NON_TERMINAL_STATES):
            tid = f"task-test-keep-{i}"
            _mk_task(tid, wt_root / tid, state, old)

        _mk_task(
            "task-test-arch-nh",
            wt_root / "task-test-arch-nh",
            "needs_human",
            old,
            archived=True,
        )

        res = prune.sweep(now=now)
        assert removed == []
        assert pruned == []
        assert res["removed"] == 0
        assert res["kept"] == len(NON_TERMINAL_STATES) + 1


def test_sweep_skips_special_unknown_outside_and_name_mismatch() -> None:
    with _isolated_env() as (wt_root, removed, pruned):
        now = time.time()
        old = now - 4 * DAY

        for d in ("clone-x", "scratch-y", "unknown-dir"):
            (wt_root / d).mkdir()

        # Task whose worktree path is outside root must not be removed.
        outside_wt = wt_root.parent / "outside-wt"
        _mk_task("task-test-outside", outside_wt, "landed", old)

        # Dir sharing a task id name, but task's worktree points elsewhere: match by path, not name.
        other_wt = wt_root.parent / "other-place"
        _mk_task("task-test-by-name", other_wt, "landed", old)
        (wt_root / "task-test-by-name").mkdir()

        # Empty repo_path: skipped and logged.
        _mk_task(
            "task-test-norepo",
            wt_root / "task-test-norepo",
            "landed",
            old,
            repo_path="",
        )

        res = prune.sweep(now=now)
        assert removed == []
        assert pruned == []
        assert res["removed"] == 0
        assert (wt_root / "clone-x").exists()
        assert (wt_root / "scratch-y").exists()
        assert (wt_root / "unknown-dir").exists()
        assert (wt_root / "task-test-by-name").exists()
        assert outside_wt.exists()
        assert not [e for e in store.events("task-test-outside") if e["kind"] == "worktree-pruned"]
        assert not [e for e in store.events("task-test-by-name") if e["kind"] == "worktree-pruned"]
        assert not [e for e in store.events("task-test-norepo") if e["kind"] == "worktree-pruned"]


def test_sweep_continues_when_one_task_errors() -> None:
    with _isolated_env() as (wt_root, removed, pruned):
        def flaky_remove(rp: Path, wt: Path, br: str) -> None:
            if br == "coxd/task-test-boom":
                raise RuntimeError("boom")
            removed.append((rp, wt, br))

        worktree.remove = flaky_remove  # type: ignore[assignment]

        now = time.time()
        old = now - 3 * DAY
        _mk_task("task-test-boom", wt_root / "task-test-boom", "landed", old)
        _mk_task(
            "task-test-ok",
            wt_root / "task-test-ok",
            "failed",
            old,
            repo_path="/repo/beta-svc",
        )

        res = prune.sweep(now=now)
        assert res["errors"] == 1
        assert res["removed"] == 1
        assert removed == [(Path("/repo/beta-svc"), wt_root / "task-test-ok", "coxd/task-test-ok")]
        assert pruned == [Path("/repo/beta-svc")]


if __name__ == "__main__":
    for _name, _fn in sorted(globals().items()):
        if _name.startswith("test_") and callable(_fn):
            _fn()
            print("ok", _name)
