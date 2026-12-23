"""Cached per-repo open-issue counts for the board's "Open issues" row.

A background loop (`run`) reads each registered repo's open issues from GitHub on its own
timer (default 10 min), independent of the browser poll and of the factory pause flag. The
browser only ever reads the cache via `payload`. Read-only: nothing here labels, closes or
reorders issues. Pull requests (items carrying `pull_request`) are never counted.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import subprocess
import threading
import time

import ci_triage
import intake
import repos
import store

GROUPS = ("not_queued", "queued", "waiting", "working", "needs_you")
_NEEDS_YOU_LABELS = {intake.NEEDS_HUMAN, intake.UNTRUSTED, intake.PII_BLOCK}
_QUEUED_LABELS = {intake.READY, intake.AGY}

_lock = threading.Lock()
_cache: dict[str, dict] = {}


def interval_s() -> float:
    try:
        return max(1.0, float(os.environ.get("COXD_ISSUE_COUNTS_INTERVAL_S", "600")))
    except ValueError:
        return 600.0


def _fetch(slug: str) -> list[dict]:
    """All open items (issues AND PRs) of `slug`, across pages. Raises on any gh failure."""
    r = subprocess.run(
        ["gh", "api", "--paginate", "--slurp",
         f"repos/{slug}/issues?state=open&per_page=100"],
        capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError("gh api failed")
    pages = json.loads(r.stdout or "[]")
    if not isinstance(pages, list):
        raise RuntimeError("unexpected gh output")
    items: list[dict] = []
    for p in pages:
        for it in (p if isinstance(p, list) else [p]):
            if isinstance(it, dict):
                items.append(it)
    return items


def _label_names(issue: dict) -> set[str]:
    out: set[str] = set()
    for lb in issue.get("labels") or ():
        n = lb.get("name") if isinstance(lb, dict) else lb
        if isinstance(n, str):
            out.add(n)
    return out


def classify(issue: dict) -> str:
    """The single group an issue belongs to. Precedence: needs you, working, waiting,
    queued, then not queued."""
    names = _label_names(issue)
    if names & _NEEDS_YOU_LABELS:
        return "needs_you"
    if intake.WORKING in names:
        return "working"
    if intake.WAITING in names:
        return "waiting"
    if names & _QUEUED_LABELS:
        return "queued"
    return "not_queued"


def _waits_for(issue: dict) -> int | None:
    body = intake.clean(str(issue.get("body") or ""))
    for m in intake._DEP_RE.finditer(body):
        for g in m.groups():
            if g and g.isdigit():
                return int(g)
    return None


def _row(issue: dict, group: str) -> dict:
    return {
        "number": issue.get("number"),
        "title": str(issue.get("title") or ""),
        "url": str(issue.get("html_url") or ""),
        "created_at": str(issue.get("created_at") or ""),
        "size": store.size_of_labels(issue.get("labels")),
        "waits_for": _waits_for(issue) if group == "waiting" else None,
    }


def build(items: list[dict]) -> dict:
    """{total, not_queued, groups} from raw items; PRs are dropped."""
    groups: dict[str, list[dict]] = {g: [] for g in GROUPS}
    for it in items:
        if "pull_request" in it or not isinstance(it.get("number"), int):
            continue
        g = classify(it)
        groups[g].append(_row(it, g))
    for rows in groups.values():
        rows.sort(key=lambda r: (r["created_at"], r["number"]))
    total = sum(len(v) for v in groups.values())
    return {"total": total, "not_queued": len(groups["not_queued"]), "groups": groups}


def _failed(old: dict | None, name: str, slug: str | None, msg: str, now: float) -> dict:
    """Entry after a failed read: keep the last good numbers (and their ok_at), else a
    never-read entry (total None -> the board shows a dash)."""
    if old and old.get("ok_at"):
        return {**old, "slug": slug, "error": msg, "failed_at": now}
    return {"name": name, "slug": slug, "ok_at": None, "total": None, "not_queued": None,
            "groups": None, "error": msg, "failed_at": now}


def refresh_once(now: float | None = None) -> None:
    """Refresh every registered repo. A failed read keeps the last good numbers."""
    now = time.time() if now is None else now
    seen: set[str] = set()
    for r in repos.list_repos():
        name = r["name"]
        seen.add(name)
        try:
            slug = ci_triage.repo_slug(r["path"])
        except Exception:  # noqa: BLE001
            slug = None
        with _lock:
            old = _cache.get(name)
        if not slug:
            with _lock:
                _cache[name] = _failed(old, name, None, "no GitHub remote", now)
            continue
        try:
            built = build(_fetch(slug))
            entry = {"name": name, "slug": slug, "ok_at": now, "error": None,
                     "failed_at": None, **built}
        except Exception as e:  # noqa: BLE001
            entry = _failed(old, name, slug, type(e).__name__[:80], now)
        with _lock:
            _cache[name] = entry
    with _lock:
        for gone in [k for k in _cache if k not in seen]:
            del _cache[gone]


def payload(now: float | None = None) -> dict:
    """A fresh copy of the cache with `age_s` (seconds since the last good read, or None).
    Repos not yet read appear with total None so the board shows a dash, not 0."""
    now = time.time() if now is None else now
    out = []
    for r in repos.list_repos():
        with _lock:
            e = copy.deepcopy(_cache.get(r["name"]))
        if e is None:
            e = {"name": r["name"], "slug": None, "ok_at": None, "total": None,
                 "not_queued": None, "groups": None, "error": None, "failed_at": None}
        e["age_s"] = max(0.0, now - e["ok_at"]) if e.get("ok_at") else None
        out.append(e)
    return {"repos": out, "interval_s": interval_s()}


def reset() -> None:
    with _lock:
        _cache.clear()


async def run() -> None:
    # Deliberately does NOT consult factory.is_paused(): counts are read-only.
    while True:
        try:
            await asyncio.to_thread(refresh_once)
        except Exception as e:  # noqa: BLE001
            print(f"issue counts refresh failed: {type(e).__name__}")
        await asyncio.sleep(interval_s())
