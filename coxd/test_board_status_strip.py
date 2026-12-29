"""Tests for the board status strip, status filter plumbing, and narrowed needs_you semantics.

Pure JS helpers are extracted from board._HTML and run under node; server payload
semantics are checked directly against store helpers.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-board-sstrip-"))
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import board  # noqa: E402
import store  # noqa: E402

NODE = shutil.which("node")


def _fn(name: str) -> str:
    m = re.search(r"^function " + name + r"\(.*$", board._HTML, re.M)
    assert m, name
    return m.group(0)


def _run(script: str):
    assert NODE, "node is required to run the board JS helper tests"
    names = (
        "inboxGroup",
        "statusKey",
        "applyFilters",
        "filterCounts",
        "parseFilters",
        "buildQuery",
        "stripHtml",
    )
    prog = "\n".join(_fn(n) for n in names) + "\n" + script
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "t.js")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(prog)
        out = subprocess.run([NODE, f], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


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


_TASKS = """
const mk=(id,lane,repo,state,extra)=>Object.assign(
 {id,lane,repo,state,active:false,needs_you:false,stalled:false},extra||{});
const T=[
 mk('task-test-1','claude','repo-test-a','working',{active:true}),
 mk('task-test-2','claude','repo-test-a','queued'),
 mk('task-test-3','claude','repo-test-a','needs_human',{needs_you:true}),
 mk('task-test-4','agy','repo-test-a','needs_choice',{needs_you:true}),
 mk('task-test-5','claude','repo-test-b','pr_ready'),
 mk('task-test-6','agy','repo-test-b','waiting_agy'),
 mk('task-test-7','claude','repo-test-b','waiting_quota'),
 mk('task-test-8','agy','repo-test-b','working',{active:true,stalled:true}),
 mk('task-test-9','claude','repo-test-a','landed'),
];
const F=(o)=>Object.assign({lane:'all',repos:[],archived:false,status:null},o||{});
"""


def test_status_counts_all_states_including_stalled():
    r = _run(_TASKS + "console.log(JSON.stringify(filterCounts(T,F())))")
    assert r["status"] == {
        "running": 2,  # task-test-1 + stalled task-test-8
        "queued": 1,
        "needs": 2,  # needs_human + needs_choice only
        "ready": 1,
        "agy": 1,
        "quota": 1,
        "hold": 0,
        "stalled": 1,
    }
    assert r["needs_you"] == 2
    assert r["active"] == 2
    assert r["stalled"] == 1


def test_needs_you_excludes_pr_ready_and_waiting_agy():
    r = _run(
        "const T=["
        "{id:'task-test-1',lane:'claude',repo:'repo-test-a',state:'needs_human',needs_you:true},"
        "{id:'task-test-2',lane:'agy',repo:'repo-test-a',state:'needs_choice',needs_you:true},"
        "{id:'task-test-3',lane:'claude',repo:'repo-test-a',state:'pr_ready',needs_you:false},"
        "{id:'task-test-4',lane:'agy',repo:'repo-test-a',state:'waiting_agy',needs_you:false},"
        "{id:'task-test-5',lane:'claude',repo:'repo-test-a',state:'pr_ready',needs_you:true},"
        "{id:'task-test-6',lane:'agy',repo:'repo-test-a',state:'waiting_agy',needs_you:true}"
        "];"
        "const f={lane:'all',repos:[],archived:false,status:null};"
        "console.log(JSON.stringify(filterCounts(T,f).status));"
    )
    assert r["needs"] == 2
    assert r["ready"] == 2
    assert r["agy"] == 2


def test_repo_and_lane_filters_affect_status_counts():
    r = _run(
        _TASKS
        + "console.log(JSON.stringify(["
        + "filterCounts(T,F({repos:['repo-test-a']})).status,"
        + "filterCounts(T,F({lane:'agy'})).status,"
        + "filterCounts(T,F({status:'ready'}))"
        + "]))"
    )
    repo_a, agy, ready_f = r
    assert repo_a == {
        "running": 1,
        "queued": 1,
        "needs": 2,
        "ready": 0,
        "agy": 0,
        "quota": 0,
        "hold": 0,
        "stalled": 0,
    }
    assert agy == {
        "running": 1,
        "queued": 0,
        "needs": 1,
        "ready": 0,
        "agy": 1,
        "quota": 0,
        "hold": 0,
        "stalled": 1,
    }
    # Clicking a status chip does not zero out other chip counts in C.status.
    assert ready_f["status"]["needs"] == 2
    assert ready_f["status"]["ready"] == 1
    assert ready_f["shown"] == 1


def test_apply_filters_status_and_query_roundtrip():
    r = _run(
        _TASKS
        + "const ids=(st)=>applyFilters(T,F({status:st})).map(t=>t.id);"
        + "const ks=['running','queued','needs','ready','agy','quota','stalled'];"
        + "const rt=ks.map(k=>{const f=parseFilters('?status='+k);"
        + "return [f.status,buildQuery(f)];});"
        + "const combo=parseFilters('?lane=agy&repo=repo-test-a&status=ready&archived=1');"
        + "const bad=parseFilters('?status=not-a-status');"
        + "const badQ=buildQuery({lane:'all',repos:[],archived:false,status:'bogus'});"
        + "console.log(JSON.stringify({"
        + "ready:ids('ready'),needs:ids('needs'),agy:ids('agy'),quota:ids('quota'),"
        + "queued:ids('queued'),running:ids('running'),stalled:ids('stalled'),"
        + "rt,combo,comboQ:buildQuery(combo),bad,badQ"
        + "}));"
    )
    assert r["ready"] == ["task-test-5"]
    assert r["needs"] == ["task-test-3", "task-test-4"]
    assert r["agy"] == ["task-test-6"]
    assert r["quota"] == ["task-test-7"]
    assert r["queued"] == ["task-test-2"]
    assert r["running"] == ["task-test-1", "task-test-8"]
    assert r["stalled"] == ["task-test-8"]
    for key, (parsed, built) in zip(
        ["running", "queued", "needs", "ready", "agy", "quota", "stalled"], r["rt"], strict=True
    ):
        assert parsed == key
        assert built == f"?status={key}"
    assert r["combo"] == {
        "lane": "agy",
        "repos": ["repo-test-a"],
        "archived": True,
        "status": "ready",
    }
    assert r["comboQ"] == "?lane=agy&repo=repo-test-a&status=ready&archived=1"
    assert r["bad"]["status"] is None
    assert r["badQ"] == ""


def test_html_structure_and_strip_zero_hiding():
    h = board._HTML
    assert '<div id=sstrip role=group aria-label="Filter by status"></div>' in h
    assert "id=pn" not in h.split("<body>")[1].split("<script>")[0]
    assert "connect(" not in _fn("setStatus")
    assert "STATUS=null" in _fn("clearFilters")
    assert "setTabBadge('inbox',C.needs_owner)" in h

    r = _run(
        "const zero={status:{running:0,queued:0,needs:0,ready:0,agy:0,quota:0,stalled:0}};"
        "const some={status:{running:2,queued:0,needs:1,ready:0,agy:1,quota:0,stalled:1}};"
        "console.log(JSON.stringify(["
        "stripHtml(zero,{status:null}),"
        "stripHtml(some,{status:'agy'})"
        "]));"
    )
    zero_html, some_html = r
    # All chips are buttons; when all counts are 0, only Needs you and Ready to merge appear.
    assert "<button " in zero_html
    assert 'data-status="needs"' in zero_html and "Needs you <b>0</b>" in zero_html
    assert 'data-status="ready"' in zero_html and "Ready to merge <b>0</b>" in zero_html
    for hidden_key in ("running", "queued", "agy", "quota", "stalled"):
        assert f'data-status="{hidden_key}"' not in zero_html

    # Active chip has aria-pressed="true", others have aria-pressed="false".
    assert 'data-status="agy" aria-pressed="true"' in some_html
    assert 'data-status="needs" aria-pressed="false"' in some_html
    assert 'data-status="ready" aria-pressed="false"' in some_html
    assert 'data-status="running" aria-pressed="false"' in some_html
    assert 'id=pst data-status="stalled" aria-pressed="false"' in some_html
    assert 'data-status="queued"' not in some_html
    assert 'data-status="quota"' not in some_html


def test_payload_needs_you_excludes_pr_ready_and_waiting_agy():
    with tempfile.TemporaryDirectory(prefix="coxd-sstrip-payload-") as td:
        prev = _fresh_home(Path(td))
        try:
            states = [
                ("task-test-1", "needs_human"),
                ("task-test-2", "needs_choice"),
                ("task-test-3", "pr_ready"),
                ("task-test-4", "waiting_agy"),
                ("task-test-5", "working"),
                ("task-test-6", "queued"),
                ("task-test-7", "waiting_quota"),
            ]
            for idx, (tid, st) in enumerate(states, start=1):
                store.create_task(
                    tid,
                    "repo-test-a",
                    f"Brief {idx}",
                    f"/tmp/wt-{idx}",
                    repo_path="/tmp/repo-test-a",
                )
                if st != "queued":
                    store.set_state(tid, st)

            payload = board._tasks_payload()
            by_id = {row["id"]: row for row in payload["tasks"]}

            assert by_id["task-test-1"]["needs_you"] is True
            assert by_id["task-test-2"]["needs_you"] is True
            assert by_id["task-test-3"]["needs_you"] is False
            assert by_id["task-test-4"]["needs_you"] is False
            assert by_id["task-test-5"]["needs_you"] is False
            assert by_id["task-test-6"]["needs_you"] is False
            assert by_id["task-test-7"]["needs_you"] is False
            assert payload["needs_you"] == 2

            # Needs-you tasks still sort first, followed by active tasks.
            ids = [row["id"] for row in payload["tasks"]]
            assert set(ids[:2]) == {"task-test-1", "task-test-2"}
            assert ids[2] == "task-test-5"
        finally:
            _restore_home(prev)


def test_on_hold_has_its_own_group_and_count():
    r = _run(
        _TASKS
        + "const H=mk('task-test-10','claude','repo-test-b','on_hold',{held:true});"
        + "const A=T.concat([H]);"
        + "console.log(JSON.stringify([inboxGroup(H),statusKey(H),filterCounts(A,F()).status,"
        + "applyFilters(A,F({status:'hold'})).map(t=>t.id),stripHtml(filterCounts(A,F()),F())]))"
    )
    group, key, status, shown, strip = r
    assert group == "hold" and key == "hold"
    assert status["hold"] == 1 and status["needs"] == 2  # held is not "needs you"
    assert shown == ["task-test-10"]
    assert "On hold <b>1</b>" in strip and 'data-status="hold"' in strip
