"""Board Hold / Continue: the `on_hold` state, the two endpoints, and that a held task is inert.

    cd coxd && python -m pytest test_hold_continue.py -q
(invented ids only; no network calls.)
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-hold-"))
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)
os.environ["COXD_GIT_NAME"] = "Test Bot"
os.environ["COXD_GIT_EMAIL"] = "bot@example.invalid"

import autoarchive  # noqa: E402
import board  # noqa: E402
import intake  # noqa: E402
import loop  # noqa: E402
import quota  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402
import wip  # noqa: E402


@pytest.fixture(autouse=True)
def _no_worker_user_sandbox(monkeypatch):
    """Run git as the test user: wip's sandbox.wrap would setpriv to the worker account."""
    monkeypatch.setattr(wip.sandbox, "wrap", lambda cmd: list(cmd))


class _Req:
    def __init__(self, tid):
        self.path_params = {"tid": tid}


def _call(fn, tid):
    r = asyncio.run(fn(_Req(tid)))
    return r.status_code, json.loads(r.body)


def hold(tid):
    return _call(board.api_task_hold, tid)


def cont(tid):
    return _call(board.api_task_continue, tid)


def mk(state="queued", reason=None, session=None, brief="brief", worktree="/wt-test"):
    tid = "task-test-" + uuid.uuid4().hex[:8]
    store.create_task(tid, "repo-test", brief, worktree)
    if session:
        store.set_session(tid, session)
    if state != "queued" or reason:
        store.set_state(tid, state, reason)
    return tid


def st(tid):
    t = store.get_task(tid)
    return t["state"], t["reason"]


# ---- hold from each allowed state -----------------------------------------------------

def test_hold_from_queued_remembers_reason():
    tid = mk("queued", board.HUMAN_RESUME, session="s1")
    assert hold(tid)[0] == 200
    assert st(tid)[0] == "on_hold"
    info = store.held_info(tid)
    assert info["from_state"] == "queued" and info["from_reason"] == board.HUMAN_RESUME


def test_hold_from_needs_human_and_quota():
    tid = mk("needs_human", "ci-red")
    assert hold(tid)[0] == 200 and st(tid)[0] == "on_hold"
    assert store.held_info(tid)["from_reason"] == "ci-red"
    tq = mk("waiting_quota", "usage limit")
    store.set_resume_at(tq, time.time() - 5)
    assert hold(tq)[0] == 200
    assert store.get_task(tq)["resume_at"] is None
    assert tq not in quota.release_due("auto-retry")
    assert st(tq)[0] == "on_hold"


@pytest.mark.parametrize("state,code", [
    ("waiting_agy", 400), ("pr_ready", 400), ("landed", 400), ("failed", 400),
    ("on_hold", 400), ("needs_choice", 400),
])
def test_hold_refused(state, code):
    tid = mk("queued")
    store.set_state(tid, state, None)
    c, body = hold(tid)
    assert c == code and body["error"] and "state '" not in body["error"]  # plain wording
    assert st(tid)[0] == state


def test_hold_unknown_task_404():
    assert hold("task-test-nope")[0] == 404
    assert cont("task-test-nope")[0] == 404


def test_continue_refused_when_not_held():
    for state in ("queued", "working", "needs_human", "pr_ready", "landed"):
        tid = mk("queued")
        store.set_state(tid, state, None)
        c, body = cont(tid)
        assert c == 400 and "not on hold" in body["error"]
        assert st(tid)[0] == state


# ---- continue back to where it came from ----------------------------------------------

def test_continue_queued_keeps_reason_and_note():
    tid = mk("queued", board.HUMAN_RESUME, session="s1")
    store.append_event(tid, "resume-request", {"note": "try the other way"})
    hold(tid)
    assert cont(tid)[0] == 200
    assert st(tid) == ("queued", board.HUMAN_RESUME)
    assert supervisor._latest_resume_note(tid) == "try the other way"


def test_continue_needs_human_restores_reason():
    tid = mk("needs_human", "ci-red")
    hold(tid)
    assert cont(tid)[0] == 200
    assert st(tid) == ("needs_human", "ci-red")


def test_continue_waiting_quota_respects_reset():
    tid = mk("waiting_quota", "usage limit")
    future = time.time() + 3600
    store.set_resume_at(tid, future)
    hold(tid)
    assert cont(tid)[0] == 200
    t = store.get_task(tid)
    assert t["state"] == "waiting_quota" and abs(t["resume_at"] - future) < 1
    # a reset time that has passed while held: released on the next normal pass
    t2 = mk("waiting_quota", "usage limit")
    store.set_resume_at(t2, time.time() - 100)
    hold(t2)
    cont(t2)
    assert store.get_task(t2)["resume_at"] <= time.time()


