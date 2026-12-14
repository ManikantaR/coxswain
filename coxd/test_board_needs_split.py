"""Tests for splitting board 'needs you' into owner-action vs auto-retry tasks.

    cd coxd && python test_board_needs_split.py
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
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-board-needs-split-")
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import board  # noqa: E402
import store  # noqa: E402
import triage  # noqa: E402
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


def _payload_at(now: float, show_archived: bool = False) -> dict:
    orig_time = time.time
    time.time = lambda: now
    try:
        return board._tasks_payload(show_archived=show_archived)
    finally:
        time.time = orig_time


def _row_of(payload: dict, tid: str) -> dict:
    return next(r for r in payload["tasks"] if r["id"] == tid)


def test_triage_retry_in_s_and_due() -> None:
    now = 1_700_000_000.0
    retryable = next(k for k, v in triage.TRIAGE.items() if v["retry"])
    non_retryable = next(k for k, v in triage.TRIAGE.items() if not v["retry"])

    t_pending = {
        "id": "split-unit-1",
        "state": "needs_human",
        "reason": retryable,
        "pr_url": None,
        "updated": now - 180,
    }
    evs_3m = [{"kind": "state", "ts": now - 180, "data": {"state": "needs_human"}}]
    got_3m = triage.retry_in_s(t_pending, now, evs_3m)
    expected_3m = triage.RETRY_DELAY_S - 180
    check(
        "triage.retry_in_s returns remaining seconds (~420s after 3m)",
        isinstance(got_3m, int) and got_3m == expected_3m,
    )
    check("triage.due is False before RETRY_DELAY_S", triage.due(t_pending, now, evs_3m) is False)

    evs_overdue = [
        {
            "kind": "state",
            "ts": now - (triage.RETRY_DELAY_S + 120),
            "data": {"state": "needs_human"},
        }
    ]
    got_overdue = triage.retry_in_s(t_pending, now, evs_overdue)
    check("triage.retry_in_s clamps overdue tasks to 1", got_overdue == 1)
    check(
        "triage.due is True once RETRY_DELAY_S elapsed",
        triage.due(t_pending, now, evs_overdue) is True,
    )

    evs_exact = [
        {"kind": "state", "ts": now - triage.RETRY_DELAY_S, "data": {"state": "needs_human"}}
    ]
    check(
        "triage.due is True at exact RETRY_DELAY_S boundary",
        triage.due(t_pending, now, evs_exact) is True,
    )
    check(
        "triage.retry_in_s clamps exact boundary to 1",
        triage.retry_in_s(t_pending, now, evs_exact) == 1,
    )

    evs_retried = evs_3m + [{"kind": triage.AUTO_RETRY_EVENT, "ts": now - 60, "data": {}}]
    check(
        "triage.retry_in_s returns None after auto-retry event",
        triage.retry_in_s(t_pending, now, evs_retried) is None,
    )
    check(
        "triage.due returns False after auto-retry event",
        triage.due(t_pending, now, evs_retried) is False,
    )

    t_non_retry = dict(t_pending, reason=non_retryable)
    check(
        "triage.retry_in_s returns None for non-retryable reason",
        triage.retry_in_s(t_non_retry, now, evs_3m) is None,
    )
    t_with_pr = dict(t_pending, pr_url="https://example.invalid/pr/1")
    check(
        "triage.retry_in_s returns None when pr_url is set",
        triage.retry_in_s(t_with_pr, now, evs_3m) is None,
    )
    t_working = dict(t_pending, state="working")
    check(
        "triage.retry_in_s returns None for non-needs_human state",
        triage.retry_in_s(t_working, now, evs_3m) is None,
    )
    # Fallback to task["updated"] when there are no state events
    got_fallback = triage.retry_in_s(t_pending, now, [])
    check(
        "triage.retry_in_s falls back to task['updated'] when no state events",
        got_fallback == expected_3m,
    )


def test_board_needs_split() -> None:
    now = 1_700_000_000.0
    retryable = next(k for k, v in triage.TRIAGE.items() if v["retry"])
    non_retryable = next(k for k, v in triage.TRIAGE.items() if not v["retry"])

    _clear_store()

    # 1. Retryable needs_human, entered 3 min ago -> auto-retry, retry_in_s ~ 420
    store.create_task("split-test-1", "repo-test", "brief", "/tmp/wt-1")
    store.set_state("split-test-1", "needs_human", retryable)
    _set_all_event_ts("split-test-1", now - 180)

    # 2. Retryable needs_human, overdue (now - entered > RETRY_DELAY_S) -> auto-retry, retry_in_s>=1
    store.create_task("split-test-2", "repo-test", "brief", "/tmp/wt-2")
    store.set_state("split-test-2", "needs_human", retryable)
    _set_all_event_ts("split-test-2", now - (triage.RETRY_DELAY_S + 90))

    # 3. Retryable needs_human, already retried (AUTO_RETRY_EVENT present) -> owner, retry_in_s None
    store.create_task("split-test-3", "repo-test", "brief", "/tmp/wt-3")
    store.set_state("split-test-3", "needs_human", retryable)
    store.append_event("split-test-3", triage.AUTO_RETRY_EVENT, {})
    _set_all_event_ts("split-test-3", now - 180)

    # 4. Non-retryable reason -> owner, retry_in_s None
    store.create_task("split-test-4", "repo-test", "brief", "/tmp/wt-4")
    store.set_state("split-test-4", "needs_human", non_retryable)
    _set_all_event_ts("split-test-4", now - 180)

    # 5. Unknown reason falling back to _GENERIC -> owner, retry_in_s None
    store.create_task("split-test-5", "repo-test", "brief", "/tmp/wt-5")
    store.set_state("split-test-5", "needs_human", "unknown-reason-xyz")
    _set_all_event_ts("split-test-5", now - 180)

    # 6. Retryable reason but pr_url is set -> owner, retry_in_s None
    store.create_task("split-test-6", "repo-test", "brief", "/tmp/wt-6")
    store.set_pr_url("split-test-6", "https://example.invalid/repo-test/pull/42")
    store.set_state("split-test-6", "needs_human", retryable)
    _set_all_event_ts("split-test-6", now - 180)

    # 7. Non-needs_human active task -> needs_kind None, retry_in_s None
    store.create_task("split-test-7", "repo-test", "brief", "/tmp/wt-7")
    store.set_state("split-test-7", "working")
    _set_all_event_ts("split-test-7", now - 60)

    # 8. Non-needs_human pr_ready task -> needs_kind None, counts in needs_owner
    store.create_task("split-test-8", "repo-test", "brief", "/tmp/wt-8")
    store.set_state("split-test-8", "pr_ready")
    _set_all_event_ts("split-test-8", now - 60)

    # 9. Archived retryable needs_human task -> excluded from active counts, needs_kind None
    store.create_task("split-test-9", "repo-test", "brief", "/tmp/wt-9")
    store.set_state("split-test-9", "needs_human", retryable)
    _set_all_event_ts("split-test-9", now - 180)
    store.archive_task("split-test-9")

    p = _payload_at(now)
    r1 = _row_of(p, "split-test-1")
    r2 = _row_of(p, "split-test-2")
    r3 = _row_of(p, "split-test-3")
    r4 = _row_of(p, "split-test-4")
    r5 = _row_of(p, "split-test-5")
    r6 = _row_of(p, "split-test-6")
    r7 = _row_of(p, "split-test-7")
    r8 = _row_of(p, "split-test-8")

    expected_wait = triage.RETRY_DELAY_S - 180
    check(
        "retryable needs_human 3m old -> auto-retry with retry_in_s in (0, RETRY_DELAY_S]",
        r1["needs_kind"] == "auto-retry"
        and isinstance(r1["retry_in_s"], int)
        and 0 < r1["retry_in_s"] <= triage.RETRY_DELAY_S
        and r1["retry_in_s"] == expected_wait,
    )
    check(
        "overdue retryable needs_human -> auto-retry with retry_in_s >= 1",
        r2["needs_kind"] == "auto-retry"
        and isinstance(r2["retry_in_s"], int)
        and r2["retry_in_s"] >= 1,
    )
    check(
        "already retried needs_human -> owner and retry_in_s is None",
        r3["needs_kind"] == "owner" and r3["retry_in_s"] is None,
    )
    check(
        "non-retryable reason -> owner and retry_in_s is None",
        r4["needs_kind"] == "owner" and r4["retry_in_s"] is None,
    )
    check(
        "unknown reason -> owner and retry_in_s is None",
        r5["needs_kind"] == "owner" and r5["retry_in_s"] is None,
    )
    check(
        "needs_human with pr_url -> owner and retry_in_s is None",
        r6["needs_kind"] == "owner" and r6["retry_in_s"] is None,
    )
    check(
        "working task -> needs_kind is None and retry_in_s is None",
        r7["needs_kind"] is None and r7["retry_in_s"] is None,
    )
    check(
        "pr_ready task -> needs_kind is None and retry_in_s is None",
        r8["needs_kind"] is None and r8["retry_in_s"] is None and r8["needs_you"] is True,
    )

    p_all = _payload_at(now, show_archived=True)
    r9 = _row_of(p_all, "split-test-9")
    check(
        "archived needs_human -> needs_kind is None and retry_in_s is None",
        r9["archived"] is True and r9["needs_kind"] is None and r9["retry_in_s"] is None,
    )

    # Header counts:
    # auto-retry: split-test-1, split-test-2 => 2
    # needs_owner: split-test-3, split-test-4, split-test-5, split-test-6, split-test-8 => 5
    # needs_you: 7
    auto_retry_rows = sum(1 for r in p["tasks"] if r["needs_kind"] == "auto-retry")
    owner_rows = sum(
        1 for r in p["tasks"] if r["needs_you"] and r["needs_kind"] != "auto-retry"
    )
    check(
        "retrying_soon matches auto-retry row count (2)",
        p["retrying_soon"] == auto_retry_rows == 2,
    )
    check(
        "needs_owner matches non-auto-retry needs_you rows including pr_ready (5)",
        p["needs_owner"] == owner_rows == 5,
    )
    check(
        "needs_owner + retrying_soon == needs_you",
        p["needs_owner"] + p["retrying_soon"] == p["needs_you"] == 7,
    )

    # HTML checks via TestClient
    client = TestClient(board.app, base_url="http://localhost:8791")
    html_resp = client.get("/")
    check(
        "GET / contains Needs you:, Retrying soon:, id=pr, and Auto-retry in",
        html_resp.status_code == 200
        and "Needs you:" in html_resp.text
        and "Retrying soon:" in html_resp.text
        and "id=pr" in html_resp.text
        and "Auto-retry in" in html_resp.text,
    )

    # JS checks under node when available
    node = shutil.which("node")
    if node:
        fmt_m = re.search(r"^function fmtRetry\(.*$", board._HTML, re.M)
        fc_m = re.search(r"^function filterCounts\(.*$", board._HTML, re.M)
        ck_m = re.search(r"^function cardKey\(.*$", board._HTML, re.M)
        check(
            "fmtRetry, filterCounts, and cardKey JS functions exist",
            fmt_m is not None and fc_m is not None and ck_m is not None,
        )
        if fmt_m and fc_m and ck_m:
            js = (
                fmt_m.group(0)
                + "\n"
                + fc_m.group(0)
                + "\n"
                + ck_m.group(0)
                + "\n"
                "const T=["
                "{id:'split-test-1',lane:'claude',repo:'repo-test',needs_you:true,"
                "needs_kind:'auto-retry',retry_in_s:420},"
                "{id:'split-test-2',lane:'claude',repo:'repo-test',needs_you:true,"
                "needs_kind:'owner',retry_in_s:null},"
                "{id:'split-test-3',lane:'agy',repo:'repo-test',needs_you:true,"
                "needs_kind:null,retry_in_s:null},"
                "{id:'split-test-4',lane:'claude',repo:'repo-test',needs_you:false,"
                "active:true,needs_kind:null,retry_in_s:null}"
                "];\n"
                "const C=filterCounts(T,{lane:'all',repos:[],archived:false});\n"
                "const kA=cardKey(T[0]), kB=cardKey(Object.assign({},T[0],{retry_in_s:300}));\n"
                "const kC=cardKey(Object.assign({},T[0],{needs_kind:'owner',retry_in_s:null}));\n"
                "console.log(JSON.stringify({"
                "f420:fmtRetry(420),f60:fmtRetry(60),f59:fmtRetry(59),f1:fmtRetry(1),"
                "needs_you:C.needs_you,needs_owner:C.needs_owner,retrying_soon:C.retrying_soon,"
                "kDiffMin:kA!==kB,kDiffKind:kA!==kC"
                "}));"
            )
            out = subprocess.run([node, "-e", js], capture_output=True, text=True, check=True)
            res = json.loads(out.stdout)
            check(
                "fmtRetry, filterCounts, and cardKey behave as expected in node",
                res
                == {
                    "f420": "7m",
                    "f60": "1m",
                    "f59": "59s",
                    "f1": "1s",
                    "needs_you": 3,
                    "needs_owner": 2,
                    "retrying_soon": 1,
                    "kDiffMin": True,
                    "kDiffKind": True,
                },
            )


if __name__ == "__main__":
    test_triage_retry_in_s_and_due()
    test_board_needs_split()
    print("FAILED" if fails else "all passed")
    sys.exit(1 if fails else 0)
