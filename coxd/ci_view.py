"""Read-only GitHub Actions CI status view (runners, running jobs, queue) for the board.

Fetches per-repo runner and workflow-run status via `gh api` (reusing coxd's existing
GitHub auth) behind a 30-second single-flight cache. The one write is `cancel_run`: the normal
GitHub cancel of a single run that is still waiting (never force-cancel, rerun or delete).
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import ci_parity
import ci_quarantine
import ci_triage
import registry
import repos
import store

_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+(\d{3})\b")
_PR_URL_RE = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
_DEPENDABOT_RUN_RE = re.compile(
    r"^(pip|npm|pnpm|yarn|uv|poetry|bundler|cargo|composer|docker|gomod|gradle|maven|nuget|"
    r"github-actions|pub|swift|terraform|mix|elm|devcontainers|bun|gitsubmodule|conda|helm)"
    r" in (\S+) for (.+)$"
)
_STUCK_IDLE_S = 1800
_STUCK_MAX_S = 7200
_DEPENDABOT_NOTE_S = 2700
_DEPENDABOT_PATH = "dynamic/dependabot/dependabot-updates"
_WAIT_AMBER_S = 3600
_WAIT_RED_S = 21600
_TTL_S = 30.0
_LOCK = threading.Lock()
_FETCH_LOCK = threading.Lock()
_CACHE: dict[str, object] = {}
_LOG = logging.getLogger("coxd.ci")
_RUN_ID_RE = re.compile(r"^[1-9][0-9]{0,18}$")
_CANCELLABLE = frozenset({"queued", "waiting", "pending"})
_MSG_NOT_WAITING = "This run is no longer waiting."
_MSG_DENIED = "GitHub did not allow this."
_MSG_NOT_FOUND = "GitHub could not find this run."
_MSG_UNREACHABLE = "Could not reach GitHub. Try again."
_MSG_FAILED = "GitHub could not cancel this run."


def _gh_api(path: str, params: dict[str, object] | None = None) -> tuple[int, object]:
    """Call `gh api` with GET and optional query fields; returns (http_status, parsed_json)."""
    cmd = ["gh", "api", path, "-X", "GET"]
    if params:
        for key, val in params.items():
            cmd.extend(["-f", f"{key}={val}"])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (subprocess.TimeoutExpired, OSError):
        return 0, None

    if proc.returncode == 0:
        try:
            return 200, json.loads(proc.stdout)
        except ValueError:
            return 0, None

    match = _HTTP_STATUS_RE.search(proc.stderr or "") or _HTTP_STATUS_RE.search(proc.stdout or "")
    status = int(match.group(1)) if match else 0
    parsed: object = None
    if proc.stdout:
        try:
            parsed = json.loads(proc.stdout)
        except ValueError:
            parsed = None
    return status, parsed


def _gh_post(path: str) -> int:
    """POST via `gh api` (no shell, no body); returns only the HTTP status, 0 if unreachable.

    Never returns gh's output: it can carry request detail that must not reach the page.
    """
    try:
        proc = subprocess.run(
            ["gh", "api", path, "-X", "POST"], capture_output=True, text=True, timeout=20
        )
    except (subprocess.TimeoutExpired, OSError):
        return 0
    if proc.returncode == 0:
        return 200
    match = _HTTP_STATUS_RE.search(proc.stderr or "") or _HTTP_STATUS_RE.search(proc.stdout or "")
    return int(match.group(1)) if match else 0


def registered_slugs() -> set[str]:
    """GitHub slugs of the repos coxd has registered (the only ones the board may act on)."""
    try:
        entries = repos.list_repos()
    except Exception:  # noqa: BLE001
        return set()
    out: set[str] = set()
    for entry in entries:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not path:
            continue
        try:
            slug = ci_triage.repo_slug(path)
        except Exception:  # noqa: BLE001
            continue
        if slug:
            out.add(slug)
    return out


def _valid_run_id(run_id: object) -> int | None:
    if isinstance(run_id, bool):
        return None
    if isinstance(run_id, int):
        text = str(run_id)
    elif isinstance(run_id, str):
        text = run_id
    else:
        return None
    return int(text) if _RUN_ID_RE.fullmatch(text) else None


def _gh_failure(status: int) -> tuple[int, dict]:
    if status in (401, 403):
        return 502, {"error": _MSG_DENIED}
    if status == 404:
        return 404, {"error": _MSG_NOT_FOUND}
    if status == 0:
        return 504, {"error": _MSG_UNREACHABLE}
    return 502, {"error": _MSG_FAILED}


def cancel_run(slug: object, run_id: object) -> tuple[int, dict]:
    """Cancel ONE queued GitHub run (normal cancel). Returns (http_code, body)."""
    rid = _valid_run_id(run_id)
    if rid is None:
        return 400, {"error": "Invalid run id."}
    if not isinstance(slug, str) or slug not in registered_slugs():
        return 400, {"error": "Unknown repo."}
    status, data = _gh_api(f"repos/{slug}/actions/runs/{rid}")
    if status != 200:
        return _gh_failure(status)
    state = data.get("status") if isinstance(data, dict) else None
    if state not in _CANCELLABLE:
        return 409, {"error": _MSG_NOT_WAITING}
    cstatus = _gh_post(f"repos/{slug}/actions/runs/{rid}/cancel")
    if cstatus == 409:
        return 409, {"error": _MSG_NOT_WAITING}
    if not 200 <= cstatus < 300:
        return _gh_failure(cstatus)
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    _LOG.info("ci-cancel-run repo=%s run=%d ts=%s", slug, rid, stamp)
    reset_cache()
    return 200, {"ok": True, "message": "Run cancelled."}


def _run_prs(run: dict) -> list[int]:
    if isinstance(run.get("prs"), list):
        return [
            int(num)
            for num in run["prs"]
            if isinstance(num, int) and not isinstance(num, bool)
        ]
    raw = run.get("pull_requests")
    if not isinstance(raw, list):
        return []
    out: list[int] = []
    for pr in raw:
        if isinstance(pr, dict):
            num = pr.get("number")
            if isinstance(num, int) and not isinstance(num, bool):
                out.append(num)
    return out


def _extract_runs(data: dict) -> list[dict]:
    raw_runs = data.get("workflow_runs")
    if not isinstance(raw_runs, list):
        return []
    out: list[dict] = []
    for run in raw_runs:
        if not isinstance(run, dict):
            continue
        path = str(run.get("path") or "")
        event = run.get("event")
        is_dependabot = path == _DEPENDABOT_PATH and event in (None, "", "dynamic")
        out.append({
            "id": run.get("id"),
            "name": str(run.get("name") or ""),
            "head_branch": str(run.get("head_branch") or ""),
            "prs": _run_prs(run),
            "created_at": run.get("created_at"),
            "html_url": str(run.get("html_url") or ""),
            "path": path,
            "dependabot": is_dependabot,
        })
    return out


def _parse_iso(val: object) -> float | None:
    if not isinstance(val, str) or not val:
        return None
    try:
        dt = datetime.fromisoformat(val)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def fetch_repo(slug: str) -> dict:
    """Fetch runners, in-progress runs, queued runs, and jobs for in-progress runs only."""
    r_status, r_data = _gh_api(f"repos/{slug}/actions/runners")
    if r_status in (403, 404):
        runners: list[dict] | None = None
        runners_visible = False
    elif r_status == 200 and isinstance(r_data, dict):
        raw_runners = r_data.get("runners")
        runners = [
            {
                "name": str(item.get("name") or ""),
                "status": str(item.get("status") or ""),
                "busy": bool(item.get("busy")),
            }
            for item in (raw_runners if isinstance(raw_runners, list) else [])
            if isinstance(item, dict)
        ]
        runners_visible = True
    else:
        runners = None
        runners_visible = False

    runs_errors: list[str] = []

    ip_status, ip_data = _gh_api(
        f"repos/{slug}/actions/runs", {"status": "in_progress", "per_page": 50}
    )
    if ip_status == 200 and isinstance(ip_data, dict):
        in_progress = _extract_runs(ip_data)
    else:
        in_progress = []
        runs_errors.append(
            f"in_progress runs failed (HTTP {ip_status})"
            if ip_status
            else "in_progress runs failed"
        )

    q_status, q_data = _gh_api(
        f"repos/{slug}/actions/runs", {"status": "queued", "per_page": 50}
    )
    if q_status == 200 and isinstance(q_data, dict):
        queued = _extract_runs(q_data)
    else:
        queued = []
        runs_errors.append(
            f"queued runs failed (HTTP {q_status})" if q_status else "queued runs failed"
        )

    jobs_by_run: dict[object, list[dict]] = {}
    for run in in_progress:
        rid = run.get("id")
        if rid is None:
            continue
        j_status, j_data = _gh_api(f"repos/{slug}/actions/runs/{rid}/jobs")
        if j_status == 200 and isinstance(j_data, dict):
            raw_jobs = j_data.get("jobs")
            jobs_by_run[rid] = [
                {
                    "name": str(job.get("name") or ""),
                    "status": str(job.get("status") or ""),
                    "started_at": job.get("started_at"),
                    "runner_name": job.get("runner_name"),
                    "html_url": str(job.get("html_url") or ""),
                }
                for job in (raw_jobs if isinstance(raw_jobs, list) else [])
                if isinstance(job, dict)
            ]

    return {
        "slug": slug,
        "runners": runners,
        "runners_visible": runners_visible,
        "in_progress": in_progress,
        "queued": queued,
        "jobs_by_run": jobs_by_run,
        "runs_error": "; ".join(runs_errors) if runs_errors else None,
    }


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    head = text[: limit - 1].rstrip()
    return (head or text[: limit - 1]) + "…"


def shorten_run_name(name: str, limit: int = 60) -> str:
    """Collapse repeated Dependabot package names and truncate long run names to limit."""
    match = _DEPENDABOT_RUN_RE.match(name)
    if not match:
        return _truncate(name, limit)

    eco, loc, pkgs_raw = match.group(1), match.group(2), match.group(3)
    pkgs = list(dict.fromkeys(p.strip() for p in pkgs_raw.split(", ") if p.strip()))
    if not pkgs:
        return _truncate(name, limit)

    prefix = "deps: "
    suffix = f" ({eco}, {loc})"
    full = f"{prefix}{', '.join(pkgs)}{suffix}"
    if len(full) <= limit:
        return full

    avail = limit - len(prefix) - len(suffix)
    if avail >= 1:
        kept: list[str] = []
        for pkg in pkgs:
            cand = ", ".join([*kept, pkg])
            if len(cand) + 3 <= avail:
                kept.append(pkg)
            else:
                break
        if kept:
            return f"{prefix}{', '.join(kept)}, …{suffix}"
        first = pkgs[0]
        return f"{prefix}{first[: max(0, avail - 1)]}…{suffix}"
    return _truncate(full, limit)


def _fmt_wait(seconds: int) -> str:
    s = max(0, int(seconds))
    hours = s // 3600
    minutes = (s % 3600) // 60
    if hours and minutes:
        return f"{hours} h {minutes} min"
    if hours:
        return f"{hours} h"
    if minutes:
        return f"{minutes} min"
    return f"{s} s"


def _fmt_wait_compact(seconds: int) -> str:
    s = max(0, int(seconds))
    hours = s // 3600
    minutes = (s % 3600) // 60
    if hours:
        return f"{hours}h{minutes}m"
    return f"{minutes}m"


def _dependabot_note(queue_rows: list[dict]) -> str | None:
    """Return a note when the oldest queued Dependabot update has waited over 45 min."""
    dep_waits = [int(q.get("waited_s") or 0) for q in queue_rows if q.get("dependabot")]
    if not dep_waits:
        return None
    oldest_s = max(dep_waits)
    if oldest_s <= _DEPENDABOT_NOTE_S:
        return None
    return (
        f"A Dependabot update has waited {_fmt_wait_compact(oldest_s)} and never started. "
        'Check "Dependabot on self-hosted runners" in the repo\'s GitHub settings.'
    )


def _wait_level(waited_s: int) -> str:
    if waited_s > _WAIT_RED_S:
        return "red"
    if waited_s > _WAIT_AMBER_S:
        return "amber"
    return ""


def compute_verdict(
    summary: dict,
    queue: list[dict],
    runners_visible: bool,
    hosted: bool,
    runs_error: str | None,
) -> dict:
    """Return {state: 'stuck'|'busy'|'ok', reason: str} for one repo's CI status."""
    idle = int(summary.get("idle") or 0)
    jobs_running = int(summary.get("jobs_running") or 0)
    real_queue = [q for q in queue if not q.get("dependabot")]
    n_dependabot = len(queue) - len(real_queue)
    jobs_waiting = max(int(summary.get("jobs_waiting") or 0) - n_dependabot, len(real_queue))
    oldest_s = max((int(q.get("waited_s") or 0) for q in real_queue), default=0)

    has_idle = bool(runners_visible and not hosted and idle > 0)
    stuck_idle = has_idle and oldest_s > _STUCK_IDLE_S
    stuck_long = oldest_s > _STUCK_MAX_S

    if stuck_idle:
        state = "stuck"
        base = (
            f"Queued {_fmt_wait(oldest_s)} with an idle runner — check runs-on labels "
            "or Dependabot runner permissions"
        )
    elif stuck_long:
        state = "stuck"
        base = f"Oldest queued run has waited {_fmt_wait(oldest_s)} without starting"
    elif jobs_running > 0 or jobs_waiting > 0:
        state = "busy"
        if jobs_running > 0 and jobs_waiting > 0:
            base = f"{jobs_running} running and {jobs_waiting} waiting"
        elif jobs_running > 0:
            base = f"{jobs_running} running, queue empty"
        else:
            base = f"{jobs_waiting} waiting in queue"
    else:
        state = "ok"
        base = "No runs running or waiting"

    if runs_error:
        if state == "ok":
            reason = "Could not fetch all CI runs; status is incomplete."
        else:
            reason = f"{base} (status is incomplete)."
    else:
        reason = f"{base}."
    return {"state": state, "reason": reason}


