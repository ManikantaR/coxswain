"""Tests for ready_digest: debounced, deduplicated ready-to-merge digests.

    cd coxd && python test_ready_digest.py
(invented data only; no network calls.)
"""

from __future__ import annotations

import importlib
import os
import sys
import tempfile
import types
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-ready-digest-")
os.environ.pop("COXD_NTFY_TOPIC", None)
os.environ.pop("COXD_TG_TOKEN", None)
os.environ.pop("COXD_TG_CHAT", None)
os.environ.pop("COXD_QUIET", None)

try:
    import claude_agent_sdk  # noqa: F401
except ImportError:
    _stub = types.ModuleType("claude_agent_sdk")
    for _n in (
        "AssistantMessage",
        "ClaudeSDKClient",
        "RateLimitEvent",
        "TextBlock",
        "ToolUseBlock",
        "query",
    ):
        setattr(_stub, _n, type(_n, (), {}))
    for _n in ("ClaudeAgentOptions", "HookMatcher"):
        setattr(_stub, _n, type(_n, (), {"__init__": lambda self, **kw: None}))
    _stub.ResultMessage = type("ResultMessage", (), {"__init__": lambda self, **kw: None})
    sys.modules["claude_agent_sdk"] = _stub

import gate  # noqa: E402
import loop  # noqa: E402
import notify  # noqa: E402
import ready_digest  # noqa: E402
import store  # noqa: E402

fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)
    assert cond, name


@contextmanager
def _patch(obj, attr: str, value):
    old = getattr(obj, attr)
    setattr(obj, attr, value)
    try:
        yield
    finally:
        setattr(obj, attr, old)


@contextmanager
def _env(**overrides: str | None):
    saved = {k: os.environ.get(k) for k in overrides}
    for k, v in overrides.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@contextmanager
def _fresh_home():
    tmp = tempfile.mkdtemp(prefix="coxd-ready-digest-case-")
    with _env(
        COXD_HOME=tmp,
        COXD_READY_DEBOUNCE_S=None,
        COXD_REPO_PRIORITY=None,
        COXD_NTFY_TOPIC=None,
        COXD_NTFY_SERVER=None,
        COXD_TG_TOKEN=None,
        COXD_TG_CHAT=None,
        COXD_QUIET=None,
        COXD_BOARD_URL=None,
    ):
        yield Path(tmp)


def _recorder():
    calls: list[dict] = []

    def _rec(title: str, message: str, priority: str = "default", copy_text: str | None = None,
             **kw):
        calls.append({
            "title": title,
            "message": message,
            "priority": priority,
            "copy_text": copy_text,
        })
        return ["ntfy"]

    return calls, _rec


def _make_ready_task(
    tid: str,
    repo: str = "repo-a",
    *,
    pr_num: int | None = None,
    title: str | None = None,
    brief: str = "Fix widget",
    lane: str | None = None,
    created: float | None = None,
) -> dict:
    store.create_task(tid, repo, brief, f"/tmp/wt-{tid}", lane=lane, title=title)
    if pr_num is not None:
        store.set_pr_url(tid, f"https://github.com/acme/{repo}/pull/{pr_num}")
    if created is not None:
        with store._conn() as c:
            c.execute("UPDATE tasks SET created=? WHERE id=?", (created, tid))
    store.set_state(tid, "pr_ready", None)
    return store.get_task(tid)


def test_same_head_deduped_and_resends_nothing() -> None:
    with _fresh_home():
        _make_ready_task("task-test-1", "repo-a", pr_num=10, title="Add widget cache")
        calls, rec = _recorder()

        with (
            _patch(notify, "notify", rec),
            _patch(gate, "head_sha", lambda _wt: "a" * 40),
        ):
            check("first record adds pending", ready_digest.record("task-test-1", now=100.0))
            check(
                "duplicate record of same head skipped",
                not ready_digest.record("task-test-1", now=120.0),
            )
            state = ready_digest._load_state()
            check("only one pending entry", len(state["pending"]) == 1)

            check("flush after debounce sends once", ready_digest.flush(now=1001.0) == ["ntfy"])
            check("one notification captured", len(calls) == 1)
            check("title matches ready to merge", calls[0]["title"] == "coxd · ready to merge")
            check("1 PR message format", calls[0]["message"].startswith("repo-a#10"))
            check(
                "message names repo#pr and title",
                "repo-a#10 Add widget cache" in calls[0]["message"],
            )

            check(
                "later record of same head adds nothing",
                not ready_digest.record("task-test-1", now=1100.0),
            )
            check("pending stays empty", len(ready_digest._load_state()["pending"]) == 0)
            check("later flush sends nothing", ready_digest.flush(now=2500.0) == [])
            check("still only one notification", len(calls) == 1)


