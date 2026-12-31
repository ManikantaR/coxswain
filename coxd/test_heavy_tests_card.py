"""The "Heavy tests run on" card on the CI tab: its data file and its markup."""

import json
import re
import shutil
import subprocess
import tempfile

import board
import ci_view
import pytest
from starlette.testclient import TestClient

NODE = shutil.which("node")

GOOD = {
    "where": "GitHub", "minutes_left": 2100, "limit": 3000,
    "checked": "2030-01-05T12:00:00+00:00",
}
CHECKED = 1893844800.0
NOW = CHECKED + 3600


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(ci_view.registry, "home", lambda: tmp_path)
    return tmp_path


def _write(home, data):
    (home / "ci-minutes.json").write_text(data if isinstance(data, str) else json.dumps(data))


def test_reads_the_file(home):
    _write(home, GOOD)
    out = ci_view.heavy_tests(now=lambda: NOW)
    assert out == {
        "where": "GitHub", "left": 2100, "limit": 3000, "checked_ts": CHECKED, "old": False,
    }
    assert ci_view.heavy_tests(now=lambda: NOW + 40 * 3600)["old"] is True


@pytest.mark.parametrize("data", [
    "not json", "[]", {}, {**GOOD, "where": "<b>x</b>"}, {**GOOD, "minutes_left": "9"},
    {**GOOD, "minutes_left": -1}, {**GOOD, "limit": True}, {**GOOD, "checked": "soon"},
])
def test_bad_file_means_no_card(home, data):
    _write(home, data)
    assert ci_view.heavy_tests() is None


def test_no_file_means_no_card(home):
    assert ci_view.heavy_tests() is None


def test_api_adds_it_only_when_there(home, monkeypatch):
    monkeypatch.setattr(ci_view, "get_ci", lambda: {"repos": []})
    client = TestClient(board.app, base_url="http://localhost:8791")
    assert "heavy_tests" not in client.get("/api/ci").json()
    _write(home, GOOD)
    assert client.get("/api/ci").json()["heavy_tests"]["left"] == 2100
    assert "heavyTestsHtml(d.heavy_tests)" in client.get("/").text


def _fn(name: str) -> str:
    m = re.search(r"^function " + name + r"\(.*$", board._HTML, re.M)
    assert m, name
    return m.group(0)


def _run_js(script: str):
    assert NODE, "node is required to run the heavyTestsHtml JS tests"
    prelude = (
        "const esc=s=>String(s==null?'':s).replace(/[&<>\"]/g,c=>({'&':'&amp;','<':'&lt;',"
        "'>':'&gt;','\"':'&quot;'}[c]));"
        "const num=v=>typeof v==='number'&&isFinite(v)&&v>=0;\n"
    )
    fns = ("dur", "fmtTime", "ciAge", "heavyTestsHtml")
    prog = prelude + "\n".join(_fn(n) for n in fns) + "\n" + script
    with tempfile.TemporaryDirectory() as d:
        f = f"{d}/t.js"
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(prog)
        out = subprocess.run([NODE, f], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def test_age_shows_when_fresh():
    out = _run_js(
        f"const T={CHECKED};"
        "console.log(JSON.stringify(heavyTestsHtml("
        "{where:'GitHub',left:2534,limit:3000,checked_ts:T,old:false},T+8220)));"
    )
    assert "2,534 of 3,000 free GitHub minutes left this month · checked 2h17m ago" in out
    assert "Not updated since" not in out
    assert "cinote" not in out


def test_old_data_omits_age():
    out = _run_js(
        f"const T={CHECKED};"
        "console.log(JSON.stringify(heavyTestsHtml("
        "{where:'GitHub',left:2534,limit:3000,checked_ts:T,old:true},T+8220)));"
    )
    assert "2,534 of 3,000 free GitHub minutes left this month" in out
    assert "Not updated since" in out
    assert "checked " not in out
    assert " ago" not in out


def test_ci_age_edge_cases():
    out = _run_js(
        f"const T={CHECKED};"
        "console.log(JSON.stringify(["
        "ciAge(T,T+8220),ciAge(T,T-5),ciAge(null,T),ciAge(undefined,T),ciAge('123',T),ciAge(NaN,T)"
        "]));"
    )
    assert out == [" · checked 2h17m ago", "", "", "", "", ""]
