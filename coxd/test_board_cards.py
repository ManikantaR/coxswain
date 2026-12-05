"""Tests for Board UX 4/5: readable cards, title column/fallback, and reason sentences.

    cd coxd && python -m pytest test_board_cards.py -q
(invented data only; no network calls.)
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-board-cards-"))
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import board  # noqa: E402
import dispatch  # noqa: E402
import rules  # noqa: E402
import store  # noqa: E402
import triage  # noqa: E402
import worktree  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

WORKER_STALLED_SENTENCE = (
    "The worker stopped making progress during the checks. "
    "Resume with a hint, or retry from scratch."
)


def _fresh_home(tmp_path: Path) -> str | None:
    prev = os.environ.get("COXD_HOME")
    os.environ["COXD_HOME"] = str(tmp_path)
    board._reset_agy_queue_cache()
    return prev


def _restore_home(prev: str | None) -> None:
    if prev is None:
        os.environ.pop("COXD_HOME", None)
    else:
        os.environ["COXD_HOME"] = prev
    board._reset_agy_queue_cache()


def test_reason_sentences_table_and_fallbacks() -> None:
    known_codes = sorted(
        set(triage.TRIAGE)
        | set(board.REASON_SENTENCES)
        | {"ci-red", "ci-red: unit tests failed", "gate-red", "worker-stalled"}
    )
    for code in known_codes:
        sent = board.reason_sentence(code, "needs_human")
        assert isinstance(sent, str) and sent.strip(), (code, sent)

    assert board.reason_sentence("worker-stalled", "needs_human") == WORKER_STALLED_SENTENCE
    assert board.reason_sentence("worker-stalled", None) == WORKER_STALLED_SENTENCE

    for unknown in ("mystery-code-99", "internal_panic_xyz", None, "", "   "):
        sent = board.reason_sentence(unknown, "needs_human")
        assert isinstance(sent, str) and sent.strip(), (unknown, sent)
        if unknown and unknown.strip():
            assert unknown not in sent, (unknown, sent)

        sent_no_state = board.reason_sentence(unknown, None)
        assert isinstance(sent_no_state, str) and sent_no_state.strip(), (unknown, sent_no_state)
        if unknown and unknown.strip():
            assert unknown not in sent_no_state, (unknown, sent_no_state)


def test_title_fallback_and_payload_fields() -> None:
    with tempfile.TemporaryDirectory(prefix="coxd-cards-api-") as td:
        prev = _fresh_home(Path(td))
        try:
            brief_with_issue = (
                "Fix widget alignment\n\n"
                "GitHub issue: https://github.com/acme/repo-test/issues/42"
            )
            store.create_task(
                "task-test-1",
                "repo-test",
                brief_with_issue,
                "/tmp/wt-1",
                repo_path="/tmp/repo-test",
                title="Fix widget alignment",
            )
            store.set_state("task-test-1", "needs_human", "worker-stalled")

            store.create_task(
                "task-test-2",
                "repo-test",
                "No title provided",
                "/tmp/wt-2",
                repo_path="/tmp/repo-test",
                title=None,
            )
            store.set_state("task-test-2", "working")

            store.create_task(
                "task-test-3",
                "repo-test",
                "Whitespace title",
                "/tmp/wt-3",
                repo_path="/tmp/repo-test",
                title="   \t  ",
            )
            store.set_state("task-test-3", "pr_ready")

            client = TestClient(board.app, base_url="http://localhost:8791")
            resp = client.get("/api/tasks")
            assert resp.status_code == 200
            rows = {r["id"]: r for r in resp.json()["tasks"]}

            r1 = rows["task-test-1"]
            assert r1["title"] == "Fix widget alignment"
            assert r1["reason"] == "worker-stalled"
            assert r1["status_text"] == WORKER_STALLED_SENTENCE
            assert r1["issue_num"] == 42

            r2 = rows["task-test-2"]
            assert r2["title"] == "task-test-2"
            assert isinstance(r2["status_text"], str) and r2["status_text"].strip()
            assert r2["issue_num"] is None

            r3 = rows["task-test-3"]
            assert r3["title"] == "task-test-3"
            assert isinstance(r3["status_text"], str) and r3["status_text"].strip()

            assert board.task_title({"id": "task-test-4", "title": "  Trim me  "}) == "Trim me"
            assert board.task_title({"id": "task-test-4", "title": "   "}) == "task-test-4"
            assert board.task_title({"id": "task-test-4", "title": None}) == "task-test-4"
        finally:
            _restore_home(prev)


def test_store_migration_adds_title_column_and_allows_none() -> None:
    with tempfile.TemporaryDirectory(prefix="coxd-cards-mig-") as td:
        prev = _fresh_home(Path(td))
        try:
            db = store.db_path()
            db.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(db) as conn:
                conn.execute(
                    "CREATE TABLE tasks("
                    "id TEXT PRIMARY KEY, repo TEXT, brief TEXT, state TEXT, "
                    "reason TEXT, session_id TEXT, worktree TEXT, created REAL, updated REAL)"
                )
                conn.execute(
                    "INSERT INTO tasks(id,repo,brief,state,worktree,created,updated) "
                    "VALUES('task-legacy-1','repo-test','legacy brief','queued','/tmp/wt',1,1)"
                )

            legacy = store.get_task("task-legacy-1")
            assert legacy is not None and "title" in legacy and legacy["title"] is None

            store.create_task("task-test-none", "repo-test", "brief", "/tmp/wt", title=None)
            row_none = store.get_task("task-test-none")
            assert row_none is not None and row_none["title"] is None

            store.create_task(
                "task-test-titled",
                "repo-test",
                "brief",
                "/tmp/wt",
                title="Fix widget alignment",
            )
            row_titled = store.get_task("task-test-titled")
            assert row_titled is not None and row_titled["title"] == "Fix widget alignment"
        finally:
            _restore_home(prev)


def test_dispatch_stores_title() -> None:
    with tempfile.TemporaryDirectory(prefix="coxd-cards-disp-") as td:
        prev = _fresh_home(Path(td))
        repo_dir = Path(td) / "repo-test"
        (repo_dir / ".git").mkdir(parents=True)
        orig_create = worktree.create
        orig_rules = rules.rules_block
        try:
            worktree.create = lambda _rp, tid: Path(td) / "wt" / tid
            rules.rules_block = lambda _name: ""
            tid = dispatch.dispatch(
                repo_dir,
                "Fix widget alignment\n\nDetails",
                title="Fix widget alignment",
            )
            row = store.get_task(tid)
            assert row is not None and row["title"] == "Fix widget alignment"
        finally:
            worktree.create = orig_create
            rules.rules_block = orig_rules
            _restore_home(prev)


def test_static_html_readable_cards() -> None:
    html = board._HTML
    assert "gate≠CI" not in html
    assert "Resume with a note" in html
    assert "Copy id" in html
    assert "Retry from scratch" in html
    assert "expanded=new Set()" in html
    assert "function compactPipe" in html
    assert "function vpipe" in html
    assert "function midTrunc" in html
    assert "t.title" in html.split("function cardKey")[1].split("\n")[0]
    assert "expanded.has(t.id)" in html.split("function cardKey")[1].split("\n")[0]
    k_seg = html.split("const k=JSON.stringify")[1][:400]
    assert "t.title" in k_seg and "expanded.has(t.id)" in k_seg
    stop_js = html.split("const spb=c.querySelector")[1].split("const rtb=c.querySelector")[0]
    assert "confirm(" not in stop_js and "alert(" not in stop_js


if __name__ == "__main__":
    for _name, _fn in sorted(globals().items()):
        if _name.startswith("test_") and callable(_fn):
            _fn()
            print("ok", _name)
