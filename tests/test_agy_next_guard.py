"""agy-next refuses to re-run a task that is no longer waiting_agy (unless --force)."""
import json
import subprocess
import time

import pytest
from test_agy_next import SCRIPT, setup, sh


def run_args(env, *args, stdin="y\n"):
    return subprocess.run([str(SCRIPT), "T1", *args], env=env, input=stdin,
                          capture_output=True, text=True)


def agy_stub(tmp_path):
    marker = tmp_path / "agy-ran"
    return marker, f"touch {marker}\necho hi > new.txt\necho '{{}}'\n"


def write_board(tmp_path, state, pickup=True, waiting_since=None):
    row = {"id": "T1", "state": state, "waiting_since": waiting_since}
    if pickup:
        row["agy_pickup"] = {"sha": "abc1234def", "ts": time.time() - 45 * 60}
    (tmp_path / "web/api/tasks").write_text(json.dumps({"tasks": [row]}))


def push_round_commit(tmp_path, env, subject="agy: T1 round 2"):
    seed = tmp_path / "seed"
    (seed / "b.txt").write_text("b\n")
    sh("git", "add", ".", cwd=seed)
    sh("git", "commit", "-qm", subject, cwd=seed, env=env)
    sh("git", "push", "-q", "origin", "HEAD:coxd-agy/T1", cwd=seed)


@pytest.mark.parametrize("state", ["queued", "gating", "pr_ready"])
def test_not_waiting_skips_without_running_agy(tmp_path, state):
    marker, body = agy_stub(tmp_path)
    env, _ = setup(tmp_path, body)
    write_board(tmp_path, state)
    r = run_args(env)
    assert r.returncode == 0, r.stderr
    assert not marker.exists()
    assert "Nothing to do" in r.stdout and f"state: {state}" in r.stdout
    assert "abc1234" in r.stdout and "45 min" in r.stdout


def test_waiting_agy_runs(tmp_path):
    marker, body = agy_stub(tmp_path)
    env, bare = setup(tmp_path, body)
    write_board(tmp_path, "waiting_agy", pickup=False, waiting_since=time.time() - 60)
    r = run_args(env)
    assert r.returncode == 0, r.stderr
    assert marker.exists()
    subject = sh("git", "log", "-1", "--format=%s", "coxd-agy/T1", cwd=bare).strip()
    assert subject == "agy: T1 round 2"


def test_force_runs_when_not_waiting(tmp_path):
    marker, body = agy_stub(tmp_path)
    env, _ = setup(tmp_path, body)
    write_board(tmp_path, "queued")
    r = run_args(env, "--force")
    assert marker.exists() and "Nothing to do" not in r.stdout


def test_board_down_with_round_commit_skips(tmp_path):
    marker, body = agy_stub(tmp_path)
    env, _ = setup(tmp_path, body)
    push_round_commit(tmp_path, env)
    r = run_args(env)
    assert r.returncode == 0, r.stderr
    assert not marker.exists()
    assert "Nothing to do" in r.stdout and "board unreachable" in r.stdout


def test_board_down_other_subject_runs(tmp_path):
    marker, body = agy_stub(tmp_path)
    env, _ = setup(tmp_path, body)
    push_round_commit(tmp_path, env, "agy: T1 round 1")
    run_args(env)
    assert marker.exists()


def test_board_down_no_branch_runs(tmp_path):
    marker, body = agy_stub(tmp_path)
    env, _ = setup(tmp_path, body)
    run_args(env)
    assert marker.exists()


def test_waiting_agy_board_wins_over_old_round_commit(tmp_path):
    marker, body = agy_stub(tmp_path)
    env, _ = setup(tmp_path, body)
    push_round_commit(tmp_path, env)
    write_board(tmp_path, "waiting_agy", pickup=False, waiting_since=time.time() + 3600)
    run_args(env)
    assert marker.exists()


def test_board_without_task_falls_back_to_commit_evidence(tmp_path):
    marker, body = agy_stub(tmp_path)
    env, _ = setup(tmp_path, body)
    push_round_commit(tmp_path, env)
    (tmp_path / "web/api/tasks").write_text(json.dumps({"tasks": []}))
    r = run_args(env)
    assert not marker.exists() and "Nothing to do" in r.stdout


def test_no_changes_message_explains(tmp_path):
    env, _ = setup(tmp_path, "echo '{}'\n")
    write_board(tmp_path, "waiting_agy", pickup=False)
    r = run_args(env)
    assert r.returncode == 1
    assert "agy finished but changed no files" in r.stdout and "stays waiting_agy" in r.stdout
