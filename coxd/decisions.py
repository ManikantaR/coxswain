"""Open human decisions aggregator and 24-hour reminder tracker.

Read-only over the coxd store, registry, and optional GitHub `coxd-pii-block`
issues. Surfaces every pending operator decision across all repos, sorted
oldest first, with a single concrete action per item. The only state written by
this module is `decisions_reminded.json` under `COXD_HOME` via `remind_due`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime

import ci_triage
import intake
import notify
import registry
import store
import triage

REMINDER_INTERVAL_S = 86400.0
PII_CACHE_TTL_S = 60.0
_GH_TIMEOUT_S = 10

_ISSUE_URL_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)")

# `deploy-held` call sites in landed.py (lines 646-681 and _migration_hold):
#   Actionable (surfaced):
#     - "deployer not configured"
#     - "PR merged into <base>, not <branch>"
#     - "could not resolve the merge commit"
#     - "no deployed-commit baseline yet (deploy once by hand)"
#     - "could not compare against the last deployed commit"
#     - "merge commit is not ahead of the last deployed commit (<status>)"
#     - "too many changed files to check for migrations"
#     - "changes since the last deploy include migrations"
#   Transient (excluded):
#     - "another deploy for this repo is running"
_TRANSIENT_HOLD_FRAGMENTS = (
    "another deploy",
    "already running",
    "already deploying",
)

_pii_cache_lock = threading.Lock()
_pii_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_remind_lock = threading.Lock()


def format_age(age_s: float) -> str:
    """Format an age in seconds as `<N>h` or `<N>d`."""
    secs = max(0.0, float(age_s))
    if secs >= 86400:
        return f"{int(secs // 86400)}d"
    return f"{int(secs // 3600)}h"


def _parse_iso(val: object) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        dt = datetime.fromisoformat(val.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _task_title(t: dict) -> str:
    raw = t.get("title") or t.get("intent") or t.get("brief") or ""
    return " ".join(str(raw).split())[:80]


def _last_state_ts(t: dict, evs: list[dict], now: float) -> float:
    ts = max(
        (
            float(e["ts"])
            for e in evs
            if e.get("kind") == "state" and e.get("ts") is not None
        ),
        default=None,
    )
    if ts is not None:
        return ts
    fallback = t.get("updated") or t.get("created")
    return float(fallback) if fallback is not None else now


def _is_transient_hold(reason: str) -> bool:
    low = reason.lower()
    return any(frag in low for frag in _TRANSIENT_HOLD_FRAGMENTS)


def _latest_deploy_held(evs: list[dict]) -> dict | None:
    """Return the latest `deploy-held` event if no later `deployed` event exists."""
    held_idx = -1
    held_ev: dict | None = None
    for idx, ev in enumerate(evs):
        if ev.get("kind") == "deploy-held":
            held_idx = idx
            held_ev = ev
    if held_ev is None:
        return None
    held_ts = held_ev.get("ts")
    for idx, ev in enumerate(evs):
        if ev.get("kind") != "deployed":
            continue
        if idx > held_idx:
            return None
        ev_ts = ev.get("ts")
        if held_ts is not None and ev_ts is not None and float(ev_ts) > float(held_ts):
            return None
    return held_ev


def _proposal_since(
    repo: str,
    repo_tasks: list[dict],
    events_fn: Callable[[str], list[dict]],
    now: float,
) -> float:
    """Proposal timestamp for a `merge_level == "proposed"` repo.

    `registry.py` does not store when a repo transitioned to `proposed`.
    Fall back to:
      1. earliest `streak` event timestamp across that repo's tasks,
      2. oldest task `updated` (or `created`) timestamp for that repo,
      3. registry file mtime, or `now`.
    """
    streak_ts = [
        float(e["ts"])
        for t in repo_tasks
        for e in events_fn(t["id"])
        if e.get("kind") == "streak" and e.get("ts") is not None
    ]
    if streak_ts:
        return min(streak_ts)
    task_ts = [
        float(val)
        for t in repo_tasks
        for val in (t.get("updated") or t.get("created"),)
        if val is not None
    ]
    if task_ts:
        return min(task_ts)
    try:
        return registry._path(repo).stat().st_mtime
    except OSError:
        return now


def _known_repos(tasks: list[dict]) -> set[str]:
    names = {t["repo"] for t in tasks if t.get("repo")}
    repos_dir = registry.home() / "repos"
    try:
        if repos_dir.is_dir():
            for p in repos_dir.glob("*.json"):
                if p.stem:
                    names.add(p.stem)
    except OSError:
        pass
    return names


def _default_gh_fetch(slug: str) -> list[dict]:
    try:
        proc = subprocess.run(
            [
                "gh",
                "issue",
                "list",
                "-R",
                slug,
                "--label",
                intake.PII_BLOCK,
                "--state",
                "open",
                "--json",
                "number,title,url,updatedAt",
                "--limit",
                "100",
            ],
            capture_output=True,
            text=True,
            timeout=_GH_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if proc.returncode != 0:
        return []
    try:
        data = json.loads(proc.stdout or "[]")
    except ValueError:
        return []
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _cached_fetch_pii_issues(slug: str, now: float) -> list[dict]:
    cache_key = (str(registry.home()), slug)
    with _pii_cache_lock:
        entry = _pii_cache.get(cache_key)
        if entry is not None and 0 <= (now - entry[0]) < PII_CACHE_TTL_S:
            return list(entry[1])
    issues = _default_gh_fetch(slug)
    with _pii_cache_lock:
        _pii_cache[cache_key] = (now, list(issues))
    return issues


def _cache_only_fetch_pii_issues(slug: str) -> list[dict]:
    """Last known PII issues for `slug` (any age); never shells out to `gh`."""
    with _pii_cache_lock:
        entry = _pii_cache.get((str(registry.home()), slug))
        return list(entry[1]) if entry is not None else []


def _reset_pii_cache() -> None:
    """Clear the module-level PII issue cache (intended for tests)."""
    with _pii_cache_lock:
        _pii_cache.clear()


def _issue_identity(
    slug: str, issue: dict
) -> tuple[tuple[str, int] | None, str | None, int | None]:
    raw_num = issue.get("number")
    num: int | None = None
    if isinstance(raw_num, int) and not isinstance(raw_num, bool):
        num = raw_num
    elif isinstance(raw_num, str) and raw_num.isdigit():
        num = int(raw_num)
    url = str(issue.get("url") or "").strip() or None
    if url:
        m = _ISSUE_URL_RE.search(url)
        if m:
            url_slug, url_num = m.group(1).lower(), int(m.group(2))
            if num is None:
                num = url_num
            return (url_slug, url_num), url, num
    if slug and num is not None:
        return (slug.lower(), num), url, num
    return None, url, num


def collect(
    now: float | None = None,
    gh_fetch: Callable[[str], list[dict]] | None = None,
    offline: bool = False,
) -> list[dict]:
    """Return open decisions across all repos, sorted oldest first.

    `offline=True` never calls `gh`: PII-block issues come from the last cached
    fetch only. Use it on synchronous hot paths (e.g. STATUS.md rendering)."""
    now_ts = time.time() if now is None else float(now)
    tasks = store.list_tasks()
    events_cache: dict[str, list[dict]] = {}

    def _events(tid: str) -> list[dict]:
        if tid not in events_cache:
            events_cache[tid] = store.events(tid)
        return events_cache[tid]

    items: list[dict] = []
    covered_issues: set[tuple[str, int]] = set()
    covered_urls: set[str] = set()

    # 1. needs_human tasks (excluding benign stopped-by-user and pending auto-retries)
    for t in tasks:
        if t.get("state") != "needs_human" or store.is_archived(t):
            continue
        reason = t.get("reason") or ""
        if reason == "stopped-by-user":
            continue
        evs = _events(t["id"])
        if triage.retry_pending(t, evs):
            continue
        since = _last_state_ts(t, evs, now_ts)
        title = _task_title(t)
        summary = (
            f"[{reason}] {title}"
            if (reason and title)
            else (reason or title or "needs_human")
        )
        hint = " ".join(triage.next_step_line(t).split())
        items.append(
            {
                "key": f"needs_human:{t['id']}",
                "kind": "needs_human",
                "repo": t.get("repo") or "",
                "task_id": t["id"],
                "summary": summary,
                "since": since,
                "age_s": max(0.0, now_ts - since),
                "action": f"POST /api/task/{t['id']}/resume — {hint}",
            }
        )
        ref = store.issue_ref(t.get("brief"))
        if ref is not None:
            covered_issues.add((ref[0].lower(), ref[1]))
            covered_urls.add(f"https://github.com/{ref[0]}/issues/{ref[1]}".lower())

    # 2. deploy-held landed tasks (excluding transient holds and tasks with a later deploy)
    for t in tasks:
        if t.get("state") != "landed" or store.is_archived(t):
            continue
        evs = _events(t["id"])
        held = _latest_deploy_held(evs)
        if held is None:
            continue
        reason = str((held.get("data") or {}).get("reason") or "").strip()
        if reason and _is_transient_hold(reason):
            continue
        held_ts = held.get("ts")
        since = (
            float(held_ts)
            if held_ts is not None
            else float(t.get("updated") or t.get("created") or now_ts)
        )
        items.append(
            {
                "key": f"deploy-held:{t['id']}",
                "kind": "deploy-held",
                "repo": t.get("repo") or "",
                "task_id": t["id"],
                "summary": f"deploy held: {reason}" if reason else "deploy held",
                "since": since,
                "age_s": max(0.0, now_ts - since),
                "action": f"POST /api/task/{t['id']}/deploy",
            }
        )

    # 3. Auto-merge proposals (repos at merge_level == "proposed")
    tasks_by_repo: dict[str, list[dict]] = {}
    for t in tasks:
        r = t.get("repo")
        if r:
            tasks_by_repo.setdefault(r, []).append(t)
    for repo in sorted(_known_repos(tasks)):
        if registry.merge_level(repo) != "proposed":
            continue
        since = _proposal_since(repo, tasks_by_repo.get(repo, []), _events, now_ts)
        streak = store.get_clean_streak(repo)
        items.append(
            {
                "key": f"automerge-proposal:{repo}",
                "kind": "automerge-proposal",
                "repo": repo,
                "task_id": None,
                "summary": (
                    f"auto-merge proposed (clean streak {streak}/{registry.AUTO_MERGE_STREAK})"
                ),
                "since": since,
                "age_s": max(0.0, now_ts - since),
                "action": f"POST /api/repo/{repo}/approve-auto-merge",
            }
        )

    # 4. Waiting quota tasks
    for t in store.waiting_quota_tasks():
        if store.is_archived(t):
            continue
        tid = t["id"]
        evs = _events(tid)
        since = _last_state_ts(t, evs, now_ts)
        reason = t.get("reason") or "usage limit"
        items.append(
            {
                "key": f"waiting_quota:{tid}",
                "kind": "waiting_quota",
                "repo": t.get("repo") or "",
                "task_id": tid,
                "summary": f"waiting for quota ({reason})",
                "since": since,
                "age_s": max(0.0, now_ts - since),
                "action": f'POST /api/task/{tid}/release-quota {{"all":true}}',
            }
        )

    # 5. coxd-pii-block GitHub issues (deduped against tasks already listed via needs_human)
    try:
        enabled = intake.enabled_repos()
    except Exception:  # noqa: BLE001
        enabled = []
    seen_pii_keys: set[str] = set()
    for r in enabled:
        if not isinstance(r, dict):
            continue
        repo_name = str(r.get("name") or "")
        slug = r.get("slug") or (ci_triage.repo_slug(r["path"]) if r.get("path") else None)
        if not slug:
            continue
        repo_name = repo_name or slug
        if gh_fetch is not None:
            try:
                raw_issues = gh_fetch(slug)
            except Exception:  # noqa: BLE001
                raw_issues = []
            issues = (
                [x for x in raw_issues if isinstance(x, dict)]
                if isinstance(raw_issues, list)
                else []
            )
        elif offline:
            issues = _cache_only_fetch_pii_issues(slug)
        else:
            issues = _cached_fetch_pii_issues(slug, now_ts)
        for issue in issues:
            ident, url, num = _issue_identity(slug, issue)
            if num is None:
                continue
            if ident is not None and ident in covered_issues:
                continue
            if url and url.lower() in covered_urls:
                continue
            key = f"pii-block:{repo_name}#{num}"
            if key in seen_pii_keys:
                continue
            seen_pii_keys.add(key)
            since = (
                _parse_iso(issue.get("updatedAt"))
                or _parse_iso(issue.get("createdAt"))
                or now_ts
            )
            title = " ".join(str(issue.get("title") or "").split())[:80]
            items.append(
                {
                    "key": key,
                    "kind": "pii-block",
                    "repo": repo_name,
                    "task_id": None,
                    "summary": f"PII-blocked issue #{num}: {title}" if title else f"#{num}",
                    "since": since,
                    "age_s": max(0.0, now_ts - since),
                    "action": "reword or fix the issue, then relabel `coxd-ready`",
                }
            )

    items.sort(key=lambda item: (item["since"], item["key"]))
    return items


def _reminded_path():
    return registry.home() / "decisions_reminded.json"


def _load_reminded() -> tuple[dict[str, float], bool]:
    p = _reminded_path()
    if not p.exists():
        return {}, False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}, True
    if not isinstance(data, dict):
        return {}, True
    out: dict[str, float] = {}
    for k, v in data.items():
        if isinstance(k, str) and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = float(v)
    return out, True


def _write_reminded(data: dict[str, float]) -> None:
    p = _reminded_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(
        f".{p.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    )
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, p)


def remind_due(items: list[dict], now: float | None = None) -> list[dict]:
    """Return items whose last reminder is missing or >= 24 h old, stamp them,
    prune closed keys, and send one `notify.notify_async` per non-empty batch."""
    now_ts = time.time() if now is None else float(now)
    with _remind_lock:
        raw, existed = _load_reminded()
        open_keys = {item["key"] for item in items if isinstance(item.get("key"), str)}
        reminded = {k: v for k, v in raw.items() if k in open_keys}
        due: list[dict] = []
        for item in items:
            key = item.get("key")
            if not isinstance(key, str) or not key:
                continue
            last = reminded.get(key)
            if last is None or (now_ts - last) >= REMINDER_INTERVAL_S:
                due.append(item)
                reminded[key] = now_ts
        if reminded != raw or (due and not existed):
            _write_reminded(reminded)

    if due:
        lines = [
            f"• {d['key']} ({format_age(d['age_s'])}) — {d['summary']} → {d['action']}"
            for d in due[:20]
        ]
        if len(due) > 20:
            lines.append(f"... and {len(due) - 20} more")
        noun = "decision" if len(due) == 1 else "decisions"
        notify.notify_async(
            f"coxd · {len(due)} open {noun}",
            "\n".join(lines),
        )
    return due