def shape_repo(
    slug: str,
    runners: list[dict] | None,
    in_progress: list[dict],
    queued: list[dict],
    jobs_by_run: dict,
    now: float,
    *,
    runs_error: str | None = None,
) -> dict:
    """Purely shape one repo's CI data for the board."""
    runners_visible = runners is not None
    hosted = runners_visible and len(runners) == 0

    job_by_runner: dict[str, tuple[dict, dict]] = {}
    for run in in_progress:
        rid = run.get("id")
        jobs = jobs_by_run.get(rid)
        if jobs is None and rid is not None:
            jobs = jobs_by_run.get(str(rid))
        for job in jobs or ():
            if not isinstance(job, dict):
                continue
            if job.get("status") != "in_progress":
                continue
            rname = job.get("runner_name")
            if isinstance(rname, str) and rname and rname not in job_by_runner:
                job_by_runner[rname] = (job, run)

    runner_rows: list[dict] = []
    for runner in runners or ():
        name = str(runner.get("name") or "")
        status = str(runner.get("status") or "")
        busy = bool(runner.get("busy"))
        matched = job_by_runner.get(name) if busy else None
        if matched is not None:
            job, run = matched
            prs = _run_prs(run)
            started_ts = _parse_iso(job.get("started_at"))
            minutes = max(0, int((now - started_ts) // 60)) if started_ts is not None else None
            url = str(job.get("html_url") or run.get("html_url") or "") or None
            runner_rows.append({
                "name": name,
                "status": status,
                "busy": busy,
                "job": str(job.get("name") or "") or None,
                "run_name": str(run.get("name") or "") or None,
                "pr": prs[0] if prs else None,
                "url": url,
                "minutes": minutes,
            })
        else:
            runner_rows.append({
                "name": name,
                "status": status,
                "busy": busy,
                "job": None,
                "run_name": None,
                "pr": None,
                "url": None,
                "minutes": None,
            })

    running_rows: list[dict] = []
    for run in in_progress:
        created_ts = _parse_iso(run.get("created_at"))
        elapsed_s = max(0, int(now - created_ts)) if created_ts is not None else 0
        run_name = str(run.get("name") or "")
        running_rows.append({
            "name": run_name,
            "short_name": shorten_run_name(run_name),
            "branch": str(run.get("head_branch") or ""),
            "prs": _run_prs(run),
            "url": str(run.get("html_url") or ""),
            "elapsed_s": elapsed_s,
            "task_id": None,
            "dependabot": bool(run.get("dependabot")),
        })

    queue_rows: list[dict] = []
    for run in queued:
        created_ts = _parse_iso(run.get("created_at"))
        waited_s = max(0, int(now - created_ts)) if created_ts is not None else 0
        run_name = str(run.get("name") or "")
        queue_rows.append({
            "name": run_name,
            "short_name": shorten_run_name(run_name),
            "branch": str(run.get("head_branch") or ""),
            "prs": _run_prs(run),
            "url": str(run.get("html_url") or ""),
            "id": run.get("id") if isinstance(run.get("id"), int) else None,
            "waited_s": waited_s,
            "wait_level": _wait_level(waited_s),
            "task_id": None,
            "dependabot": bool(run.get("dependabot")),
        })
    queue_rows.sort(key=lambda r: r["waited_s"], reverse=True)

    runner_list = runners or []
    offline = sum(1 for r in runner_list if r.get("status") == "offline")
    busy_count = sum(
        1 for r in runner_list if r.get("status") == "online" and bool(r.get("busy"))
    )
    idle = sum(
        1 for r in runner_list if r.get("status") == "online" and not bool(r.get("busy"))
    )
    summary = {
        "idle": idle,
        "busy": busy_count,
        "offline": offline,
        "jobs_running": len(in_progress),
        "jobs_waiting": len(queued),
    }

    return {
        "slug": slug,
        "runners_visible": runners_visible,
        "hosted": hosted,
        "runners": runner_rows,
        "running": running_rows,
        "queue": queue_rows,
        "summary": summary,
        "verdict": compute_verdict(summary, queue_rows, runners_visible, hosted, runs_error),
        "runs_error": runs_error,
        "ci_note": None,
        "dependabot_note": _dependabot_note(queue_rows),
        "quarantine_expired": [],
    }


def reset_cache() -> None:
    """Clear the cached CI payload (for tests)."""
    with _LOCK:
        _CACHE.clear()


def _task_pr_map() -> dict[tuple[str, int], str]:
    task_map: dict[tuple[str, int], str] = {}
    try:
        tasks = store.list_tasks()
    except Exception:  # noqa: BLE001
        return task_map
    for task in tasks or ():
        if not isinstance(task, dict):
            continue
        tid = task.get("id")
        pr_url = task.get("pr_url")
        if not tid or not isinstance(pr_url, str):
            continue
        match = _PR_URL_RE.search(pr_url)
        if match:
            task_map.setdefault((match.group(1), int(match.group(2))), str(tid))
    return task_map


def _match_task_id(
    task_map: dict[tuple[str, int], str],
    slug: str,
    prs: list[int] | tuple[int, ...],
) -> str | None:
    for pr in prs:
        tid = task_map.get((slug, pr))
        if tid is not None:
            return tid
    return None


def _repo_ci_note(name: str | None, path: str) -> str | None:
    if not name:
        return None
    try:
        parity = ci_parity.cached(name, path, registry.load(name))
    except Exception:  # noqa: BLE001
        return None
    ci_only = parity.get("ci_only") if isinstance(parity, dict) else None
    if not ci_only:
        return None
    return "CI steps the local gate can't run: " + ", ".join(str(step) for step in ci_only)


def _refresh(ts: float) -> dict:
    try:
        repo_entries = repos.list_repos()
    except Exception:  # noqa: BLE001
        repo_entries = []

    task_map = _task_pr_map()
    seen: set[str] = set()
    shaped_repos: list[dict] = []
    for entry in repo_entries:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not path:
            continue
        name = (entry.get("name") if isinstance(entry, dict) else None) or Path(path).name
        try:
            slug = ci_triage.repo_slug(path)
        except Exception:  # noqa: BLE001
            continue
        if not slug or slug in seen:
            continue
        seen.add(slug)
        ci_note = _repo_ci_note(name, path)
        try:  # expired quarantine entries are flagged, never silently kept
            q_expired = ci_quarantine.sweep_expired(slug)
        except Exception:  # noqa: BLE001 - a gh failure must not break the board
            q_expired = []
        try:
            fetched = fetch_repo(slug)
            shaped = shape_repo(
                slug,
                fetched["runners"],
                fetched["in_progress"],
                fetched["queued"],
                fetched["jobs_by_run"],
                ts,
                runs_error=fetched["runs_error"],
            )
            shaped["ci_note"] = ci_note
            shaped["name"] = name
            shaped["quarantine_expired"] = q_expired
            for row in shaped["running"]:
                row["task_id"] = _match_task_id(task_map, slug, row.get("prs") or ())
            for row in shaped["queue"]:
                row["task_id"] = _match_task_id(task_map, slug, row.get("prs") or ())
        except Exception as exc:  # noqa: BLE001
            err = str(exc) or type(exc).__name__
            summary = {
                "idle": 0,
                "busy": 0,
                "offline": 0,
                "jobs_running": 0,
                "jobs_waiting": 0,
            }
            shaped = {
                "slug": slug,
                "runners_visible": False,
                "hosted": False,
                "runners": [],
                "running": [],
                "queue": [],
                "summary": summary,
                "verdict": compute_verdict(summary, [], False, False, err),
                "runs_error": err,
                "ci_note": ci_note,
                "dependabot_note": None,
                "name": name,
                "quarantine_expired": q_expired,
            }
        shaped_repos.append(shaped)
    hosted_repos = [r["slug"] for r in shaped_repos if r.get("hosted")]
    return {"generated_at": ts, "repos": shaped_repos, "hosted_repos": hosted_repos}


_MINUTES_OLD_S = 36 * 3600


def heavy_tests(now: Callable[[], float] = time.time) -> dict | None:
    """Where the heavy tests run and the free Actions minutes left this month.

    An outside job writes COXD_HOME/ci-minutes.json: {"where", "minutes_left", "limit",
    "checked"}. None when there is no file or it does not have that shape (no card)."""
    try:
        d = json.loads((registry.home() / "ci-minutes.json").read_text(encoding="utf-8"))
        left, limit = d["minutes_left"], d["limit"]
        checked = datetime.fromisoformat(d["checked"]).timestamp()
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if d.get("where") not in ("GitHub", "NAS", "Split"):
        return None
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in (left, limit)):
        return None
    return {"where": d["where"], "left": left, "limit": limit, "checked_ts": checked,
            "old": float(now()) - checked > _MINUTES_OLD_S}


def get_ci(now: Callable[[], float] = time.time) -> dict:
    """Return cached CI status across registered repos, refreshing with single-flight."""
    ts = float(now())
    with _LOCK:
        cached_ts = _CACHE.get("ts")
        cached_payload = _CACHE.get("payload")
        if (
            isinstance(cached_ts, (int, float))
            and isinstance(cached_payload, dict)
            and ts - cached_ts < _TTL_S
        ):
            return cached_payload

    if not _FETCH_LOCK.acquire(blocking=False):
        with _LOCK:
            cached_payload = _CACHE.get("payload")
            if isinstance(cached_payload, dict):
                return cached_payload
        return {"repos": [], "loading": True}

    try:
        ts = float(now())
        with _LOCK:
            cached_ts = _CACHE.get("ts")
            cached_payload = _CACHE.get("payload")
            if (
                isinstance(cached_ts, (int, float))
                and isinstance(cached_payload, dict)
                and ts - cached_ts < _TTL_S
            ):
                return cached_payload

        payload = _refresh(ts)
        with _LOCK:
            _CACHE["ts"] = ts
            _CACHE["payload"] = payload
        return payload
    finally:
        _FETCH_LOCK.release()
