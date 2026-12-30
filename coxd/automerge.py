"""Auto-merge sweep for repos that earned `merge_level == "auto"` (DECISIONS D29).

Merges only `pr_ready` GREEN PRs whose CI is green, branch is CLEAN (up to date),
and that touch no migrations, sacred paths, or open `Depends on` issues. Every check
fails closed. Eligible PRs wait out a 10-minute cancel window (tracked via task
events, no schema change) and are re-verified against the same head commit at the
deadline before running `gh pr merge --squash --match-head-commit <sha>`.
"""

from __future__ import annotations

import fnmatch
import json
import math
import re
import threading
import time

import ci_triage
import intake
import landed
import notify
import registry
import store

DEFAULT_WINDOW_S = 600
# `gh pr view --json files` uses GraphQL PullRequest.files which truncates at 100 entries.
_MAX_PR_FILES = 100

_WINDOW_TERMINAL = {
    "automerge-cancelled",
    "automerge-merged",
    "automerge-aborted",
    "automerge-failed",
}

_PR_URL_RE = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
_ISSUE_LINE_RE = re.compile(
    r"GitHub issue:\s*https://github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)",
    re.IGNORECASE,
)

_window_lock = threading.Lock()
_merge_lock = threading.Lock()


def _pr_number(pr_url: str) -> str | None:
    tail = (pr_url or "").rstrip("/").rsplit("/", 1)[-1]
    return tail if tail.isdigit() else None


def _slug_from_pr_url(pr_url: str) -> str | None:
    m = _PR_URL_RE.search(pr_url or "")
    return m.group(1) if m else None


def active_window(evs: list[dict]) -> dict | None:
    """Return the open `automerge-scheduled` event payload, or None if no window is open."""
    for e in reversed(evs):
        kind = e.get("kind")
        if kind in _WINDOW_TERMINAL:
            return None
        if kind == "automerge-scheduled":
            d = e.get("data")
            return d if isinstance(d, dict) else None
    return None


def window_deadline(t: dict, evs: list[dict]) -> float | None:
    """Deadline epoch seconds for an open auto-merge window on a pr_ready task, else None."""
    if t.get("state") != "pr_ready" or store.is_archived(t):
        return None
    win = active_window(evs)
    if not win:
        return None
    dl = win.get("deadline")
    if isinstance(dl, bool) or not isinstance(dl, (int, float)) or not math.isfinite(dl):
        return None
    return float(dl)


def _has_event_for_sha(evs: list[dict], kind: str, sha: str) -> bool:
    return any(
        e.get("kind") == kind and (e.get("data") or {}).get("sha") == sha
        for e in evs
    )


def _is_cancelled(evs: list[dict], sha: str) -> bool:
    return _has_event_for_sha(evs, "automerge-cancelled", sha)


def _pr_view(pr_num: str, slug: str) -> dict | None:
    try:
        r = landed._run([
            "gh", "pr", "view", pr_num, "-R", slug, "--json",
            "mergeStateStatus,mergeable,headRefOid,files",
        ])
    except Exception:  # noqa: BLE001 - fail closed
        return None
    if r.returncode != 0:
        return None
    try:
        d = json.loads(r.stdout or "")
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def _check_depends_on(brief: str, slug: str) -> tuple[bool, str]:
    """Fail closed: open dependency or unreadable issue body means wait."""
    text = brief or ""
    m = _ISSUE_LINE_RE.search(text)
    if m:
        issue_slug, issue_num = m.group(1), m.group(2)
        try:
            r = landed._run([
                "gh", "issue", "view", issue_num, "-R", issue_slug, "--json", "body",
            ])
        except Exception:  # noqa: BLE001 - fail closed
            return False, "could not fetch issue body"
        if r.returncode != 0:
            return False, "could not fetch issue body"
        try:
            data = json.loads(r.stdout or "")
        except ValueError:
            return False, "could not parse issue body"
        if not isinstance(data, dict) or "body" not in data:
            return False, "issue body unavailable"
        raw_body = data["body"]
        if raw_body is not None and not isinstance(raw_body, str):
            return False, "issue body invalid"
        body = raw_body or ""
        try:
            if intake._open_deps(issue_slug, body):
                return False, "open Depends on dependency"
        except Exception:  # noqa: BLE001 - fail closed
            return False, "dependency lookup failed"
        return True, ""
    if "github issue:" in text.lower():
        return False, "unparseable GitHub issue URL in brief"
    if intake._DEP_RE.search(text):
        try:
            if intake._open_deps(slug, text):
                return False, "open Depends on dependency"
        except Exception:  # noqa: BLE001 - fail closed
            return False, "dependency lookup failed"
    return True, ""


