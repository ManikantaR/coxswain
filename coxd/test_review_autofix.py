"""Review findings carry an `action`: all auto-fix -> worker resumed without paging the
owner; any ask-user (or missing action) -> needs_human/review-findings; the review-round
cap still applies to auto-fix rounds.

Standalone: cd coxd && COXD_HOME=$(mktemp -d) python test_review_autofix.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
tempfile.tempdir = tempfile.mkdtemp(prefix="coxd-af-tmp-")
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-af-")

import board  # noqa: E402
import gate  # noqa: E402
import lane  # noqa: E402
import loop  # noqa: E402
import notify  # noqa: E402
import store  # noqa: E402
import watchdog  # noqa: E402

shipped: list[str] = []
workers: list[str] = []
gate.run_gate = lambda wt, entry: {"passed": True, "steps": {"test": "ok"}}  # type: ignore
gate.head_sha = lambda wt: "a" * 40  # type: ignore
gate.changed_files = lambda wt, entry=None: {"src/example.py"}  # type: ignore
gate.review_diff = lambda wt, entry=None, base=None, budget=0: "FULL_DIFF"  # type: ignore
gate.rereview_input = lambda wt, entry, since, prev, budget=0: "DELTA"  # type: ignore
notify.notify_async = lambda *a, **k: None  # type: ignore
sys.modules["ship"] = SimpleNamespace(ship=lambda tid: (shipped.append(tid) or ("local", None)))


async def fake_worker(wt, prompt, *a, **k):
    workers.append(prompt)
    return SimpleNamespace(cost=0.0, summary="fixed", session_id="s1", quota_reset_at=None,
                           is_error=False)

lane.run_worker = fake_worker  # type: ignore


def fnd(summary, **k):
    d = {"severity": "high", "pillar": "correctness", "file": "src/example.py",
         "summary": summary, "action": "auto-fix"}
    d.update(k)
    return d


def run(tid, findings, prior_reviews=0, then=("approve",)):
    """First review returns `findings` (verdict fix); later reviews follow `then`."""
    seq = iter(then)
    calls: list[str] = []

    async def fake_review(diff, model, emit, effort=None, worktree=None):
        calls.append(diff)
        if len(calls) == 1:
            return SimpleNamespace(outcome="reviewed", verdict="fix", cost=0.0,
                                   quota_reset_at=None, findings=[dict(f) for f in findings])
        return SimpleNamespace(outcome="reviewed", verdict=next(seq), cost=0.0,
                               quota_reset_at=None, findings=[])

    lane.review = fake_review  # type: ignore
    workers.clear()
    store.create_task(tid, "example", "brief", "/wt", repo_path="/repo/example")
    store.set_session(tid, "s0")
    for i in range(prior_reviews):
        store.append_event(tid, "review", {"outcome": "reviewed", "verdict": "fix",
                                           "findings": [], "head": f"{i:040x}"})
    state = asyncio.run(loop._gate_review_ship(
        tid, Path("/wt"), "example", {}, "w", "rev-m", "low",
        lambda k, d: store.append_event(tid, k, d)))
    return state, calls, store.events(tid)


def test_all_auto_fix_resumes_worker():
    state, calls, evs = run("task-af-1", [fnd("AF-ONE"), fnd("AF-TWO")])
    assert state == "pr_ready", state
    assert len(workers) == 1 and "AF-ONE" in workers[0] and "AF-TWO" in workers[0]
    ft = [e["data"] for e in evs if e["kind"] == "fix-trigger"]
    assert len(ft) == 1 and ft[0]["auto"] is True
    af = [e["data"] for e in evs if e["kind"] == "auto-fix"]
    assert af and af[0]["count"] == 2
    assert board.auto_fixed_count(evs) == 2
    assert store.get_task("task-af-1")["reason"] != "review-findings"


def test_no_op_findings_ride_along_but_are_not_sent():
    state, _, evs = run("task-af-2", [fnd("DO-IT"), fnd("NOTHING", action="no-op", severity="low")])
    assert state == "pr_ready"
    assert "DO-IT" in workers[0] and "NOTHING" not in workers[0]


def test_any_ask_user_pages_owner():
    state, _, evs = run("task-af-3", [fnd("AF"), fnd("DECIDE", action="ask-user")])
    assert state == "needs_human" and store.get_task("task-af-3")["reason"] == "review-findings"
    assert workers == [] and not [e for e in evs if e["kind"] == "fix-trigger"]


def test_missing_action_is_ask_user():
    f = fnd("NO-ACTION")
    del f["action"]
    state, _, evs = run("task-af-4", [f])
    assert state == "needs_human" and store.get_task("task-af-4")["reason"] == "review-findings"
    assert workers == []
    assert store.findings_of(store.get_task("task-af-4"))[0]["action"] == "ask-user"


def test_auto_fix_outside_policy_is_downgraded():
    state, _, _ = run("task-af-5", [fnd("MED", severity="med")])
    assert state == "needs_human" and workers == []
    state, _, _ = run("task-af-6", [fnd("ELSEWHERE", file="src/other.py")])
    assert state == "needs_human" and workers == []


def test_cap_reached_stops_before_review():
    state, calls, evs = run("task-af-7", [fnd("AF")], prior_reviews=3)
    assert calls == [] and workers == []
    assert state == "needs_human" and store.get_task("task-af-7")["reason"] == "review-cap"


def test_cap_reached_by_the_review_skips_the_auto_fix_round():
    state, calls, _ = run("task-af-8", [fnd("AF")], prior_reviews=2)
    assert len(calls) == 1 and workers == []
    assert state == "needs_human" and store.get_task("task-af-8")["reason"] == "review-cap"


def test_stored_findings_carry_action():
    run("task-af-9", [fnd("AF")])
    stored = store.findings_of(store.get_task("task-af-9"))
    assert all(f.get("action") in ("auto-fix", "ask-user", "no-op") for f in stored)
    run("task-af-10", [fnd("AF"), fnd("Q", action="ask-user")])
    assert [f["action"] for f in store.findings_of(store.get_task("task-af-10"))] == [
        "auto-fix", "ask-user"]


def test_board_payload_and_digest_show_auto_fixed():
    run("task-af-11", [fnd("AF")])
    t = store.get_task("task-af-11")
    assert board.auto_fixed_count(store.events("task-af-11")) == 1
    store.set_review("task-af-11", "fix", [fnd("AF"), fnd("Q", action="ask-user")])
    t = store.get_task("task-af-11")
    t["state"] = "needs_choice"
    ch = board._choice_payload(t, store.events("task-af-11"))
    assert ch["findings"] and [f["action"] for f in ch["findings"]] == ["auto-fix", "ask-user"]
    assert "auto-fixed since last digest" in watchdog.summary_text(since=0)


if __name__ == "__main__":
    for k, v in sorted(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)
