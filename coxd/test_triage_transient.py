"""Transient coxd-error auto-retry tests.

Run: COXD_HOME=$(mktemp -d) python test_triage_transient.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-test-transient-")

import factory  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402
import triage  # noqa: E402


def _mk(
    tid: str,
    error: str | None = None,
    *,
    pr: str | None = None,
    session: str | None = "sess-test-1",
    repo: str = "example-repo",
) -> dict:
    store.create_task(tid, repo, "test brief", "/tmp/wt-test")
    if session:
        store.set_session(tid, session)
    if pr:
        store.set_pr_url(tid, pr)
    store.set_state(tid, "needs_human", "coxd-error")
    if error is not None:
        store.append_event(tid, "error", {"error": error})
    return store.get_task(tid)


def _state_ts(tid: str) -> float:
    return max(e["ts"] for e in store.events(tid) if e["kind"] == "state")


def _scan(later: float = 700):
    calls: list[tuple[str, str | None]] = []

    async def fake_resume(tid, wm, rm, eff, note=None, after_quota=False):
        calls.append((tid, note))

    orig = supervisor._run_one_resume
    supervisor._run_one_resume = fake_resume
    try:
        async def go():
            started = supervisor._auto_retry_scan("w", "r", "medium", now=time.time() + later)
            if supervisor._running:
                await asyncio.gather(*supervisor._running.values())
                supervisor._running.clear()
            return started

        return asyncio.run(go()), calls
    finally:
        supervisor._run_one_resume = orig


def run() -> None:
    # Static triage entry stays retry=False, with updated next_step copy.
    coxd_entry = triage.triage("coxd-error")
    assert coxd_entry["retry"] is False
    assert "retries once automatically if transient" in coxd_entry["next_step"]

    # 1. "database is locked": not due at 300s, boundary at exactly 600s, due at 700s.
    t1 = _mk("task-transient-1", "sqlite3.OperationalError: database is locked")
    entered = _state_ts("task-transient-1")
    assert triage.retry_pending(t1) is True
    assert triage.RETRY_TEXT in triage.next_step_line(t1)
    assert triage.due(t1, entered + 300) is False
    assert triage.due(t1, entered + 599.9) is False
    assert triage.due(t1, entered + 600) is True
    assert triage.due(t1, entered + 700) is True

    # Case-insensitive substring match.
    t1_case = _mk("task-transient-1b", "SQLITE: DATABASE IS LOCKED")
    assert triage.due(t1_case, _state_ts("task-transient-1b") + 600) is True
    store.set_state("task-transient-1b", "merged")

    # Scan respects the delay, then starts once and records auto-retry.
    assert _scan(300)[0] == []
    started, calls = _scan(700)
    assert started == ["task-transient-1"]
    assert len(calls) == 1 and calls[0][0] == "task-transient-1"
    assert "Automatic retry" in (calls[0][1] or "")
    assert any(e["kind"] == triage.AUTO_RETRY_EVENT for e in store.events("task-transient-1"))

    # 2. One-shot guard: a second transient coxd-error is never retried again.
    store.set_state("task-transient-1", "needs_human", "coxd-error")
    store.append_event("task-transient-1", "error", {"error": "database is locked"})
    t1_again = store.get_task("task-transient-1")
    assert triage.retry_pending(t1_again) is False
    assert triage.due(t1_again, _state_ts("task-transient-1") + 700) is False
    assert "retries once automatically if transient" in triage.next_step_line(t1_again)
    started, calls = _scan(700)
    assert started == [] and calls == []

    # 3. "Control request timeout: initialize": due and started by scan.
    t2 = _mk("task-transient-2", "Control request timeout: initialize")
    assert triage.retry_pending(t2) is True
    assert triage.RETRY_TEXT in triage.next_step_line(t2)
    assert triage.due(t2, _state_ts("task-transient-2") + 600) is True
    started, calls = _scan(700)
    assert started == ["task-transient-2"] and len(calls) == 1

    # 4. Other error text ("boom") and coxd-error with no error event: never due.
    t3 = _mk("task-transient-3", "boom")
    assert triage.retry_pending(t3) is False
    assert triage.due(t3, _state_ts("task-transient-3") + 700) is False
    assert triage.RETRY_TEXT not in triage.next_step_line(t3)

    t4 = _mk("task-transient-4", None)
    assert triage.retry_pending(t4) is False
    assert triage.due(t4, _state_ts("task-transient-4") + 700) is False

    started, calls = _scan(700)
    assert started == [] and calls == []

    # 5. Newest error event decides.
    t5 = _mk("task-transient-5", "database is locked")
    store.append_event("task-transient-5", "error", {"error": "boom"})
    assert triage.retry_pending(t5) is False
    assert triage.due(t5, _state_ts("task-transient-5") + 700) is False
    started, calls = _scan(700)
    assert started == [] and calls == []

    t6 = _mk("task-transient-6", "boom")
    store.append_event(
        "task-transient-6", "error", {"error": "Control request timeout: initialize"}
    )
    assert triage.retry_pending(t6) is True
    assert triage.due(t6, _state_ts("task-transient-6") + 700) is True
    started, calls = _scan(700)
    assert started == ["task-transient-6"] and len(calls) == 1

    # 6. Paused factory defers retry without writing auto-retry; unpausing starts it.
    _mk("task-transient-7", "database is locked")
    factory.set_paused(True)
    started, calls = _scan(700)
    assert started == [] and calls == []
    assert not any(e["kind"] == triage.AUTO_RETRY_EVENT for e in store.events("task-transient-7"))
    factory.set_paused(False)
    started, calls = _scan(700)
    assert started == ["task-transient-7"] and len(calls) == 1
    assert any(e["kind"] == triage.AUTO_RETRY_EVENT for e in store.events("task-transient-7"))

    # 7. Resume vs fresh run: session -> fake resume; session=None -> state becomes queued.
    _mk("task-transient-8", "database is locked", session="sess-test-8")
    started, calls = _scan(700)
    assert started == ["task-transient-8"]
    assert len(calls) == 1 and calls[0][0] == "task-transient-8"
    assert store.get_task("task-transient-8")["state"] == "fixing"

    _mk("task-transient-9", "Control request timeout: initialize", session=None)
    started, calls = _scan(700)
    assert started == ["task-transient-9"]
    assert calls == []
    t9_after = store.get_task("task-transient-9")
    assert t9_after["state"] == "queued" and t9_after["reason"] is None
    assert any(e["kind"] == triage.AUTO_RETRY_EVENT for e in store.events("task-transient-9"))

    # 8. coxd-error with an open pr_url is never due.
    t10 = _mk("task-transient-10", "database is locked", pr="https://example.invalid/pr/10")
    assert triage.retry_pending(t10) is False
    assert triage.due(t10, _state_ts("task-transient-10") + 700) is False
    assert triage.RETRY_TEXT not in triage.next_step_line(t10)
    started, calls = _scan(700)
    assert started == [] and calls == []

    print("ok")


if __name__ == "__main__":
    run()
