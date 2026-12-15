"""Issue #175: lane segmented control, repo chips, filters in the URL, unfiltered header counts.

The board JS lives in a string in board.py: pure helpers are extracted and run under node, and the
rest is checked structurally.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-board-filters-"))

import board  # noqa: E402

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(not NODE, reason="node not installed")


def _fn(name: str) -> str:
    m = re.search(r"^function " + name + r"\(.*$", board._HTML, re.M)
    assert m, name
    return m.group(0)


def _run(script: str):
    names = ("applyFilters", "filterCounts", "parseFilters", "buildQuery")
    prog = "\n".join(_fn(n) for n in names) + "\n" + script
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "t.js")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(prog)
        out = subprocess.run([NODE, f], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


_TASKS = """
const T=[
 {id:'task-test-1',lane:'claude',repo:'repo-test-a',needs_you:true,active:false},
 {id:'task-test-2',lane:'claude',repo:'repo-test-a',needs_you:false,active:true},
 {id:'task-test-3',lane:'claude',repo:'repo-test-b',needs_you:true,active:false},
 {id:'task-test-4',lane:'claude',repo:'repo-test-b',needs_you:false,active:true},
 {id:'task-test-5',lane:'agy',repo:'repo-test-a',needs_you:true,active:false},
 {id:'task-test-6',lane:'agy',repo:'repo-test-b',needs_you:true,active:false},
 {id:'task-test-7',lane:'agy',repo:'repo-test-b',needs_you:false,active:true},
];
const F=(o)=>Object.assign({lane:'all',repos:[],archived:false},o||{});
"""


@needs_node
def test_lane_filter_keeps_header_totals():
    r = _run(
        _TASKS
        + "console.log(JSON.stringify([filterCounts(T,F()),filterCounts(T,F({lane:'agy'}))]))"
    )
    base, agy = r
    assert agy["shown"] == 3 and agy["total"] == 7
    assert agy["lane"] == {"all": 7, "claude": 4, "agy": 3}
    assert base["needs_you"] == agy["needs_you"] == 4
    assert base["active"] == agy["active"] == 3


@needs_node
def test_repo_and_lane_are_cross_faceted():
    r = _run(
        _TASKS
        + "console.log(JSON.stringify(filterCounts(T,F({lane:'agy',repos:['repo-test-a']}))))"
    )
    assert r["shown"] == 1 and r["total"] == 7
    assert r["lane"] == {"all": 3, "claude": 2, "agy": 1}  # repo filter applied, lane not
    assert r["repos"] == {"repo-test-a": 1, "repo-test-b": 2}  # lane filter applied, repo not


@needs_node
def test_no_match_keeps_total():
    r = _run(
        _TASKS
        + "console.log(JSON.stringify([filterCounts(T,F({repos:['nope']})),"
        + "applyFilters(T,F({repos:['nope']})).length]))"
    )
    assert r[0]["shown"] == 0 and r[0]["total"] == 7 and r[1] == 0


@needs_node
def test_archived_hidden_unless_enabled():
    r = _run(
        "const T=[{id:'a',lane:'claude',repo:'r'},{id:'b',lane:'claude',repo:'r',archived:true}];"
        "console.log(JSON.stringify([filterCounts(T,{lane:'all',repos:[],archived:false}).total,"
        "filterCounts(T,{lane:'all',repos:[],archived:true}).total]))"
    )
    assert r == [1, 2]


@needs_node
def test_parse_build_roundtrip():
    q = "?lane=agy&repo=repo-test-a,repo-test-b&archived=1"
    r = _run(f"const f=parseFilters('{q}');console.log(JSON.stringify([f,buildQuery(f)]))")
    assert r[0] == {
        "lane": "agy",
        "repos": ["repo-test-a", "repo-test-b"],
        "archived": True,
        "status": None,
    }
    assert r[1] == q


@needs_node
def test_parse_edge_cases():
    r = _run(
        "console.log(JSON.stringify([parseFilters('?lane=bogus&repo=a,,%20b%20,'),"
        "parseFilters(''),buildQuery(parseFilters('')),parseFilters('?archived=0').archived]))"
    )
    assert r[0] == {"lane": "all", "repos": ["a", "b"], "archived": False, "status": None}
    assert r[1] == {"lane": "all", "repos": [], "archived": False, "status": None}
    assert r[2] == "" and r[3] is False


def test_static_structure():
    h = board._HTML
    assert "No tasks match these filters" in h and "Clear filters" in h
    assert "replaceState" in h
    assert "lane: all" not in h
    assert 'id=lf' not in h and "getElementById('lf')" not in h


def test_filter_handlers_do_not_reconnect():
    for name in ("setLane", "toggleRepo", "refilter", "syncUrl"):
        assert "connect(" not in _fn(name), name
    # connect() is only called from startWatch, the archived toggle/clear/popstate paths
    assert "connect(" in _fn("toggleArchived")
