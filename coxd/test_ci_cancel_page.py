"""CI screen: the `Cancel this run` button and its in-page confirm line (run under node)."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-ci-cancel-page-"))
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import board  # noqa: E402

NODE = shutil.which("node")
SLUG = "acme-test/widget-one"

FNS = (
    "dur", "fmtTime", "ciGhUrl", "ciLink", "ciPrLink", "ciTaskLink", "ciVerdictPill",
    "ciWaitHtml", "ciStepCount", "ciOnlyLabel", "ciOnlyDetails", "ciAge", "heavyTestsHtml",
    "ciCancelOk", "ciCancelKey", "ciCancelBtn", "ciCancelConfirm", "ciCancelPrune",
)


def _fn(name: str) -> str:
    m = re.search(r"^function " + name + r"\(.*$", board._HTML, re.M)
    assert m, name
    return m.group(0)


def _render_ci_fn() -> str:
    m = re.search(r"^function renderCi\(.*?(?=^const ciOpenSet=)", board._HTML, re.S | re.M)
    assert m, "renderCi"
    return m.group(0)


def _run(script: str):
    assert NODE, "node is required to run the CI cancel page tests"
    prelude = (
        "const esc=s=>String(s==null?'':s).replace(/[&<>\"]/g,c=>({'&':'&amp;','<':'&lt;',"
        "'>':'&gt;','\"':'&quot;'}[c]));\n"
        "const num=v=>typeof v==='number'&&isFinite(v)&&v>=0;\n"
        "const ciOpenSet=new Set();const ciCancelState={};let ciLast=null;\n"
        "const _cibody={innerHTML:''};\n"
        "const document={getElementById:id=>id==='cibody'?_cibody:null};\n"
    )
    prog = prelude + "\n".join(_fn(n) for n in FNS) + "\n" + _render_ci_fn() + "\n" + script
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "t.js")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(prog)
        out = subprocess.run([NODE, f], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def _payload(*queue, slug=SLUG):
    return {
        "generated_at": 1893844800,
        "repos": [{
            "slug": slug, "hosted": True, "runners_visible": True, "runners": [],
            "verdict": {"state": "stuck"},
            "summary": {"jobs_running": 0, "jobs_waiting": len(queue)},
            "running": [], "queue": list(queue),
        }],
    }


def _q(rid=101, waited=3000, name="build and test", dependabot=False):
    return {"id": rid, "name": name, "short_name": name, "branch": "main", "prs": [],
            "url": "", "waited_s": waited, "wait_level": "amber", "task_id": None,
            "dependabot": dependabot}


def _render(payload, state=None):
    js = (
        f"Object.assign(ciCancelState,{json.dumps(state or {})});"
        f"renderCi({json.dumps(payload)});console.log(JSON.stringify(_cibody.innerHTML));"
    )
    return _run(js)


def test_no_button_at_or_under_45_minutes():
    for waited in (0, 600, 2700):
        assert "Cancel this run" not in _render(_payload(_q(waited=waited)))


def test_button_above_45_minutes():
    html = _render(_payload(_q(waited=2701)))
    assert html.count(">Cancel this run</button>") == 1
    assert "class=cicancel" in html and "type=button" in html
    assert 'aria-expanded="false"' in html
    assert 'aria-label="Cancel this run: build and test"' in html
    assert f'data-slug="{SLUG}"' in html and 'data-rid="101"' in html
    assert "Cancel this waiting run?" not in html  # confirm closed by default


def test_no_button_without_a_usable_run_id():
    for bad in (None, 0, -3, "7", 1.5, "1/2"):
        q = _q(waited=5000)
        q["id"] = bad
        assert "Cancel this run" not in _render(_payload(q))


def test_dependabot_row_gets_button_and_extra_line():
    dep = _q(rid=5, waited=4000, name="npm in /web for x", dependabot=True)
    html = _render(_payload(dep), {f"{SLUG}#5": {"s": "confirm"}})
    assert ">Cancel this run</button>" in html
    assert "Dependabot stays on and will try again." in html
    plain = _render(_payload(_q(rid=6)), {f"{SLUG}#6": {"s": "confirm"}})
    assert "Cancel this waiting run? It only stops this one attempt." in plain
    assert "Dependabot stays on" not in plain


def test_confirm_line_content_and_buttons():
    html = _render(_payload(_q(rid=9, waited=3660)), {f"{SLUG}#9": {"s": "confirm"}})
    assert "role=group" in html
    assert re.search(r"<b>build and test</b> · waited \d", html)
    assert ">Cancel run</button>" in html and ">Keep it</button>" in html
    assert 'aria-expanded="true"' in html
    assert " disabled" not in html


def test_confirm_survives_repeated_render():
    state = {f"{SLUG}#9": {"s": "confirm"}}
    js = (
        f"Object.assign(ciCancelState,{json.dumps(state)});"
        f"const d={json.dumps(_payload(_q(rid=9)))};"
        "renderCi(d);const a=_cibody.innerHTML;renderCi(d);"
        "console.log(JSON.stringify([a===_cibody.innerHTML,_cibody.innerHTML]));"
    )
    same, html = _run(js)
    assert same and "Cancel this waiting run?" in html


def test_busy_disables_both_buttons():
    html = _render(_payload(_q(rid=9)), {f"{SLUG}#9": {"s": "busy"}})
    assert html.count(" disabled") == 3  # open button + Cancel run + Keep it
    assert "Cancelling…" in html


def test_result_message_shows_on_row_and_is_escaped():
    state = {f"{SLUG}#9": {"s": "msg", "t": "GitHub said <b>no</b>"}}
    html = _render(_payload(_q(rid=9)), state)
    assert 'role=status>GitHub said &lt;b&gt;no&lt;/b&gt;</span>' in html
    assert "<b>no</b>" not in html
    assert "Cancel this waiting run?" not in html


def test_markup_in_names_is_escaped():
    evil = '<img src=x onerror=1>"'
    html = _render(_payload(_q(rid=9, name=evil)), {f"{SLUG}#9": {"s": "confirm"}})
    assert "<img" not in html
    assert "&lt;img src=x onerror=1&gt;&quot;" in html
    # slug with markup: the button must not be offered a raw tag either
    bad_slug = 'acme<script>/w"'
    html = _render(_payload(_q(rid=9), slug=bad_slug), {f"{bad_slug}#9": {"s": "confirm"}})
    assert "<script>" not in html
    assert 'data-slug="acme&lt;script&gt;/w&quot;"' in html


def test_state_for_vanished_runs_is_pruned():
    both = {f"{SLUG}#1": {"s": "confirm"}, f"{SLUG}#2": {"s": "confirm"}}
    js = (
        f"Object.assign(ciCancelState,{json.dumps(both)});"
        f"renderCi({json.dumps(_payload(_q(rid=2)))});"
        "console.log(JSON.stringify(Object.keys(ciCancelState)));"
    )
    assert _run(js) == [f"{SLUG}#2"]


def test_page_wiring_present():
    h = board._HTML
    assert "/api/ci/cancel-run" in h
    assert "min-height:44px" in h and ".cicancel" in h
    assert "alert(" not in re.search(r"function ciCancelGo.*", h).group(0)
    assert "confirm(" not in re.search(r"function ciCancelGo.*", h).group(0)
