"""coxd serve — the supervisor (DESIGN-V35).

ONE long-running process that (a) serves the board and (b) runs queued tasks as
asyncio tasks, up to a concurrency cap, all against the single store. This IS the
orchestrator daemon — no watcher, no pid files, no polling of log files. On the
NAS it runs 24/7 so AFK is real; if it restarts, the store is the truth and
in-flight sessions resume.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
import traceback

import agy_handoff
import autoarchive
import automerge
import board
import ci_backpressure
import factory
import intake
import issue_counts
import landed
import loop
import postgrade
import prune
import quota
import ready_digest
import rebase
import registry
import roles
import store
import triage
import uvicorn
import watchdog

_CLEANUP_INTERVAL_S = 60
_PRUNE_INTERVAL_S = 86400
_AUTO_ARCHIVE_INTERVAL_S = 900
_POST_GRADE_INTERVAL_S = 86400

# Populated by `_runner`, read by `cancel()` — lets the board stop an in-flight
# task (kill its asyncio.Task, which propagates a CancelledError into whatever
# the Agent SDK call is awaiting) instead of the only prior option, which was
# racing it to `gh pr merge` before a mistaken /retry could finish redoing the
# work from scratch (see 2026-07-27 duplicate-PR-178/180 incident).
_running: dict[str, asyncio.Task] = {}
# Task ids a human stopped via `cancel()` (board Stop). A CancelledError only means
# "stopped by user" when the id is in here. Any other cancellation is either a coxd
# shutdown (leave the active state; `_reclaim_orphans` recovers it on restart) or an
# unexpected cancel while coxd keeps running (an SDK/anyio cancel scope leaking out of
# a finished call) - see `_record_cancel`.
_stopped_by_human: set[str] = set()
_user_stopped = _stopped_by_human  # older name, same set
# Subset of `_stopped_by_human` the human asked to HOLD (board Hold on a running task) rather
# than Stop: `_record_cancel` then saves a local WIP commit and parks the task `on_hold`
# instead of `needs_human`. Set BEFORE `cancel()`, like the stop set.
_hold_requests: set[str] = set()
_shutting_down: bool = False
# How long an unexplained cancel waits before it is treated as a coxd error. A real
# shutdown exits the process well within this, so the timer never fires and the task
# stays active for `_reclaim_orphans`.
_UNEXPECTED_CANCEL_GRACE_S = float(os.environ.get("COXD_UNEXPECTED_CANCEL_GRACE_S", "30"))

# reason markers set on orphans at restart so `_runner` knows HOW to recover each
# (see `_reclaim_orphans`): resume the preserved SDK session, or start fresh.
_AUTO_RESUME = "auto-resume-on-restart"
_AUTO_RETRY = "auto-retry-on-restart"
_QUOTA_NOTE = ("You were cut off by the usage limit and the window has now reset. Run "
               "`git status` and `git log` to see what is already done, then finish the "
               "task. If it was already complete, just confirm and stop. Do not push.")


def cancel(task_id: str) -> bool:
    task = _running.get(task_id)
    if task is None or task.done():
        return False
    _stopped_by_human.add(task_id)  # BEFORE cancel(): the handler reads it
    task.cancel()
    return True


def _finish_hold(task_id: str) -> None:
    """A human Hold cancelled this running task: save uncommitted work as a local WIP commit
    (never pushed), then park it `on_hold`. A failed commit still holds: the worktree is left
    as it is and an event says so. No needs_human state and no alert."""
    import wip
    t = store.get_task(task_id) or {}
    extra: dict = {}
    try:
        ok, detail = wip.commit_wip(t.get("worktree"), t.get("repo_path"))
    except Exception as e:  # noqa: BLE001 - a hold must never be lost to a commit problem
        ok, detail = False, type(e).__name__
    if ok:
        extra["wip"] = detail
        if detail == "committed":
            store.append_event(task_id, "held-wip", {"note": "uncommitted work saved as a "
                                                     "local WIP commit (not pushed)"})
    else:
        extra["wip_failed"] = detail
        store.append_event(task_id, "info", {
            "note": f"WIP commit failed ({detail}); worktree left as it is. Task is on hold."})
    state = t.get("state")
    if not state or store.hold_task(task_id, (state,), extra) is None:
        # The task moved on between the cancel and now: fall back to the Stop behaviour.
        store.set_state(task_id, "needs_human", "stopped-by-user")
        store.append_event(task_id, "error", {"error": "stopped by user"})


def _record_cancel(task_id: str) -> None:
    """Classify a CancelledError in a worker task. Call from inside the
    `except CancelledError` block (it formats the active traceback).

    - Human Stop (`cancel()`): park at needs_human / stopped-by-user.
    - coxd shutting down: leave the active state; `_reclaim_orphans` recovers it.
    - Anything else: record the stage and traceback now, leave the state alone, and
      after `_UNEXPECTED_CANCEL_GRACE_S` (only if coxd is still running) park it at
      needs_human / coxd-error so triage can retry it.
    """
    if not _shutting_down and task_id in _stopped_by_human:
        _stopped_by_human.discard(task_id)
        if task_id in _hold_requests:
            _hold_requests.discard(task_id)
            _finish_hold(task_id)
            return
        # Not retryable via /retry from here since real work may already be
        # committed; /resume is the un-stick.
        store.set_state(task_id, "needs_human", "stopped-by-user")
        store.append_event(task_id, "error", {"error": "stopped by user"})
        return
    _stopped_by_human.discard(task_id)
    _hold_requests.discard(task_id)
    t = store.get_task(task_id)
    stage = (t or {}).get("state")
    store.append_event(task_id, "info", {
        "note": "interrupted by coxd shutdown" if _shutting_down
        else ("interrupted by coxd shutdown or an unexpected cancel (not a human stop); "
              "parks as coxd-error if coxd is still running after the grace period"),
        "stage": stage,
        "traceback": traceback.format_exc()[-4000:],
    })
    if _shutting_down:
        return
    try:
        asyncio.get_running_loop().call_later(
            _UNEXPECTED_CANCEL_GRACE_S, _park_unexpected_cancel, task_id, stage)
    except RuntimeError:  # no running loop: nothing to wait for
        _park_unexpected_cancel(task_id, stage)


def _park_unexpected_cancel(task_id: str, stage: str | None) -> None:
    """Grace timer for `_record_cancel`: coxd is still up, so it was not a shutdown."""
    running = _running.get(task_id)
    if _shutting_down or (running is not None and not running.done()):
        return
    t = store.get_task(task_id)
    if not t or t.get("state") != stage:  # moved on (resumed, reclaimed, stopped)
        return
    store.set_state(task_id, "needs_human", "coxd-error")
    store.append_event(task_id, "error", {
        "error": "cancelled unexpectedly (not a human stop)", "stage": stage})
    loop._alert_needs_human(task_id)


def _reclaim_orphans() -> None:
    """A prior supervisor process (hard-killed, crashed, or replaced mid-task) can
    leave a task sitting in an active state (working/gating/fixing/reviewing/
    shipping/ci-watching) with no asyncio.Task driving it. Since _runner only ever
    creates tasks for things it pulls from queued_tasks() itself, anything already
    in an active state at THIS process's startup could not have been started by it
    — so it's orphaned by definition (see 2026-07-25 coxd stall).

    Recover it automatically rather than parking it at needs_human (the crash-resume
    bar: a restart must resume and ship, not demand a human). The recovery is chosen
    by how far the task got — pure state transitions here; `_runner` does the actual
    resume/retry when it next scans:
      - a PR is already open  → needs_human. Auto-retry would open a DUPLICATE PR
        (2026-07-27 dup-PR-178/180 incident) and re-shipping via resume could too;
        one human glance is the cheapest safe option and this is rare.
      - a session_id exists   → auto-RESUME: continue the preserved SDK session where
        it left off (no duplicated work, keeps any commits).
      - no session yet        → auto-RETRY fresh: it crashed during provisioning or the
        first worker call, before anything was committed — a clean re-run is safe."""
    # `on_hold` is deliberately NOT in this scan (nor in board._ACTIVE): a held task is parked
    # by a human and stays held across a restart until they press Continue.
    for t in store.list_tasks():
        if t["state"] not in board._ACTIVE:
            continue
        tid = t["id"]
        if t.get("pr_url"):
            store.set_state(tid, "needs_human", "orphaned-on-restart")
            store.append_event(tid, "error", {
                "error": f"orphaned after restart with an open PR ({t['pr_url']}) — "
                         "resume or close/merge the PR manually to avoid a duplicate",
            })
        elif t.get("session_id"):
            store.append_event(tid, "info", {
                "note": f"orphaned-on-restart: was '{t['state']}', re-queuing for auto-resume",
            })
            store.set_state(tid, "queued", _AUTO_RESUME)
            store.append_event(tid, "info", {
                "note": f"auto-resume queued after coxd restart (was '{t['state']}', "
                        "session preserved)",
            })
        else:
            store.append_event(tid, "info", {
                "note": f"orphaned-on-restart: was '{t['state']}', re-queuing for auto-retry",
            })
            store.set_state(tid, "queued", _AUTO_RETRY)
            store.append_event(tid, "info", {
                "note": f"auto-retry queued after coxd restart (was '{t['state']}', "
                        "no session/commits yet)",
            })


def _park_needs_human(task_id: str, reason: str) -> None:
    """Park a failed step. If the db is still locked the write is deferred as a
    compare-and-set from the state seen now: a task that was resumed / re-queued before the
    replay keeps its newer state. The alert decision is made when the park lands."""
    t = store.get_task(task_id) or {}
    expect, expect_reason = t.get("state"), t.get("reason")

    def park() -> None:
        if expect is None or not store.cas_state(task_id, expect, "needs_human", reason,
                                                 expect_reason=expect_reason):
            print(f"deferred park of {task_id} dropped: task moved on")
            return
        loop._alert_needs_human(task_id)  # the decision happens when the park lands

    park.__qualname__ = "set_state"
    store.write_or_defer(park)


async def _run_one(task_id: str, worker_model: str, review_model: str,
                   effort: str) -> None:
    _stopped_by_human.discard(task_id)  # a stale Stop must not label this run
    try:
        await loop.run_task(task_id, worker_model, review_model, worker_effort=effort)
    except quota.QuotaWait as q:
        quota.park(task_id, q.reset_at, q.stage)
    except asyncio.CancelledError:
        _record_cancel(task_id)
    except Exception as e:  # a crashing task must not take down the supervisor
        # A store write that was refused past every retry stops the step with a clear
        # reason (store-locked: <function>) instead of an opaque coxd-error. These two
        # writes may hit the same lock, so they are deferred (replayed each tick), not lost.
        locked = isinstance(e, store.LockGiveUp)
        reason = f"store-locked: {e.fn_name}" if locked else "coxd-error"
        store.write_or_defer(store.append_event, task_id, "error", {"error": str(e)[:500]})
        _park_needs_human(task_id, reason)  # alerts when it lands (after the error event)
    finally:
        _user_stopped.discard(task_id)
        _hold_requests.discard(task_id)


async def _run_one_ship(task_id: str) -> None:
    """Resume a task parked at the pre-ship point by CI back-pressure (see
    `loop._park_for_ci_hold`): straight into the ship tail, no new work. Same crash
    posture as `_run_one`."""
    _stopped_by_human.discard(task_id)
    try:
        await loop.ship_resume(task_id)
    except quota.QuotaWait as q:
        quota.park(task_id, q.reset_at, q.stage)
    except asyncio.CancelledError:
        _record_cancel(task_id)
    except Exception as e:  # a crashing task must not take down the supervisor
        store.set_state(task_id, "needs_human", "coxd-error")
        store.append_event(task_id, "error", {"error": str(e)})
        loop._alert_needs_human(task_id)  # after the error event: it decides hold vs page
    finally:
        _user_stopped.discard(task_id)
        _hold_requests.discard(task_id)


def _latest_resume_note(task_id: str) -> str:
    notes = [e["data"].get("note", "") for e in store.events(task_id)
             if e["kind"] == "resume-request"]
    return notes[-1] if notes else "Continue the task."


async def _run_one_resume(task_id: str, worker_model: str, review_model: str,
                          effort: str, note: str | None = None,
                          after_quota: bool = False, human_note: bool = False) -> None:
    """Auto-recovery for an orphan that had a live SDK session (see
    `_reclaim_orphans`): resume that session where it left off and re-run the
    gate->review->ship tail, instead of restarting from scratch. Same crash
    posture as `_run_one` — a failure lands at needs_human, never kills serve."""
    note = note or (_QUOTA_NOTE if after_quota
                    else "coxd restarted while this task was mid-flight — continue from "
                         "where you left off. Re-check the working tree first; some work "
                         "may already be committed.")
    _stopped_by_human.discard(task_id)
    try:
        await loop.resume_task(task_id, note, worker_model, review_model, worker_effort=effort,
                               human_note=human_note)
    except quota.QuotaWait as q:
        quota.park(task_id, q.reset_at, q.stage)
    except asyncio.CancelledError:
        _record_cancel(task_id)
    except Exception as e:  # a crashing task must not take down the supervisor
        store.set_state(task_id, "needs_human", "coxd-error")
        store.append_event(task_id, "error", {"error": str(e)})
        loop._alert_needs_human(task_id)  # after the error event: it decides hold vs page
    finally:
        _user_stopped.discard(task_id)
        _hold_requests.discard(task_id)


def _busy_repos() -> set[str]:
    """Repos that already have a running task (one task per repo at a time)."""
    repos = set()
    for tid in _running:
        t = store.get_task(tid)
        if t and t.get("repo"):
            repos.add(t["repo"])
    return repos


def _ownership_ready() -> bool:
    """False while deploy/entrypoint.sh is still re-owning /work in the background.
    The entrypoint exports COXD_OWNERSHIP_READY_FILE and creates it when the repair
    finished; unset (dev, tests, no worker user) means nothing to wait for."""
    flag = os.environ.get("COXD_OWNERSHIP_READY_FILE")
    return not flag or os.path.exists(flag)


async def _wait_ownership_ready() -> None:
    """Block a background loop (cleanup, prune) until the entrypoint's repair is done:
    they touch worktrees that the repair may still be re-owning."""
    while not _ownership_ready():
        await asyncio.sleep(1)


def _auto_retry_scan(worker_model: str, review_model: str, effort: str,
                     now: float | None = None, concurrency: int = 2) -> list[str]:
    """Schedule the ONE automatic retry for transient needs_human reasons (see
    triage.py). Stateless: the delay is measured from the task's last update, so a
    paused factory / quota wait just defers it (it fires once conditions clear)."""
    if factory.is_paused() or quota.blocked_until() is not None or not _ownership_ready():
        return []
    now = now or time.time()
    started = []
    busy = _busy_repos()
    for t in store.list_tasks():
        tid = t["id"]
        if len(_running) >= concurrency:
            break  # respect the concurrency cap; retry on a later pass
        if t["state"] != "needs_human" or tid in _running or store.is_archived(t):
            continue
        if ci_backpressure.is_held(t.get("repo_path")):
            continue  # repo's CI queue is deep: retry on a later pass
        if t.get("repo") in busy:
            continue  # same repo already has a running task; retry on a later pass
        if not triage.due(t, now):
            continue
        # record first: the event is the at-most-once guard, even across a crash. It
        # also lifts the held needs_human ping (loop._alert_needs_human): if this
        # retry ends in needs_human again, that one pings.
        busy.add(t.get("repo"))
        store.append_event(tid, triage.AUTO_RETRY_EVENT,
                           {"reason": t.get("reason"), "note": triage.AUTO_RETRY_NOTE})
        if t.get("session_id"):
            store.set_state(tid, "fixing")  # claim before the next scan
            _running[tid] = asyncio.create_task(
                _run_one_resume(tid, worker_model, review_model, effort,
                                note=triage.AUTO_RETRY_NOTE))
        else:  # nothing to resume and no PR: a clean re-run is safe
            store.set_state(tid, "queued", None)
        started.append(tid)
    return started


_last_started_repo: str | None = None


def fair_order(tasks: list[dict], after_repo: str | None = None,
               priority: list[str] | None = None) -> list[dict]:
    """Round-robin across repos (oldest-first within a repo) instead of globally
    oldest-first, so one busy repo can't starve the others. Rotation starts at the
    repo after `after_repo` (the one most recently started).

    `priority` (default: COXD_REPO_PRIORITY) layers strict tiers on top: each listed
    repo is its own tier, served before later-listed ones and before all unlisted
    repos; the unlisted repos form the last tier and share the round-robin. So a
    listed repo's backlog runs ahead of the rest, and fairness applies among peers."""
    if priority is None:
        priority = store.repo_priority()
    rank = {name: i for i, name in enumerate(priority)}
    tiers: dict[int, list[dict]] = {}
    for t in tasks:
        tiers.setdefault(rank.get(t.get("repo"), len(rank)), []).append(t)
    out: list[dict] = []
    for r in sorted(tiers):
        out.extend(_round_robin(tiers[r], after_repo))
    return out