def _check_eligible(t: dict, slug: str) -> tuple[bool, str, str | None]:
    """Internal eligibility check returning (ok, why, head_sha). Fails closed everywhere."""
    if not isinstance(t, dict):
        return False, "invalid task", None
    repo = t.get("repo") or ""
    if registry.merge_level(repo) != "auto":
        return False, "repo merge_level is not auto", None
    if t.get("state") != "pr_ready":
        return False, f"state is {t.get('state')}, not pr_ready", None
    pr_url = t.get("pr_url") or ""
    if not pr_url:
        return False, "missing pr_url", None
    if store.is_archived(t):
        return False, "task is archived", None
    if t.get("greenlight_tier") != "GREEN":
        return False, f"tier is {t.get('greenlight_tier') or 'none'}, not GREEN", None

    raw_reasons = t.get("greenlight_reasons")
    try:
        reasons = json.loads(raw_reasons) if raw_reasons else []
    except (ValueError, TypeError):
        return False, "unreadable greenlight_reasons", None
    if not isinstance(reasons, list):
        return False, "invalid greenlight_reasons", None
    if any("sacred" in str(r).lower() for r in reasons):
        return False, "greenlight reasons include sacred path", None

    pr_num = _pr_number(pr_url)
    if not pr_num or not slug:
        return False, "invalid pr_url or repo slug", None

    pr = _pr_view(pr_num, slug)
    if pr is None:
        return False, "could not fetch PR details", None

    merge_state = pr.get("mergeStateStatus")
    if merge_state != "CLEAN":
        return False, f"branch not clean ({merge_state or 'unknown'})", None
    mergeable = pr.get("mergeable")
    if mergeable is not None and mergeable != "MERGEABLE":
        return False, f"PR not mergeable ({mergeable})", None

    head_sha = pr.get("headRefOid")
    if not isinstance(head_sha, str) or not head_sha.strip():
        return False, "missing headRefOid", None
    head_sha = head_sha.strip()

    raw_files = pr.get("files")
    if not isinstance(raw_files, list):
        return False, "PR files unavailable", head_sha
    if (len(raw_files) >= _MAX_PR_FILES
            or pr.get("truncated") is True
            or pr.get("files_truncated") is True
            or (isinstance(pr.get("changedFiles"), int)
                and pr["changedFiles"] > len(raw_files))):
        return False, "PR file list truncated", head_sha

    paths: list[str] = []
    for item in raw_files:
        if isinstance(item, dict):
            p = item.get("path")
            if not isinstance(p, str) or not p:
                return False, "malformed PR file entry", head_sha
            paths.append(p)
            prev = item.get("previous_path") or item.get("previousFilename")
            if isinstance(prev, str) and prev:
                paths.append(prev)
        elif isinstance(item, str) and item:
            paths.append(item)
        else:
            return False, "malformed PR file entry", head_sha

    evs = store.events(t["id"])
    if _is_cancelled(evs, head_sha):
        return False, "cancelled for this head commit", head_sha
    if _has_event_for_sha(evs, "automerge-merged", head_sha):
        return False, "already merged for this head commit", head_sha
    if _has_event_for_sha(evs, "automerge-failed", head_sha):
        return False, "merge already failed for this head commit", head_sha

    entry = registry.load(repo)
    if entry is None:
        return False, "repo registry entry missing", head_sha
    dep = entry.get("deploy")
    if dep is not None and not isinstance(dep, dict):
        return False, "invalid deploy config", head_sha
    raw_dirs = (dep or {}).get("migration_dirs")
    if raw_dirs is None:
        mig_dirs = list(landed._DEFAULT_MIGRATION_DIRS)
    elif isinstance(raw_dirs, list):
        mig_dirs = [d for d in raw_dirs if isinstance(d, str) and d.strip()]
        if not mig_dirs:
            mig_dirs = list(landed._DEFAULT_MIGRATION_DIRS)
    else:
        return False, "invalid migration_dirs config", head_sha
    for p in paths:
        if landed._in_migration_dir(p, mig_dirs):
            return False, f"touches migration path ({p})", head_sha

    raw_sacred = entry.get("sacred_globs")
    if raw_sacred is not None and not isinstance(raw_sacred, list):
        return False, "invalid sacred_globs config", head_sha
    sacred_globs = [g for g in (raw_sacred or []) if isinstance(g, str) and g]
    for p in paths:
        if any(fnmatch.fnmatch(p, g) for g in sacred_globs):
            return False, f"touches sacred path ({p})", head_sha

    try:
        ci_green, commits = landed._pr_facts(pr_url, slug)
    except Exception:  # noqa: BLE001 - fail closed
        return False, "CI status lookup failed", head_sha
    if not ci_green:
        return False, "CI is not green", head_sha

    # Every commit on the PR must be coxd's own (same identity rule as is_clean_merge);
    # a person's/outsider's push after review was never covered by the GREEN tier.
    bots = [landed.coxd_identity_email(t.get("repo_path"))]
    raw_bots = entry.get("bot_authors")
    if isinstance(raw_bots, list):
        bots += [b for b in raw_bots if isinstance(b, str)]
    bot_set = {b.strip().lower() for b in bots if b and b.strip()}
    if not bot_set:
        return False, "coxd commit identity unknown", head_sha
    if not commits:
        return False, "PR commits unavailable", head_sha
    if not all((a or "").lower() in bot_set and (c or "").lower() in bot_set
               for a, c in commits):
        return False, "PR has non-coxd commit", head_sha

    dep_ok, dep_why = _check_depends_on(t.get("brief") or "", slug)
    if not dep_ok:
        return False, dep_why, head_sha

    return True, "eligible", head_sha


