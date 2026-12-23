"""Tests for the cached per-repo open-issue counts (issue_counts.py). Invented repos only."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-issue-counts-"))

import factory  # noqa: E402
import issue_counts as ic  # noqa: E402
import pytest  # noqa: E402


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COXD_HOME", str(home))
    root = tmp_path / "repos"
    for n in ("app-one", "svc-test-2"):
        (root / n / ".git").mkdir(parents=True)
    monkeypatch.setenv("COXD_REPO_ROOT", str(root))
    monkeypatch.setattr(ic.ci_triage, "repo_slug", lambda p: "acme-test/" + Path(p).name)
    ic.reset()
    yield
    ic.reset()


def _issue(n, labels=(), body="", created=None, pr=False, title=None):
    d = {"number": n, "title": title or f"issue {n}", "body": body,
         "html_url": f"https://github.com/acme-test/app-one/issues/{n}",
         "created_at": created or f"2026-01-01T00:{n % 60:02d}:00Z",
         "labels": [{"name": x} for x in labels]}
    if pr:
        d["pull_request"] = {"url": "x"}
    return d


def _stub(monkeypatch, per_slug):
    def fake(slug):
        v = per_slug[slug]
        if isinstance(v, Exception):
            raise v
        return v
    monkeypatch.setattr(ic, "_fetch", fake)


def _repo(name, now=None):
    return {r["name"]: r for r in ic.payload(now)["repos"]}[name]


def test_prs_excluded(env, monkeypatch):
    _stub(monkeypatch, {"acme-test/app-one": [_issue(1), _issue(2, pr=True),
                                              _issue(3, ["coxd-ready"])],
                        "acme-test/svc-test-2": []})
    ic.refresh_once(1000.0)
    r = _repo("app-one")
    assert (r["total"], r["not_queued"]) == (2, 1)
    nums = [x["number"] for g in r["groups"].values() for x in g]
    assert 2 not in nums
    assert _repo("svc-test-2")["total"] == 0


def test_over_100_issues_counted_via_pages(env, monkeypatch):
    class R:
        returncode = 0
        stdout = ""
    import json
    pages = [[_issue(i) for i in range(s, min(s + 100, 230))] for s in (0, 100, 200)]
    R.stdout = json.dumps(pages)
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return R
    monkeypatch.setattr(ic.subprocess, "run", fake_run)
    items = ic._fetch("acme-test/app-one")
    assert "--paginate" in calls[0] and "--slurp" in calls[0]
    assert len(items) == 230
    b = ic.build(items + [_issue(999, pr=True)])
    assert b["total"] == 230 and b["not_queued"] == 230


def test_each_issue_in_one_group(env):
    items = [_issue(1, ["coxd-ready", "coxd-working"]),
             _issue(2, ["coxd-waiting", "coxd-ready"], body="Depends on #1"),
             _issue(3, ["coxd-needs-human", "coxd-working"]),
             _issue(4, ["coxd-untrusted", "coxd-ready"]),
             _issue(5, ["coxd-agy"]), _issue(6), _issue(7, ["bug"])]
    b = ic.build(items)
    g = b["groups"]
    assert [x["number"] for x in g["working"]] == [1]
    assert [x["number"] for x in g["waiting"]] == [2]
    assert g["waiting"][0]["waits_for"] == 1
    assert sorted(x["number"] for x in g["needs_you"]) == [3, 4]
    assert [x["number"] for x in g["queued"]] == [5]
    assert [x["number"] for x in g["not_queued"]] == [6, 7]
    assert sum(len(v) for v in g.values()) == b["total"] == 7
    seen = [x["number"] for v in g.values() for x in v]
    assert len(seen) == len(set(seen))
    assert b["not_queued"] == 2


def test_oldest_first_and_size(env):
    b = ic.build([_issue(1, ["size:S"], created="2026-03-01T00:00:00Z"),
                  _issue(2, created="2026-01-01T00:00:00Z"),
                  _issue(3, created="2026-02-01T00:00:00Z")])
    rows = b["groups"]["not_queued"]
    assert [r["number"] for r in rows] == [2, 3, 1]
    assert rows[2]["size"] == "small" and rows[0]["size"] is None


def test_failed_read_keeps_old_numbers_and_age(env, monkeypatch):
    _stub(monkeypatch, {"acme-test/app-one": [_issue(1), _issue(2)],
                        "acme-test/svc-test-2": []})
    ic.refresh_once(1000.0)
    _stub(monkeypatch, {"acme-test/app-one": RuntimeError("boom"),
                        "acme-test/svc-test-2": []})
    ic.refresh_once(1600.0)
    r = _repo("app-one", 1900.0)
    assert r["total"] == 2 and r["not_queued"] == 2
    assert r["ok_at"] == 1000.0 and r["age_s"] == 900.0
    assert r["error"] == "RuntimeError"
    _stub(monkeypatch, {"acme-test/app-one": [_issue(1)], "acme-test/svc-test-2": []})
    ic.refresh_once(2000.0)
    r = _repo("app-one", 2000.0)
    assert r["total"] == 1 and r["error"] is None and r["age_s"] == 0.0


def test_never_read_repo_is_none_not_zero(env, monkeypatch):
    r = _repo("app-one")
    assert r["total"] is None and r["age_s"] is None
    _stub(monkeypatch, {"acme-test/app-one": RuntimeError("x"),
                        "acme-test/svc-test-2": []})
    ic.refresh_once(5.0)
    r = _repo("app-one")
    assert r["total"] is None and r["not_queued"] is None and r["error"]


def test_paused_factory_still_refreshes(env, monkeypatch):
    factory.set_paused(True)
    try:
        assert factory.is_paused()
        _stub(monkeypatch, {"acme-test/app-one": [_issue(1)], "acme-test/svc-test-2": []})
        ic.refresh_once()
        assert _repo("app-one")["total"] == 1
        ic.reset()
        monkeypatch.setenv("COXD_ISSUE_COUNTS_INTERVAL_S", "1")

        async def one_tick():
            t = asyncio.create_task(ic.run())
            for _ in range(100):
                await asyncio.sleep(0.02)
                if _repo("app-one")["total"] == 1:
                    break
            t.cancel()
        asyncio.run(one_tick())
        assert _repo("app-one")["total"] == 1
    finally:
        factory.set_paused(False)


def test_payload_is_a_copy(env, monkeypatch):
    _stub(monkeypatch, {"acme-test/app-one": [_issue(1)], "acme-test/svc-test-2": []})
    ic.refresh_once(1.0)
    p = ic.payload(2.0)
    for r in p["repos"]:
        if r["groups"]:
            r["groups"]["not_queued"].clear()
        r["total"] = 99
    assert _repo("app-one")["total"] == 1
    assert len(_repo("app-one")["groups"]["not_queued"]) == 1