def _round_robin(tasks: list[dict], after_repo: str | None) -> list[dict]:
    groups: dict[str | None, list[dict]] = {}
    for t in tasks:
        groups.setdefault(t.get("repo"), []).append(t)
    repos = list(groups)
    if after_repo in repos:
        i = repos.index(after_repo) + 1
        repos = repos[i:] + repos[:i]
    out: list[dict] = []
    while any(groups.values()):
        for r in repos:
            if groups[r]:
                out.append(groups[r].pop(0))
    return out


def _over_cap(repo: str | None) -> bool:
    """Soft cap: checked only when a task is about to start, so a task already
    running may push the repo past it; the repo then waits until the next day."""
    if not repo:
        return False
    cap = registry.daily_cost_cap(repo)
    return cap is not None and store.cost_today(repo) >= cap


def _note_lock(name: str, e: sqlite3.OperationalError) -> None:
    """A 'database is locked' that outlived the store's retry budget hit a background loop:
    log it and record a lock_wait health row (best-effort); the loop tries again next tick."""
    fn = getattr(e, "fn_name", None)
    waited = getattr(e, "waited_s", None)
    where = f" fn={fn} waited={waited:.1f}s" if fn and waited is not None else ""
    print(f"{name}: {type(e).__name__}: {str(e)[:100]}{where} — retrying next tick")
    # keeps the "<loop>:" prefix that readers of the health rows match on
    store.record_health("lock_wait", f"{name}:{where} err={str(e)[:100]}")


