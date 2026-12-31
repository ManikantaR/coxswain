"""CI back-pressure: hold new tasks / new PRs for a repo while its CI queue is deep.

Reads the queue the board already collects (`ci_view.get_ci`, i.e. `/api/ci`); it never
calls GitHub itself and never cancels or reruns anyone's CI. A repo enters the hold when
queued runs exceed `enter_queue` or the oldest queued run has waited `enter_wait_min`;
it leaves only once the queue is at or below `release_queue` AND the oldest wait is under
`release_wait_min` (hysteresis; in between the previous state is kept). Tasks already in
CI keep going. One alert per enter and per leave; quiet hours are handled by `notify`
(delivered silently). State is persisted so a restart neither forgets a hold nor re-alerts.
Dependabot update jobs (waiting for GitHub's Dependabot runner setting) are ignored.

Env defaults: COXD_CI_HOLD_QUEUE (6), COXD_CI_HOLD_WAIT_MIN (45), COXD_CI_RELEASE_QUEUE (3),
COXD_CI_RELEASE_WAIT_MIN (15). Per-repo registry override: `ci_backpressure`
({"enter_queue", "enter_wait_min", "release_queue", "release_wait_min"} or {"enabled": false}).
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable

import registry

DEFAULTS = {"enter_queue": 6, "enter_wait_min": 45, "release_queue": 3, "release_wait_min": 15}
_ENV = {
    "enter_queue": "COXD_CI_HOLD_QUEUE",
    "enter_wait_min": "COXD_CI_HOLD_WAIT_MIN",
    "release_queue": "COXD_CI_RELEASE_QUEUE",
    "release_wait_min": "COXD_CI_RELEASE_WAIT_MIN",
}
# A hold whose queue data has not been refreshed for this long fails open (gh outage).
STALE_S = 30 * 60

_LOCK = threading.Lock()
_STATE: dict[str, dict] | None = None
_SLUGS: dict[str, str] = {}


def _num(raw: object) -> float | None:
    if isinstance(raw, bool):
        return None
    try:
        val = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return val if val == val and val not in (float("inf"), float("-inf")) and val >= 0 else None


def _env_config() -> dict[str, float]:
    cfg: dict[str, float] = {}
    for key, var in _ENV.items():
        val = _num(os.environ.get(var)) if os.environ.get(var) else None
        cfg[key] = val if val is not None else DEFAULTS[key]
    return cfg


def config(overrides: object = None) -> dict[str, float]:
    """Env/default thresholds, then validated per-repo overrides (bad values ignored).
    The release thresholds are clamped to the enter thresholds so hysteresis never inverts."""
    cfg = _env_config()
    if isinstance(overrides, dict):
        for key in DEFAULTS:
            val = _num(overrides.get(key))
            if val is not None:
                cfg[key] = val
    cfg["release_queue"] = min(cfg["release_queue"], cfg["enter_queue"])
    cfg["release_wait_min"] = min(cfg["release_wait_min"], cfg["enter_wait_min"])
    return cfg


def evaluate(was_held: bool, queued: int, oldest_wait_s: float, cfg: dict) -> bool:
    """Pure hysteresis decision: the new held state."""
    if queued > cfg["enter_queue"] or oldest_wait_s >= cfg["enter_wait_min"] * 60:
        return True
    if was_held:
        if queued <= cfg["release_queue"] and oldest_wait_s < cfg["release_wait_min"] * 60:
            return False
        return True
    return False


def hold_text(queued: int, oldest_min: int) -> str:
    return f"held: CI queue deep ({queued} queued, oldest {oldest_min} min)"


# --- persisted state -------------------------------------------------------

def _state_path():
    return registry.home() / "ci_hold.json"


def _load() -> dict[str, dict]:
    global _STATE
    if _STATE is None:
        state: dict[str, dict] = {}
        try:
            raw = json.loads(_state_path().read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                state = {k: v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            state = {}
        _STATE = state
    return _STATE


def _save(state: dict[str, dict]) -> None:
    path = _state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def reset() -> None:
    """Forget the in-memory state so it reloads from disk (tests / restart simulation)."""
    global _STATE
    with _LOCK:
        _STATE = None
        _SLUGS.clear()


LONG_HOLD_S = 2 * 3600  # a hold longer than this is worth a line in the next digest


# --- refresh ---------------------------------------------------------------

def _repo_cfg(repo: dict) -> dict | None:
    """Config for one /api/ci repo entry; None when back-pressure is disabled for it."""
    over = None
    name = repo.get("name")
    if name:
        try:
            over = registry.ci_backpressure(name)
        except Exception:  # noqa: BLE001
            over = None
    if isinstance(over, dict) and over.get("enabled") is False:
        return None
    return config(over)


def _observe(repo: dict) -> tuple[int, int] | None:
    """(queued, oldest_wait_s) from a /api/ci repo entry, or None when unknown."""
    if repo.get("runs_error"):
        return None
    queue = repo.get("queue")
    if not isinstance(queue, list):
        return None
    summary = repo.get("summary") if isinstance(repo.get("summary"), dict) else {}
    try:
        entries = [q for q in queue if isinstance(q, dict)]
        real = [q for q in entries if not q.get("dependabot")]
        n_dependabot = len(entries) - len(real)
        queued = max(0, int(summary.get("jobs_waiting") or 0) - n_dependabot, len(real))
        oldest = max((int(q.get("waited_s") or 0) for q in real), default=0)
    except (TypeError, ValueError):
        return None
    return queued, oldest


def refresh(get_ci: Callable[[], dict] | None = None,
            notify_fn: Callable[..., object] | None = None,
            now: Callable[[], float] = time.time) -> list[str]:
    """Re-evaluate every repo from the cached CI payload; alert once per transition.
    Returns the slugs whose hold state changed."""
    if get_ci is None:
        import ci_view
        get_ci = ci_view.get_ci
    if notify_fn is None:
        import notify
        notify_fn = notify.notify_async
    payload = get_ci()
    repos_list = payload.get("repos") if isinstance(payload, dict) else None
    if not isinstance(repos_list, list):
        return []
    ts = float(now())
    alerts: list[tuple[str, dict, bool]] = []
    long_holds: list[tuple[str, dict]] = []
    with _LOCK:
        state = _load()
        for repo in repos_list:
            if not isinstance(repo, dict) or not repo.get("slug"):
                continue
            slug = str(repo["slug"])
            cfg = _repo_cfg(repo)
            prev = state.get(slug) or {}
            was = bool(prev.get("held"))
            if cfg is None:  # disabled for this repo: any hold is released
                obs = (0, 0)
                cfg = config(None)
                nowheld = False
            else:
                obs = _observe(repo)
                if obs is None:  # no visible data: keep the previous state (fail open)
                    continue
                nowheld = evaluate(was, obs[0], obs[1], cfg)
            entry = {"held": nowheld, "queued": obs[0], "oldest_min": obs[1] // 60,
                     "since": (prev.get("since") if was and nowheld else
                               ts if nowheld else None),
                     "seen": ts}
            if nowheld and was and prev.get("long_notified"):
                entry["long_notified"] = True
            elif (nowheld and entry["since"] is not None
                  and ts - float(entry["since"]) > LONG_HOLD_S):
                entry["long_notified"] = True  # once per hold: it needs a person now
                long_holds.append((slug, entry))
            state[slug] = entry
            if nowheld != was:
                alerts.append((slug, entry, nowheld))
        _save(state)
    for slug, entry, entered in alerts:  # state is saved first: at-most-once per transition
        try:
            if entered:
                notify_fn(f"coxd · CI hold on {slug}",
                          f"{hold_text(entry['queued'], entry['oldest_min'])} — "
                          "no new tasks or PRs until it drains",
                          "default", reason="ci-hold", kind="ci-hold")
            else:
                notify_fn(f"coxd · CI hold released on {slug}",
                          f"CI queue drained ({entry['queued']} queued, oldest "
                          f"{entry['oldest_min']} min) — resuming",
                          "default", reason="ci-hold-release", kind="ci-hold-release")
        except Exception:  # noqa: BLE001 - an alert failure must not break the loop
            pass
    for slug, entry in long_holds:  # waits for the next collected message
        try:
            notify_fn(f"coxd · CI hold on {slug}",
                      f"CI on {slug} has been held for over 2 hours "
                      f"({hold_text(entry['queued'], entry['oldest_min'])}) — look at the runners",
                      "default", reason="ci-hold-long", kind="ci-hold-long",
                      key=f"ci-hold:{slug}", renew=True)
        except Exception:  # noqa: BLE001
            pass
    return [s for s, _, _ in alerts]


# --- read side -------------------------------------------------------------

def _entry_held(entry: dict | None, now: float) -> bool:
    if not entry or not entry.get("held"):
        return False
    seen = entry.get("seen")
    return not (isinstance(seen, (int, float)) and now - seen > STALE_S)


def hold_info(slug: str | None, now: Callable[[], float] = time.time) -> dict | None:
    """Board data for a held repo slug, or None."""
    if not slug:
        return None
    with _LOCK:
        entry = _load().get(slug)
        if not _entry_held(entry, float(now())):
            return None
        entry = dict(entry)
    return {"slug": slug, "queued": int(entry.get("queued") or 0),
            "oldest_min": int(entry.get("oldest_min") or 0), "since": entry.get("since"),
            "text": hold_text(int(entry.get("queued") or 0), int(entry.get("oldest_min") or 0))}


def all_holds(now: Callable[[], float] = time.time) -> list[dict]:
    with _LOCK:
        slugs = list(_load())
    return [h for h in (hold_info(s, now) for s in slugs) if h]


# Reason on a task parked at the pre-ship point (state `queued`): the runner resumes it
# straight into the ship tail once the repo's hold lifts (no new work is run).
CI_HOLD_RESUME = "ci-hold-resume"


def slug_for(repo_path: str | None) -> str | None:
    """Memoized path -> slug. Misses (non-GitHub repos) are cached too, so they never
    run git again on every scheduler tick."""
    if not repo_path:
        return None
    key = str(repo_path)
    with _LOCK:
        if key in _SLUGS:
            return _SLUGS[key] or None
    import ci_triage
    slug = ci_triage.repo_slug(key)
    with _LOCK:
        _SLUGS[key] = slug or ""
    return slug


_WAITING: set[str] = set()  # tasks parked before push/PR because their repo is held


def mark_waiting(task_id: str, waiting: bool) -> None:
    with _LOCK:
        (_WAITING.add if waiting else _WAITING.discard)(task_id)


def is_waiting(task_id: str) -> bool:
    """True only while the task is still parked at the hold. The mark is self-healing: a
    stop, archive, retry or any other state change drops it."""
    with _LOCK:
        if task_id not in _WAITING:
            return False
    try:
        import store
        t = store.get_task(task_id)
        parked = bool(t) and t.get("state") == "queued" and t.get("reason") == CI_HOLD_RESUME \
            and not store.is_archived(t)
    except Exception:  # noqa: BLE001
        parked = True
    if not parked:
        mark_waiting(task_id, False)
    return parked


def is_held(repo_path_or_slug: str | None) -> bool:
    """True while the repo's CI queue is deep. Fails open (False) on any error."""
    try:
        if not repo_path_or_slug:
            return False
        target = str(repo_path_or_slug)
        now = time.time()
        with _LOCK:
            state = _load()
            if not any(_entry_held(e, now) for e in state.values()):
                return False  # no hold anywhere: skip the slug lookup entirely
            is_slug = target in state
        slug = target if is_slug else slug_for(target)
        return hold_info(slug) is not None
    except Exception:  # noqa: BLE001
        return False