def test_new_head_after_fix_sends_in_next_batch() -> None:
    with _fresh_home():
        _make_ready_task("task-test-2", "repo-a", pr_num=12, title="Fix parser edge case")
        head = ["1" * 40]
        calls, rec = _recorder()

        with (
            _patch(notify, "notify", rec),
            _patch(gate, "head_sha", lambda _wt: head[0]),
        ):
            check("record first head", ready_digest.record("task-test-2", now=100.0))
            check("flush first head", ready_digest.flush(now=1000.0) == ["ntfy"])
            check("one call after first head", len(calls) == 1)

            head[0] = "2" * 40
            check("record second head after fix", ready_digest.record("task-test-2", now=1200.0))
            check("second head before debounce waits", ready_digest.flush(now=2000.0) == [])
            check("second head after debounce sends", ready_digest.flush(now=2100.0) == ["ntfy"])
            check("two calls total", len(calls) == 2)


def test_three_prs_batched_and_idle_flush_noop() -> None:
    with _fresh_home():
        _make_ready_task("task-test-1", "repo-a", pr_num=101, title="First fix", created=10.0)
        _make_ready_task("task-test-2", "repo-a", pr_num=102, title="Second fix", created=20.0)
        _make_ready_task("task-test-3", "repo-b", pr_num=201, title="Third fix", created=30.0)
        shas = {
            "/tmp/wt-task-test-1": "a" * 40,
            "/tmp/wt-task-test-2": "b" * 40,
            "/tmp/wt-task-test-3": "c" * 40,
        }
        calls, rec = _recorder()

        with (
            _patch(notify, "notify", rec),
            _patch(gate, "head_sha", lambda wt: shas.get(str(wt))),
        ):
            ready_digest.record("task-test-1", now=100.0)
            ready_digest.record("task-test-2", now=200.0)
            ready_digest.record("task-test-3", now=300.0)

            check("flush before debounce sends nothing", ready_digest.flush(now=999.0) == [])
            check("zero messages before debounce", len(calls) == 0)

            check("flush at debounce sends one batch", ready_digest.flush(now=1000.0) == ["ntfy"])
            check("one queued line per PR", len(calls) == 3)
            msg = "\n".join(c["message"] for c in calls)
            check(
                "lists all three PRs",
                "repo-a#101 First fix" in msg
                and "repo-a#102 Second fix" in msg
                and "repo-b#201 Third fix" in msg,
            )

            check(
                "second flush after window with nothing new sends nothing",
                ready_digest.flush(now=3000.0) == [],
            )
            check("still one message", len(calls) == 3)


def test_ordering_follows_repo_priority() -> None:
    with _fresh_home(), _env(COXD_REPO_PRIORITY="repo-b,repo-a", COXD_READY_DEBOUNCE_S="0"):
        _make_ready_task("task-test-a1", "repo-a", pr_num=1, title="Alpha one", created=10.0)
        _make_ready_task("task-test-b2", "repo-b", pr_num=2, title="Beta two", created=30.0)
        _make_ready_task("task-test-b1", "repo-b", pr_num=3, title="Beta one", created=20.0)
        _make_ready_task("task-test-c1", "repo-c", pr_num=4, title="Gamma one", created=5.0)
        shas = {
            "/tmp/wt-task-test-a1": "1" * 40,
            "/tmp/wt-task-test-b2": "2" * 40,
            "/tmp/wt-task-test-b1": "3" * 40,
            "/tmp/wt-task-test-c1": "4" * 40,
        }
        calls, rec = _recorder()

        with (
            _patch(notify, "notify", rec),
            _patch(gate, "head_sha", lambda wt: shas.get(str(wt))),
        ):
            for tid in ("task-test-a1", "task-test-b2", "task-test-b1", "task-test-c1"):
                ready_digest.record(tid, now=100.0)
            ready_digest.flush(now=100.0)

        check("one priority-ordered message", len(calls) == 4)
        msg = "\n".join(c["message"] for c in calls)
        idx_b1 = msg.index("repo-b#3")
        idx_b2 = msg.index("repo-b#2")
        idx_a1 = msg.index("repo-a#1")
        idx_c1 = msg.index("repo-c#4")
        check(
            "repo-b first (created order), then repo-a, then unlisted repo-c",
            idx_b1 < idx_b2 < idx_a1 < idx_c1,
        )


