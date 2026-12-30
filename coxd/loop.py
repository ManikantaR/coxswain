"""The coxd one-task loop (DESIGN-V35).

One task = one async function; coxd is the SINGLE state owner (every transition
goes through store.py). worker -> gate -> (resumed fix loop) -> one review pass ->
terminal (pr_ready = needs-you-to-merge, or needs_human with a typed reason).
Deterministic gate before the paid review; resume-for-fix; a review INFRA error
is a typed retryable state, never cached as a verdict (the Run-B fix).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import agy_handoff
import autofix
import ci_backpressure
import evidence
import gate
import lane
import notify
import quota
import ready_digest
import registry
import review_actions
import roles
import sandbox
import store
import weakened_tests
import worktree
from review_cap import MAX_REVIEW_ROUNDS  # completed reviews per task; then needs-you

MAX_FIX = 2
AGY_LANE = "agy-handoff"
AGY_BRANCH_PREFIX = "coxd-agy/"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


async def _salvage_and_continue(task_id: str, t: dict, remote: str,
                                main_sha: str, emit) -> str | None:
    """Merge agy's pushed commits with `main_sha` and hand off to `_agy_continue`."""
    res = await asyncio.to_thread(agy_handoff.salvage_remote_branch, t, main_sha)
    if res == "conflict":
        return _terminal(task_id, "needs_human", "agy-salvage-conflict")
    if res == "error":
        return _terminal(task_id, "needs_human", "agy-salvage-error")
    if res == "none":
        return None
    # Note: after a salvage `base_sha`/`plan_md` keep their pre-replan values and no `plan`
    # event is written; `agy-salvaged` clears `replan_pending` instead. That is safe because
    # the remote head now differs from `base_sha`, so `refresh_unblocked` leaves the branch alone.
    emit("agy-salvaged", {
        "remote": remote,
        "main": main_sha,
        "branch": f"{AGY_BRANCH_PREFIX}{task_id}",
    })
    return await _agy_continue(task_id, t, emit)


async def _plan_and_hand_off(task_id: str, t: dict, emit) -> str:
    """agy-handoff lane: a read-only Claude plan, then a `coxd-agy/<id>` branch on the
    remote cut from the base SHA, then park at waiting_agy for the human. coxd never
    runs agy; the only interface is that branch plus the board's plan endpoint."""
    wt, repo = Path(t["worktree"]), t["repo"]
    repo_path = Path(t["repo_path"]) if t.get("repo_path") else None
    store.set_state(task_id, "planning")
    cfg = roles.resolve(registry.load(repo) or {})
    emit("config", cfg)
    replan = bool(t.get("plan_md")) and agy_handoff.replan_pending(task_id)
    old_base = t.get("base_sha")
    main_sha: str | None = None
    if replan:  # planned files changed on main: re-plan against current main
        if repo_path is None or not old_base:
            return _terminal(task_id, "needs_human", "agy-base-error")
        main_sha = await asyncio.to_thread(agy_handoff.default_branch_sha, str(repo_path))
        if not main_sha:
            return _terminal(task_id, "needs_human", "agy-base-error")
        remote = await asyncio.to_thread(agy_handoff.remote_head, str(repo_path), task_id)
        if remote and await asyncio.to_thread(
                agy_handoff.has_agy_work, str(repo_path), remote, main_sha):
            salvaged = await _salvage_and_continue(task_id, t, remote, main_sha, emit)
            if salvaged is not None:
                return salvaged
        rs = await asyncio.to_thread(sandbox.run_in_worktree,
                                     ["git", "reset", "--hard", main_sha], wt)
        if rs.returncode != 0:
            return _terminal(task_id, "needs_human", "agy-base-error")
    base = await asyncio.to_thread(_git, wt, "rev-parse", "HEAD")
    sha = base.stdout.strip()
    if base.returncode != 0 or not sha:
        return _terminal(task_id, "needs_human", "agy-base-error")
    pr = await lane.plan(t["brief"], cfg["planner_model"], emit,
                         worktree=wt, effort=cfg["planner_effort"])
    store.add_cost(task_id, pr.cost)
    if pr.quota_reset_at:
        raise quota.QuotaWait(pr.quota_reset_at, "plan")
    if pr.outcome != "planned" or not pr.plan_md:
        return _terminal(task_id, "needs_human", "plan-error")
    branch = f"{AGY_BRANCH_PREFIX}{task_id}"
    if repo_path is None:
        return _terminal(task_id, "needs_human", "agy-push-error")
    lease_base = old_base
    if replan and main_sha:
        remote = await asyncio.to_thread(agy_handoff.remote_head, str(repo_path), task_id)
        if remote and await asyncio.to_thread(
                agy_handoff.has_agy_work, str(repo_path), remote, main_sha):
            salvaged = await _salvage_and_continue(task_id, t, remote, main_sha, emit)
            if salvaged is not None:
                return salvaged
            # "none": the remote head is already contained in our HEAD, so nothing to
            # preserve; lease against what is actually there instead of the stale base.
            lease_base = remote
        elif remote:
            lease_base = remote
    # From the main checkout (as ship.py does), a bare SHA -> new remote branch.
    push_args = ["push", "origin", f"{sha}:refs/heads/{branch}"]
    if replan:  # the branch exists at the old base: move it, guarded by a lease
        push_args.insert(1, f"--force-with-lease=refs/heads/{branch}:{lease_base}")
    push = await asyncio.to_thread(_git, repo_path, *push_args)
    if push.returncode != 0:
        emit("agy-error", {"stage": "push", "err": push.stderr[-300:]})
        return _terminal(task_id, "needs_human", "agy-push-error")
    store.set_plan(task_id, pr.plan_md, sha)
    rnd = 1 + sum(1 for e in store.events(task_id) if e["kind"] == "plan")
    issue, depends_on = agy_handoff.issue_and_deps(t.get("brief"))
    emit("plan", {
        "plan_md": pr.plan_md,
        "branch": branch,
        "base_sha": sha,
        "round": rnd,
        "files": pr.files,
        "issue": issue,
        "depends_on": depends_on,
    })
    store.set_state(task_id, "waiting_agy", f"run agy-next {task_id}")
    return "waiting_agy"


PLAN_BRIEF_NOTE = (
    "\n\n# Plan\nA planner read the repo and wrote this plan. Follow this plan; deviate "
    "only if it is wrong, and say why.\n\n{plan}\n")

RESUME_NOTE_BRIEF = "\n\n# Note from the lead\n{note}\n"


def _latest_resume_note(task_id: str) -> str | None:
    """Return the latest non-empty `resume-request` note for `task_id`, or None."""
    try:
        evs = store.events(task_id)
    except Exception:
        return None
    for e in reversed(evs):
        if e.get("kind") == "resume-request":
            note = str((e.get("data") or {}).get("note") or "").strip()
            return note or None
    return None


