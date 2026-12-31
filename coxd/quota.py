"""Wait out the subscription usage limit instead of failing the task.

When the 5-hour (or weekly) window runs out mid-task, the SDK sends a
RateLimitEvent with status 'rejected' and the exact `resets_at`. Before this, coxd
marked the task needs_human/worker-error and it sat until a human resumed it —
S1a lost 4h20m (2026-10-27) although coxd already knew the reset time.

Now the task is parked at `waiting_quota` with `resume_at` = reset + a small buffer.
The runner starts nothing else while the factory is quota-blocked, and when the time
comes the task is re-queued to continue the SAME SDK session (or retried fresh if it
had none yet) through the existing auto-resume path. Amends D10 ("rate limit →
needs-human") — see docs/DECISIONS.md D28.
"""
from __future__ import annotations

import json
import math
import os
import random
import re
import tempfile
import threading
import time
from pathlib import Path

import store

# resets_at + buffer (+ jitter) so we don't probe the instant the window flips.
RESUME_BUFFER_S = 90
# If the limit hit but no reset time came with it, try again after this long.
FALLBACK_WAIT_S = 30 * 60
QUOTA_RESUME = "auto-resume-after-usage-limit"
# COXD_NOTIFY_QUOTA=once|off (default: once) — dedupe usage-limit alerts per reset window.
NOTIFY_QUOTA_ENV = "COXD_NOTIFY_QUOTA"
# Bucket reset_at to 5-minute windows so tasks hitting the fallback wait
# (time.time() + FALLBACK_WAIT_S, which differs slightly per call) coalesce
# into the same notification window as exact resets_at epochs.
_WINDOW_BUCKET_S = 300
_WINDOW_PRUNE_S = 24 * 3600
# In-memory only: a restart may re-send once for an active window, which is acceptable.
_notified_windows: set[int] = set()


def _notify_mode() -> str:
    """Read COXD_NOTIFY_QUOTA at call time: 'off' silences, anything else is 'once'."""
    mode = os.environ.get(NOTIFY_QUOTA_ENV, "once").strip().lower()
    return "off" if mode == "off" else "once"


def _window_key(reset_at: float) -> int:
    return round(reset_at / _WINDOW_BUCKET_S)


class QuotaWait(Exception):
    """Raised by the loop when a stage was cut off by the usage limit."""

    def __init__(self, reset_at: float, stage: str):
        super().__init__(f"usage limit during {stage}; resets at {reset_at:.0f}")
        self.reset_at = reset_at
        self.stage = stage


def rejected_reset_at(info) -> float | None:
    """The reset epoch from a RateLimitInfo whose status is 'rejected', else None."""
    if info is None or getattr(info, "status", None) != "rejected":
        return None
    ts = getattr(info, "resets_at", None)
    return float(ts) if ts else time.time() + FALLBACK_WAIT_S


def reset_from_result(result) -> float | None:
    """Fallback detection from the final ResultMessage: a 429, or the CLI's
    'usage limit reached|<epoch>' text."""
    if result is None:
        return None
    if getattr(result, "api_error_status", None) == 429:
        return time.time() + FALLBACK_WAIT_S
    # Only an ERROR result can be the CLI's limit message. A normal end-of-run summary
    # may well say "usage limit": the board-timing task (#22) described its own
    # "usage limit" badge, was parked as quota-blocked, and looped every 30 min while
    # holding the whole queue (2026-10-31).
    if not getattr(result, "is_error", False):
        return None
    text = str(getattr(result, "result", "") or "")
    m = re.search(r"usage limit reached\|(\d{10})\b", text, re.IGNORECASE)
    if m:
        return float(m.group(1))
    if "usage limit" in text.lower():
        return time.time() + FALLBACK_WAIT_S
    return None


def park(task_id: str, reset_at: float, stage: str) -> float:
    """Move a task to waiting_quota; returns the resume time."""
    resume_at = reset_at + RESUME_BUFFER_S + random.uniform(0, 60)  # noqa: S311
    store.set_resume_at(task_id, resume_at)
    store.set_state(task_id, "waiting_quota", f"usage limit ({stage})")
    store.append_event(task_id, "waiting-quota", {"stage": stage, "reset_at": reset_at,
                                                  "resume_at": resume_at})
    if _notify_mode() == "off":
        return resume_at
    key = _window_key(reset_at)
    cutoff = _window_key(min(time.time(), reset_at) - _WINDOW_PRUNE_S)
    _notified_windows.difference_update({k for k in _notified_windows if k < cutoff})
    if key in _notified_windows:
        return resume_at
    _notified_windows.add(key)
    waiting = store.waiting_quota_tasks()
    count = len(waiting) or 1
    latest = max((t["resume_at"] for t in waiting if t.get("resume_at") is not None),
                 default=resume_at)
    when = time.strftime("%H:%M", time.localtime(latest))
    noun = "task" if count == 1 else "tasks"
    import notify
    notify.notify_async(
        "coxd · paused for usage limit",
        f"{count} {noun} parked — resume ~{when}, no action needed",
        priority="low", kind="usage-limit")
    return resume_at


def blocked_until(now: float | None = None) -> float | None:
    """Latest future resume_at among waiting tasks: while set, start nothing new
    (any new task would hit the same exhausted window)."""
    now = now or time.time()
    future = [t["resume_at"] for t in store.waiting_quota_tasks()
              if t.get("resume_at") and t["resume_at"] > now]
    return max(future) if future else None


