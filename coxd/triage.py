"""needs_human triage: reason -> {retry, next_step, owner_only}, plus the one-shot auto-retry rules.

Only transient failures (worker-error, review-error, gate-infra, and allow-listed
transient coxd-errors) are retried, once, ~10 min after entering needs_human.
Everything else needs a person; the alert says what to do.
"""
from __future__ import annotations

import math

import store

RETRY_DELAY_S = 600
AUTO_RETRY_EVENT = "auto-retry"
AUTO_RETRY_NOTE = ("Automatic retry (once): the previous attempt hit a transient error. "
                   "Run `git status` and `git log` to see what is already done, then "
                   "continue the task. Do not push.")
RETRY_TEXT = "retrying once automatically in ~10 min"
TRANSIENT_CODXD_ERRORS = (
    "database is locked",
    "Control request timeout: initialize",
)

LOGIN_ALERT_INTERVAL_S = 6 * 3600
LOGIN_NEEDLES = (
    "not logged in",
    "please run /login",
    "login expired",
    "authentication_error",
    "invalid api key",
    "oauth token has expired",
)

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
    "gate-infra": {
        "retry": True,
        "owner_only": False,
        "next_step": (
            "machine problem during the checks (permission / disk); it retries once; "
            "if it repeats, check the host"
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
            "Or add an allow entry. Your fix must remove the value; coxd squashes "
            "unpushed history before re-scanning."
        ),
    },
    "pii-block-pushed": {
        "retry": False,
        "owner_only": True,
        "next_step": (
            "The flagged value is in commits already pushed; needs owner OK to "
            "force-push (history already pushed)."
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
    "store-locked": {
        "retry": True,
        "owner_only": False,
        "next_step": (
            "The coxd database stayed locked past every retry, so this step stopped. "
            "It retries once automatically; if it stops again, resume it."
        ),
    },
    "coxd-error": {
        "retry": False,
        "owner_only": False,
        "next_step": (
            "coxd hit an internal error; retries once automatically if transient. "
            "Otherwise check the task's error event, then resume or retry it."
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


def _latest_error_text(evs: list[dict]) -> str:
    for e in reversed(evs):
        if e.get("kind") == "error":
            data = e.get("data")
            if isinstance(data, dict):
                err = data.get("error", "")
                return "" if err is None else str(err)
            return ""
    return ""


def _transient_coxd_error(evs: list[dict]) -> bool:
    text = _latest_error_text(evs).lower()
    return bool(text) and any(needle.lower() in text for needle in TRANSIENT_CODXD_ERRORS)


def current_attempt_events(evs: list[dict]) -> list[dict]:
    """Events of the current attempt only: those after the latest auto-retry event or
    the latest transition out of needs_human (a resume / re-queue / claim), whichever
    is later. Error events from an earlier run must not colour a new failure.
    (Errors recorded just before the current entry into needs_human still count: they
    follow the state event that started this attempt.)"""
    start = -1
    for i, e in enumerate(evs):
        kind = e.get("kind")
        if kind == AUTO_RETRY_EVENT:
            start = i
        elif kind == "state":
            data = e.get("data")
            if isinstance(data, dict) and data.get("state") != "needs_human":
                start = i
    return evs[start + 1:]


def is_login_failure(reason: str | None, events: list[dict] | None) -> bool:
    """True if the failure is an expired/missing Claude login (in the reason or the
    latest error event). These page once per LOGIN_ALERT_INTERVAL_S, not per task."""
    text = f"{reason or ''}\n{_latest_error_text(events or [])}".lower()
    if any(n in text for n in LOGIN_NEEDLES):
        return True
    return "401" in text and "auth" in text


def retry_pending(task: dict, events: list[dict] | None = None) -> bool:
    """True if this task is eligible for (and has not yet used) its one auto-retry."""
    if task.get("state") != "needs_human" or task.get("pr_url"):
        return False
    reason = task.get("reason")
    evs = store.events(task["id"]) if events is None else events
    retryable = triage(reason)["retry"] or (
        reason == "coxd-error" and _transient_coxd_error(evs)
    )
    if not retryable:
        return False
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


def _entered_ts(task: dict, now: float, events: list[dict] | None = None) -> float:
    evs = store.events(task["id"]) if events is None else events
    # measure from when it entered needs_human, not `updated` (other setters bump that)
    return max((e["ts"] for e in evs if e["kind"] == "state"),
               default=task.get("updated") or now)


def retry_in_s(task: dict, now: float, events: list[dict] | None = None) -> int | None:
    """Seconds until the one-shot auto-retry fires, or None if no retry is pending."""
    if not retry_pending(task, events):
        return None
    entered = _entered_ts(task, now, events)
    return max(1, math.ceil(RETRY_DELAY_S - (now - entered)))


def due(task: dict, now: float, events: list[dict] | None = None) -> bool:
    if task.get("state") != "needs_human" or task.get("pr_url"):
        return False
    evs = store.events(task["id"]) if events is None else events
    if not retry_pending(task, evs):
        return False
    return now - _entered_ts(task, now, evs) >= RETRY_DELAY_S