def _with_resume_note(brief: str, task: dict, task_id: str) -> str:
    """Append the latest resume-request note to `brief` on a no-session fresh run."""
    if task.get("session_id"):
        return brief
    note = _latest_resume_note(task_id)
    return brief if not note else brief + RESUME_NOTE_BRIEF.format(note=note)


def _with_plan(brief: str, plan_md: str | None) -> str:
    return brief if not plan_md else brief + PLAN_BRIEF_NOTE.format(plan=plan_md)


async def _plan_first(task_id: str, wt: Path, brief: str, cfg: dict, emit) -> str | None:
    """Read-only planner pass (the agy-lane `lane.plan`) before the worker. Its cost goes
    to the ledger and a `plan` event; a failed plan is not fatal — the worker just runs
    without one. A usage-limit cut-off parks the task like any other stage."""
    pr = await lane.plan(brief, cfg["planner_model"], emit, worktree=wt,
                         effort=cfg["planner_effort"])
    store.add_cost(task_id, pr.cost)
    if pr.quota_reset_at:
        raise quota.QuotaWait(pr.quota_reset_at, "plan")
    if pr.outcome != "planned" or not pr.plan_md:
        return None
    t = store.get_task(task_id)
    issue, depends_on = agy_handoff.issue_and_deps(t.get("brief") if t else brief)
    emit("plan", {
        "plan_md": pr.plan_md,
        "cost": pr.cost or 0.0,
        "phase": "plan",
        "files": pr.files,
        "issue": issue,
        "depends_on": depends_on,
    })
    return pr.plan_md


async def run_task(task_id: str, worker_model: str | None = None,
                   review_model: str | None = None,
                   worker_effort: str | None = None,
                   review_effort: str | None = None) -> str:
    t = store.get_task(task_id)
    if t is None:
        raise ValueError(f"unknown task {task_id}")
    wt, repo, brief = Path(t["worktree"]), t["repo"], t["brief"]
    brief = _with_resume_note(brief, t, task_id)

    def emit(kind: str, data: dict) -> None:
        store.append_event(task_id, kind, data)

    if t.get("lane") == AGY_LANE:  # agy handoff: plan + branch, never implement here
        # plan already handed off (and not re-planning): a pushed branch / Claude-fix round
        if t.get("plan_md") and not agy_handoff.replan_pending(task_id):
            return await _agy_continue(task_id, t, emit)
        return await _plan_and_hand_off(task_id, t, emit)

    # --- provision: install deps so the worker + gate run the repo's REAL checks
    store.set_state(task_id, "provisioning")
    prov = await asyncio.to_thread(worktree.provision, wt)  # off the event loop
    emit("provision", prov)

    # --- plan first (opt-in per repo: registry `plan_first: true`) ---------
    reg = registry.load(repo) or {}
    cfg = roles.resolve(reg, worker_model=worker_model, review_model=review_model,
                        worker_effort=worker_effort, review_effort=review_effort)
    plan_md = None
    if reg.get("plan_first") is True:
        store.set_state(task_id, "planning")
        emit("config", cfg)
        plan_md = await _plan_first(task_id, wt, brief, cfg, emit)

    # --- implement ---------------------------------------------------------
    store.set_state(task_id, "working")
    worker_model, review_model = cfg["worker_model"], cfg["review_model"]
    if plan_md is None:
        emit("config", cfg)
    wr = await lane.run_worker(wt, registry.data_guard_brief(reg, _with_plan(brief, plan_md)),
                               worker_model, emit,
                               effort=cfg["worker_effort"], stop_entry=reg)
    store.set_session(task_id, wr.session_id)
    store.add_cost(task_id, wr.cost)
    store.set_summary(task_id, wr.summary)
    if wr.quota_reset_at:  # cut off by the usage limit — park, don't fail (quota.py)
        raise quota.QuotaWait(wr.quota_reset_at, "implement")
    if wr.is_error or not wr.session_id:
        _record_failure_text(task_id, wr.summary)
        return _terminal(task_id, "needs_human", "worker-error")

    entry = registry.get_or_scout(repo, wt)
    return await _gate_review_ship(task_id, wt, repo, entry, worker_model,
                                   review_model, cfg["worker_effort"], emit,
                                   review_effort=cfg["review_effort"],
                                   rereview_model=cfg["rereview_model"],
                                   rereview_effort=cfg["rereview_effort"])


def _review_rounds(task_id: str) -> int:
    """Completed review passes so far (review events with outcome `reviewed`). Counted from
    the event log so the cap survives agy pickups and ordinary resumes (only a resume
    after a `review-cap` stop starts a new allowance); a review-error run
    produced no verdict and doesn't count."""
    try:
        evs = store.events(task_id)
    except Exception:
        return 0
    n = 0
    for e in evs:
        if e["kind"] == "review-cap":  # a human resumed past the cap: a fresh allowance
            n = 0
        elif e["kind"] == "review" and (e.get("data") or {}).get("outcome") == "reviewed":
            n += 1
    return n


def _last_review_approved(task_id: str) -> bool:
    """True when the latest completed review approved (and no review-cap came after it)."""
    try:
        evs = store.events(task_id)
    except Exception:
        return False
    for e in reversed(evs):
        if e["kind"] == "review-cap":
            return False
        if e["kind"] == "review" and (e.get("data") or {}).get("outcome") == "reviewed":
            return (e.get("data") or {}).get("verdict") == "approve"
    return False


def _review_capped(task_id: str) -> bool:
    # An approved latest review needs no further round: a resumed ship (pr-error,
    # push-rejected, crash) must go on to ship, not be stopped as review-cap.
    return _review_rounds(task_id) >= MAX_REVIEW_ROUNDS and not _last_review_approved(task_id)


def _review_cap_stop(task_id: str, emit, findings: list | None = None) -> str:
    """Stop looping: mark the task needs-you with the open findings instead of paying
    for another round (one task needed 8)."""
    if not findings:
        t = store.get_task(task_id)
        findings = store.findings_of(t) if t else []
    emit("review-cap", {"cap": MAX_REVIEW_ROUNDS, "rounds": _review_rounds(task_id),
                        "findings": findings})
    return _terminal(task_id, "needs_human", "review-cap")


async def _triage_findings(wt: Path, entry: dict | None, findings: list) -> list[dict]:
    """Stamp each finding with a valid `action` (see review_actions); fails closed."""
    files = await asyncio.to_thread(gate.changed_files, wt, entry)
    return review_actions.normalize(findings, files)


def _auto_feedback(emit, findings: list[dict]) -> tuple[list[dict], str]:
    """The auto-fix subset + the worker feedback for it; marks them on the event log."""
    fix_list = review_actions.autofix_list(findings)
    emit("auto-fix", {"count": len(fix_list), "findings": fix_list})
    return fix_list, ("Address these review findings, then re-run tests and commit "
                      "(do not push):\n" + str(fix_list))


