"""Per-task timing derived from recorded `state` events. Pure: no I/O."""
from __future__ import annotations

import review_cap

_BUCKET = {
    "queued": "queued", "provisioning": "provision", "working": "implement",
    "gating": "gate", "fixing": "fix", "reviewing": "review", "shipping": "ship",
    "ci-watching": "ci", "waiting_quota": "paused", "needs_human": "human",
    "pr_ready": "human",
}
_WORKING = ("provision", "implement", "gate", "fix", "review", "ship")
_START_STATES = {"provisioning", "working", "gating", "fixing", "reviewing",
                 "shipping", "ci-watching"}
_FINISH_STATES = {"pr_ready", "needs_human", "landed"}
_IDLE_STATES = _FINISH_STATES | {"failed", "queued"}


def _state_of(ev: dict) -> str | None:
    d = ev.get("data")
    return d.get("state") if isinstance(d, dict) else None


# `queued` re-entries that continue the same run (quota pause, crash resume):
# they must not start a new attempt window.
_CONTINUE_REASONS = {"auto-resume-after-usage-limit", "auto-resume-on-restart"}


def _reason_of(ev: dict) -> str | None:
    d = ev.get("data")
    return d.get("reason") if isinstance(d, dict) else None


def derive(task: dict, events: list, now: float) -> dict:
    trip = [(float(e["ts"]), _state_of(e), _reason_of(e)) for e in events
            if e.get("kind") == "state" and _state_of(e) and e.get("ts") is not None]
    trip.sort(key=lambda x: x[0])
    states = [(ts, st) for ts, st, _ in trip]
    reasons = [r for _, _, r in trip]
    created = task.get("created")
    cur = task.get("state")

    buckets = {b: 0.0 for b in ("queued", "provision", "implement", "gate", "fix",
                                "review", "ship", "ci", "paused", "human")}
    for (ts, st), (nxt, _) in zip(states, states[1:], strict=False):
        b = _BUCKET.get(st or "")
        if b:
            buckets[b] += max(0.0, nxt - ts)

    # Only the latest attempt counts: look past the most recent `queued` entry,
    # never at `created` or an earlier attempt.
    last_q = next((i for i in range(len(states) - 1, -1, -1)
                   if states[i][1] == "queued"), None)
    # A fresh retry / human re-queue opens a new attempt; a continuation does not.
    attempt_q = next((i for i in range(len(states) - 1, -1, -1)
                      if states[i][1] == "queued"
                      and reasons[i] not in _CONTINUE_REASONS), None)
    a0 = attempt_q or 0
    queued_at = states[last_q][0] if cur == "queued" and last_q is not None else None
    if cur == "queued" and last_q is None:
        queued_at = created  # no queued event recorded yet
    started = next((ts for ts, st in states[a0:] if st in _START_STATES), None)
    if started is None and states and cur != "queued":
        started = states[a0][0]
    if started is None and cur != "queued":
        started = created  # legacy task with no recorded state events

    finished = None
    landed = None
    merge_wait = 0.0
    if cur == "landed":
        landed_i = next((i for i in range(len(states) - 1, -1, -1)
                         if states[i][1] == "landed"), None)
        if landed_i is not None:
            landed = states[landed_i][0]
            # Factory work ends at the last hand-off to a human before the merge;
            # fall back to the landed timestamp when there was none.
            fin_i = next((i for i in range(landed_i, a0 - 1, -1)
                          if states[i][1] in ("pr_ready", "needs_human")), None)
            finished = states[fin_i][0] if fin_i is not None else landed
            merge_wait = max(0.0, landed - finished)
            # The final hand-off -> landed segment is merge wait, not human wait.
            if fin_i is not None and fin_i + 1 == landed_i:
                buckets["human"] -= max(0.0, landed - finished)
    elif cur in _FINISH_STATES:
        attempt = states[a0:]
        finished = next((ts for ts, st in reversed(attempt) if st in _FINISH_STATES), None)

    in_progress = cur not in _IDLE_STATES
    wall = 0.0
    if started is not None:
        if finished is not None:
            end = finished
        elif in_progress:
            end = now
        else:
            end = states[-1][0] if states else started
        wall = max(0.0, end - started)

    gate_fixes = 0
    review_rounds, _, review_resumed = review_cap.review_stats(events)
    for e in events:
        d = e.get("data") if isinstance(e.get("data"), dict) else {}
        if e.get("kind") == "fix-trigger":
            if d.get("source") == "gate":
                gate_fixes += 1
    attempts = sum(1 for _, st in states if st == "queued")

    # The open (last) segment is excluded from buckets above, so a running task's
    # current-state time is added here to keep active_s growing with `now`.
    if states and in_progress:
        b = _BUCKET.get(states[-1][1] or "")
        if b and b != "human":
            buckets[b] += max(0.0, now - states[-1][0])

    return {
        "started_at": started, "queued_at": queued_at,
        "finished_at": finished, "landed_at": landed,
        "in_progress": in_progress, "wall_s": wall,
        "active_s": sum(buckets[b] for b in _WORKING),
        "paused_quota_s": buckets["paused"], "human_wait_s": buckets["human"],
        "ci_s": buckets["ci"], "merge_wait_s": merge_wait, "attempts": attempts,
        "gate_fixes": gate_fixes, "review_rounds": review_rounds,
        "review_cap": review_cap.MAX_REVIEW_ROUNDS, "review_resumed": review_resumed,
    }
