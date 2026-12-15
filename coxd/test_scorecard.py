"""Tests for coxd/scorecard.py (pure helpers + store streak integration)."""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import scorecard  # noqa: E402
import store  # noqa: E402


def _ev(kind: str, ts: float = 100.0, **data) -> dict:
    return {"kind": kind, "ts": ts, "data": data}


def _row(rows: list[dict], repo: str, lane: str) -> dict:
    return next(r for r in rows if r["repo"] == repo and r["lane"] == lane)


def test_counts_per_repo_lane_and_all() -> None:
    tasks = [
        {"id": "c1", "repo": "acme-widgets", "state": "landed", "lane": None, "cost": 1.5},
        {"id": "c2", "repo": "acme-widgets", "state": "pr_ready", "lane": "claude", "cost": 2.0},
        {"id": "c3", "repo": "acme-widgets", "state": "working", "lane": None, "cost": 0.5},
        {"id": "a1", "repo": "acme-widgets", "state": "landed", "lane": "agy-handoff", "cost": 0.8},
        {"id": "a2", "repo": "acme-widgets", "state": "waiting_agy", "lane": "agy-handoff",
         "cost": 0.2},
        {"id": "b1", "repo": "orbit-gadgets", "state": "needs_human", "lane": None, "cost": 4.0},
        {"id": "b2", "repo": "orbit-gadgets", "state": "needs_choice", "lane": "agy-handoff",
         "cost": 0.3},
    ]
    rows = scorecard.build(tasks, {}, {"acme-widgets": (2, 5), "orbit-gadgets": (0, 3)})

    r_ac = _row(rows, "acme-widgets", "claude")
    assert r_ac["landed"] == 1 and r_ac["needs_you"] == 1 and r_ac["tasks"] == 3
    assert r_ac["streak_current"] == 2 and r_ac["streak_best"] == 5

    r_aa = _row(rows, "acme-widgets", "agy")
    assert r_aa["landed"] == 1 and r_aa["needs_you"] == 1 and r_aa["tasks"] == 2
    assert r_aa["median_cost"] is None and r_aa["total_cost"] is None
    assert r_aa["streak_current"] == 2 and r_aa["streak_best"] == 5

    r_oc = _row(rows, "orbit-gadgets", "claude")
    assert r_oc["landed"] == 0 and r_oc["needs_you"] == 1
    assert r_oc["streak_current"] == 0 and r_oc["streak_best"] == 3

    r_oa = _row(rows, "orbit-gadgets", "agy")
    assert r_oa["landed"] == 0 and r_oa["needs_you"] == 1

    r_all = _row(rows, "all", "all")
    assert r_all["is_total"] is True
    assert r_all["landed"] == 2 and r_all["needs_you"] == 4 and r_all["tasks"] == 7
    assert r_all["streak_current"] is None and r_all["streak_best"] is None


def test_first_review_and_first_gate_pass_pct() -> None:
    tasks = [
        # Gate passed first, review approved first (with low advisory finding)
        {"id": "t1", "repo": "acme-widgets", "state": "landed", "cost": 1.0},
        # Gate failed first then passed; review failed first then approved after fix
        {"id": "t2", "repo": "acme-widgets", "state": "landed", "cost": 2.0},
        # Gate passed first; review rejected
        {"id": "t3", "repo": "acme-widgets", "state": "needs_human", "cost": 3.0},
        # Never reached gate or review (excluded from both denominators)
        {"id": "t4", "repo": "acme-widgets", "state": "working", "cost": 0.5},
    ]
    evs = {
        "t1": [
            _ev("gate", 10, passed=True),
            _ev("review", 20, outcome="reviewed", verdict="approve",
                findings=[{"severity": "low", "pillar": "advisory", "summary": "nit"}]),
        ],
        "t2": [
            _ev("gate", 10, passed=False),
            _ev("gate", 15, passed=True),
            _ev("review", 20, outcome="reviewed", verdict="fix",
                findings=[{"severity": "high", "pillar": "correctness", "summary": "bug"}]),
            _ev("review", 30, outcome="reviewed", verdict="approve", findings=[]),
        ],
        "t3": [
            _ev("gate", 10, passed=True),
            _ev("review", 20, outcome="reviewed", verdict="reject",
                findings=[{"severity": "high", "pillar": "security", "summary": "bad"}]),
        ],
        "t4": [_ev("state", 5, state="working")],
    }
    rows = scorecard.build(tasks, evs, {})
    r = _row(rows, "acme-widgets", "claude")
    # 1 of 3 passed first review (t1 only; t2 failed first even though it later passed)
    assert r["first_review_passed"] == 1 and r["first_review_total"] == 3
    assert abs(r["first_review_pct"] - 33.3) < 1e-9
    # 2 of 3 passed first gate (t1, t3; t2 failed first even though retry passed)
    assert r["first_gate_passed"] == 2 and r["first_gate_total"] == 3
    assert abs(r["first_gate_pct"] - 66.7) < 1e-9

    # Parallel list form of events_by_task also works; empty reaches give None
    empty_rows = scorecard.build(
        [{"id": "e1", "repo": "zeta-gizmos", "state": "queued", "cost": 0.0}],
        [[]],
        {},
    )
    rz = _row(empty_rows, "zeta-gizmos", "claude")
    assert rz["first_review_pct"] is None and rz["first_gate_pct"] is None