async def _autofix(task_id: str, wt: Path, entry: dict, emit) -> None:
    """Free pre-gate formatter/linter fixes, committed before the gate so a format-only
    failure never costs a Claude round. Never counts as a fix round."""
    if not registry.autofix_cmds(entry):
        return
    t = store.get_task(task_id) or {}
    try:
        res = await asyncio.to_thread(autofix.run, wt, entry, t.get("repo_path"))
    except Exception as e:  # best effort: the gate decides red, not the autofixer
        res = {"ran": [], "committed": False, "files": [], "skipped": f"error: {e}"[:200]}
    emit("autofix", res)


async def _refresh_base(task_id: str, entry: dict | None) -> None:
    """Refresh origin/<target> from the main checkout; call once at the start of a
    review pass (best effort, bounded by gate.FETCH_TIMEOUT)."""
    t = store.get_task(task_id) or {}
    await asyncio.to_thread(gate.refresh_target, t.get("repo_path"), entry)


async def _green_guard(task_id: str, wt: Path, r):
    """Deterministic "green but wrong" check (weakened tests) on the FULL branch diff,
    merged into the review outcome so the findings reach the review event, the task record
    and the fix loop like model findings. A detector bug fails open to the model result."""
    if r.outcome != "reviewed":
        return r
    try:
        t = store.get_task(task_id) or {}
        reg = registry.load(t.get("repo")) if t.get("repo") else None
        full = await asyncio.to_thread(gate.diff, wt, None, reg)
        notes = [str((e.get("data") or {}).get("note") or "") for e in store.events(task_id)
                 if e.get("kind") == "resume-request"]
        waived: list[dict] = []
        out = weakened_tests.apply(r, full, t.get("intent") or t.get("brief") or "",
                                   waivers=weakened_tests.parse_waivers(notes),
                                   waived_out=waived)
        for w in waived:
            rule = (weakened_tests._finding_key(w) or ("", "", 0))[0]
            store.append_event(task_id, "green-waiver", {
                "rule": rule, "file": w.get("file"), "line": w.get("line"),
                "summary": str(w.get("summary", ""))[:200]})
        return out
    except Exception as e:  # never let the guard take down a review
        store.append_event(task_id, "green-guard-error", {"err": str(e)[:200]})
        return r


def _last_review(task_id: str) -> tuple[str, list] | None:
    """(reviewed head sha, findings) of the latest completed review that asked for fixes,
    or None. Used when a review runs after a fix round without in-memory state (agy
    pickup / human resume). Needs a recorded head, else the caller does a full review."""
    try:
        evs = store.events(task_id)
    except Exception:
        return None
    for e in reversed(evs):
        d = e["data"]
        if e["kind"] == "review" and d.get("outcome") == "reviewed":
            if d.get("verdict") == "fix" and d.get("head") and d.get("findings"):
                return d["head"], d["findings"]
            return None  # latest completed review wasn't a fix request
    return None


def _commit_count(wt: Path) -> int | None:
    """Commits on HEAD ahead of the branch point, or None if git cannot tell."""
    try:
        r = sandbox.run_in_worktree(
            ["git", "rev-list", "--count", f"{gate._base_ref(wt)}..HEAD"], wt)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    try:
        return int(r.stdout.strip())
    except (ValueError, AttributeError):
        return None


async def _ensure_commits(task_id: str, wt: Path, worker_model: str, emit,
                          effort: str) -> str | None:
    """Stop before gate/review when the worker made zero commits vs base.

    If the worktree is dirty, give the session one resume to commit its work;
    otherwise (or if commits remain 0 after the resume) stop with no-changes.
    """
    count = _commit_count(wt)
    if count is None or count > 0:
        return None
    snap = _snapshot(wt)
    dirty = bool(snap and snap[1])
    if dirty:
        emit("no-commits", {"dirty": True})
        await _resume_fix(
            task_id, wt, worker_model, emit,
            "You changed files but made no commit. Commit your work with a clear message.",
            effort=effort, detect_stall=False,
        )
        recount = _commit_count(wt)
        if recount == 0:
            return _terminal(task_id, "needs_human", "no-changes")
        return None
    emit("no-commits", {"dirty": False})
    return _terminal(task_id, "needs_human", "no-changes")


async def _evidence(task_id: str, wt: Path, entry: dict, emit) -> None:
    """Live-evidence step: drive the change on demo data and record the verdict. No-op for
    a repo without an `evidence` entry; never fails the task (any error → inconclusive)."""
    if evidence.evidence_cmd(entry) is None:
        return
    try:
        ev = await asyncio.to_thread(evidence.run_evidence, wt, entry)
    except Exception as e:  # noqa: BLE001
        ev = {"verdict": "inconclusive", "artifacts": [], "command": evidence.evidence_cmd(entry),
              "log_tail": f"[evidence step error: {type(e).__name__}]"}
    emit("evidence", ev)


def _gate_infra_stop(task_id: str, g: dict, emit) -> str:
    """Stop on a gate machine/infra error without starting a fix round."""
    emit("gate-infra", {"signature": g["infra"], "failing": g.get("failing")})
    return _terminal(task_id, "needs_human", "gate-infra")