def eligible(t: dict, slug: str) -> tuple[bool, str]:
    """Return (ok, why) for whether `t` is eligible to schedule/execute auto-merge."""
    ok, why, _sha = _check_eligible(t, slug)
    return ok, why


def cancel(tid: str) -> tuple[bool, str]:
    """Cancel an open auto-merge window for `tid`. Returns (ok, message).

    Leaves the task at `pr_ready` so a person can merge by hand; never re-schedules
    for the cancelled head sha.
    """
    with _window_lock:
        t = store.get_task(tid)
        if not t:
            return False, "unknown task"
        if t.get("state") != "pr_ready" or store.is_archived(t):
            return False, "no open auto-merge window"
        win = active_window(store.events(tid))
        if win is None:
            return False, "no open auto-merge window"
        store.append_event(tid, "automerge-cancelled", {"sha": win.get("sha")})
        return True, "cancelled"


def _resolve_slug(t: dict) -> str | None:
    slug = ci_triage.repo_slug(t["repo_path"]) if t.get("repo_path") else None
    if slug:
        return slug
    return _slug_from_pr_url(t.get("pr_url") or "")


def _abort_if_open(tid: str, sched_sha: str | None, reason: str,
                   head_sha: str | None = None) -> bool:
    with _window_lock:
        win = active_window(store.events(tid))
        if win is None or win.get("sha") != sched_sha:
            return False
        data: dict = {"sha": sched_sha, "reason": reason}
        if head_sha and head_sha != sched_sha:
            data["head_sha"] = head_sha
        store.append_event(tid, "automerge-aborted", data)
        return True


