"""agy-next posts the Gemini quota rows of `agy usage` once per run; exit code unchanged."""
import calendar
import time

import pytest
from test_agy_next import run, setup, sh
from test_agy_next_status import STEP, fake_board

ISSUE_TEXT = """Quota:
Gemini Models            Weekly Limit Remaining     95%   2030-01-05 07:03 EST
Gemini Models            Five Hour Limit Remaining  92%   2029-12-30 12:42 EST
Claude and GPT models    Weekly Limit Remaining     100%
Claude and GPT models    Five Hour Limit Remaining  100%
"""


def epoch(s):  # TZ=UTC in the tests, so local time == UTC
    return float(calendar.timegm(time.strptime(s, "%Y-%m-%d %H:%M")))


def fake_agy(tmp_path, usage_body, stream=STEP):
    calls = tmp_path / "usage-calls"
    return (f'if [ "$1" = usage ]; then echo x >> {calls}\n{usage_body}\nfi\n' + stream)


def usage_text(text):
    return f"cat <<'EOF_USAGE'\n{text}EOF_USAGE\n"


def go(tmp_path, usage_body, mode="ok", stdin="y\n", stream=STEP, url=None, **extra_env):
    env, bare = setup(tmp_path, fake_agy(tmp_path, usage_body, stream))
    env["TZ"] = "UTC"
    env.update(extra_env)
    srv, posts = fake_board((tmp_path / "web/api/task/T1/plan").read_text(), mode)
    env["COXD_URL"] = url or f"http://127.0.0.1:{srv.server_port}"
    try:
        r = run(env, stdin)
    finally:
        srv.shutdown()
    lim = [p for p in posts if p[0] == "/api/agy-limits"]
    calls = tmp_path / "usage-calls"
    n = len(calls.read_text().splitlines()) if calls.exists() else 0
    return r, lim, n, bare


def warn_lines(r):
    return [ln for ln in r.stderr.splitlines() if "agy limits" in ln]


def test_issue_text(tmp_path):
    r, lim, n, bare = go(tmp_path, usage_text(ISSUE_TEXT))
    assert r.returncode == 0, r.stderr
    assert n == 1 and len(lim) == 1
    path, ctype, body = lim[0]
    assert ctype == "application/json"
    assert body == {
        "five_hour": {"left_pct": 92, "resets_at": epoch("2029-12-30 12:42")},
        "weekly": {"left_pct": 95, "resets_at": epoch("2030-01-05 07:03")},
    }
    assert "coxd-agy/T1" in sh("git", "branch", cwd=bare)
    assert not warn_lines(r)


def test_no_date_and_mixed(tmp_path):
    text = ("Quota:\nGemini Models  Weekly Limit Remaining  100%\n"
            "Gemini Models  Five Hour Limit Remaining  100%\n")
    r, lim, n, _ = go(tmp_path, usage_text(text))
    assert r.returncode == 0 and n == 1 and len(lim) == 1
    assert lim[0][2] == {"five_hour": {"left_pct": 100, "resets_at": None},
                         "weekly": {"left_pct": 100, "resets_at": None}}
    sub = tmp_path / "m"
    sub.mkdir()
    text = ("Gemini Models  Weekly Limit Remaining  80%  2030-01-05 07:03 EST\n"
            "Gemini Models  Five Hour Limit Remaining  100%\n")
    r, lim, n, _ = go(sub, usage_text(text))
    assert r.returncode == 0 and len(lim) == 1
    assert lim[0][2]["weekly"] == {"left_pct": 80, "resets_at": epoch("2030-01-05 07:03")}
    assert lim[0][2]["five_hour"] == {"left_pct": 100, "resets_at": None}


def test_other_column_widths(tmp_path):
    text = ("Gemini Models\tWeekly Limit Remaining\t95%\t2030-01-05 07:03 EST\n"
            "Gemini Models   Five Hour Limit Remaining 92%      2029-12-30 12:42\n")
    r, lim, n, _ = go(tmp_path, usage_text(text))
    assert r.returncode == 0 and n == 1 and len(lim) == 1
    assert lim[0][2]["weekly"]["left_pct"] == 95
    assert lim[0][2]["five_hour"] == {"left_pct": 92, "resets_at": epoch("2029-12-30 12:42")}


