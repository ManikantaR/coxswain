"""Unit tests for the read-only CI tab (coxd/ci_view.py and /api/ci in board.py).

No network calls; uses invented runner/repo names and monkeypatched API responses.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from datetime import UTC, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-ci-view-"))
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import ci_parity  # noqa: E402
import ci_triage  # noqa: E402
import ci_view  # noqa: E402
import registry  # noqa: E402
import repos  # noqa: E402
import store  # noqa: E402


@contextmanager
def _patch(obj: object, attr: str, value: object):
    old = getattr(obj, attr)
    setattr(obj, attr, value)
    try:
        yield
    finally:
        setattr(obj, attr, old)


def test_gh_api_status_parsing() -> None:
    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        seen_cmds.append(list(cmd))
        if cmd[2].endswith("/ok"):
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"ok": True}), stderr="")
        if cmd[2].endswith("/denied"):
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="gh: Must have admin rights (HTTP 403)"
            )
        if cmd[2].endswith("/missing"):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="gh: Not Found (HTTP 404)")
        if cmd[2].endswith("/timeout"):
            raise subprocess.TimeoutExpired(cmd, 20)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="connection reset")

    with _patch(ci_view.subprocess, "run", fake_run):
        st, body = ci_view._gh_api(
            "repos/owner-test/repo-test/ok", {"status": "queued", "per_page": 50}
        )
        assert st == 200 and body == {"ok": True}
        assert seen_cmds[0] == [
            "gh",
            "api",
            "repos/owner-test/repo-test/ok",
            "-X",
            "GET",
            "-f",
            "status=queued",
            "-f",
            "per_page=50",
        ]
        assert ci_view._gh_api("repos/owner-test/repo-test/denied") == (403, None)
        assert ci_view._gh_api("repos/owner-test/repo-test/missing") == (404, None)
        assert ci_view._gh_api("repos/owner-test/repo-test/timeout") == (0, None)
        assert ci_view._gh_api("repos/owner-test/repo-test/other") == (0, None)


def test_busy_runner_job_matching() -> None:
    now = datetime(2026, 11, 29, 12, 15, 0, tzinfo=UTC).timestamp()
    runners = [
        {"name": "nas-runner-test-1", "status": "online", "busy": True},
        {"name": "nas-runner-test-2", "status": "online", "busy": False},
        {"name": "nas-runner-test-3", "status": "online", "busy": True},
    ]
    in_progress = [
        {
            "id": 5001,
            "name": "CI",
            "head_branch": "feat-test",
            "prs": [901],
            "created_at": "2026-11-29T12:05:00Z",
            "html_url": "https://github.com/owner-test/repo-test/actions/runs/5001",
        }
    ]
    jobs_by_run = {
        5001: [
            {
                "name": "unit-tests",
                "status": "in_progress",
                "started_at": "2026-11-29T12:08:00Z",
                "runner_name": "nas-runner-test-1",
                "html_url": "https://github.com/owner-test/repo-test/actions/runs/5001/job/11",
            },
            {
                "name": "lint",
                "status": "completed",
                "started_at": "2026-11-29T12:06:00Z",
                "runner_name": "nas-runner-test-2",
                "html_url": "https://github.com/owner-test/repo-test/actions/runs/5001/job/10",
            },
        ]
    }
    shaped = ci_view.shape_repo(
        "owner-test/repo-test", runners, in_progress, [], jobs_by_run, now
    )
    by_name = {r["name"]: r for r in shaped["runners"]}

    r1 = by_name["nas-runner-test-1"]
    assert r1["busy"] is True
    assert r1["job"] == "unit-tests"
    assert r1["run_name"] == "CI"
    assert r1["pr"] == 901
    assert r1["minutes"] == 7
    assert r1["url"] == "https://github.com/owner-test/repo-test/actions/runs/5001/job/11"

    r2 = by_name["nas-runner-test-2"]
    assert r2["busy"] is False
    assert r2["job"] is None
    assert r2["pr"] is None
    assert r2["minutes"] is None

    r3 = by_name["nas-runner-test-3"]
    assert r3["busy"] is True
    assert r3["job"] is None
    assert r3["pr"] is None
    assert r3["minutes"] is None


def test_summary_counts() -> None:
    now = datetime(2026, 11, 29, 12, 15, 0, tzinfo=UTC).timestamp()
    runners = [
        {"name": "nas-runner-test-1", "status": "online", "busy": False},
        {"name": "nas-runner-test-2", "status": "online", "busy": False},
        {"name": "nas-runner-test-3", "status": "online", "busy": True},
        {"name": "nas-runner-test-4", "status": "offline", "busy": False},
        {"name": "nas-runner-test-5", "status": "offline", "busy": False},
    ]
    in_progress = [
        {"id": 1, "name": "CI", "head_branch": "a", "prs": [901], "created_at": None},
        {"id": 2, "name": "CI", "head_branch": "b", "prs": [902], "created_at": None},
    ]
    queued = [
        {"id": 3, "name": "CI", "head_branch": "c", "prs": [903], "created_at": None},
        {"id": 4, "name": "CI", "head_branch": "d", "prs": [904], "created_at": None},
        {"id": 5, "name": "CI", "head_branch": "e", "prs": [], "created_at": None},
    ]
    shaped = ci_view.shape_repo("owner-test/repo-test", runners, in_progress, queued, {}, now)
    assert shaped["summary"] == {
        "idle": 2,
        "busy": 1,
        "offline": 2,
        "jobs_running": 2,
        "jobs_waiting": 3,
    }


def test_wait_time_and_clock_skew() -> None:
    now = datetime(2026, 11, 29, 12, 10, 0, tzinfo=UTC).timestamp()
    queued = [
        {
            "id": 701,
            "name": "CI",
            "head_branch": "pr-901",
            "prs": [901],
            "created_at": "2026-11-29T12:07:30Z",
            "html_url": "https://github.com/owner-test/repo-test/actions/runs/701",
        },
        {
            "id": 702,
            "name": "CI",
            "head_branch": "pr-902",
            "prs": [902],
            "created_at": "2026-11-29T12:12:00Z",
            "html_url": "https://github.com/owner-test/repo-test/actions/runs/702",
        },
    ]
    shaped = ci_view.shape_repo("owner-test/repo-test", [], [], queued, {}, now)
    assert len(shaped["queue"]) == 2
    assert shaped["queue"][0] == {
        "name": "CI",
        "short_name": "CI",
        "branch": "pr-901",
        "prs": [901],
        "url": "https://github.com/owner-test/repo-test/actions/runs/701",
        "id": 701,
        "waited_s": 150,
        "wait_level": "",
        "task_id": None,
        "dependabot": False,
    }
    assert shaped["queue"][1]["waited_s"] == 0


def test_runners_403_and_404_still_populate_runs() -> None:
    now = datetime(2026, 11, 29, 12, 10, 0, tzinfo=UTC).timestamp()

    for code in (403, 404):
        def fake_api(path: str, params=None, _code=code):
            if path.endswith("/actions/runners"):
                return _code, None
            if path.endswith("/actions/runs") and (params or {}).get("status") == "in_progress":
                return 200, {
                    "workflow_runs": [
                        {
                            "id": 801,
                            "name": "CI",
                            "head_branch": "b1",
                            "pull_requests": [{"number": 901}],
                            "created_at": "2026-11-29T12:08:00Z",
                            "html_url": "https://github.com/owner-test/repo-test/actions/runs/801",
                        }
                    ]
                }
            if path.endswith("/actions/runs") and (params or {}).get("status") == "queued":
                return 200, {
                    "workflow_runs": [
                        {
                            "id": 802,
                            "name": "CI",
                            "head_branch": "b2",
                            "pull_requests": [{"number": 902}],
                            "created_at": "2026-11-29T12:09:00Z",
                            "html_url": "https://github.com/owner-test/repo-test/actions/runs/802",
                        }
                    ]
                }
            if path.endswith("/actions/runs/801/jobs"):
                return 200, {"jobs": []}
            raise AssertionError(f"unexpected path: {path}")

        with _patch(ci_view, "_gh_api", fake_api):
            fetched = ci_view.fetch_repo("owner-test/repo-test")
        assert fetched["runners"] is None
        assert fetched["runners_visible"] is False

        shaped = ci_view.shape_repo(
            "owner-test/repo-test",
            fetched["runners"],
            fetched["in_progress"],
            fetched["queued"],
            fetched["jobs_by_run"],
            now,
            runs_error=fetched["runs_error"],
        )
        assert shaped["runners_visible"] is False
        assert shaped["hosted"] is False
        assert shaped["runners"] == []
        assert len(shaped["running"]) == 1 and shaped["running"][0]["prs"] == [901]
        assert len(shaped["queue"]) == 1 and shaped["queue"][0]["prs"] == [902]
        assert shaped["summary"]["jobs_running"] == 1
        assert shaped["summary"]["jobs_waiting"] == 1


def test_empty_runners_sets_hosted_true() -> None:
    now = datetime(2026, 11, 29, 12, 10, 0, tzinfo=UTC).timestamp()

    def fake_api(path: str, params=None):
        if path.endswith("/actions/runners"):
            return 200, {"runners": []}
        if path.endswith("/actions/runs"):
            return 200, {"workflow_runs": []}
        raise AssertionError(f"unexpected path: {path}")

    with _patch(ci_view, "_gh_api", fake_api):
        fetched = ci_view.fetch_repo("owner-test/repo-hosted")
    assert fetched["runners"] == []
    assert fetched["runners_visible"] is True

    shaped = ci_view.shape_repo(
        "owner-test/repo-hosted",
        fetched["runners"],
        fetched["in_progress"],
        fetched["queued"],
        fetched["jobs_by_run"],
        now,
    )
    assert shaped["runners_visible"] is True
    assert shaped["hosted"] is True


def test_failing_runs_isolated_per_repo() -> None:
    ci_view.reset_cache()
    fake_repos = [
        {"name": "repo-bad", "path": "/tmp/repo-bad"},
        {"name": "repo-good", "path": "/tmp/repo-good"},
        {"name": "repo-local", "path": "/tmp/repo-local"},
    ]
    slug_map = {
        "/tmp/repo-bad": "owner-test/repo-bad",
        "/tmp/repo-good": "owner-test/repo-good",
        "/tmp/repo-local": None,
    }

    def fake_api(path: str, params=None):
        if "owner-test/repo-bad" in path:
            if path.endswith("/actions/runners"):
                return 200, {
                    "runners": [{"name": "nas-runner-test-1", "status": "online", "busy": False}]
                }
            return 500, None
        if "owner-test/repo-good" in path:
            if path.endswith("/actions/runners"):
                return 200, {
                    "runners": [{"name": "nas-runner-test-2", "status": "online", "busy": False}]
                }
            if path.endswith("/actions/runs") and (params or {}).get("status") == "queued":
                return 200, {
                    "workflow_runs": [
                        {
                            "id": 9001,
                            "name": "Test Suite",
                            "head_branch": "main",
                            "pull_requests": [{"number": 901}],
                            "created_at": "2026-11-29T12:09:00Z",
                            "html_url": "https://github.com/owner-test/repo-good/actions/runs/9001",
                        }
                    ]
                }
            return 200, {"workflow_runs": []}
        raise AssertionError(f"unexpected path: {path}")

    now_ts = datetime(2026, 11, 29, 12, 10, 0, tzinfo=UTC).timestamp()
    with (
        _patch(repos, "list_repos", lambda: fake_repos),
        _patch(ci_triage, "repo_slug", lambda p: slug_map.get(p)),
        _patch(ci_view, "_gh_api", fake_api),
    ):
        payload = ci_view.get_ci(now=lambda: now_ts)

    by_slug = {r["slug"]: r for r in payload["repos"]}
    assert set(by_slug.keys()) == {"owner-test/repo-bad", "owner-test/repo-good"}
    assert by_slug["owner-test/repo-bad"]["runs_error"]
    assert by_slug["owner-test/repo-bad"]["queue"] == []
    assert by_slug["owner-test/repo-good"]["runs_error"] is None
    assert len(by_slug["owner-test/repo-good"]["queue"]) == 1
    assert by_slug["owner-test/repo-good"]["queue"][0]["prs"] == [901]


def test_jobs_fetched_only_for_in_progress_runs() -> None:
    calls: list[tuple[str, dict | None]] = []

    def fake_api(path: str, params=None):
        calls.append((path, params))
        if path.endswith("/actions/runners"):
            return 200, {"runners": []}
        if path.endswith("/actions/runs") and (params or {}).get("status") == "in_progress":
            return 200, {
                "workflow_runs": [
                    {
                        "id": 101,
                        "name": "CI",
                        "head_branch": "b1",
                        "pull_requests": [{"number": 901}],
                        "created_at": "2026-11-29T12:00:00Z",
                        "html_url": "https://github.com/owner-test/repo-test/actions/runs/101",
                    },
                    {
                        "id": 102,
                        "name": "CI",
                        "head_branch": "b2",
                        "pull_requests": [],
                        "created_at": "2026-11-29T12:01:00Z",
                        "html_url": "https://github.com/owner-test/repo-test/actions/runs/102",
                    },
                ]
            }
        if path.endswith("/actions/runs") and (params or {}).get("status") == "queued":
            return 200, {
                "workflow_runs": [
                    {
                        "id": 201,
                        "name": "CI",
                        "head_branch": "b3",
                        "pull_requests": [{"number": 903}],
                        "created_at": "2026-11-29T12:02:00Z",
                        "html_url": "https://github.com/owner-test/repo-test/actions/runs/201",
                    },
                    {
                        "id": 202,
                        "name": "CI",
                        "head_branch": "b4",
                        "pull_requests": [],
                        "created_at": "2026-11-29T12:03:00Z",
                        "html_url": "https://github.com/owner-test/repo-test/actions/runs/202",
                    },
                ]
            }
        if path.endswith("/jobs"):
            return 200, {"jobs": []}
        raise AssertionError(f"unexpected path: {path}")

    with _patch(ci_view, "_gh_api", fake_api):
        ci_view.fetch_repo("owner-test/repo-test")

    job_paths = [p for p, _ in calls if p.endswith("/jobs")]
    assert job_paths == [
        "repos/owner-test/repo-test/actions/runs/101/jobs",
        "repos/owner-test/repo-test/actions/runs/102/jobs",
    ]


def test_cache_ttl_and_single_flight() -> None:
    ci_view.reset_cache()
    clock = [1000.0]
    fetch_count = 0
    started = threading.Event()
    release = threading.Event()
    block_fetch = False

    def fake_api(path: str, params=None):
        nonlocal fetch_count
        if path.endswith("/actions/runners"):
            fetch_count += 1
            if block_fetch:
                started.set()
                release.wait(timeout=5)
            return 200, {"runners": []}
        return 200, {"workflow_runs": []}

    with (
        _patch(repos, "list_repos", lambda: [{"name": "repo-test", "path": "/tmp/repo-test"}]),
        _patch(ci_triage, "repo_slug", lambda _p: "owner-test/repo-test"),
        _patch(ci_view, "_gh_api", fake_api),
    ):
        # 1. Two calls within 30s -> single fetch.
        p1 = ci_view.get_ci(now=lambda: clock[0])
        assert fetch_count == 1
        assert p1["generated_at"] == 1000.0

        clock[0] = 1020.0
        p2 = ci_view.get_ci(now=lambda: clock[0])
        assert fetch_count == 1
        assert p2 is p1

        # 2. Move clock 31s past initial fetch -> second fetch.
        clock[0] = 1031.0
        p3 = ci_view.get_ci(now=lambda: clock[0])
        assert fetch_count == 2
        assert p3["generated_at"] == 1031.0

        # 3. Concurrent call while refresh is in flight -> returns stale cache, no extra fetch.
        clock[0] = 1070.0
        block_fetch = True
        holder: list[dict] = []

        def _bg() -> None:
            holder.append(ci_view.get_ci(now=lambda: clock[0]))

        t = threading.Thread(target=_bg)
        t.start()
        assert started.wait(timeout=5)

        stale = ci_view.get_ci(now=lambda: clock[0])
        assert stale["generated_at"] == 1031.0
        assert fetch_count == 3

        release.set()
        t.join(timeout=5)
        assert not t.is_alive()
        assert len(holder) == 1 and holder[0]["generated_at"] == 1070.0
        assert fetch_count == 3

        # 4. Concurrent call with empty cache -> returns loading payload.
        ci_view.reset_cache()
        started.clear()
        release.clear()
        holder.clear()

        t2 = threading.Thread(target=_bg)
        t2.start()
        assert started.wait(timeout=5)

        loading = ci_view.get_ci(now=lambda: clock[0])
        assert loading == {"repos": [], "loading": True}

        release.set()
        t2.join(timeout=5)
        assert not t2.is_alive()
        assert fetch_count == 4


def test_api_ci_and_html() -> None:
    import board
    from starlette.testclient import TestClient

    canned = {
        "generated_at": 1700000000.0,
        "repos": [
            {
                "slug": "owner-test/repo-test",
                "runners_visible": True,
                "hosted": False,
                "runners": [
                    {
                        "name": "nas-runner-test-1",
                        "status": "online",
                        "busy": True,
                        "job": "pytest",
                        "run_name": "CI",
                        "pr": 901,
                        "url": "https://github.com/owner-test/repo-test/actions/runs/5001/job/1",
                        "minutes": 3,
                    }
                ],
                "running": [],
                "queue": [],
                "summary": {
                    "idle": 0,
                    "busy": 1,
                    "offline": 0,
                    "jobs_running": 1,
                    "jobs_waiting": 0,
                },
                "runs_error": None,
            }
        ],
    }

    client = TestClient(board.app, base_url="http://localhost:8791")
    with _patch(ci_view, "get_ci", lambda: canned):
        resp = client.get("/api/ci")
        assert resp.status_code == 200
        assert resp.json() == canned
        assert client.post("/api/ci").status_code == 405

    html_resp = client.get("/")
    assert html_resp.status_code == 200
    html = html_resp.text
    assert 'data-view=ci' in html and 'href="#ci"' in html
    assert "id=cib " not in html and "id=cib>" not in html and "getElementById('cib')" not in html
    assert "setCiOpen" not in html
    # loadCi is only started from setView, and only for the ci view
    sv = html.split("function setView(v){")[1].split("window.addEventListener('hashchange'")[0]
    assert "ciOpen=v==='ci'" in sv
    assert "if(ciOpen){loadCi();ciTimer=setInterval(loadCi,15000)}" in sv
    assert "id=ciwrap" in html
    assert "renderCi" in html
    assert "runners not visible" in html
    assert "GitHub-hosted" in html
    assert "target=_blank rel=noopener" in html
    assert "https://github.com/" in html
    assert "re-run" not in html.lower()
    assert "rerun" not in html.lower()

    ci_block = html.split("// --- read-only CI status tab")[1].split("startWatch();")[0]
    # The only write on this screen is the plain one-run cancel (issue #343); see
    # test_ci_cancel*.py. Nothing else mutates from here.
    assert "force-cancel" not in ci_block.lower()
    assert "re-run" not in ci_block.lower()
    assert "rerun" not in ci_block.lower()
    assert ci_block.count("method:'POST'") == 1
    assert "/api/ci/cancel-run" in ci_block
    assert "Runners (" in ci_block
    assert "<details" in ci_block
    assert "⛔" in ci_block and "⚠" in ci_block and "✓" in ci_block


def test_compute_verdict_cases() -> None:
    # Stuck: waiting 31 min with 1 idle runner.
    v = ci_view.compute_verdict(
        {"idle": 1, "busy": 0, "offline": 0, "jobs_running": 0, "jobs_waiting": 1},
        [{"waited_s": 31 * 60}],
        True,
        False,
        None,
    )
    assert v["state"] == "stuck"
    assert "runs-on" in v["reason"]

    # Not stuck: waiting 31 min with all runners busy -> Busy.
    v_busy_wait = ci_view.compute_verdict(
        {"idle": 0, "busy": 2, "offline": 0, "jobs_running": 2, "jobs_waiting": 1},
        [{"waited_s": 31 * 60}],
        True,
        False,
        None,
    )
    assert v_busy_wait["state"] == "busy"

    # Stuck: waiting 2 h 1 min with no idle runner.
    v_long = ci_view.compute_verdict(
        {"idle": 0, "busy": 2, "offline": 0, "jobs_running": 2, "jobs_waiting": 1},
        [{"waited_s": 2 * 3600 + 60}],
        True,
        False,
        None,
    )
    assert v_long["state"] == "stuck"
    assert "2 h 1 min" in v_long["reason"]

    # Stuck: waiting 6 h 40 min with an idle runner -> includes "6 h 40 min" and "runs-on".
    v_6h40 = ci_view.compute_verdict(
        {"idle": 1, "busy": 0, "offline": 0, "jobs_running": 0, "jobs_waiting": 1},
        [{"waited_s": 6 * 3600 + 40 * 60}],
        True,
        False,
        None,
    )
    assert v_6h40["state"] == "stuck"
    assert "6 h 40 min" in v_6h40["reason"]
    assert "runs-on" in v_6h40["reason"]

    # Stuck: hosted / not-visible runners with waiting > 2 h.
    v_hosted = ci_view.compute_verdict(
        {"idle": 0, "busy": 0, "offline": 0, "jobs_running": 0, "jobs_waiting": 1},
        [{"waited_s": 7201}],
        True,
        True,
        None,
    )
    assert v_hosted["state"] == "stuck"
    v_invisible = ci_view.compute_verdict(
        {"idle": 1, "busy": 0, "offline": 0, "jobs_running": 0, "jobs_waiting": 1},
        [{"waited_s": 7201}],
        False,
        False,
        None,
    )
    assert v_invisible["state"] == "stuck"
    # Invisible runners cannot apply the idle-runner 30m rule.
    v_inv_31m = ci_view.compute_verdict(
        {"idle": 1, "busy": 0, "offline": 0, "jobs_running": 0, "jobs_waiting": 1},
        [{"waited_s": 31 * 60}],
        False,
        False,
        None,
    )
    assert v_inv_31m["state"] == "busy"

    # Busy: only running jobs.
    v_running = ci_view.compute_verdict(
        {"idle": 0, "busy": 1, "offline": 0, "jobs_running": 1, "jobs_waiting": 0},
        [],
        True,
        False,
        None,
    )
    assert v_running["state"] == "busy"

    # OK: empty.
    v_ok = ci_view.compute_verdict(
        {"idle": 1, "busy": 0, "offline": 0, "jobs_running": 0, "jobs_waiting": 0},
        [],
        True,
        False,
        None,
    )
    assert v_ok["state"] == "ok"

    # Boundary: exactly 1800 s is not stuck.
    v_boundary = ci_view.compute_verdict(
        {"idle": 1, "busy": 0, "offline": 0, "jobs_running": 0, "jobs_waiting": 1},
        [{"waited_s": 1800}],
        True,
        False,
        None,
    )
    assert v_boundary["state"] == "busy"

    # runs_error produces a caveat reason.
    v_err = ci_view.compute_verdict(
        {"idle": 0, "busy": 0, "offline": 0, "jobs_running": 0, "jobs_waiting": 0},
        [],
        True,
        False,
        "queued runs failed (HTTP 500)",
    )
    assert v_err["state"] == "ok"
    assert "incomplete" in v_err["reason"].lower()


def test_shorten_run_name() -> None:
    assert (
        ci_view.shorten_run_name("pip in /backend for Pillow, Pillow, pytest")
        == "deps: Pillow, pytest (pip, /backend)"
    )

    repeated_56 = "pip in /backend for " + ", ".join(["Pillow"] * 56)
    short_rep = ci_view.shorten_run_name(repeated_56)
    assert short_rep == "deps: Pillow (pip, /backend)"
    assert len(short_rep) <= 60

    distinct_56 = "pip in /backend for " + ", ".join(f"pkg-{i}" for i in range(56))
    short_dist = ci_view.shorten_run_name(distinct_56)
    assert short_dist.startswith("deps: pkg-0")
    assert short_dist.endswith("… (pip, /backend)")
    assert len(short_dist) <= 60

    assert ci_view.shorten_run_name("CI") == "CI"

    long_other = "Integration and end-to-end verification workflow across multiple platforms"
    truncated = ci_view.shorten_run_name(long_other)
    assert len(truncated) <= 60
    assert truncated.endswith("…")


def test_queue_ordering_and_wait_levels() -> None:
    now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC).timestamp()

    def iso_ago(sec: int) -> str:
        return datetime.fromtimestamp(now - sec, tz=UTC).isoformat()

    queued = [
        {"id": 1, "name": "CI", "head_branch": "b1", "prs": [901], "created_at": iso_ago(300)},
        {"id": 2, "name": "CI", "head_branch": "b2", "prs": [902], "created_at": iso_ago(22000)},
        {"id": 3, "name": "CI", "head_branch": "b3", "prs": [903], "created_at": iso_ago(4000)},
    ]
    shaped = ci_view.shape_repo("owner-test/repo-test", [], [], queued, {}, now)
    assert [q["waited_s"] for q in shaped["queue"]] == [22000, 4000, 300]
    assert [q["wait_level"] for q in shaped["queue"]] == ["red", "amber", ""]


def test_task_id_matching_and_ci_note_in_refresh() -> None:
    ci_view.reset_cache()
    fake_repos = [
        {"name": "repo-alpha", "path": "/tmp/repo-alpha"},
        {"name": "repo-beta", "path": "/tmp/repo-beta"},
    ]
    slug_map = {
        "/tmp/repo-alpha": "owner-test/repo-alpha",
        "/tmp/repo-beta": "owner-test/repo-beta",
    }

    def fake_api(path: str, params=None):
        if path.endswith("/actions/runners"):
            return 200, {"runners": []}
        if path.endswith("/actions/runs") and (params or {}).get("status") == "in_progress":
            if "repo-alpha" in path:
                return 200, {
                    "workflow_runs": [
                        {
                            "id": 11,
                            "name": "pip in /app for ruff, ruff",
                            "head_branch": "feat-a",
                            "pull_requests": [{"number": 901}],
                            "created_at": "2026-11-29T11:55:00Z",
                            "html_url": "https://github.com/owner-test/repo-alpha/actions/runs/11",
                        }
                    ]
                }
            return 200, {"workflow_runs": []}
        if path.endswith("/actions/runs") and (params or {}).get("status") == "queued":
            if "repo-alpha" in path:
                return 200, {
                    "workflow_runs": [
                        {
                            "id": 12,
                            "name": "CI",
                            "head_branch": "feat-a",
                            "pull_requests": [{"number": 901}],
                            "created_at": "2026-11-29T11:50:00Z",
                            "html_url": "https://github.com/owner-test/repo-alpha/actions/runs/12",
                        },
                        {
                            "id": 13,
                            "name": "CI",
                            "head_branch": "feat-unmatched",
                            "pull_requests": [{"number": 999}],
                            "created_at": "2026-11-29T11:52:00Z",
                            "html_url": "https://github.com/owner-test/repo-alpha/actions/runs/13",
                        },
                    ]
                }
            return 200, {"workflow_runs": []}
        if path.endswith("/jobs"):
            return 200, {"jobs": []}
        raise AssertionError(f"unexpected path: {path}")

    fake_tasks = [
        {
            "id": "task-test-901",
            "repo": "repo-alpha",
            "pr_url": "https://github.com/owner-test/repo-alpha/pull/901",
        }
    ]

    def fake_parity(name, _path, _entry):
        if name == "repo-alpha":
            return {"ok": False, "ci_only": ["mypy", "e2e"], "mismatched": [], "note": ""}
        return {"ok": True, "ci_only": [], "mismatched": [], "note": ""}

    now_ts = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC).timestamp()
    with (
        _patch(repos, "list_repos", lambda: fake_repos),
        _patch(ci_triage, "repo_slug", lambda p: slug_map.get(p)),
        _patch(ci_view, "_gh_api", fake_api),
        _patch(store, "list_tasks", lambda: fake_tasks),
        _patch(ci_parity, "cached", fake_parity),
        _patch(registry, "load", lambda _n: {}),
    ):
        payload = ci_view.get_ci(now=lambda: now_ts)

    assert payload["hosted_repos"] == ["owner-test/repo-alpha", "owner-test/repo-beta"]
    by_slug = {r["slug"]: r for r in payload["repos"]}
    alpha = by_slug["owner-test/repo-alpha"]
    assert alpha["running"][0]["short_name"] == "deps: ruff (pip, /app)"
    assert alpha["running"][0]["task_id"] == "task-test-901"
    assert alpha["queue"][0]["task_id"] == "task-test-901"
    assert alpha["queue"][1]["task_id"] is None
    assert alpha["ci_note"] is not None and "mypy" in alpha["ci_note"]
    assert by_slug["owner-test/repo-beta"]["ci_note"] is None


def test_extract_runs_dependabot_flag() -> None:
    runs = ci_view._extract_runs({
        "workflow_runs": [
            {
                "id": 1,
                "name": "Dependabot Updates",
                "head_branch": "main",
                "path": "dynamic/dependabot/dependabot-updates",
                "event": "dynamic",
                "created_at": "2026-11-29T08:00:00Z",
                "html_url": "https://github.com/acme-test/repo-a/actions/runs/1",
            },
            {
                "id": 2,
                "name": "pip in /app for ruff",
                "head_branch": "dependabot/pip/ruff-1.0",
                "path": ".github/workflows/ci.yml",
                "event": "pull_request",
                "created_at": "2026-11-29T08:00:00Z",
                "html_url": "https://github.com/acme-test/repo-a/actions/runs/2",
            },
            {
                "id": 3,
                "name": "CI",
                "head_branch": "main",
                "created_at": "2026-11-29T08:00:00Z",
                "html_url": "https://github.com/acme-test/repo-a/actions/runs/3",
            },
        ]
    })
    assert [r["dependabot"] for r in runs] == [True, False, False]
    assert runs[0]["path"] == "dynamic/dependabot/dependabot-updates"
    assert runs[1]["path"] == ".github/workflows/ci.yml"
    assert runs[2]["path"] == ""


def test_dependabot_queued_update_ignored_for_verdict_and_noted() -> None:
    now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC).timestamp()

    def iso_ago(sec: int) -> str:
        return datetime.fromtimestamp(now - sec, tz=UTC).isoformat()

    runners = [{"name": "runner-test-1", "status": "online", "busy": False}]

    # Only a Dependabot update job waiting 4 hours -> ok, noted, verdict ok (no badge count).
    dep_4h = {
        "id": 10,
        "name": "Dependabot Updates",
        "head_branch": "main",
        "prs": [],
        "created_at": iso_ago(4 * 3600),
        "html_url": "https://github.com/acme-test/repo-a/actions/runs/10",
        "path": "dynamic/dependabot/dependabot-updates",
        "dependabot": True,
    }
    shaped_4h = ci_view.shape_repo("acme-test/repo-a", runners, [], [dep_4h], {}, now)
    assert shaped_4h["verdict"]["state"] == "ok"
    assert shaped_4h["queue"][0]["dependabot"] is True
    assert shaped_4h["dependabot_note"] is not None
    assert "waited 4h0m and never started" in shaped_4h["dependabot_note"]
    assert "Dependabot on self-hosted runners" in shaped_4h["dependabot_note"]

    # Wait formatting matches 3h49m and <= 45 min suppresses the note.
    dep_30m = {**dep_4h, "id": 11, "created_at": iso_ago(30 * 60)}
    shaped_30m = ci_view.shape_repo("acme-test/repo-a", runners, [], [dep_30m], {}, now)
    assert shaped_30m["verdict"]["state"] == "ok"
    assert shaped_30m["dependabot_note"] is None

    # Dependabot waiting 4 hours + real run waiting 10 minutes -> busy, 1 waiting, note shown.
    real_10m = {
        "id": 12,
        "name": "CI",
        "head_branch": "feat-test",
        "prs": [101],
        "created_at": iso_ago(10 * 60),
        "html_url": "https://github.com/acme-test/repo-a/actions/runs/12",
        "path": ".github/workflows/ci.yml",
        "dependabot": False,
    }
    shaped_mix = ci_view.shape_repo(
        "acme-test/repo-a", runners, [], [dep_4h, real_10m], {}, now
    )
    assert shaped_mix["verdict"]["state"] == "busy"
    assert "1 waiting in queue" in shaped_mix["verdict"]["reason"]
    assert shaped_mix["dependabot_note"] is not None
    assert "4h0m" in shaped_mix["dependabot_note"]

    # A test workflow run on a Dependabot PR is NOT marked and still reaches stuck > 2 h.
    raw = ci_view._extract_runs({
        "workflow_runs": [
            {
                "id": 13,
                "name": "CI",
                "head_branch": "dependabot/pip/pytest-8.0",
                "pull_requests": [{"number": 102}],
                "created_at": iso_ago(2 * 3600 + 60),
                "html_url": "https://github.com/acme-test/repo-a/actions/runs/13",
                "path": ".github/workflows/ci.yml",
            }
        ]
    })
    assert raw[0]["dependabot"] is False
    shaped_pr = ci_view.shape_repo("acme-test/repo-a", [], [], raw, {}, now)
    assert shaped_pr["verdict"]["state"] == "stuck"
    assert shaped_pr["dependabot_note"] is None


if __name__ == "__main__":
    for _name, _fn in sorted(globals().items()):
        if _name.startswith("test_") and callable(_fn):
            _fn()
            print("ok", _name)
