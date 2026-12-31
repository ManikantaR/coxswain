"""agy-next guards: no AI-launched runs, and only one agy run at a time."""
import os
import signal
import subprocess
import time

from test_agy_next import SCRIPT, setup
from test_agy_next_next import _row, _run_next, _setup_next

CHANGE = "echo hi > new.txt\n"


def _stub(tmp_path, body):
    """Replace the stub agy with one that records each call, then runs body."""
    marker = tmp_path / "agy_calls.log"
    agy = tmp_path / "bin" / "agy"
    agy.write_text(f'#!/bin/sh\n[ "$1" = usage ] && exit 2\necho call >> "{marker}"\n{body}')
    agy.chmod(0o755)
    return marker


def _run(env, *args, stdin="y\n"):
    return subprocess.run([str(SCRIPT), *args], env=env, input=stdin,
                          capture_output=True, text=True)


def _seed_lock(tmp_path, pid, task="task-test-9"):
    d = tmp_path / "runs" / ".lock-global"
    d.mkdir(parents=True)
    (d / "owner").write_text(f"{pid} {task}\n")
    return d


def _dead_pid():
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


def _live_proc():
    return subprocess.Popen(["sleep", "60"])


def test_single_run_refused_under_ai_tool(tmp_path):
    env, _ = setup(tmp_path, CHANGE)
    marker = _stub(tmp_path, CHANGE)
    for var, val in (("CLAUDECODE", "1"), ("CLAUDE_CODE_ENTRYPOINT", "cli")):
        r = _run({**env, var: val}, "T1")
        assert r.returncode == 2, r.stderr
        assert "plain terminal" in r.stderr
        assert not marker.exists()
        assert not list((tmp_path / "runs").glob(".lock-*"))


def test_stray_parent_pid_does_not_bypass_guard(tmp_path):
    env, _ = setup(tmp_path, CHANGE)
    marker = _stub(tmp_path, CHANGE)
    r = _run({**env, "CLAUDECODE": "1", "AGY_NEXT_PARENT_PID": "1"}, "T1")
    assert r.returncode == 2
    assert not marker.exists()


def test_prune_refused_under_ai_tool(tmp_path):
    env, _ = setup(tmp_path, CHANGE)
    bad = {**env, "CLAUDECODE": "1"}
    r = _run(bad, "--prune")
    assert r.returncode == 2 and "plain terminal" in r.stderr
    r = _run(bad, "--prune", "--dry-run")
    assert r.returncode == 0, r.stderr


def test_global_lock_live_pid_blocks(tmp_path):
    env, _ = setup(tmp_path, CHANGE)
    marker = _stub(tmp_path, CHANGE)
    live = _live_proc()
    try:
        lock = _seed_lock(tmp_path, live.pid)
        r = _run(env, "T1")
        assert r.returncode == 1
        assert "task-test-9" in r.stderr
        assert not marker.exists()
        assert (lock / "owner").read_text().startswith(f"{live.pid} ")
        assert not (tmp_path / "runs" / ".lock-T1").exists()
    finally:
        live.kill()
        live.wait()


def test_global_lock_dead_pid_taken_over(tmp_path):
    env, _ = setup(tmp_path, CHANGE)
    marker = _stub(tmp_path, CHANGE)
    _seed_lock(tmp_path, _dead_pid())
    r = _run(env, "T1")
    assert r.returncode == 0, r.stderr
    assert "taking over stale lock" in r.stderr
    assert marker.exists()
    assert not (tmp_path / "runs" / ".lock-global").exists()


def test_lock_released_after_normal_run(tmp_path):
    env, _ = setup(tmp_path, CHANGE)
    r = _run(env, "T1")
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / "runs" / ".lock-global").exists()
    assert not (tmp_path / "runs" / ".lock-T1").exists()


def test_lock_released_after_failing_run(tmp_path):
    env, _ = setup(tmp_path, "true\n")  # makes no change -> exit 1
    r = _run(env, "T1")
    assert r.returncode == 1
    assert not (tmp_path / "runs" / ".lock-global").exists()
    assert not (tmp_path / "runs" / ".lock-T1").exists()


def _interrupt(tmp_path, sig):
    env, _ = setup(tmp_path, "exec sleep 60\n")
    _stub(tmp_path, "exec sleep 60\n")
    lock = tmp_path / "runs" / ".lock-global"
    p = subprocess.Popen([str(SCRIPT), "T1"], env=env, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, start_new_session=True)
    try:
        deadline = time.time() + 30
        while time.time() < deadline and not (lock / "owner").exists():
            time.sleep(0.05)
        assert (lock / "owner").exists()
        assert (lock / "owner").read_text().split()[0] == str(p.pid)
        os.killpg(p.pid, sig)
        p.communicate(timeout=30)
    finally:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
    assert p.returncode == 130
    assert not lock.exists()
    assert not (tmp_path / "runs" / ".lock-T1").exists()


def test_lock_released_after_sigint(tmp_path):
    _interrupt(tmp_path, signal.SIGINT)


def test_lock_released_after_sigterm(tmp_path):
    _interrupt(tmp_path, signal.SIGTERM)


def test_next_blocked_by_running_task(tmp_path):
    rows = [_row("task-test-1", issue=1, title="First task")]
    env, _, srv, marker, _, _ = _setup_next(tmp_path, CHANGE, rows)
    live = _live_proc()
    try:
        lock = _seed_lock(tmp_path, live.pid)
        r = _run_next(env, stdin="y\n")
    finally:
        srv.shutdown()
        live.kill()
        live.wait()
    assert r.returncode == 1
    assert "task-test-9" in r.stderr
    assert "Run it?" not in r.stdout
    assert not marker.exists()
    assert lock.exists()


def test_next_runs_two_tasks_without_deadlock(tmp_path):
    def q(idx):
        rows = [_row("task-test-1", issue=1, title="First task"),
                _row("task-test-2", issue=2, title="Second task")]
        return rows[idx:]

    env, _, srv, marker, _, _ = _setup_next(tmp_path, CHANGE, q)
    env["AGY_NEXT_MAX"] = "2"
    try:
        # run 1, publish 1, run 2, publish 2
        r = _run_next(env, stdin="y\ny\ny\ny\n")
    finally:
        srv.shutdown()
    assert r.returncode == 0, r.stderr
    assert marker.read_text().count("call") == 2
    assert not list((tmp_path / "runs").glob(".lock-*"))