async def _gate_review_ship(task_id: str, wt: Path, repo: str, entry: dict,
                            worker_model: str, review_model: str, effort: str,
                            emit, review_effort: str = "medium",
                            rereview_model: str | None = None,
                            rereview_effort: str | None = None) -> str:
    """The tail shared by a fresh implement (run_task) and a human-resumed retry
    (resume_task): gate (+ resumed fix loop) -> one review pass -> ship -> CI watch."""
    stop = await _ensure_commits(task_id, wt, worker_model, emit, effort)
    if stop is not None:
        return stop
    rereview_model = rereview_model or review_model
    rereview_effort = rereview_effort or review_effort
    fixes = 0
    mode = registry.fix_mode(entry)
    fresh = mode == "fresh"
    while True:
        store.set_state(task_id, "gating")
        await _autofix(task_id, wt, entry, emit)
        g = await asyncio.to_thread(gate.run_gate, wt, entry)
        emit("gate", g)
        if g["passed"]:
            store.set_gate_steps(task_id, g.get("steps"), g.get("test_output"))
            break
        if g.get("infra"):
            return _gate_infra_stop(task_id, g, emit)
        if fixes >= MAX_FIX:
            return _terminal(task_id, "needs_human", "gate-red")
        fixes += 1
        feedback = (f"The gate failed at {g['failing']}:\n{g.get('reason', '')}\n"
                   "Fix it minimally, re-run the check, and commit. Do not push.")
        emit("fix-trigger", {"source": "gate", "failing": g["failing"],
                             "reason": g.get("reason", ""), "feedback": feedback,
                             "fix-mode": mode})
        if await _resume_fix(task_id, wt, worker_model, emit, feedback, effort=effort,
                             fresh=fresh):
            # The worker changed nothing twice. That can be right (the gate was
            # flaky), so re-run the gate once before paging a person.
            store.set_state(task_id, "gating")
            await _autofix(task_id, wt, entry, emit)
            g = await asyncio.to_thread(gate.run_gate, wt, entry)
            emit("gate", g)
            if not g["passed"]:
                if g.get("infra"):
                    return _gate_infra_stop(task_id, g, emit)
                return _terminal(task_id, "needs_human", "worker-stalled")
            store.set_gate_steps(task_id, g.get("steps"), g.get("test_output"))
            break

    await _evidence(task_id, wt, entry, emit)

    # --- one review pass ---------------------------------------------------
    if _review_capped(task_id):  # e.g. a human-resumed task that already used its rounds
        return _review_cap_stop(task_id, emit)
    await _refresh_base(task_id, entry)
    if not await asyncio.to_thread(gate.has_changes, wt, entry):
        return _terminal(task_id, "needs_human", "empty-diff")
    store.set_state(task_id, "reviewing")
    # A review after an earlier `fix` review (agy/human-resumed round) is a re-review.
    prev = _last_review(task_id)
    head = await asyncio.to_thread(gate.head_sha, wt)
    if prev:
        rv_input = await asyncio.to_thread(gate.rereview_input, wt, entry, prev[0], prev[1])
        rv_model, rv_effort = rereview_model, rereview_effort
    else:
        rv_input = await asyncio.to_thread(gate.review_diff, wt, entry)
        rv_model, rv_effort = review_model, review_effort
    r = await lane.review(rv_input, rv_model, emit, effort=rv_effort,
                          worktree=wt)
    store.add_cost(task_id, r.cost)
    if r.quota_reset_at:
        raise quota.QuotaWait(r.quota_reset_at, "review")
    r = await _green_guard(task_id, wt, r)
    if r.outcome == "reviewed":
        r.findings = await _triage_findings(wt, entry, r.findings)
    emit("review", {"outcome": r.outcome, "verdict": r.verdict, "findings": r.findings,
                    "head": head, **({"pass": "re-review"} if prev else {})})
    if r.outcome == "reviewed":
        store.set_review(task_id, r.verdict, r.findings)
    if r.outcome == "review-error":
        _record_failure_text(task_id, getattr(r, "error", None))
        return _terminal(task_id, "needs_human", "review-error")  # retryable — NOT a verdict
    if r.outcome == "reviewed" and _review_capped(task_id) and (
            r.verdict == "reject" or (r.verdict == "fix" and r.findings)):
        return _review_cap_stop(task_id, emit, r.findings)  # no fix round we can't re-review
    if r.verdict == "reject":
        return _terminal(task_id, "needs_human", "review-findings")
    if r.verdict == "fix" and r.findings:
        if fixes >= MAX_FIX or not review_actions.can_auto_fix(r.findings):
            # any ask-user finding (or nothing actionable) pages the owner
            return _terminal(task_id, "needs_human", "review-findings")
        fix_list, feedback = _auto_feedback(emit, r.findings)
        emit("fix-trigger", {"source": "review", "findings": fix_list, "feedback": feedback,
                             "fix-mode": mode, "auto": True})
        if await _resume_fix(task_id, wt, worker_model, emit, feedback, effort=effort,
                             fresh=fresh):
            return _terminal(task_id, "needs_human", "worker-stalled")
        await _autofix(task_id, wt, entry, emit)
        g = await asyncio.to_thread(gate.run_gate, wt, entry)
        emit("gate", g)
        if not g["passed"]:
            if g.get("infra"):
                return _gate_infra_stop(task_id, g, emit)
            return _terminal(task_id, "needs_human", "gate-red")
        store.set_gate_steps(task_id, g.get("steps"))
        # The fix changed the code that ships: re-drive it so the PR's evidence is current.
        await _evidence(task_id, wt, entry, emit)
        # Re-review the fixed diff. Shipping on "the worker said it fixed it"
        # let two PRs land with their own reviewer's blocking finding still
        # open (2026-10). Only a fresh `approve` ships; anything else stops.
        if _review_capped(task_id):
            return _review_cap_stop(task_id, emit, r.findings)
        store.set_state(task_id, "reviewing")
        prev_findings = r.findings
        await _refresh_base(task_id, entry)
        rv_input = await asyncio.to_thread(gate.rereview_input, wt, entry, head, prev_findings)
        head = await asyncio.to_thread(gate.head_sha, wt)
        r = await lane.review(rv_input, rereview_model, emit, effort=rereview_effort,
                              worktree=wt)
        store.add_cost(task_id, r.cost)
        if r.quota_reset_at:
            raise quota.QuotaWait(r.quota_reset_at, "re-review")
        r = await _green_guard(task_id, wt, r)
        if r.outcome == "reviewed":
            r.findings = await _triage_findings(wt, entry, r.findings)
        emit("review", {"outcome": r.outcome, "verdict": r.verdict, "findings": r.findings,
                        "pass": "re-review", "head": head})
        if r.outcome == "reviewed":
            store.set_review(task_id, r.verdict, r.findings)
        if r.outcome == "review-error":
            _record_failure_text(task_id, getattr(r, "error", None))
            return _terminal(task_id, "needs_human", "review-error")
        if r.verdict != "approve":
            if r.outcome == "reviewed" and _review_capped(task_id):
                return _review_cap_stop(task_id, emit, r.findings)
            return _terminal(task_id, "needs_human", "review-findings")

    return await _ship_tail(task_id, wt, emit)


def _park_for_ci_hold(task_id: str, repo_path: str, emit) -> bool:
    """CI back-pressure: while the repo's CI queue is deep, park the task at the
    pre-ship point (state `queued`, reason CI_HOLD_RESUME) and give up the running slot,
    so other repos keep running. Once the hold lifts the runner resumes it straight into
    `_ship_tail` (see `ship_resume`); no work is redone. Nothing is cancelled or rerun."""
    if not ci_backpressure.is_held(repo_path):
        return False
    store.set_state(task_id, "queued", ci_backpressure.CI_HOLD_RESUME)
    ci_backpressure.mark_waiting(task_id, True)
    emit("ci-hold", {"reason": "ci-queue-deep"})
    return True


async def ship_resume(task_id: str) -> str:
    """Resume a task parked by `_park_for_ci_hold`: straight into the ship tail."""
    t = store.get_task(task_id)
    if t is None:
        raise ValueError(f"unknown task {task_id}")
    ci_backpressure.mark_waiting(task_id, False)
    store.append_event(task_id, "ci-hold-release", {})

    def emit(kind: str, data: dict) -> None:
        store.append_event(task_id, kind, data)

    return await _ship_tail(task_id, Path(t["worktree"]), emit)


