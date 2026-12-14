"""Tests for sweeping closed waiting_agy cards and stopping/archiving waiting_agy.

    cd coxd && python test_agy_closed_sweep.py
(invented data only; gh and branch cleanup stubbed.)
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-closed-sweep-")
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import agy_handoff  # noqa: E402
import board  # noqa: E402
import ci_triage  # noqa: E402
import notify  # noqa: E402
import store  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


@contextmanager
def _patch(obj, attr: str, value):
    old = getattr(obj, attr)
    setattr(obj, attr, value)
    try:
        yield
    finally:
        setattr(obj, attr, old)


def _brief(issue: int, title: str = "Fix widget") -> str:
    return f"{title}\n\nGitHub issue: https://github.com/example/repo-test/issues/{issue}\n"


def _mk_waiting(tid: str, issue: int, *, files: list[str] | None = None) -> None:
    store.create_task(
        tid,
        "repo-test",
        _brief(issue),
        f"/tmp/wt-{tid}",
        repo_path="/tmp/repo-test",
        intent="Fix widget",
        lane="agy-handoff",
    )
    store.append_event(tid, "plan", {"round": 1, "files": files or ["a.py"]})
    store.set_state(tid, "waiting_agy", f"run agy-next {tid}")


def _mk_queued(tid: str, issue: int) -> None:
    store.create_task(
        tid,
        "repo-test",
        _brief(issue),
        f"/tmp/wt-{tid}",
        repo_path="/tmp/repo-test",
        intent="Fix widget",
        lane="agy-handoff",
    )


def _reset() -> None:
    with store._conn() as c:
        c.execute("DELETE FROM events")
        c.execute("DELETE FROM tasks")
    board._reset_agy_queue_cache()
    agy_handoff._PR_FILES_CACHE.clear()
    agy_handoff._ISSUE_LABEL_CACHE.clear()
    agy_handoff._ISSUE_STATE_CACHE.clear()


notify.notify_async = lambda *a, **k: None


# --- 1. Closed issue sweep + closing PR + /api/agy/queue exclusion --------------------
_reset()
_mk_waiting("task-test-1", 101, files=["coxd/a.py"])
_mk_waiting("task-test-2", 102, files=["coxd/b.py"])

cleaned: list[str] = []


def fake_delete_branch(task: dict) -> str:
    cleaned.append(task["id"])
    return "deleted"


def fake_gh(args: list[str], timeout: float = 10.0) -> tuple[int, str]:
    if args[:2] == ["pr", "list"]:
        return 0, json.dumps([])
    if args[:2] == ["issue", "view"]:
        if "closedByPullRequestsReferences" in args:
            return 0, json.dumps({"closedByPullRequestsReferences": [{"number": 420}]})
        return 0, json.dumps({"labels": []})
    return 1, ""


states = {("example/repo-test", 101): "CLOSED", ("example/repo-test", 102): "OPEN"}

with (
    _patch(agy_handoff, "issue_state", lambda slug, num: states.get((slug, num))),
    _patch(agy_handoff, "_gh", fake_gh),
    _patch(agy_handoff, "delete_handoff_branch", fake_delete_branch),
    _patch(ci_triage, "repo_slug", lambda _p: "example/repo-test"),
):
    client = TestClient(board.app, base_url="http://localhost:8791")
    agy_handoff.refresh_queue_cache()  # the supervisor loop sweeps; GET only reads the cache
    resp = client.get("/api/agy/queue")

check("/api/agy/queue ok after sweep", resp.status_code == 200)
q_ids = [r["id"] for r in resp.json()["queue"]]
check("closed issue excluded from /api/agy/queue", "task-test-1" not in q_ids)
check("open issue remains in /api/agy/queue", q_ids == ["task-test-2"])

t1 = store.get_task("task-test-1")
evs1 = [e for e in store.events("task-test-1") if e["kind"] == "superseded"]
check(
    "closed task is failed/superseded and archived",
    t1 is not None and t1["state"] == "failed" and t1["reason"] == "superseded"
    and bool(t1["archived_at"]),
)
check(
    "superseded event records issue-closed and closing PR",
    len(evs1) == 1 and evs1[0]["data"] == {"reason": "issue-closed", "by": "PR#420"},
)
check("branch cleanup called for closed task", cleaned == ["task-test-1"])

t2 = store.get_task("task-test-2")
check(
    "open task unchanged",
    t2 is not None and t2["state"] == "waiting_agy" and not t2["archived_at"],
)
all_payload = board._tasks_payload(show_archived=True)
row1 = next(r for r in all_payload["tasks"] if r["id"] == "task-test-1")
check("status_text mentions closing PR", "PR#420" in row1["status_text"])


# --- 2. Lookup failure leaves waiting_agy unchanged -----------------------------------
_reset()
_mk_waiting("task-test-3", 103)
cleaned.clear()
with (
    _patch(agy_handoff, "issue_state", lambda _s, _n: None),
    _patch(agy_handoff, "delete_handoff_branch", fake_delete_branch),
):
    retired = agy_handoff.sweep_closed_waiting()
t3 = store.get_task("task-test-3")
check("lookup failure returns no retired ids", retired == [])
check(
    "lookup failure leaves task waiting_agy",
    t3 is not None and t3["state"] == "waiting_agy" and not t3["archived_at"] and not cleaned,
)


# --- 3. agy-active task is not swept --------------------------------------------------
_reset()
_mk_waiting("task-test-4", 104)
store.append_event("task-test-4", "agy-status", {"step": 2, "action": "editing"})
cleaned.clear()
with (
    _patch(agy_handoff, "issue_state", lambda _s, _n: "CLOSED"),
    _patch(agy_handoff, "delete_handoff_branch", fake_delete_branch),
):
    retired_active = agy_handoff.sweep_closed_waiting()
t4 = store.get_task("task-test-4")
check("agy-active task not swept", retired_active == [])
check(
    "agy-active task stays waiting_agy",
    t4 is not None and t4["state"] == "waiting_agy" and not t4["archived_at"] and not cleaned,
)

# Verify notify_queue triggers sweep_closed_waiting before queue_inputs
_reset()
_mk_waiting("task-test-5", 105)
cleaned.clear()
with (
    _patch(agy_handoff, "issue_state", lambda _s, _n: "CLOSED"),
    _patch(agy_handoff, "_gh", lambda *_a, **_k: (1, "")),
    _patch(agy_handoff, "delete_handoff_branch", fake_delete_branch),
    _patch(agy_handoff, "queue_inputs", lambda: (store.list_tasks(), {}, {}, {})),
):
    agy_handoff.notify_queue(now=time.time())
t5 = store.get_task("task-test-5")
check(
    "notify_queue runs sweep_closed_waiting",
    t5 is not None and t5["state"] == "failed" and t5["reason"] == "superseded",
)


# --- 4. closing_pr failure yields None without raising --------------------------------
for label, stub in (
    ("non-zero exit", lambda _a, timeout=10.0: (1, "")),
    ("invalid json", lambda _a, timeout=10.0: (0, "{bad")),
    (
        "empty refs",
        lambda _a, timeout=10.0: (0, json.dumps({"closedByPullRequestsReferences": []})),
    ),
    ("raises exception", lambda _a, timeout=10.0: (_ for _ in ()).throw(RuntimeError("boom"))),
):
    with _patch(agy_handoff, "_gh", stub):
        res = agy_handoff.closing_pr("example/repo-test", 106)
        check(f"closing_pr {label} -> None", res is None)

_reset()
_mk_waiting("task-test-6", 106)
cleaned.clear()
with (
    _patch(agy_handoff, "issue_state", lambda _s, _n: "CLOSED"),
    _patch(agy_handoff, "_gh", lambda *_a, **_k: (1, "")),
    _patch(agy_handoff, "delete_handoff_branch", fake_delete_branch),
):
    retired_fail_pr = agy_handoff.sweep_closed_waiting()
evs6 = [e for e in store.events("task-test-6") if e["kind"] == "superseded"]
check(
    "closing-PR failure yields by=None without raising",
    retired_fail_pr == ["task-test-6"] and len(evs6) == 1 and evs6[0]["data"]["by"] is None,
)


# --- 5. Stop & archive from waiting_agy + queued/pr_ready regression ------------------
_reset()
_mk_waiting("task-test-wait-stop", 201)
_mk_waiting("task-test-wait-arch", 202)
_mk_queued("task-test-q-stop", 203)
_mk_queued("task-test-q-arch", 204)
store.create_task(
    "task-test-pr", "repo-test", _brief(205), "/tmp/wt-pr", repo_path="/tmp/repo-test",
)
store.set_state("task-test-pr", "pr_ready")

cleaned.clear()
with _patch(agy_handoff, "delete_handoff_branch", fake_delete_branch):
    client = TestClient(board.app, base_url="http://localhost:8791")
    payload = board._tasks_payload()
    by_id = {r["id"]: r for r in payload["tasks"]}
    check("waiting_agy tile is archivable", by_id["task-test-wait-arch"]["archivable"] is True)

    r_ws = client.post("/api/task/task-test-wait-stop/stop")
    r_wa = client.post("/api/task/task-test-wait-arch/archive")
    r_qs = client.post("/api/task/task-test-q-stop/stop")
    r_qa = client.post("/api/task/task-test-q-arch/archive")
    r_ps = client.post("/api/task/task-test-pr/stop")
    r_pa = client.post("/api/task/task-test-pr/archive")

ws = store.get_task("task-test-wait-stop")
wa = store.get_task("task-test-wait-arch")
qs = store.get_task("task-test-q-stop")
qa = store.get_task("task-test-q-arch")

check(
    "POST /stop from waiting_agy ok + archived + branch cleaned",
    r_ws.status_code == 200 and r_ws.json().get("ok") is True
    and ws is not None and ws["state"] == "failed"
    and ws["reason"] == "stopped-while-waiting" and bool(ws["archived_at"])
    and "task-test-wait-stop" in cleaned,
)
check(
    "POST /archive from waiting_agy ok + archived + branch cleaned",
    r_wa.status_code == 200 and r_wa.json().get("ok") is True
    and wa is not None and wa["state"] == "failed"
    and wa["reason"] == "archived-while-waiting" and bool(wa["archived_at"])
    and "task-test-wait-arch" in cleaned,
)
check(
    "regression: POST /stop from queued ok",
    r_qs.status_code == 200 and qs is not None
    and qs["state"] == "failed" and qs["reason"] == "stopped-while-queued"
    and bool(qs["archived_at"]),
)
check(
    "regression: POST /archive from queued ok",
    r_qa.status_code == 200 and qa is not None
    and qa["state"] == "failed" and qa["reason"] == "archived-while-queued"
    and bool(qa["archived_at"]),
)
check(
    "regression: stop and archive from pr_ready still refused",
    r_ps.status_code == 400 and r_pa.status_code == 400,
)
check(
    "reason sentences defined for waiting stop/archive",
    "stopped-while-waiting" in board.REASON_SENTENCES
    and "archived-while-waiting" in board.REASON_SENTENCES,
)

# CAS conflict returns 409 if task left waiting_agy concurrently
_reset()
_mk_waiting("task-test-race", 206)
with (
    _patch(store, "dequeue_task", lambda _tid, _r: False),
    _patch(agy_handoff, "delete_handoff_branch", fake_delete_branch),
):
    client = TestClient(board.app, base_url="http://localhost:8791")
    r_race_stop = client.post("/api/task/task-test-race/stop")
    r_race_arch = client.post("/api/task/task-test-race/archive")
check(
    "CAS failure on waiting_agy stop/archive returns 409",
    r_race_stop.status_code == 409 and r_race_arch.status_code == 409,
)

# Board HTML confirmation wording differs for waiting_agy vs active tasks
client = TestClient(board.app, base_url="http://localhost:8791")
r_html = client.get("/")
html_body = r_html.text
check(
    "board HTML includes waiting_agy remove wording and keeps generic stop wording",
    r_html.status_code == 200
    and "Remove this agy card? Any commits already pushed stay on the branch." in html_body
    and "Remove card" in html_body
    and "Committed work is kept and you can resume with a note later." in html_body
    and "Stop task" in html_body,
)

# Active agy run blocks /stop and /archive with 409, leaving task & branch untouched
_reset()
_mk_waiting("task-test-agy-run-stop", 207)
_mk_waiting("task-test-agy-run-arch", 208)
store.append_event("task-test-agy-run-stop", "agy-status", {"step": 2, "action": "editing"})
store.append_event("task-test-agy-run-arch", "agy-status", {"step": 3, "action": "testing"})
cleaned.clear()
active_err = "agy is running this card on the owner's machine; stop it there first"
with _patch(agy_handoff, "delete_handoff_branch", fake_delete_branch):
    client = TestClient(board.app, base_url="http://localhost:8791")
    r_run_stop = client.post("/api/task/task-test-agy-run-stop/stop")
    r_run_arch = client.post("/api/task/task-test-agy-run-arch/archive")

t_run_stop = store.get_task("task-test-agy-run-stop")
t_run_arch = store.get_task("task-test-agy-run-arch")
check(
    "active agy run blocks POST /stop with 409 and leaves card intact",
    r_run_stop.status_code == 409
    and r_run_stop.json().get("error") == active_err
    and t_run_stop is not None
    and t_run_stop["state"] == "waiting_agy"
    and not t_run_stop["archived_at"]
    and "task-test-agy-run-stop" not in cleaned,
)
check(
    "active agy run blocks POST /archive with 409 and leaves card intact",
    r_run_arch.status_code == 409
    and r_run_arch.json().get("error") == active_err
    and t_run_arch is not None
    and t_run_arch["state"] == "waiting_agy"
    and not t_run_arch["archived_at"]
    and "task-test-agy-run-arch" not in cleaned,
)

# Stale agy-status (agy_active is False) still removes the card
_reset()
_mk_waiting("task-test-agy-stale-stop", 209)
_mk_waiting("task-test-agy-stale-arch", 210)
store.append_event("task-test-agy-stale-stop", "agy-status", {"step": 1, "action": "editing"})
store.append_event("task-test-agy-stale-arch", "agy-status", {"step": 1, "action": "editing"})
stale_ts = time.time() - agy_handoff.AGY_ACTIVE_WINDOW_S - 60.0
with store._conn() as c:
    for tid in ("task-test-agy-stale-stop", "task-test-agy-stale-arch"):
        c.execute("UPDATE events SET ts=? WHERE task_id=? AND kind='plan'", (stale_ts - 10.0, tid))
        c.execute("UPDATE events SET ts=? WHERE task_id=? AND kind='agy-status'", (stale_ts, tid))
check(
    "stale agy-status is not active",
    not agy_handoff.agy_active(store.events("task-test-agy-stale-stop"))
    and not agy_handoff.agy_active(store.events("task-test-agy-stale-arch")),
)
cleaned.clear()
with _patch(agy_handoff, "delete_handoff_branch", fake_delete_branch):
    client = TestClient(board.app, base_url="http://localhost:8791")
    r_stale_stop = client.post("/api/task/task-test-agy-stale-stop/stop")
    r_stale_arch = client.post("/api/task/task-test-agy-stale-arch/archive")

t_stale_stop = store.get_task("task-test-agy-stale-stop")
t_stale_arch = store.get_task("task-test-agy-stale-arch")
check(
    "stale agy-status allows POST /stop to remove card",
    r_stale_stop.status_code == 200
    and t_stale_stop is not None
    and t_stale_stop["state"] == "failed"
    and t_stale_stop["reason"] == "stopped-while-waiting"
    and bool(t_stale_stop["archived_at"])
    and "task-test-agy-stale-stop" in cleaned,
)
check(
    "stale agy-status allows POST /archive to remove card",
    r_stale_arch.status_code == 200
    and t_stale_arch is not None
    and t_stale_arch["state"] == "failed"
    and t_stale_arch["reason"] == "archived-while-waiting"
    and bool(t_stale_arch["archived_at"])
    and "task-test-agy-stale-arch" in cleaned,
)

# Queued cards are still removed even if events exist
_reset()
_mk_queued("task-test-q-ev-stop", 211)
_mk_queued("task-test-q-ev-arch", 212)
for tid in ("task-test-q-ev-stop", "task-test-q-ev-arch"):
    store.append_event(tid, "plan", {"round": 1, "files": ["a.py"]})
    store.append_event(tid, "agy-status", {"step": 1, "action": "editing"})
cleaned.clear()
with _patch(agy_handoff, "delete_handoff_branch", fake_delete_branch):
    client = TestClient(board.app, base_url="http://localhost:8791")
    r_qev_stop = client.post("/api/task/task-test-q-ev-stop/stop")
    r_qev_arch = client.post("/api/task/task-test-q-ev-arch/archive")

t_qev_stop = store.get_task("task-test-q-ev-stop")
t_qev_arch = store.get_task("task-test-q-ev-arch")
check(
    "queued card with events still removed by POST /stop",
    r_qev_stop.status_code == 200
    and t_qev_stop is not None
    and t_qev_stop["state"] == "failed"
    and t_qev_stop["reason"] == "stopped-while-queued"
    and bool(t_qev_stop["archived_at"])
    and "task-test-q-ev-stop" in cleaned,
)
check(
    "queued card with events still removed by POST /archive",
    r_qev_arch.status_code == 200
    and t_qev_arch is not None
    and t_qev_arch["state"] == "failed"
    and t_qev_arch["reason"] == "archived-while-queued"
    and bool(t_qev_arch["archived_at"])
    and "task-test-q-ev-arch" in cleaned,
)

print("FAILED" if fails else "all ok")
sys.exit(1 if fails else 0)
