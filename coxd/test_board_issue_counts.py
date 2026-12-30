"""Board "Open issues" row: JS helpers run under node, plus the read-only API route."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-board-oc-"))
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import board  # noqa: E402
import issue_counts  # noqa: E402

NODE = shutil.which("node")
XSS = "<img src=x onerror=alert(1)>"
TAGS = re.compile("<[^>]*>")


def _fn(name: str) -> str:
    m = re.search(r"^function " + name + r"\(.*$", board._HTML, re.M)
    assert m, name
    return m.group(0)


def _run(script: str):
    assert NODE, "node is required"
    prelude = (
        "const esc=s=>String(s==null?'':s).replace(/[&<>\"]/g,c=>({'&':'&amp;','<':'&lt;',"
        "'>':'&gt;','\"':'&quot;'}[c]));"
        "const num=v=>typeof v==='number'&&isFinite(v)&&v>=0;\n")
    names = ("dur", "issueStale", "issueChipHtml", "issueSummaryText",
             "issueFoldHtml", "issueRowHtml", "issueListHtml")
    prog = prelude + "\n".join(_fn(n) for n in names) + "\n" + script
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "t.js")
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(prog)
        out = subprocess.run([NODE, f], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def _row(n, title="t", **kw):
    return {"number": n, "title": title, "url": f"https://github.com/acme-test/app-one/issues/{n}",
            "created_at": "2026-01-01T00:00:00Z", "size": None, "waits_for": None, **kw}


REPO = {"name": "app-one", "total": 12, "not_queued": 3, "age_s": 30, "error": None,
        "groups": {"not_queued": [_row(1, XSS)], "queued": [_row(2)],
                   "waiting": [_row(3, waits_for=2)], "working": [_row(4)],
                   "needs_you": [_row(5, size="small")]}}


def test_chip_text_and_aria():
    out = _run("const r=" + json.dumps(REPO) + ";"
               "console.log(JSON.stringify(issueChipHtml(r,600,false)));")
    assert TAGS.sub("", out) == "app-one 12 open, 3 not queued"
    assert 'aria-expanded="false"' in out and "aria-controls=odet" in out
    assert "type=button" in out and "aria-label=" in out


def test_chip_dash_when_never_read_and_age_when_stale():
    out = _run(
        "const a=issueChipHtml({name:'svc-test-2',total:null,not_queued:null,age_s:null,"
        "error:'X'},600,false);"
        "const b=issueChipHtml({name:'app-one',total:5,not_queued:1,age_s:720,"
        "error:'RuntimeError'},600,true);"
        "const c=issueChipHtml({name:'app-one',total:5,not_queued:1,age_s:60,error:null},"
        "600,false);console.log(JSON.stringify({a,b,c}));")
    ta = TAGS.sub("", out["a"])
    assert "—" in ta and "0" not in ta.replace("svc-test-2", "")
    assert TAGS.sub("", out["b"]) == "app-one 5 open, 1 not queued · 12m old"
    assert 'aria-expanded="true"' in out["b"]
    assert "old" not in TAGS.sub("", out["c"])


def test_titles_and_names_escaped_in_chip_and_list():
    r = {**REPO, "name": XSS}
    out = _run("const r=" + json.dumps(r) + ";console.log(JSON.stringify({"
               "c:issueChipHtml(r,600,false),"
               "l:issueListHtml(r,Date.parse('2026-02-01T00:00:00Z'))}));")
    assert "<img" not in out["c"] and "<img" not in out["l"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in out["l"]
    assert "&lt;img" in out["c"]


def test_list_group_order_links_and_waiting():
    out = _run("const r=" + json.dumps(REPO) + ";"
               "console.log(JSON.stringify(issueListHtml(r,Date.parse('2026-01-03T00:00:00Z'))));")
    pos = [out.index(t) for t in ("Not queued", "Queued (coxd-ready)",
                                    "Waiting (coxd-waiting)", "Working", "Needs you")]
    assert pos == sorted(pos)
    assert "waits for #2" in out
    assert "size small" in out and "no size label" in out
    assert 'target=_blank rel="noopener noreferrer"' in out
    assert "2d old" in out


def test_dur_switches_to_days_at_48h():
    out = _run(
        "console.log(JSON.stringify([dur(45),dur(3540),dur(9*3600+7*60),"
        "dur(48*3600-1),dur(48*3600),dur(384*3600+49*60),dur('x')]));"
    )
    assert out == ["45s", "59m", "9h07m", "47h59m", "2d", "16d", ""]


def test_non_github_url_not_linked():
    r = {**REPO, "groups": {**REPO["groups"], "queued": [_row(2, url="javascript:alert(1)")]}}
    out = _run("const r=" + json.dumps(r) + ";console.log(JSON.stringify(issueListHtml(r,0)));")
    assert "href=\"javascript:" not in out


def test_list_for_never_read_repo():
    out = _run("console.log(JSON.stringify(issueListHtml({name:'a',total:null,groups:null},0)));")
    assert "Not read yet" in out


def test_existing_repo_chips_untouched():
    html = board._HTML
    assert '<div id=rchips role=group aria-label="Filter by repo"></div>' in html
    assert "function renderFilters(" in html
    assert 'aria-label="Open GitHub issues per repo (not task counts)"' in html
    assert html.index("id=frow") < html.index("id=orow") < html.index("id=fsum")


def test_summary_sums():
    rs = [{"name": "app-one", "total": 12, "not_queued": 3},
          {"name": "svc-test-2", "total": 100, "not_queued": 90}]
    out = _run("console.log(JSON.stringify(issueSummaryText(" + json.dumps(rs) + ")));")
    assert out == "Open issues: 112 open, 93 not queued"


def test_summary_one_never_read():
    rs = [{"name": "app-one", "total": 12, "not_queued": 3},
          {"name": "svc-test-2", "total": 100, "not_queued": 90},
          {"name": "lib-test-3", "total": None, "not_queued": None},
          {"name": "zero-test-4", "total": 0, "not_queued": 0}]
    out = _run(
        "console.log(JSON.stringify({"
        "all:issueSummaryText(" + json.dumps(rs) + "),"
        "zero:issueSummaryText([{'name':'zero-test-4','total':0,'not_queued':0}])}));"
    )
    assert out["all"] == "Open issues: 112 open, 93 not queued \u00b7 1 not read yet"
    assert out["all"].endswith(" \u00b7 1 not read yet")
    assert out["zero"] == "Open issues: 0 open, 0 not queued"


def test_fold_button_aria():
    rs = [REPO, {"name": "svc-test-2", "total": 4, "not_queued": 1, "age_s": 30, "error": None}]
    out = _run("const rs=" + json.dumps(rs) + ";console.log(JSON.stringify({"
               "c:issueFoldHtml(rs,false),o:issueFoldHtml(rs,true)}));")
    assert out["c"].startswith("<button") and "type=button" in out["c"]
    assert 'aria-expanded="false"' in out["c"] and "aria-controls=" in out["c"]
    assert 'aria-expanded="true"' in out["o"]


def test_closed_output_has_no_chips():
    rs = [REPO, {"name": "svc-test-2", "total": 4, "not_queued": 1, "age_s": 30, "error": None},
          {"name": "lib-test-3", "total": None, "not_queued": None, "age_s": None, "error": "X"}]
    out = _run("console.log(JSON.stringify(issueFoldHtml(" + json.dumps(rs) + ",false)));")
    assert "data-oc" not in out
    for name in ("app-one", "svc-test-2", "lib-test-3"):
        assert name not in out


def test_open_output_has_all_chips():
    rs = [REPO, {"name": "svc-test-2", "total": 4, "not_queued": 1, "age_s": 30, "error": None},
          {"name": "lib-test-3", "total": None, "not_queued": None, "age_s": None, "error": "X"}]
    out = _run("console.log(JSON.stringify(issueFoldHtml(" + json.dumps(rs) + ",true,600,'')));")
    assert "id=orchips" in out
    for name in ("app-one", "svc-test-2", "lib-test-3"):
        assert f'data-oc="{name}"' in out


def test_fold_escapes_markup():
    rs = [{**REPO, "name": XSS}]
    out = _run("const rs=" + json.dumps(rs) + ";console.log(JSON.stringify({"
               "c:issueFoldHtml(rs,false),o:issueFoldHtml(rs,true,600,'')}));")
    assert "<img" not in out["c"] and "<img" not in out["o"]
    assert "&lt;img" in out["o"]


def test_api_route_serves_cache_and_is_get_only(tmp_path, monkeypatch):
    from starlette.testclient import TestClient
    root = tmp_path / "repos"
    (root / "app-one" / ".git").mkdir(parents=True)
    monkeypatch.setenv("COXD_REPO_ROOT", str(root))
    monkeypatch.setattr(issue_counts.ci_triage, "repo_slug", lambda p: "acme-test/app-one")
    monkeypatch.setattr(issue_counts, "_fetch", lambda slug: [
        {"number": 1, "title": "a", "labels": [], "created_at": "2026-01-01T00:00:00Z",
         "html_url": "https://github.com/acme-test/app-one/issues/1"},
        {"number": 2, "title": "pr", "labels": [], "pull_request": {}}])
    issue_counts.reset()
    issue_counts.refresh_once()
    c = TestClient(board.app, base_url="http://localhost:8791")
    r = c.get("/api/issue-counts")
    assert r.status_code == 200
    rows = r.json()["repos"]
    assert rows[0]["name"] == "app-one" and rows[0]["total"] == 1
    assert c.post("/api/issue-counts").status_code == 405
    issue_counts.reset()
