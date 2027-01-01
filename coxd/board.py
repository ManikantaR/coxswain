"""The board — a STATELESS reader over coxd's SQLite store (DESIGN-V35).

Unlike the old dashboard (which tailed log files and could show fiction), this
reads the one truthful store. If it dies, coxd keeps running; restart it and the
db is the truth. Starlette + SSE (deps already pulled in by the Agent SDK).

Run from coxd/:  .venv/bin/python board.py   (COXD_HOME selects the store)
"""

from __future__ import annotations

import asyncio
import hmac
import json
import math
import os
import re
import secrets
import socket
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import agy_handoff
import agycompare
import agyusage
import autoarchive
import automerge
import ci_backpressure
import ci_parity
import decisions
import factory
import grade as grade_mod
import intake
import issue_counts
import pii_health
import quota
import registry
import review_actions
import scorecard
import spend
import stepspend
import store
import timeline
import timing as timing_mod
import triage

# Every dispatch brief in this project includes a line like
# "GitHub issue: https://github.com/<owner>/<repo>/issues/<n>" by convention —
# extract it so the board can link straight to the issue, not just show the title.
_ISSUE_URL_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/issues/(\d+)")
import uvicorn
from sse_starlette.sse import EventSourceResponse
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

STAGES = ["implement", "gate", "review", "merge"]
_STATE_STAGE = {"queued": 0, "provisioning": 0, "working": 0, "gating": 1,
                "fixing": 1, "reviewing": 2, "shipping": 3, "ci-watching": 3,
                "pr_ready": 3, "landed": 3, "waiting_quota": 1,
                "planning": 0, "waiting_agy": 0, "needs_choice": 2, "on_hold": 0}
_ACTIVE = {"planning", "provisioning", "working", "gating", "fixing", "reviewing", "shipping",
          "ci-watching"}
_NEEDS_YOU = {"needs_human", "needs_choice"}
# Terminal, resolved states eligible for silent age-based archiving — never
# pr_ready/needs_human, those always need a human look regardless of age.
_ARCHIVABLE = store.ARCHIVABLE
# Manual (explicit button/API) archiving is allowed from needs_human too — a
# human has already decided the task is dead (e.g. superseded, or its
# underlying issue closed via another path), so hiding it is a deliberate
# choice, not silent cleanup. pr_ready is excluded: close the PR instead.
# A queued or waiting_agy task may be archived too: it has not run on a worker yet
# (or is waiting for manual agy pickup), so archiving takes it out of play.
_MANUAL_ARCHIVABLE = _ARCHIVABLE | {"needs_human", "queued", "waiting_agy"}
_ARCHIVE_DAYS = store.ARCHIVE_DAYS


# Maps a needs_human `reason` to the stage it actually failed at — previously
# every needs_human task showed at "review" regardless of where it really failed
# (a worker-error during implement looked identical to a real review rejection).
_REASON_STAGE = {
    "worker-error": 0, "coxd-error": 0, "store-locked": 0, "no-changes": 0, "merge-conflict": 3,
    "gate-red": 1, "gate-infra": 1, "worker-stalled": 1,
    "review-error": 2, "review-findings": 2, "review-cap": 2, "empty-diff": 2,
    "push-rejected": 3, "pr-error": 3,
    "pii-block": 3, "pii-scan-error": 3, "pii-block-pushed": 3,
}


def _reason_stage(reason: str | None) -> int:
    if not reason:
        return 2  # unknown reason — review is the least-wrong default
    if reason.startswith("ci-red"):
        return 3
    return _REASON_STAGE.get(reason, 2)


def _stage(state: str, reason: str | None = None) -> dict:
    if state == "landed":
        return {"i": 3, "status": "done"}
    if state == "needs_human":
        return {"i": _reason_stage(reason), "status": "error"}
    return {"i": _STATE_STAGE.get(state, 0), "status": "active"}


AGY_STAGES = ["plan", "agy", "gate", "review", "pr"]
_AGY_SHIFT = {0: 1, 1: 2, 2: 3, 3: 4}  # claude-lane stage index -> agy-lane index


def _has_current_plan(evs: list[dict]) -> bool:
    """True when a `plan` event exists after the last agy `fix-round` (or any `plan`
    when there is none). Claude fix rounds (via != agy) write no new plan, so they
    don't reset it."""
    for e in reversed(evs):
        kind = e.get("kind")
        if kind == "plan":
            return True
        if kind == "fix-round":
            d = e.get("data") if isinstance(e.get("data"), dict) else {}
            if d.get("via") == "agy":
                return False
    return False


def _agy_stage(state: str, reason: str | None, has_plan: bool = False) -> dict:
    if state == "planning":
        return {"i": 0, "status": "active"}
    if state == "waiting_agy":
        return {"i": 1, "status": "active"}
    st = _stage(state, reason)
    if state in ("queued", "provisioning", "working"):  # picked up, not yet gating
        i = 1 if has_plan else 0
        return {"i": i, "status": "active" if st["status"] != "error" else "error"}
    return {"i": _AGY_SHIFT[st["i"]], "status": st["status"]}


def _agy_info(evs: list[dict]) -> dict:
    """Card facts for an agy-handoff task, derived from its events (read-only)."""
    cost_split = {"plan": 0.0, "implement": 0.0, "fix": 0.0, "review": 0.0}
    tokens = None
    models: dict[str, str] = {}
    pickup, waiting_since = None, None
    norm_evs: list[dict] = []
    for e in evs:
        d = e.get("data") if isinstance(e.get("data"), dict) else {}
        kind = e.get("kind")
        if kind == "state":
            st = d.get("state")
            waiting_since = e["ts"] if st == "waiting_agy" else None
            # stepspend.phased_results maps provisioning/working -> implement;
            # normalize waiting_agy so any result there counts as implement.
            norm_evs.append({"kind": "state", "data": {"state": "working"}}
                            if st == "waiting_agy" else e)
            continue
        if kind == "agy-pickup":
            pickup = {"sha": str(d.get("sha") or "")[:7], "ts": e["ts"]}
        if isinstance(d.get("agy_tokens"), int) and not isinstance(d.get("agy_tokens"), bool):
            tokens = d["agy_tokens"]
        norm_evs.append(e)
    for phase, e in stepspend.phased_results(norm_evs):
        d = e["data"]
        c = stepspend._num(d.get("cost"))
        if phase in cost_split:
            cost_split[phase] += c
        m = d.get("model")
        if isinstance(m, str) and m:
            if phase == "plan":
                models["0"] = stepspend.short_name(m)
            elif phase == "review":
                models["3"] = stepspend.short_name(m)
    return {
        "cost_split": cost_split,
        "claude_total": sum(cost_split.values()),
        "agy_tokens": tokens,
        "models": models,
        "pickup": pickup,
        "waiting_since": waiting_since,
    }


_STATE_SENTENCES: dict[str, str] = {
    "queued": "Queued",
    "provisioning": "Setting up workspace",
    "planning": "Writing plan",
    "waiting_agy": "Waiting for you to run agy",
    "working": "Implementing changes",
    "gating": "Running checks",
    "fixing": "Fixing issues",
    "reviewing": "Reviewing changes",
    "needs_choice": "Waiting for your choice",
    "shipping": "Opening pull request",
    "ci-watching": "Watching CI checks",
    "waiting_quota": "Paused: Claude usage limit",
    "on_hold": "On hold",
    "pr_ready": "Ready to merge",
    "landed": "Merged",
    "needs_human": "Needs your attention",
    "failed": "Failed",
    "running": "Running",
}

_STATUS_SENTENCES: dict[str, str] = {
    "agy-pickup": "Checking your push",
    "agy-head": "Checking your push",
    "agy-applied": "Loaded your push",
    "agy-claude-fix": "Queued for Claude to fix",
    "agy-claude-fix-done": "Claude finished fixing",
    "plan": "Plan written",
    "ci-watch": "Watching CI checks",
    "provision": "Workspace ready",
    "human-note": "Resuming with your note",
    "resume-request": "Resume requested",
    "worker-stalled": "Worker stalled without changes",
    "fresh-session": "Retrying in a fresh session",
    "deployed": "Deployed",
    "deploy-start": "Deploying",
    "greenlight": "Greenlight check finished",
    "pii-block": "Blocked by privacy check",
    "streak": "Merge streak updated",
    "post-landing-grade": "Post-landing grade recorded",
    "automerge-scheduled": "Auto-merge scheduled",
    "automerge-cancelled": "Auto-merge cancelled",
    "automerge-aborted": "Auto-merge aborted",
    "automerge-merged": "Auto-merged pull request",
    "automerge-failed": "Auto-merge failed",
}

REASON_SENTENCES: dict[str, str] = {
    "worker-stalled": (
        "The worker stopped making progress during the checks. "
        "Resume with a hint, or retry from scratch."
    ),
    "worker-error": (
        "The worker hit an error during implementation. "
        "Resume with a note, or retry from scratch."
    ),
    "review-error": "The review step hit an error. Resume to re-run the review.",
    "gate-red": (
        "One or more checks failed. Read the events and resume with a note on how to fix it."
    ),
    "gate-infra": (
        "Checks hit a machine error (permission or disk). "
        "It retries once automatically; if it repeats, check the host."
    ),
    "review-findings": (
        "The reviewer found issues to address. Read the findings and resume with a note."
    ),
    "review-cap": (
        "Three review rounds did not converge. Check the open findings and resume with guidance."
    ),
    "push-rejected": "Pushing the branch was rejected. Check branch permissions and resume.",
    "push-error": "Pushing the branch failed. Check remote access and resume.",
    "pr-error": "Opening the pull request failed. Check GitHub access and resume.",
    "pii-block": "The privacy scan flagged sensitive data. Check the events, fix it, and resume.",
    "pii-block-pushed": (
        "The privacy scan flagged data in commits already pushed (history already pushed). "
        "It needs the owner's OK to force-push."
    ),
    "pii-scan-error": (
        "The privacy scan could not complete. Check the scanner setup and resume."
    ),
    "store-locked": "The database was locked too long, so this step stopped. It retries once on its own; if it stops again, resume it.",
    "coxd-error": "An internal error interrupted this task. Check the events, then resume or retry.",
    "orphaned-on-restart": (
        "The service restarted while a pull request was already open. "
        "Check the pull request, then merge, close, or resume."
    ),
    "stopped-by-user": "Stopped by you. Resume with a note whenever you want it to continue.",
    "ci-red": "CI checks failed on the pull request. Check the failing run and resume with a note.",
    "plan-error": "Writing the plan failed. Resume with a note, or retry from scratch.",
    "agy-base-error": (
        "Preparing the handoff branch failed. Check the repository state and retry."
    ),
    "agy-push-error": "Pushing the handoff branch failed. Check remote access and retry.",
    "agy-fetch-error": (
        "Fetching the handoff branch failed. Check that the branch was pushed and retry."
    ),
    "empty-diff": (
        "The branch has no changes relative to the base branch. "
        "Check the branch and resume or archive."
    ),
    "human-resume": "Queued to resume with your note.",
    "agy-pickup": "Queued to check your pushed handoff branch.",
    "agy-replan": "Queued to update the plan after main moved.",
    "agy-claude-fix": "Queued for Claude to apply review fixes.",
    "superseded": "Not planned again: its issue is closed or a newer task covers it.",
    "archived-while-queued": "Removed from the queue by you before it started.",
    "stopped-while-queued": "Removed from the queue by you before it started.",
    "archived-while-waiting": "Removed by you while waiting for handoff.",
    "stopped-while-waiting": "Stopped by you while waiting for handoff.",
    "auto-rebase": "Rebasing onto the latest main branch.",
}

_GENERIC_REASON_SENTENCE = "This task needs your attention. Open events for details."

_STATE_STATUS_FALLBACK: dict[str, str] = {
    "pr_ready": "Checks and review passed. Ready for your merge.",
    "waiting_agy": "Waiting for you to run the command on your Mac.",
    "waiting_quota": "Paused due to Claude usage limit. It will resume automatically.",
    "needs_choice": "Review found items to fix. Choose how to proceed.",
    "on_hold": "On hold: paused by you. Press Continue when you are ready.",
    "landed": "Pull request merged.",
    "failed": "This task stopped without completing. Open events for details.",
    "needs_human": (
        "This task needs your attention. Open events for details, then resume or retry."
    ),
}


def reason_sentence(reason: str | None, state: str | None = None) -> str:
    """Translate a reason code and optional state into one plain-language sentence.
    Unknown codes fall back to a generic sentence and never echo the raw code."""
    r = reason.strip() if isinstance(reason, str) else ""
    if r:
        if r in REASON_SENTENCES:
            return REASON_SENTENCES[r]
        if r.startswith("ci-red"):
            return REASON_SENTENCES["ci-red"]
        if r.startswith("usage limit"):
            return _STATE_STATUS_FALLBACK["waiting_quota"]
        if r.startswith("run agy-next "):
            return _STATE_STATUS_FALLBACK["waiting_agy"]
        if r.startswith("merged as PR #"):
            return _STATE_STATUS_FALLBACK["landed"]
    if isinstance(state, str):
        if state in _STATE_STATUS_FALLBACK:
            return _STATE_STATUS_FALLBACK[state]
        if state in _STATE_SENTENCES:
            return f"{_STATE_SENTENCES[state]}."
    return _GENERIC_REASON_SENTENCE


def task_title(t: dict) -> str:
    """Return the task's title when non-empty after strip, else fall back to its id."""
    raw = t.get("title")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return str(t["id"])


def _superseded_by_pr(evs: list[dict] | None) -> str | None:
    if not evs:
        return None
    for e in reversed(evs):
        if e.get("kind") == "superseded" and isinstance(e.get("data"), dict):
            d = e["data"]
            by = d.get("by")
            if d.get("reason") == "issue-closed" and isinstance(by, str) and by.startswith("PR#"):
                return by
    return None


def _status_text(t: dict, last: str, evs: list[dict] | None = None) -> str:
    state = t.get("state")
    reason = t.get("reason")
    if state == "waiting_quota" and last.startswith("Paused:"):
        return last
    if state == "failed" and reason == "superseded":
        pr = _superseded_by_pr(evs)
        if pr:
            return f"Not planned again: its issue was closed by {pr}."
    if state in ("needs_human", "failed", "pr_ready", "waiting_agy", "needs_choice",
                 "waiting_quota", "landed", "on_hold"):
        return reason_sentence(reason, state)
    return last or reason_sentence(reason, state)


def _fmt_hhmm(ts) -> str | None:
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
        return None
    tz_name = os.environ.get("COXD_TZ", "America/New_York")
    try:
        z = ZoneInfo(tz_name)
    except Exception:
        z = ZoneInfo("UTC")
    try:
        return datetime.fromtimestamp(ts, z).strftime("%H:%M")
    except (OverflowError, OSError, ValueError):
        return None


def status_line(kind, data, state=None, *, fix_round: int | None = None) -> str:
    """Map an event kind + payload to a short plain-language sentence, or ''."""
    # Silent/internal kinds (rate_limit, created, result, config, tool, say) and
    # anything unknown or malformed return "".
    if not isinstance(kind, str) or not isinstance(data, dict):
        return ""
    if kind in _STATUS_SENTENCES:
        return _STATUS_SENTENCES[kind]
    if kind == "state":
        s = data.get("state") or state
        return _STATE_SENTENCES.get(s, "") if isinstance(s, str) else ""
    if kind == "agy-claude-fix-start":
        rnd = (fix_round if isinstance(fix_round, int) and not isinstance(fix_round, bool)
               and fix_round > 0 else data.get("round"))
        n = rnd if isinstance(rnd, int) and not isinstance(rnd, bool) and rnd > 0 else 1
        return f"Claude fixing review findings (round {n})"
    if kind == "waiting-quota":
        hhmm = _fmt_hhmm(data.get("resume_at"))
        return f"Paused: Claude usage limit, resumes {hhmm}" if hhmm else "Paused: Claude usage limit"
    if kind == "review":
        if data.get("outcome") == "review-error":
            return "Review error"
        verdict = data.get("verdict")
        if verdict == "approve":
            return "Review approved"
        if verdict == "fix":
            return "Review requested fixes"
        if verdict == "reject":
            return "Review rejected"
        return "Review finished"
    if kind == "review-cap":
        return f"Review cap reached ({data.get('cap', 3)}) — open findings need you"
    if kind == "autofix":
        return "Auto-fixed formatting/lint" if data.get("committed") else ""
    if kind == "ci-triage":
        outcome = data.get("outcome")
        if outcome in ("green", "flaky-cleared"):
            return "CI checks passed"
        if outcome == "needs_human":
            return "CI checks failed"
        return "CI checks finished"
    if kind == "fix-round":
        via = data.get("via")
        if via == "claude":
            return "Starting Claude fix round"
        if via == "agy":
            return "Sending fix round to agy"
        return "Starting fix round"
    if kind == "agy-error":
        return "Failed to push agy branch" if data.get("stage") == "push" else "Agy handoff error"
    if kind == "agy-status":
        action = data.get("action")
        if isinstance(action, str) and action.strip() and "{" not in action:
            return f"agy: {action.strip()}"
        return "Running agy"
    if kind == "agy-replan-skipped":
        return "Skipped re-plan while agy is running"
    if kind == "agy-salvaged":
        return "Merged agy work onto latest main"
    if kind == "gate-infra":
        sig = data.get("signature")
        return (
            f"Gate hit a machine error ({sig})"
            if isinstance(sig, str) and sig
            else "Gate hit a machine error"
        )
    if kind == "gate":
        passed = data.get("passed")
        if passed is True:
            return "Checks passed"
        if passed is False:
            failing = data.get("failing")
            return f"Check failed: {failing}" if isinstance(failing, str) and failing else "Checks failed"
        return "Checks finished"
    if kind == "ship":
        outcome = data.get("outcome")
        if outcome == "pr":
            return "Pull request opened"
        if outcome == "local":
            return "Changes ready on local branch"
        if outcome in ("pii-block", "pii-scan-error"):
            return "Blocked by privacy check"
        if outcome in ("push-error", "pr-error"):
            return "Failed to open pull request"
        return "Shipping finished"
    if kind == "fix-trigger":
        src = data.get("source")
        if src == "gate":
            return "Fixing failed check"
        if src == "review":
            return "Fixing review findings"
        return "Starting fix"
    if kind == "error":
        return "Stopped by user" if data.get("error") == "stopped by user" else "Task failed"
    if kind == "info":
        note = str(data.get("note") or "")
        if "usage window reset" in note:
            return "Usage window reset — resuming"
        if "auto-resume" in note:
            return "Auto-resuming after restart"
        if "auto-retry" in note:
            return "Auto-retrying after restart"
        return ""
    return ""


def _deploy_commit_times(evs: list[dict]) -> list[float]:
    """For each successful `deployed` event, the time its commit was pinned: the `ts` of the
    preceding `deploy-start` (landed.py resolves the sha there). Deploys run for minutes, so the
    `deployed` ts alone would wrongly cover a task merged while the deploy was in flight. Falls
    back to the `deployed` ts when no deploy-start precedes it (older events)."""
    out: list[float] = []
    start: float | None = None
    for e in evs:
        if e.get("ts") is None:
            continue
        k = e.get("kind")
        if k == "deploy-start":
            start = float(e["ts"])
        elif k == "deployed":
            ts = float(e["ts"])
            out.append(min(start, ts) if start is not None else ts)
            start = None
    return out


def _last_status(evs: list[dict], state: str | None = None) -> str:
    """Most recent non-empty plain-language status across `evs`, or ''."""
    for idx in range(len(evs) - 1, -1, -1):
        e = evs[idx]
        kind = e.get("kind")
        fix_round = (sum(1 for prev in evs[:idx] if prev.get("kind") == "fix-round")
                     if kind == "agy-claude-fix-start" else None)
        line = status_line(kind, e.get("data"), state=state, fix_round=fix_round)
        if line:
            return line
    return ""


PLAN_CLAUDE_STAGES = ["plan", "implement", "gate", "review", "merge"]


def _plan_claude_stage(state: str, reason: str | None) -> dict:
    """Stage for a Claude-lane card that ran plan_first: plan is step 0, the rest shift +1.
    (Not _agy_stage: that treats waiting_agy/queued as agy-only states.)"""
    if state == "planning":
        return {"i": 0, "status": "active"}
    st = _stage(state, reason)
    return {"i": st["i"] + 1, "status": st["status"]}


def _plan_info(evs: list[dict], state: str) -> dict | None:
    """Plan-step facts for a Claude-lane task, or None when no plan ran (read-only).

    Plan ran = a `plan` event exists or the task is in `planning` now."""
    phase, plan_ev, model, run_cost = None, None, None, 0.0
    cfg_model = None
    for e in evs:
        d = e.get("data") if isinstance(e.get("data"), dict) else {}
        if e["kind"] == "state":
            phase = d.get("state")
        elif e["kind"] == "config":
            if isinstance(d.get("planner_model"), str) and d["planner_model"]:
                cfg_model = d["planner_model"]
        elif e["kind"] == "plan":
            plan_ev = d
        elif e["kind"] == "result" and phase == "planning":
            run_cost += stepspend._num(d.get("cost"))
            if isinstance(d.get("model"), str) and d["model"]:
                model = d["model"]
    if plan_ev is None and state != "planning":
        return None
    md = plan_ev.get("plan_md") if plan_ev else None
    cost = stepspend._num(plan_ev.get("cost")) if plan_ev and "cost" in plan_ev else run_cost
    m = model or cfg_model
    return {"plan_md": md if isinstance(md, str) and md else None, "plan_cost": cost,
            "plan_model": stepspend.short_name(m) if m else None}


def _plan_claude_models(evs: list[dict], plan_model: str | None) -> dict[str, str]:
    """Stage models for the 5-step Claude card: implement 1, review 3, plan 0.
    Plan-phase results are excluded so the planner never shows as the implementer."""
    out: dict[str, str] = {}
    for phase, e in stepspend.phased_results(evs):
        m = e["data"].get("model")
        if phase != "plan" and isinstance(m, str) and m:
            out["3" if phase == "review" else "1"] = stepspend.short_name(m)
    if plan_model:
        out["0"] = plan_model
    return out


_is_archived = store.is_archived


def _is_active_task(t: dict, arch: bool | None = None) -> bool:
    """True if the task is non-archived and in a running (`_ACTIVE`) state."""
    if arch is None:
        arch = _is_archived(t)
    return not arch and t["state"] in _ACTIVE


def _active_count(tasks: list[dict] | None = None) -> int:
    """Count of non-archived tasks currently in an active running state.

    Shared by `_tasks_payload()["active"]`, `_factory_payload()["active_count"]`,
    and `api_restart` so deploy tooling and the board always agree.
    """
    if tasks is None:
        tasks = store.list_tasks()
    return sum(1 for t in tasks if _is_active_task(t))


_DEPLOY_CACHE: dict[str, tuple[float, bool]] = {}
_DEPLOY_CACHE_TTL_S = 30.0


def _repo_has_deploy(repo: str) -> bool:
    """Does this repo have a deploy command configured? Cached briefly so a board
    full of tasks doesn't re-read the same registry file N times, but expires so a
    newly enabled deploy shows its button without restarting coxd."""
    hit = _DEPLOY_CACHE.get(repo)
    if hit is None or time.time() - hit[0] > _DEPLOY_CACHE_TTL_S:
        has = bool(((registry.load(repo) or {}).get("deploy") or {}).get("command"))
        _DEPLOY_CACHE[repo] = (time.time(), has)
    return _DEPLOY_CACHE[repo][1]


_SEV_CHIP = {"high": "critical", "med": "major", "low": "minor"}


def _last_claude_fix_cost(evs: list[dict]) -> float | None:
    """What the last Claude fix round cost (about), from its step spend; None if never."""
    for e in reversed(evs):
        if e["kind"] == "agy-claude-fix-done" and (e.get("data") or {}).get("cost") is not None:
            return float(e["data"]["cost"])
    return None


def auto_fixed_count(evs: list[dict]) -> int:
    """Review findings the loop sent to the worker without paging the owner."""
    n = 0
    for e in evs:
        if e.get("kind") == "auto-fix":
            c = (e.get("data") or {}).get("count")
            n += c if isinstance(c, int) and c > 0 else 0
    return n


def _choice_payload(t: dict, evs: list[dict]) -> dict:
    used = sum(1 for e in evs if e["kind"] == "fix-round")
    capped = used >= agy_handoff.MAX_FIX_ROUNDS
    findings = [{"severity": _SEV_CHIP.get(str(f.get("severity")), "minor"),
                 "summary": str(f.get("summary") or ""), "file": f.get("file"),
                 "line": f.get("line"),
                 "action": f.get("action") if f.get("action") in review_actions.VALID
                 else review_actions.ASK_USER}
                for f in store.findings_of(t)]
    order = ("critical", "major", "minor")
    findings.sort(key=lambda f: order.index(f["severity"]))
    return {"findings": findings, "round": used + 1, "capped": capped,
            "cap_reason": f"fix-round cap ({agy_handoff.MAX_FIX_ROUNDS}) reached" if capped else None,
            "claude_cost": _last_claude_fix_cost(evs),
            "send_enabled": agy_handoff.send_enabled(t["repo"])}


def _agy_status_view(t: dict, info: dict | None) -> dict | None:
    """Latest script-reported status, only while waiting_agy and from this round."""
    st = _AGY_STATUS.get(t["id"])
    if not info or t["state"] != "waiting_agy" or not st:
        return None
    if st["ts"] < (info.get("waiting_since") or 0):
        return None  # left over from an earlier round
    return st


# The agy queue rows live in agy_handoff (filled by the supervisor's refresh loop, which is
# the only place that calls GitHub); GET handlers only ever read this cache.
_AGY_QUEUE_LOCK = agy_handoff.QUEUE_LOCK
_AGY_QUEUE_CACHE = agy_handoff.QUEUE_CACHE


def _reset_agy_queue_cache() -> None:
    with _AGY_QUEUE_LOCK:
        _AGY_QUEUE_CACHE.clear()


def _agy_queue_cached() -> list[dict]:
    """Cache read only — never calls gh or the store, so it is safe on the event loop.
    [] until the supervisor's first refresh."""
    return agy_handoff.cached_queue()[1]


def _agy_wait_text(blocked_by: list[str] | tuple[str, ...] | None) -> str:
    items = [str(x) for x in (blocked_by or ()) if x]
    return f"waits for {', '.join(items)} to merge" if items else "waiting to merge"


def _agy_queue_view(rows: list[dict]) -> dict:
    """Split queue rows into ready and waiting lists for the board Next-Up strip."""
    ready: list[dict] = []
    waiting: list[dict] = []
    for r in rows:
        if r.get("status") == "ready":
            ready.append({
                "id": r["id"],
                "repo": r.get("repo"),
                "issue": r.get("issue"),
                "title": r.get("title") or "",
                "cmd": r["cmd"],
                "model": r.get("model"),
                "files_count": len(r.get("files") or ()),
            })
        else:
            waiting.append({
                "id": r["id"],
                "repo": r.get("repo"),
                "issue": r.get("issue"),
                "title": r.get("title") or "",
                "blocked_by": list(r.get("blocked_by") or ()),
            })
    return {"ready": ready, "waiting": waiting}


def _stall_minutes() -> int:
    """Return idle threshold in minutes before flagging an active task stalled (0 = off)."""
    raw = os.environ.get("COXD_STALL_MINUTES")
    if raw is None:
        return 45
    try:
        val = int(raw.strip())
    except ValueError:
        return 45
    return 45 if val < 0 else val


def _stall_info(t: dict, evs: list[dict], now: float, arch: bool) -> tuple[bool, int | None]:
    """Return (stalled, idle_minutes) for a task without mutating state."""
    if arch or t["state"] not in _ACTIVE:
        return (False, None)
    if ci_backpressure.is_waiting(t["id"]):
        return (False, None)  # parked at the CI hold: waiting by design, never "stalled"
    threshold = _stall_minutes()
    if threshold == 0:
        return (False, None)
    last_ts = max(
        (float(e["ts"]) for e in evs if e.get("ts") is not None),
        default=None,
    ) if evs else None
    if last_ts is None:
        last_ts = store.last_event_ts(t["id"])
    if last_ts is None:
        last_ts = t.get("updated") or t.get("created")
    if last_ts is None:
        return (False, None)
    idle = now - float(last_ts)
    if idle >= threshold * 60:
        return (True, int(round(idle / 60)))
    return (False, None)


