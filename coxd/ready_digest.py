"""Debounced, deduplicated ready-to-merge digest notifications for non-agy tasks.

Modelled on `agy_handoff.notify_queue`: `loop._terminal` records each `pr_ready`
task keyed by `(task_id, head_sha)`, and `supervisor._cleanup_loop` periodically
flushes pending entries once the debounce window has elapsed.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path

import agy_handoff
import gate
import intake
import notify
import registry
import store

DEFAULT_DEBOUNCE_S = 900.0
_SENT_CAP = 2000
_TITLE_MAX = 80
_LOCK = threading.Lock()


def _debounce_s() -> float:
    raw = os.environ.get("COXD_READY_DEBOUNCE_S")
    if raw is None or not raw.strip():
        return DEFAULT_DEBOUNCE_S
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_DEBOUNCE_S


def _state_path() -> Path:
    return registry.home() / "ready_digest_state.json"


def _empty_state() -> dict:
    return {"sent": [], "pending": {}, "last_ts": 0.0}


def _load_state() -> dict:
    p = _state_path()
    empty = _empty_state()
    if not p.exists():
        return empty
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not isinstance(raw, dict):
        return empty

    raw_sent = raw.get("sent")
    sent = (
        [x for x in raw_sent if isinstance(x, str)][-_SENT_CAP:]
        if isinstance(raw_sent, list)
        else []
    )

    raw_pending = raw.get("pending")
    pending: dict[str, dict] = {}
    if isinstance(raw_pending, dict):
        for key, entry in raw_pending.items():
            if (
                isinstance(key, str)
                and isinstance(entry, dict)
                and isinstance(entry.get("task"), str)
                and entry["task"]
                and isinstance(entry.get("sha"), str)
                and isinstance(entry.get("ts"), (int, float))
                and not isinstance(entry.get("ts"), bool)
            ):
                pending[key] = {
                    "task": entry["task"],
                    "sha": entry["sha"],
                    "ts": float(entry["ts"]),
                }

    raw_last = raw.get("last_ts")
    last_ts = (
        float(raw_last)
        if isinstance(raw_last, (int, float)) and not isinstance(raw_last, bool)
        else 0.0
    )
    return {"sent": sent, "pending": pending, "last_ts": last_ts}


def _save_state(state: dict) -> None:
    p = _state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=p.parent,
            prefix=f".{p.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(state, fh, indent=2, sort_keys=True)
            fh.flush()
        os.replace(tmp_path, p)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _head_identifier(task_id: str, task: dict) -> str:
    wt = task.get("worktree")
    if wt:
        sha = gate.head_sha(Path(wt))
        if sha:
            return sha
    for ev in reversed(store.events(task_id)):
        data = ev.get("data")
        if isinstance(data, dict):
            head = data.get("head")
            if isinstance(head, str) and head.strip():
                return head.strip()
    pr_url = task.get("pr_url")
    if isinstance(pr_url, str) and pr_url.strip():
        return pr_url.strip()
    return ""


def _item_ref(task: dict) -> str:
    repo = (task.get("repo") or "").strip()
    url = task.get("pr_url") or ""
    m = agy_handoff._PR_URL_NUM_RE.search(url)
    if m:
        num = f"#{m.group(1)}"
        return f"{repo}{num}" if repo else num
    tid = str(task.get("id") or "")
    return f"{repo} {tid}".strip() if repo else tid


def _task_title(task: dict) -> str:
    raw = task.get("title")
    if isinstance(raw, str) and raw.strip():
        text = " ".join(raw.split())
    else:
        src = task.get("intent") or task.get("brief") or ""
        lines = [ln.strip() for ln in str(src).splitlines() if ln.strip()]
        if lines and lines[0].startswith("## Learned rules"):
            lines = [ln for ln in lines[1:] if not ln.startswith("- ")]
        text = lines[0].lstrip("#").strip() if lines else ""
    if len(text) > _TITLE_MAX:
        return text[: _TITLE_MAX - 1].rstrip() + "…"
    return text


def _format_item(task: dict) -> str:
    ref = _item_ref(task)
    title = _task_title(task)
    return f"{ref} {title}".strip() if title else ref


def record(task_id: str, now: float | None = None) -> bool:
    """Record a non-agy `pr_ready` task into the pending digest queue.

    Deduplicates on `(task_id, head_sha)`. Never raises so `_terminal` cannot break.
    """
    try:
        t = store.get_task(task_id)
        if not t or t.get("lane") == intake.LANE_AGY:
            return False
        ts = time.time() if now is None else float(now)
        sha = _head_identifier(task_id, t)
        key = f"{task_id}@{sha}"
        with _LOCK:
            state = _load_state()
            if key in state["sent"] or key in state["pending"]:
                return False
            state["pending"][key] = {"task": task_id, "sha": sha, "ts": ts}
            _save_state(state)
        return True
    except Exception as e:  # noqa: BLE001 - never break _terminal
        print(f"ready_digest: record failed for {task_id}: {type(e).__name__}")
        return False


def flush(now: float | None = None) -> list[str]:
    """Flush pending ready-to-merge tasks once the debounce window has elapsed.

    Returns the list of notification channels fired.
    """
    ts = time.time() if now is None else float(now)
    debounce_s = _debounce_s()

    with _LOCK:
        state = _load_state()
        pending: dict[str, dict] = state["pending"]
        if not pending:
            return []

        valid_entries: list[tuple[str, dict, dict]] = []
        pruned = False
        for key in list(pending):
            entry = pending[key]
            t = store.get_task(entry["task"])
            if (
                not t
                or t.get("state") != "pr_ready"
                or store.is_archived(t)
                or t.get("lane") == intake.LANE_AGY
            ):
                del pending[key]
                pruned = True
            else:
                valid_entries.append((key, entry, t))

        if pruned:
            _save_state(state)

        if not valid_entries:
            return []

        oldest_ts = min(entry["ts"] for _, entry, _ in valid_entries)
        if ts - oldest_ts < debounce_s:
            return []

        sent_keys = [key for key, _, _ in valid_entries]

    # Deduplicate by task id in case two heads for the same task are pending together.
    by_task: dict[str, dict] = {}
    for _, _, t in valid_entries:
        by_task[t["id"]] = t

    rank = {name: i for i, name in enumerate(store.repo_priority())}
    ordered_tasks = sorted(
        by_task.values(),
        key=lambda t: (
            rank.get(t.get("repo") or "", len(rank)),
            t.get("created") is None,
            t.get("created") or 0.0,
            str(t.get("id") or ""),
        ),
    )
    sent_ch: list[str] = []
    try:
        for t in ordered_tasks:  # one line per PR in the next collected message
            r = notify.notify(
                "coxd · ready to merge", _format_item(t), task_id=t["id"],
                kind="ready-to-merge", key=t["id"], renew=True)
            sent_ch.extend(r if isinstance(r, list) else [])
    except Exception as e:  # noqa: BLE001 - keep pending to retry on next pass
        print(f"ready_digest: enqueue failed: {type(e).__name__}")
        return []
    ch: list[str] = sorted(set(sent_ch))

    with _LOCK:
        state = _load_state()
        sent_set = set(state["sent"])
        for key in sent_keys:
            state["pending"].pop(key, None)
            if key not in sent_set:
                state["sent"].append(key)
                sent_set.add(key)
        if len(state["sent"]) > _SENT_CAP:
            state["sent"] = state["sent"][-_SENT_CAP:]
        state["last_ts"] = ts
        _save_state(state)

    return list(ch) if isinstance(ch, list) else []