def release_due(auto_retry_reason: str, now: float | None = None) -> list[str]:
    """Re-queue every waiting task whose time has come. With a session it continues
    that session (QUOTA_RESUME); without one it is a clean fresh retry."""
    now = now or time.time()
    released = []
    for t in store.waiting_quota_tasks():
        if t.get("resume_at") and t["resume_at"] > now:
            continue
        reason = QUOTA_RESUME if t.get("session_id") else auto_retry_reason
        store.set_resume_at(t["id"], None)
        store.set_state(t["id"], "queued", reason)
        store.append_event(t["id"], "info", {"note": "usage window reset — resuming"})
        released.append(t["id"])
    return released


def release_now(task_id: str | None = None, now: float | None = None) -> list[str]:
    """Board "Try now": make parked tasks due immediately (all of them, or just
    `task_id`). Only resume_at moves — the next supervisor pass requeues them through
    the normal release_due path, and a still-exhausted limit simply re-parks them with
    the fresh reset time (no needs_human). Returns the ids marked due."""
    now = time.time() if now is None else now
    marked = []
    for t in store.waiting_quota_tasks():
        if task_id is not None and t["id"] != task_id:
            continue
        store.set_resume_at(t["id"], now)
        store.append_event(
            t["id"], "info", {"note": "usage-limit wait released early from the board"})
        marked.append(t["id"])
    return marked


# --- Usage limit window snapshots ($COXD_HOME/usage-limits.json) -----------------
# Stored as {"claude": {"five_hour": ..., "seven_day": ...},
#            "agy": {"five_hour": ..., "weekly": ...}}
# so concurrent Claude lanes and /api/agy-limits posts never clobber each other.
_LIMITS_LOCK = threading.Lock()
_CLAUDE_WINDOWS = ("five_hour", "seven_day")
_AGY_WINDOWS = ("five_hour", "weekly")
_UTIL_SLACK = 1.05


def _limits_path() -> Path:
    return Path(os.environ.get("COXD_HOME", str(Path.home() / ".coxswain"))) / "usage-limits.json"


def _finite_num(v: object) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _read_limits_file(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _write_limits_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=".usage-limits-",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_name = fh.name
            json.dump(data, fh)
        os.replace(tmp_name, path)
    except Exception:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def note_windows(info: object, now: float | None = None) -> None:
    """Record valid Claude unifiedWindows from a RateLimitInfo. Never raises."""
    try:
        raw = getattr(info, "raw", None)
        if not isinstance(raw, dict):
            return None
        windows = raw.get("unifiedWindows")
        if not isinstance(windows, dict):
            return None
        now_ts = time.time() if now is None else float(now)
        updates: dict[str, dict] = {}
        for key in _CLAUDE_WINDOWS:
            w = windows.get(key)
            if not isinstance(w, dict):
                continue
            util = _finite_num(w.get("utilization"))
            resets_at = _finite_num(w.get("resetsAt"))
            if util is None or not (0.0 <= util <= _UTIL_SLACK):
                continue
            if resets_at is None or resets_at <= 0:
                continue
            updates[key] = {
                "used": round(min(util, 1.0) * 100.0, 6),
                "resets_at": resets_at,
                "seen": now_ts,
            }
        if not updates:
            return None
        path = _limits_path()
        with _LIMITS_LOCK:
            doc = _read_limits_file(path)
            if not isinstance(doc, dict):
                doc = {}
            claude = doc.get("claude")
            claude = dict(claude) if isinstance(claude, dict) else {}
            claude.update(updates)
            doc["claude"] = claude
            _write_limits_atomic(path, doc)
    except Exception:
        return None
    return None


def note_agy_limits(cleaned: dict, now: float | None = None) -> None:
    """Record validated agy remaining-percent limits under the 'agy' top-level key."""
    now_ts = time.time() if now is None else float(now)
    agy_out: dict[str, dict] = {}
    for key in _AGY_WINDOWS:
        w = cleaned[key]
        ra = w["resets_at"]
        agy_out[key] = {
            "used": round(100.0 - float(w["left_pct"]), 6),
            "resets_at": float(ra) if ra is not None else None,
            "seen": now_ts,
        }
    path = _limits_path()
    with _LIMITS_LOCK:
        doc = _read_limits_file(path)
        if not isinstance(doc, dict):
            doc = {}
        doc["agy"] = agy_out
        _write_limits_atomic(path, doc)


def _parse_window(w: object, now_ts: float, *, allow_null_reset: bool) -> dict | None:
    if not isinstance(w, dict):
        return None
    used = _finite_num(w.get("used"))
    if used is None or not (0.0 <= used <= 100.0):
        return None
    seen = _finite_num(w.get("seen"))
    if seen is None or seen < 0:
        return None
    raw_ra = w.get("resets_at")
    if raw_ra is None:
        if not allow_null_reset:
            return None
        ra = None
    else:
        ra = _finite_num(raw_ra)
        if ra is None or ra <= 0:
            return None
    used_pct = None if (ra is not None and ra <= now_ts) else used
    return {"used_pct": used_pct, "resets_at": ra, "seen": seen}


def usage_limits(now: float | None = None) -> dict | None:
    """Read usage-limits.json and return normalized claude/agy windows, or None if missing/bad."""
    doc = _read_limits_file(_limits_path())
    if doc is None:
        return None
    now_ts = time.time() if now is None else float(now)
    claude_out: dict[str, dict] = {}
    raw_claude = doc.get("claude")
    if isinstance(raw_claude, dict):
        for key in _CLAUDE_WINDOWS:
            parsed = _parse_window(raw_claude.get(key), now_ts, allow_null_reset=False)
            if parsed is not None:
                claude_out[key] = parsed
    agy_out: dict[str, dict] = {}
    raw_agy = doc.get("agy")
    if isinstance(raw_agy, dict):
        for key in _AGY_WINDOWS:
            parsed = _parse_window(raw_agy.get(key), now_ts, allow_null_reset=True)
            if parsed is not None:
                agy_out[key] = parsed
    return {"claude": claude_out, "agy": agy_out}