async def _runner_tick(concurrency: int, worker_model: str, review_model: str,
                       effort: str) -> None:
    if store.deferred_count():  # writes a give-up could not land: replay them (short try)
        await asyncio.to_thread(store.flush_deferred)
    for tid in [t for t, task in _running.items() if task.done()]:
        del _running[tid]
        _stopped_by_human.discard(tid)
    # Usage limit: re-queue parked tasks whose window has reset; while any are
    # still waiting, start nothing new — it would hit the same empty window.
    quota.release_due(_AUTO_RETRY)
    quota_blocked = quota.blocked_until() is not None
    # Factory OFF: start nothing new, except tasks the owner marked "run only this one";
    # whatever is already running finishes. Cap, per-repo limit and usage-limit wait apply.
    paused = factory.is_paused()
    if len(_running) < concurrency and not quota_blocked and _ownership_ready():
        busy = _busy_repos()
        global _last_started_repo
        capped: dict[str | None, bool] = {}  # one cap check per repo per tick
        ci_held: dict[str | None, bool] = {}  # one CI back-pressure check per repo per tick
        for t in fair_order(store.queued_tasks(run_only_only=paused), _last_started_repo):
            if len(_running) >= concurrency:
                break
            if t["id"] in _running or t.get("repo") in busy:
                continue
            if t.get("reason") in (None, "", agy_handoff.AGY_REPLAN):
                # Fresh / re-plan card whose issue closed or got a newer task:
                # retire it instead of planning it again. (Resume reasons are
                # deliberate and never superseded; a board /retry requeues with no
                # reason and is superseded like a fresh card.)
                try:
                    sup = await asyncio.to_thread(agy_handoff.superseded_reason, t)
                except Exception as e:  # noqa: BLE001 - fail open
                    print(f"supersede check failed for {t['id']}: {type(e).__name__}")
                    sup = None
                if sup is not None:
                    if store.supersede_task(t["id"], sup[0], sup[1]):
                        try:
                            await asyncio.to_thread(agy_handoff.delete_handoff_branch, t)
                        except Exception as e:  # noqa: BLE001 - best effort
                            print(f"handoff branch cleanup failed for {t['id']}: "
                                  f"{type(e).__name__}")
                    continue
            if t.get("repo") not in capped:
                capped[t.get("repo")] = _over_cap(t.get("repo"))
            if capped[t.get("repo")]:
                continue  # over its daily cost cap: waits for tomorrow, others run
            if t.get("repo") not in ci_held:
                ci_held[t.get("repo")] = ci_backpressure.is_held(t.get("repo_path"))
            if ci_held[t.get("repo")]:
                continue  # repo's CI queue is deep: waits, other repos still run
            if t.get("reason") == ci_backpressure.CI_HOLD_RESUME:
                _claim = "shipping"  # parked at the pre-ship point: straight to ship
            else:
                _claim = "fixing" if (
                    (t.get("reason") == board.HUMAN_RESUME and t.get("session_id"))
                    or (t.get("reason") in (_AUTO_RESUME, quota.QUOTA_RESUME)
                        and t.get("session_id"))) else "working"
            # Every store read this task needs happens BEFORE the claim: a lock that
            # outlives the retries must not strand a claimed card with nothing running.
            note = (_latest_resume_note(t["id"])
                    if t.get("reason") == board.HUMAN_RESUME and t.get("session_id") else None)
            # Claim atomically: the supersede lookup above awaited, so the card may
            # have been archived/stopped from the board meanwhile.
            if not store.cas_state(t["id"], "queued", _claim):
                continue
            ci_backpressure.mark_waiting(t["id"], False)  # claimed: no longer parked
            busy.add(t.get("repo"))
            _last_started_repo = t.get("repo")
            # An orphan reclaimed for auto-resume (session preserved) continues
            # its SDK session; everything else — fresh dispatches AND board /retry,
            # which clears the reason — starts from the brief.
            if t.get("reason") == ci_backpressure.CI_HOLD_RESUME:
                _running[t["id"]] = asyncio.create_task(_run_one_ship(t["id"]))
            elif t.get("reason") == board.HUMAN_RESUME and t.get("session_id"):
                _running[t["id"]] = asyncio.create_task(
                    _run_one_resume(t["id"], worker_model, review_model, effort,
                                    note=note, human_note=True))
            elif t.get("reason") in (_AUTO_RESUME, quota.QUOTA_RESUME) and t.get("session_id"):
                after_quota = t.get("reason") == quota.QUOTA_RESUME  # read before the claim
                _running[t["id"]] = asyncio.create_task(
                    _run_one_resume(t["id"], worker_model, review_model, effort,
                                    after_quota=after_quota))
            else:
                _running[t["id"]] = asyncio.create_task(
                    _run_one(t["id"], worker_model, review_model, effort))
    _auto_retry_scan(worker_model, review_model, effort, concurrency=concurrency)