def test_median_and_total_cost() -> None:
    # Odd count (3 tasks: 1.0, 2.0, 9.0 -> median 2.0, total 12.0)
    odd_tasks = [
        {"id": "o1", "repo": "odd-repo", "state": "landed", "cost": 9.0},
        {"id": "o2", "repo": "odd-repo", "state": "landed", "cost": 1.0},
        {"id": "o3", "repo": "odd-repo", "state": "landed", "cost": 2.0},
    ]
    # Even count (4 tasks: 1.0, 2.0, 4.0, 9.0 -> median 3.0, total 16.0)
    even_tasks = [
        {"id": "e1", "repo": "even-repo", "state": "landed", "cost": 1.0},
        {"id": "e2", "repo": "even-repo", "state": "landed", "cost": 4.0},
        {"id": "e3", "repo": "even-repo", "state": "landed", "cost": 2.0},
        {"id": "e4", "repo": "even-repo", "state": "landed", "cost": 9.0},
    ]
    # Repo with only zero-cost / unstarted task -> None
    zero_tasks = [
        {"id": "z1", "repo": "zero-repo", "state": "queued", "cost": 0.0},
    ]
    rows = scorecard.build(odd_tasks + even_tasks + zero_tasks, {}, {})
    r_odd = _row(rows, "odd-repo", "claude")
    assert r_odd["median_cost"] == 2.0 and r_odd["total_cost"] == 12.0

    r_even = _row(rows, "even-repo", "claude")
    assert r_even["median_cost"] == 3.0 and r_even["total_cost"] == 16.0

    r_zero = _row(rows, "zero-repo", "claude")
    assert r_zero["median_cost"] is None and r_zero["total_cost"] is None

    # Completely empty tasks list -> all-repos row returns None, no crash
    empty = scorecard.build([], {}, {})
    r_all = _row(empty, "all", "all")
    assert r_all["median_cost"] is None and r_all["total_cost"] is None
    assert r_all["first_review_pct"] is None and r_all["first_gate_pct"] is None


def test_streaks_from_store_record_merge() -> None:
    prev = os.environ.get("COXD_HOME")
    os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-scorecard-")
    try:
        repo = "acme-widgets"
        for i in range(3):
            store.create_task(f"s{i}", repo, "brief", "/tmp/wt")
            store.record_merge(repo, True, task_id=f"s{i}")
        assert store.streaks()[repo] == (3, 3)

        store.create_task("s_bad", repo, "brief", "/tmp/wt")
        store.record_merge(repo, False, task_id="s_bad")
        assert store.streaks()[repo] == (0, 3)
        assert store.best_streaks()[repo] == 3

        store.create_task("s_next", repo, "brief", "/tmp/wt")
        store.record_merge(repo, True, task_id="s_next")
        assert store.streaks()[repo] == (1, 3)

        rows = scorecard.build(store.list_tasks(), {}, store.streaks())
        r = _row(rows, repo, "claude")
        assert r["streak_current"] == 1 and r["streak_best"] == 3
    finally:
        if prev is None:
            os.environ.pop("COXD_HOME", None)
        else:
            os.environ["COXD_HOME"] = prev


