"""Auto-archive landed cards a while after they land (owner decision 2026-12-09).

Only tasks in state exactly `landed` are touched; every other state (needs_human,
pr_ready, failed, waiting_*, active ones) is left alone. Uses `store.archive_task`,
the same call the board's Archive button makes for landed tasks.

Configured by COXD_AUTO_ARCHIVE_LANDED_HOURS (default 24; 0, negative or
unparsable = off), read at call time.
"""
from __future__ import annotations

import os
import time

import store

DEFAULT_HOURS = 24.0


def configured_hours() -> float:
    raw = os.environ.get("COXD_AUTO_ARCHIVE_LANDED_HOURS")
    if raw is None or not raw.strip():
        return DEFAULT_HOURS
    try:
        h = float(raw)
    except ValueError:
        return 0.0
    return h if h == h and h > 0 and h != float("inf") else 0.0  # NaN/inf/<=0 → off


def _landed_ts(t: dict, evs: list[dict] | None = None) -> float | None:
    """When the clock starts: latest `state=landed` or `unarchived` event (a manual
    unarchive restarts it), else updated/created."""
    ts: float | None = None
    for e in (store.events(t["id"]) if evs is None else evs):
        d = e.get("data")
        if e.get("ts") is None:
            continue
        if e.get("kind") == "unarchived" or (
                e.get("kind") == "state" and isinstance(d, dict)
                and d.get("state") == "landed"):
            ts = float(e["ts"])
    if ts is not None:
        return ts
    for k in ("updated", "created"):
        if t.get(k):
            return float(t[k])
    return None


def auto_archive_at(
    t: dict, evs: list[dict] | None, hours: float | None = None
) -> float | None:
    """Read-only timestamp when a landed task will auto-archive, or None when off."""
    hours = configured_hours() if hours is None else hours
    if not hours or hours <= 0 or hours != hours or hours == float("inf"):
        return None
    landed = _landed_ts(t, evs)
    return None if landed is None else landed + hours * 3600


def sweep(now: float | None = None, hours: float | None = None) -> list[str]:
    """Archive landed tasks older than the threshold; return the archived ids."""
    hours = configured_hours() if hours is None else hours
    if not hours or hours <= 0:
        return []
    now = time.time() if now is None else now
    archived: list[str] = []
    for t in store.list_tasks():
        if t.get("state") != "landed" or t.get("archived_at"):
            continue
        tid = t["id"]
        try:
            landed = _landed_ts(t)
            if landed is None or now - landed <= hours * 3600:
                continue
            cur = store.get_task(tid)  # re-check: state may have moved since listing
            if not cur or cur["state"] != "landed" or cur.get("archived_at"):
                continue
            if not store.archive_task(tid, only_state="landed"):
                continue
            archived.append(tid)
            print(f"[auto-archive] archived {tid} (landed {(now - landed) / 3600:.1f}h ago)")
        except Exception as e:  # noqa: BLE001 - one bad card must not stop the sweep
            print(f"[auto-archive] failed for {tid}: {type(e).__name__}")
    return archived
