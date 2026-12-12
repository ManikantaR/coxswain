"""Request/step timing, GET /api/timing, bulk events and a free event loop.

    cd coxd && python test_board_timing.py
(invented data only.)
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-timing-")
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import board  # noqa: E402
import store  # noqa: E402
import timing  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    print(("ok   " if cond else "FAIL ") + name)
    if not cond:
        fails += 1


client = TestClient(board.app, base_url="http://localhost:8791")

# --- request timing + /api/timing -----------------------------------------------------
timing.reset()
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    client.get("/api/factory")
    client.get("/api/task/task-test-1/events")
    client.get("/api/task/task-test-2/events")
    client.get("/api/nope-1")
    client.get("/api/nope-2")
summ = client.get("/api/timing").json()
check("request logs `timing path=/api/factory ms=`",
      "timing path=/api/factory ms=" in buf.getvalue())
check("/api/factory sample recorded", summ.get("path:/api/factory", {}).get("count") == 1)
check("summary shape {count,p50_ms,max_ms}",
      set(summ["path:/api/factory"]) == {"count", "p50_ms", "max_ms"})
check("task ids normalised to a bounded label",
      summ.get("path:/api/task/{tid}/events", {}).get("count") == 2
      and not any("task-test" in k for k in summ))
check("unknown paths share one label", summ.get("path:other", {}).get("count") == 2)

timing.reset()
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    with timing.timed("test.slow_step"):
        time.sleep((timing.SLOW_MS + 50) / 1000.0)
    with timing.timed("test.fast_step", quiet=True):
        pass
out = buf.getvalue()
check("a step slower than SLOW_MS logs `timing SLOW`", "timing SLOW step=test.slow_step" in out)
check("a quiet fast step logs nothing", "fast_step" not in out)

# --- payload steps are timed ----------------------------------------------------------
timing.reset()
with contextlib.redirect_stdout(io.StringIO()):
    client.get("/api/tasks")
steps = client.get("/api/timing").json()
check("payload steps recorded",
      all(f"step:payload.{k}" in steps for k in ("list_tasks", "events", "rows", "aggregates")))

# --- bulk events == per-task events ---------------------------------------------------
for i in (1, 2, 3):
    store.create_task(f"task-test-{i}", "repo-test", "brief", f"/tmp/wt-{i}", repo_path="/tmp/r")
store.append_event("task-test-1", "plan", {"round": 1})
store.append_event("task-test-2", "note", {"x": 1})
store.append_event("task-test-1", "note", {"x": 2})
ids = ["task-test-1", "task-test-2", "task-test-3", "task-missing"]
bulk = store.events_for(ids)
check("events_for matches events() per task (incl. none)",
      all(bulk[i] == store.events(i) for i in ids) and bulk["task-missing"] == []
      and set(bulk) == set(ids))
check("events_for chunks past 500 ids",
      len(store.events_for([f"x-{i}" for i in range(1200)])) == 1200)

# --- memoized payload: shared within the TTL, invalidated by a store write -------------
_orig_payload = board._tasks_payload
builds = 0


def counting(show_archived=False):
    global builds
    builds += 1
    return _orig_payload(show_archived=show_archived)


board._tasks_payload = counting
try:
    board._PAYLOAD_MEMO.clear()
    p1 = board._tasks_payload_memo()
    p2 = board._tasks_payload_memo()
    check("second call within the TTL reuses the build", p2 is p1 and builds == 1)
    store.append_event("task-test-2", "note", {"x": 3})
    p3 = board._tasks_payload_memo()
    check("a store write invalidates the memo", p3 is not p1 and builds == 2)
    check("archived and non-archived memoised separately",
          board._tasks_payload_memo(True) is not board._tasks_payload_memo(False))
finally:
    board._tasks_payload = _orig_payload

# --- a slow payload build does not block /api/factory ---------------------------------
def slow_payload(show_archived=False):
    time.sleep(1.5)
    return {"tasks": []}


async def loop_free() -> float:
    board._PAYLOAD_MEMO.clear()
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
             "method": "GET", "scheme": "http", "path": "/api/factory",
             "raw_path": b"/api/factory", "query_string": b"", "root_path": "",
             "client": ("127.0.0.1", 1), "server": ("localhost", 80),
             "headers": [(b"host", b"localhost")]}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_m):
        pass

    tasks_scope = dict(scope, path="/api/tasks", raw_path=b"/api/tasks")
    slow = asyncio.create_task(board.app(tasks_scope, receive, send))
    await asyncio.sleep(0.2)  # the payload build is now running in its worker thread
    t0 = time.perf_counter()
    await board.app(scope, receive, send)
    dt = time.perf_counter() - t0
    await slow
    return dt


board._tasks_payload = slow_payload
try:
    with contextlib.redirect_stdout(io.StringIO()):
        dt = asyncio.run(loop_free())
finally:
    board._tasks_payload = _orig_payload
check(f"/api/factory answers in {dt:.3f}s while /api/tasks is building (< 0.5s)", dt < 0.5)

print("all ok" if not fails else f"{fails} FAILED")
sys.exit(1 if fails else 0)