async def _runner(concurrency: int, worker_model: str, review_model: str,
                  effort: str) -> None:
    while True:
        try:
            await _runner_tick(concurrency, worker_model, review_model, effort)
        except sqlite3.OperationalError as e:  # a lock outlived the store retries: not fatal
            _note_lock("runner", e)
        await asyncio.sleep(1)


async def _ci_hold_loop(interval_s: float = 60) -> None:
    """Keep the per-repo CI back-pressure state fresh (read-only against GitHub)."""
    while True:
        try:
            await asyncio.to_thread(ci_backpressure.refresh)
        except sqlite3.OperationalError as e:  # lock past the retry budget: next tick
            _note_lock("ci_hold_loop", e)
        except Exception as e:  # noqa: BLE001 - a gh/board hiccup must not kill the loop
            print(f"ci hold refresh failed: {type(e).__name__}")
        await asyncio.sleep(interval_s)


async def _cleanup_loop(concurrency: int = 2) -> None:
    """Detect merged PRs and do the bookkeeping (worktree/branch/issue) that used
    to be a manual step after every single merge — explicitly confirmed as
    automatic/unattended (2026-07-21). A crashing pass must not take down the
    supervisor — same posture as _run_one."""
    while True:
        await _wait_ownership_ready()
        try:
            await asyncio.to_thread(landed.check_and_cleanup_merged)
            try:
                await asyncio.to_thread(automerge.sweep)
            except Exception as e:  # noqa: BLE001 - one bad sweep must not break cleanup
                print(f"automerge sweep failed: {e}")
            try:
                await asyncio.to_thread(landed.check_reverts)
            except Exception as e:  # noqa: BLE001 - revert watch must not break cleanup
                print(f"revert check failed: {e}")
            await asyncio.to_thread(agy_handoff.scan)  # new head on a coxd-agy/<id> branch?
            await asyncio.to_thread(agy_handoff.notify_queue)
            await asyncio.to_thread(ready_digest.flush)
            await asyncio.to_thread(rebase.process_pending, lambda: len(_running), concurrency)
        except sqlite3.OperationalError as e:  # lock past the retry budget: next pass
            _note_lock("cleanup_loop", e)
        except Exception as e:  # noqa: BLE001 - log and keep polling, never die
            print(f"cleanup pass failed: {e}")
        await asyncio.sleep(_CLEANUP_INTERVAL_S)


