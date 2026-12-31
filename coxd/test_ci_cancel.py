"""POST /api/ci/cancel-run: cancel one waiting GitHub run, nothing else.

A fake `gh` (monkeypatched subprocess.run) records every call; the real one is never run.
Invented repo names and a made-up token string only.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-ci-cancel-"))
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import board  # noqa: E402
import ci_view  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

SLUG = "acme-test/widget-one"
TOKEN = "ghp_FAKEtokenFAKEtoken0000"
WAITING_MSG = "This run is no longer waiting."


class FakeGh:
    def __init__(self, status="queued", read_err=None, post_err=None):
        self.status = status
        self.read_err = read_err  # an HTTP status, or "timeout"
        self.post_err = post_err
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kw):
        assert isinstance(cmd, list) and cmd[0] == "gh"
        assert not kw.get("shell")
        self.calls.append(list(cmd))
        is_post = "POST" in cmd
        err = self.post_err if is_post else self.read_err
        if err == "timeout":
            raise subprocess.TimeoutExpired(cmd, 20)
        if err:
            return subprocess.CompletedProcess(
                cmd, 1, "", f"gh: Not allowed (HTTP {err}) token={TOKEN}"
            )
        out = "{}" if is_post else json.dumps({"id": 1, "status": self.status})
        return subprocess.CompletedProcess(cmd, 0, out, "")

    @property
    def posts(self):
        return [c for c in self.calls if "POST" in c]


@pytest.fixture
def gh(monkeypatch):
    fake = FakeGh()
    monkeypatch.setattr(ci_view.subprocess, "run", fake)
    monkeypatch.setattr(ci_view, "registered_slugs", lambda: {SLUG})
    ci_view.reset_cache()
    return fake


@pytest.mark.parametrize("state", ["queued", "waiting", "pending"])
def test_waiting_run_is_cancelled_with_one_call(gh, state):
    gh.status = state
    code, body = ci_view.cancel_run(SLUG, 4242)
    assert code == 200 and body["ok"] is True
    assert len(gh.posts) == 1
    assert gh.posts[0] == ["gh", "api", f"repos/{SLUG}/actions/runs/4242/cancel", "-X", "POST"]


def test_cancel_call_is_plain_cancel_only(gh):
    ci_view.cancel_run(SLUG, "77")
    flat = " ".join(" ".join(c) for c in gh.calls)
    for bad in ("force-cancel", "rerun", "DELETE"):
        assert bad not in flat
    assert flat.count("/cancel") == 1
    assert all("/runs/77" in c[2] for c in gh.calls)


@pytest.mark.parametrize("state", ["in_progress", "completed", None, "requested"])
def test_started_or_finished_run_is_409_without_cancel(gh, state):
    gh.status = state
    code, body = ci_view.cancel_run(SLUG, 9)
    assert code == 409 and body["error"] == WAITING_MSG
    assert gh.posts == []


@pytest.mark.parametrize(
    "run_id", ["abc", 0, "0", -5, "-5", "12/34", "1 2", 1.5, True, None, "", "01", "1\n", [1]]
)
def test_bad_run_id_is_400_with_no_call(gh, run_id):
    code, _ = ci_view.cancel_run(SLUG, run_id)
    assert code == 400
    assert gh.calls == []


@pytest.mark.parametrize("slug", ["other/unknown-repo", "", None, 5, "../x", f"{SLUG}/extra"])
def test_unknown_repo_is_400_with_no_call(gh, slug):
    code, _ = ci_view.cancel_run(slug, 5)
    assert code == 400
    assert gh.calls == []


@pytest.mark.parametrize("err,code", [(403, 502), (404, 404), ("timeout", 504), (500, 502)])
@pytest.mark.parametrize("where", ["read_err", "post_err"])
def test_github_failures_give_plain_message(gh, where, err, code):
    setattr(gh, where, err)
    got, body = ci_view.cancel_run(SLUG, 5)
    assert got == code
    text = json.dumps(body)
    assert TOKEN not in text and "HTTP" not in text and "token" not in text.lower()
    assert isinstance(body["error"], str) and body["error"]
    if where == "read_err":
        assert gh.posts == []


def test_success_clears_cache_and_logs_once(gh, caplog):
    ci_view._CACHE["x"] = 1
    with caplog.at_level(logging.INFO, logger="coxd.ci"):
        code, _ = ci_view.cancel_run(SLUG, 31337)
    assert code == 200
    assert ci_view._CACHE == {}
    recs = [r for r in caplog.records if r.name == "coxd.ci"]
    assert len(recs) == 1
    msg = recs[0].getMessage()
    assert SLUG in msg and "run=31337" in msg and "ts=" in msg and TOKEN not in msg


def test_failure_does_not_clear_cache_or_log(gh, caplog):
    gh.post_err = 403
    ci_view._CACHE["x"] = 1
    with caplog.at_level(logging.INFO, logger="coxd.ci"):
        ci_view.cancel_run(SLUG, 5)
    assert ci_view._CACHE == {"x": 1}
    assert not [r for r in caplog.records if r.name == "coxd.ci"]
    ci_view.reset_cache()


# ---- HTTP route + guard -------------------------------------------------------------------

client = TestClient(board.app, base_url="http://localhost:8791")
URL = "/api/ci/cancel-run"


def test_route_cancels_queued_run(gh):
    r = client.post(URL, json={"slug": SLUG, "run_id": 12})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert len(gh.posts) == 1


def test_route_409_for_running(gh):
    gh.status = "in_progress"
    r = client.post(URL, json={"slug": SLUG, "run_id": 12})
    assert r.status_code == 409 and r.json()["error"] == WAITING_MSG
    assert gh.posts == []


@pytest.mark.parametrize("payload", [{"slug": SLUG}, {"run_id": 3}, [], "x", None])
def test_route_bad_body_is_400(gh, payload):
    r = client.post(URL, json=payload)
    assert r.status_code == 400
    assert gh.calls == []


def test_route_non_json_is_400(gh):
    r = client.post(URL, content="nope", headers={"content-type": "text/plain"})
    assert r.status_code == 400 and gh.calls == []


def test_route_rejects_get(gh):
    assert client.get(URL).status_code == 405


def test_foreign_origin_refused(gh):
    r = client.post(
        URL, json={"slug": SLUG, "run_id": 12}, headers={"origin": "https://evil.example"}
    )
    assert r.status_code == 403
    assert gh.calls == []


def test_owner_guard(monkeypatch, gh):
    monkeypatch.setenv("COXD_OWNER_USER", "alice-example")
    monkeypatch.setenv("COXD_PROXY_SECRET", "test-secret-xyz")
    body = {"slug": SLUG, "run_id": 12}
    assert client.post(URL, json=body).status_code == 403
    bad = {"remote-user": "mallory", "x-coxd-proxy-secret": "test-secret-xyz"}
    assert client.post(URL, json=body, headers=bad).status_code == 403
    assert gh.calls == []
    ok = {"remote-user": "alice-example", "x-coxd-proxy-secret": "test-secret-xyz"}
    assert client.post(URL, json=body, headers=ok).status_code == 200
    assert len(gh.posts) == 1