def test_continue_from_running_with_session_resumes_same_session():
    tid = mk("working", session="sess-keep")
    store.hold_task(tid, ("working",))
    assert cont(tid)[0] == 200
    assert st(tid) == ("queued", board.HUMAN_RESUME)
    assert store.get_task(tid)["session_id"] == "sess-keep"
    assert "WIP" in supervisor._latest_resume_note(tid) or "git status" in \
        supervisor._latest_resume_note(tid)


def test_continue_from_running_without_session_is_fresh():
    tid = mk("provisioning")
    store.hold_task(tid, ("provisioning",))
    assert cont(tid)[0] == 200
    assert st(tid) == ("queued", None)


# ---- races ----------------------------------------------------------------------------

def test_hold_racing_dispatch_never_both(monkeypatch):
    # The supervisor claims the task between the API's read and its hold.
    tid = mk("queued")
    real = store.hold_task

    def claim_first(task_id, states, extra=None):
        assert store.cas_state(task_id, "queued", "working")
        return real(task_id, states, extra)

    monkeypatch.setattr(store, "hold_task", claim_first)
    c, body = hold(tid)
    assert c == 409 and "already started" in body["error"]
    assert st(tid)[0] == "working"


def test_dispatch_after_hold_loses():
    tid = mk("queued")
    assert hold(tid)[0] == 200
    assert store.cas_state(tid, "queued", "working") is False
    assert st(tid)[0] == "on_hold"


def test_hold_running_but_not_cancellable_is_409():
    tid = mk("working")
    c, _ = hold(tid)
    assert c == 409
    assert tid not in supervisor._hold_requests and st(tid)[0] == "working"


# ---- a held task is inert ---------------------------------------------------------------

def test_held_not_started_by_supervisor_quota_restart_or_retry(monkeypatch):
    tq = mk("waiting_quota", "usage limit")
    store.set_resume_at(tq, time.time() - 10)
    tn = mk("needs_human", "transient")
    tw = mk("queued")
    for t in (tq, tn, tw):
        assert hold(t)[0] == 200
    assert tq not in [t["id"] for t in store.waiting_quota_tasks()]  # blocked_until ignores it
    assert tq not in quota.release_due("auto-retry")
    started = []

    def fake_run_one(*a, **k):
        started.append(a)
        return asyncio.sleep(0)

    monkeypatch.setattr(supervisor, "_run_one", fake_run_one)
    supervisor._running.clear()
    asyncio.run(supervisor._runner_tick(5, "m", "m", "low"))
    supervisor._reclaim_orphans()
    supervisor._auto_retry_scan("m", "m", "low", concurrency=5)
    assert not [a for a in started if a and a[0] in (tq, tn, tw)]
    assert not [k for k in supervisor._running if k in (tq, tn, tw)]
    for t in (tq, tn, tw):
        assert st(t)[0] == "on_hold"


def test_held_not_archived_or_pruned():
    tid = mk("queued")
    hold(tid)
    old = time.time() - 400 * 86400
    import sqlite3
    c = sqlite3.connect(store.db_path())
    c.execute("UPDATE tasks SET updated=?, created=? WHERE id=?", (old, old, tid))
    c.commit()
    c.close()
    assert not store.is_archived(store.get_task(tid))
    assert tid not in autoarchive.sweep(now=time.time())
    assert st(tid)[0] == "on_hold"


def test_held_task_blocks_second_task_from_label_intake(monkeypatch):
    url = "https://example.invalid/o/r/issues/7"
    tid = mk("queued", brief=f"title\n\nbody\n\nGitHub issue: {url}")
    hold(tid)
    assert intake._has_task(url)
    dispatched = []
    monkeypatch.setattr(intake.ci_triage, "repo_slug", lambda p: "o/r")
    monkeypatch.setattr(intake, "_json", lambda *a, **k: [{
        "number": 7, "title": "title", "body": "body", "url": url, "createdAt": "2026-01-01",
        "labels": [{"name": intake.READY}]}])
    monkeypatch.setattr(intake, "_ensure_labels", lambda slug: None)
    monkeypatch.setattr(intake.dispatch, "dispatch", lambda *a, **k: dispatched.append(a))
    assert intake._process_repo("repo-test", "/nowhere") == 0
    assert dispatched == []


def test_held_task_sends_no_alert(monkeypatch):
    alerts = []
    monkeypatch.setattr(loop, "_alert_needs_human", lambda t: alerts.append(t))
    tid = mk("needs_human", "ci-red")
    hold(tid)
    assert alerts == []


def test_restart_leaves_held_tasks_held():
    ids = [mk("queued"), mk("needs_human", "x"), mk("waiting_quota", "usage limit"),
           mk("working", session="s")]
    for t in ids[:3]:
        hold(t)
    store.hold_task(ids[3], ("working",))
    # a "restart": fresh reclaim pass over the same database
    supervisor._reclaim_orphans()
    assert all(st(t)[0] == "on_hold" for t in ids)


