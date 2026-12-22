"""Single source of the review-round cap, shared by the loop, the outcome grade and the board card.

Dependency-free and pure: no store, no I/O."""
from __future__ import annotations

MAX_REVIEW_ROUNDS = 3  # completed reviews per task before it goes to needs-you

# The note rebase.py attaches to the `resume-request` it emits itself (not a human resume).
AUTO_REBASE_MARK = "no longer rebases cleanly"


def _data(e: object) -> dict:
    d = e.get("data") if isinstance(e, dict) else None
    return d if isinstance(d, dict) else {}


def is_human_resume(e: object) -> bool:
    return (isinstance(e, dict) and e.get("kind") == "resume-request"
            and AUTO_REBASE_MARK not in str(_data(e).get("note") or ""))


def is_review(e: object) -> bool:
    return (isinstance(e, dict) and e.get("kind") == "review"
            and _data(e).get("outcome") == "reviewed")


def review_stats(events: list[dict] | None) -> tuple[int, bool, bool]:
    """(rounds, over_cap_unresumed, resumed_past_cap) walking events in order.

    rounds: completed reviews. over_cap_unresumed: more than the cap of reviews with no
    human resume in between (reviews after a human resume are the human's choice).
    resumed_past_cap: rounds exceeded the cap and a human resume preceded an excess review."""
    total = since_resume = 0
    resume_seen = over = resumed = False
    for e in events or []:
        if is_human_resume(e):
            since_resume = 0
            resume_seen = True
        elif is_review(e):
            total += 1
            since_resume += 1
            if since_resume > MAX_REVIEW_ROUNDS:
                over = True
            if total > MAX_REVIEW_ROUNDS and resume_seen:
                resumed = True
    return total, over, resumed