_AGY_QUEUE_INTERVAL_S = 10.0


async def _agy_queue_loop() -> None:
    """Keep the agy queue cache the board reads warm. All the GitHub calls behind
    GET /api/agy/queue and the Next-Up strip happen here, off the request path.
    A failing pass must not take down the supervisor."""
    while True:
        try:
            await asyncio.to_thread(agy_handoff.refresh_queue_cache)
        except sqlite3.OperationalError as e:  # lock past the retry budget: next tick
            _note_lock("agy_queue_loop", e)
        except Exception as e:  # noqa: BLE001 - log and keep polling, never die
            print(f"agy queue refresh failed: {type(e).__name__}")
        await asyncio.sleep(_AGY_QUEUE_INTERVAL_S)


async def _prune_loop() -> None:
    """Prune worktrees of old terminal tasks on startup (non-blocking) and daily.
    First iteration runs immediately in the gather so the board API stays fast."""
    while True:
        await _wait_ownership_ready()
        try:
            await asyncio.to_thread(prune.sweep)
        except sqlite3.OperationalError as e:  # lock past the retry budget: next tick
            _note_lock("prune_loop", e)
        except Exception as e:  # noqa: BLE001 - log and keep polling, never die
            print(f"worktree prune pass failed: {e}")
        await asyncio.sleep(_PRUNE_INTERVAL_S)