@pytest.mark.parametrize("text", [
    "Quota:\nClaude and GPT models  Weekly Limit Remaining  100%\n",
    "Quota:\nGemini Models  Weekly Limit Remaining  95%  2030-01-05 07:03 EST\n",
    "Quota:\nGemini Models  Five Hour Limit Remaining  95%\n",
    "Gemini Models  Weekly Limit Remaining  150%\nGemini Models  Five Hour Limit Remaining  9%\n",
    "Gemini Models  Weekly Limit Used  5%\nGemini Models  Five Hour Limit Used  8%\n",
    "garbage \x00\x01 !!\n",
    "",
])
def test_rows_missing_or_changed_text(tmp_path, text):
    r, lim, n, bare = go(tmp_path, usage_text(text))
    assert r.returncode == 0, r.stderr
    assert n == 1 and lim == []
    assert len(warn_lines(r)) <= 1
    assert "coxd-agy/T1" in sh("git", "branch", cwd=bare)


def test_agy_usage_error_exit(tmp_path):
    r, lim, n, bare = go(tmp_path, "echo 'unknown command usage' >&2; exit 2")
    assert r.returncode == 0, r.stderr
    assert n == 1 and lim == []
    assert len(warn_lines(r)) <= 1
    assert "coxd-agy/T1" in sh("git", "branch", cwd=bare)


def test_agy_usage_timeout(tmp_path):
    t0 = time.time()
    r, lim, n, bare = go(tmp_path, "sleep 5", AGY_USAGE_TIMEOUT="1")
    assert time.time() - t0 < 4.5
    assert r.returncode == 0, r.stderr
    assert n == 1 and lim == []
    assert len(warn_lines(r)) <= 1
    assert "coxd-agy/T1" in sh("git", "branch", cwd=bare)


@pytest.mark.parametrize("mode", ["500", "drop", "hang"])
def test_board_down_modes(tmp_path, mode):
    r, lim, n, bare = go(tmp_path, usage_text(ISSUE_TEXT), mode=mode)
    assert r.returncode == 0, r.stderr
    assert n == 1
    assert len([ln for ln in r.stderr.splitlines() if "agy limits" in ln]) <= 1
    assert "coxd-agy/T1" in sh("git", "branch", cwd=bare)


def test_board_refused(tmp_path):
    r, lim, n, bare = go(tmp_path, usage_text(ISSUE_TEXT), url="http://127.0.0.1:9")
    assert r.returncode != 2
    # plan fetch itself fails when nothing listens, so no run is started
    assert n == 0 and lim == []


def test_limits_post_fails_but_usage_post_unaffected(tmp_path):
    env, _ = setup(tmp_path, fake_agy(tmp_path, usage_text(ISSUE_TEXT)))
    env["TZ"] = "UTC"
    srv, posts = fake_board((tmp_path / "web/api/task/T1/plan").read_text())
    env["COXD_URL"] = f"http://127.0.0.1:{srv.server_port}"
    try:
        r = run(env, "y\n")
    finally:
        srv.shutdown()
    paths = [p[0] for p in posts]
    assert r.returncode == 0
    assert "/api/task/T1/agy-usage" in paths
    assert paths.index("/api/task/T1/agy-usage") < paths.index("/api/agy-limits")


RATE_LIMIT_STREAM = ('echo \'{"event":"init"}\'\n'
                     'echo \'{"type":"error","error":{"message":"429 rate limit exceeded"}}\'\n')


def test_rate_limit_run_still_posts_limits(tmp_path):
    rl = tmp_path / "rl-file"
    r, lim, n, _ = go(tmp_path, usage_text(ISSUE_TEXT), stream=RATE_LIMIT_STREAM,
                      AGY_NEXT_RL_FILE=str(rl))
    assert r.returncode == 1, r.stderr
    assert n == 1 and len(lim) == 1
    assert lim[0][2]["weekly"]["left_pct"] == 95
    assert rl.exists()


def test_declined_publish_still_one_usage_call(tmp_path):
    r, lim, n, _ = go(tmp_path, usage_text(ISSUE_TEXT), stdin="n\n")
    assert r.returncode == 1
    assert n == 1 and len(lim) == 1


