"""Tests for deploy/entrypoint.sh fast find-based chown behavior."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ENTRY_PATH = ROOT / "deploy" / "entrypoint.sh"
ENTRY = ENTRY_PATH.read_text()


def _make_stub_chown(bin_dir: Path, log_path: Path, real_chown: str) -> None:
    stub = bin_dir / "chown"
    stub.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> "{log_path}"\n'
        f'exec "{real_chown}" "$@"\n'
    )
    stub.chmod(0o755)


def _setup_env(tmp_path: Path, real_chown: str) -> tuple[dict[str, str], Path, Path, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "chown.log"
    _make_stub_chown(bin_dir, log_path, real_chown)

    stub_lib = tmp_path / "git-perms.sh"
    stub_lib.write_text("harden_git_dir() { :; }\n")

    work_dir = tmp_path / "work"
    claude_dir = tmp_path / "claude"
    coxd_home = tmp_path / "coxd-home"
    (coxd_home / "worktrees" / "task-test-1").mkdir(parents=True)
    (work_dir / "task-test-2" / "node_modules").mkdir(parents=True)
    (work_dir / "task-test-2" / "node_modules" / "pkg.js").write_text("x\n")
    claude_dir.mkdir(parents=True)
    (claude_dir / ".credentials.json").write_text("{}\n")

    uid = os.getuid()
    gid = os.getgid()
    for p in (work_dir, claude_dir, coxd_home):
        os.chown(p, uid, gid)
        for root_dir, dirs, files in os.walk(p):
            for name in (*dirs, *files):
                os.chown(Path(root_dir) / name, uid, gid)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "COXD_WORKER_USER": str(uid),
        "COXD_WORKER_GROUP": str(gid),
        "COXD_WORK_DIR": str(work_dir),
        "COXD_CLAUDE_DIR": str(claude_dir),
        "COXD_HOME": str(coxd_home),
        "COXD_CACHE_DIR": str(work_dir / ".cache"),
        "COXD_WORKER_TMPDIR": str(work_dir.parent / "wtmp"),
        "COXD_GIT_PERMS": str(stub_lib),
    }
    return env, log_path, work_dir, claude_dir, coxd_home


def test_entrypoint_uses_safe_find_instead_of_recursive_chown() -> None:
    assert 'chown -R "$u:$u" /work' not in ENTRY
    assert 'chown -R "$u:$u" "$h/worktrees"' not in ENTRY
    assert "! -user" in ENTRY
    assert "! -group" in ENTRY
    assert "chown -h" in ENTRY
    assert "find -L" not in ENTRY
    assert " -L " not in ENTRY
    assert "chmod 2770" in ENTRY
    assert "chmod 700" in ENTRY


def test_entrypoint_skips_already_owned_files_on_rerun(tmp_path: Path) -> None:
    real_chown = shutil.which("chown")
    assert real_chown is not None
    env, log_path, work_dir, claude_dir, _ = _setup_env(tmp_path, real_chown)

    other_gids = [g for g in os.getgroups() if g != os.getgid()]
    wrong_file = work_dir / "task-test-2" / "wrong-group.txt"
    wrong_file.write_text("fixme\n")
    if other_gids:
        os.chown(wrong_file, os.getuid(), other_gids[0])
    else:
        os.chown(wrong_file, os.getuid(), os.getgid())

    r1 = subprocess.run(["sh", str(ENTRY_PATH), "true"], env=env, capture_output=True, text=True)
    assert r1.returncode == 0, r1.stderr

    if other_gids:
        first_log = log_path.read_text()
        assert str(wrong_file) in first_log
        assert "-h" in first_log
        assert "pkg.js" not in first_log
        assert ".credentials.json" not in first_log

    # Second run: everything is already owned by worker uid:gid, so no chown runs.
    log_path.write_text("")
    r2 = subprocess.run(["sh", str(ENTRY_PATH), "true"], env=env, capture_output=True, text=True)
    assert r2.returncode == 0, r2.stderr
    assert log_path.read_text() == ""


@pytest.mark.skipif(os.geteuid() != 0, reason="requires root to test real ownership repair")
def test_entrypoint_repairs_root_owned_file_as_root(tmp_path: Path) -> None:
    stub_lib = tmp_path / "git-perms.sh"
    stub_lib.write_text("harden_git_dir() { :; }\n")
    work_dir = tmp_path / "work"
    claude_dir = tmp_path / "claude"
    coxd_home = tmp_path / "coxd-home"
    work_dir.mkdir()
    root_file = work_dir / "owned-by-root.txt"
    root_file.write_text("data\n")
    os.chown(root_file, 0, 0)

    worker_uid = int(subprocess.check_output(["id", "-u", "nobody"], text=True).strip())
    worker_gid = int(subprocess.check_output(["id", "-g", "nobody"], text=True).strip())

    env = {
        **os.environ,
        "COXD_WORKER_USER": "nobody",
        "COXD_WORKER_GROUP": str(worker_gid),
        "COXD_WORK_DIR": str(work_dir),
        "COXD_CLAUDE_DIR": str(claude_dir),
        "COXD_HOME": str(coxd_home),
        "COXD_CACHE_DIR": str(work_dir / ".cache"),
        "COXD_WORKER_TMPDIR": str(work_dir.parent / "wtmp"),
        "COXD_GIT_PERMS": str(stub_lib),
    }
    r = subprocess.run(["sh", str(ENTRY_PATH), "true"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    st = root_file.stat()
    assert st.st_uid == worker_uid
    assert st.st_gid == worker_gid
