"""Tests for needs_human notification routing and agy error queue listing.

    cd coxd && python test_notify_routing.py
(invented data only; no network calls.)
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import types
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-notify-routing-")
os.environ.pop("COXD_NTFY_TOPIC", None)
os.environ.pop("COXD_TG_TOKEN", None)
os.environ.pop("COXD_TG_CHAT", None)
os.environ.pop("COXD_QUIET", None)
os.environ.pop("COXD_NOTIFY_LEAD_REASONS", None)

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

import agy_handoff  # noqa: E402
import loop  # noqa: E402
import notify  # noqa: E402
import store  # noqa: E402
import triage  # noqa: E402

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
    tmp = tempfile.mkdtemp(prefix="coxd-notify-routing-case-")
    with _env(
        COXD_HOME=tmp,
        COXD_NOTIFY_LEAD_REASONS=None,
        COXD_AGY_PING_DEBOUNCE_S=None,
        COXD_NTFY_TOPIC=None,
        COXD_NTFY_SERVER=None,
        COXD_TG_TOKEN=None,
        COXD_TG_CHAT=None,
        COXD_QUIET=None,
        COXD_BOARD_URL=None,
    ):
        yield Path(tmp)


def _async_recorder():
    calls: list[tuple[str, str, str]] = []

    def _rec(title: str, msg: str, priority: str = "default", copy_text: str | None = None, **kw):
        calls.append((title, msg, priority))

    return calls, _rec


def _sync_recorder():
    calls: list[dict] = []

    def _rec(title: str, message: str, priority: str = "default",
             copy_text: str | None = None, **kw):
        calls.append({
            "title": title,
            "message": message,
            "priority": priority,
            "copy_text": copy_text,
        })
        return ["ntfy"]

    return calls, _rec


def _plan_ev(files: list[str], *, rnd: int = 1, ts: float = 10.0) -> dict:
    return {"kind": "plan", "ts": ts, "data": {"round": rnd, "files": files}}


def _ready_task(tid: str, issue: int = 10, created: float = 100.0) -> dict:
    url = f"https://github.com/org-test/repo-test/issues/{issue}"
    brief = f"Fix item {issue}\n\nDetails.\n\nGitHub issue: {url}"
    return {
        "id": tid,
        "repo": "repo-test",
        "repo_path": "/tmp/repo-test",
        "brief": brief,
        "intent": brief,
        "state": "waiting_agy",
        "lane": "agy-handoff",
        "pr_url": None,
        "archived_at": None,
        "created": created,
    }


def test_triage_owner_only() -> None:
    check(
        "every TRIAGE entry has explicit bool owner_only",
        all(isinstance(v.get("owner_only"), bool) for v in triage.TRIAGE.values()),
    )
    check(
        "_GENERIC has explicit owner_only=False",
        triage._GENERIC.get("owner_only") is False,
    )
    for r in ("pr-error", "merge-conflict", "orphaned-on-restart", "pr-error: gh auth"):
        check(f"owner_only({r!r}) is True", triage.owner_only(r) is True)
    for r in (
        "pii-block",
        "pii-scan-error",
        "push-rejected",
        "review-findings",
        "review-cap",
        "gate-red",
        "worker-stalled",
        "no-changes",
        "worker-error",
        "review-error",
        "coxd-error",
        "stopped-by-user",
        "ci-red: x",
        "agy-push-error",
        "agy-base-error",
        "agy-fetch-error",
        "agy-salvage-conflict",
        "agy-salvage-error",
        "plan-error",
        "empty-diff",
        "unknown-reason-xyz",
        "",
        None,
    ):
        check(f"owner_only({r!r}) is False", triage.owner_only(r) is False)


def test_owner_only_reasons_high() -> None:
    with _fresh_home():
        calls, rec = _async_recorder()
        with _patch(loop.notify, "notify_async", rec):
            for idx, reason in enumerate(("pr-error", "merge-conflict", "orphaned-on-restart"), 1):
                tid = f"task-test-owner-{idx}"
                store.create_task(tid, "repo-test", "Brief", "/tmp/wt")
                loop._terminal(tid, "needs_human", reason)
                t = store.get_task(tid)
                title, msg, priority = calls[-1]
                check(f"{reason}: priority is high", priority == "high")
                check(
                    f"{reason}: title and msg preserved",
                    title == "coxd · needs you"
                    and msg == f"{tid} (repo-test): {triage.next_step_line(t)}",
                )


def test_lead_reasons_default_silent_and_unknown_env() -> None:
    lead_reasons = (
        "pii-block",
        "push-rejected",
        "review-findings",
        "review-cap",
        "gate-red",
        "worker-stalled",
        "no-changes",
        "ci-red: flake",
    )
    with _fresh_home():
        calls, rec = _async_recorder()
        with _patch(loop.notify, "notify_async", rec):
            for idx, reason in enumerate(lead_reasons, 1):
                tid = f"task-test-lead-{idx}"
                store.create_task(tid, "repo-test", "Brief", "/tmp/wt")
                loop._terminal(tid, "needs_human", reason)
                t = store.get_task(tid)
                title, msg, priority = calls[-1]
                check(f"default env {reason}: priority is low", priority == "low")
                check(
                    f"default env {reason}: text identical to old text",
                    title == "coxd · needs you"
                    and msg == f"{tid} (repo-test): {triage.next_step_line(t)}",
                )

        # Unknown env value falls back to silent (priority="low")
        calls.clear()
        with _env(COXD_NOTIFY_LEAD_REASONS="nonsense"), _patch(loop.notify, "notify_async", rec):
            store.create_task("task-test-unk-env", "repo-test", "Brief", "/tmp/wt")
            loop._terminal("task-test-unk-env", "needs_human", "gate-red")
            check(
                "unknown COXD_NOTIFY_LEAD_REASONS treated as silent",
                len(calls) == 1 and calls[0][2] == "low",
            )


def test_lead_mode_off() -> None:
    with _fresh_home(), _env(COXD_NOTIFY_LEAD_REASONS="off"):
        calls, rec = _async_recorder()
        with _patch(loop.notify, "notify_async", rec):
            store.create_task("task-test-off-lead", "repo-test", "Brief", "/tmp/wt")
            loop._terminal("task-test-off-lead", "needs_human", "gate-red")
            check("off mode: no send for lead reason", len(calls) == 0)

            store.create_task("task-test-off-owner", "repo-test", "Brief", "/tmp/wt")
            loop._terminal("task-test-off-owner", "needs_human", "pr-error")
            check(
                "off mode: owner-only still sends high",
                len(calls) == 1 and calls[0][2] == "high",
            )


def test_lead_mode_high() -> None:
    with _fresh_home(), _env(COXD_NOTIFY_LEAD_REASONS="high"):
        calls, rec = _async_recorder()
        with _patch(loop.notify, "notify_async", rec):
            store.create_task("task-test-high-lead", "repo-test", "Brief", "/tmp/wt")
            loop._terminal("task-test-high-lead", "needs_human", "review-findings")
            check(
                "high mode: lead reason sends high",
                len(calls) == 1 and calls[0][2] == "high",
            )

            store.create_task(
                "task-test-high-agy", "repo-test", "Brief", "/tmp/wt", lane="agy-handoff"
            )
            loop._terminal("task-test-high-agy", "needs_human", "agy-push-error")
            check(
                "high mode: agy lead error sends high",
                len(calls) == 2 and calls[1][2] == "high",
            )


def test_agy_lane_routing_and_queue_listing() -> None:
    with _fresh_home(), _env(COXD_AGY_PING_DEBOUNCE_S="0"):
        async_calls, async_rec = _async_recorder()
        sync_calls, sync_rec = _sync_recorder()

        # agy-push-error gives no notify_async call in default mode
        store.create_task("task-test-agy-err", "repo-test", "Brief", "/tmp/wt", lane="agy-handoff")
        with _patch(loop.notify, "notify_async", async_rec):
            loop._terminal("task-test-agy-err", "needs_human", "agy-push-error")
        check("agy-push-error sends no notify_async", len(async_calls) == 0)

        # Owner-only on agy lane still sends high from _terminal
        store.create_task(
            "task-test-agy-owner", "repo-test", "Brief", "/tmp/wt", lane="agy-handoff"
        )
        with _patch(loop.notify, "notify_async", async_rec):
            loop._terminal("task-test-agy-owner", "needs_human", "pr-error")
        check(
            "agy owner-only reason sends high from _terminal",
            len(async_calls) == 1 and async_calls[0][2] == "high",
        )

        err_task = store.get_task("task-test-agy-err")
        owner_err_task = store.get_task("task-test-agy-owner")
        archived_err = {**err_task, "id": "task-test-agy-arch", "archived_at": 50.0}
        claude_err = {**err_task, "id": "task-test-claude-err", "lane": None}

        # Errors alone without ready or merge message due -> no send
        with (
            _patch(notify, "notify", sync_rec),
            _patch(
                agy_handoff,
                "queue_inputs",
                lambda: ([err_task, owner_err_task, archived_err, claude_err], {}, {}, {}),
            ),
        ):
            out = agy_handoff.notify_queue(now=100.0)
        check("errors alone wait for next ready/merge message", out == [] and len(sync_calls) == 0)

        # Ready message due -> carries agy non-owner-only error once
        ready1 = _ready_task("task-test-ready-1", issue=11, created=10.0)
        evs1 = {"task-test-ready-1": [_plan_ev(["a.py"])]}
        snap1 = ([ready1, err_task, owner_err_task, archived_err, claude_err], evs1, {}, {})
        with (
            _patch(notify, "notify", sync_rec),
            _patch(agy_handoff, "queue_inputs", lambda: snap1),
        ):
            out = agy_handoff.notify_queue(now=200.0)
        check("ready message sent with error line", out == ["ntfy"] and len(sync_calls) == 1)
        msg1 = sync_calls[-1]["message"]
        check(
            "queue message contains task id and reason",
            "errors: task-test-agy-err (agy-push-error)" in msg1,
        )
        check(
            "owner-only, archived, and claude-lane errors excluded",
            "task-test-agy-owner" not in msg1
            and "task-test-agy-arch" not in msg1
            and "task-test-claude-err" not in msg1,
        )

        # Second run with another ready message does NOT repeat already-listed error
        ready2 = _ready_task("task-test-ready-2", issue=12, created=20.0)
        evs2 = {
            "task-test-ready-1": [_plan_ev(["a.py"])],
            "task-test-ready-2": [_plan_ev(["b.py"])],
        }
        with (
            _patch(notify, "notify", sync_rec),
            _patch(
                agy_handoff,
                "queue_inputs",
                lambda: ([ready1, ready2, err_task], evs2, {}, {}),
            ),
        ):
            out2 = agy_handoff.notify_queue(now=300.0)
        check("second ready message sent", out2 == ["ntfy"] and len(sync_calls) == 2)
        check(
            "second run does not repeat already-listed error",
            "task-test-agy-err" not in sync_calls[-1]["message"],
        )

        # Task re-enters needs_human (changed updated) -> listed again in merge-order message
        reentered = {
            **err_task,
            "reason": "agy-fetch-error",
            "updated": float(err_task["updated"]) + 50.0,
        }
        pr1 = {
            **_ready_task("task-test-pr-1", issue=21, created=30.0),
            "state": "pr_ready",
            "pr_url": "https://github.com/org-test/repo-test/pull/21",
        }
        evs3 = {**evs2, "task-test-pr-1": [_plan_ev(["c.py"])]}
        with (
            _patch(notify, "notify", sync_rec),
            _patch(
                agy_handoff,
                "queue_inputs",
                lambda: ([ready1, ready2, pr1, reentered], evs3, {}, {}),
            ),
        ):
            out3 = agy_handoff.notify_queue(now=400.0)
        check("merge-order message sent", out3 == ["ntfy"] and len(sync_calls) == 3)
        check(
            "re-entered error appended to merge-order message",
            "errors: task-test-agy-err (agy-fetch-error)" in sync_calls[-1]["message"],
        )


def test_agy_queue_error_send_failure_and_modes() -> None:
    with _fresh_home() as home, _env(COXD_AGY_PING_DEBOUNCE_S="0"):
        # Corrupt errors_listed in state file is sanitised cleanly
        (home / "agy_notify_state.json").write_text(
            json.dumps({"errors_listed": {"bad-bool": True, "bad-str": "nope", "ok": 12.5}}),
            encoding="utf-8",
        )
        loaded = agy_handoff._load_notify_state()
        check("errors_listed sanitised on load", loaded["errors_listed"] == {"ok": 12.5})

        err_task = {
            "id": "task-test-fail-err",
            "repo": "repo-test",
            "repo_path": "/tmp/repo-test",
            "brief": "Brief",
            "intent": "Brief",
            "state": "needs_human",
            "reason": "agy-base-error",
            "lane": "agy-handoff",
            "pr_url": None,
            "archived_at": None,
            "created": 10.0,
            "updated": 15.0,
        }
        ready1 = _ready_task("task-test-fail-r1", issue=31, created=10.0)
        evs1 = {"task-test-fail-r1": [_plan_ev(["x.py"])]}

        def boom(*_a, **_k):
            raise RuntimeError("transient send failure")

        sync_calls, sync_rec = _sync_recorder()
        with _patch(agy_handoff, "queue_inputs", lambda: ([ready1, err_task], evs1, {}, {})):
            with _patch(notify, "notify", boom):
                out1 = agy_handoff.notify_queue(now=100.0)
            check("failed send returns empty", out1 == [])
            check(
                "failed send does not mark error listed",
                "task-test-fail-err" not in agy_handoff._load_notify_state()["errors_listed"],
            )

            # In off and high modes, error listing is skipped
            for mode in ("off", "high"):
                sync_calls.clear()
                ready_m = _ready_task(f"task-test-mode-{mode}", issue=32, created=10.0)
                evs_m = {f"task-test-mode-{mode}": [_plan_ev([f"{mode}.py"])]}
                with (
                    _env(COXD_NOTIFY_LEAD_REASONS=mode),
                    _patch(notify, "notify", sync_rec),
                    _patch(
                        agy_handoff,
                        "queue_inputs",
                        lambda r=ready_m, e=evs_m: ([r, err_task], e, {}, {}),
                    ),
                ):
                    agy_handoff.notify_queue(now=150.0)
                check(
                    f"mode={mode}: queue message omits errors line",
                    len(sync_calls) == 1 and "errors:" not in sync_calls[0]["message"],
                )

            # Next silent send retries and marks error listed
            sync_calls.clear()
            with _patch(notify, "notify", sync_rec):
                out2 = agy_handoff.notify_queue(now=200.0)
            check(
                "retry after failed send lists error and marks it",
                out2 == ["ntfy"]
                and len(sync_calls) == 1
                and "errors: task-test-fail-err (agy-base-error)" in sync_calls[0]["message"]
                and "task-test-fail-err" in agy_handoff._load_notify_state()["errors_listed"],
            )


if __name__ == "__main__":
    for test_fn in (
        test_triage_owner_only,
        test_owner_only_reasons_high,
        test_lead_reasons_default_silent_and_unknown_env,
        test_lead_mode_off,
        test_lead_mode_high,
        test_agy_lane_routing_and_queue_listing,
        test_agy_queue_error_send_failure_and_modes,
    ):
        test_fn()
    print("FAILED" if fails else "all passed")
    sys.exit(1 if fails else 0)
