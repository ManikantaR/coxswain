"""Tests for `agy-next --batch`: one yes for up to three named tasks."""
import fcntl
import http.server
import json
import os
import pty
import select
import struct
import subprocess
import termios
import threading

import pytest
from test_agy_next import SCRIPT, setup, sh

T1, T2, T3 = "task-test-1", "task-test-2", "task-test-3"
OK_RESULT = '{"type":"result","subtype":"success","usage":{"input_tokens":3,"output_tokens":4}}'

# Per-task fake agy behaviours (shell snippets; cwd is the task's worktree).
CH = 'echo "change $ID" > "$ID.txt"\n'
GOOD = f'echo "change $ID" > "$ID.txt"\necho \'{OK_RESULT}\'\n'
WARN_SUSP = 'echo "feature disabled; cache suspended" >&2\n'
WARN_ACCT = 'echo "warning: account disabled for this user" >&2\n'
BEHAVIOURS = {
    "good": GOOD,
    "nonzero_changed": GOOD + "exit 1\n",
    "nonzero_nochange": "exit 1\n",
    "no_result": 'echo "change $ID" > "$ID.txt"\necho \'{"type":"assistant","text":"done"}\'\n',
    "error_event": GOOD + 'echo \'{"type":"error","message":"boom"}\'\n',
    "is_error": 'echo "change $ID" > "$ID.txt"\necho \'{"type":"result","is_error":true}\'\n',
    "no_changes": f"echo '{OK_RESULT}'\n",
    "many_files": (
        'for n in $(seq 1 80); do echo "$n" > "$ID-$n.txt"; done\n'
        f"echo '{OK_RESULT}'\n"
    ),
    "warn_suspended": WARN_SUSP + GOOD,
    "warn_account": WARN_ACCT + GOOD + "exit 1\n",
    "usage_limit": CH + 'echo "429 Too Many Requests: quota exceeded" >&2\nexit 1\n',
    "refused_403": CH + 'echo \'{"type":"error","message":"403 Forbidden"}\'\nexit 1\n',
    "refused_stderr": CH + 'echo "permission denied for this account" >&2\nexit 1\n',
    "words_only": (
        'echo "403 suspended terms of service" > "$ID.txt"\n'
        'echo \'{"type":"assistant","text":"I saw a 403 and suspended"}\'\n'
        f"echo '{OK_RESULT}'\n"
    ),
}
MSG = "agy refused access. Do not run it again until you have checked your account."


class Env:
    pass