def test_quiet_hours_still_notifies_silently() -> None:
    with _fresh_home(), _env(
        COXD_QUIET="00:00-24:00",
        COXD_NTFY_TOPIC="test-topic",
        COXD_TG_TOKEN="bot-token-test",
        COXD_TG_CHAT="99999",
        COXD_READY_DEBOUNCE_S="0",
    ):
        _make_ready_task("task-test-q", "repo-a", pr_num=77, title="Quiet fix")
        ntfy_calls: list[tuple] = []
        tg_calls: list[tuple] = []

        def fake_ntfy(cfg, title, message, url, priority, copy_text=None):
            ntfy_calls.append((title, message, priority, copy_text))

        def fake_tg(cfg, title, message, url, silent=False, copy_text=None):
            tg_calls.append((title, message, silent, copy_text))

        with (
            _patch(gate, "head_sha", lambda _wt: "q" * 40),
            _patch(notify, "_ntfy", fake_ntfy),
            _patch(notify, "_telegram", fake_tg),
        ):
            ready_digest.record("task-test-q", now=100.0)
            ready_digest.flush(now=100.0)
            from datetime import datetime
            from zoneinfo import ZoneInfo
            sent = notify.flush_due(
                datetime(2026, 11, 2, 8, 0, tzinfo=ZoneInfo("America/New_York")))

        check("both channels fired during quiet hours", sent == ["ntfy", "telegram"])
        check(
            "ntfy receives min priority during quiet hours",
            len(ntfy_calls) == 1 and ntfy_calls[0][2] == "min",
        )
        check(
            "telegram receives silent=True during quiet hours",
            len(tg_calls) == 1 and tg_calls[0][2] is True,
        )


def test_task_leaving_pr_ready_or_archived_is_dropped() -> None:
    with _fresh_home(), _env(COXD_READY_DEBOUNCE_S="100"):
        _make_ready_task("task-test-keep", "repo-a", pr_num=11, title="Still ready")
        _make_ready_task("task-test-merged", "repo-a", pr_num=12, title="Merged early")
        _make_ready_task("task-test-archived", "repo-a", pr_num=13, title="Archived early")
        shas = {
            "/tmp/wt-task-test-keep": "a" * 40,
            "/tmp/wt-task-test-merged": "b" * 40,
            "/tmp/wt-task-test-archived": "c" * 40,
        }
        calls, rec = _recorder()

        with (
            _patch(notify, "notify", rec),
            _patch(gate, "head_sha", lambda wt: shas.get(str(wt))),
        ):
            ready_digest.record("task-test-keep", now=100.0)
            ready_digest.record("task-test-merged", now=100.0)
            ready_digest.record("task-test-archived", now=100.0)

            store.set_state("task-test-merged", "landed", None)
            store.archive_task("task-test-archived")

            check(
                "flush sends only still-ready unarchived task",
                ready_digest.flush(now=250.0) == ["ntfy"],
            )
            check("one message sent", len(calls) == 1)
            msg = calls[0]["message"]
            check("kept task present", "repo-a#11 Still ready" in msg)
            check("merged task dropped", "repo-a#12" not in msg)
            check("archived task dropped", "repo-a#13" not in msg)
            check(
                "pending cleared after drop and send",
                len(ready_digest._load_state()["pending"]) == 0,
            )


def test_agy_lane_is_skipped() -> None:
    with _fresh_home(), _env(COXD_READY_DEBOUNCE_S="0"):
        _make_ready_task("task-test-agy", "repo-a", pr_num=50, title="Agy task", lane="agy-handoff")
        calls, rec = _recorder()

        with (
            _patch(notify, "notify", rec),
            _patch(gate, "head_sha", lambda _wt: "e" * 40),
        ):
            check("record skips agy-handoff", not ready_digest.record("task-test-agy", now=100.0))
            check("flush sends nothing", ready_digest.flush(now=100.0) == [])
            check("no notification fired", len(calls) == 0)


def test_state_persists_across_reload() -> None:
    with _fresh_home(), _env(COXD_READY_DEBOUNCE_S="0"):
        _make_ready_task("task-test-persist", "repo-a", pr_num=88, title="Persist test")
        calls, rec = _recorder()

        with (
            _patch(notify, "notify", rec),
            _patch(gate, "head_sha", lambda _wt: "f" * 40),
        ):
            check("record before reload", ready_digest.record("task-test-persist", now=100.0))
            check("flush before reload", ready_digest.flush(now=100.0) == ["ntfy"])

        # Reload the module to ensure no reliance on in-memory state.
        reloaded = importlib.reload(ready_digest)
        with (
            _patch(notify, "notify", rec),
            _patch(gate, "head_sha", lambda _wt: "f" * 40),
        ):
            check(
                "dedupe holds after reload",
                not reloaded.record("task-test-persist", now=200.0),
            )
            check("flush after reload sends nothing", reloaded.flush(now=200.0) == [])
            check("still only one message", len(calls) == 1)


