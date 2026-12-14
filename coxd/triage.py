"""needs_human triage: reason -> {retry, next_step, owner_only}, plus the one-shot auto-retry rules.

Only transient failures (worker-error, review-error) are retried, once, ~10 min
after entering needs_human. Everything else needs a person; the alert says what to do.
"""
from __future__ import annotations

import store

RETRY_DELAY_S = 600
AUTO_RETRY_EVENT = "auto-retry"
AUTO_RETRY_NOTE = ("Automatic retry (once): the previous attempt hit a transient error. "
                   "Run `git status` and `git log` to see what is already done, then "
                   "continue the task. Do not push.")
RETRY_TEXT = "retrying once automatically in ~10 min"

_GENERIC = {
    "retry": False,
    "owner_only": False,
    "next_step": (
        "Open the task on the board, read the latest events, "
        "then resume with a note or archive it."
    ),
}

TRIAGE: dict[str, dict] = {
    "worker-error": {
        "retry": True,
        "owner_only": False,
        "next_step": (
            "The model run errored; if the automatic retry fails, resume it "
            "with a note from the board."
        ),
    },
    "review-error": {
        "retry": True,
        "owner_only": False,
        "next_step": (
            "The reviewer call crashed; if the automatic retry fails, "
            "resume it from the board to re-run the review."
        ),
    },
    "worker-stalled": {
        "retry": False,
        "owner_only": False,
        "next_step": (
            "The worker made no change in its fix round or in a fresh session. "
            "Read the feedback and the branch on the board, then resume with a "
            "more specific note or finish the fix by hand."
        ),
    },
    "no-changes": {
        "retry": False,
        "owner_only": False,
        "next_step": (
            "The worker made no changes. Check the issue is still needed, "
            "then Resume with a note or Archive."
        ),
    },
    "merge-conflict": {
        "retry": False,
        "owner_only": True,
        "next_step": (
            "The branch still conflicts with the target branch after one automatic "
            "attempt. Open the task, then resolve the conflict by hand or Resume "
            "with a note, or Archive."
        ),
    },
    "gate-red": {
        "retry": False,
        "owner_only": False,
        "next_step": (
            "Read the failing gate step on the board, then resume with a "
            "note on how to fix it."
        ),
    },
    "review-findings": {
        "retry": False,
        "owner_only": False,
        "next_step": (
            "Read the review findings on the board, then resume with a note "
            "on which to fix."
        ),
    },
    "review-cap": {
        "retry": False,
        "owner_only": False,
        "next_step": (
            "Three review rounds did not converge. Read the open findings on the "
            "board, then fix by hand or resume with a note on which to address."
        ),
    },
    "push-rejected": {
        "retry": False,
        "owner_only": False,
        "next_step": (
            "Check the branch and remote permissions, fix the push problem, "
            "then resume the task."
        ),
    },
    "pr-error": {
        "retry": False,
        "owner_only": True,
        "next_step": (
            "Check that gh is authenticated and the branch is pushed, then "
            "resume to open the PR."
        ),
    },
    "pii-block": {
        "retry": False,
        "owner_only": False,
        "next_step": (
            "Check the flagged rule and location on the board. For `pr-body` or "
            "`commit:<i>`, reword that text (no long digit runs or URLs; write merge "
            "commits as `git merge -m \"Merge main into <branch>\" origin/main`). "
            "For `diff:<path>`, fix or remove the content in that file. "
            "Or add an allow entry."
        ),
    },
    "pii-scan-error": {
        "retry": False,
        "owner_only": False,
        "next_step": (
            "The PII scan itself failed; check the scanner setup, then "
            "resume the task."
        ),
    },
    "coxd-error": {
        "retry": False,
        "owner_only": False,
        "next_step": (
            "coxd hit an internal error; check the task's error event, then "
            "resume or retry it."
        ),
    },
    "orphaned-on-restart": {
        "retry": False,
        "owner_only": True,
        "next_step": (
            "coxd restarted with a PR already open; check the PR, then "
            "merge it, close it, or resume."
        ),
    },
    "stopped-by-user": {
        "retry": False,
        "owner_only": False,
        "next_step": (
            "You stopped this task; resume with a note when you want it to "
            "continue."
        ),
    },
}


def _norm_reason(reason: str | None) -> str:
    if not reason:
        return ""
    return reason.split(":", 1)[0].strip()


def triage(reason: str | None) -> dict:
    if not reason:
        return _GENERIC
    if reason in TRIAGE:
        return TRIAGE[reason]
    return TRIAGE.get(_norm_reason(reason), _GENERIC)


def owner_only(reason: str | None) -> bool:
    """True if this needs_human reason requires the owner (auth/merge decision)."""
    return bool(triage(reason)["owner_only"])


def retry_pending(task: dict, events: list[dict] | None = None) -> bool:
    """True if this task is eligible for (and has not yet used) its one auto-retry."""
    if task.get("state") != "needs_human" or task.get("pr_url"):
        return False
    if not triage(task.get("reason"))["retry"]:
        return False
    evs = store.events(task["id"]) if events is None else events
    return not any(e["kind"] == AUTO_RETRY_EVENT for e in evs)


def next_step_line(task: dict) -> str:
    """The plain-words line appended to alerts/digests for a needs_human task."""
    if retry_pending(task):
        return f"Next: {RETRY_TEXT}."
    line = triage(task.get("reason"))["next_step"]
    if task.get("reason") == "review-cap":
        titles = []
        for f in store.findings_of(task)[:5]:
            t = f.get("title") or f.get("summary") or f.get("message") or ""
            if isinstance(t, str) and t.strip():
                titles.append(t.strip()[:100])
        if titles:
            line += " Open: " + "; ".join(titles) + "."
    return line


def due(task: dict, now: float, events: list[dict] | None = None) -> bool:
    if not retry_pending(task, events):
        return False
    evs = store.events(task["id"]) if events is None else events
    # measure from when it entered needs_human, not `updated` (other setters bump that)
    entered = max((e["ts"] for e in evs if e["kind"] == "state"),
                  default=task.get("updated") or now)
    return now - entered >= RETRY_DELAY_S
