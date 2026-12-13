"""GET handlers never call GitHub: the supervisor's refresh does, GETs read the cache.

    cd coxd && python test_agy_queue_no_gh.py
(invented data only; gh stubbed.)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-no-gh-")
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import agy_handoff  # noqa: E402
import board  # noqa: E402
import ci_triage  # noqa: E402
import store  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        fails += 1


store.create_task(
    "task-test-1", "repo-test",
    "Fix widget\n\nGitHub issue: https://github.com/example/repo-test/issues/101\n",
    "/tmp/wt-task-test-1", repo_path="/tmp/repo-test", intent="Fix widget", lane="agy-handoff")
store.append_event("task-test-1", "plan", {"round": 1, "files": ["a.py"]})
store.set_state("task-test-1", "waiting_agy", "run agy-next task-test-1")

calls: list[str] = []


def fake_gh(args, timeout=10.0):
    calls.append("gh " + " ".join(args[:2]))
    if args[:2] == ["pr", "list"]:
        return 0, json.dumps([])
    if args[:2] == ["issue", "view"]:
        return 0, json.dumps({"labels": [{"name": "size:S"}], "state": "OPEN"})
    return 1, ""


def boom(*a, **k):
    calls.append("subprocess")
    raise AssertionError("subprocess/gh must not run on a GET")


def _no(name):
    def f(*a, **k):
        calls.append(name)
        raise AssertionError(f"{name} must not run on a GET")
    return f


client = TestClient(board.app, base_url="http://localhost:8791")
orig = (agy_handoff._gh, subprocess.run, agy_handoff.sweep_closed_waiting,
        agy_handoff.queue_inputs, ci_triage.repo_slug)
board._reset_agy_queue_cache()
try:
    agy_handoff._gh = boom
    subprocess.run = boom
    agy_handoff.sweep_closed_waiting = _no("sweep_closed_waiting")
    agy_handoff.queue_inputs = _no("queue_inputs")
    r_queue = client.get("/api/agy/queue")
    r_tasks = client.get("/api/tasks")
    r_factory = client.get("/api/factory")
    r_all = client.get("/api/tasks?all=1")
    with client.stream("GET", "/events") as s:  # one SSE frame
        frame = next(s.iter_lines())
finally:
    (agy_handoff._gh, subprocess.run, agy_handoff.sweep_closed_waiting,
     agy_handoff.queue_inputs, ci_triage.repo_slug) = orig

check("GET /api/agy/queue -> 200 on a cold cache", r_queue.status_code == 200)
check("cold cache -> empty queue, marked stale",
      r_queue.json()["queue"] == [] and r_queue.json()["stale"] is True)
check("GET /api/tasks -> 200", r_tasks.status_code == 200 and r_all.status_code == 200)
check("waiting card falls back to agy-next <id> on a cold cache",
      next(t for t in r_tasks.json()["tasks"] if t["id"] == "task-test-1")["agy_cmd"]
      == "agy-next task-test-1")
check("GET /api/factory -> 200", r_factory.status_code == 200)
check("SSE frame carries the payload", "task-test-1" in frame)
check("no gh / subprocess / sweep / queue_inputs call on any GET", calls == [])

# The refresh (supervisor loop) is what calls gh; the GET then serves its rows.
board._reset_agy_queue_cache()
agy_handoff._gh = fake_gh
ci_triage.repo_slug = lambda _p: "example/repo-test"
try:
    agy_handoff.refresh_queue_cache()
finally:
    agy_handoff._gh = orig[0]
    ci_triage.repo_slug = orig[4]
check("refresh_queue_cache calls gh", any(c.startswith("gh ") for c in calls))
n = len(calls)
body = client.get("/api/agy/queue").json()
check("GET returns the refreshed rows", [r["id"] for r in body["queue"]] == ["task-test-1"])
check("refreshed cache is not stale and carries as_of",
      body["stale"] is False and isinstance(body["as_of"], float))
check("serving the cache made no further gh call", len(calls) == n)
check("POST /api/agy/queue -> 405", client.post("/api/agy/queue").status_code == 405)

print("all ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
