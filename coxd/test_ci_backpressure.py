"""CI back-pressure: enter/leave thresholds, hysteresis, alerts, persistence, hold text.

No network; invented repo slugs and injected get_ci / notify / clock.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-ci-hold-"))

import ci_backpressure as cb  # noqa: E402
import notify  # noqa: E402
import pytest  # noqa: E402
import registry  # noqa: E402

A = "acme-test/repo-a"
B = "acme-test/repo-b"
CFG = cb.config(None)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for var in ("COXD_CI_HOLD_QUEUE", "COXD_CI_HOLD_WAIT_MIN",
                "COXD_CI_RELEASE_QUEUE", "COXD_CI_RELEASE_WAIT_MIN"):
        monkeypatch.delenv(var, raising=False)
    try:
        cb._state_path().unlink()
    except OSError:
        pass
    cb.reset()
    yield
    cb.reset()


def repo(slug, queued, oldest_min=0, err=None, name=None):
    q = [{"waited_s": 0} for _ in range(queued)]
    if q:
        q[0]["waited_s"] = int(oldest_min * 60)
    return {"slug": slug, "name": name, "queue": q, "runs_error": err,
            "summary": {"jobs_waiting": queued}}


def repo_q(slug, entries, err=None, name=None):
    q = [dict(e) for e in entries]
    return {"slug": slug, "name": name, "queue": q, "runs_error": err,
            "summary": {"jobs_waiting": len(q)}}


class Sink:
    def __init__(self):
        self.calls = []

    def __call__(self, title, message, priority="default", **kw):
        self.calls.append((title, message, priority, kw))


def run(repos_, sink, t=None):
    t = time.time() if t is None else t
    return cb.refresh(get_ci=lambda: {"repos": repos_}, notify_fn=sink, now=lambda: t)


# --- pure evaluate ----------------------------------------------------------

def test_enter_on_queue_depth_exclusive():
    assert cb.evaluate(False, 6, 0, CFG) is False
    assert cb.evaluate(False, 7, 0, CFG) is True


def test_enter_on_oldest_wait():
    assert cb.evaluate(False, 1, 44 * 60 + 59, CFG) is False
    assert cb.evaluate(False, 1, 45 * 60, CFG) is True


def test_hysteresis():
    assert cb.evaluate(True, 4, 0, CFG) is True          # between thresholds: stays held
    assert cb.evaluate(False, 4, 0, CFG) is False        # not held: stays free
    assert cb.evaluate(True, 3, 14 * 60, CFG) is False   # drained: releases
    assert cb.evaluate(True, 0, 20 * 60, CFG) is True    # old wait blocks release
    assert cb.evaluate(True, 3, 15 * 60, CFG) is True


def test_config_overrides_and_bad_values():
    c = cb.config({"enter_queue": 10, "release_queue": 2})
    assert c["enter_queue"] == 10 and c["release_queue"] == 2
    bad = cb.config({"enter_queue": "x", "enter_wait_min": -5, "release_queue": True,
                     "release_wait_min": float("nan")})
    assert bad == CFG
    c = cb.config({"enter_queue": 2})  # release clamped so hysteresis never inverts
    assert c["release_queue"] == 2


def test_env_config(monkeypatch):
    monkeypatch.setenv("COXD_CI_HOLD_QUEUE", "9")
    monkeypatch.setenv("COXD_CI_HOLD_WAIT_MIN", "junk")
    c = cb.config(None)
    assert c["enter_queue"] == 9 and c["enter_wait_min"] == 45


def test_registry_override_and_disable():
    registry.save("ci-hold-ovr", {"ci_backpressure": {"enter_queue": 20}})
    sink = Sink()
    run([repo(A, 10, name="ci-hold-ovr")], sink)
    assert not cb.is_held(A)
    registry.save("ci-hold-off", {"ci_backpressure": {"enabled": False}})
    run([repo(B, 50, name="ci-hold-off")], sink)
    assert not cb.is_held(B) and sink.calls == []


# --- refresh / alerts -------------------------------------------------------

def test_one_alert_per_enter_and_leave():
    sink = Sink()
    run([repo(A, 2)], sink)
    assert sink.calls == [] and not cb.is_held(A)
    run([repo(A, 7, 52)], sink)
    assert cb.is_held(A) and len(sink.calls) == 1
    assert "held: CI queue deep (7 queued, oldest 52 min)" in sink.calls[0][1]
    run([repo(A, 9, 60)], sink)  # still held: no re-alert
    run([repo(A, 4, 10)], sink)  # hysteresis band: still held, no alert
    assert cb.is_held(A) and len(sink.calls) == 1
    run([repo(A, 3, 10)], sink)
    assert not cb.is_held(A) and len(sink.calls) == 2
    run([repo(A, 3, 10)], sink)
    assert len(sink.calls) == 2


def test_other_repo_unaffected():
    sink = Sink()
    run([repo(A, 8), repo(B, 1)], sink)
    assert cb.is_held(A) and not cb.is_held(B)


def test_runs_error_keeps_previous_state():
    sink = Sink()
    run([repo(A, 8)], sink)
    run([repo(A, 0, err="gh failed")], sink)
    assert cb.is_held(A) and len(sink.calls) == 1
    run([repo(B, 0, err="gh failed")], sink)
    assert not cb.is_held(B)


def test_restart_keeps_hold_without_realert():
    sink = Sink()
    run([repo(A, 8)], sink)
    cb.reset()  # simulate restart: reload from disk
    assert cb.is_held(A)
    run([repo(A, 8)], sink)
    assert len(sink.calls) == 1


def test_stale_hold_fails_open():
    sink = Sink()
    run([repo(A, 8)], sink, t=1000.0)
    assert cb.hold_info(A, now=lambda: 1000.0 + 60) is not None
    assert cb.hold_info(A, now=lambda: 1000.0 + cb.STALE_S + 1) is None


def test_no_payload_is_noop():
    sink = Sink()
    assert cb.refresh(get_ci=lambda: {"repos": [], "loading": True}, notify_fn=sink) == []
    assert cb.refresh(get_ci=lambda: {}, notify_fn=sink) == []


def test_hold_alert_is_board_level_not_sent():
    """A CI hold/release needs no action: it goes through notify.notify at `board` level,
    so nothing is sent (quiet hours or not) and the event is only recorded."""
    sent = []
    logged = []
    orig = (notify._config, notify._ntfy, notify.store.log_notify)
    notify._config = lambda: {"ntfy_topic": "t", "ntfy_server": "http://x"}
    notify._ntfy = lambda cfg, title, msg, url, prio, copy_text=None: sent.append(
        (title, msg, prio))
    notify.store.log_notify = lambda *a, **k: logged.append(k)
    try:
        cb.refresh(get_ci=lambda: {"repos": [repo(A, 8, 50)]}, notify_fn=notify.notify,
                   now=lambda: 5.0)
    finally:
        notify._config, notify._ntfy, notify.store.log_notify = orig
    assert sent == []
    assert len(logged) == 1 and logged[0].get("level") == "board"


def test_hold_text_and_info():
    assert cb.hold_text(7, 52) == "held: CI queue deep (7 queued, oldest 52 min)"
    run([repo(A, 7, 52)], Sink())
    info = cb.hold_info(A)
    assert info["text"] == "held: CI queue deep (7 queued, oldest 52 min)"
    assert [h["slug"] for h in cb.all_holds()] == [A]


def test_module_never_touches_ci_mutation():
    src = open(cb.__file__, encoding="utf-8").read()
    for word in ("cancel", "rerun", "gh run", "subprocess"):
        assert word not in src.replace("never cancels or rerun", "").replace(
            "cancelled or rerun", ""), word


def test_is_held_skips_slug_lookup_when_nothing_held(monkeypatch):
    import ci_triage
    calls = []
    monkeypatch.setattr(ci_triage, "repo_slug", lambda p: calls.append(p))
    assert cb.is_held("/srv/x") is False and calls == []


def test_non_github_repo_lookup_is_cached(monkeypatch):
    import ci_triage
    calls = []
    monkeypatch.setattr(ci_triage, "repo_slug", lambda p: calls.append(p))
    run([repo(A, 8)], Sink())  # a hold exists, so lookups happen
    for _ in range(3):
        assert cb.is_held("/srv/not-github") is False
    assert calls == ["/srv/not-github"]


def test_second_long_hold_is_reported_again():
    """Each long hold (after a release) asks to be re-queued, so it is reported once more."""
    sink = Sink()
    for start in (1000.0, 100000.0):
        run([repo(A, 8, 50)], sink, t=start)  # enters the hold
        run([repo(A, 8, 50)], sink, t=start + cb.LONG_HOLD_S + 60)  # still held, over 2 h
        run([repo(A, 0, 0)], sink, t=start + cb.LONG_HOLD_S + 120)  # released
    long = [c for c in sink.calls if c[3].get("kind") == "ci-hold-long"]
    assert len(long) == 2 and all(c[3].get("renew") is True for c in long)


def test_dependabot_only_job_does_not_hold():
    sink = Sink()
    changed = run([repo_q(A, [{"waited_s": 4 * 3600, "dependabot": True}])], sink)
    assert changed == []
    assert not cb.is_held(A)
    assert sink.calls == []


def test_dependabot_plus_real_run_holds_and_counts_only_real():
    sink = Sink()
    r = repo_q(A, [
        {"waited_s": 4 * 3600, "dependabot": True},
        {"waited_s": 50 * 60, "dependabot": False},
    ])
    assert r["summary"]["jobs_waiting"] == 2
    run([r], sink)
    assert cb.is_held(A)
    assert cb.hold_info(A)["text"] == "held: CI queue deep (1 queued, oldest 50 min)"


def test_held_repo_with_only_dependabot_left_is_released():
    sink = Sink()
    run([repo(A, 8, 50)], sink)
    assert cb.is_held(A) and len(sink.calls) == 1
    run([repo_q(A, [{"waited_s": 4 * 3600, "dependabot": True}])], sink)
    assert not cb.is_held(A)
    assert len(sink.calls) == 2
    assert sink.calls[1][3].get("kind") == "ci-hold-release"


def test_dependabot_pr_test_run_and_missing_key_still_count():
    sink = Sink()
    run([repo_q(A, [{"waited_s": 50 * 60, "dependabot": False}])], sink)
    assert cb.is_held(A)
    sink_b = Sink()
    run([repo_q(B, [{"waited_s": 50 * 60}])], sink_b)
    assert cb.is_held(B)