# ---- running hold keeps work ---------------------------------------------------------------

def _git(cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout


def _repo(tmp_path):
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(wt, "init", "-q")
    _git(wt, "-c", "user.name=a", "-c", "user.email=a@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "base")
    return wt


def test_commit_wip_keeps_uncommitted_work_locally(tmp_path):
    wt = _repo(tmp_path)
    (wt / "new.txt").write_text("work in progress")
    ok, detail = wip.commit_wip(wt, wt)
    assert ok and detail == "committed"
    assert "WIP" in _git(wt, "log", "-1", "--format=%s")
    assert _git(wt, "status", "--porcelain").strip() == ""
    assert _git(wt, "remote").strip() == ""  # nothing was pushed anywhere
    assert wip.commit_wip(wt, wt) == (True, "nothing to commit")


def test_commit_wip_failure_leaves_files(tmp_path, monkeypatch):
    wt = _repo(tmp_path)
    (wt / "keep.txt").write_text("keep me")
    monkeypatch.setattr(wip.gitident, "identity", lambda p: None)
    ok, detail = wip.commit_wip(wt, wt)
    assert not ok and detail == "no git identity"
    assert (wt / "keep.txt").read_text() == "keep me"
    assert wip.commit_wip(tmp_path / "missing", wt)[0] is False


def _hold_running(tmp_path, monkeypatch, wt_ok=True):
    wt = _repo(tmp_path)
    (wt / "wip.txt").write_text("half done")
    tid = mk("working", session="sess-1", worktree=str(wt))
    t = store.get_task(tid)

    async def fake_run_task(task_id, *a, **k):
        await asyncio.sleep(30)

    monkeypatch.setattr(loop, "run_task", fake_run_task)
    if not wt_ok:
        monkeypatch.setattr(wip.gitident, "identity", lambda p: None)

    async def go():
        supervisor._running[tid] = asyncio.create_task(supervisor._run_one(tid, "m", "m", "low"))
        await asyncio.sleep(0.05)
        r = await board.api_task_hold(_Req(tid))
        await asyncio.wait_for(asyncio.gather(supervisor._running[tid]), 5)
        return r.status_code

    code = asyncio.run(go())
    supervisor._running.pop(tid, None)
    return tid, wt, code, t


def test_hold_running_commits_wip_and_continue_resumes_session(tmp_path, monkeypatch):
    alerts = []
    monkeypatch.setattr(loop, "_alert_needs_human", lambda t: alerts.append(t))
    tid, wt, code, _ = _hold_running(tmp_path, monkeypatch)
    assert code == 200 and st(tid)[0] == "on_hold" and alerts == []
    assert "WIP" in _git(wt, "log", "-1", "--format=%s")
    assert any(e["kind"] == "held-wip" for e in store.events(tid))
    assert cont(tid)[0] == 200
    assert st(tid) == ("queued", board.HUMAN_RESUME)
    assert store.get_task(tid)["session_id"] == "sess-1"


def test_hold_running_still_holds_when_wip_commit_fails(tmp_path, monkeypatch):
    tid, wt, code, _ = _hold_running(tmp_path, monkeypatch, wt_ok=False)
    assert code == 200 and st(tid)[0] == "on_hold"
    assert (wt / "wip.txt").read_text() == "half done"
    assert any(e["kind"] == "info" and "WIP commit failed" in e["data"].get("note", "")
               for e in store.events(tid))
    assert "wip_failed" in store.held_info(tid)


def test_stop_unchanged():
    tid = mk("queued")
    c, _ = _call(board.api_task_stop, tid)
    assert c == 200 and st(tid) == ("failed", "stopped-while-queued")


# ---- board page / payload -------------------------------------------------------------------

def test_board_page_has_hold_ui():
    html = board.PAGE if hasattr(board, "PAGE") else ""
    if not html:
        from starlette.testclient import TestClient
        html = TestClient(board.app, base_url="http://localhost:8791").get("/").text
    for needle in ("'On hold'", "class=\"gbtn hdb\"", "pbtn cnb", "/hold'", "/continue'",
                   "on_hold:['b-warn'"):
        assert needle in html, needle


def test_tasks_payload_marks_held():
    from starlette.testclient import TestClient
    tid = mk("queued")
    hold(tid)
    r = TestClient(board.app, base_url="http://localhost:8791").get("/api/tasks")
    row = next(t for t in r.json()["tasks"] if t["id"] == tid)
    assert row["held"] is True and row["state"] == "on_hold"
    assert row["needs_you"] is False and row["active"] is False
    assert "on hold" in row["status_text"].lower()