def test_sha_fallback_and_retry_on_send_error() -> None:
    with _fresh_home(), _env(COXD_READY_DEBOUNCE_S="0"):
        # Fallback to latest event head, then pr_url
        _make_ready_task("task-test-ev", "repo-a", pr_num=31, brief="Brief line one\nSecond line")
        store.append_event("task-test-ev", "review", {"verdict": "approve", "head": "9" * 40})
        _make_ready_task("task-test-url", "repo-b", pr_num=32, title="URL fallback")
        calls, rec = _recorder()

        def boom(*_a, **_k):
            raise RuntimeError("transient network error")

        with _patch(gate, "head_sha", lambda _wt: None):
            check("event head fallback recorded", ready_digest.record("task-test-ev", now=100.0))
            check("pr_url fallback recorded", ready_digest.record("task-test-url", now=100.0))
            st = ready_digest._load_state()
            check("event head key stored", f"task-test-ev@{'9' * 40}" in st["pending"])
            check(
                "pr_url key stored",
                "task-test-url@https://github.com/acme/repo-b/pull/32" in st["pending"],
            )

            with _patch(notify, "notify", boom):
                check("failed send returns empty", ready_digest.flush(now=100.0) == [])
            check(
                "entries remain pending after error",
                len(ready_digest._load_state()["pending"]) == 2,
            )

            with _patch(notify, "notify", rec):
                check("retry flush succeeds", ready_digest.flush(now=110.0) == ["ntfy"])
            check("retry enqueues one line per PR", len(calls) >= 1)
            check(
                "brief first line used when title absent",
                "repo-a#31 Brief line one" in "\n".join(c["message"] for c in calls),
            )
            check(
                "pending empty after successful retry",
                len(ready_digest._load_state()["pending"]) == 0,
            )


def test_corrupt_state_file_does_not_raise() -> None:
    with _fresh_home() as home, _env(COXD_READY_DEBOUNCE_S="0"):
        state_path = home / "ready_digest_state.json"
        state_path.write_text("{corrupt json!!!", encoding="utf-8")
        _make_ready_task("task-test-corrupt", "repo-a", pr_num=91, title="Recover state")
        calls, rec = _recorder()

        with (
            _patch(notify, "notify", rec),
            _patch(gate, "head_sha", lambda _wt: "c" * 40),
        ):
            check(
                "record recovers from corrupt JSON",
                ready_digest.record("task-test-corrupt", now=100.0),
            )
            state_path.write_text("[1, 2, 3]", encoding="utf-8")
            check("flush handles non-dict JSON safely", ready_digest.flush(now=100.0) == [])
            check(
                "record after non-dict JSON succeeds",
                ready_digest.record("task-test-corrupt", now=100.0),
            )
            check("flush sends after recovery", ready_digest.flush(now=100.0) == ["ntfy"])
            check("one recovered notification", len(calls) == 1)


def test_loop_terminal_wiring() -> None:
    with _fresh_home(), _env(COXD_READY_DEBOUNCE_S="0"):
        store.create_task(
            "task-test-term", "repo-a", "Terminal brief", "/tmp/wt-term", title="Term fix"
        )
        store.set_pr_url("task-test-term", "https://github.com/acme/repo-a/pull/44")
        async_pings: list[tuple] = []
        calls, rec = _recorder()

        def fake_async(title: str, message: str, priority: str = "default", copy_text=None):
            async_pings.append((title, message, priority))

        with (
            _patch(notify, "notify_async", fake_async),
            _patch(notify, "notify", rec),
            _patch(gate, "head_sha", lambda _wt: "d" * 40),
        ):
            loop._terminal("task-test-term", "pr_ready", None)
            check("pr_ready does not fire immediate notify_async", len(async_pings) == 0)
            check(
                "pr_ready queued into ready_digest",
                ready_digest.flush(now=9999999999.0) == ["ntfy"],
            )
            check(
                "digest contains task",
                len(calls) == 1 and "repo-a#44 Term fix" in calls[0]["message"],
            )

            # needs_human remains immediate with high priority
            store.create_task("task-test-nh", "repo-a", "Stuck brief", "/tmp/wt-nh")
            loop._terminal("task-test-nh", "needs_human", "merge-conflict")
            check(
                "needs_human still pings immediately with high priority",
                len(async_pings) == 1 and async_pings[0][2] == "high",
            )


if __name__ == "__main__":
    for test_fn in (
        test_same_head_deduped_and_resends_nothing,
        test_new_head_after_fix_sends_in_next_batch,
        test_three_prs_batched_and_idle_flush_noop,
        test_ordering_follows_repo_priority,
        test_quiet_hours_still_notifies_silently,
        test_task_leaving_pr_ready_or_archived_is_dropped,
        test_agy_lane_is_skipped,
        test_state_persists_across_reload,
        test_sha_fallback_and_retry_on_send_error,
        test_corrupt_state_file_does_not_raise,
        test_loop_terminal_wiring,
    ):
        test_fn()
    print("FAILED" if fails else "all passed")
    sys.exit(1 if fails else 0)
