"""Tests for coxd/grade.py: outcome class per task."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import grade  # noqa: E402


def _ev(kind: str, **data) -> dict:
    return {"kind": kind, "ts": 100.0, "data": data}


def _task(state: str, **kw) -> dict:
    return {"id": "task-test-1", "repo": "repo-test-a", "state": state, **kw}


def _resumes(n: int) -> list[dict]:
    return [_ev("resume-request", note="please continue") for _ in range(n)]


def _rounds(n: int) -> list[dict]:
    return [_ev("review", outcome="reviewed", verdict="fix") for _ in range(n)]


def test_success_clean_landing() -> None:
    assert grade.grade(_task("landed"), []) == "success"
    assert grade.grade(_task("landed"), None) == "success"


def test_success_boundaries() -> None:
    assert grade.grade(_task("landed"), _resumes(1)) == "success"
    assert grade.grade(_task("landed"), _rounds(2)) == "success"
    assert grade.grade(_task("landed"), _resumes(1) + _rounds(2)) == "success"


def test_flawed_boundaries() -> None:
    assert grade.grade(_task("landed"), _resumes(2)) == "flawed"
    assert grade.grade(_task("landed"), _rounds(4)) == "flawed"


def test_auto_rebase_resume_is_not_human() -> None:
    auto = _ev("resume-request", note="PR no longer rebases cleanly onto main")
    assert grade.human_resumes([auto, auto, auto]) == 0
    assert grade.grade(_task("landed"), [auto] * 3 + _resumes(1)) == "success"


def test_review_error_is_not_a_round() -> None:
    evs = _rounds(2) + [_ev("review", outcome="review-error")]
    assert grade.review_rounds(evs) == 2
    assert grade.grade(_task("landed"), evs) == "success"


def test_blocked() -> None:
    assert grade.grade(_task("needs_human"), []) == "blocked"
    assert grade.grade(_task("failed"), []) == "blocked"
    assert grade.grade(_task("needs_human", archived_at=5.0), []) == "blocked"


def test_manual() -> None:
    landed = _task("landed")
    assert grade.grade(landed, [_ev("streak", clean=False, foreign_commits=True)]) == "manual"
    assert grade.grade(landed, [_ev("streak", clean=True, foreign_commits=False)]) == "success"
    assert grade.grade(landed, [_ev("streak", clean=True)]) == "success"
    t = _task("needs_human", archived_at=5.0, pr_url="https://example.invalid/pr/1")
    assert grade.grade(t, []) == "manual"
    assert grade.grade(t, [_ev("superseded")]) == "blocked"


def test_manual_beats_flawed() -> None:
    evs = _resumes(3) + [_ev("streak", foreign_commits=True)]
    assert grade.grade(_task("landed"), evs) == "manual"


def test_in_flight_is_none() -> None:
    for st in ("queued", "working", "pr_ready", "reviewing"):
        assert grade.grade(_task(st), _rounds(5)) is None


def test_malformed_events_do_not_raise() -> None:
    evs = [None, "x", {"kind": "resume-request", "data": None},
           {"kind": "review", "data": "bad"}, {"kind": "streak", "data": []}]
    assert grade.grade(_task("landed"), evs) == "success"  # type: ignore[arg-type]


def _resume(note: str = "try again") -> dict:
    return _ev("resume-request", note=note)


def test_three_reviews_landed_is_success() -> None:
    assert grade.grade(_task("landed"), _rounds(3)) == "success"


def test_four_reviews_without_resume_is_flawed() -> None:
    assert grade.grade(_task("landed"), _rounds(4)) == "flawed"


def test_fourth_review_after_human_resume_is_success() -> None:
    evs = _rounds(3) + [_ev("review-cap", cap=3, rounds=3), _resume()] + _rounds(1)
    assert grade.grade(_task("landed"), evs) == "success"


def test_fourth_review_after_two_resumes_is_flawed() -> None:
    evs = _rounds(3) + [_resume(), _resume()] + _rounds(1)
    assert grade.grade(_task("landed"), evs) == "flawed"


def test_fourth_review_after_resume_foreign_commits_is_manual() -> None:
    evs = _rounds(3) + [_resume()] + _rounds(1) + [_ev("streak", foreign_commits=True)]
    assert grade.grade(_task("landed"), evs) == "manual"


def test_auto_rebase_resume_does_not_excuse_fourth_review() -> None:
    evs = _rounds(3) + [_resume("branch no longer rebases cleanly")] + _rounds(1)
    assert grade.grade(_task("landed"), evs) == "flawed"


def test_one_shared_cap_constant() -> None:
    import loop
    import review_cap
    assert grade.MAX_REVIEW_ROUNDS is loop.MAX_REVIEW_ROUNDS is review_cap.MAX_REVIEW_ROUNDS
    assert review_cap.MAX_REVIEW_ROUNDS == 3


if __name__ == "__main__":
    for _n, _f in sorted(globals().items()):
        if _n.startswith("test_") and callable(_f):
            _f()
    print("ok test_grade")