async def _pii_reason(task_id: str) -> str:
    """`pii-block` (the worker can fix it) unless the hit is in commits already on origin,
    which only the owner can clear (needs a force-push): `pii-block-pushed`."""
    import ship
    pushed = await asyncio.to_thread(ship.hit_in_pushed_history, task_id)
    return "pii-block-pushed" if pushed else "pii-block"


async def _ship_tail(task_id: str, wt: Path, emit) -> str:
    t = store.get_task(task_id)
    if _park_for_ci_hold(task_id, t["repo_path"], emit):
        return "queued"
    # --- ship: control plane pushes + opens the PR (workers can't) ----------
    store.set_state(task_id, "shipping")
    import ship
    outcome, url = ship.ship(task_id)
    emit("ship", {"outcome": outcome, "pr_url": url})
    if outcome == "pii-block":
        return _terminal(task_id, "needs_human", await _pii_reason(task_id))
    if outcome == "pii-scan-error":
        return _terminal(task_id, "needs_human", outcome)
    if outcome == "push-error":
        return _terminal(task_id, "needs_human", "push-rejected")
    if outcome == "pr-error":
        return _terminal(task_id, "needs_human", "pr-error")

    # --- CI watch + flake triage: don't hand the human a PR that's still red
    # for a reason coxd could have resolved itself (the recurring hook-timeout
    # e2e flake hit ~half of tonight's PRs and needed a human retry every time).
    if outcome == "pr" and url:
        import ci_triage
        slug = ci_triage.repo_slug(t["repo_path"])
        if slug:
            store.set_state(task_id, "ci-watching")
            emit("ci-watch", {"pr_url": url})
            guard_events: list = []  # collected on the worker thread, emitted here
            ci_outcome, detail = await asyncio.to_thread(
                ci_triage.watch_and_triage, url, slug, wt, True,
                lambda k, d: guard_events.append((k, d)))
            for k, d in guard_events:
                emit(k, d)
            emit("ci-triage", {"outcome": ci_outcome, "detail": detail})
            if ci_outcome == "needs_human" and detail == "ci-checks-unavailable":
                # GitHub can report the conflict a moment after the poll gave up: look
                # once more so a conflicting PR takes the same single-attempt path.
                if await asyncio.to_thread(
                        ci_triage.pr_conflicting, url.rstrip("/").rsplit("/", 1)[-1], slug):
                    ci_outcome, detail = "conflict", "pr-conflicting"
                    emit("ci-triage", {"outcome": ci_outcome, "detail": detail})
            if ci_outcome == "conflict" and detail == "pr-conflicting":
                import rebase
                rb_outcome = await asyncio.to_thread(rebase.rebase_ci_watching, task_id)
                emit("ci-rebase", {"outcome": rb_outcome})
                if rb_outcome == "rebased":
                    # Post-rebase triage must not re-enter the rebase (one attempt only);
                    # a second "conflict" stops as merge-conflict below.
                    guard_events = []
                    ci_outcome, detail = await asyncio.to_thread(
                        ci_triage.watch_and_triage, url, slug, wt, False,
                        lambda k, d: guard_events.append((k, d)))
                    for k, d in guard_events:
                        emit(k, d)
                    emit("ci-triage", {"outcome": ci_outcome, "detail": detail})
                elif rb_outcome == "rebase-conflict":
                    cur = store.get_task(task_id)
                    return cur["state"] if cur else "queued"
                elif rb_outcome == rebase.ALREADY_TRIED:
                    # One automatic attempt per target-branch commit, and it is spent.
                    return _terminal(task_id, "needs_human", "merge-conflict")
                else:
                    cur = store.get_task(task_id)
                    if cur and cur["state"] == "needs_human":
                        # gate/PII stop inside the rebase: re-assert so the ping goes out
                        return _terminal(task_id, "needs_human", cur.get("reason"))
                    return _terminal(task_id, "needs_human",
                                     "ci-red: pr-conflicting")
            if ci_outcome == "conflict":
                return _terminal(task_id, "needs_human", "merge-conflict")
            if ci_outcome == "needs_human":
                return _terminal(task_id, "needs_human", f"ci-red: {detail}")
    # pr | local -> ready for the captain's merge (the one standing human gate)
    return _terminal(task_id, "pr_ready", None)


async def _agy_no_work(task_id: str, t: dict, emit) -> str:
    """Handle an agy pickup whose remote head has no commits ahead of main."""
    if agy_handoff.replan_pending(task_id):
        return await _plan_and_hand_off(task_id, t, emit)
    store.set_state(task_id, "waiting_agy", f"run agy-next {task_id}")
    return "waiting_agy"


