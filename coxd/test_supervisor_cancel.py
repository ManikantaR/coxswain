"""CancelledError labelling tests. Run: COXD_HOME=$(mktemp -d) python test_supervisor_cancel.py

Only supervisor.cancel() (the board's Stop) may produce needs_human/stopped-by-user;
any other CancelledError is a coxd-error carrying a stage and traceback."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-test-")

import loop  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402


def _mk(tid):
    store.create_task(tid, "acme-widgets", "brief", "/wt")
    store.set_state(tid, "working")


def _last_error(tid):
    return [e for e in store.events(tid) if e["kind"] == "error"][-1]["data"]


async def _spurious(*a, **k):
    raise asyncio.CancelledError()


async def _sleeper(*a, **k):
    await asyncio.sleep(60)


def test_unrequested_cancel_is_coxd_error():
    for name, fn in (("run", lambda t: supervisor._run_one(t, "m", "m", "low")),
                     ("resume", lambda t: supervisor._run_one_resume(t, "m", "m", "low", "n"))):
        tid = f"task-test-cancel-{name}"
        _mk(tid)
        loop.run_task = loop.resume_task = _spurious
        asyncio.run(fn(tid))
        t = store.get_task(tid)
        assert (t["state"], t["reason"]) == ("needs_human", "coxd-error"), t
        err = _last_error(tid)
        assert err["stage"] == "working" and "CancelledError" in err["traceback"], err
        assert "stopped by user" not in err["error"]


def test_cancel_is_stopped_by_user():
    tid = "task-test-cancel-human"
    _mk(tid)
    loop.run_task = _sleeper

    async def go():
        supervisor._running[tid] = asyncio.create_task(
            supervisor._run_one(tid, "m", "m", "low"))
        await asyncio.sleep(0.05)
        assert supervisor.cancel(tid) is True
        await supervisor._running[tid]

    asyncio.run(go())
    supervisor._running.pop(tid, None)
    t = store.get_task(tid)
    assert (t["state"], t["reason"]) == ("needs_human", "stopped-by-user"), t
    assert _last_error(tid) == {"error": "stopped by user"}
    assert tid not in supervisor._stopped_by_human


def test_cancel_unknown_leaves_no_marker():
    assert supervisor.cancel("task-test-cancel-nope") is False
    assert "task-test-cancel-nope" not in supervisor._stopped_by_human


def test_stale_marker_does_not_label_later_run():
    tid = "task-test-cancel-stale"
    _mk(tid)
    supervisor._stopped_by_human.add(tid)  # an old Stop that never got consumed
    loop.run_task = _spurious
    asyncio.run(supervisor._run_one(tid, "m", "m", "low"))
    assert store.get_task(tid)["reason"] == "coxd-error"


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
            print("ok", n)