async def _post_grade_loop() -> None:
    """Daily: grade tasks that landed 7+ days ago (reverted / follow-up-fix / clean)."""
    while True:
        try:
            await asyncio.to_thread(postgrade.sweep)
        except sqlite3.OperationalError as e:  # lock past the retry budget: next tick
            _note_lock("post_grade_loop", e)
        except Exception as e:  # noqa: BLE001 - log and keep polling, never die
            print(f"post-landing grade pass failed: {type(e).__name__}")
        await asyncio.sleep(_POST_GRADE_INTERVAL_S)


async def _auto_archive_loop() -> None:
    """Archive landed cards older than COXD_AUTO_ARCHIVE_LANDED_HOURS (0 = off)."""
    while True:
        try:
            await asyncio.to_thread(autoarchive.sweep)
        except sqlite3.OperationalError as e:  # lock past the retry budget: next tick
            _note_lock("auto_archive_loop", e)
        except Exception as e:  # noqa: BLE001 - log and keep polling, never die
            print(f"auto-archive pass failed: {type(e).__name__}")
        await asyncio.sleep(_AUTO_ARCHIVE_INTERVAL_S)


def _record_start() -> None:
    """Count this process start as a restart and say why: a manual in-place restart (the
    board's /api/restart sets COXD_RESTART_REASON), the crash that preceded it, or a plain
    start. Best-effort — health bookkeeping never blocks startup."""
    try:
        reason = os.environ.pop("COXD_RESTART_REASON", "") or "start"
        if reason == "start":
            h = store.health_summary()
            if h["last_crash_ts"] and h["last_crash_ts"] >= (h["last_restart_ts"] or 0):
                reason = f"after crash: {h['last_crash_reason']}"
        store.record_health("restart", reason[:300])
    except Exception:  # noqa: BLE001
        pass