async def _agy_continue(task_id: str, t: dict, emit) -> str:
    """agy-handoff pickup. Either a human pushed to coxd-agy/<id> (fetch it, gate, review,
    then ship from that branch or ask the human what to do with the findings), or the
    human chose "Let Claude fix" on a needs_choice card. Plain git only; agy is never run."""
    wt, repo = Path(t["worktree"]), t["repo"]
    cfg = roles.resolve(registry.load(repo) or {})
    emit("config", cfg)
    if agy_handoff.claude_fix_pending(task_id):
        return await _agy_claude_fix(task_id, t, wt, cfg, emit)
    store.set_state(task_id, "gating")
    sha = await asyncio.to_thread(agy_handoff.fetch_into_worktree, t)
    if not sha:
        repo_path = t.get("repo_path")
        remote = (await asyncio.to_thread(agy_handoff.remote_head, repo_path, task_id)
                  if repo_path else None)
        if remote and not await asyncio.to_thread(agy_handoff.has_agy_work, repo_path, remote):
            return await _agy_no_work(task_id, t, emit)
        return _terminal(task_id, "needs_human", "agy-fetch-error")
    if t.get("repo_path") and not await asyncio.to_thread(
            agy_handoff.has_agy_work, t["repo_path"], sha):
        return await _agy_no_work(task_id, t, emit)
    pickup_data: dict[str, object] = {"sha": sha}
    agy_tokens = await asyncio.to_thread(agy_handoff.agy_tokens_trailer, wt, sha)
    if agy_tokens is not None:
        pickup_data["agy_tokens"] = agy_tokens
    emit("agy-pickup", pickup_data)
    entry = registry.get_or_scout(repo, wt)
    await _autofix(task_id, wt, entry, emit)
    g = await asyncio.to_thread(gate.run_gate, wt, entry)
    emit("gate", g)
    if not g["passed"]:
        if g.get("infra"):
            return _gate_infra_stop(task_id, g, emit)
        if agy_handoff.rounds_used(task_id) >= agy_handoff.MAX_FIX_ROUNDS:
            return _terminal(task_id, "needs_human", "gate-red")
        plan = f"The gate failed at {g['failing']}:\n{g.get('reason', '')}\n"
        if not agy_handoff.send_enabled(repo):  # fixes always go to Claude, never back to agy
            agy_handoff.record_claude_round(task_id, "gate")
            return await _agy_claude_fix(
                task_id, t, wt, cfg, emit, source="gate",
                feedback="Fix this gate failure, then re-run tests and commit "
                         "(do not push):\n" + plan)
        agy_handoff.next_round(task_id, plan, "agy", "gate")
        return "waiting_agy"
    store.set_gate_steps(task_id, g.get("steps"), g.get("test_output"))
    if _review_capped(task_id):
        return _review_cap_stop(task_id, emit)
    await _refresh_base(task_id, entry)
    if not await asyncio.to_thread(gate.has_changes, wt, entry):
        return _terminal(task_id, "needs_human", "empty-diff")
    store.set_state(task_id, "reviewing")
    prev = _last_review(task_id)
    head = await asyncio.to_thread(gate.head_sha, wt)
    if prev:  # a review after an earlier `fix` review: delta + previous findings
        rv_input = await asyncio.to_thread(gate.rereview_input, wt, entry, prev[0], prev[1])
        rv_model, rv_effort = cfg["rereview_model"], cfg["rereview_effort"]
    else:
        rv_input = await asyncio.to_thread(gate.review_diff, wt, entry)
        rv_model, rv_effort = cfg["review_model"], cfg["review_effort"]
    r = await lane.review(rv_input, rv_model, emit,
                          effort=rv_effort, worktree=wt)
    store.add_cost(task_id, r.cost)
    if r.quota_reset_at:  # just wait for the reset (quota.park); never fall back
        raise quota.QuotaWait(r.quota_reset_at, "review")
    r = await _green_guard(task_id, wt, r)
    if r.outcome == "reviewed":
        r.findings = await _triage_findings(wt, entry, r.findings)
    emit("review", {"outcome": r.outcome, "verdict": r.verdict, "findings": r.findings,
                    "head": head, **({"pass": "re-review"} if prev else {})})
    if r.outcome == "reviewed":
        store.set_review(task_id, r.verdict, r.findings)
    if r.outcome == "review-error":
        _record_failure_text(task_id, getattr(r, "error", None))
        return _terminal(task_id, "needs_human", "review-error")
    if r.verdict == "approve":
        return await _ship_tail(task_id, wt, emit)
    if r.outcome == "reviewed" and _review_capped(task_id) and (
            r.verdict == "reject" or (r.verdict == "fix" and r.findings)):
        return _review_cap_stop(task_id, emit, r.findings)
    if r.verdict == "fix" and r.findings:
        if agy_handoff.rounds_used(task_id) >= agy_handoff.MAX_FIX_ROUNDS:
            return _terminal(task_id, "needs_human", "review-findings")
        if review_actions.can_auto_fix(r.findings):  # nothing needs the owner: no stop
            agy_handoff.record_claude_round(task_id, "review")
            _, fb = _auto_feedback(emit, r.findings)
            return await _agy_claude_fix(task_id, t, wt, cfg, emit, source="review",
                                         feedback=fb)
        if not agy_handoff.send_enabled(repo):  # no needs_choice stop: straight to Claude
            agy_handoff.record_claude_round(task_id, "review")
            return await _agy_claude_fix(task_id, t, wt, cfg, emit, source="review")
        store.set_state(task_id, "needs_choice", "review-findings")
        _notify_async("coxd · needs your choice (agy)",
                      f"{task_id}: review has findings — Send to agy or Let Claude fix",
                      "high", task_id=task_id, reason="review-findings",
                      kind="needs-choice")
        return "needs_choice"
    return _terminal(task_id, "needs_human", "review-findings")


async def _agy_claude_fix(task_id: str, t: dict, wt: Path, cfg: dict, emit,
                          source: str = "review", feedback: str | None = None) -> str:
    """"Let Claude fix": a fresh worker session on the worktree (already at the agy
    head), then the normal gate -> review -> ship tail. Pushes land on coxd-agy/<id>."""
    store.append_event(task_id, "agy-claude-fix-start", {})
    store.set_state(task_id, "fixing")
    sha = await asyncio.to_thread(agy_handoff.fetch_into_worktree, t)
    if not sha:
        return _terminal(task_id, "needs_human", "agy-fetch-error")
    if feedback is None:
        feedback = ("Address these review findings, then re-run tests and commit "
                    "(do not push):\n" + str(store.findings_of(store.get_task(task_id))))
    emit("fix-trigger", {"source": source, "feedback": feedback})
    wr = await lane.run_worker(wt, feedback, cfg["worker_model"], emit, resume=None,
                               effort=cfg["worker_effort"],
                               stop_entry=registry.load(t["repo"]) or {})
    store.set_session(task_id, wr.session_id)
    store.add_cost(task_id, wr.cost)
    store.set_summary(task_id, wr.summary)
    emit("agy-claude-fix-done", {"cost": wr.cost})
    if wr.quota_reset_at:
        raise quota.QuotaWait(wr.quota_reset_at, "fix")
    if wr.is_error or not wr.session_id:
        _record_failure_text(task_id, wr.summary)
        return _terminal(task_id, "needs_human", "worker-error")
    entry = registry.get_or_scout(t["repo"], wt)
    return await _gate_review_ship(task_id, wt, t["repo"], entry, cfg["worker_model"],
                                   cfg["review_model"], cfg["worker_effort"], emit,
                                   review_effort=cfg["review_effort"],
                                   rereview_model=cfg["rereview_model"],
                                   rereview_effort=cfg["rereview_effort"])


def _last_stop_was_pii_block(task_id: str) -> bool:
    """True when the newest stopping state (needs_human / pr_ready) the task reached was
    needs_human with reason pii-block. Intermediate queued/fixing/working/waiting_quota
    states are skipped, so a resume parked for the usage limit or cut by a restart before
    the squash still counts."""
    for ev in reversed(store.events(task_id)):
        if ev["kind"] != "state":
            continue
        d = ev["data"]
        if d.get("state") in ("needs_human", "pr_ready"):
            return d.get("state") == "needs_human" and d.get("reason") == "pii-block"
    return False