def _tasks_payload(show_archived: bool = False) -> dict:
    """Board payload: read-only (store + local files + the cached agy queue), never gh.
    Sync and CPU/disk heavy: async callers run it via asyncio.to_thread."""
    rows = []
    archived_count = 0
    now = time.time()
    with timing_mod.timed("payload.list_tasks", quiet=True):
        all_tasks = store.list_tasks()
    all_evs: list[list[dict]] = []
    all_lanes: list[str] = []
    evs_by_id: dict[str, list[dict]] = {}
    last_deploy: dict[str, float] = {}  # newest successful deploy's commit-pin time per repo, once per poll
    levels: dict[str, str] = {}  # one registry read per repo per poll
    budgets: dict[str, float] = {}  # one registry read per repo per poll
    parity: dict[str, dict | None] = {}  # gate-vs-CI check, once per repo per poll
    ci_holds = ci_backpressure.all_holds()  # in-memory; no gh call
    hold_by_slug = {h["slug"]: h for h in ci_holds}
    hold_by_repo: dict[str, dict | None] = {}  # one slug lookup per repo per poll
    q_rows = [r for r in _agy_queue_cached() if r.get("files")]
    q_by_id = {r["id"]: r for r in q_rows}
    with timing_mod.timed("payload.events", quiet=True):
        bulk_evs = store.events_for([t["id"] for t in all_tasks])
    t_rows = time.perf_counter()
    for t in all_tasks:
        evs = bulk_evs[t["id"]]
        all_evs.append(evs)  # month spend + scorecard count every task, archived or not
        all_lanes.append(stepspend.normalize_lane(t.get("lane")))
        evs_by_id[t["id"]] = evs
        for ts_val in _deploy_commit_times(evs):
            if t["repo"] not in last_deploy or ts_val > last_deploy[t["repo"]]:
                last_deploy[t["repo"]] = ts_val
    timing_mod.record("step", "payload.deploy_times", (time.perf_counter() - t_rows) * 1000.0,
                      quiet=True)
    t_rows = time.perf_counter()
    aa_hours = autoarchive.configured_hours()
    for t in all_tasks:
        evs = evs_by_id[t["id"]]
        arch = _is_archived(t)
        if arch:
            archived_count += 1
            if not show_archived:
                continue
        is_agy = t.get("lane") == "agy-handoff"
        info = _agy_info(evs) if is_agy else None
        pinfo = None if is_agy else _plan_info(evs, t["state"])
        issue_match = _ISSUE_URL_RE.search(t.get("brief") or "")
        if t["repo"] not in budgets:
            budgets[t["repo"]] = registry.task_budget(t["repo"])
        budget = budgets[t["repo"]]
        if t["repo"] not in parity:
            try:  # cached on workflow mtimes; a broken workflow must never break the board
                with timing_mod.timed("payload.ci_parity", quiet=True):
                    parity[t["repo"]] = ci_parity.cached(t["repo"], t.get("repo_path"),
                                                         registry.load(t["repo"]))
            except Exception:
                parity[t["repo"]] = None
        agy_cmd: str | None = None
        agy_wait: str | None = None
        if is_agy and t["state"] == "waiting_agy":
            qrow = q_by_id.get(t["id"])
            if qrow is None:
                agy_cmd = f"agy-next {t['id']}"
            elif qrow.get("status") == "blocked":
                agy_wait = _agy_wait_text(qrow.get("blocked_by"))
            else:
                agy_cmd = qrow.get("cmd") or f"agy-next {t['id']}"
        last_status = _last_status(evs, t["state"])
        timing = timeline.derive(t, evs, now)
        merged_at = (
            next(
                (
                    float(e["ts"])
                    for e in reversed(evs)
                    if e.get("kind") == "state"
                    and isinstance(e.get("data"), dict)
                    and e["data"].get("state") == "landed"
                    and e.get("ts") is not None
                ),
                None,
            )
            or timing.get("finished_at")
        ) if t["state"] == "landed" else None
        deployed_at = max(_deploy_commit_times(evs), default=None)
        repo_last_deploy = last_deploy.get(t["repo"])
        deployable = bool(
            t["state"] == "landed"
            and _repo_has_deploy(t["repo"])
            and (repo_last_deploy is None or (merged_at is not None and repo_last_deploy < merged_at))
        )
        archived_at = t.get("archived_at") or None
        archive_kind = "manual" if archived_at else ("auto" if arch else None)
        updated_ts = t["updated"] or t["created"] or 0
        stalled, idle_minutes = _stall_info(t, evs, now, arch)
        retry_s = None
        if not arch and t["state"] == "needs_human":
            retry_s = triage.retry_in_s(t, now, evs) if triage.retry_pending(t, evs) else None
            needs_kind = "auto-retry" if retry_s is not None else "owner"
        else:
            needs_kind = None
        ci_hold = None
        if hold_by_slug and not arch and (
                t["state"] == "queued" or ci_backpressure.is_waiting(t["id"])):
            if t["repo"] not in hold_by_repo:
                try:
                    hold_by_repo[t["repo"]] = hold_by_slug.get(
                        ci_backpressure.slug_for(t.get("repo_path")) or "")
                except Exception:  # noqa: BLE001 - display-only; fail open
                    hold_by_repo[t["repo"]] = None
            held = hold_by_repo[t["repo"]]
            ci_hold = held["text"] if held else None
        rows.append({
            "id": t["id"], "title": task_title(t), "repo": t["repo"],
            "state": t["state"], "reason": t["reason"],
            "status_text": ci_hold or _status_text(t, last_status, evs),
            "ci_hold": ci_hold,
            "cost": t["cost"], "budget": budget,
            "ci_parity": (lambda p: None if not p or p["ok"] else p)(parity[t["repo"]]),
            "over_budget": scorecard.over_budget(t["cost"], budget),
            "outcome": grade_mod.grade(t, evs),
            "pr_url": t["pr_url"],
            "stage": (_agy_stage(t["state"], t["reason"], _has_current_plan(evs)) if is_agy
                      else (_plan_claude_stage if pinfo else _stage)(t["state"], t["reason"])),
            "lane": "agy" if is_agy else "claude",
            "stages": AGY_STAGES if is_agy else PLAN_CLAUDE_STAGES if pinfo else None,
            "plan_md": t.get("plan_md") if is_agy else pinfo["plan_md"] if pinfo else None,
            "plan_cost": pinfo["plan_cost"] if pinfo else None,
            "claude_split": info["cost_split"] if info else None,
            "claude_total": info["claude_total"] if info else None,
            "agy_tokens": info["agy_tokens"] if info else None,
            "agy_pickup": info["pickup"] if info else None,
            "waiting_since": info["waiting_since"] if info else None,
            "active": _is_active_task(t, arch), "stalled": stalled, "idle_minutes": idle_minutes, "needs_you": not arch and t["state"] in _NEEDS_YOU,
            "held": t["state"] == "on_hold",
            "held_from": next((e["data"].get("from_state") for e in reversed(evs)
                               if e["kind"] == "held"), None) if t["state"] == "on_hold" else None,
            "run_only": bool(t.get("run_only")) and not arch,
            "needs_kind": needs_kind, "retry_in_s": retry_s,
            "issue_url": issue_match.group(0) if issue_match else None,
            "issue_num": int(issue_match.group(1)) if issue_match else None,
            "archivable": t["state"] in _MANUAL_ARCHIVABLE,
            "archived": arch,
            "archived_at": archived_at,
            "archive_kind": archive_kind,
            **({"archive_at_est": updated_ts + _ARCHIVE_DAYS * 86400}
               if archive_kind == "auto" else {}),
            "resumable": bool(t.get("session_id")),
            "agy_cmd": agy_cmd,
            "agy_wait": agy_wait,
            "agy_round": (sum(1 for e in evs if e["kind"] == "plan")
                          if is_agy else None),
            "agy_status": _agy_status_view(t, info),
            **({"agy_usage": agyusage.latest(evs)} if is_agy else {}),
            "choice": _choice_payload(t, evs) if t["state"] == "needs_choice" else None,
            "auto_fixed": auto_fixed_count(evs),
            "quota_wait_at": agy_handoff.quota_wait_at(t) if t.get("lane") == "agy-handoff" else None,
            # Deploy shows on a landed task with a deploy command not yet deployed after merge.
            "approve_auto": levels.setdefault(
                t["repo"], registry.merge_level(t["repo"])) == "proposed",
            "automerge_at": automerge.window_deadline(t, evs),
            "deployable": deployable,
            **({"merged_at": merged_at, "deployed_at": deployed_at,
                "last_deploy_at": repo_last_deploy,
                "auto_archive_at": autoarchive.auto_archive_at(t, evs, aa_hours)}
               if t["state"] == "landed" else {}),
            "last": last_status,
            "timing": timing,
            "models": (info["models"] if is_agy else
                       _plan_claude_models(evs, pinfo["plan_model"]) if pinfo else
                       {str(k): v for k, v in stepspend.stage_models(evs).items()}),
            "resume_at": t.get("resume_at"),
            "_updated": updated_ts,
        })
    # needs-you first, then active, then most-recently-updated first within each
    # tier — previously fell back to alphabetical-by-id, which isn't chronological
    # (task ids are name-slug prefixed, only suffixed with a timestamp).
    rows.sort(key=lambda r: (not r["needs_you"], not r["active"], -r["_updated"]))
    for r in rows:
        del r["_updated"]
    timing_mod.record("step", "payload.rows", (time.perf_counter() - t_rows) * 1000.0, quiet=True)
    tz = os.environ.get("COXD_TZ", "America/New_York")
    with timing_mod.timed("payload.spend", quiet=True):
        spend_now = spend.status()  # cost_ledger: the one authoritative month total
    t_agg = time.perf_counter()
    out = {"tasks": rows, "stages": STAGES, "ci_holds": ci_holds,
            "agy_queue": _agy_queue_view(q_rows),
            "tz": tz,
            "needs_you": sum(r["needs_you"] for r in rows),
            "needs_owner": sum(1 for r in rows if r["needs_you"] and r["needs_kind"] != "auto-retry"),
            "retrying_soon": sum(1 for r in rows if r["needs_kind"] == "auto-retry"),
            "active": sum(r["active"] for r in rows),
            "stalled": sum(r["stalled"] for r in rows),
            "archived": archived_count, "archive_days": _ARCHIVE_DAYS,
            "auto_archive_hours": aa_hours,
            "model_spend": stepspend.month_spend(all_evs, tz, now, ledger_total=spend_now["mtd"]),
            "agy_spend": agyusage.month(all_evs, tz, now),
            "phase_bars": {
                "month": stepspend.phase_spend(all_evs, stepspend.month_start(now, tz), lanes=all_lanes),
                "all_time": stepspend.phase_spend(all_evs, 0.0, lanes=all_lanes),
            },
            "scorecard": scorecard.build(all_tasks, evs_by_id, store.streaks()),
            "outcomes": scorecard.outcomes_by_month(all_tasks, evs_by_id, now, tz),
            "agy_compare": agycompare.build(all_tasks, evs_by_id),
            "cost_trend": scorecard.weekly_cost_per_landed(all_tasks, evs_by_id, now, tz, weeks=8),
            "factory": {**factory.status(), "run_only_count": store.run_only_count(),
                        "alerts_7d": store.notify_counts(7),
                        "health": health_payload()}, "intake": intake.status(), "pii": pii_health.pill(), "spend": spend_now,
            "usage_limits": _usage_limits_view(all_evs, now)}
    timing_mod.record("step", "payload.aggregates", (time.perf_counter() - t_agg) * 1000.0,
                      quiet=True)
    return out


def _usage_limits_view(all_evs: list[list[dict]], now: float) -> dict:
    try:
        ul = quota.usage_limits(now)
    except Exception:
        ul = None
    try:
        runs = agyusage.recent_runs(all_evs, now)
    except Exception:
        runs = {"five_hour": 0, "weekly": 0}
    base = ul if isinstance(ul, dict) else {}
    return {
        "claude": base.get("claude") or {},
        "agy": base.get("agy") or {},
        "agy_runs": runs,
    }


async def index(_: Request) -> HTMLResponse:
    return HTMLResponse(_HTML)


_PAYLOAD_TTL_S = 2.0
_PAYLOAD_LOCK = threading.Lock()  # single-flights the (slow) rebuild; waiters reuse its result
_PAYLOAD_MEMO: dict[bool, tuple[float, tuple, dict]] = {}  # show_archived -> (ts, stamp, payload)


def _memo_stamp() -> tuple:
    """Change marker for everything the payload reads from disk: the db (+WAL) and the
    small state files under the coxd home (registry entries, factory flag, pii, ...)."""
    parts: list = [_AGY_STATUS_GEN, store.data_stamp()]
    home = registry.home()
    for d in (home, home / "repos", home / "pii"):
        try:
            with os.scandir(d) as it:
                parts.append(sorted((e.name, e.stat().st_mtime_ns) for e in it if e.is_file()))
        except OSError:
            parts.append(None)
    return tuple(parts)


def _tasks_payload_memo(show_archived: bool = False) -> dict:
    """`_tasks_payload` memoized for a couple of seconds, so SSE clients and polling
    scripts share one build; any store write (db/WAL stamp) or the TTL invalidates.
    BLOCKING: call via asyncio.to_thread."""
    def fresh() -> dict | None:
        hit = _PAYLOAD_MEMO.get(show_archived)
        if hit and time.time() - hit[0] < _PAYLOAD_TTL_S and hit[1] == _memo_stamp():
            return hit[2]
        return None

    got = fresh()
    if got is not None:
        return got
    with _PAYLOAD_LOCK:
        got = fresh()
        if got is not None:
            return got
        stamp = _memo_stamp()  # taken BEFORE the build: a write mid-build re-invalidates
        payload = _tasks_payload(show_archived=show_archived)
        _PAYLOAD_MEMO[show_archived] = (time.time(), stamp, payload)
        return payload


async def api_tasks(req: Request) -> JSONResponse:
    return JSONResponse(await asyncio.to_thread(
        _tasks_payload_memo, req.query_params.get("all") == "1"))


async def api_events(req: Request) -> JSONResponse:
    tid = req.path_params["tid"]
    return JSONResponse({"events": [
        {"kind": e["kind"], "data": e["data"], "ts": e["ts"]}
        for e in store.events(tid)][-60:]})


async def api_task_plan(req: Request) -> JSONResponse:
    """Read-only: the Claude plan for an agy-handoff task (the human's own script reads it)."""
    tid = req.path_params["tid"]
    t = store.get_task(tid)
    if t is None or t.get("lane") != "agy-handoff":
        return JSONResponse({"error": "no such agy-handoff task"}, status_code=404)
    evs = [e for e in store.events(tid) if e["kind"] == "plan"]
    return JSONResponse({"task_id": tid, "repo": t["repo"],
                         "branch": f"coxd-agy/{tid}", "base_sha": t.get("base_sha"),
                         "round": len(evs), "plan_md": t.get("plan_md")})


async def api_agy_queue(_: Request) -> JSONResponse:
    """Ordered agy-handoff queue with file-overlap blocking status. Cache read only:
    the supervisor's refresh loop does the GitHub work (see agy_handoff.refresh_queue_cache)."""
    ts, rows = agy_handoff.cached_queue()
    n_ready = sum(1 for r in rows if r["status"] == "ready")
    n_blocked = len(rows) - n_ready
    return JSONResponse({"queue": rows, "ready": n_ready, "blocked": n_blocked,
                         "as_of": ts,
                         "stale": ts is None or time.time() - ts > agy_handoff.QUEUE_STALE_S})


# Live agy progress, posted by the human's own `agy-next` script. Display only: held in
# memory (lost on restart — the next post refills it), never used for a state transition.
_AGY_STATUS: dict[str, dict] = {}
_AGY_EVENT_AT: dict[str, float] = {}
_AGY_STATUS_GEN = 0  # bumped per post: in-memory only, so the payload memo's db stamp can't see it
AGY_EVENT_EVERY_S = 60
_AGY_STATUS_MAX_BODY = 4096
_AGY_ACTION_MAX = 120
_AGY_INT_MAX = {"step": 1_000_000, "elapsed_s": 7 * 86400, "tokens": 10_000_000_000}


def _agy_status_clean(body) -> tuple[dict | None, str]:
    if not isinstance(body, dict):
        return None, "body must be a JSON object"
    out: dict = {}
    for k, hi in _AGY_INT_MAX.items():
        v = body.get(k)
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= hi:
            return None, f"{k} must be an integer in 0..{hi}"
        out[k] = v
    a = body.get("action")
    if not isinstance(a, str) or not a.strip() or not a.isprintable():
        return None, "action must be a non-empty printable string"
    out["action"] = a.strip()[:_AGY_ACTION_MAX]
    return out, ""


async def api_task_agy_status(req: Request) -> JSONResponse:
    """The human's agy-next script reports one short progress line for the card."""
    global _AGY_STATUS_GEN
    tid = req.path_params["tid"]
    t = store.get_task(tid)
    if t is None or t.get("lane") != "agy-handoff":
        return JSONResponse({"error": "no such agy-handoff task"}, status_code=404)
    if t["state"] != "waiting_agy":
        return JSONResponse({"error": f"task is '{t['state']}', not waiting_agy"}, status_code=400)
    if req.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return JSONResponse({"error": "content-type must be application/json"}, status_code=415)
    raw = await req.body()
    if len(raw) > _AGY_STATUS_MAX_BODY:
        return JSONResponse({"error": "body too large"}, status_code=413)
    try:
        body = json.loads(raw)
    except ValueError:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    st, err = _agy_status_clean(body)
    if st is None:
        return JSONResponse({"error": err}, status_code=400)
    now = time.time()
    st["ts"] = now
    _AGY_STATUS[tid] = st
    _AGY_STATUS_GEN += 1
    if now - _AGY_EVENT_AT.get(tid, 0.0) >= AGY_EVENT_EVERY_S:
        _AGY_EVENT_AT[tid] = now
        store.append_event(tid, "agy-status", {k: st[k] for k in ("step", "action", "elapsed_s", "tokens")})
    return JSONResponse({"ok": True})


async def api_task_agy_usage(req: Request) -> JSONResponse:
    """The human's agy-next script posts final usage and duration once per publish."""
    tid = req.path_params["tid"]
    t = store.get_task(tid)
    if t is None or t.get("lane") != "agy-handoff":
        return JSONResponse({"error": "no such agy-handoff task"}, status_code=404)
    if req.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return JSONResponse({"error": "content-type must be application/json"}, status_code=415)
    raw = await req.body()
    if len(raw) > _AGY_STATUS_MAX_BODY:
        return JSONResponse({"error": "body too large"}, status_code=413)
    try:
        body = json.loads(raw)
    except ValueError:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    cleaned, err = agyusage.clean(body)
    if cleaned is None:
        return JSONResponse({"error": err}, status_code=400)
    store.append_event(tid, "agy-usage", cleaned)
    return JSONResponse({"ok": True})


async def api_agy_limits(req: Request) -> JSONResponse:
    """The human's agy-next script posts current agy 5 h and weekly remaining limits."""
    global _AGY_STATUS_GEN
    if req.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        return JSONResponse({"error": "content-type must be application/json"}, status_code=415)
    raw = await req.body()
    if len(raw) > _AGY_STATUS_MAX_BODY:
        return JSONResponse({"error": "body too large"}, status_code=413)
    try:
        body = json.loads(raw)
    except ValueError:
        return JSONResponse({"error": "invalid JSON"}, status_code=400)
    cleaned, err = agyusage.clean_limits(body)
    if cleaned is None:
        return JSONResponse({"error": err}, status_code=400)
    quota.note_agy_limits(cleaned, time.time())
    _AGY_STATUS_GEN += 1
    return JSONResponse({"ok": True})


async def api_task_choice(req: Request) -> JSONResponse:
    """needs_choice buttons: {"choice": "send"} (Send to agy) | {"choice": "claude"}
    (Let Claude fix). The next agy round / worker fix is queued; nothing runs here."""
    tid = req.path_params["tid"]
    try:
        body = await req.json()
    except ValueError:
        body = {}
    ok, err = agy_handoff.choose(tid, str((body or {}).get("choice") or ""))
    if not ok:
        code = 404 if err.startswith("no such") else 400
        return JSONResponse({"error": err}, status_code=code)
    return JSONResponse({"ok": True})


async def api_task_retry(req: Request) -> JSONResponse:
    """Re-queue a needs_human task from scratch — same as the manual `UPDATE tasks
    SET state='queued'` this board grew out of doing by hand. Only sane before any
    commit landed in the worktree (e.g. worker-error/auth-error); for a task with
    real committed work already, prefer /resume so the existing session's context
    isn't thrown away."""
    tid = req.path_params["tid"]
    t = store.get_task(tid)
    if not t:
        return JSONResponse({"error": "unknown task"}, status_code=404)
    if t["state"] != "needs_human":
        return JSONResponse({"error": f"cannot retry from state '{t['state']}'"}, status_code=400)
    store.set_state(tid, "queued", None)
    return JSONResponse({"ok": True})


def _agy_running_block(t: dict) -> JSONResponse | None:
    if t["state"] == "waiting_agy" and agy_handoff.agy_active(store.events(t["id"])):
        return JSONResponse(
            {"error": "agy is running this card on the owner's machine; stop it there first"},
            status_code=409,
        )
    return None


async def api_task_stop(req: Request) -> JSONResponse:
    """Cancel an in-flight task in place — the missing option before today (see
    2026-07-27: a mistaken /retry on a task that already had a green PR raced
    to completion and opened a duplicate PR, with no way to interrupt it short
    of merging the original PR first). Only valid while actually running;
    lands at needs_human/stopped-by-user, same unstick path (/resume) as any
    other needs_human task — whatever was already committed is not discarded."""
    tid = req.path_params["tid"]
    t = store.get_task(tid)
    if not t:
        return JSONResponse({"error": "unknown task"}, status_code=404)
    if t["state"] in ("queued", "waiting_agy"):  # not running on a worker: just dequeue
        if blocked := _agy_running_block(t):
            return blocked
        reason = "stopped-while-queued" if t["state"] == "queued" else "stopped-while-waiting"
        if not store.dequeue_task(tid, reason):
            return JSONResponse({"error": "task already started"}, status_code=409)
        await _cleanup_handoff_branch(t)
        return JSONResponse({"ok": True})
    if t["state"] not in _ACTIVE:
        return JSONResponse({"error": f"cannot stop from state '{t['state']}'"}, status_code=400)
    import supervisor
    if not supervisor.cancel(tid):
        return JSONResponse({"error": "task isn't actually running (already finishing?)"},
                            status_code=409)
    return JSONResponse({"ok": True})


_HOLD_REFUSALS = {
    "waiting_agy": "This task is waiting for you to run it on your Mac, so it cannot be held. "
                   "Use Stop to remove the card.",
    "pr_ready": "This task is ready for review, so it cannot be held. Merge or close the PR.",
    "needs_choice": "This task is waiting for your choice, so it cannot be held.",
    "on_hold": "This task is already on hold.",
    "landed": "This task is finished, so it cannot be held.",
    "failed": "This task is finished, so it cannot be held.",
}


async def api_task_hold(req: Request) -> JSONResponse:
    """Pause a task on purpose: it becomes `on_hold` — never dispatched, retried, alerted on
    or archived by age — until the human presses Continue.

    - queued / waiting_quota / needs_human: one atomic compare-and-set (`store.hold_task`),
      the same guard Stop uses, so a hold that races with dispatch either holds the task or
      gets a 409, never both. The old reason is remembered for Continue.
    - running: cancel it like Stop; the supervisor then saves uncommitted work as a local WIP
      commit (never pushed) and parks it on hold (`supervisor._finish_hold`).
    - anything else: a plain 400."""
    tid = req.path_params["tid"]
    t = store.get_task(tid)
    if not t:
        return JSONResponse({"error": "unknown task"}, status_code=404)
    state = t["state"]
    if state in store.HOLDABLE_PARKED:
        if store.hold_task(tid, (state,)) is None:
            return JSONResponse({"error": "task already started or changed state; try again"},
                                status_code=409)
        return JSONResponse({"ok": True, "held": True})
    if state in _ACTIVE:
        import supervisor
        supervisor._hold_requests.add(tid)  # BEFORE cancel(): the cancel handler reads it
        if not supervisor.cancel(tid):
            supervisor._hold_requests.discard(tid)
            return JSONResponse({"error": "task isn't actually running (already finishing?)"},
                                status_code=409)
        return JSONResponse({"ok": True, "held": True, "stopping": True})
    return JSONResponse({"error": _HOLD_REFUSALS.get(
        state, f"cannot hold a task in state '{state}'")}, status_code=400)


async def api_task_continue(req: Request) -> JSONResponse:
    """Take a held task off hold; no note needed. Where it goes depends on where it was held:
    - from the line (queued): back to queued with the SAME reason, so a pending resume note
      (human-resume) still applies;
    - while running: back in line — resumes the same session when there is one (a
      continue-note is recorded for it), else a fresh run;
    - from a usage-limit wait: back to waiting_quota at its old reset time (or right now if
      that has passed), so the normal release pass resumes it and the limit is respected;
    - from needs_human: back to needs_human with the old reason."""
    tid = req.path_params["tid"]
    t = store.get_task(tid)
    if not t:
        return JSONResponse({"error": "unknown task"}, status_code=404)
    if t["state"] != "on_hold":
        return JSONResponse({"error": f"cannot continue: the task is not on hold "
                                      f"(state '{t['state']}')"}, status_code=400)
    info = store.held_info(tid)
    origin = info.get("from_state")
    reason = info.get("from_reason")
    if origin == "needs_human":
        ok = store.continue_task(tid, "needs_human", reason)
    elif origin == "queued":
        ok = store.continue_task(tid, "queued", reason)
    elif origin == "waiting_quota":
        import time
        ra = info.get("resume_at")
        store.set_resume_at(tid, ra if isinstance(ra, (int, float)) and ra > time.time()
                            else time.time())  # inert while on_hold: only waiting_quota is scanned
        ok = store.continue_task(tid, "waiting_quota", reason)
        if not ok:
            store.set_resume_at(tid, None)
    else:  # held while running (or an unrecorded origin): back in line
        if t.get("session_id"):
            store.append_event(tid, "resume-request", {
                "note": "You were put on hold and are being continued. Run `git status` and "
                        "`git log` to see what is already done (uncommitted work may be in a "
                        "local WIP commit), then finish the task. Do not push the WIP commit "
                        "as is."})
            ok = store.continue_task(tid, "queued", HUMAN_RESUME)
        else:
            ok = store.continue_task(tid, "queued", None)
    if not ok:
        return JSONResponse({"error": "task is no longer on hold"}, status_code=409)
    return JSONResponse({"ok": True})


async def api_task_run_only(req: Request) -> JSONResponse:
    """"Run only this one": while the factory is OFF, let this one waiting task start anyway.

    The mark is stored on the task (it survives a restart) and the factory switch is never
    touched. The supervisor still applies the concurrency cap, the per-repo limit and the
    usage-limit wait. The mark stays through the task's own fix rounds and usage-limit
    waits and is cleared when it needs a person, is ready, finishes, or is held/stopped
    (all in `store`, in the same UPDATE as the state change).

    - queued: marked in place.
    - on_hold: marked and continued (back to where it was held). A task held out of
      needs_human has nothing to run: 400.
    409 while the factory is ON (the action is not offered then) or if the task moved on."""
    tid = req.path_params["tid"]
    t = store.get_task(tid)
    if not t:
        return JSONResponse({"error": "unknown task"}, status_code=404)
    if not factory.is_paused():
        return JSONResponse({"error": "The factory is on, so this task will start in its "
                                      "turn. Run only this one is for when it is off."},
                            status_code=409)
    if t["state"] not in store.RUN_ONLY_SETTABLE or store.is_archived(t):
        return JSONResponse({"error": f"cannot run only this one from state '{t['state']}'; "
                                      "it must be waiting or on hold"}, status_code=400)
    if t["state"] == "on_hold" and store.held_info(tid).get("from_state") == "needs_human":
        return JSONResponse({"error": "This task was held while it needed you, so it has "
                                      "nothing to run. Continue it and resume it with a note."},
                            status_code=400)
    if not store.set_run_only(tid):
        return JSONResponse({"error": "task changed state; try again"}, status_code=409)
    if t["state"] == "on_hold":
        resp = await api_task_continue(req)
        if resp.status_code != 200:
            store.clear_run_only(tid)
        return resp
    return JSONResponse({"ok": True, "run_only": True})


async def api_task_resume(req: Request) -> JSONResponse:
    """Resume the SAME worker session with a human-provided note, then re-run the
    shared gate->review->ship tail. For a needs_human or pr_ready task that already
    has real committed work — a targeted unstick, not a from-scratch retry. When the
    task has no prior session_id, fall back to queueing a fresh run (reason=None)
    while still recording the note so run_task includes it in the worker brief."""
    tid = req.path_params["tid"]
    body = await req.json()
    note = str(body.get("note") or "").strip()
    if not note:
        return JSONResponse({"error": "note is required"}, status_code=400)
    t = store.get_task(tid)
    if not t:
        return JSONResponse({"error": "unknown task"}, status_code=404)
    # pr_ready too: the lead's own review often finds something after coxd's reviewer
    # approved — the fix goes back to the same session and onto the same open PR.
    if t["state"] not in ("needs_human", "pr_ready"):
        return JSONResponse({"error": f"cannot resume from state '{t['state']}'"}, status_code=400)
    # Queue it for the supervisor instead of running it here: that way it respects
    # the concurrency cap, the factory switch and the usage-limit wait, Stop can cancel
    # it, and a crash lands at needs_human instead of leaving it stuck "active".
    store.append_event(tid, "resume-request", {"note": note})
    if not t["session_id"]:
        # No prior session to resume: queue a fresh run (same as /retry) so the
        # supervisor dispatches _run_one, which reads the recorded note into the brief.
        store.set_state(tid, "queued", None)
        return JSONResponse({"ok": True, "queued": True, "fresh": True})
    store.set_state(tid, "queued", HUMAN_RESUME)
    return JSONResponse({"ok": True, "queued": True})


async def api_task_release_quota(req: Request) -> JSONResponse:
    """"Try now" on a usage-limit park: set resume_at=now so the supervisor's normal
    release_due pass requeues the task. {"all": true} releases every parked task (they
    share one window). If the limit is still closed the task just re-parks."""
    tid = req.path_params["tid"]
    try:
        body = await req.json()
    except ValueError:
        body = {}
    t = store.get_task(tid)
    if not t:
        return JSONResponse({"error": "unknown task"}, status_code=404)
    if t["state"] != "waiting_quota":
        return JSONResponse({"error": f"cannot release from state '{t['state']}'"}, status_code=400)
    every = isinstance(body, dict) and body.get("all") is True
    import quota
    released = quota.release_now(None if every else tid)
    return JSONResponse({"ok": True, "released": released})


async def api_task_deploy(req: Request) -> JSONResponse:
    """Human-gated deploy: build + recreate this task's repo on the NAS at current
    main. coxd holds the Docker socket but only acts on this tap. Runs in a
    background thread; progress lands in the task's event feed + an AFK ping."""
    import landed
    res = landed.deploy_task_async(req.path_params["tid"])
    return JSONResponse(res, status_code=400 if res.get("error") else 200)


async def api_repo_approve_auto(req: Request) -> JSONResponse:
    """The ONLY path to merge_level=auto: the owner taps 'Approve auto-merge' on a
    repo whose streak earned a proposal."""
    repo = req.path_params["repo"]
    if not store.approve_auto_merge(repo):
        return JSONResponse({"error": "no pending auto-merge proposal for this repo"},
                            status_code=400)
    return JSONResponse({"ok": True, "merge_level": "auto"})


async def api_task_cancel_automerge(req: Request) -> JSONResponse:
    """Cancel an open auto-merge window for a pr_ready task; leaves it at pr_ready."""
    tid = req.path_params["tid"]
    ok, msg = automerge.cancel(tid)
    if not ok:
        code = 404 if msg == "unknown task" else 400
        return JSONResponse({"error": msg}, status_code=code)
    return JSONResponse({"ok": True})


async def _cleanup_handoff_branch(t: dict) -> None:
    """After a queued card is dequeued: drop its remote coxd-agy/<id> branch (best effort)."""
    try:
        await asyncio.to_thread(agy_handoff.delete_handoff_branch, t)
    except Exception as e:  # noqa: BLE001 - never fail the dequeue
        print(f"handoff branch cleanup failed for {t.get('id')}: {type(e).__name__}")


async def api_task_archive(req: Request) -> JSONResponse:
    tid = req.path_params["tid"]
    t = store.get_task(tid)
    if not t:
        return JSONResponse({"error": "unknown task"}, status_code=404)
    if t["state"] not in _MANUAL_ARCHIVABLE:
        msg = (
            "cannot archive from state 'pr_ready' — close the PR instead"
            if t["state"] == "pr_ready"
            else f"cannot archive from state '{t['state']}'"
        )
        return JSONResponse({"error": msg}, status_code=400)
    if t["state"] in ("queued", "waiting_agy"):  # leave play so it can never start
        if blocked := _agy_running_block(t):
            return blocked
        reason = "archived-while-queued" if t["state"] == "queued" else "archived-while-waiting"
        if not store.dequeue_task(tid, reason):
            return JSONResponse({"error": "task already started"}, status_code=409)
        await _cleanup_handoff_branch(t)
        return JSONResponse({"ok": True})
    store.archive_task(tid)
    return JSONResponse({"ok": True})


async def api_task_unarchive(req: Request) -> JSONResponse:
    tid = req.path_params["tid"]
    t = store.get_task(tid)
    if not t:
        return JSONResponse({"error": "unknown task"}, status_code=404)
    store.unarchive_task(tid)
    return JSONResponse({"ok": True})


def health_payload() -> dict:
    """Orchestrator health for the board panel and `/api/health` (the lead's heartbeat):
    restarts, last restart/crash, sqlite lock waits and give-ups. `warn` is true when any
    write gave up on a lock in the last 24 h."""
    h = store.health_summary()
    return {**h, "warn": h["lock_giveups_24h"] > 0}


async def api_health(_: Request) -> JSONResponse:
    return JSONResponse(await asyncio.to_thread(health_payload))


def _factory_payload() -> dict:
    import quota
    return {
        **factory.status(),
        "run_only_count": store.run_only_count(),
        "active_count": _active_count(),
        "quota_blocked_until": quota.blocked_until(),
        "host": os.environ.get("COXD_HOST_LABEL") or socket.gethostname(),
        "role": os.environ.get("COXD_ROLE") or "primary",
        "alerts_7d": store.notify_counts(7),
        "health": health_payload(),
    }