def test_weekly_cost_per_landed() -> None:
    tz = "UTC"
    # Anchor on Wednesday 2026-06-10 12:00 UTC (Monday of that week is 2026-06-08)
    now = datetime(2026, 6, 10, 12, 0, tzinfo=ZoneInfo(tz)).timestamp()
    week = 7 * 86400

    tasks = [
        # Current week (bucket 7): 2 Claude landed tasks ($2 + $4 -> $3.0)
        {"id": "w0a", "repo": "r", "state": "landed", "cost": 2.0},
        {"id": "w0b", "repo": "r", "state": "landed", "cost": 4.0},
        # Current week agy task: excluded from Claude cost/landed
        {"id": "w0agy", "repo": "r", "state": "landed", "lane": "agy-handoff", "cost": 0.5},
        # 2 weeks ago (bucket 5): 1 Claude landed task ($1.5)
        {"id": "w2", "repo": "r", "state": "landed", "cost": 1.5},
        # 7 weeks ago (bucket 0, oldest): 1 Claude landed task ($5.0)
        {"id": "w7", "repo": "r", "state": "landed", "cost": 5.0},
        # 8 weeks ago (out of 8-week window): ignored
        {"id": "w8", "repo": "r", "state": "landed", "cost": 99.0},
        # Not landed: ignored
        {"id": "wip", "repo": "r", "state": "working", "cost": 10.0},
    ]
    evs = {
        "w0a": [_ev("state", now - 3600, state="landed")],
        "w0b": [_ev("state", now - 7200, state="landed")],
        "w0agy": [_ev("state", now - 1800, state="landed")],
        "w2": [_ev("state", now - 2 * week, state="landed")],
        "w7": [_ev("state", now - 7 * week, state="landed")],
        "w8": [_ev("state", now - 8 * week, state="landed")],
        "wip": [_ev("state", now - 100, state="working")],
    }
    trend = scorecard.weekly_cost_per_landed(tasks, evs, now, tz, weeks=8)
    assert len(trend) == 8, trend
    assert trend == [5.0, None, None, None, None, 1.5, None, 3.0], trend

    # Empty tasks -> 8 Nones
    assert scorecard.weekly_cost_per_landed([], {}, now, tz, weeks=8) == [None] * 8


def test_over_budget() -> None:
    assert scorecard.over_budget(3.01, 3.0) is True
    assert scorecard.over_budget(3.0, 3.0) is False
    assert scorecard.over_budget(2.99, 3.0) is False
    assert scorecard.over_budget(None, 3.0) is False
    assert scorecard.over_budget(5.0, 0.0) is False
    assert scorecard.over_budget(True, 0.5) is False


def _landed(tid: str, repo: str, cost, ts: float, lane=None, **kw) -> tuple[dict, list[dict]]:
    t = {"id": tid, "repo": repo, "state": "landed", "lane": lane, "cost": cost,
         "created": ts - 10, "updated": ts, **kw}
    return t, [_ev("state", ts=ts, state="landed")]


def _outcomes(pairs, now: float, tz: str = "UTC") -> dict:
    tasks = [p[0] for p in pairs]
    return scorecard.outcomes_by_month(tasks, {p[0]["id"]: p[1] for p in pairs}, now, tz)


def _dt(y: int, m: int, d: int, tz: str = "UTC") -> float:
    return datetime(y, m, d, 12, 0, tzinfo=ZoneInfo(tz)).timestamp()


def test_cost_per_merged_pr() -> None:
    now = _dt(2026, 12, 11)
    out = _outcomes([_landed("task-test-1", "repo-test-a", 2.0, _dt(2026, 12, 3)),
                     _landed("task-test-2", "repo-test-a", 4.0, _dt(2026, 12, 5))], now)
    (r,) = out["current"]
    assert r["repo"] == "repo-test-a" and r["landed"] == 2
    assert r["cost_per_merged"] == 3.0
    assert r["classes"]["success"] == {"count": 2, "total_cost": 6.0, "cost_unknown": 0}
    assert out["previous"] == []


def test_cost_per_merged_zero_merged_is_none() -> None:
    now = _dt(2026, 12, 11)
    blocked = {"id": "task-test-3", "repo": "repo-test-b", "state": "needs_human",
               "lane": None, "cost": 1.5, "created": _dt(2026, 12, 2), "updated": _dt(2026, 12, 2)}
    out = _outcomes([(blocked, [])], now)
    (r,) = out["current"]
    assert r["landed"] == 0 and r["cost_per_merged"] is None
    assert r["classes"]["blocked"]["count"] == 1
    assert r["classes"]["blocked"]["total_cost"] == 1.5