def sweep(now: float | None = None, window_s: int = DEFAULT_WINDOW_S) -> list[dict]:
    """One auto-merge pass: schedule newly eligible PRs and merge those past their window.

    Runs merges one at a time, at most one merge per repo per pass.
    """
    now = time.time() if now is None else float(now)
    actions: list[dict] = []
    merged_repos: set[str] = set()

    for t in store.list_tasks():
        if t.get("state") != "pr_ready" or not t.get("pr_url") or store.is_archived(t):
            continue
        tid = t["id"]
        repo = t["repo"]
        evs = store.events(tid)
        win = active_window(evs)

        if win is None and registry.merge_level(repo) != "auto":
            continue

        if win is not None:
            sched_sha = win.get("sha")
            deadline = win.get("deadline")
            if (isinstance(deadline, bool) or not isinstance(deadline, (int, float))
                    or not math.isfinite(deadline)):
                if _abort_if_open(tid, sched_sha, "invalid window deadline"):
                    actions.append({"task_id": tid, "action": "aborted",
                                    "reason": "invalid window deadline"})
                continue
            if now < deadline:
                continue
            if repo in merged_repos:
                continue  # one merge per repo per pass
            slug = _resolve_slug(t)
            if not slug:
                if _abort_if_open(tid, sched_sha, "cannot resolve repo slug"):
                    actions.append({"task_id": tid, "action": "aborted"})
                continue
            ok, why, head_sha = _check_eligible(t, slug)
            if not ok:
                if _abort_if_open(tid, sched_sha, why, head_sha=head_sha):
                    actions.append({"task_id": tid, "action": "aborted", "reason": why})
                continue
            if not sched_sha or head_sha != sched_sha:
                if _abort_if_open(tid, sched_sha, "head commit changed", head_sha=head_sha):
                    actions.append({"task_id": tid, "action": "aborted",
                                    "reason": "head commit changed"})
                continue
            pr_num = _pr_number(t["pr_url"])
            if not pr_num:
                if _abort_if_open(tid, sched_sha, "invalid pr_url"):
                    actions.append({"task_id": tid, "action": "aborted"})
                continue
            with _merge_lock:
                # Hold _window_lock through the merge so cancel() either lands before
                # (merge skipped) or sees the window already closed (reports failure).
                with _window_lock:
                    cur = store.get_task(tid)
                    cur_evs = store.events(tid)
                    cur_win = active_window(cur_evs)
                    if (not cur or cur.get("state") != "pr_ready" or store.is_archived(cur)
                            or cur_win is None or cur_win.get("sha") != sched_sha
                            or _is_cancelled(cur_evs, sched_sha)):
                        continue
                    merged_repos.add(repo)
                    try:
                        r = landed._run([
                            "gh", "pr", "merge", pr_num, "-R", slug,
                            "--squash", "--match-head-commit", sched_sha,
                        ])
                    except Exception as e:  # noqa: BLE001 - record failure, never crash sweep
                        store.append_event(tid, "automerge-failed",
                                           {"sha": sched_sha, "error": str(e)[-400:]})
                        actions.append({"task_id": tid, "action": "failed"})
                        continue
                    if r.returncode == 0:
                        store.append_event(tid, "automerge-merged",
                                           {"sha": sched_sha, "pr_url": t["pr_url"]})
                        actions.append({"task_id": tid, "action": "merged", "sha": sched_sha})
                    else:
                        err = "\n".join(x for x in ((r.stderr or "").strip(),
                                                    (r.stdout or "").strip()) if x)[-400:]
                        err = err or f"gh pr merge exited {r.returncode}"
                        store.append_event(tid, "automerge-failed",
                                           {"sha": sched_sha, "error": err})
                        actions.append({"task_id": tid, "action": "failed", "error": err})
            continue

        # No open window: check eligibility and schedule cancel window.
        slug = _resolve_slug(t)
        if not slug:
            continue
        ok, _why, head_sha = _check_eligible(t, slug)
        if not ok or not head_sha:
            continue
        with _window_lock:
            cur_evs = store.events(tid)
            if active_window(cur_evs) is not None or _is_cancelled(cur_evs, head_sha):
                continue
            deadline = now + window_s
            store.append_event(tid, "automerge-scheduled", {
                "sha": head_sha,
                "deadline": deadline,
                "window_s": window_s,
            })
        pr_num = _pr_number(t["pr_url"]) or ""
        mins = max(1, round(window_s / 60))
        notify.notify_async(
            f"coxd: merging in {mins} min",
            f"{repo} PR #{pr_num} ({head_sha[:7]}) — auto-merging in {mins} min. "
            f"Cancel on the board if needed.\n{t['pr_url']}",
            "default",
            task_id=tid,
            reason="automerge-scheduled", kind="auto-merge")
        actions.append({"task_id": tid, "action": "scheduled", "sha": head_sha,
                        "deadline": deadline})

    return actions
