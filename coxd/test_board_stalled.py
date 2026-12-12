"""Tests for board stale active-task detection and warning chip/pill.

    cd coxd && python test_board_stalled.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-board-stalled-")
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)
os.environ.pop("COXD_STALL_MINUTES", None)

import board  # noqa: E402
import store  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


def _clear_store() -> None:
    with store._conn() as c:
        c.execute("DELETE FROM events")
        c.execute("DELETE FROM tasks")
    board._reset_agy_queue_cache()


def _set_all_event_ts(task_id: str, ts: float) -> None:
    with store._conn() as c:
        c.execute("UPDATE events SET ts=? WHERE task_id=?", (ts, task_id))
        c.execute("UPDATE tasks SET created=?, updated=? WHERE id=?", (ts, ts, task_id))


def _payload_at(now: float) -> dict:
    orig_time = time.time
    time.time = lambda: now
    try:
        return board._tasks_payload(fetch_queue=False)
    finally:
        time.time = orig_time


def _row_of(payload: dict, tid: str) -> dict:
    return next(r for r in payload["tasks"] if r["id"] == tid)


def test_stall_detection() -> None:
    now = 1_700_000_000.0
    prev_env = os.environ.get("COXD_STALL_MINUTES")
    try:
        os.environ.pop("COXD_STALL_MINUTES", None)
        _clear_store()

        # 1. Active state (working) 60 min old -> stalled=True, idle_minutes=60
        store.create_task("stall-test-1", "repo-test", "brief", "/tmp/wt-1")
        store.set_state("stall-test-1", "working")
        _set_all_event_ts("stall-test-1", now - 60 * 60)

        # 2. Active state (working) 2 min old -> stalled=False, idle_minutes=None
        store.create_task("stall-test-2", "repo-test", "brief", "/tmp/wt-2")
        store.set_state("stall-test-2", "working")
        _set_all_event_ts("stall-test-2", now - 2 * 60)

        # 3. Non-active states with old events -> never stalled
        for idx, st in enumerate(("landed", "pr_ready", "needs_human", "queued"), start=3):
            tid = f"stall-test-{idx}"
            store.create_task(tid, "repo-test", "brief", f"/tmp/wt-{idx}")
            if st != "queued":
                store.set_state(tid, st)
            _set_all_event_ts(tid, now - 180 * 60)

        p = _payload_at(now)
        r1 = _row_of(p, "stall-test-1")
        r2 = _row_of(p, "stall-test-2")
        check("working 60m old -> stalled=True, idle_minutes=60",
              r1["stalled"] is True and r1["idle_minutes"] == 60)
        check("working 2m old -> stalled=False, idle_minutes=None",
              r2["stalled"] is False and r2["idle_minutes"] is None)
        for idx, st in enumerate(("landed", "pr_ready", "needs_human", "queued"), start=3):
            r = _row_of(p, f"stall-test-{idx}")
            check(f"non-active state {st} never stalled",
                  r["stalled"] is False and r["idle_minutes"] is None)

        # 4. Top-level stalled count equals number of stalled rows
        check("top-level stalled count matches stalled rows",
              p["stalled"] == sum(1 for r in p["tasks"] if r["stalled"]) and p["stalled"] == 1)

        # 5. COXD_STALL_MINUTES=0 turns stall detection off
        os.environ["COXD_STALL_MINUTES"] = "0"
        p_off = _payload_at(now)
        check("COXD_STALL_MINUTES=0 disables stall detection",
              _row_of(p_off, "stall-test-1")["stalled"] is False and p_off["stalled"] == 0)

        # 6. COXD_STALL_MINUTES=10 flags a 15-min-old active task
        store.create_task("stall-test-7", "repo-test", "brief", "/tmp/wt-7")
        store.set_state("stall-test-7", "working")
        _set_all_event_ts("stall-test-7", now - 15 * 60)
        os.environ["COXD_STALL_MINUTES"] = "10"
        p_10 = _payload_at(now)
        r7 = _row_of(p_10, "stall-test-7")
        check("COXD_STALL_MINUTES=10 flags 15m old task",
              r7["stalled"] is True and r7["idle_minutes"] == 15)
        check("top-level stalled count updates with threshold (2 stalled)",
              p_10["stalled"] == 2)

        # 7. Invalid and negative env values fall back to 45
        for bad in ("abc", "-5", ""):
            os.environ["COXD_STALL_MINUTES"] = bad
            check(f"invalid env {bad!r} falls back to 45",
                  board._stall_minutes() == 45)
        os.environ.pop("COXD_STALL_MINUTES", None)
        check("unset env defaults to 45", board._stall_minutes() == 45)

        # 8. Rounding: 80.4 min -> 80, 80.6 min -> 81
        store.create_task("stall-test-8", "repo-test", "brief", "/tmp/wt-8")
        store.set_state("stall-test-8", "working")
        _set_all_event_ts("stall-test-8", now - 80.4 * 60)
        store.create_task("stall-test-9", "repo-test", "brief", "/tmp/wt-9")
        store.set_state("stall-test-9", "working")
        _set_all_event_ts("stall-test-9", now - 80.6 * 60)
        p_round = _payload_at(now)
        check("80.4 min rounds to 80", _row_of(p_round, "stall-test-8")["idle_minutes"] == 80)
        check("80.6 min rounds to 81", _row_of(p_round, "stall-test-9")["idle_minutes"] == 81)

        # 9. Boundary: just under threshold is not stalled; exactly at threshold is stalled
        store.create_task("stall-test-10", "repo-test", "brief", "/tmp/wt-10")
        store.set_state("stall-test-10", "working")
        _set_all_event_ts("stall-test-10", now - (45 * 60 - 1))
        store.create_task("stall-test-11", "repo-test", "brief", "/tmp/wt-11")
        store.set_state("stall-test-11", "working")
        _set_all_event_ts("stall-test-11", now - 45 * 60)
        p_bound = _payload_at(now)
        r10 = _row_of(p_bound, "stall-test-10")
        r11 = _row_of(p_bound, "stall-test-11")
        check("just under threshold (44m59s) is not stalled",
              r10["stalled"] is False and r10["idle_minutes"] is None)
        check("exactly at threshold (45m00s) is stalled with idle_minutes=45",
              r11["stalled"] is True and r11["idle_minutes"] == 45)

        # 10. store.last_event_ts returns max ts, and None when no events exist
        check("store.last_event_ts returns None for task with no events",
              store.last_event_ts("stall-test-missing") is None)
        with store._conn() as c:
            c.execute(
                "INSERT INTO events(task_id,ts,kind,data) VALUES(?,?,?,?)",
                ("stall-test-1", now - 10 * 60, "result", "{}"),
            )
        check("store.last_event_ts returns max ts across events",
              store.last_event_ts("stall-test-1") == now - 10 * 60)
        # Fallback when evs=[] uses store.last_event_ts
        t1 = store.get_task("stall-test-1")
        assert t1 is not None
        check("_stall_info with evs=[] uses store.last_event_ts (10m < 45m -> False)",
              board._stall_info(t1, [], now, False) == (False, None))
        # Fallback when no events at all uses task updated/created
        t_synth = {"id": "stall-test-noevs", "state": "working",
                   "updated": now - 50 * 60, "created": now - 60 * 60}
        check("_stall_info with no DB events falls back to updated/created",
              board._stall_info(t_synth, [], now, False) == (True, 50))
        # Archived active task is not stalled
        check("archived task is never stalled",
              board._stall_info(t_synth, [], now, True) == (False, None))

        # 11. HTML from GET / contains "No activity for" and id=pst
        client = TestClient(board.app, base_url="http://localhost:8791")
        html_resp = client.get("/")
        check("GET / returns 200 and contains 'No activity for' and id=pst",
              html_resp.status_code == 200
              and "No activity for" in html_resp.text
              and "id=pst" in html_resp.text)

        # 12. JS helpers (fmtIdle & filterCounts) when node is available
        node = shutil.which("node")
        if node:
            fmt_m = re.search(r"^function fmtIdle\(.*$", board._HTML, re.M)
            fc_m = re.search(r"^function filterCounts\(.*$", board._HTML, re.M)
            check("fmtIdle and filterCounts JS functions exist",
                  fmt_m is not None and fc_m is not None)
            if fmt_m and fc_m:
                js = (
                    fmt_m.group(0) + "\n" + fc_m.group(0) + "\n"
                    "const T=[{id:'a',lane:'claude',repo:'r',active:true,stalled:true},"
                    "{id:'b',lane:'agy',repo:'r',active:true,stalled:false}];\n"
                    "console.log(JSON.stringify(["
                    "fmtIdle(50),fmtIdle(80),fmtIdle(60),"
                    "filterCounts(T,{lane:'all',repos:[],archived:false}).stalled"
                    "]));"
                )
                out = subprocess.run([node, "-e", js], capture_output=True, text=True, check=True)
                check("fmtIdle and filterCounts behave as expected in node",
                      json.loads(out.stdout) == ["50m", "1h 20m", "1h", 1])
    finally:
        if prev_env is None:
            os.environ.pop("COXD_STALL_MINUTES", None)
        else:
            os.environ["COXD_STALL_MINUTES"] = prev_env


if __name__ == "__main__":
    test_stall_detection()
    print("FAILED" if fails else "all passed")
    sys.exit(1 if fails else 0)
