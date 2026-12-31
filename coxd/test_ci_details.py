"""Tests for CI tab collapsible 'Tests that only run on GitHub' details elements."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-ci-details-"))
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import board  # noqa: E402

NODE = shutil.which("node")


def _fn(name: str) -> str:
    m = re.search(r"^function " + name + r"\(.*$", board._HTML, re.M)
    assert m, name
    return m.group(0)


def _render_ci_fn() -> str:
    m = re.search(
        r"^function renderCi\(.*?(?=^const ciOpenSet=)",
        board._HTML,
        re.S | re.M,
    )
    assert m, "renderCi"
    return m.group(0)


def _run(script: str):
    assert NODE, "node is required to run the CI details JS tests"
    prelude = (
        "const esc=s=>String(s==null?'':s).replace(/[&<>\"]/g,c=>({'&':'&amp;','<':'&lt;',"
        "'>':'&gt;','\"':'&quot;'}[c]));\n"
        "const num=v=>typeof v==='number'&&isFinite(v)&&v>=0;\n"
        "const ciOpenSet=new Set();const ciCancelState={};let ciLast=null;\n"
        "const _cibody={innerHTML:''};\n"
        "const document={getElementById:id=>id==='cibody'?_cibody:null};\n"
    )
    single_fns = (
        "dur",
        "fmtTime",
        "ciGhUrl",
        "ciLink",
        "ciPrLink",
        "ciTaskLink",
        "ciVerdictPill",
        "ciWaitHtml",
        "ciStepCount",
        "ciOnlyLabel",
        "ciOnlyDetails",
        "ciAge",
        "heavyTestsHtml",
        "ciCancelOk",
        "ciCancelKey",
        "ciCancelBtn",
        "ciCancelConfirm",
        "ciCancelPrune",
    )
    prog = prelude + "\n".join(_fn(n) for n in single_fns) + "\n" + _render_ci_fn() + "\n" + script
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "t.js")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(prog)
        out = subprocess.run([NODE, f], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def test_per_repo_details_closed_and_escaped():
    payload = {
        "generated_at": 1893844800,
        "repos": [
            {
                "slug": "acme-test/widget-one",
                "hosted": False,
                "runners_visible": True,
                "runners": [],
                "verdict": {"state": "ok"},
                "summary": {
                    "idle": 1, "busy": 0, "offline": 0, "jobs_running": 0, "jobs_waiting": 0,
                },
                "ci_note": "CI steps the local gate can't run: lint, mypy, build <b>&x</b>",
                "running": [],
                "queue": [],
            }
        ],
    }
    html = _run(f"renderCi({json.dumps(payload)});console.log(JSON.stringify(_cibody.innerHTML));")
    assert '<details class="cidim" data-k="repo:acme-test/widget-one">' in html
    assert " open>" not in html
    assert "cinote" not in html
    assert "<summary>Tests that only run on GitHub (3)</summary>" in html
    assert "build &lt;b&gt;&amp;x&lt;/b&gt;" in html
    assert "<b>&x</b>" not in html


def test_hosted_group_single_details_and_summed_count():
    payload = {
        "generated_at": 1893844800,
        "repos": [
            {
                "slug": "acme-test/widget-one",
                "hosted": True,
                "verdict": {"state": "ok"},
                "summary": {"jobs_running": 0, "jobs_waiting": 0},
                "ci_note": "CI steps the local gate can't run: lint, mypy",
                "queue": [],
            },
            {
                "slug": "acme-test/widget-two",
                "hosted": True,
                "verdict": {"state": "ok"},
                "summary": {"jobs_running": 1, "jobs_waiting": 0},
                "ci_note": "CI steps the local gate can't run: e2e",
                "queue": [],
            },
        ],
    }
    html = _run(f"renderCi({json.dumps(payload)});console.log(JSON.stringify(_cibody.innerHTML));")
    assert html.count("<details") == 1
    assert '<details class="cidim" data-k="hosted">' in html
    assert 'style="flex:1 1 100%"' in html
    assert "<summary>Tests that only run on GitHub (3)</summary>" in html
    assert "acme-test/widget-one: CI steps the local gate can't run: lint, mypy<br>" in html
    assert "acme-test/widget-two: CI steps the local gate can't run: e2e" in html
    assert "cinote" not in html


def test_hosted_group_omits_count_when_any_unparseable():
    payload = {
        "generated_at": 1893844800,
        "repos": [
            {
                "slug": "acme-test/widget-one",
                "hosted": True,
                "verdict": {"state": "ok"},
                "summary": {"jobs_running": 0, "jobs_waiting": 0},
                "ci_note": "CI steps the local gate can't run: lint, mypy",
                "queue": [],
            },
            {
                "slug": "acme-test/widget-two",
                "hosted": True,
                "verdict": {"state": "ok"},
                "summary": {"jobs_running": 0, "jobs_waiting": 0},
                "ci_note": "Unparseable custom note",
                "queue": [],
            },
        ],
    }
    html = _run(f"renderCi({json.dumps(payload)});console.log(JSON.stringify(_cibody.innerHTML));")
    assert "<summary>Tests that only run on GitHub</summary>" in html


def test_open_state_kept_via_ci_open_set():
    out = _run(
        "const lbl='Tests that only run on GitHub (1)';"
        "const closedRepo=ciOnlyDetails('repo:acme-test/widget-one',lbl,'body');"
        "ciOpenSet.add('repo:acme-test/widget-one');"
        "const openRepo=ciOnlyDetails('repo:acme-test/widget-one',lbl,'body');"
        "const closedHosted=ciOnlyDetails('hosted','Tests that only run on GitHub (2)','body');"
        "ciOpenSet.add('hosted');"
        "const openHosted=ciOnlyDetails('hosted','Tests that only run on GitHub (2)','body');"
        "console.log(JSON.stringify({closedRepo,openRepo,closedHosted,openHosted}));"
    )
    key = 'data-k="repo:acme-test/widget-one"'
    assert out["closedRepo"].startswith(f'<details class="cidim" {key}>')
    assert out["openRepo"].startswith(f'<details class="cidim" {key} open>')
    assert out["closedHosted"].startswith('<details class="cidim" data-k="hosted">')
    assert out["openHosted"].startswith('<details class="cidim" data-k="hosted" open>')


def test_ci_step_count_parseable_and_unparseable():
    out = _run(
        "console.log(JSON.stringify(["
        "ciStepCount(\"CI steps the local gate can't run: a, b, c\"),"
        "ciStepCount('Something else: a, b'),"
        "ciStepCount(\"CI steps the local gate can't run: \"),"
        "ciStepCount(''),"
        "ciStepCount(null)"
        "]));"
    )
    assert out == [3, None, None, None, None]


def test_board_html_has_cidim_css_and_toggle_listener():
    assert ".cidim{" in board._HTML
    assert "const ciOpenSet=new Set();" in board._HTML
    assert "addEventListener('toggle'" in board._HTML