def test_unknown_cost_is_not_zero() -> None:
    now = _dt(2026, 12, 11)
    out = _outcomes([_landed("task-test-1", "repo-test-a", 3.0, _dt(2026, 12, 3)),
                     _landed("task-test-2", "repo-test-a", None, _dt(2026, 12, 4)),
                     _landed("task-test-3", "repo-test-a", 0, _dt(2026, 12, 5))], now)
    (r,) = out["current"]
    assert r["landed"] == 3 and r["landed_known"] == 1
    assert r["cost_per_merged"] == 3.0  # unknowns are out of the divisor
    cell = r["classes"]["success"]
    assert cell["count"] == 3 and cell["cost_unknown"] == 2 and cell["total_cost"] == 3.0
    only = _outcomes([_landed("task-test-4", "repo-test-c", None, _dt(2026, 12, 3))], now)
    assert only["current"][0]["cost_per_merged"] is None
    assert only["current"][0]["classes"]["success"]["total_cost"] is None


def test_agy_lane_has_no_usd_cost() -> None:
    now = _dt(2026, 12, 11)
    out = _outcomes([_landed("task-test-1", "repo-test-a", 2.0, _dt(2026, 12, 3),
                             lane="agy-handoff")], now)
    r = out["current"][0]
    assert r["cost_per_merged"] is None and r["classes"]["success"]["cost_unknown"] == 1


def test_outcome_month_bucketing() -> None:
    now = _dt(2026, 12, 11)
    out = _outcomes([
        _landed("task-test-1", "repo-test-a", 1.0, _dt(2026, 12, 1)),
        _landed("task-test-2", "repo-test-a", 2.0, _dt(2026, 11, 30)),
        _landed("task-test-3", "repo-test-a", 3.0, _dt(2026, 11, 1)),
        _landed("task-test-4", "repo-test-a", 9.0, _dt(2026, 10, 31)),
    ], now)
    assert out["current"][0]["landed"] == 1 and out["current"][0]["cost_per_merged"] == 1.0
    assert out["previous"][0]["landed"] == 2 and out["previous"][0]["cost_per_merged"] == 2.5


def test_outcome_month_rollover_january() -> None:
    now = _dt(2027, 1, 10)
    out = _outcomes([_landed("task-test-1", "repo-test-a", 1.0, _dt(2026, 12, 20)),
                     _landed("task-test-2", "repo-test-a", 4.0, _dt(2027, 1, 2)),
                     _landed("task-test-3", "repo-test-a", 8.0, _dt(2026, 11, 20))], now)
    assert out["previous"][0]["cost_per_merged"] == 1.0
    assert out["current"][0]["cost_per_merged"] == 4.0


def test_outcome_in_flight_not_counted() -> None:
    now = _dt(2026, 12, 11)
    t = {"id": "task-test-1", "repo": "repo-test-a", "state": "working", "cost": 1.0,
         "updated": _dt(2026, 12, 3)}
    out = _outcomes([(t, [])], now)
    assert out["current"] == [] and out["previous"] == []


def test_post_landing_clean_rate() -> None:
    now = _dt(2026, 12, 11)
    pairs = [_landed("task-test-1", "repo-test-a", 1.0, _dt(2026, 12, 1), post_grade="clean"),
             _landed("task-test-2", "repo-test-a", 1.0, _dt(2026, 12, 2), post_grade="reverted"),
             _landed("task-test-3", "repo-test-a", 1.0, _dt(2026, 12, 3), post_grade="clean"),
             _landed("task-test-4", "repo-test-a", 1.0, _dt(2026, 12, 4)),  # not graded yet
             _landed("task-test-5", "repo-test-b", 1.0, _dt(2026, 12, 5))]
    (a, b) = _outcomes(pairs, now)["current"]
    assert a["post_landing"] == {"clean": 2, "graded": 3, "pct": 66.7}
    assert b["post_landing"] == {"clean": 0, "graded": 0, "pct": None}
    tasks = [p[0] for p in pairs]
    rows = scorecard.build(tasks, {p[0]["id"]: p[1] for p in pairs}, {})
    ra = next(r for r in rows if r["repo"] == "repo-test-a")
    rb = next(r for r in rows if r["repo"] == "repo-test-b")
    tot = next(r for r in rows if r["is_total"])
    assert (ra["post_clean"], ra["post_graded"], ra["post_clean_pct"]) == (2, 3, 66.7)
    assert rb["post_clean_pct"] is None and rb["post_graded"] == 0
    assert (tot["post_clean"], tot["post_graded"], tot["post_clean_pct"]) == (2, 3, 66.7)