async def resume_task(task_id: str, note: str, worker_model: str | None = None,
                      review_model: str | None = None,
                      worker_effort: str | None = None, human_note: bool = False,
                      review_effort: str | None = None) -> str:
    """Board-triggered resume: a human gives the SAME worker session a note (e.g.
    'the gate-red was a flaky port conflict, just retry' or 'use approach X instead'),
    then re-runs the shared gate->review->ship tail. Distinct from _resume_fix, which
    is the automatic in-loop version — this one is for a task that already stopped at
    needs_human and a human is choosing to unstick it, not the loop retrying itself."""
    t = store.get_task(task_id)
    if t is None:
        raise ValueError(f"unknown task {task_id}")
    wt, repo = Path(t["worktree"]), t["repo"]
    # Decided from the event history before _resume_fix runs: the task's own reason is
    # already cleared by the time we get here (the queue and the claim overwrite it).
    from_pii_block = _last_stop_was_pii_block(task_id)

    def emit(kind: str, data: dict) -> None:
        store.append_event(task_id, kind, data)

    cfg = roles.resolve(registry.load(repo), worker_model=worker_model,
                        review_model=review_model, worker_effort=worker_effort,
                        review_effort=review_effort)
    worker_model, review_model = cfg["worker_model"], cfg["review_model"]
    effort = cfg["worker_effort"]
    emit("config", cfg)
    emit("human-note", {"note": note})
    # Automatic resumes (crash-restart, usage-limit resume, one-shot auto-retry:
    # "continue from where you left off") are expected to change nothing when the
    # work is already committed, so no stall handling: straight to the gate.
    # A note a person/lead sent gets the fresh-session fallback (an exhausted
    # session can't silently drop it); "no change needed" is still a valid answer
    # there, so a second no-change is not terminal.
    fix: dict = {}
    await _resume_fix(task_id, wt, worker_model, emit, note, effort=effort,
                      stall_is_terminal=False, detect_stall=human_note, outcome=fix)
    if from_pii_block and fix.get("is_error"):
        # A failed fix round: report it rather than squash/scan a half-done branch.
        _record_failure_text(task_id, (store.get_task(task_id) or {}).get("summary"))
        return _terminal(task_id, "needs_human", "worker-error")
    if from_pii_block and t.get("repo_path"):
        # The scan reads every commit's patch, so a fix commit can't clear a hit that an
        # earlier commit carries. Squash the never-published commits first (commits already
        # on origin are never rewritten); the unchanged scan then runs in the ship tail,
        # which pages the owner only for a hit in already-pushed history.
        import ship
        sq = await asyncio.to_thread(ship.squash_unpushed, task_id)
        if sq == "error":
            return _terminal(task_id, "needs_human", "pii-scan-error")
    entry = registry.get_or_scout(repo, wt)
    return await _gate_review_ship(task_id, wt, repo, entry, worker_model,
                                   review_model, cfg["worker_effort"], emit,
                                   review_effort=cfg["review_effort"],
                                   rereview_model=cfg["rereview_model"],
                                   rereview_effort=cfg["rereview_effort"])


MAX_FRESH_PER_TASK = 2


def _snapshot(wt: Path) -> tuple[str, bool] | None:
    """(HEAD sha, has uncommitted changes), or None if git can't tell us."""
    try:
        head = sandbox.run_in_worktree(["git", "rev-parse", "HEAD"], wt)
        st = sandbox.run_in_worktree(["git", "status", "--porcelain"], wt)
    except Exception:
        return None
    if head.returncode != 0 or st.returncode != 0:
        return None
    return head.stdout.strip(), bool(st.stdout.strip())


def _stalled(before, after, wr) -> bool:
    """A fix round made no progress. The rule (all must hold):
      - the worker result is NOT an error (an error follows today's path),
      - no usage-limit cut-off (`quota_reset_at`; that parks via QuotaWait),
      - git state is readable before and after (unknown = not stalled),
      - HEAD is unchanged AND there are no uncommitted changes afterwards
        (and none were pre-existing, so we cannot mistake old dirt for work).
    A deliberate "no change needed" is only honoured where the caller says no
    change is a valid outcome (`stall_is_terminal=False`, i.e. a human note)."""
    if before is None or after is None or wr.quota_reset_at or wr.is_error:
        return False
    return before[0] == after[0] and not after[1] and not before[1]


def _fresh_prompt(task_id: str, wt: Path, feedback: str) -> str:
    t = store.get_task(task_id)
    reg = registry.load(t["repo"]) or {}
    brief = registry.data_guard_brief(reg, t["brief"])  # keep the synthetic-only rule
    return (f"Your earlier session ended without making any change, and its context is "
            f"gone. Task brief:\n{brief}\n\n"
            f"Feedback to address in this round:\n{feedback}\n\n"
            f"FIRST read `git log` and `git diff {gate._base_ref(wt, reg)}...HEAD` to see what "
            "is already done, then make the fix, re-run the checks and commit. "
            "Do not push.")


MAX_BRIEF_DIFF_CHARS = 60_000


def _fix_brief(task_id: str, wt: Path, feedback: str) -> str:
    """Compact brief for a `fix_mode=fresh` round: intent + the branch's current diff +
    the feedback, so a new session needs no replay of the implement conversation."""
    t = store.get_task(task_id)
    reg = registry.load(t["repo"]) or {}
    intent = registry.data_guard_brief(reg, t["brief"])  # keep the synthetic-only rule
    base = gate._base_ref(wt, reg)
    try:  # three-dot: changes on this branch since the merge-base, as gate.diff does
        stat = sandbox.run_in_worktree(["git", "diff", f"{base}...HEAD", "--stat"], wt).stdout
    except Exception:
        stat = ""
    try:
        full = gate.review_diff(wt, reg, budget=MAX_BRIEF_DIFF_CHARS) or ""
    except Exception:
        full = ""
    if len(full) > MAX_BRIEF_DIFF_CHARS:
        full = (full[:MAX_BRIEF_DIFF_CHARS] + f"\n[truncated at {MAX_BRIEF_DIFF_CHARS} chars; "
                f"run `git diff {base}...HEAD` for the rest]")
    return (f"Task brief (the original intent):\n{intent}\n\n"
            "Work so far: this branch already contains these changes "
            f"(vs {base}).\n\nDiff stat:\n{stat.strip() or '(unavailable)'}\n\n"
            f"Full diff:\n{full.strip() or '(unavailable)'}\n\n"
            f"Feedback to address in this round:\n{feedback}\n\n"
            "Fix minimally, re-run the checks and commit. Do not push.")


def _stop_entry(task_id: str) -> dict:
    """The repo's registry entry for the Stop-hook done-check ({} = defaults, hook on)."""
    try:
        return registry.load(store.get_task(task_id)["repo"]) or {}
    except Exception:
        return {}


