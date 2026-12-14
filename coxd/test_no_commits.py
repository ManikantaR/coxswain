"""No-commits guard: stop before gate/review when the worker made zero commits.

Standalone: cd coxd && COXD_HOME=$(mktemp -d) python test_no_commits.py   (also runs under pytest)
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-nc-"))

import gate  # noqa: E402
import lane  # noqa: E402
import loop  # noqa: E402
import notify  # noqa: E402
import sandbox  # noqa: E402
import store  # noqa: E402
import triage  # noqa: E402

COMMIT_NOTE = (
    "You changed files but made no commit. Commit your work with a clear message."
)


def _run_case(
    tid: str, *, counts: list[int | None], dirty: bool, worker_commits: bool = False,
    empty_diff: bool = False,
):
    """Run `_gate_review_ship` with stubbed git/gate/worker/review/ship."""
    saved = [
        (o, a, getattr(o, a))
        for o, a in (
            (gate, "run_gate"),
            (gate, "head_sha"),
            (gate, "review_diff"),
            (notify, "notify_async"),
            (lane, "run_worker"),
            (lane, "review"),
            (sandbox, "run_in_worktree"),
        )
    ]
    saved_ship = sys.modules.get("ship")

    seq = list(counts)
    state = {"dirty": dirty}
    gate_calls: list[int] = []
    worker_calls: list[dict] = []
    review_calls: list[str] = []
    shipped: list[str] = []

    def fake_run_in_worktree(cmd, wt, *a, **k):
        if cmd[:3] == ["git", "rev-parse", "--verify"]:
            if "origin/main" in cmd:
                return SimpleNamespace(returncode=0, stdout="origin/main\n", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if cmd[:3] == ["git", "rev-list", "--count"]:
            c = seq.pop(0) if seq else counts[-1]
            if c is None:
                return SimpleNamespace(returncode=128, stdout="", stderr="bad rev")
            return SimpleNamespace(returncode=0, stdout=f"{c}\n", stderr="")
        if cmd[:2] == ["git", "rev-parse"] and "HEAD" in cmd:
            return SimpleNamespace(returncode=0, stdout="a" * 40 + "\n", stderr="")
        if cmd[:2] == ["git", "status"]:
            out = " M widget.py\n" if state["dirty"] else ""
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        if cmd[:3] == ["git", "diff", "--quiet"]:
            return SimpleNamespace(returncode=0 if empty_diff else 1, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    def fake_gate(wt, entry):
        gate_calls.append(1)
        return {"passed": True, "steps": {"test": "ok"}}

    async def fake_worker(wt, prompt, model, emit, resume=None, effort="medium", **k):
        worker_calls.append({"prompt": prompt, "resume": resume})
        if worker_commits:
            state["dirty"] = False
        return SimpleNamespace(
            cost=0.0, summary="done", session_id="s1", quota_reset_at=None, is_error=False
        )

    async def fake_review(diff, model, emit, effort=None, worktree=None):
        review_calls.append(diff)
        return SimpleNamespace(
            outcome="reviewed", verdict="approve", cost=0.0, quota_reset_at=None, findings=[]
        )

    sandbox.run_in_worktree = fake_run_in_worktree  # type: ignore[assignment]
    gate.run_gate = fake_gate  # type: ignore[assignment]
    gate.head_sha = lambda wt: "b" * 40  # type: ignore[assignment]
    gate.review_diff = (  # type: ignore[assignment]
        lambda wt, entry=None, base=None, budget=0: "DIFF"
    )
    notify.notify_async = lambda *a, **k: None  # type: ignore[assignment]
    lane.run_worker = fake_worker  # type: ignore[assignment]
    lane.review = fake_review  # type: ignore[assignment]
    sys.modules["ship"] = SimpleNamespace(
        ship=lambda task_id: shipped.append(task_id) or ("local", None)
    )

    store.create_task(tid, "repo-test-1", "add widget", "/wt", repo_path="/repo/repo-test-1")
    store.set_session(tid, "s0")
    try:
        res = asyncio.run(
            loop._gate_review_ship(
                tid,
                Path("/wt"),
                "repo-test-1",
                {},
                "w",
                "r",
                "low",
                lambda k, d: store.append_event(tid, k, d),
            )
        )
    finally:
        for o, a, v in saved:
            setattr(o, a, v)
        if saved_ship is None:
            sys.modules.pop("ship", None)
        else:
            sys.modules["ship"] = saved_ship
    return (
        res,
        store.get_task(tid),
        store.events(tid),
        gate_calls,
        worker_calls,
        review_calls,
        shipped,
    )


def test_commits_present_runs_gate_without_extra_worker():
    res, t, _, gates, workers, reviews, shipped = _run_case("nc-1", counts=[2], dirty=False)
    assert len(gates) == 1
    assert workers == []
    assert res == "pr_ready" and t["reason"] != "no-changes"
    assert len(reviews) == 1 and shipped == ["nc-1"]


def test_dirty_tree_zero_commits_resumes_once_then_runs_gate():
    res, t, evs, gates, workers, reviews, shipped = _run_case(
        "nc-2", counts=[0, 1], dirty=True, worker_commits=True
    )
    assert len(workers) == 1
    assert workers[0]["resume"] == "s0"
    assert workers[0]["prompt"] == COMMIT_NOTE
    assert len(gates) == 1
    assert res == "pr_ready" and len(reviews) == 1 and shipped == ["nc-2"]
    nc_evs = [e["data"] for e in evs if e["kind"] == "no-commits"]
    assert nc_evs == [{"dirty": True}]


def test_clean_tree_zero_commits_stops_no_changes():
    res, t, evs, gates, workers, reviews, shipped = _run_case("nc-3", counts=[0], dirty=False)
    assert res == "needs_human" and t["reason"] == "no-changes"
    assert gates == []
    assert workers == []
    assert reviews == [] and shipped == []
    nc_evs = [e["data"] for e in evs if e["kind"] == "no-commits"]
    assert nc_evs == [{"dirty": False}]


def test_dirty_tree_stays_zero_after_resume_stops_no_changes():
    res, t, evs, gates, workers, reviews, shipped = _run_case("nc-4", counts=[0, 0], dirty=True)
    assert len(workers) == 1
    assert res == "needs_human" and t["reason"] == "no-changes"
    assert gates == [] and reviews == [] and shipped == []
    assert not [e for e in evs if e["kind"] == "fresh-session"]


def test_git_count_error_skips_guard_and_runs_gate():
    res, t, _, gates, workers, reviews, shipped = _run_case("nc-5", counts=[None], dirty=False)
    assert len(gates) == 1
    assert workers == []
    assert res == "pr_ready"

    orig = sandbox.run_in_worktree
    try:
        sandbox.run_in_worktree = lambda cmd, wt: SimpleNamespace(  # type: ignore[assignment]
            returncode=0, stdout="not-a-number\n", stderr=""
        )
        assert loop._commit_count(Path("/wt")) is None

        def boom(*a, **k):
            raise OSError("git missing")

        sandbox.run_in_worktree = boom  # type: ignore[assignment]
        assert loop._commit_count(Path("/wt")) is None
    finally:
        sandbox.run_in_worktree = orig  # type: ignore[assignment]


def test_triage_no_changes_entry():
    entry = triage.triage("no-changes")
    assert entry["retry"] is False
    assert entry["next_step"] == (
        "The worker made no changes. Check the issue is still needed, "
        "then Resume with a note or Archive."
    )


def test_triage_merge_conflict_entry():
    entry = triage.triage("merge-conflict")
    assert entry["retry"] is False
    assert "conflict" in entry["next_step"] and entry["next_step"].strip()


def test_empty_diff_stops_before_review():
    res, t, _, gates, workers, reviews, shipped = _run_case(
        "nc-empty", counts=[1], dirty=False, empty_diff=True
    )
    assert len(gates) == 1
    assert workers == []
    assert res == "needs_human" and t["reason"] == "empty-diff"
    assert reviews == [] and shipped == []


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)
