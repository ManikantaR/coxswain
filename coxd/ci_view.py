"""Read-only GitHub Actions CI status view (runners, running jobs, queue) for the board.

Fetches per-repo runner and workflow-run status via `gh api` (reusing coxd's existing
GitHub auth) behind a 30-second single-flight cache. No write or mutation routes.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

import ci_triage
import repos

_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+(\d{3})\b")
_TTL_S = 30.0
_LOCK = threading.Lock()
_FETCH_LOCK = threading.Lock()
_CACHE: dict[str, object] = {}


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
        out.append({
            "id": run.get("id"),
            "name": str(run.get("name") or ""),
            "head_branch": str(run.get("head_branch") or ""),
            "prs": _run_prs(run),
            "created_at": run.get("created_at"),
            "html_url": str(run.get("html_url") or ""),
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
        running_rows.append({
            "name": str(run.get("name") or ""),
            "branch": str(run.get("head_branch") or ""),
            "prs": _run_prs(run),
            "url": str(run.get("html_url") or ""),
            "elapsed_s": elapsed_s,
        })

    queue_rows: list[dict] = []
    for run in queued:
        created_ts = _parse_iso(run.get("created_at"))
        waited_s = max(0, int(now - created_ts)) if created_ts is not None else 0
        queue_rows.append({
            "name": str(run.get("name") or ""),
            "branch": str(run.get("head_branch") or ""),
            "prs": _run_prs(run),
            "url": str(run.get("html_url") or ""),
            "waited_s": waited_s,
        })

    runner_list = runners or []
    offline = sum(1 for r in runner_list if r.get("status") == "offline")
    busy_count = sum(
        1 for r in runner_list if r.get("status") == "online" and bool(r.get("busy"))
    )
    idle = sum(
        1 for r in runner_list if r.get("status") == "online" and not bool(r.get("busy"))
    )

    return {
        "slug": slug,
        "runners_visible": runners_visible,
        "hosted": hosted,
        "runners": runner_rows,
        "running": running_rows,
        "queue": queue_rows,
        "summary": {
            "idle": idle,
            "busy": busy_count,
            "offline": offline,
            "jobs_running": len(in_progress),
            "jobs_waiting": len(queued),
        },
        "runs_error": runs_error,
    }


def reset_cache() -> None:
    """Clear the cached CI payload (for tests)."""
    with _LOCK:
        _CACHE.clear()


def _refresh(ts: float) -> dict:
    try:
        repo_entries = repos.list_repos()
    except Exception:  # noqa: BLE001
        repo_entries = []

    seen: set[str] = set()
    shaped_repos: list[dict] = []
    for entry in repo_entries:
        path = entry.get("path") if isinstance(entry, dict) else None
        if not path:
            continue
        try:
            slug = ci_triage.repo_slug(path)
        except Exception:  # noqa: BLE001
            continue
        if not slug or slug in seen:
            continue
        seen.add(slug)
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
        except Exception as exc:  # noqa: BLE001
            shaped = {
                "slug": slug,
                "runners_visible": False,
                "hosted": False,
                "runners": [],
                "running": [],
                "queue": [],
                "summary": {
                    "idle": 0,
                    "busy": 0,
                    "offline": 0,
                    "jobs_running": 0,
                    "jobs_waiting": 0,
                },
                "runs_error": str(exc) or type(exc).__name__,
            }
        shaped_repos.append(shaped)
    return {"generated_at": ts, "repos": shaped_repos}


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