async def _resume_fix(task_id: str, wt: Path, model: str, emit, feedback: str,
                      effort: str = "medium", stall_is_terminal: bool = True,
                      detect_stall: bool = True, fresh: bool = False,
                      outcome: dict | None = None) -> bool:
    """Run one fix round on the resumed session. Returns True when the worker is
    stalled (caller decides: gate path re-runs the gate once, review path stops
    with needs_human/worker-stalled).

    A session that exhausts its task budget replies "out of budget", edits nothing
    and exits normally. If the round was a stall (see `_stalled`), start ONE fresh
    session (resume=None) in the same worktree (one per round, MAX_FRESH_PER_TASK per
    task). If that also makes no change (or the cap is spent) the round is stalled,
    unless `stall_is_terminal=False` (human note: "no change needed" is valid, so
    return False and follow the normal path). `detect_stall=False` skips stall
    handling entirely (automatic resumes).

    `outcome`, if given, receives `is_error` (the last worker round errored).

    `fresh=True` (per-repo `fix_mode: fresh`) starts a NEW session with a compact brief
    (`_fix_brief`) instead of resuming the full implement history."""
    store.set_state(task_id, "fixing")
    if fresh:
        sid, prompt = None, await asyncio.to_thread(_fix_brief, task_id, wt, feedback)
    else:
        sid, prompt = store.get_task(task_id)["session_id"], feedback  # resume the SAME session
    before = _snapshot(wt)
    wr = await lane.run_worker(wt, prompt, model, emit, resume=sid, effort=effort,
                               stop_entry=_stop_entry(task_id))
    store.add_cost(task_id, wr.cost)
    store.set_summary(task_id, wr.summary)
    if outcome is not None:
        outcome["is_error"] = bool(wr.is_error)
    if wr.session_id:
        store.set_session(task_id, wr.session_id)
    if wr.quota_reset_at:
        raise quota.QuotaWait(wr.quota_reset_at, "fix")
    if not detect_stall or not _stalled(before, _snapshot(wt), wr):
        return False
    used = sum(1 for e in store.events(task_id) if e["kind"] == "fresh-session")
    if used >= MAX_FRESH_PER_TASK:
        emit("worker-stalled", {"reason": "fresh-session cap reached"})
        return stall_is_terminal
    emit("fresh-session", {"reason": "fix round made no change (HEAD unchanged, "
                                     "tree clean); session likely out of budget"})
    before = _snapshot(wt)
    fresh_prompt = await asyncio.to_thread(_fresh_prompt, task_id, wt, feedback)
    wr = await lane.run_worker(wt, fresh_prompt, model, emit, resume=None, effort=effort,
                               stop_entry=_stop_entry(task_id))
    store.add_cost(task_id, wr.cost)
    store.set_summary(task_id, wr.summary)
    if outcome is not None:
        outcome["is_error"] = bool(wr.is_error)
    if wr.session_id:
        store.set_session(task_id, wr.session_id)
    if wr.quota_reset_at:
        raise quota.QuotaWait(wr.quota_reset_at, "fix")
    if _stalled(before, _snapshot(wt), wr):
        emit("worker-stalled", {"reason": "fresh session also made no change"})
        return stall_is_terminal
    return False


def _notify_async(title: str, message: str, priority: str = "default", *,
                  task_id: str | None = None, reason: str | None = None,
                  kind: str | None = None) -> None:
    fn = notify.notify_async
    wanted = {"task_id": task_id, "reason": reason, "kind": kind}
    try:
        params = inspect.signature(fn).parameters
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kw = wanted
        else:  # an older/fake sender: pass only what it accepts
            kw = {k: v for k, v in wanted.items() if k in params}
    except (TypeError, ValueError):
        kw = wanted
    fn(title, message, priority, **kw)


_PRIVACY_REASONS = frozenset({"pii-block", "pii-block-pushed", "pii-scan-error"})


def _lead_mode() -> str:
    """Routing mode for lead-handleable needs_human alerts: silent (default), off, or high."""
    raw = (os.environ.get("COXD_NOTIFY_LEAD_REASONS") or "").strip().lower()
    return raw if raw in ("silent", "off", "high") else "silent"


_login_lock = threading.Lock()


def _now() -> float:
    return time.time()


def _login_alert_path() -> Path:
    return registry.home() / "login_alert.json"


def _login_alert_claim(now: float | None = None) -> bool:
    """True (and records the time) if a 'login expired' alert may be sent now, i.e.
    none went out in the last LOGIN_ALERT_INTERVAL_S. Persisted so a restart or a
    burst of tasks cannot re-page. Claimed before sending so concurrent tasks can't
    double-send."""
    import triage
    now = _now() if now is None else now
    with _login_lock:
        p = _login_alert_path()
        last = 0.0
        try:
            last = float(json.loads(p.read_text()).get("last_sent", 0))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        if 0 <= now - last < triage.LOGIN_ALERT_INTERVAL_S:
            return False
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text(json.dumps({"last_sent": now}))
            os.replace(tmp, p)
        except OSError:
            pass  # can't persist: still send (better one extra page than none)
        return True


def _login_alert(now: float | None = None) -> bool:
    if not _login_alert_claim(now):
        return False
    notify.notify_async(
        "coxd · coxd login expired",
        "Claude login has expired on the host. Run `claude login` there, then "
        "resume the affected tasks.",
        priority="high", kind="login-expired")
    return True


def _record_failure_text(task_id: str, text: str | None) -> None:
    """Persist the error text of a worker/review error result as an `error` event, so
    the alert layer can recognise an expired login (see triage.is_login_failure)."""
    text = (text or "").strip()
    if text:
        try:  # never mask the real failure; a locked db defers it (replayed each tick)
            store.write_or_defer(store.append_event, task_id, "error", {"error": text[:500]})
        except Exception:  # noqa: BLE001
            pass


def _alert_needs_human(task_id: str) -> None:
    """The AFK ping for a task now in needs_human. Held while the one-shot auto-retry
    is still pending (it pages only if the retry also fails); login failures collapse
    into one rate-limited 'login expired' message."""
    try:
        import triage
        t = store.get_task(task_id)
        if not t or t.get("state") != "needs_human":
            return
        reason = t.get("reason")
        evs = store.events(task_id)
        retryable = bool(triage.triage(reason)["retry"]) or reason == "coxd-error"
        if triage.is_login_failure(
                reason, triage.current_attempt_events(evs) if retryable else []):
            if t.get("lane") != AGY_LANE:
                _login_alert()
            return
        if triage.retry_pending(t, evs):
            return  # held: the auto-retry (~10 min) goes first; its failure pings
        title = "coxd · needs you"
        msg = f"{task_id} ({t['repo']}): {triage.next_step_line(t)}"
        if triage.owner_only(reason):
            kind = "privacy-block" if reason in _PRIVACY_REASONS else "needs-human-owner"
            _notify_async(title, msg, "high", task_id=task_id, reason=reason, kind=kind)
        else:
            mode = _lead_mode()
            # high = the owner wants these at once; silent (default) = next collected message
            if mode == "high":
                _notify_async(title, msg, "high", task_id=task_id, reason=reason,
                              kind="needs-human-owner")
            elif mode == "silent" and t.get("lane") != AGY_LANE:
                _notify_async(title, msg, "low", task_id=task_id, reason=reason,
                              kind="needs-human")
    except Exception:  # an alert must never break a task
        pass


def _terminal(task_id: str, state: str, reason: str | None) -> str:
    store.set_state(task_id, state, reason)
    if state == "pr_ready":  # the AFK ping
        t = store.get_task(task_id)
        if t and t.get("lane") != AGY_LANE:
            ready_digest.record(task_id)
    elif state == "needs_human":
        _alert_needs_human(task_id)
    return state