async def api_factory(req: Request) -> JSONResponse:
    """GET: is this instance's factory ON or OFF. POST {"paused": bool}: flip it.
    OFF starts nothing new; running tasks finish; the queue waits (see factory.py)."""
    if req.method == "GET":
        return JSONResponse(_factory_payload())
    try:
        body = await req.json()
    except ValueError:
        return JSONResponse({"error": "JSON body required"}, status_code=400)
    if not isinstance(body.get("paused"), bool):
        return JSONResponse({"error": "paused must be true or false"}, status_code=400)
    return JSONResponse(factory.set_paused(body["paused"]))


async def api_decisions(_: Request) -> JSONResponse:
    """GET: open human decisions across all repos, sorted oldest first."""
    items = await asyncio.to_thread(decisions.collect)
    return JSONResponse({"decisions": items, "count": len(items)})


async def api_restart(_: Request) -> JSONResponse:
    """Restart THIS supervisor process in place (os.execv — same PID, fresh code
    and fresh credentials from disk). Refuses while any task is active: an
    in-flight SDK session would be orphaned mid-call, exactly what happened
    tonight requiring a manual worktree inspection + re-queue afterward."""
    active = await asyncio.to_thread(_active_count)
    if active > 0:
        return JSONResponse(
            {"error": f"{active} task(s) still active — wait for them "
                      "to finish or they'll be orphaned mid-session"}, status_code=409)
    import os
    import sys
    os.environ["COXD_RESTART_REASON"] = "manual restart (board)"
    asyncio.get_event_loop().call_later(
        0.3, lambda: os.execv(sys.executable, [sys.executable] + sys.argv))
    return JSONResponse({"ok": True, "restarting": True})


async def sse(req: Request) -> EventSourceResponse:
    show_archived = req.query_params.get("all") == "1"

    async def gen():
        while True:
            payload = await asyncio.to_thread(_tasks_payload_memo, show_archived)
            yield {"data": json.dumps(payload)}
            await asyncio.sleep(2)
    return EventSourceResponse(gen())


async def api_timing(_: Request) -> JSONResponse:
    """Read-only: {label: {count, p50_ms, max_ms}} for requests (path:) and steps (step:)."""
    return JSONResponse(timing_mod.summary())


async def api_repos(_: Request) -> JSONResponse:
    import repos
    return JSONResponse({"repos": repos.list_repos()})


def _ci_payload(get_ci) -> dict:
    """The cached CI payload with each repo's back-pressure hold attached (`hold`)."""
    payload = get_ci()
    holds = {h["slug"]: h for h in ci_backpressure.all_holds()}
    repos_list = payload.get("repos") if isinstance(payload, dict) else None
    if not isinstance(repos_list, list):
        return payload
    # Copy: the cached payload is shared and must not be mutated from the request thread.
    return {**payload, "repos": [
        {**r, "hold": holds[r["slug"]]} if isinstance(r, dict) and r.get("slug") in holds else r
        for r in repos_list]}


async def api_ci(_: Request) -> JSONResponse:
    import ci_view
    payload = await asyncio.to_thread(_ci_payload, ci_view.get_ci)
    heavy = await asyncio.to_thread(ci_view.heavy_tests)
    return JSONResponse({**payload, "heavy_tests": heavy} if heavy else payload)


async def api_ci_cancel_run(req: Request) -> JSONResponse:
    """Cancel one waiting GitHub run. Owner/Origin/Host guarded by _GuardMiddleware (POST)."""
    import ci_view
    try:
        body = await req.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "Invalid request."}, status_code=400)
    code, out = await asyncio.to_thread(ci_view.cancel_run, body.get("slug"), body.get("run_id"))
    return JSONResponse(out, status_code=code)


async def api_issue_counts(_: Request) -> JSONResponse:
    """Cached open-issue counts per repo (read-only; the browser never calls GitHub)."""
    return JSONResponse(await asyncio.to_thread(issue_counts.payload))


async def api_issues(req: Request) -> JSONResponse:
    import repos
    out = repos.list_issues(req.query_params.get("repo", ""))
    return JSONResponse(out, status_code=400 if out.get("error") else 200)


async def api_dispatch(req: Request) -> JSONResponse:
    import dispatch
    import repos
    body = await req.json()
    repo = str(body.get("repo") or "").strip()
    if not repo:
        return JSONResponse({"error": "pick a repo"}, status_code=400)
    from pathlib import Path
    if not Path(repo).is_dir():
        return JSONResponse(
            {"error": f"not a repo path: {repo!r} — use the full path from /api/repos, not the short name"},
            status_code=400,
        )
    brief = str(body.get("brief") or "").strip()
    issue = str(body.get("issue") or "").strip()
    if issue:
        info = repos.resolve_issue(issue, repo)
        if info.get("error"):
            return JSONResponse(info, status_code=400)
        block = f"{info['title']}\n\n{info['body']}\n\nGitHub issue: {info['url']}".strip()
        brief = f"{brief}\n\n{block}".strip() if brief else block
    if not brief:
        return JSONResponse({"error": "provide a GitHub issue or a brief"}, status_code=400)
    try:
        tid = dispatch.dispatch(repo, brief)
    except Exception as e:  # noqa: BLE001 - surface dispatch failures to the UI
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=400)
    return JSONResponse({"id": tid})


MIN_RULE_SESSIONS = 2  # a suggestion needs evidence from >=2 distinct sessions


def _repo_path_for(name: str) -> str | None:
    """Clone path for a repo *name*: the clone-root listing, else the repo_path of
    its most recent task."""
    from pathlib import Path

    import repos
    for r in repos.list_repos():
        if r["name"] == name:
            return r["path"]
    for t in store.list_tasks():
        if t.get("repo") == name and t.get("repo_path") and Path(t["repo_path"]).is_dir():
            return t["repo_path"]
    return None


def agents_md_brief(rule: str, remove: bool = False, reason: str = "") -> str:
    import rules
    line = rules.agents_line(rule)
    if remove:
        return (
            "Edit `AGENTS.md` at the repo root: remove this retired rule and nothing else.\n\n"
            f"Remove the bullet `{line}` from the `{rules.AGENTS_HEADING}` section. If that "
            f"leaves the section empty, remove the heading too.\nReason it was retired: "
            f"{reason}\n\nOnly `AGENTS.md` may change."
        )
    return (
        "Edit `AGENTS.md` at the repo root (create it if missing) to add one captain-approved "
        "learned rule, and nothing else.\n\n"
        f"Under the `{rules.AGENTS_HEADING}` section (append the section at the end of the file "
        f"if it does not exist), add exactly this bullet if it is not already present:\n\n"
        f"{line}\n\nKeep the change idempotent and leave every other line untouched. "
        "Only `AGENTS.md` may change."
    )


def _rules_view(repos_: set[str]) -> dict:
    import rules
    return {r: rules.budget_status(r) for r in sorted(repos_) if r}


async def api_suggestions(_: Request) -> JSONResponse:
    """Pending machine-discovered candidate rules (issue #7) — session_miner.py
    writes these; the board is the only path that turns one into a durable rule
    (captain-gated, same trust boundary as the old manual promote_rule). A candidate
    is surfaced only with evidence from >=2 distinct sessions; each carries its token
    cost, and `rules` lists every repo's loaded rules with cost + over-budget flag."""
    import rules
    out = []
    for g in store.list_rule_suggestions(status="pending", min_sessions=MIN_RULE_SESSIONS):
        if rules.is_retired(g["repo"], g["text"]):
            continue
        g["tokens"] = rules.estimate_tokens(g["text"])
        out.append(g)
    repos_ = {g["repo"] for g in out} | set(rules.known_repos())
    return JSONResponse({"suggestions": out, "min_sessions": MIN_RULE_SESSIONS,
                         "rules": _rules_view(repos_)})


async def api_suggestion_approve(req: Request) -> JSONResponse:
    """Approve = a normal coxd task that edits the target repo's AGENTS.md (so the
    gate and review apply), plus the registry record that feeds future briefs."""
    import dispatch
    import rules
    sid = int(req.path_params["sid"])
    s = store.get_rule_suggestion(sid)
    if not s:
        return JSONResponse({"error": "unknown suggestion"}, status_code=404)
    if s["status"] != "pending":
        return JSONResponse({"error": f"already {s['status']}"}, status_code=400)
    if store.suggestion_sessions(s["repo"], s["text"]) < MIN_RULE_SESSIONS:
        return JSONResponse({"error": f"needs evidence from {MIN_RULE_SESSIONS}+ sessions"},
                            status_code=400)
    path = _repo_path_for(s["repo"])
    if not path:
        return JSONResponse({"error": f"no clone found for repo {s['repo']!r}"}, status_code=400)
    try:
        tid = dispatch.dispatch(path, agents_md_brief(s["text"]), title="Add learned rule to AGENTS.md")
    except Exception as e:  # noqa: BLE001 - surface dispatch failures to the UI
        return JSONResponse({"error": f"{type(e).__name__}: {e}"}, status_code=400)
    added = rules.add_rule(s["repo"], s["text"])
    store.decide_rule_suggestion(sid, "approved")
    return JSONResponse({"ok": True, "added": added, "task": tid})


async def api_rule_retire(req: Request) -> JSONResponse:
    """Retire a loaded rule (evidence it caused harm or is stale). A reason is
    required. Also opens a normal task removing it from the repo's AGENTS.md when a
    clone is known."""
    import dispatch
    import rules
    body = await req.json()
    repo = str(body.get("repo") or "").strip()
    rule = str(body.get("rule") or "").strip()
    reason = str(body.get("reason") or "").strip()
    if not repo or not rule:
        return JSONResponse({"error": "repo and rule are required"}, status_code=400)
    if not reason:
        return JSONResponse({"error": "a retire reason is required"}, status_code=400)
    if not rules.retire_rule(repo, rule, reason):
        return JSONResponse({"error": "no such loaded rule"}, status_code=404)
    tid = None
    path = _repo_path_for(repo)
    if path:
        try:
            tid = dispatch.dispatch(path, agents_md_brief(rule, remove=True, reason=reason),
                                    title="Retire learned rule from AGENTS.md")
        except Exception:  # noqa: BLE001 - registry retire already took effect
            tid = None
    return JSONResponse({"ok": True, "task": tid})


async def api_suggestion_reject(req: Request) -> JSONResponse:
    sid = int(req.path_params["sid"])
    s = store.get_rule_suggestion(sid)
    if not s:
        return JSONResponse({"error": "unknown suggestion"}, status_code=404)
    if s["status"] != "pending":
        return JSONResponse({"error": f"already {s['status']}"}, status_code=400)
    store.decide_rule_suggestion(sid, "rejected")
    return JSONResponse({"ok": True})


# ── PWA: installable board (add-to-home-screen, offline shell) ──────────────
_MANIFEST = json.dumps({
    "name": "coxd — coxswain", "short_name": "coxd", "start_url": "/",
    "display": "standalone", "background_color": "#0d1117", "theme_color": "#0d1117",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml",
               "purpose": "any maskable"}],
})
_ICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
    '<rect width="512" height="512" rx="96" fill="#0d1117"/>'
    '<g fill="none" stroke="#3b82f6" stroke-width="22">'
    '<circle cx="256" cy="256" r="120"/><circle cx="256" cy="256" r="46"/>'
    '<g stroke-width="26">'
    '<line x1="256" y1="70" x2="256" y2="170"/><line x1="256" y1="342" x2="256" y2="442"/>'
    '<line x1="70" y1="256" x2="170" y2="256"/><line x1="342" y1="256" x2="442" y2="256"/>'
    '<line x1="124" y1="124" x2="195" y2="195"/><line x1="317" y1="317" x2="388" y2="388"/>'
    '<line x1="388" y1="124" x2="317" y2="195"/><line x1="195" y1="317" x2="124" y2="388"/>'
    '</g></g></svg>'
)
# network-first shell so the board updates instantly; API + SSE always bypass cache (live).
_SW = (
    "const C='coxd-v2';"
    "self.addEventListener('install',e=>{self.skipWaiting();"
    "e.waitUntil(caches.open(C).then(c=>c.addAll(['/','/icon.svg','/manifest.webmanifest'])))});"
    "self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));"
    "self.addEventListener('fetch',e=>{const u=new URL(e.request.url);"
    "if(u.pathname.startsWith('/api')||u.pathname==='/events')return;"
    "e.respondWith(fetch(e.request).then(r=>{const cp=r.clone();"
    "caches.open(C).then(c=>c.put(e.request,cp));return r}).catch(()=>caches.match(e.request)))});"
)


async def manifest(_: Request) -> Response:
    return Response(_MANIFEST, media_type="application/manifest+json")


async def service_worker(_: Request) -> Response:
    return Response(_SW, media_type="text/javascript")


async def icon(_: Request) -> Response:
    return Response(_ICON, media_type="image/svg+xml")


_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
HUMAN_RESUME = "human-resume"  # queued by /resume; supervisor reads the note from events


def _allowed_hosts() -> set[str]:
    """Hostnames the board answers to: localhost, the host in COXD_BOARD_URL (the
    board's own public name, e.g. via Traefik), plus COXD_ALLOWED_HOSTS
    (comma-separated). Ports are ignored. No deployment hostname is hard-coded."""
    hosts = {"localhost", "127.0.0.1"}
    board_url = os.environ.get("COXD_BOARD_URL", "").strip()
    if board_url:
        hosts.add(_hostname(board_url))
    extra = os.environ.get("COXD_ALLOWED_HOSTS", "")
    hosts.update(h.strip().lower() for h in extra.split(",") if h.strip())
    return hosts


def _hostname(value: str) -> str:
    """'https://Coxd.Example:8791/x' or 'coxd.example:8791' → 'coxd.example'."""
    v = value.strip().lower()
    if "://" in v:
        v = v.split("://", 1)[1]
    v = v.split("/", 1)[0]
    if v.startswith("["):  # [::1]:8791
        return v.split("]", 1)[0] + "]"
    return v.rsplit(":", 1)[0] if v.count(":") == 1 else v


ADMIN_HEADER = "x-coxd-admin-token"      # local operator calls (root-only token file)
PROXY_HEADER = "x-coxd-proxy-secret"     # added by the Traefik middleware
USER_HEADER = "remote-user"              # set by the forward-auth service (Authelia)


def admin_token_path() -> str:
    return os.path.join(str(registry.home()), "admin.token")


def ensure_admin_token() -> str:
    """Return COXD_HOME/admin.token, creating it (mode 600) on first use. Workers run as
    another uid and a scratch COXD_HOME, so they cannot read it."""
    path = admin_token_path()
    try:
        with open(path) as f:
            tok = f.read().strip()
        if tok:
            return tok
    except FileNotFoundError:
        pass
    tok = secrets.token_urlsafe(32)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    try:
        os.link(tmp, path)  # atomic create-if-absent; loser reads the winner's token
    except FileExistsError:
        pass
    finally:
        os.unlink(tmp)
    with open(path) as f:
        return f.read().strip()


