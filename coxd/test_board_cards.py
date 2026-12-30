"""Tests for Board UX 4/5: readable cards, title column/fallback, and reason sentences.

    cd coxd && python -m pytest test_board_cards.py -q
(invented data only; no network calls.)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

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


def test_landed_compact_card_and_badge_markers() -> None:
    html = board._HTML
    assert "card one" in html
    assert "✓ Landed" in html
    assert "PR merged into main" in html
    badge_line = html.split("const BADGE=")[1].split("\n")[0]
    assert "✓ merged" not in badge_line
    assert "data-mode=archive" in html
    ck_line = html.split("function cardKey")[1].split("\n")[0]
    assert "t.merged_at" in ck_line and "t.deployed_at" in ck_line and "t.pr_url" in ck_line
    sig_seg = html.split("const k=JSON.stringify")[1].split("\n")[0]
    assert "t.merged_at" in sig_seg and "t.deployed_at" in sig_seg and "t.pr_url" in sig_seg


def test_deployable_and_last_deploy_at_payload() -> None:
    with tempfile.TemporaryDirectory(prefix="coxd-cards-deploy-") as td:
        prev = _fresh_home(Path(td))
        orig_has_deploy = board._repo_has_deploy
        board._repo_has_deploy = lambda _repo: True
        try:
            store.create_task("task-test-1", "demo-repo-test", "Ship feature", "/tmp/wt-1")
            store.set_state("task-test-1", "landed", "merged")
            store.create_task("task-test-2", "demo-repo-test", "Earlier task", "/tmp/wt-2")
            store.set_state("task-test-2", "landed", "merged")

            p0 = board._tasks_payload()
            r1 = next(r for r in p0["tasks"] if r["id"] == "task-test-1")
            assert r1["deployable"] is True
            assert r1["merged_at"] is not None
            assert r1["deployed_at"] is None
            assert r1["last_deploy_at"] is None

            merged_ts = float(r1["merged_at"])
            store.append_event("task-test-2", "deployed", {"command": "./deploy.sh"})
            with store._conn() as conn:
                conn.execute(
                    "UPDATE events SET ts=? WHERE task_id=? AND kind='deployed'",
                    (merged_ts - 60.0, "task-test-2"),
                )
            p1 = board._tasks_payload()
            r1_before = next(r for r in p1["tasks"] if r["id"] == "task-test-1")
            assert r1_before["deployable"] is True
            assert r1_before["last_deploy_at"] == merged_ts - 60.0

            with store._conn() as conn:
                conn.execute(
                    "UPDATE events SET ts=? WHERE task_id=? AND kind='deployed'",
                    (merged_ts + 60.0, "task-test-2"),
                )
            p2 = board._tasks_payload()
            r1_after = next(r for r in p2["tasks"] if r["id"] == "task-test-1")
            assert r1_after["deployable"] is False
            assert r1_after["last_deploy_at"] == merged_ts + 60.0
        finally:
            board._repo_has_deploy = orig_has_deploy
            _restore_home(prev)


def test_deploy_in_flight_does_not_cover_later_merge() -> None:
    with tempfile.TemporaryDirectory(prefix="coxd-cards-inflight-") as td:
        prev = _fresh_home(Path(td))
        orig_has_deploy = board._repo_has_deploy
        board._repo_has_deploy = lambda _repo: True
        try:
            store.create_task("task-test-a", "demo-repo-test", "A", "/tmp/wt-a")
            store.set_state("task-test-a", "landed", "merged")
            store.append_event("task-test-a", "deploy-start", {"sha": "a" * 40})
            store.create_task("task-test-b", "demo-repo-test", "B", "/tmp/wt-b")
            store.set_state("task-test-b", "landed", "merged")
            store.append_event("task-test-a", "deployed", {"sha": "a" * 40})
            rows = {r["id"]: r for r in board._tasks_payload()["tasks"]}
            b_merged = float(rows["task-test-b"]["merged_at"])
            with store._conn() as conn:  # deploy started before B merged, finished after
                upd = "UPDATE events SET ts=? WHERE task_id='task-test-a' AND kind=?"
                conn.execute(upd, (b_merged - 30.0, "deploy-start"))
                conn.execute(upd, (b_merged + 30.0, "deployed"))
            rows = {r["id"]: r for r in board._tasks_payload()["tasks"]}
            assert rows["task-test-b"]["deployable"] is True
            assert rows["task-test-b"]["last_deploy_at"] == b_merged - 30.0
        finally:
            board._repo_has_deploy = orig_has_deploy
            _restore_home(prev)


def test_archive_landed_task_endpoint() -> None:
    with tempfile.TemporaryDirectory(prefix="coxd-cards-arch-") as td:
        prev = _fresh_home(Path(td))
        try:
            store.create_task("task-test-arch", "demo-repo-test", "Landed fix", "/tmp/wt-a")
            store.set_state("task-test-arch", "landed", "merged")
            client = TestClient(board.app, base_url="http://localhost:8791")
            resp = client.post("/api/task/task-test-arch/archive")
            assert resp.status_code == 200 and resp.json() == {"ok": True}
            row = store.get_task("task-test-arch")
            assert row is not None and store.is_archived(row)
            vis = client.get("/api/tasks").json()["tasks"]
            assert not any(r["id"] == "task-test-arch" for r in vis)
            all_rows = client.get("/api/tasks?all=1").json()["tasks"]
            arch_row = next(r for r in all_rows if r["id"] == "task-test-arch")
            assert arch_row["archived"] is True
        finally:
            _restore_home(prev)


def test_recent_limit_and_show_all_markers() -> None:
    with tempfile.TemporaryDirectory(prefix="coxd-cards-recent-") as td:
        prev = _fresh_home(Path(td))
        try:
            for idx in range(1, 9):
                tid = f"task-test-r{idx}"
                store.create_task(tid, "demo-repo-test", f"Task {idx}", f"/tmp/wt-{idx}")
                store.set_state(tid, "landed", "merged")
            client = TestClient(board.app, base_url="http://localhost:8791")
            tasks = client.get("/api/tasks").json()["tasks"]
            assert len([t for t in tasks if t["state"] == "landed"]) == 8
            html = board._HTML
            assert "RECENT_LIMIT=5" in html
            assert "Show all (" in html
            assert "Show fewer" in html
            assert "g.slice(0,RECENT_LIMIT)" in html and "g.length>RECENT_LIMIT" in html
        finally:
            _restore_home(prev)


def test_overflow_menu_and_css_markers() -> None:
    html = board._HTML
    assert "aria-haspopup=menu" in html
    assert "role=menu" in html
    assert "role=menuitem" in html
    assert "e.key==='Escape'" in html
    assert ".crow{display:flex;flex-wrap:wrap" in html
    assert ".vpipe{display:flex;flex-direction:row" in html
    assert "@media(max-width:600px)" in html
    assert ".card.one{" in html
    assert ".gbtn{" in html
    assert ".ovf{" in html and ".ovm{" in html


def test_archive_api_rules() -> None:
    with tempfile.TemporaryDirectory(prefix="coxd-cards-arch-api-") as td:
        prev = _fresh_home(Path(td))
        try:
            store.create_task("task-test-pr", "demo-repo-test", "PR ready", "/tmp/wt-pr")
            store.set_state("task-test-pr", "pr_ready")
            store.create_task("task-test-nh", "demo-repo-test", "Needs human", "/tmp/wt-nh")
            store.set_state("task-test-nh", "needs_human", "gate-red")
            store.create_task("task-test-land", "demo-repo-test", "Landed", "/tmp/wt-land")
            store.set_state("task-test-land", "landed", "merged")

            client = TestClient(board.app, base_url="http://localhost:8791")

            r_pr = client.post("/api/task/task-test-pr/archive")
            assert r_pr.status_code == 400
            assert "close the PR instead" in r_pr.json()["error"]
            pr_row = store.get_task("task-test-pr")
            assert pr_row is not None and not pr_row.get("archived_at")

            r_nh = client.post("/api/task/task-test-nh/archive")
            assert r_nh.status_code == 200 and r_nh.json() == {"ok": True}
            nh_row = store.get_task("task-test-nh")
            assert nh_row is not None and nh_row.get("archived_at") is not None

            r_land = client.post("/api/task/task-test-land/archive")
            assert r_land.status_code == 200 and r_land.json() == {"ok": True}

            r_404 = client.post("/api/task/task-test-missing/archive")
            assert r_404.status_code == 404
        finally:
            _restore_home(prev)


def test_archive_payload_metadata_and_tab_visibility() -> None:
    with tempfile.TemporaryDirectory(prefix="coxd-cards-arch-meta-") as td:
        prev = _fresh_home(Path(td))
        try:
            store.create_task("task-test-manual", "demo-repo-test", "Manual", "/tmp/wt-m")
            store.set_state("task-test-manual", "needs_human", "review-findings")
            store.archive_task("task-test-manual")

            store.create_task("task-test-auto", "demo-repo-test", "Auto", "/tmp/wt-a")
            store.set_state("task-test-auto", "landed", "merged")
            old_ts = time.time() - (store.ARCHIVE_DAYS + 3) * 86400
            with store._conn() as conn:
                conn.execute("UPDATE tasks SET updated=? WHERE id=?", (old_ts, "task-test-auto"))

            store.create_task("task-test-pr-open", "demo-repo-test", "Open PR", "/tmp/wt-p")
            store.set_state("task-test-pr-open", "pr_ready")

            store.create_task("task-test-nh-open", "demo-repo-test", "Needs you", "/tmp/wt-n")
            store.set_state("task-test-nh-open", "needs_human", "gate-red")

            default_p = board._tasks_payload()
            default_ids = {r["id"] for r in default_p["tasks"]}
            assert "task-test-manual" not in default_ids
            assert "task-test-auto" not in default_ids
            assert "task-test-pr-open" in default_ids
            assert "task-test-nh-open" in default_ids
            assert default_p["archived"] == 2

            all_p = board._tasks_payload(show_archived=True)
            by_id = {r["id"]: r for r in all_p["tasks"]}

            r_man = by_id["task-test-manual"]
            assert r_man["archived"] is True
            assert r_man["archive_kind"] == "manual"
            assert r_man["archived_at"] is not None

            r_auto = by_id["task-test-auto"]
            assert r_auto["archived"] is True
            assert r_auto["archive_kind"] == "auto"
            assert r_auto["archived_at"] is None
            assert abs(r_auto["archive_at_est"] - (old_ts + store.ARCHIVE_DAYS * 86400)) < 1e-6

            r_pr = by_id["task-test-pr-open"]
            assert r_pr["archived"] is False
            assert r_pr["archive_kind"] is None
            assert r_pr["archived_at"] is None
            assert r_pr["archivable"] is False

            r_nh = by_id["task-test-nh-open"]
            assert r_nh["archived"] is False
            assert r_nh["archive_kind"] is None
            assert r_nh["archivable"] is True
        finally:
            _restore_home(prev)


def test_safer_archive_html_and_archived_tab_js() -> None:
    html = board._HTML
    assert (
        "Archiving stops coxd resuming and reminding you about this task. Archive?" in html
    )
    assert "==='needs_human'" in html
    assert "showToast('Archived.','Undo'" in html
    assert "8000" in html
    assert "/unarchive" in html
    assert "v-archived" in html
    assert "data-view=archived" in html
    assert "tb-archived" in html

    ck_line = html.split("function cardKey")[1].split("\n")[0]
    assert "t.archived_at" in ck_line and "t.archive_kind" in ck_line

    m = re.search(r"^function archivedRows\(.*$", html, re.M)
    assert m is not None
    assert "t.archived" in m.group(0)

    node = shutil.which("node")
    if node:
        js = (
            m.group(0)
            + "\nconst rows=archivedRows(["
            + "{id:'task-test-open',archived:false,archived_at:999},"
            + "{id:'task-test-old',archived:true,archive_kind:'auto',archive_at_est:100},"
            + "{id:'task-test-new',archived:true,archive_kind:'manual',archived_at:300},"
            + "{id:'task-test-mid',archived:true,archive_kind:'auto',archive_at_est:200}"
            + "]);console.log(JSON.stringify(rows.map(r=>r.id)));"
        )
        res = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stderr
        assert json.loads(res.stdout) == [
            "task-test-new",
            "task-test-mid",
            "task-test-old",
        ]


def _action_row_html(task: dict) -> str | None:
    node = shutil.which("node")
    if not node:
        return None
    html = board._HTML
    fns = []
    for name in ("visArch", "archBtn", "ovHtml", "primHtml", "runOnlyHtml", "actionRow"):
        m = re.search(rf"^function {name}\(.*$", html, re.M)
        assert m is not None, name
        fns.append(m.group(0))
    js = (
        "const esc=s=>String(s);const prNumOf=()=>null;const open=new Set();"
        "let FACTORY_PAUSED=false;"
        "const planL=()=>'Plan';const amFmt=()=>'';const num=x=>typeof x==='number';\n"
        + "\n".join(fns)
        + "\nconsole.log(JSON.stringify(actionRow("
        + json.dumps(task)
        + ")));"
    )
    res = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def _split_menu(row: str) -> tuple[str, str]:
    i = row.find("<div class=ovf>")
    return (row, "") if i < 0 else (row[:i], row[i:])


def test_visible_archive_on_landed_and_failed_action_row() -> None:
    for state in ("landed", "failed"):
        row = _action_row_html(
            {"id": "task-test-x", "state": state, "archivable": True, "archived": False}
        )
        if row is None:
            return
        outside, menu = _split_menu(row)
        assert 'class="gbtn arb" data-mode=archive' in outside
        assert f'data-state="{state}"' in outside
        assert "data-mode=archive" not in menu


def test_needs_human_archive_stays_in_menu_and_pr_ready_has_none() -> None:
    row = _action_row_html(
        {"id": "task-test-nh", "state": "needs_human", "archivable": True, "archived": False}
    )
    if row is None:
        return
    outside, menu = _split_menu(row)
    assert "data-mode=archive" not in outside
    assert 'role=menuitem class=arb data-mode=archive data-state="needs_human"' in menu
    assert "Archiving stops coxd resuming" in board._HTML
    row = _action_row_html(
        {"id": "task-test-pr", "state": "pr_ready", "archivable": False, "archived": False}
    )
    assert row is not None and "data-mode=archive" not in row
    row = _action_row_html(
        {"id": "task-test-arc", "state": "landed", "archivable": False, "archived": True}
    )
    assert row is not None
    assert "data-mode=unarchive" in row and "data-mode=archive " not in row
    assert "gbtn arb" not in row


def test_visible_archive_in_collapsed_cards_source() -> None:
    html = board._HTML
    mini = html.split("if(!isExp&&(t.state==='landed'||t.archived)){")[1].split("}else{")[0]
    assert "(visArch(t)?archBtn(t):'')+ovHtml(ov)" in mini
    assert "else if(t.archivable&&!visArch(t))ov.push(archBtn(t,true))" in mini
    assert "primHtml(t,prNum)||visArch(t)" in html


def test_auto_archive_payload_hours_and_timestamps() -> None:
    with tempfile.TemporaryDirectory(prefix="coxd-cards-aa-") as td:
        prev = _fresh_home(Path(td))
        prev_aa = os.environ.get("COXD_AUTO_ARCHIVE_LANDED_HOURS")
        try:
            store.create_task("task-test-aa-1", "demo-repo-test", "Landed task", "/tmp/wt-aa-1")
            store.set_state("task-test-aa-1", "landed", "merged")
            store.create_task("task-test-aa-2", "demo-repo-test", "Working task", "/tmp/wt-aa-2")
            store.set_state("task-test-aa-2", "working")

            os.environ.pop("COXD_AUTO_ARCHIVE_LANDED_HOURS", None)
            p_def = board._tasks_payload()
            assert p_def["auto_archive_hours"] == 24.0
            rows_def = {r["id"]: r for r in p_def["tasks"]}
            assert rows_def["task-test-aa-1"]["auto_archive_at"] == pytest.approx(
                rows_def["task-test-aa-1"]["merged_at"] + 24.0 * 3600
            )
            assert "auto_archive_at" not in rows_def["task-test-aa-2"]

            os.environ["COXD_AUTO_ARCHIVE_LANDED_HOURS"] = "6"
            p_6 = board._tasks_payload()
            assert p_6["auto_archive_hours"] == 6.0
            rows_6 = {r["id"]: r for r in p_6["tasks"]}
            assert rows_6["task-test-aa-1"]["auto_archive_at"] == pytest.approx(
                rows_6["task-test-aa-1"]["merged_at"] + 6.0 * 3600
            )
            assert "auto_archive_at" not in rows_6["task-test-aa-2"]

            os.environ["COXD_AUTO_ARCHIVE_LANDED_HOURS"] = "0"
            p_0 = board._tasks_payload()
            assert p_0["auto_archive_hours"] == 0
            rows_0 = {r["id"]: r for r in p_0["tasks"]}
            assert rows_0["task-test-aa-1"]["auto_archive_at"] is None
            assert "auto_archive_at" not in rows_0["task-test-aa-2"]
        finally:
            if prev_aa is None:
                os.environ.pop("COXD_AUTO_ARCHIVE_LANDED_HOURS", None)
            else:
                os.environ["COXD_AUTO_ARCHIVE_LANDED_HOURS"] = prev_aa
            _restore_home(prev)


def test_auto_archive_card_text_and_signature_markers() -> None:
    html = board._HTML
    assert "archiveText" in html
    assert "Auto-archives in ~" in html
    assert "Auto-archive off" in html
    assert "auto_archive_hours" in html

    ck_line = html.split("function cardKey")[1].split("\n")[0]
    assert "t.auto_archive_at" in ck_line
    sig_line = html.split("const k=JSON.stringify")[1].split("\n")[0]
    assert "t.auto_archive_at" in sig_line
    assert "s.auto_archive_hours" in sig_line

    m = re.search(r"^function archiveText\(.*$", html, re.M)
    assert m is not None
    node = shutil.which("node")
    if node:
        js = (
            m.group(0)
            + "\nconst now=1700000000;\n"
            + "console.log(JSON.stringify([\n"
            + "  archiveText({auto_archive_at: now + 5 * 3600}, 24, now),\n"
            + "  archiveText({auto_archive_at: now + 30 * 60}, 24, now),\n"
            + "  archiveText({auto_archive_at: now - 10}, 24, now),\n"
            + "  archiveText({auto_archive_at: null}, 0, now),\n"
            + "]));"
        )
        res = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
        assert res.returncode == 0, res.stderr
        assert json.loads(res.stdout) == [
            "Auto-archives in ~5h",
            "Auto-archives in ~30m",
            "Auto-archives soon",
            "Auto-archive off",
        ]


def _timing_line(timing: dict) -> str | None:
    node = shutil.which("node")
    if not node:
        return None
    m = re.search(r"^function timingLine\(.*?^return [^\n]*$", board._HTML, re.M | re.S)
    assert m is not None
    js = (
        "const num=x=>typeof x==='number'&&isFinite(x);const dur=x=>x+'s';"
        "const clock=x=>'t';const ago=x=>'a';const esc=s=>String(s);\n"
        + m.group(0)
        + "\nconsole.log(JSON.stringify(timingLine({timing:"
        + json.dumps(timing)
        + "})));"
    )
    res = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_review_cap_card_text() -> None:
    cases = {
        "task-test-r3": (3, None, "3 review rounds (cap 3)"),
        "task-test-r4": (4, None, "4 review rounds (cap 3)"),
        "task-test-r4r": (4, "go on", "4 review rounds (cap 3) + resumed"),
        "task-test-r1": (1, None, "1 review round (cap 3)"),
    }
    with tempfile.TemporaryDirectory(prefix="coxd-cards-cap-") as td:
        prev = _fresh_home(Path(td))
        try:
            for tid, (n, resume, _txt) in cases.items():
                store.create_task(tid, "demo-repo-test", "Cap case", "/tmp/wt-" + tid)
                for _ in range(min(n, 3)):
                    store.append_event(tid, "review", {"outcome": "reviewed", "verdict": "fix"})
                if resume:
                    store.append_event(tid, "resume-request", {"note": resume})
                for _ in range(n - 3 if n > 3 else 0):
                    store.append_event(tid, "review", {"outcome": "reviewed", "verdict": "fix"})
                store.set_state(tid, "landed", "merged")
            rows = {r["id"]: r for r in board._tasks_payload()["tasks"]}
            for tid, (n, resume, txt) in cases.items():
                tm = rows[tid]["timing"]
                assert tm["review_rounds"] == n and tm["review_cap"] == 3, tm
                assert tm["review_resumed"] is bool(resume), tm
                line = _timing_line(tm)
                if line is not None:
                    assert txt in line, (txt, line)
                    assert ("+ resumed" in line) is bool(resume), line
        finally:
            _restore_home(prev)


def _prim_html(task: dict, pr_num: str | None = None) -> str | None:
    node = shutil.which("node")
    if not node:
        return None
    m = re.search(r"^function primHtml\(.*$", board._HTML, re.M)
    assert m is not None, "primHtml"
    js = (
        "const esc=s=>String(s);"
        "const num=x=>typeof x==='number';"
        "const amFmt=()=>'';\n"
        + m.group(0)
        + "\nconsole.log(JSON.stringify(primHtml("
        + json.dumps(task)
        + ", "
        + json.dumps(pr_num)
        + ")));"
    )
    res = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_pbtn_hidden_rule_in_css() -> None:
    html = board._HTML
    rule = ".pbtn[hidden]{display:none}"
    base = ".pbtn{display:inline-flex"
    assert rule in html
    assert base in html
    assert html.index(rule) > html.index(base)


def test_primhtml_needs_human_note_hidden_and_send_note() -> None:
    out = _prim_html({"id": "task-test-nh", "state": "needs_human", "archived": False}, None)
    if out is None:
        return
    assert "<input class=rsnote hidden" in out
    assert 'class="rsgo pbtn" hidden>Send note</button>' in out
    assert ">Go<" not in out


def test_no_bare_go_button_text() -> None:
    html = board._HTML
    texts = [t.strip() for t in re.findall(r"<button[^>]*>([^<]*)</button>", html)]
    assert "Go" not in texts
    assert "rsgo hidden>Send note</button>" in html


if __name__ == "__main__":
    for _name, _fn in sorted(globals().items()):
        if _name.startswith("test_") and callable(_fn):
            _fn()
            print("ok", _name)
