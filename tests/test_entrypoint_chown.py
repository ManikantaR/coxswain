"""Tests for deploy/entrypoint.sh fast find-based chown behavior."""
from __future__ import annotations

import os
import shutil
import subprocess
import time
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
        "COXD_OWNERSHIP_READY_FILE": str(coxd_home / ".ownership-ready"),
        "COXD_CACHE_DIR": str(work_dir / ".cache"),
        "COXD_WORKER_TMPDIR": str(work_dir.parent / "wtmp"),
        "COXD_GIT_PERMS": str(stub_lib),
        # Hermetic: never inherit the host's real flag/marker paths from the ambient env.
        "COXD_OWNERSHIP_READY_FILE": str(coxd_home / ".ownership-ready"),
        "COXD_OWNER_MARKER": str(coxd_home / ".owner-repair-uidgid"),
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
        "COXD_OWNERSHIP_READY_FILE": str(coxd_home / ".ownership-ready"),
        "COXD_CACHE_DIR": str(work_dir / ".cache"),
        "COXD_WORKER_TMPDIR": str(work_dir.parent / "wtmp"),
        "COXD_GIT_PERMS": str(stub_lib),
    }
    r = subprocess.run(["sh", str(ENTRY_PATH), "true"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    st = root_file.stat()
    assert st.st_uid == worker_uid
    assert st.st_gid == worker_gid


def _force_mismatch(
    env: dict[str, str], bin_dir: Path, log_path: Path, slow_marker: str = ""
) -> None:
    """Make every entry look wrongly owned (worker group differs from the real one) and
    replace chown by a logging stub that changes nothing, so no second group or root is needed.
    A chown touching a path containing slow_marker sleeps (stands in for a big tree)."""
    env["COXD_WORKER_GROUP"] = str(os.getgid() + 1)
    slow = f'case "$*" in *{slow_marker}*) sleep 4;; esac\n' if slow_marker else ""
    stub = bin_dir / "chown"
    stub.write_text(f'#!/bin/sh\n{slow}printf "%s\\n" "$*" >> "{log_path}"\n')
    stub.chmod(0o755)


def _run_bg(env: dict[str, str], tmp_path: Path) -> subprocess.Popen:
    # Output goes to files, not pipes, so the background repair cannot hold our pipes open.
    return subprocess.Popen(
        ["sh", str(ENTRY_PATH), "true"], env=env,
        stdout=open(tmp_path / "out.log", "w"), stderr=open(tmp_path / "err.log", "w"),
    )


def _wait_for(path: Path, timeout: float = 60.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists():
            return True
        time.sleep(0.05)
    return False


def test_entrypoint_execs_before_slow_repair_finishes(tmp_path: Path) -> None:
    real_chown = shutil.which("chown")
    assert real_chown is not None
    env, log_path, work_dir, _, _ = _setup_env(tmp_path, real_chown)
    _force_mismatch(env, tmp_path / "bin", log_path, slow_marker="task-test-2")
    flag = tmp_path / "ready-flag"
    env["COXD_OWNERSHIP_READY_FILE"] = str(flag)
    flag.write_text("stale")
    p = _run_bg(env, tmp_path)
    try:
        # exec returns while the (4 s per chown) repair is still running; generous bound for load.
        assert p.wait(timeout=3.5) == 0
        assert not flag.exists()  # stale flag removed, repair not finished yet
    finally:
        assert _wait_for(flag)  # also lets the background job finish before teardown
    assert "ownership repair (full) fixed" in (tmp_path / "out.log").read_text()


def test_entrypoint_logs_count_and_sets_ready_flag(tmp_path: Path) -> None:
    real_chown = shutil.which("chown")
    assert real_chown is not None
    env, _, _, _, _ = _setup_env(tmp_path, real_chown)
    flag = tmp_path / "ready-flag"
    env["COXD_OWNERSHIP_READY_FILE"] = str(flag)
    r = subprocess.run(["sh", str(ENTRY_PATH), "true"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert flag.exists()
    assert "ownership repair (full) fixed 0 entries in" in r.stdout


def test_entrypoint_writes_ready_flag_even_when_repair_errors(tmp_path: Path) -> None:
    real_chown = shutil.which("chown")
    assert real_chown is not None
    env, log_path, _, _, _ = _setup_env(tmp_path, real_chown)
    _force_mismatch(env, tmp_path / "bin", log_path)
    # Only the background scan's chown fails (the synchronous root fixes must succeed).
    (tmp_path / "bin" / "chown").write_text(
        '#!/bin/sh\ncase "$*" in *task-test-2*) exit 1;; esac\nexit 0\n')
    flag = tmp_path / "ready-flag"
    env["COXD_OWNERSHIP_READY_FILE"] = str(flag)
    r = subprocess.run(["sh", str(ENTRY_PATH), "true"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert flag.exists()
    assert "WITH ERRORS" in r.stderr


def _prune_case(tmp_path: Path, marker_content: str | None):
    """Run the entrypoint with every entry mismatched; return (chown log, marker path, paths)."""
    real_chown = shutil.which("chown")
    assert real_chown is not None
    env, log_path, work_dir, _, coxd_home = _setup_env(tmp_path, real_chown)
    _force_mismatch(env, tmp_path / "bin", log_path)
    cur_id = f"{os.getuid()}:{env['COXD_WORKER_GROUP']}"
    marker = coxd_home / ".owner-repair-uidgid"
    if marker_content is not None:
        marker.write_text(marker_content.replace("CUR", cur_id) + "\n")
    nm = work_dir / "task-test-2" / "node_modules"
    src = work_dir / "task-test-2" / "src.txt"
    src.write_text("x\n")
    r = subprocess.run(["sh", str(ENTRY_PATH), "true"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return log_path.read_text(), marker, cur_id, src, nm


def test_entrypoint_prunes_dependency_trees_when_owner_unchanged(tmp_path: Path) -> None:
    log, marker, cur_id, src, nm = _prune_case(tmp_path, "CUR")
    assert str(src) in log                      # normal entries are fixed
    assert str(nm) in log                       # the pruned directory itself is fixed
    assert str(nm / "pkg.js") not in log        # its contents are not scanned
    assert marker.read_text().strip() == cur_id


def test_entrypoint_full_repair_when_marker_missing(tmp_path: Path) -> None:
    log, marker, cur_id, src, nm = _prune_case(tmp_path, None)
    assert str(src) in log
    assert str(nm / "pkg.js") in log            # no pruning on the first (full) repair
    assert marker.read_text().strip() == cur_id


def test_entrypoint_full_repair_when_worker_uidgid_changed(tmp_path: Path) -> None:
    log, marker, cur_id, src, nm = _prune_case(tmp_path, "1:1")
    assert str(nm / "pkg.js") in log
    assert marker.read_text().strip() == cur_id  # marker updated to the new owner


def test_entrypoint_keeps_old_marker_when_repair_errors(tmp_path: Path) -> None:
    real_chown = shutil.which("chown")
    assert real_chown is not None
    env, log_path, _, _, coxd_home = _setup_env(tmp_path, real_chown)
    _force_mismatch(env, tmp_path / "bin", log_path)
    (tmp_path / "bin" / "chown").write_text(
        '#!/bin/sh\ncase "$*" in *task-test-2*) exit 1;; esac\nexit 0\n')
    marker = coxd_home / ".owner-repair-uidgid"
    marker.write_text("1:1\n")
    r = subprocess.run(["sh", str(ENTRY_PATH), "true"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert marker.read_text().strip() == "1:1"  # not updated: next boot repeats the full repair