def _eq(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


def _owner_ok(headers: dict) -> bool:
    """COXD_OWNER_USER unset → True (unchanged). Otherwise a write needs either the
    local admin token, or the proxy secret AND the owner's Remote-User. No loopback
    exemption: workers share this container's network namespace."""
    owner = os.environ.get("COXD_OWNER_USER", "")
    if not owner:
        return True
    if _eq(headers.get(ADMIN_HEADER, ""), ensure_admin_token()):
        return True
    secret = os.environ.get("COXD_PROXY_SECRET", "")
    if not _eq(headers.get(PROXY_HEADER, ""), secret):
        return False  # fail closed, incl. secret unset
    return _eq(headers.get(USER_HEADER, ""), owner)


class _GuardMiddleware:
    """Refuse requests that a malicious web page could forge.

    The board has no login yet, so any page open in a LAN browser could POST to
    http://<nas>:8791/api/dispatch (a "simple" text/plain POST needs no CORS
    preflight) — and a dispatched brief runs an agent next to docker.sock. Two checks:
      - Host must be one of ours → defeats DNS rebinding.
      - On writes, a present Origin must be one of ours → defeats cross-site POSTs.
        (Browsers always send Origin on POST; curl/scripts send none and pass.)
    Real authentication comes later (Traefik forward-auth); this is the floor.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        allowed = _allowed_hosts()
        reason = None
        if _hostname(headers.get("host", "")) not in allowed:
            reason = "unknown host"
        elif scope.get("method", "GET") not in _SAFE_METHODS:
            origin = headers.get("origin")
            if origin is not None and _hostname(origin) not in allowed:
                reason = "cross-origin write"
            if reason is None and not _owner_ok(headers):
                reason = "owner login required"
        if reason:
            resp = JSONResponse({"error": f"forbidden: {reason}"}, status_code=403)
            return await resp(scope, receive, send)
        return await self.app(scope, receive, send)


_TASK_PATH_RE = re.compile(r"^/api/task/[^/]+(?=/|$)")
_REPO_PATH_RE = re.compile(r"^/api/repo/[^/]+(?=/|$)")
_SUGGESTION_PATH_RE = re.compile(r"^/api/suggestion/[^/]+(?=/|$)")


def _path_label(path: str) -> str:
    """Bounded label for a request path: ids collapsed so the timing summary can't grow."""
    path = _TASK_PATH_RE.sub("/api/task/{tid}", path)
    path = _REPO_PATH_RE.sub("/api/repo/{repo}", path)
    path = _SUGGESTION_PATH_RE.sub("/api/suggestion/{sid}", path)
    return path if path in _KNOWN_PATHS else "other"


class _TimingMiddleware:
    """One `timing path=<p> ms=<n>` log line + summary sample per HTTP request.
    Pure ASGI (no body buffering). /events is skipped: an SSE stream is open for hours."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("path") == "/events":
            return await self.app(scope, receive, send)
        t0 = time.perf_counter()
        try:
            return await self.app(scope, receive, send)
        finally:
            path = scope.get("path", "")
            timing_mod.record("path", _path_label(path), (time.perf_counter() - t0) * 1000.0)


app = Starlette(middleware=[Middleware(_TimingMiddleware), Middleware(_GuardMiddleware)], routes=[
    Route("/", index),
    Route("/manifest.webmanifest", manifest),
    Route("/sw.js", service_worker),
    Route("/icon.svg", icon),
    Route("/api/tasks", api_tasks),
    Route("/api/task/{tid}/events", api_events),
    Route("/api/repos", api_repos),
    Route("/api/ci", api_ci),
    Route("/api/ci/cancel-run", api_ci_cancel_run, methods=["POST"]),
    Route("/api/health", api_health),
    Route("/api/issues", api_issues),
    Route("/api/issue-counts", api_issue_counts),
    Route("/api/dispatch", api_dispatch, methods=["POST"]),
    Route("/api/task/{tid}/plan", api_task_plan),
    Route("/api/agy/queue", api_agy_queue),
    Route("/api/task/{tid}/retry", api_task_retry, methods=["POST"]),
    Route("/api/task/{tid}/agy-choice", api_task_choice, methods=["POST"]),
    Route("/api/task/{tid}/agy-status", api_task_agy_status, methods=["POST"]),
    Route("/api/task/{tid}/agy-usage", api_task_agy_usage, methods=["POST"]),
    Route("/api/agy-limits", api_agy_limits, methods=["POST"]),
    Route("/api/task/{tid}/stop", api_task_stop, methods=["POST"]),
    Route("/api/task/{tid}/hold", api_task_hold, methods=["POST"]),
    Route("/api/task/{tid}/run-only", api_task_run_only, methods=["POST"]),
    Route("/api/task/{tid}/continue", api_task_continue, methods=["POST"]),
    Route("/api/task/{tid}/resume", api_task_resume, methods=["POST"]),
    Route("/api/task/{tid}/release-quota", api_task_release_quota, methods=["POST"]),
    Route("/api/task/{tid}/deploy", api_task_deploy, methods=["POST"]),
    Route("/api/repo/{repo}/approve-auto-merge", api_repo_approve_auto, methods=["POST"]),
    Route("/api/task/{tid}/cancel-automerge", api_task_cancel_automerge, methods=["POST"]),
    Route("/api/task/{tid}/archive", api_task_archive, methods=["POST"]),
    Route("/api/task/{tid}/unarchive", api_task_unarchive, methods=["POST"]),
    Route("/api/restart", api_restart, methods=["POST"]),
    Route("/api/factory", api_factory, methods=["GET", "POST"]),
    Route("/api/decisions", api_decisions),
    Route("/api/suggestions", api_suggestions),
    Route("/api/suggestion/{sid}/approve", api_suggestion_approve, methods=["POST"]),
    Route("/api/suggestion/{sid}/reject", api_suggestion_reject, methods=["POST"]),
    Route("/api/rule/retire", api_rule_retire, methods=["POST"]),
    Route("/api/timing", api_timing),
    Route("/events", sse),
])
_KNOWN_PATHS = {getattr(r, "path", "") for r in app.routes}

_HTML = """<!doctype html><html><head><meta charset=utf-8><title>coxd</title>
<meta name=viewport content="width=device-width,initial-scale=1">
<meta name=theme-color content="#0d1117"><link rel=manifest href="/manifest.webmanifest">
<link rel=icon href="/icon.svg"><link rel=apple-touch-icon href="/icon.svg">
<meta name=apple-mobile-web-app-capable content=yes>
<meta name=apple-mobile-web-app-status-bar-style content=black-translucent>
<meta name=apple-mobile-web-app-title content=coxd>
<script>if('serviceWorker'in navigator)addEventListener('load',()=>navigator.serviceWorker.register('/sw.js').catch(()=>{}))</script>
<style>
:root{--bg:#0d1117;--panel:#161b22;--line:#2a3140;--fg:#e6edf3;--dim:#8b949e;--ok:#3fb950;--warn:#d29922;--bad:#f85149;--acc:#3b82f6}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,system-ui,sans-serif}
html{overflow-x:hidden}
header{position:sticky;top:0;z-index:20;height:52px;background:var(--bg);border-bottom:1px solid var(--line);padding:0 12px;display:flex;gap:8px;align-items:center;flex-wrap:nowrap;overflow:hidden}
header>*{flex:0 0 auto;white-space:nowrap;margin-top:0}header>.spacer{flex:1 1 0;min-width:0}
h1{font-size:15px;margin:0;min-width:0}.pill{font-size:12px;color:var(--dim);background:var(--panel);border:1px solid var(--line);border-radius:999px;padding:3px 10px}
.pill b{color:var(--fg)}.spacer{flex:1}#conn{color:var(--dim)}main{padding:16px;max-width:820px;margin:0 auto;display:grid;gap:8px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:12px;min-width:0}.card.needs{border-color:#5a4310}
.row{display:flex;gap:10px;align-items:center}.badge{font-size:11px;font-weight:600;padding:2px 8px;border-radius:6px;text-transform:uppercase}
.b-work{background:#10233b;color:#6cb6ff}.b-warn{background:#2a2110;color:var(--warn)}.b-ok{background:#0f2417;color:var(--ok)}.b-bad{background:#2b1213;color:var(--bad)}.b-arch{background:#222;color:#888}.was{font-size:11px;color:var(--dim)}
.tid{font-weight:600;word-break:break-all}.meta{color:var(--dim);font-size:12px;margin-top:2px}.last{font-size:12.5px;margin-top:6px;color:var(--fg);opacity:.85}
.ctop{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.cost{font-size:12px;color:var(--dim);margin-left:auto}
.ctitle{display:flex;align-items:flex-start;justify-content:space-between;gap:8px;width:100%;margin:6px 0 0;padding:4px 0;border:0;background:none;color:var(--fg);text-align:left;font-size:15px;font-weight:600;line-height:1.35;white-space:normal;word-break:break-word;overflow-wrap:anywhere}.ctitle:hover{color:#fff}.chev{flex:0 0 auto;color:var(--dim);font-size:13px;padding-top:2px}
.cprog{display:flex;align-items:center;gap:6px;margin-top:8px;font-size:12px;color:var(--dim);flex-wrap:wrap}.cdots{display:inline-flex;align-items:center;gap:4px}.cdot-s{width:8px;height:8px;border-radius:50%;background:var(--line);display:inline-block}.cdot-s.done{background:var(--ok)}.cdot-s.active{background:var(--acc)}.cdot-s.error{background:var(--bad)}
.stxt{font-size:13px;line-height:1.45;margin-top:6px;color:var(--fg);opacity:.9;overflow-wrap:anywhere}
.crow{display:flex;flex-wrap:wrap;gap:8px;align-items:center;min-width:0}.crow>*{margin-top:0}.cact{margin-top:10px}
.pbtn{display:inline-flex;align-items:center;justify-content:center;gap:6px;min-height:44px;padding:8px 14px;border-radius:8px;font-weight:600;font-size:14px;background:var(--acc);border:1px solid var(--acc);color:#fff;text-decoration:none;cursor:pointer;margin-top:0}.pbtn:hover{filter:brightness(1.08)}.pbtn[hidden]{display:none}
.gbtn{display:inline-flex;align-items:center;justify-content:center;gap:4px;min-height:40px;padding:6px 11px;border-radius:8px;font-size:13px;background:transparent;border:1px solid var(--line);color:var(--fg);cursor:pointer;margin-top:0;text-decoration:none}.gbtn:hover{background:#1c2333;border-color:#3d475c}
button:focus-visible,a:focus-visible,[role=menuitem]:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
.ovf{position:relative;display:inline-flex;align-items:center}.ovb{min-width:40px;min-height:40px;padding:6px 10px;background:transparent;border:1px solid var(--line);border-radius:8px;color:var(--fg);font-size:16px;line-height:1;margin-top:0}.ovb:hover{background:#1c2333}.ovm{position:absolute;right:0;top:calc(100% + 4px);z-index:35;min-width:190px;max-width:calc(100vw - 32px);background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:4px;box-shadow:0 8px 24px #000a;display:grid;gap:2px}.ovm[hidden]{display:none}.ovm [role=menuitem]{display:flex;align-items:center;width:100%;text-align:left;min-height:40px;padding:6px 10px;border:0;border-radius:6px;background:transparent;color:var(--fg);font-size:13px;margin-top:0;cursor:pointer}.ovm [role=menuitem]:hover,.ovm [role=menuitem]:focus-visible{background:#1c2333}.ovm [role=menuitem].danger{color:var(--bad)}.ovm [role=menuitem].danger:hover,.ovm [role=menuitem].danger:focus-visible{background:#2b1213}
.cdet{margin-top:12px;padding-top:12px;border-top:1px solid var(--line);display:grid;gap:10px;min-width:0}.cdet>*{min-width:0}.cdet[hidden]{display:none}
.vpipe{display:flex;flex-direction:row;align-items:flex-start;gap:4px;min-width:0;max-width:100%}.vpipe .vstep{display:flex;flex-direction:column;align-items:center;flex:0 0 auto;gap:2px;font-size:11px;text-transform:none;color:var(--dim);padding:4px 6px;border-radius:6px;cursor:pointer;text-align:center;min-width:0}.vpipe .vstep .dot{margin-bottom:2px;flex:0 0 auto}.vpipe .vstep .vlbl{font-weight:600;white-space:nowrap}.vpipe .vstep .vmodel,.vmodel{display:block;font-size:10px;color:var(--dim);white-space:nowrap}.vpipe .seg{flex:1 1 14px;height:2px;background:var(--line);min-width:10px;margin-top:15px;position:relative;overflow:hidden}
@media(max-width:600px){.vpipe{flex-wrap:wrap;row-gap:8px}.vpipe .seg{display:none}.vpipe .vstep{flex:1 1 28%;min-width:72px}}
.card.one{display:flex;align-items:center;gap:8px;min-height:40px;padding:8px 12px;flex-wrap:nowrap}.card.one .badge{flex:0 0 auto}.card.one .ctitle{flex:1 1 160px;min-width:0;margin:0;padding:4px 0;min-height:40px;align-items:center;font-size:14px;white-space:nowrap;overflow:hidden}.card.one .ctitle>span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}.card.one .meta,.card.one .gbtn,.card.one .ovf{flex:0 0 auto;margin-top:0;white-space:nowrap}.card.one .depmsg{font-size:12px;color:var(--dim)}.card.one .depmsg:empty{display:none}
@media(max-width:640px){.card.one{flex-wrap:wrap}.card.one .ctitle{flex:1 1 100%;order:2}.card.one .badge{order:1}.card.one .ovf{order:1;margin-left:auto}.card.one .meta{order:3}.card.one .depmsg{flex:1 1 100%;order:4}}
.rmore{justify-self:start;margin-top:2px}
.idrow{display:flex;align-items:center;gap:8px;flex-wrap:wrap}.slug{font-family:ui-monospace,monospace;font-size:12px;color:var(--dim);background:var(--bg);border:1px solid var(--line);border-radius:6px;padding:4px 8px;max-width:100%;overflow:hidden;text-overflow:ellipsis}.cidb{margin-top:0;padding:4px 10px;font-size:12px}
button.danger{background:#2b1213;border-color:#7a2628;color:var(--bad)}.spconf button.danger{background:#b3261e;border-color:#b3261e;color:#fff}.spmsg{font-size:12px;color:var(--dim)}
.agychoice ul{margin:6px 0;padding-left:18px}.chip{border-radius:8px;padding:1px 7px;font-size:11px;color:#fff;background:#888}.chip.sev-critical{background:#c0392b}.chip.sev-major{background:#d68910}.chip.sev-minor{background:#7f8c8d}.chip.budget{background:#b8860b;color:#fff}#hlthrow.warn .meta,#hlthrow.warn b{color:var(--warn)}.chip.warn{background:#2a2110;color:var(--warn);border:1px solid #5a4310}#pst{color:var(--warn);border-color:#5a4310}#pst[hidden]{display:none}.lane{border-radius:4px;padding:1px 6px;font-size:10px;font-weight:700;letter-spacing:.5px;color:#fff;background:#555}.lane.agy{background:#138d90}.agybox{border:1px solid #138d90;border-radius:8px;padding:8px 10px;margin-top:10px;display:flex;gap:8px;align-items:center;flex-wrap:wrap}.agybox code{flex:1 1 200px;min-width:0;overflow-x:auto;font-family:ui-monospace,monospace;font-size:13px;padding:6px 8px;background:#0006;border-radius:6px;margin:0;user-select:all}.agyplan{white-space:normal;max-height:300px;overflow:auto;padding:6px;border:1px solid #444;margin-top:6px;font-size:12px}.agyplan pre{background:#0006;padding:6px;overflow:auto}.agyc{font-size:15px;padding:10px 16px;flex:1}.agyc small{font-size:11px;opacity:.8}
#scwrap,#agycmp{min-width:0}
.acgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px;margin-top:8px}.acblk{background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:10px}.acblk h4{margin:0 0 6px;font-size:12px;text-transform:uppercase;color:var(--dim)}.actbl{width:100%;border-collapse:collapse;font-size:12px}.actbl th,.actbl td{padding:3px 6px;border-bottom:1px solid var(--line);text-align:right}.actbl th:first-child,.actbl td:first-child{text-align:left;color:var(--dim)}.acspark{display:inline-flex;gap:2px;vertical-align:middle}.acdot{display:inline-block;width:8px;height:8px;border-radius:2px}.acdot.ac-ok{background:var(--ok)}.acdot.ac-fix{background:var(--warn)}.acdot.ac-bad{background:var(--bad)}
.pill.oc{padding:0 8px;font-size:11px}.oc-success{color:#7ddc9a;border-color:#2e6b44}.oc-flawed{color:#e0b040;border-color:#7a5f1c}.oc-blocked{color:#e07070;border-color:#7a2f2f}.oc-manual{color:#6cb6ff;border-color:#2c5a86}.octbl td.ocu{color:var(--dim)}.sctbl{width:100%;border-collapse:collapse;font-size:12px;margin-top:8px}.sctbl th,.sctbl td{text-align:right;padding:4px 6px;border-bottom:1px solid var(--line)}.sctbl th:first-child,.sctbl td:first-child,.sctbl th:nth-child(2),.sctbl td:nth-child(2){text-align:left}.sctbl tr.sctot td{font-weight:600;border-top:2px solid var(--line)}
.pbar-row{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--dim);margin-top:4px}.pbar-lbl{min-width:130px}.pbar{display:flex;flex:1;height:8px;border-radius:4px;overflow:hidden;background:var(--bg);border:1px solid var(--line);max-width:260px}.pb-plan{background:#8957e5}.pb-implement{background:#3b82f6}.pb-fix{background:#d29922}.pb-review{background:#3fb950}.pbar-leg{display:flex;gap:10px;font-size:11px;color:var(--dim);margin-top:4px}.pbar-leg i{display:inline-block;width:8px;height:8px;border-radius:2px;margin-right:4px;vertical-align:middle}.spark{display:inline-flex;align-items:center;gap:6px;margin-left:10px;vertical-align:middle}.unk-lbl{border-bottom:1px dotted var(--dim);cursor:help}
.retryrow{display:flex;gap:6px;align-items:center;margin-top:8px;flex-wrap:wrap}.retryrow button{margin-top:0}.retryrow input{flex:1;min-width:160px;padding:5px 8px}.rsmsg{font-size:12px;color:var(--dim)}
.mdl{display:block;text-transform:none;font-size:10px;color:#8b949e}.pipe{display:flex;align-items:center;margin-top:10px}.step{display:flex;flex-direction:column;align-items:center;flex:0 0 auto;font-size:10px;text-transform:uppercase;color:#6e7681;cursor:pointer;padding:2px 4px;border-radius:6px;transition:background .15s}.step:hover{background:#1c2333}
.dot{width:22px;height:22px;border-radius:50%;border:1px solid var(--line);display:flex;align-items:center;justify-content:center;font-size:11px;margin-bottom:3px;transition:background .3s,border-color .3s,color .3s,transform .3s}
.step.done .dot{background:#0f2417;border-color:var(--ok);color:var(--ok);animation:pop .35s ease}.step.done{color:var(--ok)}
.step.active .dot{border-color:var(--acc);color:#6cb6ff;background:#10233b;animation:p 1.4s infinite}.step.active{color:#6cb6ff}
.step.error .dot{border-color:var(--bad);color:var(--bad);background:#2b1213;animation:shake .4s ease}.step.error{color:var(--bad)}
.seg{flex:1;height:2px;background:var(--line);min-width:14px;margin-top:11px;position:relative;overflow:hidden}
.seg.on::after{content:'';position:absolute;inset:0;background:var(--ok);animation:fill .5s ease forwards}
.card{animation:cardIn .25s ease}.card.flash{animation:flash 1s ease}
@keyframes p{0%{box-shadow:0 0 0 0 rgba(59,130,246,.5)}70%,100%{box-shadow:0 0 0 6px rgba(59,130,246,0)}}
@keyframes pop{0%{transform:scale(.6)}60%{transform:scale(1.15)}100%{transform:scale(1)}}
@keyframes shake{0%,100%{transform:translateX(0)}25%{transform:translateX(-3px)}75%{transform:translateX(3px)}}
@keyframes fill{from{transform:translateX(-100%)}to{transform:translateX(0)}}
@keyframes cardIn{from{opacity:0;transform:translateY(4px)}to{opacity:1;transform:translateY(0)}}
@keyframes flash{0%{background:#1c2b1c}100%{background:var(--panel)}}
button{font:inherit;cursor:pointer;border:1px solid var(--line);background:var(--panel);color:var(--fg);border-radius:8px;padding:5px 11px;margin-top:10px}
.feed{margin-top:10px;border-top:1px solid var(--line);padding-top:8px;font-family:ui-monospace,monospace;font-size:12px;color:var(--dim);white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word;display:none}
.feed.open{display:block}.empty{color:var(--dim);text-align:center;padding:40px}
#dp{border-bottom:1px solid var(--line);background:var(--panel)}.dform{max-width:820px;margin:0 auto;padding:14px 16px;display:grid;gap:8px}
input,select,textarea{font:inherit;background:var(--bg);color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:7px 10px;width:100%}
textarea{resize:vertical}.drow{display:flex;gap:8px}.drow input{flex:1}#dgo.go{background:var(--acc);border-color:var(--acc);color:#fff;font-weight:500}
#dmsg{font-size:13px;color:var(--dim);align-self:center}
#foff{background:#b3261e;color:#fff;font-weight:600;text-align:center;padding:6px;letter-spacing:.05em}#foff[hidden]{display:none}
#nextup{max-width:820px;margin:12px auto 0;padding:0 16px}#nextup[hidden]{display:none}.nup{background:var(--panel);border:2px solid #138d90;border-radius:12px;padding:12px 14px;display:grid;gap:8px}.nuprow{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.nuprow code{font-family:ui-monospace,monospace;font-size:13px;padding:4px 8px;background:#0006;border-radius:6px;user-select:all}.nuprow button{margin-top:0}
#board[hidden],#ciwrap[hidden]{display:none}.cisum{display:flex;gap:6px;flex-wrap:wrap;margin-top:8px}.cilist{margin-top:6px;display:grid;gap:4px;font-size:12.5px}.cihdr{font-size:11px;text-transform:uppercase;color:var(--dim);margin-top:10px}.cidot{display:inline-block;width:8px;height:8px;border-radius:50%;flex:0 0 auto}.cidot.idle{background:var(--ok)}.cidot.busy{background:var(--acc)}.cidot.off{background:var(--bad)}.cilnk{color:#6cb6ff;text-decoration:none}.cilnk:hover{text-decoration:underline}.civerd{font-weight:600}.cv-stuck{background:#2b1213;border-color:#7a2628;color:var(--bad)}.cv-busy{background:#10233b;border-color:#264c7a;color:#6cb6ff}.cv-ok{background:#0f2417;border-color:#1f4d2b;color:var(--ok)}.ciwait-amber{color:var(--warn);font-weight:600;font-size:12px}.ciwait-red{color:var(--bad);font-weight:600;font-size:12px}.cidet{margin-top:8px}.cidet>summary{cursor:pointer;font-size:12px;color:var(--dim);user-select:none}.cihosted{display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:12.5px}.cihosted>div{min-width:0}.cinote{font-size:12px;color:var(--warn);margin-top:6px}.cidim{font-size:12px;color:var(--dim,inherit);margin-top:6px;min-width:0;max-width:100%}.cidim>summary{cursor:pointer;user-select:none;overflow-wrap:anywhere}.cidim>div{margin-top:4px;overflow-wrap:anywhere}.cilist>.row{flex-wrap:wrap;min-width:0;overflow-wrap:anywhere}.cicancel,.ciconf button{min-height:44px;min-width:44px;padding:6px 12px;font-size:13px}.cicancel:focus-visible,.ciconf button:focus-visible{outline:2px solid var(--acc);outline-offset:2px}.cicmsg{font-size:12px;color:var(--dim);min-width:0;overflow-wrap:anywhere}.ciconf{display:flex;flex-wrap:wrap;gap:6px 10px;align-items:center;min-width:0;max-width:100%;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:8px}.ciconf>span{flex:1 1 100%;min-width:0;overflow-wrap:anywhere}.cicbtns{display:flex;flex-wrap:wrap;gap:8px}.ciconf button.go{background:#b3261e;border-color:#b3261e;color:#fff}.ciconf button:disabled,.cicancel:disabled{opacity:.6}
.offline{text-align:center;padding:40px 16px}.offline h2{margin:0 0 8px}
header>#hostchip{flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis}
.conn{display:inline-flex;align-items:center;gap:6px}.cdot{width:8px;height:8px;border-radius:50%;background:var(--dim);flex:0 0 auto}.conn.ok .cdot{background:var(--ok)}.conn.warn .cdot{background:var(--warn)}.conn.bad .cdot{background:var(--bad)}.conn.warn{color:var(--warn)}.conn.bad{color:var(--bad)}
#sysb{width:44px;height:44px;min-height:44px;padding:0;font-size:20px;line-height:1;border-radius:10px}
#uline{display:flex;flex-wrap:wrap;align-items:center;gap:6px 14px;width:100%;margin:0;border-bottom:1px solid var(--line);background:var(--panel);color:var(--dim);padding:6px 16px;font-size:12.5px}#uline[hidden]{display:none}.useg{display:inline-flex;align-items:center;gap:6px;flex:0 0 auto;max-width:100%;min-width:0}.ulbl{color:var(--fg);font-weight:600;white-space:nowrap;flex:0 0 auto}.ubar{flex:0 0 56px;height:7px;border-radius:999px;background:var(--bg);border:1px solid var(--line);overflow:hidden;display:inline-block}.ubar>i{display:block;height:100%;border-radius:999px}.ubar.u-ok>i{background:var(--ok)}.ubar.u-warn>i{background:var(--warn)}.ubar.u-bad>i{background:var(--bad)}.udash{flex:0 0 auto;color:var(--dim)}.utxt{min-width:0}.utxt>span{white-space:nowrap;display:inline-block}.utxt b{color:var(--fg)}.utxt.u-ok b{color:var(--ok)}.utxt.u-warn b{color:var(--warn)}.utxt.u-bad b{color:var(--bad)}
@media(max-width:1820px) and (min-width:700px){.useg{flex:1 1 calc(50% - 14px)}}
@media (max-width:699px){#uline{display:grid;grid-template-columns:auto 56px minmax(0,1fr);align-items:center;gap:6px 8px;padding:8px 12px}.useg{display:contents}.ubar{width:56px}.udash{text-align:center}.utxt{grid-column:2 / -1}.useg.u-unk .utxt{grid-column:3}.useg.u-runs .utxt{grid-column:2 / -1}}
#frow{display:flex;gap:8px;align-items:center;flex-wrap:wrap;max-width:820px;margin:0 auto;padding:8px 16px 0}#frow>*{margin-top:0}#frow button.pill{padding:3px 12px}#frow [hidden]{display:none}#sstrip{display:flex;flex-wrap:wrap;gap:6px;align-items:center;flex:1 1 100%;min-width:0}.sc{margin-top:0;white-space:nowrap;background:var(--panel);border:1px solid var(--line);border-radius:999px;color:var(--dim);padding:3px 10px;font-size:12.5px;cursor:pointer}.sc b{color:var(--fg)}.sc-warn{color:var(--warn);border-color:#5a4310}.sc-warn b{color:var(--warn)}.sc-ok{color:var(--ok);border-color:#1f4d2b}.sc-ok b{color:var(--ok)}.sc-work{color:#6cb6ff;border-color:#264c7a}.sc-work b{color:#6cb6ff}.sc[aria-pressed=true],#pst[aria-pressed=true]{background:#1f3a5a;color:#cfe6ff;border-color:#2c5a86}.sc[aria-pressed=true] b,#pst[aria-pressed=true] b{color:#fff}#lseg{display:inline-flex;border:1px solid var(--line);border-radius:999px;overflow:hidden}#lseg button{background:transparent;border:0;border-radius:0;color:var(--dim);padding:3px 12px;font-size:12.5px;cursor:pointer}#lseg button+button{border-left:1px solid var(--line)}#lseg button[aria-pressed=true],.rc[aria-pressed=true]{background:#1f3a5a;color:#cfe6ff}#rwrap{flex:1 1 100%;min-width:0}#rchips{display:flex;flex-wrap:nowrap;gap:6px;overflow-x:auto;scrollbar-width:none;padding-right:28px;-webkit-mask-image:linear-gradient(to right,#000 calc(100% - 28px),transparent);mask-image:linear-gradient(to right,#000 calc(100% - 28px),transparent)}#rchips::-webkit-scrollbar{display:none}#rchips:empty{display:none}.rc{flex:0 0 auto;white-space:nowrap;background:transparent;border:1px solid var(--line);border-radius:999px;color:var(--dim);padding:3px 12px;font-size:12.5px;cursor:pointer}#orow{display:flex;flex-wrap:wrap;gap:6px;align-items:center;max-width:820px;margin:0 auto;padding:8px 16px 0}#orow[hidden],#odet[hidden]{display:none}#orchips{display:flex;flex-wrap:wrap;gap:6px;align-items:center}#ofold,.oc{flex:0 1 auto;white-space:normal;text-align:left;background:transparent;border:1px solid var(--line);border-radius:999px;color:var(--dim);padding:3px 12px;font-size:12.5px;cursor:pointer}#ofold:focus-visible{outline:2px solid var(--acc);outline-offset:2px}.oc b{color:var(--fg)}#ofold[aria-expanded=true],.oc[aria-expanded=true]{background:#1f3a5a;color:#cfe6ff;border-color:#2c5a86}.oc[aria-expanded=true] b{color:#fff}.oc-stale{color:var(--warn);border-color:#5a4310}#odet{max-width:820px;margin:6px auto 0;padding:8px 16px;background:var(--panel);border:1px solid var(--line);border-radius:10px;font-size:13px}#odet h4{margin:10px 0 4px;font-size:13px}#odet h4 span,#odet .dim,#odet .om{color:var(--dim)}#odet ul{list-style:none;margin:0;padding:0}#odet li{display:flex;flex-wrap:wrap;gap:4px 8px;padding:4px 0;border-top:1px solid var(--line)}#odet li a{color:#6cb6ff;overflow-wrap:anywhere;flex:1 1 200px}#odet .on{font-variant-numeric:tabular-nums}#oclose{float:right}#fsum{max-width:820px;margin:0 auto;padding:6px 16px 0;color:var(--dim);font-size:12.5px}#fsum[hidden]{display:none}#fsum button,#clr{background:none;border:0;color:#6cb6ff;cursor:pointer;padding:0 2px;font-size:inherit;text-decoration:underline}
.spview{max-width:820px;margin:0 auto;padding:16px;display:grid;gap:12px;min-width:0}.spview>*{min-width:0}.sphead h2{margin:0;font-size:20px;line-height:1.25}.spnote{margin:4px 0 0;color:var(--dim);font-size:13px;overflow-wrap:anywhere}#sptiles{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;min-width:0}.sptile{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:14px;min-width:0;overflow-wrap:anywhere}.sptile-lbl{font-size:12px;color:var(--dim);line-height:1.3;overflow-wrap:anywhere}.sptile-val{font-size:26px;font-weight:700;line-height:1.2;margin-top:4px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}.sptile-sub{font-size:12px;color:var(--dim);margin-top:4px;line-height:1.35;overflow-wrap:anywhere}#spbar{min-width:0;overflow-wrap:anywhere}.spbar-h{font-size:14px;font-weight:600;margin-bottom:10px}.spbar-track{display:flex;height:14px;border-radius:7px;overflow:hidden;background:var(--bg);border:1px solid var(--line);width:100%}.spbar-track>span{display:block;height:100%;min-width:2px}.spbar-list{display:flex;flex-wrap:wrap;gap:8px 16px;margin-top:10px;font-size:13px;min-width:0}.spbar-item{display:inline-flex;align-items:center;gap:6px;min-width:0;overflow-wrap:anywhere}.spbar-item i{display:inline-block;width:10px;height:10px;border-radius:2px;flex:0 0 auto}.spbar-name{font-weight:600}.spbar-val,.spbar-pct{color:var(--dim);font-variant-numeric:tabular-nums}.spsec{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:10px 14px;min-width:0;overflow-wrap:anywhere}.spsec>summary{cursor:pointer;font-weight:600;user-select:none;font-size:14px;overflow-wrap:anywhere}.spsec-body{margin-top:10px;overflow-x:auto;max-width:100%;min-width:0}.spwk-list{display:grid;gap:6px;margin-top:6px}.spwk-row{display:grid;grid-template-columns:36px minmax(0,1fr) 64px;align-items:center;gap:8px;font-size:12.5px}.spwk-lbl{color:var(--dim);font-variant-numeric:tabular-nums}.spwk-bar{height:10px;background:var(--bg);border:1px solid var(--line);border-radius:5px;overflow:hidden}.spwk-bar>i{display:block;height:100%;background:var(--acc);border-radius:4px}.spwk-val{text-align:right;font-variant-numeric:tabular-nums;color:var(--fg)}.spmod-list{display:grid;gap:6px;font-size:13px}.spall-row{display:grid;gap:4px;margin-top:8px}.spall-hdr{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:13px}.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}@media(max-width:640px){.spview{padding:12px}#sptiles{gap:6px}.sptile{padding:10px 8px}.sptile-lbl{font-size:11px}.sptile-val{font-size:19px}.sptile-sub{font-size:11px}.spsec{padding:10px 12px}}
#scbody,#ocbody,#agycmpbody,.pipe,pre{overflow-x:auto;max-width:100%}
.drow{flex-wrap:wrap}.drow input{min-width:0}.acgrid{grid-template-columns:repeat(auto-fit,minmax(min(300px,100%),1fr))}
#sys[hidden]{display:none}#sysbd{position:fixed;inset:0;background:#0008;z-index:40}
#syspanel{position:fixed;z-index:41;left:0;right:0;bottom:0;max-height:85vh;overflow-y:auto;background:var(--panel);border:1px solid var(--line);border-radius:16px 16px 0 0;padding:12px 16px calc(16px + env(safe-area-inset-bottom));display:grid;gap:6px}
#syspanel button{margin-top:0}.sh,.srow,.sconf{display:flex;gap:10px;align-items:center}.srow{justify-content:space-between;padding:6px 0;border-top:1px solid var(--line)}.hdb,.cnb{min-height:44px}.runonly{min-height:44px;flex:0 1 auto;max-width:100%;white-space:normal;text-align:center}.rotag{font-size:13px;color:#e0b040;font-weight:600;overflow-wrap:anywhere}.romsg{font-size:13px;overflow-wrap:anywhere}#foffro{font-weight:600}.cact{flex-wrap:wrap}
.sconf{flex-wrap:wrap;background:var(--bg);border:1px solid var(--line);border-radius:8px;padding:8px}.sconf[hidden]{display:none}.sconf span{flex:1 1 100%}.sconf button.go{background:var(--acc);border-color:var(--acc);color:#fff}.sconf button.danger{background:#b3261e;border-color:#b3261e;color:#fff}.smsg{font-size:12px;color:var(--dim)}
#fsw{position:relative;width:60px;min-height:44px;padding:0;border-radius:22px}#fsw i{position:absolute;top:10px;left:8px;width:24px;height:24px;border-radius:50%;background:var(--dim);transition:left .15s}#fsw[aria-checked=true]{background:#1f4d2b;border-color:var(--ok)}#fsw[aria-checked=true] i{left:30px;background:var(--ok)}
@media(min-width:641px){#sysbd{background:transparent}#syspanel{left:auto;right:12px;bottom:auto;top:56px;width:340px;max-width:calc(100vw - 24px);border-radius:12px;box-shadow:0 8px 28px #000a}}
@media(max-width:640px){#nb{position:fixed;right:16px;bottom:calc(72px + env(safe-area-inset-bottom));min-width:56px;height:56px;border-radius:28px;z-index:30;background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600;padding:0 18px;box-shadow:0 4px 14px #0008}main{padding-bottom:96px}}
@media(max-width:640px),(pointer:coarse){button,select,input,textarea{min-height:44px}}
.view[hidden]{display:none}
#app{padding-bottom:calc(56px + env(safe-area-inset-bottom))}
#tabs{position:fixed;z-index:25;left:0;right:0;bottom:0;height:calc(56px + env(safe-area-inset-bottom));padding-bottom:env(safe-area-inset-bottom);display:flex;background:var(--panel);border-top:1px solid var(--line)}
#tabs a{flex:1 1 0;position:relative;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:1px;color:var(--dim);text-decoration:none;font-size:11px;line-height:1.2;min-width:0}
#tabs a .ti{font-size:18px;line-height:1}#tabs a.on{color:var(--acc);font-weight:600}
.tbadge{position:absolute;top:5px;left:calc(50% + 8px);min-width:16px;height:16px;padding:0 4px;border-radius:8px;background:var(--bad);color:#fff;font-size:10px;line-height:16px;text-align:center;font-weight:600}.tbadge[hidden]{display:none}
.grp{font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;color:var(--dim);margin:6px 0 -4px}
#tb-archived{background:var(--line);color:var(--fg)}.archrow{display:flex;align-items:center;gap:10px;flex-wrap:wrap}.archmain{flex:1 1 200px;min-width:0}.archtitle{font-size:15px;font-weight:600;line-height:1.35;word-break:break-word;overflow-wrap:anywhere}.archcard .arb{margin-top:0;min-height:40px;padding:6px 11px;font-size:13px;background:transparent;border:1px solid var(--line);color:var(--fg)}.archcard .arb:hover{background:#1c2333;border-color:#3d475c}#archlist{display:grid;gap:8px}
#toast{position:fixed;z-index:50;left:50%;bottom:calc(68px + env(safe-area-inset-bottom));transform:translateX(-50%);display:flex;align-items:center;gap:12px;max-width:calc(100vw - 24px);background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 14px;box-shadow:0 8px 24px #000a;font-size:13px;color:var(--fg)}#toast[hidden]{display:none}#toast button{margin-top:0;padding:4px 10px;min-height:32px;background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600}
@media(min-width:900px){#tabs{top:52px;right:auto;bottom:0;width:180px;height:auto;padding:12px 8px;flex-direction:column;justify-content:flex-start;gap:4px;border-top:0;border-right:1px solid var(--line)}#tabs a{flex:0 0 auto;flex-direction:row;justify-content:flex-start;gap:10px;padding:0 12px;min-height:44px;border-radius:8px;font-size:14px}#tabs a.on{background:var(--bg)}.tbadge{position:static;margin-left:auto}#app{margin-left:180px;padding-bottom:0}#toast{bottom:20px}}
</style></head><body>
<div id=foff hidden role=status>⏸ FACTORY OFF — nothing new will start; running tasks finish<span id=foffro></span></div>
<header><h1>▟ coxd</h1><span class="pill conn warn" id=conn><i class=cdot></i><span id=ctext>connecting…</span></span><span class=pill id=hostchip hidden></span><span class=pill id=pa>running <b>0</b><span id=pcap></span></span><span class=spacer></span><button id=nb>+ Dispatch</button><button id=sysb aria-label="System" aria-haspopup=dialog aria-expanded=false aria-controls=syspanel>⋯</button></header>
<div id=sys hidden><div id=sysbd></div><div id=syspanel role=dialog aria-modal=true aria-label="System">
<div class=sh><b>System</b><span class=spacer></span><button id=sysx aria-label="Close">✕</button></div>
<div class=srow><div><b>Factory</b><div class=meta id=ftxt>…</div></div><button id=fsw role=switch aria-checked=false aria-label="Factory on/off" title="Factory ON = picks up queued work. OFF = starts nothing new; running tasks finish."><i></i></button></div>
<div class=sconf id=fconf hidden><span id=fconfq></span><button id=fno>Cancel</button><button id=fyes class=go>Confirm</button></div>
<div class=smsg id=fmsg></div>
<div class=srow><div><b>Alerts sent (7 d)</b><div class=meta id=salerts>none</div></div></div>
<div class=srow id=hlthrow><div><b>Orchestrator health</b><div class=meta id=shealth>…</div></div></div>
<div class=srow><div><b>Intake</b><div class=meta id=sintake>not checked yet</div></div></div>
<div class=srow><div><b>Privacy denylist</b><div class=meta id=spii>—</div></div></div>
<div class=srow><div><b>Restart coxd</b><div class=meta>Restarts the coxd process in place.</div></div><button id=rb>↻ Restart…</button></div>
<div class=sconf id=rconf hidden><span>Restart coxd? Refuses if anything is active.</span><button id=rno>Cancel</button><button id=ryes class=danger>Restart</button></div>
<div class=smsg id=rmsg></div>
</div></div>
<div id=app>
<div id=uline role=region aria-label="Usage limits" hidden></div>
<div id=v-inbox class=view>
<div id=frow><div id=sstrip role=group aria-label="Filter by status"></div><div id=lseg role=group aria-label="Filter by lane"></div><div id=rwrap><div id=rchips role=group aria-label="Filter by repo"></div></div></div>
<div id=orow role=group aria-label="Open GitHub issues per repo (not task counts)" hidden></div>
<section id=odet role=region tabindex=-1 hidden></section>
<div id=fsum hidden><span id=fsumt></span> · <button id=fclr type=button>Clear filters</button></div>
<section id=dp hidden><div class=dform>
<select id=drepo><option value="">— pick a repo —</option></select>
<div class=drow><input id=diss placeholder="issue URL or # (auto-fills the brief)"><button id=dload>List issues</button></div>
<select id=disslist hidden></select>
<textarea id=dbrief rows=3 placeholder="brief (blank = use the issue)"></textarea>
<div class=drow><button id=dgo class=go>Dispatch</button><span id=dmsg></span></div>
</div></section>
<main id=board><div class=empty>Loading…</div></main>
<section id=sug hidden><div class=dform>
<div class=row><b>Suggested rules</b><span class=spacer></span><button id=sugtoggle>Hide</button></div>
<div id=suglist></div>
</div></section>
<section id=nextup hidden></section>
</div>
<div id=v-ci class=view hidden>
<section id=ciwrap><div class=dform id=cibody><div class=empty>Loading CI…</div></div></section>
</div>
<div id=v-spend class=view hidden>
<section id=mspend class=spview>
<div class=sphead><h2>Spend this month</h2><p class=spnote>Not a bill. This is what the work would cost at pay-per-use prices.</p></div>
<div id=sptiles></div>
<div id=spbar class=card></div>
<details class=spsec data-k=weeks><summary>Last 8 weeks</summary><div id=spwk class=spsec-body></div></details>
<div id=scwrap><details id=scorecard class=spsec data-k=project><summary>By project</summary><div class=spsec-body><div id=scbody></div><div id=ocbody></div></div></details></div>
<div id=agycmp><details id=agycmpd class=spsec data-k=agycmp><summary>agy or Claude: who does better</summary><div id=agycmpbody class=spsec-body></div></details></div>
<details class=spsec data-k=model><summary>By model</summary><div id=spmodel class=spsec-body></div></details>
<details class=spsec data-k=alltime><summary>All time</summary><div id=spall class=spsec-body></div></details>
</section>
</div>
<div id=v-archived class=view hidden>
<section id=archwrap><div class=dform><div class=row><b>Archived</b><span class=spacer></span><span class=meta id=archcnt></span></div><div id=archlist><div class=empty>Loading archived tasks…</div></div></div></section>
</div>
</div>
<nav id=tabs aria-label=Views><a href="#inbox" data-view=inbox><span class=ti aria-hidden=true>✉</span><span class=tl>Inbox</span><b class=tbadge id=tb-inbox hidden></b></a><a href="#ci" data-view=ci><span class=ti aria-hidden=true>⚙</span><span class=tl>CI</span><b class=tbadge id=tb-ci hidden></b></a><a href="#spend" data-view=spend><span class=ti aria-hidden=true>$</span><span class=tl>Spend</span></a><a href="#archived" data-view=archived><span class=ti aria-hidden=true>▤</span><span class=tl>Archived</span><b class=tbadge id=tb-archived hidden></b></a></nav>
<div id=toast role=status aria-live=polite hidden></div>
<script>
const open=new Set(),expanded=new Set(),esc=s=>String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));const planOpen=new Set(),cardKeys=new Map(),RECENT_LIMIT=5;let STAGES=['implement','gate','review','merge'],sig=null,spSig=null,scSig=null,recentAll=false,forceCard=null;
const UNK_LABEL='before model tracking',UNK_TIP='older result events have no model data';
const STAGE_TIP=[
 'IMPLEMENT — the worker (Claude) writes code in an isolated git worktree and commits. It never pushes; the control plane does that later.',
 'GATE — deterministic checks (migrations, tests, lint, build) run against the repo\\'s real toolchain. Must pass before the paid review runs. A failure here resumes the SAME worker session with the exact error to fix, up to 2 rounds.',
 'REVIEW — one pass from a second model (model shown on the chip) against the full diff since the branch point. Checks correctness/security/contract; verdict is approve, fix (resumes the worker once), or reject (stops for you).',
 'MERGE — pushes the branch, opens the PR, then watches its CI checks: known flakes get auto-retried (up to 2x), a real-looking failure or one touching e2e/test files stops for you. Passing CI still waits for YOUR merge click — that\\'s the one standing human gate.',
];
const PLAN_TIP='PLAN — a planner model reads the repo and writes the implementation plan the worker then follows (plan_first). Its model and cost are shown here; View plan expands the plan itself.';
const STAGE_LABEL={plan:'Plan',implement:'Implement',agy:'agy',gate:'Checks',review:'Review',merge:'Merge',pr:'PR'};
const BADGE={queued:['b-work','○ queued'],provisioning:['b-work','⚙ setup'],working:['b-work','● working'],gating:['b-work','● checks'],fixing:['b-work','↻ fixing'],reviewing:['b-work','◎ review'],shipping:['b-work','↑ shipping'],'ci-watching':['b-work','◎ CI'],pr_ready:['b-ok','✓ ready'],needs_human:['b-warn','! needs you'],landed:['b-ok','✓ Landed'],waiting_quota:['b-warn','⏸ quota'],planning:['b-work','✎ planning'],waiting_agy:['b-warn','▸ run agy'],needs_choice:['b-warn','? choose'],on_hold:['b-warn','⏸ on hold']};
function midTrunc(s,n){s=String(s||'');n=n||30;if(s.length<=n)return s;const a=Math.ceil((n-1)/2),b=Math.floor((n-1)/2);return s.slice(0,a)+'…'+s.slice(s.length-b)}
function compactPipe(st,names){const ST=names||STAGES;let dots='';for(let k=0;k<ST.length;k++){let c='';if(k<st.i)c='done';else if(k===st.i)c=st.status==='done'?'done':st.status==='error'?'error':'active';dots+='<span class="cdot-s'+(c?' '+c:'')+'"></span>'}const cur=ST[st.i]||ST[0]||'';const lbl=STAGE_LABEL[cur]||cur;return '<div class=cprog><span class=cdots aria-hidden=true>'+dots+'</span><span>'+esc(lbl)+' · step '+(st.i+1)+' of '+ST.length+'</span></div>'}
function vpipe(st,models,names,notes,planFirst){models=models||{};notes=notes||{};const ST=names||STAGES,AG=!!names&&!planFirst;let h='<div class=vpipe>';for(let k=0;k<ST.length;k++){let c,ic;if(k<st.i){c='done';ic='✓'}else if(k===st.i){c=st.status==='done'?'done':st.status==='error'?'error':'active';ic=st.status==='error'?'✕':(c==='done'?'✓':k+1)}else{c='';ic=k+1}const lbl=STAGE_LABEL[ST[k]]||ST[k];const mdl=AG&&k===1?'you'+(notes[1]?' · '+notes[1]:''):(models[k]||'');if(k>0)h+='<span class="seg'+(k<=st.i||(st.status==='done'&&k===st.i)?' on':'')+'"></span>';h+='<div class="step vstep '+c+'"'+(AG?'':' data-stage="'+(planFirst?k-1:k)+'" title="'+esc(planFirst?(k?STAGE_TIP[k-1]:PLAN_TIP):STAGE_TIP[k])+'"')+'><span class=dot>'+ic+'</span><span class=vlbl>'+esc(lbl)+'</span>'+(mdl?'<span class="mdl vmodel">'+esc(mdl)+'</span>':'')+'</div>'}return h+'</div>'}
function prNumOf(u){const m=u&&String(u).match(/\\/pull\\/(\\d+)/);return m?m[1]:null}
function cardAge(t){const m=t.timing;if(!m||typeof m!=='object')return '';if(t.state==='queued'&&num(m.queued_at))return 'queued '+dur(Date.now()/1000-m.queued_at);if(m.in_progress&&num(m.started_at)&&t.state!=='waiting_quota')return dur(Date.now()/1000-m.started_at);if(num(m.finished_at))return ago(m.finished_at);if(num(m.started_at))return ago(m.started_at);if(num(m.queued_at))return ago(m.queued_at);return ''}
function archiveText(t,hours,nowSec){if(!hours||hours<=0||!t||t.auto_archive_at==null)return 'Auto-archive off';const rem=t.auto_archive_at-nowSec;if(rem<=0)return 'Auto-archives soon';if(rem<3600)return 'Auto-archives in ~'+Math.max(1,Math.round(rem/60))+'m';return 'Auto-archives in ~'+Math.round(rem/3600)+'h'}
let LANE='all',REPOS=new Set(),STATUS=null,showArchived=false,LAST=null;
function mdHtml(src){const out=[];let code=false,list=false;const inl=x=>esc(x).replace(/`([^`]+)`/g,'<code style="display:inline;padding:0;margin:0;background:none">$1</code>').replace(/[*][*]([^*]+)[*][*]/g,'<b>$1</b>');
for(const ln of String(src||'').split('\\n')){if(/^```/.test(ln)){if(code){out.push('</pre>');code=false}else{if(list){out.push('</ul>');list=false}out.push('<pre>');code=true}continue}
if(code){out.push(esc(ln)+'\\n');continue}
const li=ln.match(/^\\s*(?:[-*]|\\d+[.])\\s+(.*)$/);if(li){if(!list){out.push('<ul>');list=true}out.push('<li>'+inl(li[1])+'</li>');continue}
if(list){out.push('</ul>');list=false}
const hd=ln.match(/^#{1,6}\\s+(.*)$/);if(hd){out.push('<h4>'+inl(hd[1])+'</h4>');continue}
if(ln.trim())out.push('<p>'+inl(ln)+'</p>')}
if(code)out.push('</pre>');if(list)out.push('</ul>');return out.join('')}
function usd(n){return '$'+(n||0).toFixed(2)}
function copyDone(btn,txt){if(btn.dataset.lbl===undefined)btn.dataset.lbl=btn.textContent;btn.textContent=txt;btn.dataset.copied='1';clearTimeout(btn._ct);btn._ct=setTimeout(()=>{btn.textContent=btn.dataset.lbl;delete btn.dataset.lbl;delete btn.dataset.copied},2000)}
async function copyCmd(btn){try{await navigator.clipboard.writeText(btn.dataset.cmd);copyDone(btn,'Copied ✓')}catch(e){const code=btn.parentNode&&btn.parentNode.querySelector('code');if(code){const r=document.createRange();r.selectNodeContents(code);const sl=getSelection();sl.removeAllRanges();sl.addRange(r)}copyDone(btn,'selected — press Ctrl/Cmd+C')}}
// Per-card render key + "is the user mid-edit in this card" guard (issue #173): the board updates
// cards in place, and never replaces one the user is typing in.
function statusKey(t){if(t.archived)return null;if(t.state==='waiting_quota')return 'quota';const g=typeof inboxGroup==='function'?inboxGroup(t):(t.state==='pr_ready'?'ready':t.state==='waiting_agy'?'mac':t.state==='needs_human'||t.state==='needs_choice'||t.needs_you?'needs':t.state==='queued'?'queued':t.active||['planning','provisioning','working','gating','fixing','reviewing','shipping','ci-watching'].includes(t.state)?'running':'recent');return g==='mac'?'agy':g==='recent'?null:g}
function applyFilters(tasks,f){const sk=t=>typeof statusKey==='function'?statusKey(t):(t.archived?null:t.state==='waiting_quota'?'quota':t.state==='pr_ready'?'ready':t.state==='waiting_agy'?'agy':t.state==='needs_human'||t.state==='needs_choice'||t.needs_you?'needs':t.state==='queued'?'queued':t.active||['planning','provisioning','working','gating','fixing','reviewing','shipping','ci-watching'].includes(t.state)?'running':null);return tasks.filter(t=>(f.archived||!t.archived)&&(f.lane==='all'||(t.lane==='agy'?'agy':'claude')===f.lane)&&(!f.repos.length||f.repos.includes(t.repo))&&(!f.status||(f.status==='stalled'?(!t.archived&&!!t.stalled):sk(t)===f.status)))}
function filterCounts(tasks,f){const vis=tasks.filter(t=>f.archived||!t.archived),ln=t=>t.lane==='agy'?'agy':'claude',inR=t=>!f.repos.length||f.repos.includes(t.repo),inL=t=>f.lane==='all'||ln(t)===f.lane,sk=t=>typeof statusKey==='function'?statusKey(t):(t.archived?null:t.state==='waiting_quota'?'quota':t.state==='pr_ready'?'ready':t.state==='waiting_agy'?'agy':t.state==='needs_human'||t.state==='needs_choice'||t.needs_you?'needs':t.state==='queued'?'queued':t.active||['planning','provisioning','working','gating','fixing','reviewing','shipping','ci-watching'].includes(t.state)?'running':null),inS=t=>!f.status||(f.status==='stalled'?(!t.archived&&!!t.stalled):sk(t)===f.status);const lane={all:0,claude:0,agy:0},repos={},status={running:0,queued:0,needs:0,ready:0,agy:0,quota:0,hold:0,stalled:0};for(const t of vis){if(inR(t)){lane.all++;lane[ln(t)]++}if(inL(t)&&t.repo)repos[t.repo]=(repos[t.repo]||0)+1;if(inR(t)&&inL(t)){const k=sk(t);if(k&&k in status)status[k]++;if(!t.archived&&t.stalled)status.stalled++}}return{total:vis.length,shown:vis.filter(t=>inR(t)&&inL(t)&&inS(t)).length,lane,repos,status,needs_you:vis.filter(t=>t.needs_you).length,needs_owner:vis.filter(t=>t.needs_you&&t.needs_kind!=='auto-retry').length,retrying_soon:vis.filter(t=>t.needs_kind==='auto-retry').length,active:vis.filter(t=>t.active).length,stalled:vis.filter(t=>t.stalled).length}}
function parseFilters(search){const p=new URLSearchParams(search||''),l=p.get('lane'),st=p.get('status');return{lane:l==='claude'||l==='agy'?l:'all',repos:Array.from(new Set((p.get('repo')||'').split(',').map(x=>x.trim()).filter(Boolean))),archived:p.get('archived')==='1',status:['running','queued','needs','ready','agy','quota','hold','stalled'].includes(st)?st:null}}
function buildQuery(f){const q=[];if(f.lane&&f.lane!=='all')q.push('lane='+encodeURIComponent(f.lane));if(f.repos&&f.repos.length)q.push('repo='+f.repos.map(encodeURIComponent).join(','));if(f.status&&['running','queued','needs','ready','agy','quota','hold','stalled'].includes(f.status))q.push('status='+encodeURIComponent(f.status));if(f.archived)q.push('archived=1');return q.length?'?'+q.join('&'):''}
function cardKey(t){return JSON.stringify([t.title,t.status_text,t.ci_hold,t.issue_num,(typeof expanded!=='undefined'&&expanded.has(t.id)),t.lane,t.agy_pickup,t.claude_split,t.claude_total,t.auto_fixed,t.waiting_since&&Math.floor(Date.now()/60000),t.agy_status&&[t.agy_status.ts,Math.floor(Date.now()/10000)],t.state,t.reason,t.archived,t.archived_at,t.archive_kind,t.cost,t.over_budget,t.outcome,t.plan_cost,t.plan_md&&t.plan_md.length,t.models,t.last,t.issue_url,t.resume_at,t.agy_round,t.quota_wait_at,t.timing&&[t.timing.started_at,t.timing.queued_at,t.timing.finished_at,t.timing.in_progress,t.timing.review_rounds,Math.floor((t.timing.paused_quota_s||0)/60)],t.agy_cmd,t.agy_wait,t.agy_usage,t.needs_you,t.choice,t.pr_url,t.deployable,t.merged_at,t.deployed_at,t.last_deploy_at,t.auto_archive_at,(t.state==='landed'&&!t.archived?Math.floor(Date.now()/60000):0),(typeof AA_HOURS!=='undefined'?AA_HOURS:null),t.approve_auto,t.automerge_at,t.archivable,t.resumable,t.stage,t.stages,t.active,t.stalled,t.idle_minutes,t.needs_kind,t.retry_in_s!=null?(t.retry_in_s>=60?Math.round(t.retry_in_s/60):t.retry_in_s):null,t.budget,t.repo])}
function cardBusy(el){const a=document.activeElement;if(a&&el.contains(a)){const n=String(a.tagName||'').toUpperCase();if(n==='INPUT'||n==='TEXTAREA'||n==='SELECT'||a.isContentEditable)return true}const rn=el.querySelector('.rsnote');if(rn&&String(rn.value||'')!=='')return true;const sc=el.querySelector('.spconf');if(sc&&!sc.hidden)return true;const hc=el.querySelector('.hconf');if(hc&&!hc.hidden)return true;if(el.querySelector('.ovm:not([hidden])'))return true;return !!(el.querySelector('.agyb[data-copied]')||el.querySelector('.cidb[data-copied]'))}
// Inbox view (issue #176): one first-match-wins group per task. pr_ready and waiting_agy
// get their own labelled groups; needs_you is needs_human and needs_choice ('needs').
const GROUPS=[['needs','Needs you'],['hold','On hold'],['ready','Ready to merge'],['mac','Waiting on your Mac'],['running','Running'],['queued','Queued'],['recent','Recent']];
function inboxGroup(t){if(t.archived)return 'recent';if(t.state==='on_hold')return 'hold';if(t.state==='pr_ready')return 'ready';if(t.state==='waiting_agy')return 'mac';if(t.state==='needs_human'||t.state==='needs_choice'||t.needs_you)return 'needs';if(t.state==='queued')return 'queued';if(t.active||['planning','provisioning','working','gating','fixing','reviewing','shipping','ci-watching'].includes(t.state))return 'running';return 'recent'}
// agy "Ready to run" commands live on the task card; the strip only keeps rows with no card of their own.
function nextUpRest(q,tasks){if(!q)return q;const shown=new Set((tasks||[]).filter(t=>t.state==='waiting_agy'&&t.agy_cmd).map(t=>t.id));return Object.assign({},q,{ready:(q.ready||[]).filter(r=>!shown.has(r.id))})}
function renderNextUp(q){const el=document.getElementById('nextup');const rdy=(q&&q.ready)||[],wt=(q&&q.waiting)||[];if(!rdy.length&&!wt.length){el.hidden=true;el.innerHTML='';return}el.hidden=false;let h='<div class=nup>';for(const r of rdy){const n=Number(r.files_count)||0;h+='<div class=nuprow><span class="lane agy">AGY</span><b>Ready to run</b><span class=meta>'+esc(r.repo)+(r.issue!=null?' #'+esc(String(r.issue)):'')+(r.title?' · '+esc(r.title):'')+'</span><code>'+esc(r.cmd)+'</code><button class=agyb data-cmd="'+esc(r.cmd)+'">Copy</button><span class=meta>'+esc(r.model)+' · '+n+' files</span></div>'}for(const w of wt){const bl=(w.blocked_by||[]).map(x=>esc(x)).join(', ');h+='<div class=nuprow><span class="lane agy">AGY</span><b>Waiting</b><span class=meta>'+esc(w.repo)+(w.issue!=null?' #'+esc(String(w.issue)):'')+(w.title?' · '+esc(w.title):'')+' · waits for '+bl+' to merge</span></div>'}h+='</div>';el.innerHTML=h;el.querySelectorAll('button[data-cmd]').forEach(b=>b.onclick=()=>copyCmd(b))}
function agyLiveHtml(a){const age=Math.max(0,Math.floor(Date.now()/1000-a.ts));if(age>=120)return '<div class="meta agylive">agy idle</div>';const m=Math.floor(a.elapsed_s/60);return '<div class="meta agylive">agy: '+esc(a.action)+' · step '+a.step+' · '+m+'m · '+Math.round(a.tokens/1000)+'k tokens · updated '+age+'s ago</div>'}
function planL(t){return planOpen.has(t.id)?'Hide plan':'View plan'}
function planH(t){return planOpen.has(t.id)?'':' hidden'}
function planCardHtml(t){return t.plan_md?'<div class=agyplan'+planH(t)+'>'+mdHtml(t.plan_md)+'</div>':''}
function badgeHtml(t){const[cls,lab]=t.archived?['b-arch','▪ ARCHIVED']:(BADGE[t.state]||['b-work',t.state]);const tip=!t.archived&&t.state==='landed'?' title="PR merged into main"':'';return '<span class="badge '+cls+'"'+tip+'>'+esc(lab)+'</span>'}
function primHtml(t,prNum){if(t.archived)return '';if(t.state==='on_hold')return '<button type=button class="pbtn cnb" aria-label="Continue this held task" title="Put it back where it was: in line, resuming its session, or waiting for you.">Continue</button><span class=cnmsg role=status></span>';if(t.state==='waiting_quota')return '<button type=button class="pbtn qtry" title="Retry now instead of waiting for the reset time. If the limit is still closed it just pauses again.">Try now</button><span class=qmsg></span>';if(t.state==='needs_human')return '<button type=button class="rsb pbtn" title="Keeps the existing session and any commits already made, and gives it your note as the next instruction.">Resume with a note</button><input class=rsnote hidden placeholder="what should it try differently?"><button type=button class="rsgo pbtn" hidden>Send note</button><span class=rsmsg></span>';if(t.state==='pr_ready'&&t.pr_url)return '<a class="pbtn prlnk" href="'+esc(t.pr_url)+'" target=_blank rel=noopener>Open PR'+(prNum?' #'+esc(prNum):'')+' ↗</a>'+(num(t.automerge_at)?'<button type=button class="pbtn danger cam" title="Stop coxd from auto-merging this commit. The PR stays ready for manual merge.">Cancel auto-merge</button><span class="meta amcd" data-am='+t.automerge_at+'>'+(t.automerge_at>Date.now()/1000?'auto-merging in '+amFmt(t.automerge_at-Date.now()/1000):'auto-merging soon')+'</span><span class=cammsg></span>':'');return ''}
function ovHtml(items){return items.length?'<div class=ovf><button type=button class=ovb aria-haspopup=menu aria-expanded=false aria-label="More actions">⋯</button><div class=ovm role=menu hidden>'+items.join('')+'</div></div>':''}
function visArch(t){return !t.archived&&t.archivable&&(t.state==='landed'||t.state==='failed')}
function archBtn(t,menu){return '<button type=button '+(menu?'role=menuitem class=arb':'class="gbtn arb"')+' data-mode=archive data-state="'+esc(t.state)+'" title="Hide this completed task from the board now — same as it aging out on its own, just immediate.">Archive</button>'}
function runOnlyHtml(t){if(t.archived)return '';if(t.run_only&&FACTORY_PAUSED)return '<span class="rotag" tabindex=-1 role=status>Running while the factory is off</span>';if(FACTORY_PAUSED&&!t.run_only&&(t.state==='queued'||(t.state==='on_hold'&&t.held_from!=='needs_human')))return '<button type=button class="pbtn runonly" aria-label="Run only this one while the factory is off" title="Start just this task even though the factory is off. The factory stays off; other waiting tasks stay waiting.">Run only this one</button><span class=romsg role=status></span>';return ''}
function actionRow(t){const prNum=prNumOf(t.pr_url),parts=[];const p=primHtml(t,prNum);if(p)parts.push(p);const ro=runOnlyHtml(t);if(ro)parts.push(ro);if(!t.archived&&(t.active||['queued','waiting_quota','needs_human'].includes(t.state)))parts.push('<button type=button class="gbtn hdb" aria-label="Hold this task" title="Pause it on purpose. Nothing is lost; press Continue later.">Hold</button>');parts.push('<button type=button class="gbtn fb">'+(open.has(t.id)?'Hide':'Events')+'</button>');if(t.plan_md)parts.push('<button type=button class="gbtn planb">'+planL(t)+'</button>');const ov=[];if(!t.archived&&t.deployable)ov.push('<button type=button role=menuitem class=depb data-repo="'+esc(t.repo)+'" title="Build + recreate this repo\\'s containers on the NAS at current main, then run migrations. Human-gated — coxd does the work; watch Events for progress.">Deploy ▸</button>');if(!t.archived&&t.state==='needs_human')ov.push('<button type=button role=menuitem class=rtb data-pr="'+(t.pr_url?'1':'')+'" title="Starts over from the original brief in a fresh worker call — discards this session\\'s context.">Retry from scratch</button>');if(t.archived)ov.push('<button type=button role=menuitem class=arb data-mode=unarchive title="Bring this task back into the normal board view.">Unarchive</button>');else if(t.archivable&&!visArch(t))ov.push(archBtn(t,true));if(!t.archived&&t.active||!t.archived&&t.state==='waiting_agy')ov.push('<button type=button role=menuitem class="spb danger" data-pr="'+(t.pr_url?'1':'')+'">Stop</button>');if(visArch(t))parts.push(archBtn(t));const m=ovHtml(ov);if(m)parts.push(m);return '<div class="crow cact">'+parts.join('')+'</div>'}
function closeMenus(root,refocus){for(const ovf of (root||document).querySelectorAll('.ovf')){const b=ovf.querySelector('.ovb'),m=ovf.querySelector('.ovm');if(m&&!m.hidden){m.hidden=true;m.style.right='';m.style.left='';if(b){b.setAttribute('aria-expanded','false');if(refocus)b.focus()}}}}
document.addEventListener('click',e=>{for(const m of document.querySelectorAll('.ovm:not([hidden])')){const ovf=m.closest('.ovf');if(ovf&&!ovf.contains(e.target))closeMenus(ovf,false)}});
document.addEventListener('keydown',e=>{if(e.key==='Escape'){const m=document.querySelector('.ovm:not([hidden])');if(m){e.preventDefault();closeMenus(m.closest('.ovf'),true)}}});
function agyCardHtml(t){let h='';
if(t.state==='waiting_agy'&&t.agy_cmd){h+='<div class=agybox><code>'+esc(t.agy_cmd)+'</code><button type=button class="agyb pbtn" data-cmd="'+esc(t.agy_cmd)+'">Copy</button></div>'}
else if(t.state==='waiting_agy'&&t.agy_wait){h+='<div class=agybox><div class=meta>'+esc(t.agy_wait)+'</div></div>'}
if(t.state==='waiting_agy'&&t.archivable){h+='<div class="crow cact">'+archBtn(t)+'</div>'}
return h}
function agyDetailHtml(t){let h='';const sp=t.claude_split;
if(t.state==='waiting_agy'&&t.agy_status)h+=agyLiveHtml(t.agy_status);
if(t.agy_pickup)h+='<div class=meta>picked up your push '+esc(t.agy_pickup.sha)+' at '+new Date(t.agy_pickup.ts*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',timeZone:TZ})+(t.agy_round?' · round '+t.agy_round:'')+'</div>';
if(sp){const tot=t.claude_total!=null?t.claude_total:(sp.plan||0)+(sp.implement||0)+(sp.fix||0)+(sp.review||0);const parts=[['plan',sp.plan],['agy',sp.implement],['fix',sp.fix],['review',sp.review]].filter(([,v])=>v>0).map(([k,v])=>k+' '+usd(v));h+='<div class=meta>Claude '+usd(tot)+(parts.length?' ('+parts.join(' + ')+')':'')+(t.agy_tokens!=null?' · agy '+t.agy_tokens+' tokens':'')+'</div>'}
if(t.agy_usage){const u=t.agy_usage;h+='<div class=meta title="≈ API price (paid by subscription)">agy: '+esc(Math.round((u.tokens||0)/1000)+'k tok')+' · '+esc(Math.round((u.duration_seconds||0)/60)+'m')+' · ≈'+esc(usd(u.est_usd))+' (subscription)</div>'}
if(t.waiting_since&&t.state==='waiting_agy')h+='<div class=meta>waiting on you '+Math.max(0,Math.floor((Date.now()/1000-t.waiting_since)/60))+'m</div>';
return h}
function fmtTime(ts){if(!ts)return'--:--:--';return new Date(ts*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',second:'2-digit'})}
function fmtFindings(fs){if(!fs||!fs.length)return'    (none)';return fs.map(f=>'    - ['+(f.severity||'?')+'/'+(f.pillar||'?')+(f.action?'/'+f.action:'')+'] '+(f.file?f.file+(f.line?':'+f.line:'')+' — ':'')+(f.summary||'')).join('\\n')}
function feedLine(e,t){
if(e.kind==='state'){const st=String((e.data||{}).state||'').toUpperCase(),rs=(e.data||{}).reason;return'\\n'+t+'▸ '+st+(rs?' — '+rs:'')}
if(e.kind==='gate'){const g=e.data||{};if(g.passed)return t+'  ✓ gate passed'+(g.steps?' ('+Object.entries(g.steps).map(([k,v])=>k+':'+v).join(', ')+')':'');
return t+'  ✕ gate FAILED at '+g.failing+(g.reason?'\\n      reason: '+String(g.reason).slice(0,600).split('\\n').join('\\n      '):'')}
if(e.kind==='review'){const r=e.data||{};return t+'  review — outcome:'+r.outcome+' verdict:'+r.verdict+'\\n'+fmtFindings(r.findings)}
if(e.kind==='result'){const r=e.data||{};return t+'    ['+(r.model||'unknown')+'] $'+(typeof r.cost==='number'?r.cost.toFixed(3):'?')+' · '+(r.num_turns==null?'?':r.num_turns)+' turns'}
if(e.kind==='fix-trigger'){const f=e.data||{};return t+'  → sending back to fix'+(f.auto?' [AUTO-FIX, owner not paged]':'')+' (source: '+f.source+(f['fix-mode']?', fix-mode: '+f['fix-mode']:'')+')\\n'+
  (f.source==='gate'?'    '+f.failing+': '+String(f.reason||'').slice(0,400).split('\\n').join('\\n    '):fmtFindings(f.findings))}
return t+'    '+e.kind+' '+JSON.stringify(e.data).slice(0,90)}
const prevState=new Map();
const STATE_TO_STAGE={planning:-1,provisioning:0,working:0,fixing:0,gating:1,reviewing:2,shipping:3,'ci-watching':3};
function tagStages(events){let cur=0;return events.map(e=>{if(e.kind==='state'){const s=(e.data||{}).state;if(s in STATE_TO_STAGE)cur=STATE_TO_STAGE[s]}return Object.assign({},e,{_stage:cur})})}
const feedFilter=new Map();
async function loadFeed(id,el){const d=await(await fetch('/api/task/'+id+'/events')).json();
let evs=tagStages(d.events||[]);const fs=feedFilter.get(id);
let head='';if(fs!=null){evs=evs.filter(e=>e._stage===fs);head='── showing '+(fs<0?'PLAN':STAGES[fs].toUpperCase())+' only — click that step again to show everything ──\\n\\n'}
el.textContent=head+evs.map(e=>feedLine(e,'['+fmtTime(e.ts)+'] ')).join('\\n').replace(/^\\n/,'')}
let FACTORY_PAUSED=null;
let roFocus=null,HOST='',GOT=false,offT=null,fsig=null,ssig=null;
function setHost(h){HOST=h;const c=document.getElementById('hostchip');c.textContent=h;c.hidden=!h}
let TZ='America/New_York',AA_HOURS=24;
let connState='connecting',lastMsg=0;
function paintConn(){const c=document.getElementById('conn'),t=document.getElementById('ctext');let cls='warn',tx='connecting…';if(connState==='live'){const age=Math.floor((Date.now()-lastMsg)/1000);if(lastMsg&&age>15){tx='stale '+age+'s'}else{cls='ok';tx='live'}}else if(connState==='offline'){cls='bad';tx='offline'}else if(connState==='reconnecting'){tx='reconnecting…'}c.className='pill conn '+cls;t.textContent=tx}
function setConn(st){connState=st;paintConn()}
setInterval(paintConn,1000);
const num=v=>typeof v==='number'&&isFinite(v)&&v>=0;
function dur(sec){if(!num(sec))return '';const m=Math.floor(sec/60);if(m<1)return Math.floor(sec)+'s';const h=Math.floor(m/60);if(h>=48)return Math.floor(h/24)+'d';return h?h+'h'+String(m%60).padStart(2,'0')+'m':m+'m'}
function amFmt(s){s=Math.max(0,Math.ceil(s));const m=Math.floor(s/60),r=s%60;return m?m+'m '+String(r).padStart(2,'0')+'s':r+'s'}
function fmtIdle(m){m=Math.max(0,Math.round(Number(m)||0));const h=Math.floor(m/60),r=m%60;return h?h+'h'+(r?' '+r+'m':''):r+'m'}
function fmtRetry(s){s=Math.max(1,Math.ceil(Number(s)||0));return s>=60?Math.round(s/60)+'m':s+'s'}
function fmt(opts,ts){try{return new Intl.DateTimeFormat('en-US',Object.assign({timeZone:TZ,hourCycle:'h23'},opts)).format(new Date(ts*1000))}catch(e){return new Intl.DateTimeFormat('en-US',opts).format(new Date(ts*1000))}}
function clock(ts){if(!num(ts))return '';const hm=fmt({hour:'2-digit',minute:'2-digit'},ts);return fmt({year:'numeric',month:'numeric',day:'numeric'},ts)===fmt({year:'numeric',month:'numeric',day:'numeric'},Date.now()/1000)?hm:fmt({month:'short',day:'numeric'},ts)+' '+hm}
function ago(ts){return num(ts)?dur(Date.now()/1000-ts)+' ago':''}
function timingLine(t){const m=t.timing;if(!m||typeof m!=='object')return '';const p=[];
if(t.state==='waiting_quota'&&num(t.resume_at)){const r=t.resume_at-Date.now()/1000;p.push('paused · resumes '+clock(t.resume_at)+(r>0?' (in '+dur(r)+')':''))}
if(t.state==='queued'&&num(m.queued_at))p.push('queued '+dur(Date.now()/1000-m.queued_at));
else if(m.in_progress&&num(m.started_at)&&t.state!=='waiting_quota')p.push('running '+dur(Date.now()/1000-m.started_at));
else if(num(m.started_at)){p.push('started '+clock(m.started_at));if(num(m.finished_at))p.push('finished '+clock(m.finished_at));
if(num(m.wall_s)&&m.wall_s>0){let d=dur(m.wall_s);const x=[];if(num(m.paused_quota_s)&&m.paused_quota_s>0)x.push(dur(m.paused_quota_s)+' paused · usage limit');d+=x.length?' ('+x.join(', ')+')':'';p.push(d)}}
if(num(m.review_rounds)&&m.review_rounds>0)p.push(m.review_rounds+' review round'+(m.review_rounds===1?'':'s')+(num(m.review_cap)?' (cap '+m.review_cap+')'+(m.review_resumed?' + resumed':''):''));
if(!p.length)return '';
const tip=[num(m.started_at)?'started '+ago(m.started_at):'',num(m.finished_at)?'finished '+ago(m.finished_at):''].filter(Boolean).join(', ');
return '<div class=tm'+(t.state==='queued'&&num(m.queued_at)?' data-queued='+m.queued_at:m.in_progress&&num(m.started_at)&&t.state!=='waiting_quota'?' data-run='+m.started_at:'')+(t.state==='waiting_quota'&&num(t.resume_at)?' data-resume='+t.resume_at:'')+' title="'+esc(tip)+'" style="font-size:12px;color:var(--dim);margin-top:2px">'+esc(p.join(' · '))+'</div>'}
setInterval(()=>{for(const e of document.querySelectorAll('.tm[data-queued]'))e.textContent=e.textContent.replace(/queued \\S+/,'queued '+dur(Date.now()/1000-parseFloat(e.dataset.queued)));
for(const e of document.querySelectorAll('.tm[data-run]'))e.textContent=e.textContent.replace(/running \\S+/,'running '+dur(Date.now()/1000-parseFloat(e.dataset.run)));
for(const e of document.querySelectorAll('.tm[data-resume]')){const r=parseFloat(e.dataset.resume)-Date.now()/1000;e.textContent=e.textContent.replace(/ \\(in [^)]*\\)/,r>0?' (in '+dur(r)+')':'')}
for(const e of document.querySelectorAll('.amcd[data-am]')){const r=parseFloat(e.dataset.am)-Date.now()/1000;e.textContent=r>0?'auto-merging in '+amFmt(r):'auto-merging soon'}},1000);
function showOffline(){if(GOT)return;sig=null;setConn('offline');const m=document.getElementById('board');m.innerHTML='<div class="empty offline" id=offline-panel><h2>coxd is not running on this machine</h2>'+(HOST?'<div class=meta>host: '+esc(HOST)+'</div>':'')+'<p><button id=retry>Retry</button></p></div>';document.getElementById('retry').onclick=()=>{m.innerHTML='<div class=empty>Loading…</div>';startWatch()}}
function startWatch(){clearTimeout(offT);offT=setTimeout(showOffline,5000);fetch('/api/factory').then(r=>{if(!r.ok)throw 0;return r.json()}).then(renderFactory).catch(()=>{clearTimeout(offT);showOffline()});connect()}
const spOpen=new Set();
function spUsd(n){if(typeof n!=='number'||!isFinite(n)||!(n>0))return '—';if(n>=99.995)return '$'+Math.round(n).toLocaleString('en-US');const s=n.toFixed(2);return s==='0.00'?'<$0.01':'$'+s}
function spPct(a,b){if(typeof a!=='number'||typeof b!=='number'||!isFinite(a)||!isFinite(b)||!(b>0)||a<0)return null;return Math.round((a/b)*100)}
function spTotals(sp,ag){const cl=sp&&typeof sp.total==='number'&&isFinite(sp.total)&&sp.total>0?sp.total:null;const runs=ag&&typeof ag.runs==='number'&&isFinite(ag.runs)&&ag.runs>0?ag.runs:0;const av=runs>0&&typeof ag.est_usd==='number'&&isFinite(ag.est_usd)&&ag.est_usd>0?ag.est_usd:null;const tot=cl!=null||av!=null?(cl||0)+(av||0):null;return{claude:cl,agy:av,total:tot,agyRuns:runs}}
function spPerTask(outcomes){const rows=outcomes&&Array.isArray(outcomes.current)?outcomes.current:[];let cost=0,known=0,landed=0;for(const r of rows){if(!r||typeof r!=='object')continue;const ld=typeof r.landed==='number'&&isFinite(r.landed)&&r.landed>0?r.landed:0;landed+=ld;const lk=typeof r.landed_known==='number'&&isFinite(r.landed_known)&&r.landed_known>0?r.landed_known:0;const lc=typeof r.landed_cost==='number'&&isFinite(r.landed_cost)&&r.landed_cost>=0?r.landed_cost:null;if(lk>0&&lc!=null){known+=lk;cost+=lc}}return{avg:known>0?cost/known:null,cost:cost,known:known,landed:landed}}
function spSmoothBumpy(outcomes){const rows=outcomes&&Array.isArray(outcomes.current)?outcomes.current:[];const acc=k=>{let cost=0,known=0;for(const r of rows){const c=r&&r.classes&&r.classes[k];if(!c||typeof c!=='object')continue;const cnt=typeof c.count==='number'&&isFinite(c.count)&&c.count>0?c.count:0;const unk=typeof c.cost_unknown==='number'&&isFinite(c.cost_unknown)&&c.cost_unknown>0?c.cost_unknown:0;const kn=Math.max(0,cnt-unk);const tc=typeof c.total_cost==='number'&&isFinite(c.total_cost)&&c.total_cost>=0?c.total_cost:null;if(kn>0&&tc!=null){known+=kn;cost+=tc}}return{avg:known>0?cost/known:null,known:known}};const s=acc('success'),b=acc('flawed');return{smooth:s.avg,smoothKnown:s.known,bumpy:b.avg,bumpyKnown:b.known}}
function spFixShare(sp,pb){const ok=v=>typeof v==='number'&&isFinite(v)&&v>0?v:0;const m=pb&&pb.month;const spBp=sp&&sp.by_phase&&typeof sp.by_phase==='object'?sp.by_phase:null;const hasSpBp=!!(spBp&&('fix' in spBp||'review' in spBp||'implement' in spBp||'plan' in spBp));const fix=hasSpBp?ok(spBp.fix):(m?ok(m.claude&&m.claude.by_phase&&m.claude.by_phase.fix)+ok(m.agy&&m.agy.by_phase&&m.agy.by_phase.fix):0);const spTot=sp&&typeof sp.total==='number'&&isFinite(sp.total)&&sp.total>0?sp.total:null;const pbTot=m?ok(m.claude&&m.claude.total)+ok(m.agy&&m.agy.total):0;const total=spTot!=null?spTot:(pbTot>0?pbTot:null);return{fix:fix,total:total,pct:total!=null?spPct(fix,total):null}}
function spBarParts(pb,sp){const ok=v=>typeof v==='number'&&isFinite(v)&&v>0?v:0;const defs=[['fix','Fixing'],['review','Reviewing'],['implement','Writing'],['plan','Planning']];const spBp=sp&&sp.by_phase&&typeof sp.by_phase==='object'?sp.by_phase:null;const m=pb&&pb.month;const fromSp=defs.map(([k])=>spBp?ok(spBp[k]):0);const fromPb=defs.map(([k])=>m?ok(m.claude&&m.claude.by_phase&&m.claude.by_phase[k])+ok(m.agy&&m.agy.by_phase&&m.agy.by_phase[k]):0);const raw=fromSp.some(v=>v>0)?fromSp:fromPb;const parts=[];for(let i=0;i<defs.length;i++){if(raw[i]>0)parts.push({key:defs[i][0],label:defs[i][1],amount:raw[i],ord:i})}parts.sort((a,b)=>(b.amount-a.amount)||(a.ord-b.ord));const phaseSum=parts.reduce((s,p)=>s+p.amount,0);const ledgerTotal=sp&&typeof sp.total==='number'&&isFinite(sp.total)&&sp.total>0?sp.total:null;if(!parts.length||!(phaseSum>0))return{parts:[],total:0,ledgerTotal:ledgerTotal,basis:'phase_sum'};const exact=parts.map(p=>(p.amount/phaseSum)*100);const fl=exact.map(x=>Math.floor(x));let rem=100-fl.reduce((s,v)=>s+v,0);const idx=exact.map((x,i)=>[i,x-fl[i]]).sort((a,b)=>(b[1]-a[1])||(a[0]-b[0]));for(let i=0;i<rem&&i<idx.length;i++)fl[idx[i][0]]++;const out=parts.map((p,i)=>({key:p.key,label:p.label,amount:p.amount,pct:fl[i],width:(p.amount/phaseSum)*100}));return{parts:out,total:phaseSum,ledgerTotal:ledgerTotal,basis:'phase_sum'}}
function applySpOpen(){const root=document.getElementById('v-spend');if(!root||!root.querySelectorAll)return;for(const d of root.querySelectorAll('details.spsec[data-k]')){const want=spOpen.has(d.dataset.k);if(d.open!==want)d.open=want}}
function renderSpend(sp,pb,tr,ag,oc,sc){const sk=JSON.stringify([sp,pb,tr,ag,oc,sc]);if(sk===spSig){applySpOpen();return}spSig=sk;const tot=spTotals(sp,ag),pt=spPerTask(oc),sb=spSmoothBumpy(oc),fx=spFixShare(sp,pb),bar=spBarParts(pb,sp);let totSub='—';if(tot.claude!=null&&tot.agy!=null)totSub='Claude '+spUsd(tot.claude)+', agy about '+spUsd(tot.agy);else if(tot.claude!=null)totSub='Claude '+spUsd(tot.claude);else if(tot.agy!=null)totSub='agy about '+spUsd(tot.agy);const ptSub='smooth '+spUsd(sb.smooth)+', bumpy '+spUsd(sb.bumpy);const ptTip='bumpy = many review rounds, or restarted by hand more than once. '+pt.known+' of '+pt.landed+' finished tasks have a known cost.';const fxVal=fx.pct!=null?fx.pct+'%':'—';const fxSub="of Claude's "+spUsd(fx.total);const tilesEl=document.getElementById('sptiles');if(tilesEl)tilesEl.innerHTML='<div class=sptile><div class=sptile-lbl>Total</div><div class=sptile-val>'+esc(spUsd(tot.total))+'</div><div class=sptile-sub>'+esc(totSub)+'</div></div><div class=sptile title="'+esc(ptTip)+'"><div class=sptile-lbl>Per finished task</div><div class=sptile-val>'+esc(spUsd(pt.avg))+'</div><div class=sptile-sub>'+esc(ptSub)+'</div><span class=sr-only>'+esc(ptTip)+'</span></div><div class=sptile><div class=sptile-lbl>Fixing</div><div class=sptile-val>'+esc(fxVal)+'</div><div class=sptile-sub>'+esc(fxSub)+'</div></div>';const barEl=document.getElementById('spbar');if(barEl){let bh="<div class=spbar-h>Where Claude's part went</div>";if(bar.parts.length){const aria=bar.parts.map(p=>p.label+' '+spUsd(p.amount)+' ('+p.pct+'%)').join(', ');bh+='<div class=spbar-track role=img aria-label="'+esc(aria)+'">'+bar.parts.map(p=>'<span class="pb-'+esc(p.key)+'" style="width:'+p.width.toFixed(2)+'%"></span>').join('')+'</div><div class=spbar-list>'+bar.parts.map(p=>'<div class=spbar-item><i class="pb-'+esc(p.key)+'"></i><span class=spbar-name>'+esc(p.label)+'</span><span class=spbar-val>'+esc(spUsd(p.amount))+'</span><span class=spbar-pct>'+esc(String(p.pct))+'%</span></div>').join('')+'</div>';if(bar.ledgerTotal!=null&&Math.abs(bar.ledgerTotal-bar.total)>=0.01)bh+='<div class=meta style="margin-top:6px">Tracked by step: '+esc(spUsd(bar.total))+" of Claude's "+esc(spUsd(bar.ledgerTotal))+' month total.</div>'}else{bh+='<div class=meta>No Claude step spend this month.</div>'}barEl.innerHTML=bh}const wkEl=document.getElementById('spwk');if(wkEl){if(Array.isArray(tr)&&tr.length){const vals=tr.filter(v=>typeof v==='number'&&isFinite(v)&&v>0);const mx=vals.length?Math.max(...vals):0;const rows=tr.map((v,i)=>{const lbl='W-'+(tr.length-1-i);const ok=typeof v==='number'&&isFinite(v)&&v>0;const pct=ok&&mx>0?Math.max(2,Math.round((v/mx)*100)):0;return '<div class=spwk-row><span class=spwk-lbl>'+esc(lbl)+'</span><span class=spwk-bar>'+(pct?'<i style="width:'+pct+'%"></i>':'')+'</span><span class=spwk-val>'+esc(ok?spUsd(v):'—')+'</span></div>'}).join('');wkEl.innerHTML='<div class=meta>Claude cost per finished task</div><div class=spwk-list>'+rows+'</div>'}else{wkEl.innerHTML='<div class=meta>No weekly data yet.</div>'}}const modEl=document.getElementById('spmodel');if(modEl){const tip=(sp&&sp.unknown_tip)||UNK_TIP;const fmod=o=>Object.entries(o||{}).filter(([,v])=>typeof v==='number'&&isFinite(v)&&v>0).map(([m,v])=>(m===UNK_LABEL?'<span class=unk-lbl title="'+esc(tip)+'">'+esc(m)+'</span>':esc(m))+' '+esc(spUsd(v))).join(' · ')||'—';const fm=o=>Object.entries(o||{}).filter(([,v])=>typeof v==='number'&&isFinite(v)&&v>0).map(([k,v])=>esc(k)+' '+esc(spUsd(v))).join(' · ')||'—';const lines=[];if(sp){lines.push('<div class=meta>by model: '+fmod(sp.by_model)+'</div>');lines.push('<div class=meta>by phase: '+fm(sp.by_phase)+'</div>')}if(tot.agyRuns>0&&ag)lines.push('<div class=meta title="≈ API price (paid by subscription)">agy (subscription): '+esc(String(tot.agyRuns))+' runs · '+esc(((ag.tokens||0)/1e6).toFixed(2))+' M tokens · about '+esc(spUsd(tot.agy))+'</div>');modEl.innerHTML=lines.length?'<div class=spmod-list>'+lines.join('')+'</div>':'<div class=meta>No model data yet.</div>'}const allEl=document.getElementById('spall');if(allEl){const at=pb&&pb.all_time&&typeof pb.all_time==='object'?pb.all_time:null;const PS=[['fix','Fixing'],['review','Reviewing'],['implement','Writing'],['plan','Planning']];const LLAB={claude:'Claude tasks',agy:'agy tasks (Claude plan + review + fix)'};const rows=[];if(at){for(const ln of ['claude','agy']){const d=at[ln];if(!d||!(typeof d.total==='number'&&isFinite(d.total)&&d.total>0))continue;const bp=d.by_phase||{};const parts=PS.map(([k,lbl])=>({k,lbl,v:typeof bp[k]==='number'&&isFinite(bp[k])&&bp[k]>0?bp[k]:0})).filter(p=>p.v>0).sort((a,b)=>b.v-a.v);const pSum=parts.reduce((s,p)=>s+p.v,0);const segs=pSum>0?parts.map(p=>'<span class="pb-'+esc(p.k)+'" style="width:'+((p.v/pSum)*100).toFixed(2)+'%"></span>').join(''):'';const brk=parts.map(p=>esc(p.lbl)+' '+esc(spUsd(p.v))).join(' · ')||'—';rows.push('<div class=spall-row><div class=spall-hdr><span>'+esc(LLAB[ln]||ln)+'</span><b>'+esc(spUsd(d.total))+'</b></div>'+(segs?'<div class=spbar-track>'+segs+'</div>':'')+'<div class=meta>'+brk+'</div></div>')}}allEl.innerHTML=rows.length?rows.join(''):'<div class=meta>No all-time spend data yet.</div>'}applySpOpen()}
const spViewEl=document.getElementById('v-spend');if(spViewEl)spViewEl.addEventListener('toggle',e=>{const d=e.target;if(!d||!d.matches||!d.matches('details.spsec'))return;const k=d.dataset&&d.dataset.k;if(!k)return;if(d.open)spOpen.add(k);else spOpen.delete(k)},true);
const OUTCOMES=['success','flawed','blocked','manual'];let ocSig=null;
function renderOutcomes(oc){const body=document.getElementById('ocbody');if(!body)return;if(!oc||typeof oc!=='object'){body.innerHTML='';ocSig=null;return}const sk=JSON.stringify(oc);if(sk===ocSig)return;ocSig=sk;const usd2=v=>'$'+Number(v).toFixed(2);const unkTip='These tasks have no cost data: agy-lane runs (subscription, not billed per task) and tasks from before usage was recorded';const cell=c=>{if(!c||!c.count)return'0';let x=esc(String(c.count));if(c.total_cost!=null)x+=' · '+esc(usd2(c.total_cost));if(c.cost_unknown)x+=(c.total_cost!=null?' + ':' · ')+'<span title="'+esc(unkTip)+'" class=unk-lbl>'+esc(String(c.cost_unknown)+' unknown')+'</span>';return x};const sec=(label,rows)=>{if(!Array.isArray(rows)||!rows.length)return'<h4>'+esc(label)+'</h4><div class=meta>no graded tasks</div>';const trs=rows.map(r=>{const cl=r.classes||{};const pl=r.post_landing||{};const plc=pl.pct==null?'-':Number(pl.pct).toFixed(0)+'% ('+(pl.clean||0)+'/'+(pl.graded||0)+')';const cpm=r.cost_per_merged==null?(r.landed&&!r.landed_known?'<span title="'+esc(unkTip)+'" class=unk-lbl>unknown</span>':'-'):esc(usd2(r.cost_per_merged));return'<tr><td>'+esc(r.repo)+'</td>'+OUTCOMES.map(k=>'<td>'+cell(cl[k])+'</td>').join('')+'<td>'+esc(String(r.landed||0))+'</td><td>'+cpm+'</td><td>'+esc(plc)+'</td></tr>'}).join('');return'<h4>'+esc(label)+'</h4><table class="sctbl octbl"><thead><tr><th>Repo</th><th>Success</th><th>Flawed</th><th>Blocked</th><th>Manual</th><th>Landed</th><th>$ / merged PR</th><th>Clean after 7d</th></tr></thead><tbody>'+trs+'</tbody></table>'};body.innerHTML=sec('Outcomes: this month',oc.current)+sec('Outcomes: last month',oc.previous)}
function renderScorecard(rows){const wrap=document.getElementById('scwrap'),body=document.getElementById('scbody');if(!body)return;if(!Array.isArray(rows)||!rows.length){if(wrap)wrap.hidden=false;body.innerHTML='<div class=meta>No project data yet.</div>';scSig=null;return}if(wrap)wrap.hidden=false;const sk=JSON.stringify(rows);if(sk===scSig)return;scSig=sk;const pct=(v,p,t)=>v==null?'—':v.toFixed(0)+'%'+(t!=null?' ('+p+'/'+t+')':'');const mon=v=>v==null?'—':'$'+v.toFixed(2);const strk=r=>r.streak_current==null?'—':r.streak_current+'/'+r.streak_best;const agTip='Claude cost only; agy runs are on the subscription';const trs=rows.map(r=>{const ct=r.lane==='agy'?' title="'+esc(agTip)+'"':'';return'<tr'+(r.is_total?' class=sctot':'')+'><td>'+esc(r.repo)+'</td><td>'+esc(r.lane)+'</td><td>'+r.landed+'</td><td>'+r.needs_you+'</td><td>'+esc(pct(r.first_review_pct,r.first_review_passed,r.first_review_total))+'</td><td>'+esc(pct(r.first_gate_pct,r.first_gate_passed,r.first_gate_total))+'</td><td'+ct+'>'+esc(mon(r.median_cost))+'</td><td'+ct+'>'+esc(mon(r.total_cost))+'</td><td>'+esc(strk(r))+'</td><td>'+esc(pct(r.post_clean_pct,r.post_clean,r.post_graded))+'</td></tr>'}).join('');body.innerHTML='<table class=sctbl><thead><tr><th>Repo</th><th>Lane</th><th>Landed</th><th>Needs you</th><th>1st review</th><th>1st gate</th><th>Median $</th><th>Total $</th><th>Streak</th><th>Clean after 7d</th></tr></thead><tbody>'+trs+'</tbody></table>'}
var acSig=null;
function renderAgyCompare(ac){var sec=document.getElementById('agycmp'),body=document.getElementById('agycmpbody');if(!sec||!body)return;if(!ac||typeof ac!=='object'){sec.hidden=false;body.innerHTML='<div class=meta>No comparison data yet.</div>';acSig=null;return}sec.hidden=false;var sk=JSON.stringify(ac);if(sk===acSig)return;acSig=sk;var groups=ac.groups||[],byKey={};for(var i=0;i<groups.length;i++){var g=groups[i];if(g)byKey[g.size+':'+g.lane]=g}function fmtPct(v){return v==null?'—':Number(v).toFixed(0)+'%'}function fmtNum1(v){return v==null?'—':Number(v).toFixed(1)}function fmtNum2(v){return v==null?'—':Number(v).toFixed(2)}function fmtUsd(v){return v==null?'—':'$'+Number(v).toFixed(2)}function fmtMin(v){return v==null?'—':Number(v).toFixed(1)+'m'}function fmtSpark(sp){if(!sp||!sp.length)return '—';var out='<span class=acspark>';for(var j=0;j<sp.length;j++){var r=sp[j];var c=r==='approved'?'ac-ok':(r==='needed_fixes'?'ac-fix':'ac-bad');out+='<span class="acdot '+c+'" title="'+esc(r)+'"></span>'}return out+'</span>'}function col(g,v,fn){var fin=g.finished||0;if(v==null)return fin<5?'collecting ('+fin+'/5)':'—';return fn(v)}function colSpark(g){var sp=g.spark;if(sp&&sp.length)return fmtSpark(sp);var fin=g.finished||0;return esc(fin<5?'collecting ('+fin+'/5)':'—')}var waitTip='Time in waiting_agy, needs_choice, pr_ready and needs_human states (includes queue time, not active effort)';var sizes=['small','medium'],h='<div class=acgrid>';for(var si=0;si<sizes.length;si++){var sz=sizes[si],cg=byKey[sz+':claude']||{},ag=byKey[sz+':agy']||{};var cCnt=cg.tasks?String(cg.tasks):'—',aCnt=ag.tasks?String(ag.tasks):'—';h+='<div class=acblk><h4>size: '+esc(sz)+'</h4><table class=actbl><thead><tr><th>Metric</th><th>claude</th><th>agy</th></tr></thead><tbody><tr><td>tasks</td><td>'+esc(cCnt)+'</td><td>'+esc(aCnt)+'</td></tr><tr><td>first-pass %</td><td>'+esc(col(cg,cg.first_pass_pct,fmtPct))+'</td><td>'+esc(col(ag,ag.first_pass_pct,fmtPct))+'</td></tr><tr><td>median fix rounds</td><td>'+esc(col(cg,cg.median_fix_rounds,fmtNum1))+'</td><td>'+esc(col(ag,ag.median_fix_rounds,fmtNum1))+'</td></tr><tr><td>crit+major / task</td><td>'+esc(col(cg,cg.crit_major_per_task,fmtNum2))+'</td><td>'+esc(col(ag,ag.crit_major_per_task,fmtNum2))+'</td></tr><tr><td>median Claude $</td><td>'+esc(col(cg,cg.median_claude_usd,fmtUsd))+'</td><td>'+esc(col(ag,ag.median_claude_usd,fmtUsd))+'</td></tr><tr><td title="'+esc(waitTip)+'"><span class=unk-lbl>'+esc('median time waiting on you')+'</span></td><td>'+esc(col(cg,cg.median_wait_min!=null?cg.median_wait_min:cg.median_human_min,fmtMin))+'</td><td>'+esc(col(ag,ag.median_wait_min!=null?ag.median_wait_min:ag.median_human_min,fmtMin))+'</td></tr><tr><td>recent (last 10)</td><td>'+colSpark(cg)+'</td><td>'+colSpark(ag)+'</td></tr></tbody></table></div>'}h+='</div>';if(ac.unsized){h+='<div class=meta style="margin-top:6px">'+esc(String(ac.unsized))+' unsized task'+(ac.unsized===1?'':'s')+' excluded</div>'}body.innerHTML=h}
function renderHealth(h){const m=document.getElementById('shealth'),row=document.getElementById('hlthrow');if(!m||!h||typeof h!=='object')return;const n=v=>num(v)?String(v):'0';row.classList.toggle('warn',!!h.warn);m.innerHTML='<div>Restarts: '+esc(n(h.restarts_24h))+' (24 h) · '+esc(n(h.restarts_7d))+' (7 d)</div><div>Last restart: '+(num(h.last_restart_ts)?esc(ago(h.last_restart_ts))+' — '+esc(h.last_restart_reason||'unknown'):'none recorded')+'</div><div>DB lock waits (24 h): '+esc(n(h.lock_waits_24h))+' · gave up: <b>'+esc(n(h.lock_giveups_24h))+'</b></div>'+(h.last_crash_reason?'<div>Last crash: '+esc(h.last_crash_reason)+'</div>':'')}
function renderFactory(f){if(!f)return;FACTORY_PAUSED=!!f.paused;document.getElementById('foff').hidden=!f.paused;{const n=Number(f.run_only_count)||0;document.getElementById('foffro').textContent=f.paused&&n>0?' · '+n+' running while the factory is off':''}document.getElementById('pcap').textContent=f.concurrency?' of '+f.concurrency:'';if(f.host)setHost(f.host);document.getElementById('fsw').setAttribute('aria-checked',f.paused?'false':'true');document.getElementById('ftxt').textContent=(f.paused?'OFF — nothing new starts; running tasks finish':'ON — picks up queued work')+(num(f.quota_blocked_until)?' · usage-limit wait until '+clock(f.quota_blocked_until):'');renderHealth(f.health);const al=document.getElementById('salerts');if(al&&Array.isArray(f.alerts_7d)){al.innerHTML=f.alerts_7d.length?f.alerts_7d.map(a=>'<div>'+esc(a.title)+' ×'+esc(String(a.n))+'</div>').join(''):'none'}}
function agyChoiceHtml(c){const chips=c.findings.map(f=>'<li><span class="chip sev-'+esc(f.severity)+'">'+esc(f.severity)+'</span> '+esc(f.summary)+(f.file?' <code>'+esc(f.file)+(f.line?':'+esc(String(f.line)):'')+'</code>':'')+'</li>').join('');const dis=c.capped?' disabled title="'+esc(c.cap_reason||'')+'"':'';const cost=c.claude_cost!=null?'uses Claude quota, about $'+c.claude_cost.toFixed(2)+' last time':'uses Claude quota';return '<div class=agychoice><b>Review findings</b> (round '+c.round+')<ul>'+(chips||'<li>none listed</li>')+'</ul><div class=retryrow>'+(c.send_enabled?'<button class=agyc data-choice=send'+dis+'>Send to agy<br><small>you run agy-next again</small></button>':'')+'<button class=agyc data-choice=claude'+dis+'>Let Claude fix<br><small>'+esc(cost)+'</small></button></div>'+(c.capped?'<div class=meta>'+esc(c.cap_reason)+'</div>':'')+(c.send_enabled?'':'<div class=meta>agy gets only the reviewed plan; fixes are done by Claude</div>')+'</div>'}
function usageLineHtml(ul,tz,now){const z=tz||(typeof TZ!=='undefined'?TZ:'America/New_York'),n=num(now)?now:Date.now()/1000;const df=(o,ts)=>{try{return new Intl.DateTimeFormat('en-US',Object.assign({timeZone:z},o)).format(new Date(ts*1000)).replace(/[\\u202f\\u00a0]/g,' ')}catch(e){return new Intl.DateTimeFormat('en-US',o).format(new Date(ts*1000)).replace(/[\\u202f\\u00a0]/g,' ')}};const dk=ts=>df({year:'numeric',month:'numeric',day:'numeric'},ts),tod=dk(n);const fr=ts=>{if(!num(ts)||ts<=0)return '';return df(dk(ts)===tod?{hour:'numeric',minute:'2-digit'}:{weekday:'short',hour:'numeric',minute:'2-digit'},ts)};const seg=(lbl,w)=>{const ok=w&&typeof w==='object';const p=ok&&num(w.used_pct)?w.used_pct:null;const ra=ok&&num(w.resets_at)&&w.resets_at>0?w.resets_at:null;if(p===null||(ra!==null&&ra<=n))return '<span class="useg u-unk"><span class=ulbl>'+esc(lbl)+'</span> <span class=udash aria-hidden=true>\u2013</span> <span class=utxt><span>not known yet</span></span></span>';const pct=Math.max(0,Math.min(100,p)),cls=p>=90?'bad':p>=70?'warn':'ok',ps=String(Math.round(pct*10)/10)+'%';const rs=ra!==null?'resets '+fr(ra):'',age=ok&&num(w.seen)?n-w.seen:0,asOf=age>7200?'as of '+dur(age)+' ago':'';const aria=lbl+': '+ps+' used'+(rs?', '+rs:'')+(asOf?', '+asOf:'');const parts=['<span class=up><b>'+esc(ps)+'</b></span>'];if(rs)parts.push('<span class=ur>'+esc(rs)+'</span>');if(asOf)parts.push('<span class=ua>'+esc(asOf)+'</span>');return '<span class=useg><span class=ulbl>'+esc(lbl)+'</span> <span class="ubar u-'+cls+'" role=img aria-label="'+esc(aria)+'"><i style="width:'+pct+'%"></i></span> <span class="utxt u-'+cls+'">'+parts.join(' \u00b7 ')+'</span></span>'};const cl=ul&&typeof ul.claude==='object'?ul.claude:null,ag=ul&&typeof ul.agy==='object'?ul.agy:null,hasAgy=!!(ag&&(ag.five_hour||ag.weekly));const out=[seg('Claude 5 h',cl&&cl.five_hour),seg('Claude week',cl&&cl.seven_day)];if(hasAgy){out.push(seg('agy 5 h',ag.five_hour),seg('agy week',ag.weekly))}else{const r=ul&&typeof ul.agy_runs==='object'&&ul.agy_runs?ul.agy_runs:{};const r5=num(r.five_hour)?Math.floor(r.five_hour):0,rw=num(r.weekly)?Math.floor(r.weekly):0;out.push('<span class="useg u-runs"><span class=ulbl>agy</span> <span class=utxt><span>'+esc(String(r5))+' runs, '+esc(String(rw))+' this week</span></span></span>')}return out.join('')}
let ulSig=null;
function syncTopBars(){const ul=document.getElementById('uline');if(ul){const showUl=curView==='inbox'&&!!LAST;ul.hidden=!showUl;if(showUl){const h=usageLineHtml(LAST.usage_limits,TZ,Date.now()/1000);if(h!==ulSig){ul.innerHTML=h;ulSig=h}}}}
function render(s){LAST=s;if(s.tz)TZ=s.tz;const all=s.tasks;if(all.length&&showArchived){const have=new Set(all.map(t=>t.repo));let dropped=false;for(const r of Array.from(REPOS))if(!have.has(r)){REPOS.delete(r);dropped=true}if(dropped)syncUrl()}const F=curF(),C=filterCounts(all,F);s=Object.assign({},s,{tasks:applyFilters(all,F),needs_you:C.needs_you,needs_owner:C.needs_owner,retrying_soon:C.retrying_soon,active:C.active,stalled:C.stalled});GOT=true;clearTimeout(offT);syncTopBars();STAGES=s.stages||STAGES;renderFactory(s.factory);renderSpend(s.model_spend,s.phase_bars,s.cost_trend,s.agy_spend,s.outcomes,s.scorecard);renderScorecard(s.scorecard);renderOutcomes(s.outcomes);renderAgyCompare(s.agy_compare);renderNextUp(nextUpRest(s.agy_queue,s.tasks));{const pd=document.getElementById('spii'),q=s.pii;if(q){pd.textContent=q.text;pd.style.color=q.level==='ok'?'':(q.level==='due'?'#e0b040':'#e07070')}else{pd.textContent='—';pd.style.color=''}}{if(s.tz)TZ=s.tz;const n=s.intake,el=document.getElementById('sintake');if(n&&n.at){const k=Number(n.taken)||0;el.textContent='Last checked '+fmt({hour:'numeric',minute:'2-digit',hourCycle:'h12'},n.at)+' · took '+k+' issue'+(k===1?'':'s')+(n.blocked?' · blocked ('+n.blocked+')':'')}else{el.textContent='not checked yet'}}renderStrip(C,F);setTabBadge('inbox',C.needs_owner);setTabBadge('archived',s.archived);document.querySelector('#pa b').textContent=s.active;
renderFilters(C,F,s);
if(s.tz)TZ=s.tz;if(s.auto_archive_hours!=null)AA_HOURS=s.auto_archive_hours;const rk=LANE+'|'+(STATUS||'')+'|'+Array.from(REPOS).sort().join(',');const k=JSON.stringify(s.tasks.map(t=>[rk,t.id,t.title,t.status_text,t.ci_hold,t.issue_num,expanded.has(t.id),t.archived,t.plan_cost,t.timing&&[t.timing.started_at,t.timing.queued_at,t.timing.finished_at,t.timing.in_progress,t.timing.review_rounds,Math.floor((t.timing.paused_quota_s||0)/60)],t.lane,t.agy_pickup,t.claude_split,t.claude_total,t.waiting_since&&Math.floor(Date.now()/60000),t.agy_status&&[t.agy_status.ts,Math.floor(Date.now()/10000)],t.state,t.reason,t.run_only,FACTORY_PAUSED,t.held_from,t.cost,t.over_budget,t.outcome,t.plan_md&&t.plan_md.length,t.models,t.last,t.issue_url,t.resume_at,t.agy_round,t.quota_wait_at,t.agy_cmd,t.agy_wait,t.agy_usage,t.automerge_at,inboxGroup(t),s.agy_queue,t.pr_url,t.deployable,t.merged_at,t.deployed_at,t.last_deploy_at,t.auto_archive_at,(t.state==='landed'&&!t.archived?Math.floor(Date.now()/60000):0),s.auto_archive_hours,t.archived_at,t.archive_kind,t.stalled,t.idle_minutes,t.needs_kind,t.retry_in_s!=null?(t.retry_in_s>=60?Math.round(t.retry_in_s/60):t.retry_in_s):null,recentAll]));if(k===sig){for(const id of open){const el=document.querySelector('.card[data-id="'+CSS.escape(id)+'"] .feed');if(el)loadFeed(id,el)}return}sig=k;
const changed=new Set();for(const t of s.tasks){if(prevState.has(t.id)&&prevState.get(t.id)!==t.state)changed.add(t.id);prevState.set(t.id,t.state)}
const b=document.getElementById('board');if(!s.tasks.length){cardKeys.clear();if(C.total===0){b.innerHTML='<div class=empty>No tasks yet.</div>'}else{b.innerHTML='<div class=empty>No tasks match these filters <button id=clr type=button>Clear</button></div>';document.getElementById('clr').onclick=clearFilters}return}const cards=[];for(const t of s.tasks){let h='';
const issueNum=t.issue_num!=null?t.issue_num:(t.issue_url?t.issue_url.split('/').pop():null);
const prNum=prNumOf(t.pr_url),isExp=expanded.has(t.id),stxt=t.status_text||t.last||'',age=cardAge(t);
const depDone=num(t.last_deploy_at)&&num(t.merged_at)&&t.last_deploy_at>=t.merged_at;
const depAge=depDone?(ago(t.last_deploy_at)||'just now'):'';
if(!isExp&&(t.state==='landed'||t.archived)){
const ov=[];
if(t.plan_md)ov.push('<button type=button role=menuitem class=planb>'+planL(t)+'</button>');
ov.push('<button type=button role=menuitem class=fb>'+(open.has(t.id)?'Hide':'Events')+'</button>');
if(t.deployable)ov.push('<button type=button role=menuitem class=depb data-repo="'+esc(t.repo)+'" title="Build + recreate this repo\\'s containers on the NAS at current main, then run migrations. Human-gated — coxd does the work; watch Events for progress.">Deploy ▸</button>');
if(t.archived)ov.push('<button type=button role=menuitem class=arb data-mode=unarchive title="Bring this task back into the normal board view.">Unarchive</button>');
else if(t.archivable&&!visArch(t))ov.push(archBtn(t,true));
const wallStr=t.timing&&num(t.timing.wall_s)&&t.timing.wall_s>0?'<span class=meta>'+esc(dur(t.timing.wall_s))+'</span>':'';
h+='<div class="card one'+(changed.has(t.id)?' flash':'')+'" id="task-'+esc(t.id)+'" data-id="'+esc(t.id)+'" data-state="'+esc(t.state)+'">'+badgeHtml(t)+
'<button type=button class=ctitle aria-expanded="false"><span>'+esc(t.title||t.id)+'</span><span class=chev aria-hidden=true>▸</span></button>'+
'<span class=meta>'+esc(t.repo)+'</span>'+
(t.pr_url?'<a class="meta cilnk" href="'+esc(t.pr_url)+'" target=_blank rel=noopener>PR'+(prNum?' #'+esc(prNum):'')+' ↗</a>':'')+
(depDone?'<span class=meta>deployed ✓ '+esc(depAge)+'</span>':'')+
(t.cost?'<span class=meta>'+esc(usd(t.cost))+'</span>':'')+
wallStr+
(age?'<span class=meta>'+esc(age)+'</span>':'')+
(t.state==='landed'&&!t.archived?'<span class="meta aa">'+esc(archiveText(t,AA_HOURS,Date.now()/1000))+'</span>':'')+
(visArch(t)?archBtn(t):'')+ovHtml(ov)+(t.deployable?'<span class=depmsg></span>':'')+'</div>';
}else{
const metaParts=[esc(t.repo),issueNum!=null?(t.issue_url?'<a href="'+esc(t.issue_url)+'" target=_blank rel=noopener class=cilnk>#'+esc(String(issueNum))+'</a>':'#'+esc(String(issueNum))):'',age?esc(age):''].filter(Boolean).join(' · ');
const prim=!t.archived&&t.state==='waiting_agy'?agyCardHtml(t):!t.archived&&t.choice?agyChoiceHtml(t.choice):(!isExp&&(primHtml(t,prNum)||visArch(t))?'<div class="crow cact">'+primHtml(t,prNum)+(visArch(t)?archBtn(t):'')+'</div>':'');
h+='<div class="card'+(t.needs_you?' needs':'')+(changed.has(t.id)?' flash':'')+'" id="task-'+esc(t.id)+'" data-id="'+esc(t.id)+'" data-state="'+esc(t.state)+'"><div class=ctop>'+badgeHtml(t)+'<span class="lane '+(t.lane==='agy'?'agy':'')+'">'+(t.lane==='agy'?'AGY':'CLAUDE')+'</span>'+
(t.outcome&&OUTCOMES.indexOf(t.outcome)>=0?'<span class="pill oc oc-'+t.outcome+'" title="Outcome: '+t.outcome+'">'+t.outcome+'</span>':'')+
(t.auto_fixed?'<span class="chip" title="review findings the worker fixed without paging you">'+esc(t.auto_fixed+' auto-fixed')+'</span>':'')+
(t.needs_kind==='auto-retry'&&t.retry_in_s!=null?'<span class="chip" title="Transient failure — coxd will retry once automatically">Auto-retry in '+esc(fmtRetry(t.retry_in_s))+'</span>':'')+
(t.over_budget?'<span class="chip budget" title="'+esc('Claude cost $'+(t.cost||0).toFixed(2)+' exceeds $'+(t.budget||3).toFixed(2)+' budget')+'">over budget</span>':'')+
(t.cost?'<span class=cost>'+esc(usd(t.cost))+'</span>':'')+'</div>'+
'<button type=button class=ctitle aria-expanded="'+(isExp?'true':'false')+'"><span>'+esc(t.title||t.id)+'</span><span class=chev aria-hidden=true>'+(isExp?'▾':'▸')+'</span></button>'+
'<div class=meta>'+metaParts+'</div>'+
(t.stalled?'<div class=meta><span class="chip warn">No activity for '+esc(fmtIdle(t.idle_minutes))+'</span></div>':'')+
compactPipe(t.stage,t.stages)+
(t.ci_hold?'<div class="stxt cihold" style="color:var(--warn,#b8860b)">'+esc(t.ci_hold)+'</div>':(stxt?'<div class=stxt>'+esc(stxt)+'</div>':''))+
prim+
'<div class=cdet'+(isExp?'':' hidden')+'>'+
vpipe(t.stage,t.models,t.stages,t.agy_round?{1:'round '+t.agy_round}:null,t.lane==='claude'&&!!t.stages)+
'<div class=idrow><code class=slug title="'+esc(t.id)+'">'+esc(midTrunc(t.id,30))+'</code><button type=button class="gbtn cidb" data-cmd="'+esc(t.id)+'">Copy id</button></div>'+
(t.archived?'<div class=was>was: '+esc(t.state)+(t.reason?', '+esc(t.reason):'')+'</div>':'')+
(t.cost&&t.plan_cost!=null?'<div class=meta>$'+t.cost.toFixed(3)+' (plan $'+t.plan_cost.toFixed(3)+')</div>':'')+
timingLine(t)+
(t.lane==='agy'?agyDetailHtml(t):'')+
(t.quota_wait_at?'<div class=meta>Review waits for Claude reset at '+esc(new Date(t.quota_wait_at*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit',timeZone:TZ}))+'</div>':'')+
(depDone?'<div class=meta>deployed ✓ '+esc(depAge)+'</div>':'')+
(t.pr_url&&(t.archived||t.state!=='pr_ready')?'<div class=meta><a class=cilnk href="'+esc(t.pr_url)+'" target=_blank rel=noopener>Open PR'+(prNum?' #'+esc(prNum):'')+' ↗</a></div>':'')+
planCardHtml(t)+
actionRow(t)+
(!t.archived&&t.active||!t.archived&&t.state==='waiting_agy'?'<div class="sconf spconf" hidden><span>'+(t.state==='waiting_agy'?'Remove this agy card? Any commits already pushed stay on the branch.':'Stop this task now? Committed work is kept and you can resume with a note later.')+'</span><button type=button class=spno>Cancel</button><button type=button class="spyes danger">'+(t.state==='waiting_agy'?'Remove card':'Stop task')+'</button></div><span class=spmsg></span>':'')+
(!t.archived&&t.active?'<div class="sconf hconf" hidden><span>Hold this task now? Work not yet committed is saved as a local WIP commit (never pushed). Press Continue later to resume.</span><button type=button class=hdno>Cancel</button><button type=button class="hdyes danger">Hold task</button></div>':'')+
'<span class=hdmsg role=status></span>'+
(!t.archived&&t.deployable?'<span class=depmsg></span>':'')+
(!t.archived&&t.state==='pr_ready'&&t.resumable?'<div class=retryrow><button type=button class=rsb title="Review found something? Sends your note to the same session; the fix is gated, re-reviewed and pushed to this same PR.">Send fixes with a note</button><input class=rsnote hidden placeholder="what needs fixing?"><button type=button class=rsgo hidden>Send note</button><span class=rsmsg></span></div>':'')+
(!t.archived&&t.approve_auto?'<div class=retryrow><button type=button class=aab data-repo="'+esc(t.repo)+'" title="This repo earned a clean-merge streak. Approving lets coxd merge its PRs without you — only this button enables it.">Approve auto-merge</button><span class=aamsg></span></div>':'')+
'<div class="feed'+(open.has(t.id)?' open':'')+'"></div></div></div>'}
cards.push([t.id,cardKey(t),h,inboxGroup(t)])}
// Keyed in-place reconcile (issue #173): replace only cards whose own key changed, and never one the user is editing.
// Issue #176: one ordered list of group headers + cards; headers are non-card nodes keyed by data-grp.
const grpMap={hold:'hold',needs:'needs',ready:'ready',mac:'agy',running:'running',queued:'queued'};
const items=[];for(const[gk,gl]of GROUPS){const g=cards.filter(c=>c[3]===gk);if(!g.length)continue;const gn=F.status==='stalled'?g.length:(grpMap[gk]?C.status[grpMap[gk]]:g.length);items.push({hdr:gk,text:gl+' ('+gn+')'});const vis=gk==='recent'&&!recentAll?g.slice(0,RECENT_LIMIT):g;for(const c of vis)items.push({card:c});if(gk==='recent'&&g.length>RECENT_LIMIT)items.push({more:gk,text:recentAll?'Show fewer':'Show all ('+g.length+')'})}
const wantG=new Set(items.filter(i=>i.hdr).map(i=>i.hdr)),wantCards=new Set(items.filter(i=>i.card).map(i=>i.card[0])),wantMore=items.some(i=>i.more);
for(const n of [...b.childNodes]){if(n.nodeType!==1)continue;if(n.dataset.grp!==undefined){if(!wantG.has(n.dataset.grp))n.remove();continue}if(n.dataset.more!==undefined){if(!wantMore)n.remove();continue}if(!n.classList.contains('card')||!wantCards.has(n.dataset.id)){cardKeys.delete(n.dataset.id);n.remove()}}
const have=new Map(),haveG=new Map();let haveMore=null;for(const n of b.children){if(n.dataset.grp!==undefined)haveG.set(n.dataset.grp,n);else if(n.dataset.more!==undefined)haveMore=n;else have.set(n.dataset.id,n)}let pending=false,prev=null;
for(const it of items){let el;
if(it.hdr){el=haveG.get(it.hdr);if(!el){el=document.createElement('h3');el.className='grp';el.dataset.grp=it.hdr}if(el.textContent!==it.text)el.textContent=it.text}
else if(it.more){el=haveMore;if(!el){el=document.createElement('button');el.type='button';el.className='gbtn rmore';el.dataset.more=it.more;el.onclick=()=>{recentAll=!recentAll;sig=null;if(LAST)render(LAST)}}if(el.textContent!==it.text)el.textContent=it.text}
else{const[id,key,html]=it.card;el=have.get(id);const mk=()=>{const d=document.createElement('div');d.innerHTML=html;const n=d.firstElementChild;bindCard(n,id);return n};
if(!el){el=mk();cardKeys.set(id,key)}
else if(cardKeys.get(id)!==key){if(cardBusy(el)&&forceCard!==id)pending=true;else{const n=mk();el.replaceWith(n);el=n;cardKeys.set(id,key)}}
else if(open.has(id))loadFeed(id,el.querySelector('.feed'))}
const want=prev?prev.nextElementSibling:b.firstElementChild;if(el!==want)b.insertBefore(el,want);prev=el}
forceCard=null;if(roFocus){const tg=document.querySelector('.card[data-id="'+CSS.escape(roFocus)+'"] .rotag');if(tg){tg.focus();roFocus=null}}if(pending)sig=null}
let toastT=null;
function hideToast(){if(toastT){clearTimeout(toastT);toastT=null}const el=document.getElementById('toast');if(el){el.hidden=true;el.innerHTML=''}}
function showToast(msg,actionLabel,fn,ms=8000){hideToast();const el=document.getElementById('toast');if(!el)return;el.innerHTML='<span>'+esc(msg)+'</span>'+(actionLabel?'<button type=button class=tact>'+esc(actionLabel)+'</button>':'');el.hidden=false;if(actionLabel&&fn){const b=el.querySelector('.tact');if(b)b.onclick=async()=>{b.disabled=true;hideToast();try{await fn()}catch(e){alert(e)}}}if(ms>0)toastT=setTimeout(hideToast,ms)}
async function handleArchive(arb){const card=arb.closest('.card'),id=card&&card.dataset.id;if(!id)return;const mode=arb.dataset.mode;if(card)closeMenus(card,false);if(mode==='archive'&&(arb.dataset.state||(card&&card.dataset.state))==='needs_human'){if(!confirm('Archiving stops coxd resuming and reminding you about this task. Archive?'))return}arb.disabled=true;try{const r=await(await fetch('/api/task/'+id+'/'+mode,{method:'POST'})).json();if(r.error){alert(r.error);arb.disabled=false}else{sig=null;if(mode==='archive'){showToast('Archived.','Undo',async()=>{const u=await(await fetch('/api/task/'+id+'/unarchive',{method:'POST'})).json();if(u.error)alert(u.error);else{sig=null;if(curView==='archived')loadArchived()}},8000)}else if(curView==='archived'){loadArchived()}}}catch(e){alert(e);arb.disabled=false}}
function bindCard(c,id){const f=c.querySelector('.feed');if(f&&open.has(id))loadFeed(id,f);
const ct=c.querySelector('.ctitle');
if(ct)ct.onclick=()=>{const on=!expanded.has(id);if(on)expanded.add(id);else expanded.delete(id);forceCard=id;sig=null;if(LAST)render(LAST);const nc=document.querySelector('.card[data-id="'+CSS.escape(id)+'"] .ctitle');if(nc)nc.focus()};
for(const ovf of c.querySelectorAll('.ovf')){const ovb=ovf.querySelector('.ovb'),ovm=ovf.querySelector('.ovm');if(!ovb||!ovm)continue;
ovb.onclick=e=>{e.stopPropagation();const on=ovm.hidden;closeMenus(document,false);if(on){ovm.hidden=false;ovb.setAttribute('aria-expanded','true');ovm.style.right='';ovm.style.left='';if(ovm.getBoundingClientRect&&ovm.getBoundingClientRect().left<8){ovm.style.right='auto';ovm.style.left='0'}if(e.detail===0){const it=ovm.querySelector('[role=menuitem]');if(it)it.focus()}}};
ovm.onkeydown=e=>{const items=Array.from(ovm.querySelectorAll('[role=menuitem]'));if(e.key==='Escape'){e.preventDefault();e.stopPropagation();closeMenus(ovf,true)}else if(e.key==='ArrowDown'||e.key==='ArrowUp'){e.preventDefault();if(!items.length)return;const idx=items.indexOf(document.activeElement);const nxt=e.key==='ArrowDown'?(idx+1)%items.length:(idx-1+items.length)%items.length;items[nxt].focus()}else if(e.key==='Tab'){closeMenus(ovf,false)}}}
for(const fb of c.querySelectorAll('.fb'))fb.onclick=()=>{closeMenus(c,false);if(!f){open.add(id);expanded.add(id);forceCard=id;sig=null;if(LAST)render(LAST);return}if(open.has(id)){open.delete(id);f.classList.remove('open')}else{open.add(id);f.classList.add('open');loadFeed(id,f)}c.querySelectorAll('.fb').forEach(b=>b.textContent=open.has(id)?'Hide':'Events')};
const cidb=c.querySelector('.cidb');if(cidb)cidb.onclick=()=>copyCmd(cidb);
for(const arb of c.querySelectorAll('.arb'))arb.onclick=()=>handleArchive(arb);
const aab=c.querySelector('.aab');if(aab)aab.onclick=async()=>{if(!confirm('Approve auto-merge for '+aab.dataset.repo+'?'))return;aab.disabled=true;try{const r=await(await fetch('/api/repo/'+encodeURIComponent(aab.dataset.repo)+'/approve-auto-merge',{method:'POST'})).json();if(r.error){alert(r.error);aab.disabled=false}else{sig=null}}catch(e){alert(e);aab.disabled=false}};
const qtry=c.querySelector('.qtry'),qmsg=c.querySelector('.qmsg');if(qtry)qtry.onclick=async()=>{qtry.disabled=true;if(qmsg)qmsg.textContent='releasing…';try{const r=await(await fetch('/api/task/'+id+'/release-quota',{method:'POST',headers:{'Content-Type':'application/json'},body:'{"all":true}'})).json();if(r.error){if(qmsg)qmsg.textContent='✗ '+r.error;qtry.disabled=false}else{sig=null}}catch(e){if(qmsg)qmsg.textContent='✗ '+e;qtry.disabled=false}};
const cam=c.querySelector('.cam'),cammsg=c.querySelector('.cammsg');if(cam)cam.onclick=async()=>{cam.disabled=true;if(cammsg)cammsg.textContent='cancelling…';try{const r=await(await fetch('/api/task/'+id+'/cancel-automerge',{method:'POST'})).json();if(r.error){if(cammsg)cammsg.textContent='✗ '+r.error;cam.disabled=false}else{sig=null}}catch(e){if(cammsg)cammsg.textContent='✗ '+e;cam.disabled=false}};
const depb=c.querySelector('.depb'),depmsg=c.querySelector('.depmsg');
if(depb)depb.onclick=async()=>{closeMenus(c,false);if(!confirm('Deploy '+depb.dataset.repo+' at current main to the NAS?\\n\\nThis builds images, recreates containers, and runs migrations — coxd runs the repo\\'s deploy script on the NAS.'))return;depb.disabled=true;depb.textContent='deploying…';if(depmsg)depmsg.textContent='';try{const r=await(await fetch('/api/task/'+id+'/deploy',{method:'POST'})).json();if(r.error){if(depmsg)depmsg.textContent='✗ '+r.error;depb.disabled=false;depb.textContent='Deploy ▸'}else{if(depmsg)depmsg.textContent='building on the NAS — watch Events; you\\'ll get a ping when done';open.add(id);if(f){f.classList.add('open');loadFeed(id,f)}c.querySelectorAll('.fb').forEach(b=>b.textContent='Hide')}}catch(e){if(depmsg)depmsg.textContent='✗ '+e;depb.disabled=false;depb.textContent='Deploy ▸'}};
c.querySelectorAll('.step[data-stage]').forEach(stepEl=>{stepEl.onclick=()=>{const s=parseInt(stepEl.dataset.stage,10);
feedFilter.set(id,feedFilter.get(id)===s?undefined:s);open.add(id);if(f){f.classList.add('open');loadFeed(id,f)}c.querySelectorAll('.fb').forEach(b=>b.textContent='Hide')}});
for(const ab of c.querySelectorAll('.agyc'))ab.onclick=async()=>{for(const x of c.querySelectorAll('.agyc'))x.disabled=true;try{const r=await(await fetch('/api/task/'+id+'/agy-choice',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({choice:ab.dataset.choice})})).json();if(r.error){alert(r.error);for(const x of c.querySelectorAll('.agyc'))x.disabled=false}else{sig=null}}catch(e){alert(e)}};
const agyb=c.querySelector('.agyb');if(agyb)agyb.onclick=()=>copyCmd(agyb);
const planb=c.querySelector('.planb');if(planb)planb.onclick=()=>{closeMenus(c,false);const pl=c.querySelector('.agyplan');if(!pl){planOpen.add(id);expanded.add(id);forceCard=id;sig=null;if(LAST)render(LAST);return}pl.hidden=!pl.hidden;if(pl.hidden)planOpen.delete(id);else planOpen.add(id);planb.textContent=pl.hidden?'View plan':'Hide plan'};
const spb=c.querySelector('.spb'),spconf=c.querySelector('.spconf'),spno=c.querySelector('.spno'),spyes=c.querySelector('.spyes'),spmsg=c.querySelector('.spmsg');
if(spb&&spconf)spb.onclick=()=>{closeMenus(c,false);spconf.hidden=!spconf.hidden;if(spmsg)spmsg.textContent=''};
if(spno&&spconf)spno.onclick=()=>{spconf.hidden=true};
if(spyes){const spLbl=spyes.textContent;spyes.onclick=async()=>{spyes.disabled=true;spyes.textContent='stopping…';if(spmsg)spmsg.textContent='';try{const r=await(await fetch('/api/task/'+id+'/stop',{method:'POST'})).json();if(r.error){if(spmsg)spmsg.textContent='✗ '+r.error;spyes.disabled=false;spyes.textContent=spLbl}else{spconf.hidden=true;sig=null}}catch(e){if(spmsg)spmsg.textContent='✗ '+e;spyes.disabled=false;spyes.textContent=spLbl}}}
const hdb=c.querySelector('.hdb'),hconf=c.querySelector('.hconf'),hdmsg=c.querySelector('.hdmsg');
async function holdNow(btn){btn.disabled=true;if(hdmsg)hdmsg.textContent='holding…';try{const r=await(await fetch('/api/task/'+id+'/hold',{method:'POST'})).json();if(r.error){if(hdmsg)hdmsg.textContent='✗ '+r.error;btn.disabled=false}else{if(hconf)hconf.hidden=true;sig=null}}catch(e){if(hdmsg)hdmsg.textContent='✗ '+e;btn.disabled=false}}
if(hdb)hdb.onclick=()=>{if(hconf){closeMenus(c,false);hconf.hidden=!hconf.hidden;if(hdmsg)hdmsg.textContent='';if(!hconf.hidden){const y=hconf.querySelector('.hdyes');if(y)y.focus()}}else holdNow(hdb)};
const hdno=c.querySelector('.hdno'),hdyes=c.querySelector('.hdyes');
if(hdno&&hconf)hdno.onclick=()=>{hconf.hidden=true;if(hdb)hdb.focus()};
if(hdyes)hdyes.onclick=()=>holdNow(hdyes);
const rob=c.querySelector('.runonly'),romsg=c.querySelector('.romsg');
if(rob)rob.onclick=async()=>{rob.disabled=true;if(romsg)romsg.textContent='starting…';try{const r=await(await fetch('/api/task/'+id+'/run-only',{method:'POST'})).json();if(r.error){if(romsg)romsg.textContent='✗ '+r.error;rob.disabled=false;rob.focus()}else{roFocus=id;sig=null}}catch(e){if(romsg)romsg.textContent='✗ '+e;rob.disabled=false;rob.focus()}};
const cnb=c.querySelector('.cnb'),cnmsg=c.querySelector('.cnmsg');
if(cnb)cnb.onclick=async()=>{cnb.disabled=true;if(cnmsg)cnmsg.textContent='continuing…';try{const r=await(await fetch('/api/task/'+id+'/continue',{method:'POST'})).json();if(r.error){if(cnmsg)cnmsg.textContent='✗ '+r.error;cnb.disabled=false}else{sig=null}}catch(e){if(cnmsg)cnmsg.textContent='✗ '+e;cnb.disabled=false}};
const rtb=c.querySelector('.rtb');if(rtb)rtb.onclick=async()=>{closeMenus(c,false);const warn=rtb.dataset.pr?'This task already has an open PR — Retry from scratch starts a SECOND implementation and will likely open a duplicate PR. Merge or close the existing PR first, or use Resume with a note instead. Continue anyway?':'Retry from scratch discards this session\\'s context and starts over from the original brief. Continue?';if(!confirm(warn))return;rtb.disabled=true;rtb.textContent='retrying…';try{const r=await(await fetch('/api/task/'+id+'/retry',{method:'POST'})).json();if(r.error){alert(r.error);rtb.disabled=false;rtb.textContent='Retry from scratch'}else{sig=null}}catch(e){alert(e);rtb.disabled=false;rtb.textContent='Retry from scratch'}};
const rsb=c.querySelector('.rsb'),rsnote=c.querySelector('.rsnote'),rsgo=c.querySelector('.rsgo'),rsmsg=c.querySelector('.rsmsg');
if(rsb)rsb.onclick=()=>{rsb.hidden=true;rsnote.hidden=false;rsgo.hidden=false;rsnote.focus()};
if(rsgo)rsgo.onclick=async()=>{const note=rsnote.value.trim();if(!note){rsmsg.textContent='note required';return}rsgo.disabled=true;rsmsg.textContent='resuming…';
try{const r=await(await fetch('/api/task/'+id+'/resume',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({note})})).json();
if(r.error){rsmsg.textContent='✗ '+r.error;rsgo.disabled=false}else{rsnote.value='';sig=null}}catch(e){rsmsg.textContent='✗ '+e;rsgo.disabled=false}}}
const nb=document.getElementById('nb'),dp=document.getElementById('dp'),drepo=document.getElementById('drepo'),disslist=document.getElementById('disslist'),dmsg=document.getElementById('dmsg');
nb.onclick=()=>{if(curView!=='inbox'){dp.hidden=false;loadRepos();location.hash='#inbox';return}dp.hidden=!dp.hidden;if(!dp.hidden)loadRepos()};
async function loadRepos(){try{const d=await(await fetch('/api/repos')).json();drepo.innerHTML='<option value="">— pick a repo —</option>'+(d.repos||[]).map(r=>'<option value="'+esc(r.path)+'">'+esc(r.name)+'</option>').join('')}catch(e){}}
document.getElementById('dload').onclick=async()=>{if(!drepo.value){dmsg.textContent='pick a repo';return}dmsg.textContent='loading issues…';try{const d=await(await fetch('/api/issues?repo='+encodeURIComponent(drepo.value))).json();if(d.error){dmsg.textContent='✗ '+d.error;return}if(!(d.issues||[]).length){dmsg.textContent='no open issues';disslist.hidden=true;return}disslist.innerHTML='<option value="">— pick an issue ('+d.issues.length+') —</option>'+d.issues.map(i=>'<option value="'+esc(i.url)+'">#'+i.number+' '+esc(i.title)+'</option>').join('');disslist.hidden=false;dmsg.textContent=''}catch(e){dmsg.textContent='✗ '+e}};
disslist.onchange=()=>{if(disslist.value)document.getElementById('diss').value=disslist.value};
document.getElementById('dgo').onclick=async()=>{const body={repo:drepo.value,issue:document.getElementById('diss').value.trim(),brief:document.getElementById('dbrief').value.trim()};if(!body.repo){dmsg.textContent='pick a repo';return}if(!body.issue&&!body.brief){dmsg.textContent='pick an issue or write a brief';return}dmsg.textContent='dispatching…';try{const d=await(await fetch('/api/dispatch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)})).json();if(d.error){dmsg.textContent='✗ '+d.error;return}dmsg.textContent='✓ queued '+d.id;document.getElementById('diss').value='';document.getElementById('dbrief').value='';disslist.hidden=true;sig=null}catch(e){dmsg.textContent='✗ '+e}};
let es=null;
function connect(){if(es)es.close();const q=showArchived?'?all=1':'';es=new EventSource('/events'+q);es.onopen=()=>{lastMsg=Date.now();setConn('live')};es.onmessage=e=>{lastMsg=Date.now();setConn('live');render(JSON.parse(e.data))};es.onerror=()=>setConn('reconnecting');
fetch('/api/tasks'+q).then(r=>r.json()).then(render).catch(()=>{})}
function curF(){return{lane:LANE,repos:Array.from(REPOS),archived:showArchived,status:STATUS}}
function syncUrl(){try{history.replaceState(null,'',location.pathname+buildQuery(curF())+location.hash)}catch(e){}}
function refilter(){sig=null;syncUrl();if(LAST)render(LAST)}
function setLane(l){LANE=l;refilter()}
function setStatus(k){STATUS=STATUS===k?null:k;refilter()}
function toggleRepo(r){if(REPOS.has(r))REPOS.delete(r);else REPOS.add(r);refilter()}
function toggleArchived(){showArchived=!showArchived;sig=null;syncUrl();connect()}
function clearFilters(){const a=showArchived;LANE='all';REPOS.clear();STATUS=null;showArchived=false;if(a){sig=null;syncUrl();connect()}else refilter()}
function stripHtml(C,F){const st=(C&&C.status)||{};const defs=[['needs','Needs you',1,'warn'],['ready','Ready to merge',1,'ok'],['agy','Waiting on agy',0,'warn'],['running','Running',0,'work'],['queued','Queued',0,''],['quota','Quota',0,'warn'],['hold','On hold',0,'warn'],['stalled','Stalled',0,'warn']];let h='';for(const[k,lbl,keep,tone]of defs){const n=Number(st[k])||0,on=F&&F.status===k;if(!n&&!keep&&!on)continue;const cls='sc'+(tone&&n?' sc-'+tone:'');h+='<button type=button class="'+cls+'"'+(k==='stalled'?' id=pst':'')+' data-status="'+k+'" aria-pressed="'+(on?'true':'false')+'">'+lbl+' <b>'+n+'</b></button>'}return h}
function renderStrip(C,F){const el=document.getElementById('sstrip');if(!el)return;const sk=JSON.stringify([C.status,F.status]);if(sk===ssig)return;ssig=sk;const fa=document.activeElement,key=fa&&fa.closest&&fa.closest('#sstrip')?fa.dataset.status:null;el.innerHTML=stripHtml(C,F);if(key){const b=el.querySelector('[data-status="'+key+'"]');if(b)b.focus()}}
function renderFilters(C,F,s){const n=s.archived||0,ls=document.getElementById('lseg'),rc=document.getElementById('rchips'),fs=document.getElementById('fsum');const names=Array.from(new Set(Object.keys(C.repos).concat(F.repos))).sort();const fk=JSON.stringify([C.lane,C.repos,F,n,s.archive_days]);if(fk!==fsig){fsig=fk;const fa=document.activeElement,key=fa&&fa.closest&&fa.closest('#lseg,#rchips')?(fa.dataset.lane?['lane',fa.dataset.lane]:fa.dataset.repo?['repo',fa.dataset.repo]:['arch','']):null,sl=rc.scrollLeft;ls.innerHTML=[['all','All'],['claude','Claude'],['agy','agy']].map(x=>'<button type=button data-lane="'+x[0]+'" aria-pressed="'+(F.lane===x[0])+'">'+x[1]+' <b>'+C.lane[x[0]]+'</b></button>').join('');rc.innerHTML=names.map(r=>'<button type=button class=rc data-repo="'+esc(r)+'" aria-pressed="'+F.repos.includes(r)+'">'+esc(r)+' <b>'+(C.repos[r]||0)+'</b></button>').join('')+(n||showArchived?'<button type=button class="rc arch" data-arch=1 aria-pressed="'+showArchived+'" title="'+esc('landed/failed tasks older than '+s.archive_days+' days ('+(showArchived?'shown':'hidden')+')')+'">Archived <b>'+n+'</b></button>':'');rc.scrollLeft=sl;if(key){const p=key,el=p[0]==='lane'?ls.querySelector('[data-lane="'+p[1]+'"]'):p[0]==='repo'?Array.from(rc.querySelectorAll('[data-repo]')).find(e=>e.dataset.repo===p[1]):rc.querySelector('[data-arch]');if(el)el.focus()}}const on=F.lane!=='all'||F.repos.length>0||F.archived||!!F.status;fs.hidden=!on;if(on)document.getElementById('fsumt').textContent='Showing '+C.shown+' of '+C.total}
document.getElementById('sstrip').onclick=e=>{const b=e.target.closest('button[data-status]');if(b)setStatus(b.dataset.status)};document.getElementById('lseg').onclick=e=>{const b=e.target.closest('button[data-lane]');if(b)setLane(b.dataset.lane)};document.getElementById('rchips').onclick=e=>{const b=e.target.closest('button');if(!b)return;if(b.dataset.arch)toggleArchived();else if(b.dataset.repo!=null)toggleRepo(b.dataset.repo)};document.getElementById('fclr').onclick=clearFilters;
window.addEventListener('popstate',()=>{const f=parseFilters(location.search),a=showArchived;LANE=f.lane;REPOS=new Set(f.repos);STATUS=f.status;showArchived=f.archived;sig=null;if(a!==showArchived)connect();else if(LAST)render(LAST)});
// --- session-mined rule suggestions (issue #7) — captain approves/rejects, never auto-applied ---
async function loadSuggestions(){try{const d=await(await fetch('/api/suggestions')).json();const list=d.suggestions||[],rr=d.rules||{};const sec=document.getElementById('sug'),ul=document.getElementById('suglist');
const rrepos=Object.keys(rr).filter(r=>(rr[r].rules||[]).length);
if(!list.length&&!rrepos.length){sec.hidden=true;return}sec.hidden=false;
const byRepo={};for(const s of list){(byRepo[s.repo]=byRepo[s.repo]||[]).push(s)}
let h='';for(const repo of [...new Set([...Object.keys(byRepo),...rrepos])].sort()){const b=rr[repo];h+='<div class=meta style="margin-top:8px"><b>'+esc(repo)+'</b>'+(b?' · rules ~'+b.tokens+'/'+b.budget+' tokens'+(b.over_budget?' <b style="color:#f85149">OVER BUDGET</b>':''):'')+'</div>';
for(const s of (byRepo[repo]||[])){h+='<div class=card style="padding:10px;margin-top:6px"><div>'+esc(s.text)+'</div>'+
(s.quotes||[]).map(q=>'<div class=last style="opacity:.7">"'+esc(q)+'"</div>').join('')+
'<div class=meta>'+s.sessions+' sessions · ~'+s.tokens+' tokens · '+esc(s.source||'')+'</div>'+
'<div class=retryrow><button class=sug-ok data-id="'+s.id+'">Approve</button><button class=sug-no data-id="'+s.id+'">Reject</button></div></div>'}
for(const r of (b?b.rules:[])){h+='<div class=card style="padding:10px;margin-top:6px"><div>'+esc(r.rule)+'</div><div class=meta>loaded · ~'+r.tokens+' tokens</div>'+
'<div class=retryrow><button class=rule-retire data-repo="'+esc(repo)+'" data-rule="'+esc(r.rule)+'">Retire</button></div></div>'}}
ul.innerHTML=h;
ul.querySelectorAll('.sug-ok').forEach(b=>b.onclick=async()=>{b.disabled=true;try{const r=await(await fetch('/api/suggestion/'+b.dataset.id+'/approve',{method:'POST'})).json();if(r.error){alert(r.error);b.disabled=false}else{loadSuggestions()}}catch(e){alert(e);b.disabled=false}});
ul.querySelectorAll('.sug-no').forEach(b=>b.onclick=async()=>{b.disabled=true;try{const r=await(await fetch('/api/suggestion/'+b.dataset.id+'/reject',{method:'POST'})).json();if(r.error){alert(r.error);b.disabled=false}else{loadSuggestions()}}catch(e){alert(e);b.disabled=false}});
ul.querySelectorAll('.rule-retire').forEach(b=>b.onclick=async()=>{const reason=prompt('Why retire this rule? (evidence it caused harm or is stale)');if(!reason||!reason.trim())return;b.disabled=true;try{const r=await(await fetch('/api/rule/retire',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({repo:b.dataset.repo,rule:b.dataset.rule,reason})})).json();if(r.error){alert(r.error);b.disabled=false}else{loadSuggestions()}}catch(e){alert(e);b.disabled=false}});
}catch(e){}}
document.getElementById('sugtoggle').onclick=()=>{const l=document.getElementById('suglist');l.hidden=!l.hidden;document.getElementById('sugtoggle').textContent=l.hidden?'Show':'Hide'};
loadSuggestions();setInterval(loadSuggestions,15000);
// --- System sheet (⋯): factory switch, intake, privacy denylist, restart — in-page confirms, no confirm()/alert() ---
function sysOpen(on){document.getElementById('sys').hidden=!on;document.getElementById('sysb').setAttribute('aria-expanded',on?'true':'false');if(on){document.getElementById('sysx').focus()}else{for(const id of ['fconf','rconf'])document.getElementById(id).hidden=true;for(const id of ['fmsg','rmsg'])document.getElementById(id).textContent=''}}
document.getElementById('sysb').onclick=()=>sysOpen(document.getElementById('sys').hidden);
document.getElementById('sysbd').onclick=()=>sysOpen(false);document.getElementById('sysx').onclick=()=>sysOpen(false);
addEventListener('keydown',e=>{if(e.key==='Escape'&&!document.getElementById('sys').hidden){sysOpen(false);document.getElementById('sysb').focus()}});
let facPending=null;
document.getElementById('fsw').onclick=()=>{facPending=!FACTORY_PAUSED;document.getElementById('fconfq').textContent=facPending?'Turn the factory OFF? Running tasks finish; nothing new starts.':'Turn the factory ON? It will start queued work.';document.getElementById('fconf').hidden=false;document.getElementById('fmsg').textContent=''};
document.getElementById('fno').onclick=()=>{facPending=null;document.getElementById('fconf').hidden=true};
document.getElementById('fyes').onclick=async()=>{if(facPending===null)return;const m=document.getElementById('fmsg'),y=document.getElementById('fyes');y.disabled=true;try{const r=await(await fetch('/api/factory',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({paused:facPending})})).json();if(r.error){m.textContent='✗ '+r.error}else{renderFactory(r);document.getElementById('fconf').hidden=true;facPending=null}}catch(e){m.textContent='✗ '+e}y.disabled=false};
document.getElementById('rb').onclick=()=>{document.getElementById('rconf').hidden=false;document.getElementById('rmsg').textContent=''};
document.getElementById('rno').onclick=()=>{document.getElementById('rconf').hidden=true};
document.getElementById('ryes').onclick=async()=>{const m=document.getElementById('rmsg'),y=document.getElementById('ryes');y.disabled=true;try{const r=await(await fetch('/api/restart',{method:'POST'})).json();document.getElementById('rconf').hidden=true;m.textContent=r.error?'✗ '+r.error:'Restarting — the board will go blank for a few seconds.'}catch(e){document.getElementById('rconf').hidden=true;m.textContent='Restarting — the board will go blank for a few seconds.'}y.disabled=false};
function archivedRows(tasks){return(tasks||[]).filter(t=>t&&t.archived).slice().sort((a,b)=>(Number(b.archived_at||b.archive_at_est)||0)-(Number(a.archived_at||a.archive_at_est)||0))}
function renderArchived(rows,archiveDays){const el=document.getElementById('archlist');if(!el)return;if(!rows.length){el.innerHTML='<div class=empty>No archived tasks.</div>';return}const days=archiveDays!=null?archiveDays:14;let h='';for(const t of rows){const prNum=prNumOf(t.pr_url),nowS=Date.now()/1000;const when=t.archive_kind==='manual'||num(t.archived_at)?'Archived by you '+(num(t.archived_at)?ago(Math.min(t.archived_at,nowS)):'recently'):'Auto-archived (>'+days+' days)'+(num(t.archive_at_est)?' ~'+ago(Math.min(t.archive_at_est,nowS)):'');h+='<div class="card archcard" data-id="'+esc(t.id)+'" data-state="'+esc(t.state)+'"><div class=archrow><div class=archmain><div class=archtitle>'+esc(t.title||t.id)+'</div><div class=meta>'+esc(t.repo)+(t.pr_url?' · <a class=cilnk href="'+esc(t.pr_url)+'" target=_blank rel=noopener>PR'+(prNum?' #'+esc(prNum):'')+' ↗</a>':'')+'</div><div class=was>was: '+esc(t.state)+(t.reason?', '+esc(t.reason):'')+'</div><div class=meta>'+esc(when)+'</div></div><button type=button class=arb data-mode=unarchive title="Bring this task back into the normal board view.">Unarchive</button></div></div>'}el.innerHTML=h;for(const arb of el.querySelectorAll('.arb'))arb.onclick=()=>handleArchive(arb)}
async function loadArchived(){const el=document.getElementById('archlist'),cnt=document.getElementById('archcnt');try{const r=await fetch('/api/tasks?all=1');if(!r.ok)throw 0;const d=await r.json();setTabBadge('archived',d.archived);const rows=archivedRows(d.tasks);if(cnt)cnt.textContent=rows.length?rows.length+' task'+(rows.length===1?'':'s'):'';renderArchived(rows,d.archive_days)}catch(e){if(el)el.innerHTML='<div class=empty>Could not load archived tasks.</div>'}}
let OC=null,OSIG='',OOPEN='',OFOLD=false;
function issueStale(r,iv){return !!r.error||(num(r.age_s)&&r.age_s>2*(iv||600))}
function issueSummaryText(rs){let t=0,n=0,u=0;for(const r of(rs||[])){if(num(r.total)){t+=r.total;n+=num(r.not_queued)?r.not_queued:0}else u++}return 'Open issues: '+t+' open, '+n+' not queued'+(u?' \u00b7 '+u+' not read yet':'')}
function issueChipHtml(r,iv,open){const nm=esc(r.name),has=num(r.total)&&num(r.not_queued),stale=has&&issueStale(r,iv);const body=has?'<b>'+r.total+'</b> open, <b>'+r.not_queued+'</b> not queued':'<b>\u2014</b> open';const age=has&&num(r.age_s)&&stale?' \u00b7 '+esc(dur(r.age_s))+' old':'';const lab=has?nm+': '+r.total+' open issues, '+r.not_queued+' not queued'+(num(r.age_s)?', last read '+dur(r.age_s)+' ago':'')+(r.error?', last refresh failed':''):nm+': open issues not read yet';return '<button type=button class="oc'+(stale?' oc-stale':'')+'" data-oc="'+nm+'" aria-expanded="'+(open?'true':'false')+'" aria-controls=odet aria-label="'+lab+'">'+nm+' '+body+age+'</button>'}
function issueFoldHtml(rs,open,iv,openName){return '<button type=button id=ofold aria-expanded="'+(open?'true':'false')+'" aria-controls=orchips>'+esc(issueSummaryText(rs))+' <span aria-hidden=true>'+(open?'\u25be':'\u25b8')+'</span></button>'+(open?'<span id=orchips>'+(rs||[]).map(r=>issueChipHtml(r,iv,r.name===openName)).join('')+'</span>':'')}
function issueRowHtml(i,k,now){const u=String(i.url||''),ok=u.startsWith('https://github.com/'),t=Date.parse(i.created_at),age=isFinite(t)?dur(Math.max(0,(now-t)/1000))+' old':'';const w=k==='waiting'?(num(i.waits_for)?'waits for #'+esc(i.waits_for):'waits for an issue'):'';const meta=[age,i.size?'size '+i.size:'no size label',w].filter(Boolean).join(' \u00b7 ');const ttl=esc(i.title||'(no title)');return '<li><span class=on>#'+esc(i.number)+'</span>'+(ok?'<a href="'+esc(u)+'" target=_blank rel="noopener noreferrer">'+ttl+'</a>':'<span>'+ttl+'</span>')+'<span class=om>'+esc(meta)+'</span></li>'}
function issueListHtml(r,now){if(!r.groups)return '<p class=dim>'+(r.error?'Could not read this repo\u2019s issues yet.':'Not read yet.')+'</p>';const defs=[['not_queued','Not queued'],['queued','Queued (coxd-ready)'],['waiting','Waiting (coxd-waiting)'],['working','Working'],['needs_you','Needs you']];return defs.map(d=>{const rows=r.groups[d[0]]||[];return '<h4>'+d[1]+' <span>'+rows.length+'</span></h4>'+(rows.length?'<ul>'+rows.map(i=>issueRowHtml(i,d[0],now)).join('')+'</ul>':'<p class=dim>None</p>')}).join('')}
function renderIssueRow(d,force){const row=document.getElementById('orow'),det=document.getElementById('odet');if(!row||!det||!d)return;const rs=d.repos||[];const sig=JSON.stringify([rs.map(r=>[r.name,r.total,r.not_queued,r.error,num(r.age_s)?Math.floor(r.age_s/60):null,r.groups]),OOPEN,OFOLD]);if(sig===OSIG&&!force)return;OSIG=sig;if(!rs.length){row.hidden=true;det.hidden=true;return}const fa=document.activeElement,inRow=fa&&fa.closest&&fa.closest('#orow'),fFold=inRow&&fa.id==='ofold',key=inRow&&!fFold?fa.dataset.oc:null;if(OOPEN&&!rs.some(r=>r.name===OOPEN))OOPEN='';row.hidden=false;row.innerHTML=issueFoldHtml(rs,OFOLD,d.interval_s,OOPEN);if(fFold){const fb=document.getElementById('ofold');if(fb)fb.focus()}else if(key){const b=Array.from(row.querySelectorAll('[data-oc]')).find(x=>x.dataset.oc===key);if(b)b.focus()}const cur=OFOLD?rs.find(r=>r.name===OOPEN):null;if(cur){det.hidden=false;det.setAttribute('aria-label','Open issues in '+cur.name);det.innerHTML='<button type=button id=oclose>Close</button>'+issueListHtml(cur,Date.now())}else{det.hidden=true;det.innerHTML=''}}
function toggleIssueFold(){OFOLD=!OFOLD;if(!OFOLD)OOPEN='';renderIssueRow(OC,true);const b=document.getElementById('ofold');if(b)b.focus()}
function toggleIssueRepo(name){const was=OOPEN;OOPEN=was===name?'':name;renderIssueRow(OC,true);if(!OOPEN){const b=Array.from(document.querySelectorAll('#orow [data-oc]')).find(x=>x.dataset.oc===(was||name));if(b)b.focus()}else{const det=document.getElementById('odet');if(det)det.focus()}}
async function loadIssueCounts(){try{const r=await fetch('/api/issue-counts');if(!r.ok)throw 0;OC=await r.json();renderIssueRow(OC,false)}catch(e){}}
document.getElementById('orow').addEventListener('click',e=>{if(e.target.closest&&e.target.closest('#ofold')){toggleIssueFold();return}const b=e.target.closest&&e.target.closest('[data-oc]');if(b)toggleIssueRepo(b.dataset.oc)});
document.getElementById('odet').addEventListener('click',e=>{if(e.target.id==='oclose')toggleIssueRepo(OOPEN)});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&OOPEN&&(e.target.closest&&e.target.closest('#orow,#odet')))toggleIssueRepo(OOPEN)});
loadIssueCounts();setInterval(()=>{if(!document.hidden)loadIssueCounts()},60000);
// --- read-only CI status tab (issue #169) ---
function ciGhUrl(u){return typeof u==='string'&&u.startsWith('https://github.com/')?u:null}
function ciLink(u,label,title){const s=ciGhUrl(u),t=title?' title="'+esc(title)+'"':'';return s?'<a class=cilnk href="'+esc(s)+'" target=_blank rel=noopener'+t+'>'+esc(label)+'</a>':(t?'<span'+t+'>'+esc(label)+'</span>':esc(label))}
function ciPrLink(slug,n){if(n==null)return '';const ok=typeof slug==='string'&&/^[\\w.-]+\\/[\\w.-]+$/.test(slug);return ok?ciLink('https://github.com/'+slug+'/pull/'+encodeURIComponent(String(n)),'#'+String(n)):esc('#'+String(n))}
function ciTaskLink(tid){if(!tid)return '';return '<a class=cilnk href="#task-'+esc(tid)+'" data-tid="'+esc(tid)+'">task</a>'}
function ciVerdictPill(v){if(!v||typeof v!=='object')return '';const st=v.state==='stuck'?'stuck':(v.state==='busy'?'busy':'ok');const ic=st==='stuck'?'⛔':(st==='busy'?'●':'✓');const lbl=st==='stuck'?'Stuck':(st==='busy'?'Busy':'OK');return '<span class="pill civerd cv-'+st+'">'+ic+' '+lbl+'</span>'}
function ciWaitHtml(q){const wl=q.wait_level==='red'?'red':(q.wait_level==='amber'?'amber':'');const ic=wl==='red'?'⛔ ':(wl==='amber'?'⚠ ':'');const cls=wl?'ciwait-'+wl:'meta';return '<span class="'+cls+'">'+ic+'waited '+esc(dur(q.waited_s))+'</span>'}
function openCiTask(tid){if(!tid)return;expanded.add(tid);sig=null;const h='#task-'+encodeURIComponent(tid);if(location.hash!==h)location.hash=h;else setView('inbox');if(LAST)render(LAST);requestAnimationFrame(()=>{const el=document.querySelector('.card[data-id="'+CSS.escape(tid)+'"]');if(el)el.scrollIntoView({block:'center'})})}
document.getElementById('cibody').addEventListener('click',e=>{const a=e.target&&e.target.closest?e.target.closest('a[data-tid]'):null;if(!a)return;e.preventDefault();openCiTask(a.dataset.tid)});
document.getElementById('cibody').addEventListener('toggle',e=>{const d=e.target;if(!d||!d.matches||!d.matches('details.cidim'))return;const k=d.dataset&&d.dataset.k;if(!k)return;if(d.open)ciOpenSet.add(k);else ciOpenSet.delete(k)},true);
function syncTaskHash(){const h=String(location.hash||'');if(!h.startsWith('#task-'))return;let tid='';try{tid=decodeURIComponent(h.slice(6))}catch(e){tid=h.slice(6)}if(!tid)return;expanded.add(tid);sig=null;if(LAST){render(LAST);requestAnimationFrame(()=>{const el=document.querySelector('.card[data-id="'+CSS.escape(tid)+'"]');if(el)el.scrollIntoView({block:'center'})})}}
function ciStepCount(note){if(typeof note!=='string')return null;const p="CI steps the local gate can't run: ";if(!note.startsWith(p))return null;const body=note.slice(p.length).trim();if(!body)return null;const items=body.split(', ').map(s=>s.trim()).filter(Boolean);return items.length||null}
function ciOnlyLabel(n){return 'Tests that only run on GitHub'+(n!=null?' ('+n+')':'')}
function ciOnlyDetails(key,summaryLabel,bodyHtml){return '<details class="cidim" data-k="'+esc(key)+'"'+(typeof ciOpenSet!=='undefined'&&ciOpenSet.has(key)?' open':'')+'><summary>'+esc(summaryLabel)+'</summary><div>'+bodyHtml+'</div></details>'}
function ciAge(ts,now){if(typeof ts!=='number'||!isFinite(ts))return '';const n=typeof now==='number'&&isFinite(now)?now:Date.now()/1000;const age=n-ts;if(age<0)return '';const d=dur(age);return d?' · checked '+d+' ago':''}
function heavyTestsHtml(m,now){if(!m||typeof m!=='object')return'';const where=m.where==='Split'?'GitHub and NAS':m.where;const left=Number(m.left).toLocaleString('en-US'),lim=Number(m.limit).toLocaleString('en-US');return '<div class=card id=heavytests><div class=row style="flex-wrap:wrap"><b>Heavy tests run on '+esc(where)+'</b><span class=spacer></span><span class=meta>'+esc(left)+' of '+esc(lim)+' free GitHub minutes left this month'+(!m.old?esc(ciAge(m.checked_ts,now)):'')+'</span></div>'+(m.old?'<div class=cinote>Not updated since '+esc(fmtTime(m.checked_ts))+'</div>':'')+'</div>'}
function ciCancelOk(slug,q){return !!q&&typeof slug==='string'&&Number(q.waited_s)>2700&&Number.isInteger(q.id)&&q.id>0}
function ciCancelKey(slug,q){return slug+'#'+q.id}
function ciCancelBtn(slug,q){if(!ciCancelOk(slug,q))return '';const k=ciCancelKey(slug,q),st=ciCancelState[k]||{},nm=q.name||q.short_name||'',busy=st.s==='busy',open=st.s==='confirm'||busy;return '<button type=button class=cicancel data-cact=open data-slug="'+esc(slug)+'" data-rid="'+esc(q.id)+'" data-fk="'+esc(k)+':open" aria-expanded="'+(open?'true':'false')+'" aria-label="'+esc('Cancel this run: '+nm)+'"'+(busy?' disabled':'')+'>Cancel this run</button><span class=cicmsg role=status>'+(st.s==='msg'?esc(st.t||''):(busy?'Cancelling…':''))+'</span>'}
function ciCancelConfirm(slug,q){if(!ciCancelOk(slug,q))return '';const k=ciCancelKey(slug,q),st=ciCancelState[k]||{};if(st.s!=='confirm'&&st.s!=='busy')return '';const dis=st.s==='busy'?' disabled':'',nm=q.name||q.short_name||'',at=' data-slug="'+esc(slug)+'" data-rid="'+esc(q.id)+'"';return '<div class=ciconf role=group aria-label="'+esc('Confirm cancelling: '+nm)+'"><span>Cancel this waiting run? It only stops this one attempt.</span><span><b>'+esc(nm)+'</b> · waited '+esc(dur(q.waited_s))+'</span>'+(q.dependabot?'<span>Dependabot stays on and will try again.</span>':'')+'<span class=cicbtns><button type=button class="go danger" data-cact=go'+at+' data-fk="'+esc(k)+':go"'+dis+'>Cancel run</button><button type=button data-cact=keep'+at+' data-fk="'+esc(k)+':keep"'+dis+'>Keep it</button></span></div>'}
function ciCancelPrune(rs){const live=new Set();for(const r of rs){if(!r||!Array.isArray(r.queue))continue;for(const q of r.queue){if(q&&Number.isInteger(q.id))live.add(r.slug+'#'+q.id)}}for(const k of Object.keys(ciCancelState)){if(!live.has(k))delete ciCancelState[k]}}
function renderCi(d){const el=document.getElementById('cibody');if(!d||typeof d!=='object'){el.innerHTML='<div class=empty>Could not load CI status.</div>';return}
if(d.loading&&!(d.repos&&d.repos.length)){el.innerHTML='<div class=empty>Loading CI status…</div>';return}
const rs=Array.isArray(d.repos)?d.repos:[];ciLast=d;ciCancelPrune(rs);
const upd=d.generated_at?'updated '+fmtTime(d.generated_at):'';
let h='<div class=row><b>CI status</b><span class=spacer></span><span class=meta>'+esc(upd)+'</span></div>';
h+=heavyTestsHtml(d.heavy_tests);
if(!rs.length){el.innerHTML=h+'<div class=empty>No GitHub repos found.</div>';return}
const fullRepos=[],hostedQuiet=[];
for(const repo of rs){const st=repo.verdict&&repo.verdict.state;const hasQ=Array.isArray(repo.queue)&&repo.queue.length>0;const hasX=Array.isArray(repo.quarantine_expired)&&repo.quarantine_expired.length>0;if(repo.hosted&&st!=='stuck'&&!hasQ&&!hasX)hostedQuiet.push(repo);else fullRepos.push(repo)}
for(const repo of fullRepos){const sum=repo.summary||{};const slugOk=typeof repo.slug==='string'&&/^[\\w.-]+\\/[\\w.-]+$/.test(repo.slug);
const hdr=slugOk?ciLink('https://github.com/'+repo.slug+'/actions',repo.slug):esc(repo.slug);
h+='<div class=card><div class=row style="flex-wrap:wrap">'+ciVerdictPill(repo.verdict)+'<b>'+hdr+'</b>'+(!repo.runners_visible?'<span class=pill>runners not visible</span>':repo.hosted?'<span class=pill>GitHub-hosted</span>':'')+'</div>';
if(repo.hold&&repo.hold.text){h+='<div class="cinote cihold">'+esc(repo.hold.text)+'</div>'}
if(repo.verdict&&repo.verdict.reason){h+='<div class=meta style="margin-top:4px">'+esc(repo.verdict.reason)+'</div>'}
if(repo.ci_note){h+=ciOnlyDetails('repo:'+repo.slug,ciOnlyLabel(ciStepCount(repo.ci_note)),esc(repo.ci_note))}
if(repo.dependabot_note){h+='<div class=cinote>'+esc(repo.dependabot_note)+'</div>'}
if(Array.isArray(repo.quarantine_expired)){for(const q of repo.quarantine_expired){h+='<div class=cinote>Quarantine expired '+esc(String(q.expiry))+': '+esc(String(q.test_id))+' - fix the test or remove the entry via a reviewed PR</div>'}}
h+='<div class=cisum>';
if(repo.runners_visible&&!repo.hosted){h+='<span class=pill>idle <b>'+esc(String(Number(sum.idle)||0))+'</b></span><span class=pill>busy <b>'+esc(String(Number(sum.busy)||0))+'</b></span><span class=pill>offline <b>'+esc(String(Number(sum.offline)||0))+'</b></span>'}
h+='<span class=pill>running <b>'+esc(String(Number(sum.jobs_running)||0))+'</b></span><span class=pill>waiting <b>'+esc(String(Number(sum.jobs_waiting)||0))+'</b></span></div>';
if(repo.runs_error){h+='<div class=meta style="color:var(--bad);margin-top:6px">'+esc(repo.runs_error)+'</div>'}
if(!repo.runners_visible){h+='<div class=meta style="margin-top:8px">runners not visible</div>'}
else if(repo.hosted){h+='<div class=meta style="margin-top:8px">GitHub-hosted</div>'}
else{const rlist=Array.isArray(repo.runners)?repo.runners:[];h+='<details class=cidet><summary>Runners ('+rlist.length+')</summary><div class=cilist>';
for(const r of rlist){const st=r.status==='offline'?'offline':(r.busy?'busy':'idle');const dc=r.status==='offline'?'off':(r.busy?'busy':'idle');
h+='<div class=row><span class="cidot '+dc+'"></span><span>'+esc(r.name)+'</span><span class=meta>'+esc(st)+'</span>';
if(r.job){h+='<span>'+ciLink(r.url,r.job)+'</span>';if(r.run_name&&r.run_name!==r.job)h+='<span class=meta>('+esc(r.run_name)+')</span>';if(r.pr!=null)h+=ciPrLink(repo.slug,r.pr);if(r.minutes!=null)h+='<span class=meta>'+esc(String(r.minutes))+'m</span>'}
h+='</div>'}h+='</div></details>'}
const running=Array.isArray(repo.running)?repo.running:[];
if(running.length){h+='<div class=cihdr>Running</div><div class=cilist>';
for(const rn of running){const rnLbl=rn.short_name||rn.name||'';const rnTitle=rn.name||rnLbl;h+='<div class=row><span>'+ciLink(rn.url,rnLbl,rnTitle)+'</span>'+(rn.branch?'<span class=meta>'+esc(rn.branch)+'</span>':'')+((rn.prs||[]).map(p=>ciPrLink(repo.slug,p)).join(' '))+(rn.task_id?ciTaskLink(rn.task_id):'')+(rn.elapsed_s!=null?'<span class=meta>'+esc(dur(rn.elapsed_s))+'</span>':'')+(ciGhUrl(rn.url)?ciLink(rn.url,'logs'):'')+'</div>'}
h+='</div>'}
const queue=Array.isArray(repo.queue)?repo.queue:[];
h+='<div class=cihdr>Queue</div>';
if(!queue.length){h+='<div class=meta>no waiting runs</div>'}
else{h+='<div class=cilist>';for(const q of queue){const qLbl=q.short_name||q.name||'';const qTitle=q.name||qLbl;h+='<div class=row><span title="'+esc(qTitle)+'">'+esc(qLbl)+'</span>'+(q.branch?'<span class=meta>'+esc(q.branch)+'</span>':'')+((q.prs||[]).map(p=>ciPrLink(repo.slug,p)).join(' '))+(q.task_id?ciTaskLink(q.task_id):'')+ciWaitHtml(q)+(ciGhUrl(q.url)?ciLink(q.url,'logs'):'')+ciCancelBtn(repo.slug,q)+'</div>'+ciCancelConfirm(repo.slug,q)}h+='</div>'}
h+='</div>'}
if(hostedQuiet.length){let hRun=0,hWait=0;const slugs=hostedQuiet.map(r=>{const s=r.summary||{};const rn=Number(s.jobs_running)||0,wt=Number(s.jobs_waiting)||0;hRun+=rn;hWait+=wt;const ok=typeof r.slug==='string'&&/^[\\w.-]+\\/[\\w.-]+$/.test(r.slug);const lbl=ok?ciLink('https://github.com/'+r.slug+'/actions',r.slug):esc(r.slug);return lbl+(rn?' <span class=meta>('+rn+' running)</span>':'')});
const noteRepos=hostedQuiet.filter(r=>r.ci_note),notes=noteRepos.map(r=>esc(r.slug)+': '+esc(r.ci_note));let total=0;for(const r of noteRepos){const c=ciStepCount(r.ci_note);if(c==null){total=null;break}total+=c}
h+='<div class="card cihosted"><span class=pill>GitHub-hosted</span><span>'+slugs.join(', ')+'</span><span class=meta>'+hRun+' running · '+hWait+' waiting</span>'+(notes.length?'<div style="flex:1 1 100%">'+ciOnlyDetails('hosted',ciOnlyLabel(total),notes.join('<br>'))+'</div>':'')+'</div>'}
el.innerHTML=h}
const ciOpenSet=new Set();
const ciCancelState={};let ciLast=null;
function ciRerender(fk){if(ciLast)renderCi(ciLast);if(fk){const el=document.querySelector('[data-fk="'+CSS.escape(fk)+'"]');if(el&&!el.disabled)el.focus()}}
async function ciCancelGo(slug,rid){const k=slug+'#'+rid;ciCancelState[k]={s:'busy'};ciRerender();let msg='Could not cancel this run.';try{const r=await fetch('/api/ci/cancel-run',{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify({slug:slug,run_id:Number(rid)})});const j=await r.json().catch(()=>({}));msg=r.ok&&j.ok===true?(j.message||'Run cancelled.'):(typeof j.error==='string'&&j.error?j.error:msg)}catch(e){msg='Could not reach the board. Try again.'}ciCancelState[k]={s:'msg',t:msg};ciRerender(k+':open');loadCi()}
document.getElementById('cibody').addEventListener('click',e=>{const b=e.target&&e.target.closest?e.target.closest('button[data-cact]'):null;if(!b||b.disabled)return;const slug=b.dataset.slug,rid=b.dataset.rid,k=slug+'#'+rid,a=b.dataset.cact;if(a==='open'){if((ciCancelState[k]||{}).s==='confirm'){delete ciCancelState[k];ciRerender(k+':open')}else{ciCancelState[k]={s:'confirm'};ciRerender(k+':keep')}}else if(a==='keep'){delete ciCancelState[k];ciRerender(k+':open')}else if(a==='go')ciCancelGo(slug,rid)});
let ciOpen=false,ciTimer=null,curView=null;
const VIEWS=['inbox','ci','spend','archived'];
function viewFromHash(){const h=String(location.hash||'');if(h.startsWith('#task-'))return 'inbox';const v=h.replace(/^#\\/?/,'').toLowerCase();return VIEWS.includes(v)?v:'inbox'}
function setTabBadge(v,n){const el=document.getElementById('tb-'+v);if(!el)return;n=Number(n)||0;el.hidden=n<=0;el.textContent=n>99?'99+':String(n)}
// Badge = repos with a stuck/failed verdict (verdicts land in a later issue; absent field -> 0). Accepts verdict as a string or {state}.
function ciBadgeCount(d){const rs=d&&Array.isArray(d.repos)?d.repos:[];let n=0;for(const r of rs){if(!r||typeof r!=='object')continue;const v=r.verdict,st=v&&typeof v==='object'?v.state:v;if(st==='stuck'||st==='failed')n++}return n}
async function loadCi(){try{const r=await fetch('/api/ci');if(!r.ok)throw 0;const d=await r.json();setTabBadge('ci',ciBadgeCount(d));if(ciOpen){const ae=document.activeElement,fk=ae&&ae.dataset?ae.dataset.fk:null;renderCi(d);if(fk){const el=document.querySelector('[data-fk="'+CSS.escape(fk)+'"]');if(el&&!el.disabled)el.focus()}}}catch(e){if(ciOpen)document.getElementById('cibody').innerHTML='<div class=empty>Could not load CI status.</div>'}}
function setView(v){if(!VIEWS.includes(v))v='inbox';const changed=v!==curView;curView=v;for(const n of VIEWS)document.getElementById('v-'+n).hidden=n!==v;for(const a of document.querySelectorAll('#tabs a')){const on=a.dataset.view===v;a.classList.toggle('on',on);if(on)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current')}
syncTopBars();
ciOpen=v==='ci';if(ciTimer){clearInterval(ciTimer);ciTimer=null}if(ciOpen){loadCi();ciTimer=setInterval(loadCi,15000)}
if(v==='spend')applySpOpen();
if(v==='archived')loadArchived();
if(changed)window.scrollTo(0,0)}
{const f=parseFilters(location.search);LANE=f.lane;REPOS=new Set(f.repos);STATUS=f.status;showArchived=f.archived}
window.addEventListener('hashchange',()=>setView(viewFromHash()));
window.addEventListener('hashchange',syncTaskHash);
setView(viewFromHash());
syncTaskHash();
if(!ciOpen)loadCi();setInterval(()=>{if(!ciOpen&&!document.hidden)loadCi()},60000);
startWatch();
</script></body></html>"""


if __name__ == "__main__":
    if os.environ.get("COXD_OWNER_USER"):
        ensure_admin_token()
    uvicorn.run(app, host="0.0.0.0", port=8791, log_level="warning")  # noqa: S104
