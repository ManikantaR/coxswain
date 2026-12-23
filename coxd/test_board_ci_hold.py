"""Board shows the CI back-pressure hold: task rows, ci_holds list, /api/ci repo entry, JS."""
from __future__ import annotations

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-board-hold-"))
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import board  # noqa: E402
import ci_backpressure as cb  # noqa: E402
import pytest  # noqa: E402
import store  # noqa: E402

A, B = "acme-test/repo-a", "acme-test/repo-b"
TEXT = "held: CI queue deep (7 queued, oldest 52 min)"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("COXD_HOME", str(tmp_path))
    cb.reset()
    cb._SLUGS.update({"/srv/a": A, "/srv/b": B})
    cb._load()[A] = {"held": True, "queued": 7, "oldest_min": 52, "since": 1.0,
                     "seen": time.time()}
    yield
    cb.reset()


def _row(payload, tid):
    return next(r for r in payload["tasks"] if r["id"] == tid)


def test_task_rows_and_ci_holds():
    store.create_task("ha1", "repo-a", "b", "/wt", repo_path="/srv/a")
    store.create_task("hb1", "repo-b", "b", "/wt", repo_path="/srv/b")
    p = board._tasks_payload()
    assert _row(p, "ha1")["ci_hold"] == TEXT
    assert _row(p, "ha1")["status_text"] == TEXT
    assert _row(p, "hb1")["ci_hold"] is None
    assert [h["slug"] for h in p["ci_holds"]] == [A]


def test_pre_ship_waiting_task_shows_hold():
    store.create_task("ha2", "repo-a", "b", "/wt", repo_path="/srv/a")
    store.set_state("ha2", "queued", cb.CI_HOLD_RESUME)
    assert _row(board._tasks_payload(), "ha2")["ci_hold"] == TEXT
    cb.mark_waiting("ha2", True)
    assert _row(board._tasks_payload(), "ha2")["ci_hold"] == TEXT


def test_in_ci_task_not_marked_held():
    store.create_task("ha3", "repo-a", "b", "/wt", repo_path="/srv/a")
    store.set_state("ha3", "ci-watching")
    assert _row(board._tasks_payload(), "ha3")["ci_hold"] is None


def test_api_ci_repo_carries_hold_and_cache_not_mutated():
    canned = {"generated_at": 1.0, "repos": [{"slug": A, "queue": []}, {"slug": B, "queue": []}]}
    out = board._ci_payload(lambda: canned)
    by = {r["slug"]: r for r in out["repos"]}
    assert by[A]["hold"]["text"] == TEXT and "hold" not in by[B]
    assert "hold" not in canned["repos"][0]


def test_js_renders_hold():
    assert "repo.hold&&repo.hold.text" in board._HTML
    assert "t.ci_hold" in board._HTML


def test_waiting_task_never_stalled_or_paged(monkeypatch):
    import watchdog
    store.create_task("hs1", "repo-a", "b", "/wt", repo_path="/srv/a")
    store.set_state("hs1", "reviewing")
    far = time.time() + 10 * 3600  # long after the last event
    t = store.get_task("hs1")
    # control: without the hold mark the task is stalled and the watchdog pings
    assert board._stall_info(t, store.events("hs1"), far, False)[0] is True
    pings = []
    monkeypatch.setattr(watchdog.notify, "notify_async", lambda *a, **k: pings.append(a))
    monkeypatch.setattr(cb, "is_waiting", lambda tid: tid == "hs1")
    assert board._stall_info(t, store.events("hs1"), far, False) == (False, None)
    assert "hs1" not in watchdog.check_stalls(now=far) and pings == []
    row = _row(board._tasks_payload(), "hs1")
    assert row["stalled"] is False and row["status_text"] == TEXT
    monkeypatch.setattr(cb, "is_waiting", lambda tid: False)
    assert "hs1" in watchdog.check_stalls(now=far)
