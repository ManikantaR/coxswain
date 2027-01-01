"""The publish question on a real terminal: keys pressed while agy worked are not the answer."""
import os
import pty
import select
import subprocess
import time

import pytest
from test_agy_next import SCRIPT, setup, sh

# agy "works" until the test has typed something.
WORK = ('echo b > b.txt\ntouch "$T_DIR/working"\n'
        'while [ ! -e "$T_DIR/typed" ]; do sleep 0.05; done\n')


def session(tmp_path, early, answers, agy_body=WORK):
    env, bare = setup(tmp_path, agy_body)
    env["T_DIR"] = str(tmp_path)
    master, slave = pty.openpty()
    p = subprocess.Popen([str(SCRIPT), "T1"], env=env, stdin=slave, stdout=slave, stderr=slave,
                         start_new_session=True)
    os.close(slave)
    out, seen, answers, end = "", 0, list(answers), time.monotonic() + 40
    try:
        while time.monotonic() < end:
            if (tmp_path / "working").exists() and not (tmp_path / "typed").exists():
                os.write(master, early.encode())
                time.sleep(0.2)
                (tmp_path / "typed").touch()
            if select.select([master], [], [], 0.05)[0]:
                try:
                    data = os.read(master, 4096)
                except OSError:
                    break
                if not data:
                    break
                out += data.decode(errors="replace")
            elif p.poll() is not None:
                break
            if answers and out.count("[y/N]") > seen:
                seen = out.count("[y/N]")
                time.sleep(0.3)
                os.write(master, answers.pop(0).encode())
        rc = p.wait(timeout=10)
    finally:
        if p.poll() is None:
            p.kill()
        os.close(master)
    return rc, out, "coxd-agy/T1" in sh("git", "branch", "--list", "coxd-agy/T1", cwd=bare)


@pytest.mark.parametrize("early", ["\n", "n\n", "abc", "\x1b[A", "\n\n\n"])
def test_keys_typed_during_the_run_do_not_answer(tmp_path, early):
    rc, out, published = session(tmp_path, early, ["y\n"])
    assert published and rc == 0, out


def test_an_early_yes_does_not_publish(tmp_path):
    rc, out, published = session(tmp_path, "y\n", ["n\n"])
    assert not published and rc == 1 and "not published" in out


def test_unclear_answer_is_asked_again(tmp_path):
    rc, out, published = session(tmp_path, "", ["\n", "what\n", "y\n"])
    assert published and rc == 0 and out.count("[y/N]") == 3


def test_unclear_answers_stop_in_the_end_without_publishing(tmp_path):
    rc, out, published = session(tmp_path, "", ["\n"] * 9)
    assert not published and rc == 1 and out.count("[y/N]") == 5


def test_no_shows_how_to_publish_later(tmp_path):
    rc, out, published = session(tmp_path, "", ["n\n"])
    wt = tmp_path / "repo/proj.agy/T1"
    assert not published and rc == 1 and out.count("[y/N]") == 1
    assert "push origin coxd-agy/T1" in out and str(wt) in out.replace("\r\n", "")


def test_terminal_left_nonblocking_or_without_echo_by_agy(tmp_path):
    body = WORK + ("python3 -c 'import fcntl,os; fcntl.fcntl(0, fcntl.F_SETFL, "
                   "fcntl.fcntl(0, fcntl.F_GETFL) | os.O_NONBLOCK)'\nstty raw -echo\n")
    rc, out, published = session(tmp_path, "", ["y\n"], body)
    assert published and rc == 0, out