def make(tmp_path, behaviours=None, rounds=None, states=None, flip=None, ids=(T1, T2, T3),
         qmodel=None, flip_round=None):
    behaviours = behaviours or {}
    env, bare = setup(tmp_path, "exit 0\n")
    base = sh("git", "rev-parse", "HEAD", cwd=tmp_path / "repo/proj").strip()
    bin_ = tmp_path / "bin"
    calls = tmp_path / "agy_calls.log"
    calls.write_text("")
    models = tmp_path / "agy_models.log"
    models.write_text("")
    beh = tmp_path / "behave"
    beh.mkdir()
    for i in ids:
        (beh / i).write_text(BEHAVIOURS[behaviours.get(i, "good")])
    (bin_ / "agy").write_text(
        "#!/bin/sh\n"
        '[ "$1" = usage ] && exit 2\n'
        "ID=$(printf '%s' \"$2\" | sed -n 's/.*TASKID=\\([A-Za-z0-9._-]*\\).*/\\1/p' | head -1)\n"
        f'echo "$ID" >> "{calls}"\n'
        'while [ $# -gt 0 ]; do [ "$1" = --model ] && M=$2; shift; done\n'
        f'echo "$ID $M" >> "{models}"\n'
        f'. "{beh}/$ID"\n'
    )
    sleep_log = tmp_path / "sleep.log"
    (bin_ / "sleep").write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{sleep_log}"\n')
    (bin_ / "sleep").chmod(0o755)

    state = {i: (states or {}).get(i, "waiting_agy") for i in ids}
    rnd = {i: (rounds or {}).get(i, 1) for i in ids}
    counter = {"tasks": 0}

    class H(http.server.BaseHTTPRequestHandler):
        def _send(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/api/tasks":
                counter["tasks"] += 1
                if flip and counter["tasks"] >= flip[0]:
                    state[flip[1]] = flip[2]
                if flip_round and counter["tasks"] >= flip_round[0]:
                    rnd[flip_round[1]] = flip_round[2]
                return self._send({"tasks": [{"id": i, "state": state[i]} for i in ids]})
            if self.path == "/api/agy/queue":
                rows = [{"id": i, "repo": "proj", "issue": 100 + n, "title": f"Title {n}",
                         "files": ["a.py", "b.py"], "status": "ready",
                         "model": qmodel or "gemini-4-hydrogen-high"} for n, i in enumerate(ids)]
                return self._send({"queue": rows})
            if self.path.startswith("/api/task/") and self.path.endswith("/plan"):
                tid = self.path.split("/")[3]
                return self._send({"task_id": tid, "repo": "proj", "branch": f"coxd-agy/{tid}",
                                   "base_sha": base, "round": rnd.get(tid, 1),
                                   "plan_md": f"TASKID={tid} do it"})
            self._send({}, 404)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(n)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    env["COXD_URL"] = f"http://127.0.0.1:{srv.server_port}"
    env["AGY_NEXT_PRUNE"] = "0"
    env["AGY_NEXT_COUNTDOWN_SECS"] = "0"
    e = Env()
    e.env, e.bare, e.srv, e.calls, e.sleep_log, e.state = env, bare, srv, calls, sleep_log, state
    e.models = models
    return e


def run_tty(e, args, answer="y\n", env_extra=None, timeout=60):
    """Run agy-next with a pseudo-terminal on stdin; the answer is typed on it."""
    master, slave = pty.openpty()
    env = {**e.env, **(env_extra or {})}
    try:
        p = subprocess.Popen([str(SCRIPT), *args], env=env, stdin=slave,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        os.close(slave)
        os.write(master, answer.encode())
        out, err = p.communicate(timeout=timeout)
    finally:
        os.close(master)
    return p.returncode, out, err


def run_full_tty(e, args, answers="y\n", env_extra=None, timeout=90):
    """stdin AND stdout are a 24-line pseudo-terminal (so git would page); returns (rc, out).
    Each line of `answers` is typed when its question is on the screen, not before."""
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    env = {**e.env, **(env_extra or {})}
    p = subprocess.Popen([str(SCRIPT), *args], env=env, stdin=slave, stdout=slave,
                         stderr=subprocess.PIPE, text=True)
    os.close(slave)
    todo, asked = answers.splitlines(keepends=True), 0
    buf = b""
    try:
        while True:
            if not select.select([master], [], [], timeout)[0]:
                p.kill()
                break
            try:
                d = os.read(master, 65536)
            except OSError:
                break
            if not d:
                break
            buf += d
            while todo and buf.count(b"[y/N] ") > asked:
                asked += 1
                os.write(master, todo.pop(0).encode())
        p.wait(timeout=timeout)
    finally:
        os.close(master)
        p.stderr.close()
    return p.returncode, buf.decode(errors="replace")


def fake_pager(e, tmp_path):
    log = tmp_path / "pager.log"
    pg = tmp_path / "fakepager"
    pg.write_text(f'#!/bin/sh\necho called >> "{log}"\ncat\n')
    pg.chmod(0o755)
    return log, {"GIT_PAGER": str(pg), "PAGER": str(pg)}


def run_pipe(e, args, stdin="y\n", env_extra=None):
    r = subprocess.run([str(SCRIPT), *args], env={**e.env, **(env_extra or {})}, input=stdin,
                       capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout, r.stderr


def agy_calls(e):
    return e.calls.read_text().split()


def branches(e):
    return sh("git", "branch", "--list", "coxd-agy/*", cwd=e.bare).split()


def last_line(out):
    return out.strip().splitlines()[-1]


def test_three_good_tasks_one_question_three_pushes_in_order(tmp_path):
    e = make(tmp_path)
    rc, out, err = run_tty(e, ["--batch", T1, T2, T3], env_extra={"AGY_NEXT_COUNTDOWN_SECS": "2"})
    assert rc == 0, err
    assert out.count("Run these 3 and send each to coxd for review? [y/N]") == 1
    assert "Publish" not in out
    assert agy_calls(e) == [T1, T2, T3]
    assert sorted(b for b in branches(e) if b != "*") == [f"coxd-agy/{t}" for t in (T1, T2, T3)]
    for t in (T1, T2, T3):
        subj = sh("git", "log", "-1", "--format=%s", f"coxd-agy/{t}", cwd=e.bare).strip()
        assert subj == f"agy: {t} round 1"
    order = [sh("git", "log", "-1", "--format=%ct", f"coxd-agy/{t}", cwd=e.bare)
             for t in (T1, T2, T3)]
    assert order == sorted(order)
    assert last_line(out) == f"agy-next batch: sent: all 3 ({T1}, {T2}, {T3})"
    # one 2 s countdown between tasks 1-2 and 2-3, none before the first
    assert e.sleep_log.read_text().split().count("1") == 4
    # one line per task: issue, title, number of files, model
    assert "#100 Title 0 · 2 files · gemini-4-hydrogen-high" in out


@pytest.mark.parametrize("answer", ["n\n", "\n"])
def test_answer_no_runs_nothing(tmp_path, answer):
    e = make(tmp_path)
    rc, out, _ = run_tty(e, ["--batch", T1, T2], answer=answer)
    assert rc == 0 and "stopped" in out
    assert agy_calls(e) == [] and branches(e) == []


@pytest.mark.parametrize("args,code", [
    ([T1, T2, T3, "task-test-4"], 2),
    ([T1, T2, T1], 2),
    ([T1, "../x"], 2),
    ([T1, ".hidden"], 2),
    ([], 2),
    ([T1, "--force"], 2),
    ([T1, "--no-sandbox"], 2),
    ([T1, "--model", "m"], 2),
])
def test_bad_arguments_refused_before_anything_runs(tmp_path, args, code):
    e = make(tmp_path, ids=(T1, T2, T3, "task-test-4"))
    rc, out, err = run_tty(e, ["--batch", *args], env_extra={"AGY_NEXT_MAX": "9"})
    assert rc == code, err
    assert out == "" or "Run these" not in out
    assert agy_calls(e) == []


def test_not_waiting_task_refused(tmp_path):
    e = make(tmp_path, states={T2: "queued"})
    rc, out, err = run_tty(e, ["--batch", T1, T2])
    assert rc == 1 and T2 in err and "waiting_agy" in err
    assert "Run these" not in out and agy_calls(e) == []


def test_unknown_task_refused(tmp_path):
    e = make(tmp_path)
    rc, out, err = run_tty(e, ["--batch", T1, "task-test-9"])
    assert rc == 1 and "task-test-9" in err and agy_calls(e) == []


def test_round_two_refused(tmp_path):
    e = make(tmp_path, rounds={T2: 2})
    rc, out, err = run_tty(e, ["--batch", T1, T2])
    assert rc == 1 and T2 in err and "round 2" in err
    assert "Run these" not in out and agy_calls(e) == []


def test_unreachable_board_refused(tmp_path):
    e = make(tmp_path)
    e.srv.shutdown()
    e.srv.server_close()
    rc, out, err = run_tty(e, ["--batch", T1])
    assert rc == 1 and "unreachable" in err
    assert "Run these" not in out and agy_calls(e) == []


def test_piped_yes_refused(tmp_path):
    e = make(tmp_path)
    rc, out, err = run_pipe(e, ["--batch", T1, T2], stdin="y\n")
    assert rc == 2 and "terminal" in err
    assert agy_calls(e) == [] and branches(e) == []


def test_refused_inside_ai_tool(tmp_path):
    e = make(tmp_path)
    rc, out, err = run_tty(e, ["--batch", T1], env_extra={"CLAUDECODE": "1"})
    assert rc == 2 and agy_calls(e) == []


def test_env_batch_var_does_not_skip_single_run_question(tmp_path):
    e = make(tmp_path)
    rc, out, err = run_pipe(e, [T1], stdin="n\n",
                            env_extra={"AGY_NEXT_BATCH": "1", "AGY_NEXT_PARENT_PID": "1"})
    assert "Publish coxd-agy/task-test-1 to origin? [y/N]" in out
    assert "not published" in out and rc == 1
    assert branches(e) == []


@pytest.mark.parametrize("kind,why", [
    ("nonzero_changed", "status 1"),
    ("nonzero_nochange", "status 1"),
    ("no_result", "status 1"),
    ("error_event", "status 1"),
    ("is_error", "status 1"),
    ("no_changes", "status 1"),
    ("usage_limit", "usage limit"),
    ("push_fails", "status 1"),
])
def test_second_task_fails_stops_the_batch(tmp_path, kind, why):
    e = make(tmp_path, behaviours={T2: kind} if kind != "push_fails" else {})
    if kind == "push_fails":
        hook = e.bare / "hooks/pre-receive"
        hook.write_text(
            "#!/bin/sh\nwhile read o n ref; do\n"
            f'  [ "$ref" = refs/heads/coxd-agy/{T2} ] && exit 1\ndone\nexit 0\n')
        hook.chmod(0o755)
    rc, out, err = run_tty(e, ["--batch", T1, T2, T3])
    assert rc == (3 if kind == "usage_limit" else 1), (out, err)
    assert agy_calls(e) == [T1, T2]  # the third never starts
    pushed = [b for b in branches(e) if b != "*"]
    assert pushed == [f"coxd-agy/{T1}"]
    line = last_line(out)
    assert line.startswith(f"agy-next batch: sent: {T1}; stopped: {T2} (")
    assert why in line and line.endswith(f"not started: {T3}")
    # the stopped task keeps its worktree (and, where agy changed files, those changes)
    wt = tmp_path / "repo/proj.agy" / T2
    assert wt.exists()
    if kind not in ("nonzero_nochange", "no_changes"):
        assert (wt / f"{T2}.txt").exists()


def test_nonzero_exit_with_changes_is_not_committed(tmp_path):
    e = make(tmp_path, behaviours={T1: "nonzero_changed"})
    rc, out, err = run_tty(e, ["--batch", T1, T2])
    assert rc == 1 and agy_calls(e) == [T1] and branches(e) == []
    wt = tmp_path / "repo/proj.agy" / T1
    assert (wt / f"{T1}.txt").read_text() == f"change {T1}\n"
    assert last_line(out).endswith(f"not started: {T2}")


@pytest.mark.parametrize("kind", ["refused_403", "refused_stderr"])
def test_refused_access_stops_with_4(tmp_path, kind):
    e = make(tmp_path, behaviours={T2: kind})
    rc, out, err = run_tty(e, ["--batch", T1, T2, T3])
    assert rc == 4
    assert MSG in err
    assert agy_calls(e) == [T1, T2]
    assert [b for b in branches(e) if b != "*"] == [f"coxd-agy/{T1}"]
    assert last_line(out).endswith(f"not started: {T3}")
    assert (tmp_path / "repo/proj.agy" / T2 / f"{T2}.txt").exists()


def test_words_403_suspended_in_model_text_or_files_do_not_stop(tmp_path):
    e = make(tmp_path, behaviours={T1: "words_only", T2: "words_only"}, ids=(T1, T2))
    rc, out, err = run_tty(e, ["--batch", T1, T2])
    assert rc == 0, err
    assert MSG not in err
    assert len([b for b in branches(e) if b != "*"]) == 2


def test_task_that_left_waiting_agy_during_countdown_is_not_run(tmp_path):
    # /api/tasks: 1 = preflight, 2 = before task 1, 3 = before task 2 (after the countdown)
    e = make(tmp_path, flip=(3, T2, "queued"))
    rc, out, err = run_tty(e, ["--batch", T1, T2, T3])
    assert rc == 1
    assert agy_calls(e) == [T1]
    assert [b for b in branches(e) if b != "*"] == [f"coxd-agy/{T1}"]
    line = last_line(out)
    assert f"stopped: {T2} (no longer waiting_agy" in line and line.endswith(f"not started: {T3}")


def test_bad_countdown_variable_refused(tmp_path):
    e = make(tmp_path)
    rc, out, err = run_tty(e, ["--batch", T1], env_extra={"AGY_NEXT_COUNTDOWN_SECS": "x"})
    assert rc == 2 and agy_calls(e) == []


def test_single_run_still_asks_before_publishing(tmp_path):
    e = make(tmp_path)
    rc, out, err = run_pipe(e, [T1], stdin="n\n")
    assert "Publish coxd-agy/task-test-1 to origin? [y/N]" in out
    assert "not published" in out and branches(e) == []
    (tmp_path / "again").mkdir()
    e2 = make(tmp_path / "again")
    rc, out, err = run_pipe(e2, [T1], stdin="y\n")
    assert rc == 0 and f"coxd-agy/{T1}" in "".join(branches(e2))


def test_next_still_asks_before_publishing(tmp_path):
    e = make(tmp_path, ids=(T1,))
    rc, out, err = run_pipe(e, ["--next"], stdin="y\nn\n")
    assert "Run it? [y/N]" in out
    assert "Publish coxd-agy/task-test-1 to origin? [y/N]" in out
    assert "not published" in out and branches(e) == []


@pytest.mark.parametrize("args", [["--next"], [T1]])
def test_refused_access_in_next_and_single_run(tmp_path, args):
    e = make(tmp_path, behaviours={T1: "refused_403"}, ids=(T1,))
    rc, out, err = run_pipe(e, args, stdin="y\ny\n")
    assert rc == 4
    assert err.count(MSG) == 1
    assert "Publish" not in out and branches(e) == []


def test_single_run_never_pages_the_diff_stat(tmp_path):
    e = make(tmp_path, behaviours={T1: "many_files"}, ids=(T1,))
    log, genv = fake_pager(e, tmp_path)
    rc, out = run_full_tty(e, [T1], answers="y\n", env_extra=genv)
    assert not log.exists()
    assert "80 files changed" in out
    assert "Publish coxd-agy/task-test-1 to origin? [y/N]" in out
    assert rc == 0 and [b for b in branches(e) if b != "*"] == [f"coxd-agy/{T1}"]


def test_batch_never_pages_the_diff_stat(tmp_path):
    e = make(tmp_path, behaviours={T1: "many_files", T2: "many_files"}, ids=(T1, T2))
    log, genv = fake_pager(e, tmp_path)
    rc, out = run_full_tty(e, ["--batch", T1, T2], answers="y\n", env_extra=genv)
    assert not log.exists()
    assert out.count("80 files changed") == 2
    assert rc == 0 and agy_calls(e) == [T1, T2]
    assert len([b for b in branches(e) if b != "*"]) == 2


def test_next_never_pages_the_diff_stat(tmp_path):
    e = make(tmp_path, behaviours={T1: "many_files"}, ids=(T1,))
    log, genv = fake_pager(e, tmp_path)
    rc, out = run_full_tty(e, ["--next"], answers="y\ny\n", env_extra=genv)
    assert not log.exists()
    assert "80 files changed" in out and "Publish coxd-agy/task-test-1" in out


def test_harmless_suspended_or_disabled_warning_does_not_stop(tmp_path):
    e = make(tmp_path, behaviours={T1: "warn_suspended", T2: "warn_suspended"}, ids=(T1, T2))
    rc, out, err = run_tty(e, ["--batch", T1, T2])
    assert rc == 0, err
    assert MSG not in err
    assert agy_calls(e) == [T1, T2]


def test_suspended_with_account_context_stops_with_4(tmp_path):
    e = make(tmp_path, behaviours={T2: "warn_account"})
    rc, out, err = run_tty(e, ["--batch", T1, T2, T3])
    assert rc == 4 and MSG in err
    assert agy_calls(e) == [T1, T2]


def test_task_that_went_to_round_two_before_its_turn_is_not_run(tmp_path):
    # /api/tasks: 1 = preflight, 2 = before task 1, 3 = before task 2
    e = make(tmp_path, flip_round=(3, T2, 2))
    rc, out, err = run_tty(e, ["--batch", T1, T2, T3])
    assert rc == 1
    assert agy_calls(e) == [T1]
    assert [b for b in branches(e) if b != "*"] == [f"coxd-agy/{T1}"]
    line = last_line(out)
    assert f"stopped: {T2} (now on round 2" in line and line.endswith(f"not started: {T3}")


@pytest.mark.parametrize("qm", ["gemini-4-carbon-high", "gemini-4-neon-xhigh", "x.y_z"])
def test_queue_model_outside_allowed_list_falls_back_to_default(tmp_path, qm):
    e = make(tmp_path, qmodel=qm, ids=(T1,))
    rc, out, err = run_tty(e, ["--batch", T1])
    assert rc == 0, err
    assert e.models.read_text().split() == [T1, "gemini-4-neon-high"]


def test_allowed_queue_model_is_used_and_agy_model_wins(tmp_path):
    e = make(tmp_path, qmodel="gemini-4-hydrogen-low", ids=(T1,))
    rc, out, err = run_tty(e, ["--batch", T1])
    assert rc == 0, err
    assert e.models.read_text().split() == [T1, "gemini-4-hydrogen-low"]
    (tmp_path / "b").mkdir()
    e2 = make(tmp_path / "b", qmodel="gemini-4-hydrogen-low", ids=(T1,))
    rc, out, err = run_tty(e2, ["--batch", T1], env_extra={"AGY_MODEL": "gemini-4-neon-medium"})
    assert rc == 0, err
    assert e2.models.read_text().split() == [T1, "gemini-4-neon-medium"]