def test_agy_scorecard_claude_cost_and_outcomes_unknown() -> None:
    now = _dt(2026, 12, 11)
    tasks = [
        {"id": "task-test-cl1", "repo": "repo-test", "state": "landed", "lane": "claude",
         "cost": 2.5, "created": _dt(2026, 12, 1), "updated": _dt(2026, 12, 2)},
        {"id": "task-test-agy1", "repo": "repo-test", "state": "landed", "lane": "agy-handoff",
         "cost": 99.0, "created": _dt(2026, 12, 3), "updated": _dt(2026, 12, 4)},
        {"id": "task-test-agy2", "repo": "repo-test", "state": "landed", "lane": "agy",
         "cost": 88.0, "created": _dt(2026, 12, 5), "updated": _dt(2026, 12, 6)},
        {"id": "task-test-agy-empty", "repo": "repo-test-empty", "state": "waiting_agy",
         "lane": "agy-handoff", "cost": 7.0, "created": _dt(2026, 12, 7),
         "updated": _dt(2026, 12, 7)},
    ]
    evs = {
        "task-test-cl1": [_ev("state", _dt(2026, 12, 2), state="landed")],
        # plan 0.15 + review 0.45 + fix 0.30 = 0.90 (implement event ignored for agy)
        "task-test-agy1": [
            _ev("state", 10.0, state="planning"),
            _ev("result", 11.0, model="claude-sonnet-5-5", cost=0.15),
            _ev("state", 20.0, state="reviewing"),
            _ev("result", 21.0, model_usage={"claude-opus-4-7": {"costUSD": 0.45}}),
            _ev("state", 30.0, state="fixing"),
            _ev("result", 31.0, model="claude-sonnet-5-5", cost=0.30),
            _ev("state", _dt(2026, 12, 4), state="landed"),
        ],
        # plan 0.20 + review 0.30 = 0.50
        "task-test-agy2": [
            _ev("state", 10.0, state="planning"),
            _ev("result", 11.0, model="claude-sonnet-5-5", cost=0.20),
            _ev("state", 20.0, state="reviewing"),
            _ev("result", 21.0, model="claude-opus-4-7", cost=0.30),
            _ev("state", _dt(2026, 12, 6), state="landed"),
        ],
        # No cost events at all -> None (never 0)
        "task-test-agy-empty": [_ev("state", 10.0, state="waiting_agy")],
    }
    rows = scorecard.build(tasks, evs, {})

    r_cl = _row(rows, "repo-test", "claude")
    assert r_cl["median_cost"] == 2.5 and r_cl["total_cost"] == 2.5

    r_ag = _row(rows, "repo-test", "agy")
    assert r_ag["median_cost"] == 0.7 and r_ag["total_cost"] == 1.4

    r_empty = _row(rows, "repo-test-empty", "agy")
    assert r_empty["median_cost"] is None and r_empty["total_cost"] is None

    # All row combines claude (2.5) + agy1 (0.9) + agy2 (0.5) once each -> total 3.9, median 0.9
    r_all = _row(rows, "all", "all")
    assert r_all["total_cost"] == 3.9 and r_all["median_cost"] == 0.9

    # Outcomes still count agy-lane tasks as cost_unknown (not zero) even with result events
    out = scorecard.outcomes_by_month(tasks[:3], evs, now)
    (r_oc,) = out["current"]
    assert r_oc["landed"] == 3 and r_oc["landed_known"] == 1
    assert r_oc["cost_per_merged"] == 2.5
    assert r_oc["classes"]["success"] == {"count": 3, "total_cost": 2.5, "cost_unknown": 2}


if __name__ == "__main__":
    test_counts_per_repo_lane_and_all()
    test_first_review_and_first_gate_pass_pct()
    test_median_and_total_cost()
    test_streaks_from_store_record_merge()
    test_weekly_cost_per_landed()
    test_over_budget()
    test_cost_per_merged_pr()
    test_cost_per_merged_zero_merged_is_none()
    test_unknown_cost_is_not_zero()
    test_agy_lane_has_no_usd_cost()
    test_outcome_month_bucketing()
    test_outcome_month_rollover_january()
    test_outcome_in_flight_not_counted()
    test_post_landing_clean_rate()
    test_agy_scorecard_claude_cost_and_outcomes_unknown()
    print("ok test_scorecard")
