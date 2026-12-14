"""Unit tests for shutdown cancellation vs explicit Stop in supervisor.py.

Standalone script (coxd has no pytest harness). Run with a throwaway home:
    cd coxd && COXD_HOME=$(mktemp -d) .venv/bin/python test_shutdown_stop.py

Verifies:
  - Cancelling a running `_run_one` / `_run_one_resume` task WITHOUT calling
    `supervisor.cancel()` (e.g. SIGTERM / container stop / shutdown) leaves the
    task in its active state (not `needs_human / stopped-by-user`) and records
    an `"interrupted by coxd shutdown"` info event.
  - Calling `supervisor._reclaim_orphans()` on the next startup re-queues the
    interrupted task (`_AUTO_RETRY` without a session, `_AUTO_RESUME` with a
    session) with an `"orphaned-on-restart"` info event, or parks it at
    `needs_human / orphaned-on-restart` when a PR is already open.
  - Explicit `supervisor.cancel(task_id)` (board Stop button) marks the task
    `needs_human / stopped-by-user` with the `"stopped by user"` error event
    for both `_run_one` and `_run_one_resume`.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-shutdown-stop-")

import loop  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402
from supervisor import _AUTO_RESUME, _AUTO_RETRY  # noqa: E402

fails = 0


def check(name: str, cond: bool, detail: object = "") -> None:
    global fails
    if not cond:
        fails += 1
    suffix = f" ({detail})" if detail and not cond else ""
    print(f"{'PASS' if cond else 'FAIL'} {name}{suffix}")


def _mk(tid: str, state: str, *, session: str | None = None,
        pr: str | None = None) -> None:
    store.create_task(tid, "repo-test-1", "test brief", f"/wt/{tid}")
    if session:
        store.set_session(tid, session)
    if pr:
        store.set_pr_url(tid, pr)
    store.set_state(tid, state, None)


def _has_info(tid: str, needle: str) -> bool:
    return any(
        e["kind"] == "info" and needle in str(e["data"].get("note") or "")
        for e in store.events(tid)
    )


def _has_error(tid: str, needle: str) -> bool:
    return any(
        e["kind"] == "error" and needle in str(e["data"].get("error") or "")
        for e in store.events(tid)
    )


async def _run_cases() -> None:
    orig_run_task = loop.run_task
    orig_resume_task = loop.resume_task
    entered = asyncio.Event()

    async def fake_run_task(task_id: str, *_args, **_kwargs) -> str:
        entered.set()
        await asyncio.sleep(60)
        return "landed"

    async def fake_resume_task(task_id: str, *_args, **_kwargs) -> str:
        entered.set()
        await asyncio.sleep(60)
        return "landed"

    loop.run_task = fake_run_task
    loop.resume_task = fake_resume_task
    try:
        # 1. Shutdown during gating (no session) -> stays gating, reclaimed to _AUTO_RETRY.
        tid1 = "task-test-1"
        _mk(tid1, "gating")
        entered.clear()
        t1 = asyncio.create_task(supervisor._run_one(tid1, "w", "r", "medium"))
        supervisor._running[tid1] = t1
        await entered.wait()
        t1.cancel()  # direct cancel (shutdown), NOT supervisor.cancel()
        await t1
        supervisor._running.pop(tid1, None)

        row1 = store.get_task(tid1)
        check("shutdown gating (no session): stays gating",
              row1["state"] == "gating" and row1["reason"] != "stopped-by-user", row1)
        check("shutdown gating (no session): interrupted event recorded",
              _has_info(tid1, "interrupted by coxd shutdown"))

        supervisor._reclaim_orphans()
        row1 = store.get_task(tid1)
        check("reclaim after shutdown (no session): queued + _AUTO_RETRY",
              row1["state"] == "queued" and row1["reason"] == _AUTO_RETRY, row1)
        check("reclaim after shutdown (no session): orphaned-on-restart event",
              _has_info(tid1, "orphaned-on-restart"))

        # 2. Shutdown during gating (with session) -> stays gating, reclaimed to _AUTO_RESUME.
        tid2 = "task-test-2"
        _mk(tid2, "gating", session="session-test-2")
        entered.clear()
        t2 = asyncio.create_task(supervisor._run_one(tid2, "w", "r", "medium"))
        supervisor._running[tid2] = t2
        await entered.wait()
        t2.cancel()
        await t2
        supervisor._running.pop(tid2, None)

        row2 = store.get_task(tid2)
        check("shutdown gating (session): stays gating",
              row2["state"] == "gating" and row2["reason"] != "stopped-by-user", row2)
        check("shutdown gating (session): interrupted event recorded",
              _has_info(tid2, "interrupted by coxd shutdown"))

        supervisor._reclaim_orphans()
        row2 = store.get_task(tid2)
        check("reclaim after shutdown (session): queued + _AUTO_RESUME",
              row2["state"] == "queued" and row2["reason"] == _AUTO_RESUME, row2)
        check("reclaim after shutdown (session): orphaned-on-restart event",
              _has_info(tid2, "orphaned-on-restart"))

        # 3. Shutdown during gating with an open PR -> stays gating, reclaimed to needs_human.
        tid3 = "task-test-3"
        _mk(tid3, "gating", session="session-test-3", pr="https://example.test/pr/3")
        entered.clear()
        t3 = asyncio.create_task(supervisor._run_one(tid3, "w", "r", "medium"))
        supervisor._running[tid3] = t3
        await entered.wait()
        t3.cancel()
        await t3
        supervisor._running.pop(tid3, None)

        row3 = store.get_task(tid3)
        check("shutdown gating (open PR): stays gating",
              row3["state"] == "gating" and row3["reason"] != "stopped-by-user", row3)

        supervisor._reclaim_orphans()
        row3 = store.get_task(tid3)
        check("reclaim after shutdown (open PR): needs_human / orphaned-on-restart",
              row3["state"] == "needs_human" and row3["reason"] == "orphaned-on-restart", row3)

        # 4. Shutdown during _run_one_resume -> stays fixing, reclaimed to _AUTO_RESUME.
        tid4 = "task-test-4"
        _mk(tid4, "fixing", session="session-test-4")
        entered.clear()
        t4 = asyncio.create_task(supervisor._run_one_resume(tid4, "w", "r", "medium"))
        supervisor._running[tid4] = t4
        await entered.wait()
        t4.cancel()
        await t4
        supervisor._running.pop(tid4, None)

        row4 = store.get_task(tid4)
        check("shutdown resume: stays fixing",
              row4["state"] == "fixing" and row4["reason"] != "stopped-by-user", row4)
        check("shutdown resume: interrupted event recorded",
              _has_info(tid4, "interrupted by coxd shutdown"))

        supervisor._reclaim_orphans()
        row4 = store.get_task(tid4)
        check("reclaim after shutdown resume: queued + _AUTO_RESUME",
              row4["state"] == "queued" and row4["reason"] == _AUTO_RESUME, row4)
        check("reclaim after shutdown resume: orphaned-on-restart event",
              _has_info(tid4, "orphaned-on-restart"))

        # 5. Explicit stop on _run_one -> needs_human / stopped-by-user.
        tid5 = "task-test-5"
        _mk(tid5, "gating")
        entered.clear()
        t5 = asyncio.create_task(supervisor._run_one(tid5, "w", "r", "medium"))
        supervisor._running[tid5] = t5
        await entered.wait()
        stopped5 = supervisor.cancel(tid5)
        await t5
        supervisor._running.pop(tid5, None)

        row5 = store.get_task(tid5)
        check("explicit stop (_run_one): cancel returns True", stopped5 is True)
        check("explicit stop (_run_one): needs_human / stopped-by-user",
              row5["state"] == "needs_human" and row5["reason"] == "stopped-by-user", row5)
        check("explicit stop (_run_one): stopped by user error event",
              _has_error(tid5, "stopped by user"))
        check("explicit stop (_run_one): _user_stopped cleaned up",
              tid5 not in supervisor._user_stopped)

        # 6. Explicit stop on _run_one_resume -> needs_human / stopped-by-user.
        tid6 = "task-test-6"
        _mk(tid6, "fixing", session="session-test-6")
        entered.clear()
        t6 = asyncio.create_task(supervisor._run_one_resume(tid6, "w", "r", "medium"))
        supervisor._running[tid6] = t6
        await entered.wait()
        stopped6 = supervisor.cancel(tid6)
        await t6
        supervisor._running.pop(tid6, None)

        row6 = store.get_task(tid6)
        check("explicit stop (_run_one_resume): cancel returns True", stopped6 is True)
        check("explicit stop (_run_one_resume): needs_human / stopped-by-user",
              row6["state"] == "needs_human" and row6["reason"] == "stopped-by-user", row6)
        check("explicit stop (_run_one_resume): stopped by user error event",
              _has_error(tid6, "stopped by user"))
        check("explicit stop (_run_one_resume): _user_stopped cleaned up",
              tid6 not in supervisor._user_stopped)

        # 7. _shutting_down flag overrides classification even if task is cancelled during teardown.
        tid7 = "task-test-7"
        _mk(tid7, "gating")
        entered.clear()
        t7 = asyncio.create_task(supervisor._run_one(tid7, "w", "r", "medium"))
        supervisor._running[tid7] = t7
        await entered.wait()
        supervisor._shutting_down = True
        try:
            supervisor.cancel(tid7)
            await t7
        finally:
            supervisor._shutting_down = False
            supervisor._running.pop(tid7, None)

        row7 = store.get_task(tid7)
        check("_shutting_down flag: leaves state gating",
              row7["state"] == "gating" and row7["reason"] != "stopped-by-user", row7)
        check("_shutting_down flag: _user_stopped cleaned up",
              tid7 not in supervisor._user_stopped)
    finally:
        loop.run_task = orig_run_task
        loop.resume_task = orig_resume_task
        supervisor._running.clear()
        supervisor._user_stopped.clear()
        supervisor._shutting_down = False


def run() -> None:
    asyncio.run(_run_cases())
    print("\nALL PASS" if not fails else f"\n{fails} FAILED")
    sys.exit(0 if not fails else 1)


if __name__ == "__main__":
    run()