async def _serve_all(server, concurrency, worker_model, review_model, effort) -> None:
    """Run every supervisor loop; an unexpected exception is recorded as the last crash
    reason (type + short message, no secrets) before it propagates."""
    try:
        await asyncio.gather(server.serve(),
                             _runner(concurrency, worker_model, review_model, effort),
                             _cleanup_loop(concurrency),
                             _agy_queue_loop(),
                             _ci_hold_loop(),
                             _prune_loop(),
                             _auto_archive_loop(),
                             _post_grade_loop(),
                             watchdog.run(),
                             intake.run(),
                             issue_counts.run())
    except (asyncio.CancelledError, KeyboardInterrupt, SystemExit):
        raise
    except BaseException as e:  # noqa: BLE001 - record, then re-raise unchanged
        store.record_health("crash", f"{type(e).__name__}: {str(e)[:200]}")
        try:
            e._coxd_crash_recorded = True  # cli.main must not record the same crash twice
        except Exception:  # noqa: BLE001 - exotic exception types without __dict__
            pass
        raise


async def serve(host: str | None = None, port: int = 8791, concurrency: int = 2,
                worker_model: str | None = None,
                review_model: str | None = None,
                worker_effort: str | None = None) -> None:
    global _shutting_down
    _shutting_down = False
    _record_start()
    _reclaim_orphans()
    factory.set_concurrency(concurrency)
    # Loopback by default (the laptop crew); the NAS container sets COXD_BIND=0.0.0.0
    # so Traefik can reach it over the docker network.
    host = host or os.environ.get("COXD_BIND", "127.0.0.1")
    # Model pins are overridable per instance without a rebuild (e.g. drop the
    # reviewer to Sonnet when the weekly Opus cap is hit).
    # Resolved per task in loop.py (registry > these > shipped default).
    base = roles.resolve(None, worker_model=worker_model, review_model=review_model,
                         worker_effort=worker_effort)
    worker_model, review_model, effort = (base["worker_model"], base["review_model"],
                                          base["worker_effort"])
    if os.environ.get("COXD_OWNER_USER"):
        board.ensure_admin_token()  # create admin.token at first start
    config = uvicorn.Config(board.app, host=host, port=port, log_level="warning")
    server = uvicorn.Server(config)
    print(f"coxd → http://{host}:{port}/  (concurrency {concurrency}, effort {effort})")
    try:
        if not store.has_meta("size_backfill_v1"):
            await asyncio.to_thread(intake.backfill_sizes)
            if intake.last_backfill_clean():
                store.set_meta("size_backfill_v1")
    except Exception as e:  # noqa: BLE001 - never block or fail startup
        print(f"size backfill failed: {type(e).__name__}")
    try:
        await _serve_all(server, concurrency, worker_model, review_model, effort)
    finally:
        _shutting_down = True
