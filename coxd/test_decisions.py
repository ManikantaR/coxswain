"""Unit tests for coxd/decisions.py, STATUS.md integration, watchdog reminders,
and GET /api/decisions.

No network calls; uses invented task/repo/issue identifiers only.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-decisions-init-"))

import ci_triage  # noqa: E402
import decisions  # noqa: E402
import intake  # noqa: E402
import notify  # noqa: E402
import registry  # noqa: E402
import status  # noqa: E402
import store  # noqa: E402
import triage  # noqa: E402


@contextmanager
def _fresh_home():
    prev = os.environ.get("COXD_HOME")
    tmp = tempfile.mkdtemp(prefix="coxd-decisions-")
    os.environ["COXD_HOME"] = tmp
    decisions._reset_pii_cache()
    try:
        yield Path(tmp)
    finally:
        decisions._reset_pii_cache()
        if prev is None:
            os.environ.pop("COXD_HOME", None)
        else:
            os.environ["COXD_HOME"] = prev
        shutil.rmtree(tmp, ignore_errors=True)


@contextmanager
def _patch(obj: object, attr: str, value: object):
    old = getattr(obj, attr)
    setattr(obj, attr, value)
    try:
        yield
    finally:
        setattr(obj, attr, old)


def _set_event_ts(task_id: str, kind: str, ts: float) -> None:
    with store._conn() as c:
        c.execute(
            "UPDATE events SET ts=? WHERE task_id=? AND kind=?",
            (ts, task_id, kind),
        )


def test_needs_human_gate_red_and_exact_age() -> None:
    with _fresh_home():
        store.create_task("task-test-1", "repo-test-a", "fix gate", "/tmp/wt-1")
        store.set_state("task-test-1", "needs_human", "gate-red")
        _set_event_ts("task-test-1", "state", 1000.0)

        items = decisions.collect(now=4600.0, gh_fetch=lambda _slug: [])
        assert len(items) == 1
        item = items[0]
        assert item["key"] == "needs_human:task-test-1"
        assert item["kind"] == "needs_human"
        assert item["repo"] == "repo-test-a"
        assert item["task_id"] == "task-test-1"
        assert item["since"] == 1000.0
        assert item["age_s"] == 3600.0
        assert "POST /api/task/task-test-1/resume" in item["action"]
        assert triage.triage("gate-red")["next_step"] in item["action"]


def test_needs_human_excludes_transient_and_stopped_by_user() -> None:
    with _fresh_home():
        store.create_task("task-test-werr", "repo-test-a", "worker err", "/tmp/wt-w")
        store.set_state("task-test-werr", "needs_human", "worker-error")

        store.create_task("task-test-rerr", "repo-test-a", "review err", "/tmp/wt-r")
        store.set_state("task-test-rerr", "needs_human", "review-error")

        store.create_task("task-test-stop", "repo-test-a", "user stopped", "/tmp/wt-s")
        store.set_state("task-test-stop", "needs_human", "stopped-by-user")

        items = decisions.collect(now=5000.0, gh_fetch=lambda _slug: [])
        assert items == []

        # Once auto-retry has been used and task is still needs_human, it surfaces.
        store.append_event("task-test-werr", triage.AUTO_RETRY_EVENT, {"reason": "worker-error"})
        store.append_event("task-test-rerr", triage.AUTO_RETRY_EVENT, {"reason": "review-error"})
        items = decisions.collect(now=5000.0, gh_fetch=lambda _slug: [])
        keys = {i["key"] for i in items}
        assert keys == {"needs_human:task-test-werr", "needs_human:task-test-rerr"}
        assert "needs_human:task-test-stop" not in keys


def test_benign_states_and_archived_never_appear() -> None:
    with _fresh_home():
        store.create_task("task-test-q", "repo-test-a", "queued task", "/tmp/wt-q")
        store.create_task("task-test-run", "repo-test-a", "running task", "/tmp/wt-run")
        store.set_state("task-test-run", "running")
        store.create_task("task-test-pr", "repo-test-a", "pr ready", "/tmp/wt-pr")
        store.set_state("task-test-pr", "pr_ready")
        store.create_task("task-test-landed", "repo-test-a", "landed task", "/tmp/wt-l")
        store.set_state("task-test-landed", "landed")
        store.append_event("task-test-landed", "deployed", {"sha": "abc1234"})
        store.create_task("task-test-arch", "repo-test-a", "archived stuck", "/tmp/wt-a")
        store.set_state("task-test-arch", "needs_human", "gate-red")
        store.archive_task("task-test-arch")

        assert decisions.collect(now=10_000.0, gh_fetch=lambda _slug: []) == []


def test_deploy_held_lifecycle_and_transient_exclusion() -> None:
    with _fresh_home():
        store.create_task("task-test-held", "repo-test-a", "deploy held", "/tmp/wt-h")
        store.set_state("task-test-held", "landed")
        store.append_event(
            "task-test-held",
            "deploy-held",
            {"reason": "changes since the last deploy include migrations"},
        )
        _set_event_ts("task-test-held", "deploy-held", 2000.0)

        store.create_task("task-test-busy", "repo-test-a", "busy deploy", "/tmp/wt-b")
        store.set_state("task-test-busy", "landed")
        store.append_event(
            "task-test-busy",
            "deploy-held",
            {"reason": "another deploy for this repo is running"},
        )

        items = decisions.collect(now=5600.0, gh_fetch=lambda _slug: [])
        assert [i["key"] for i in items] == ["deploy-held:task-test-held"]
        item = items[0]
        assert item["kind"] == "deploy-held"
        assert item["since"] == 2000.0
        assert item["age_s"] == 3600.0
        assert item["action"] == "POST /api/task/task-test-held/deploy"
        assert "migrations" in item["summary"]

        # Disappears after a later `deployed` event.
        store.append_event("task-test-held", "deployed", {"sha": "deadbeef"})
        assert decisions.collect(now=6000.0, gh_fetch=lambda _slug: []) == []


def test_automerge_proposal_only_for_proposed_merge_level() -> None:
    with _fresh_home():
        registry.save("repo-test-manual", {"merge_level": "manual"})
        registry.save("repo-test-auto", {"merge_level": "auto"})
        registry.save("repo-test-a", {"merge_level": "proposed"})

        store.create_task("task-test-s1", "repo-test-a", "clean 1", "/tmp/wt-1")
        store.set_state("task-test-s1", "landed")
        store.record_merge("repo-test-a", True, task_id="task-test-s1")
        _set_event_ts("task-test-s1", "streak", 1500.0)

        items = decisions.collect(now=5100.0, gh_fetch=lambda _slug: [])
        assert [i["key"] for i in items] == ["automerge-proposal:repo-test-a"]
        item = items[0]
        assert item["kind"] == "automerge-proposal"
        assert item["repo"] == "repo-test-a"
        assert item["task_id"] is None
        assert item["since"] == 1500.0
        assert item["age_s"] == 3600.0
        assert item["action"] == "POST /api/repo/repo-test-a/approve-auto-merge"

        # Fallback when no streak event exists: oldest task update.
        registry.save("repo-test-b", {"merge_level": "proposed"})
        store.create_task("task-test-b1", "repo-test-b", "task b", "/tmp/wt-b1")
        with store._conn() as c:
            c.execute("UPDATE tasks SET updated=? WHERE id=?", (1200.0, "task-test-b1"))
        items_b = [
            i for i in decisions.collect(now=4800.0, gh_fetch=lambda _slug: [])
            if i["repo"] == "repo-test-b"
        ]
        assert len(items_b) == 1
        assert items_b[0]["since"] == 1200.0
        assert items_b[0]["age_s"] == 3600.0


def test_waiting_quota_task() -> None:
    with _fresh_home():
        store.create_task("task-test-q1", "repo-test-a", "quota task", "/tmp/wt-q1")
        store.set_state("task-test-q1", "waiting_quota", "usage limit (implement)")
        _set_event_ts("task-test-q1", "state", 3000.0)

        items = decisions.collect(now=6600.0, gh_fetch=lambda _slug: [])
        assert len(items) == 1
        item = items[0]
        assert item["key"] == "waiting_quota:task-test-q1"
        assert item["kind"] == "waiting_quota"
        assert item["since"] == 3000.0
        assert item["age_s"] == 3600.0
        assert item["action"] == 'POST /api/task/task-test-q1/release-quota {"all":true}'


def test_pii_block_issues_dedupe_and_error_degradation() -> None:
    with _fresh_home():
        fake_repos = [{"name": "repo-test-a", "path": "/tmp/repo-test-a"}]
        updated_iso = "2026-12-01T10:00:00Z"
        updated_ts = datetime(2026, 12, 1, 10, 0, 0, tzinfo=UTC).timestamp()
        now_ts = updated_ts + 7200.0

        # Issue #8 is only in GitHub; issue #7 is already covered by a needs_human task.
        store.create_task(
            "task-test-pii",
            "repo-test-a",
            "Fix issue\n\nGitHub issue: https://github.com/owner-test/repo-test-a/issues/7",
            "/tmp/wt-pii",
        )
        store.set_state("task-test-pii", "needs_human", "pii-block")
        _set_event_ts("task-test-pii", "state", updated_ts - 100.0)

        def fake_fetch(slug: str) -> list[dict]:
            assert slug == "owner-test/repo-test-a"
            return [
                {
                    "number": 7,
                    "title": "Covered by task",
                    "url": "https://github.com/owner-test/repo-test-a/issues/7",
                    "updatedAt": updated_iso,
                },
                {
                    "number": 8,
                    "title": "Unpicked PII issue",
                    "url": "https://github.com/owner-test/repo-test-a/issues/8",
                    "updatedAt": updated_iso,
                },
            ]

        def failing_fetch(_slug: str) -> list[dict]:
            raise RuntimeError("gh failed")

        with (
            _patch(intake, "enabled_repos", lambda: fake_repos),
            _patch(ci_triage, "repo_slug", lambda _p: "owner-test/repo-test-a"),
        ):
            items = decisions.collect(now=now_ts, gh_fetch=fake_fetch)
            keys = [i["key"] for i in items]
            assert keys == ["needs_human:task-test-pii", "pii-block:repo-test-a#8"]
            pii_item = items[1]
            assert pii_item["kind"] == "pii-block"
            assert pii_item["repo"] == "repo-test-a"
            assert pii_item["task_id"] is None
            assert pii_item["since"] == updated_ts
            assert pii_item["age_s"] == 7200.0
            assert "coxd-ready" in pii_item["action"]

            # Fetch error degrades cleanly to no PII items without raising.
            err_items = decisions.collect(now=now_ts, gh_fetch=failing_fetch)
            assert [i["key"] for i in err_items] == ["needs_human:task-test-pii"]

            # Default fetcher caches for 60s across calls.
            calls: list[list[str]] = []

            def fake_subproc(cmd, **_kwargs):
                calls.append(list(cmd))
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        [
                            {
                                "number": 9,
                                "title": "Cached issue",
                                "url": "https://github.com/owner-test/repo-test-a/issues/9",
                                "updatedAt": updated_iso,
                            }
                        ]
                    ),
                    stderr="",
                )

            with _patch(decisions.subprocess, "run", fake_subproc):
                first = decisions.collect(now=now_ts)
                second = decisions.collect(now=now_ts + 30.0)
                third = decisions.collect(now=now_ts + 61.0)
            assert len(calls) == 2
            assert any(i["key"] == "pii-block:repo-test-a#9" for i in first)
            assert any(i["key"] == "pii-block:repo-test-a#9" for i in second)
            assert any(i["key"] == "pii-block:repo-test-a#9" for i in third)


def test_reminders_24h_window_and_pruning() -> None:
    with _fresh_home() as home:
        sent: list[tuple[str, str]] = []

        def fake_notify(title: str, msg: str, priority: str = "default", copy_text=None,
                        **kw) -> None:
            sent.append((title, msg))

        item1 = {
            "key": "needs_human:task-test-1",
            "kind": "needs_human",
            "repo": "repo-test-a",
            "task_id": "task-test-1",
            "summary": "[gate-red] fix tests",
            "since": 1000.0,
            "age_s": 100.0,
            "action": "POST /api/task/task-test-1/resume — fix gate",
        }
        item2 = {
            "key": "waiting_quota:task-test-2",
            "kind": "waiting_quota",
            "repo": "repo-test-a",
            "task_id": "task-test-2",
            "summary": "waiting for quota",
            "since": 1000.0,
            "age_s": 100.0,
            "action": 'POST /api/task/task-test-2/release-quota {"all":true}',
        }

        with _patch(notify, "notify_async", fake_notify):
            due0 = decisions.remind_due([item1, item2], now=2000.0)
            assert [d["key"] for d in due0] == [
                "needs_human:task-test-1",
                "waiting_quota:task-test-2",
            ]
            assert len(sent) == 2  # one queued line per decision, for the next collected message

            # +1 h: inside 24h window -> returns nothing, sends nothing.
            due1 = decisions.remind_due([item1, item2], now=2000.0 + 3600.0)
            assert due1 == []
            assert len(sent) == 2

            # +25 h with item2 resolved -> only item1 returned, item2 pruned from file.
            due2 = decisions.remind_due([item1], now=2000.0 + 25 * 3600.0)
            assert [d["key"] for d in due2] == ["needs_human:task-test-1"]
            assert len(sent) == 3

        saved = json.loads((home / "decisions_reminded.json").read_text(encoding="utf-8"))
        assert set(saved) == {"needs_human:task-test-1"}


def test_watchdog_remind_decisions_never_raises() -> None:
    import watchdog

    with _fresh_home():
        with _patch(decisions, "collect", lambda: (_ for _ in ()).throw(RuntimeError("boom"))):
            watchdog._remind_decisions()


def test_status_render_and_sorting_oldest_first() -> None:
    with _fresh_home():
        empty_md = status.render("repo-test-a")
        assert "## Decisions (0)\n- none\n\nQuota blocked until:" in empty_md

        store.create_task("task-test-new", "repo-test-a", "newer item", "/tmp/wt-new")
        store.set_state("task-test-new", "needs_human", "gate-red")
        _set_event_ts("task-test-new", "state", 9000.0)

        store.create_task("task-test-old", "repo-test-a", "older item", "/tmp/wt-old")
        store.set_state("task-test-old", "waiting_quota", "usage limit")
        _set_event_ts("task-test-old", "state", 1000.0)

        store.create_task("task-test-other", "repo-test-b", "other repo", "/tmp/wt-o")
        store.set_state("task-test-other", "needs_human", "gate-red")
        _set_event_ts("task-test-other", "state", 500.0)

        items = decisions.collect(now=10_000.0, gh_fetch=lambda _slug: [])
        assert [i["key"] for i in items] == [
            "needs_human:task-test-other",
            "waiting_quota:task-test-old",
            "needs_human:task-test-new",
        ]

        md = status.render("repo-test-a")
        assert "## Decisions (2)" in md
        assert "waiting_quota:task-test-old age=" in md
        assert "needs_human:task-test-new age=" in md
        assert "task-test-other" not in md
        assert md.index("## Decisions (2)") < md.index("Quota blocked until:")

        # Best-effort guard: status.render still succeeds if decisions.collect fails.
        with _patch(decisions, "collect", lambda: (_ for _ in ()).throw(RuntimeError("boom"))):
            safe_md = status.render("repo-test-a")
            assert "# repo-test-a — coxd status" in safe_md
            assert "Quota blocked until:" in safe_md


def test_status_render_never_shells_out_to_gh() -> None:
    with _fresh_home():
        decisions._reset_pii_cache()

        def boom(*_a, **_k):
            raise AssertionError("gh must not run from status.render")

        with _patch(decisions.subprocess, "run", boom):
            assert "## Decisions (0)" in status.render("repo-test-a")
            assert decisions.collect(offline=True) == []


def test_api_decisions() -> None:
    prev_owner = os.environ.pop("COXD_OWNER_USER", None)
    prev_secret = os.environ.pop("COXD_PROXY_SECRET", None)
    try:
        with _fresh_home():
            import board
            from starlette.testclient import TestClient

            store.create_task("task-test-api", "repo-test-a", "api test", "/tmp/wt-api")
            store.set_state("task-test-api", "needs_human", "gate-red")
            _set_event_ts("task-test-api", "state", 1000.0)

            client = TestClient(board.app, base_url="http://localhost:8791")
            resp = client.get("/api/decisions")
            assert resp.status_code == 200
            data = resp.json()
            assert data["count"] == 1
            assert len(data["decisions"]) == 1
            row = data["decisions"][0]
            assert row["key"] == "needs_human:task-test-api"
            assert row["kind"] == "needs_human"
            assert row["repo"] == "repo-test-a"
            assert row["task_id"] == "task-test-api"
            assert "POST /api/task/task-test-api/resume" in row["action"]
    finally:
        if prev_owner is not None:
            os.environ["COXD_OWNER_USER"] = prev_owner
        if prev_secret is not None:
            os.environ["COXD_PROXY_SECRET"] = prev_secret


if __name__ == "__main__":
    for _name, _fn in sorted(globals().items()):
        if _name.startswith("test_") and callable(_fn):
            _fn()
            print("ok", _name)
