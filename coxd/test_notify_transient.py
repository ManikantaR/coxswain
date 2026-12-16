"""Tests: transient needs_human pings are held until the auto-retry fails; login
failures collapse into one rate-limited alert.

    cd coxd && python test_notify_transient.py
(invented data only; no network calls.)
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import types
from contextlib import contextmanager

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-notify-transient-")
for _k in ("COXD_NTFY_TOPIC", "COXD_TG_TOKEN", "COXD_TG_CHAT", "COXD_QUIET",
           "COXD_NOTIFY_LEAD_REASONS"):
    os.environ.pop(_k, None)

try:
    import claude_agent_sdk  # noqa: F401
except ImportError:
    _stub = types.ModuleType("claude_agent_sdk")
    for _n in ("AssistantMessage", "ClaudeSDKClient", "RateLimitEvent", "TextBlock",
               "ToolUseBlock", "query"):
        setattr(_stub, _n, type(_n, (), {}))
    for _n in ("ClaudeAgentOptions", "HookMatcher"):
        setattr(_stub, _n, type(_n, (), {"__init__": lambda self, **kw: None}))
    _stub.ResultMessage = type("ResultMessage", (), {"__init__": lambda self, **kw: None})
    sys.modules["claude_agent_sdk"] = _stub

import loop  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402
import triage  # noqa: E402


def check(name: str, cond: bool) -> None:
    print(("ok  " if cond else "FAIL"), name)
    assert cond, name


@contextmanager
def _patch(obj, attr, value):
    old = getattr(obj, attr)
    setattr(obj, attr, value)
    try:
        yield
    finally:
        setattr(obj, attr, old)


def _recorder():
    calls: list[tuple[str, str, str]] = []

    def _rec(title, msg, priority="default", copy_text=None):
        calls.append((title, msg, priority))

    return calls, _rec


def _task(tid: str, error: str | None = None) -> None:
    store.create_task(tid, "repo-test", "Brief", "/tmp/wt")
    if error is not None:
        store.append_event(tid, "error", {"error": error})


LOGIN_ERR = "Not logged in · Please run /login"


def test_hold_on_entry() -> None:
    calls, rec = _recorder()
    with _patch(loop.notify, "notify_async", rec):
        for i, reason in enumerate(("worker-error", "review-error"), 1):
            tid = f"task-test-trans-{i}"
            _task(tid, "boom")
            loop._terminal(tid, "needs_human", reason)
            check(f"{reason}: no send on entry", calls == [])
            check(f"{reason}: state still needs_human",
                  store.get_task(tid)["state"] == "needs_human")


def test_transient_coxd_error() -> None:
    calls, rec = _recorder()
    with _patch(loop.notify, "notify_async", rec):
        for i, err in enumerate(("database is locked", "Control request timeout: initialize"), 1):
            tid = f"task-test-coxd-{i}"
            _task(tid, err)
            store.set_state(tid, "needs_human", "coxd-error")
            loop._alert_needs_human(tid)
            check(f"transient coxd-error {err!r}: no send", calls == [])
        _task("task-test-coxd-3", "boom")
        store.set_state("task-test-coxd-3", "needs_human", "coxd-error")
        loop._alert_needs_human("task-test-coxd-3")
        check("non-transient coxd-error sends immediately", len(calls) == 1)


def test_retry_fails_one_send() -> None:
    calls, rec = _recorder()
    tid = "task-test-retry-1"
    with _patch(loop.notify, "notify_async", rec):
        _task(tid, "boom")
        loop._terminal(tid, "needs_human", "worker-error")
        check("first entry held", calls == [])
        store.append_event(tid, triage.AUTO_RETRY_EVENT, {"reason": "worker-error"})
        store.set_state(tid, "fixing")
        loop._terminal(tid, "needs_human", "worker-error")
        check("retry failed: exactly one send", len(calls) == 1)
        check("title", calls[0][0] == "coxd · needs you (worker-error)")


def test_scan_keeps_hold() -> None:
    calls, rec = _recorder()
    tid = "task-test-scan-1"
    with _patch(loop.notify, "notify_async", rec), \
            _patch(supervisor, "_ownership_ready", lambda: True):
        _task(tid, "boom")
        loop._terminal(tid, "needs_human", "worker-error")
        started = supervisor._auto_retry_scan(
            "m", "m", "low", now=time.time() + triage.RETRY_DELAY_S + 5)
        check("scan retried the task", tid in started)
        check("auto-retry event recorded",
              any(e["kind"] == triage.AUTO_RETRY_EVENT for e in store.events(tid)))
        check("no send during scan", calls == [])


def test_non_retryable_still_send() -> None:
    calls, rec = _recorder()
    with _patch(loop.notify, "notify_async", rec):
        _task("task-test-nr-1")
        loop._terminal("task-test-nr-1", "needs_human", "gate-red")
        check("gate-red low", calls[-1][2] == "low")
        _task("task-test-nr-2")
        loop._terminal("task-test-nr-2", "needs_human", "pr-error")
        check("pr-error high", calls[-1][2] == "high")


def test_login_one_send() -> None:
    calls, rec = _recorder()
    clock = [1_000_000.0]
    with _patch(loop, "_now", lambda: clock[0]):
        with _patch(loop.notify, "notify_async", rec):
            reasons = ["worker-error", "coxd-error", "review-error", "worker-error"]
            for i, reason in enumerate(reasons, 1):
                tid = f"task-test-login-{i}"
                _task(tid, LOGIN_ERR)
                loop._terminal(tid, "needs_human", reason)
                clock[0] += 600
            check("login on 4 tasks within 6h: one send", len(calls) == 1)
            check("login title", "coxd login expired" in calls[0][0])
            check("login priority high", calls[0][2] == "high")
            check("state persisted to disk", loop._login_alert_path().exists())
            clock[0] += triage.LOGIN_ALERT_INTERVAL_S
            _task("task-test-login-5", LOGIN_ERR)
            loop._terminal("task-test-login-5", "needs_human", "worker-error")
            check("after 6h: second send", len(calls) == 2)


def _reset_login_state() -> None:
    loop._login_alert_path().unlink(missing_ok=True)


def test_stale_login_error_ignored() -> None:
    _reset_login_state()
    calls, rec = _recorder()
    with _patch(loop, "_now", lambda: 5_000_000.0), \
            _patch(loop.notify, "notify_async", rec):
        tid = "task-test-stale-1"
        _task(tid, LOGIN_ERR)  # old run's login error
        store.append_event(tid, triage.AUTO_RETRY_EVENT, {"reason": "worker-error"})
        store.set_state(tid, "fixing")
        store.append_event(tid, "error", {"error": "tool crashed"})
        loop._terminal(tid, "needs_human", "worker-error")
        check("stale login error: normal needs-you alert",
              len(calls) == 1 and calls[0][0] == "coxd · needs you (worker-error)")
        check("stale login error: login alert not claimed",
              not loop._login_alert_path().exists())
        # no auto-retry: a human resume also starts a new attempt
        tid2 = "task-test-stale-2"
        _task(tid2, LOGIN_ERR)
        store.set_state(tid2, "needs_human", "worker-error")
        store.set_state(tid2, "working")
        loop._terminal(tid2, "needs_human", "gate-red")
        check("resume then unrelated failure: normal alert", len(calls) == 2)
        check("still no login alert", not loop._login_alert_path().exists())


def test_error_result_text_groups_login() -> None:
    _reset_login_state()
    calls, rec = _recorder()
    with _patch(loop, "_now", lambda: 6_000_000.0), \
            _patch(loop.notify, "notify_async", rec):
        for i, (reason, kind) in enumerate((("worker-error", "wr"), ("review-error", "r")), 1):
            tid = f"task-test-errres-{i}"
            _task(tid)
            store.set_state(tid, "working")
            loop._record_failure_text(tid, LOGIN_ERR)
            loop._terminal(tid, "needs_human", reason)
        check("login via error result text: one grouped alert",
              len(calls) == 1 and "coxd login expired" in calls[0][0])
        _task("task-test-errres-3")
        loop._record_failure_text("task-test-errres-3", "   ")
        check("blank error text writes no event",
              not any(e["kind"] == "error" for e in store.events("task-test-errres-3")))


def test_is_login_failure() -> None:
    def ev(s):
        return [{"kind": "error", "data": {"error": s}}]
    check("login text matches", triage.is_login_failure("worker-error", ev(LOGIN_ERR)))
    check("401 + auth matches", triage.is_login_failure(None, ev("401 authentication failed")))
    check("db locked no", not triage.is_login_failure("coxd-error", ev("database is locked")))
    check("bare 401 no", not triage.is_login_failure(None, ev("HTTP 401")))
    check("empty events no", not triage.is_login_failure("worker-error", []))
    check("None events no", not triage.is_login_failure("worker-error", None))


if __name__ == "__main__":
    for _n, _f in list(globals().items()):
        if _n.startswith("test_") and callable(_f):
            _f()
    print("all ok")
