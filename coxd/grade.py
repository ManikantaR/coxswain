"""Pure outcome grading for a task: success / flawed / blocked / manual (or None while in flight).

Uses only data already in the store (task row + events); imports nothing from store."""
from __future__ import annotations

SUCCESS, FLAWED, BLOCKED, MANUAL = "success", "flawed", "blocked", "manual"
CLASSES = (SUCCESS, FLAWED, BLOCKED, MANUAL)
MAX_HUMAN_RESUMES = 1
MAX_REVIEW_ROUNDS = 2

# The note rebase.py attaches to the `resume-request` it emits itself (not a human resume).
_AUTO_REBASE_MARK = "no longer rebases cleanly"


def _data(e: object) -> dict:
    d = e.get("data") if isinstance(e, dict) else None
    return d if isinstance(d, dict) else {}


def human_resumes(events: list[dict]) -> int:
    n = 0
    for e in events or []:
        if isinstance(e, dict) and e.get("kind") == "resume-request":
            if _AUTO_REBASE_MARK in str(_data(e).get("note") or ""):
                continue
            n += 1
    return n


def review_rounds(events: list[dict]) -> int:
    return sum(1 for e in events or []
               if isinstance(e, dict) and e.get("kind") == "review"
               and _data(e).get("outcome") == "reviewed")


def _foreign_commits(events: list[dict]) -> bool:
    """True when the merge's `streak` event says a non-worker authored commits on the PR."""
    return any(isinstance(e, dict) and e.get("kind") == "streak"
               and _data(e).get("foreign_commits") is True for e in events or [])


def grade(task: dict, events: list[dict]) -> str | None:
    """Outcome class, or None while the task is still in flight.

    Precedence: manual (owner took over) > blocked > flawed > success."""
    state = task.get("state")
    events = events or []
    if state == "landed":
        if _foreign_commits(events):
            return MANUAL
        if (human_resumes(events) > MAX_HUMAN_RESUMES
                or review_rounds(events) > MAX_REVIEW_ROUNDS):
            return FLAWED
        return SUCCESS
    if state in ("needs_human", "failed"):
        # Owner archived a failed/parked task that had produced a PR (and it was not
        # superseded by coxd itself): the work was finished outside the crew.
        if (task.get("archived_at") and task.get("pr_url")
                and not any(isinstance(e, dict) and e.get("kind") == "superseded"
                            for e in events)):
            return MANUAL
        return BLOCKED
    return None