def test_no_run_started_no_usage_call(tmp_path):
    env, _ = setup(tmp_path, fake_agy(tmp_path, usage_text(ISSUE_TEXT)))
    srv, posts = fake_board("not json at all")
    env["COXD_URL"] = f"http://127.0.0.1:{srv.server_port}"
    try:
        r = run(env, "y\n")
    finally:
        srv.shutdown()
    assert r.returncode != 0
    assert not (tmp_path / "usage-calls").exists()
    assert [p for p in posts if p[0] == "/api/agy-limits"] == []


@pytest.mark.parametrize("stdin,stream", [("y\n", STEP), ("n\n", STEP), ("", STEP),
                                          ("y\n", RATE_LIMIT_STREAM)])
def test_exit_code_same_with_working_or_failing_usage(tmp_path, stdin, stream):
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    ra, *_ = go(a, usage_text(ISSUE_TEXT), stdin=stdin, stream=stream)
    rb, *_ = go(b, "exit 3", stdin=stdin, stream=stream)
    assert ra.returncode == rb.returncode


def iso_epoch(s):  # UTC "%Y-%m-%dT%H:%M:%S"
    return float(calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%S")))


REAL_TABS = ("Gemini Models\tWeekly Limit Remaining\t64%\t2027-03-05T12:03:52Z\n"
             "Gemini Models\tFive Hour Limit Remaining\t31%\t2027-03-01T07:27:12Z\n")


@pytest.mark.parametrize("tz", ["UTC", "America/New_York", "Asia/Kolkata"])
def test_real_tab_shape_iso_utc(tmp_path, tz):
    assert "\t" in REAL_TABS
    r, lim, n, bare = go(tmp_path, usage_text(REAL_TABS), TZ=tz)
    assert r.returncode == 0, r.stderr
    assert n == 1 and len(lim) == 1
    assert lim[0][2] == {
        "weekly": {"left_pct": 64, "resets_at": iso_epoch("2027-03-05T12:03:52")},
        "five_hour": {"left_pct": 31, "resets_at": iso_epoch("2027-03-01T07:27:12")},
    }
    assert not warn_lines(r)
    assert "coxd-agy/T1" in sh("git", "branch", cwd=bare)


@pytest.mark.parametrize("tz", ["UTC", "Asia/Kolkata"])
def test_iso_offset(tmp_path, tz):
    text = ("Gemini Models\tWeekly Limit Remaining\t64%\t2027-03-05T07:03:52-05:00\n"
            "Gemini Models\tFive Hour Limit Remaining\t31%\t2027-03-01T12:57+05:30\n")
    r, lim, n, _ = go(tmp_path, usage_text(text), TZ=tz)
    assert r.returncode == 0, r.stderr
    assert len(lim) == 1
    assert lim[0][2]["weekly"]["resets_at"] == iso_epoch("2027-03-05T12:03:52")
    assert lim[0][2]["five_hour"]["resets_at"] == iso_epoch("2027-03-01T07:27:00")
    assert not warn_lines(r)


def test_old_form_is_local_time(tmp_path):
    text = ("Gemini Models\tWeekly Limit Remaining\t64%\t2027-03-05 07:03 EST\n"
            "Gemini Models\tFive Hour Limit Remaining\t31%\n")
    r, lim, n, _ = go(tmp_path, usage_text(text), TZ="America/New_York")
    assert r.returncode == 0, r.stderr
    assert lim[0][2]["weekly"]["resets_at"] == iso_epoch("2027-03-05T12:03:00")
    assert lim[0][2]["five_hour"] == {"left_pct": 31, "resets_at": None}


@pytest.mark.parametrize("bad", ["2027-02-30T10:00:00Z", "2027-03-05T25:00:00Z",
                                 "2027-03-05T10:00:00+25:00"])
def test_impossible_iso_date(tmp_path, bad):
    text = (f"Gemini Models\tWeekly Limit Remaining\t64%\t{bad}\n"
            "Gemini Models\tFive Hour Limit Remaining\t31%\t2027-03-01T07:27:12Z\n")
    r, lim, n, bare = go(tmp_path, usage_text(text))
    assert r.returncode == 0, r.stderr
    assert n == 1 and lim == []
    assert len(warn_lines(r)) == 1
    assert "coxd-agy/T1" in sh("git", "branch", cwd=bare)
