"""Unit tests for coxd/gitperms.py."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "coxd"))

import gitperms  # noqa: E402


def _make_git_dir(tmp_path: Path, name: str = "demo-repo") -> Path:
    repo = tmp_path / name
    (repo / ".git").mkdir(parents=True)
    return repo


def test_non_root_skips_runner(tmp_path: Path, monkeypatch) -> None:
    repo = _make_git_dir(tmp_path)
    calls: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(gitperms, "_is_root", lambda: False)
    monkeypatch.setenv("COXD_WORKER_USER", "workerx")

    ok = gitperms.harden(repo, runner=lambda argv, **kw: calls.append((argv, kw)))

    assert ok is False
    assert calls == []


def test_root_without_worker_user_skips(tmp_path: Path, monkeypatch) -> None:
    repo = _make_git_dir(tmp_path)
    calls: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(gitperms, "_is_root", lambda: True)
    monkeypatch.delenv("COXD_WORKER_USER", raising=False)

    ok = gitperms.harden(repo, runner=lambda argv, **kw: calls.append((argv, kw)))

    assert ok is False
    assert calls == []


def test_root_and_worker_invokes_runner(tmp_path: Path, monkeypatch) -> None:
    repo = _make_git_dir(tmp_path)
    calls: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(gitperms, "_is_root", lambda: True)
    monkeypatch.setenv("COXD_WORKER_USER", "workerx")
    # Force fallback to <repo root>/deploy/git-perms.sh when default path is absent.
    monkeypatch.setenv("COXD_GIT_PERMS", str(tmp_path / "missing-git-perms.sh"))

    ok = gitperms.harden(repo, runner=lambda argv, **kw: calls.append((argv, kw)))

    assert ok is True
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv[:2] == ["sh", "-c"]
    assert "harden_git_dir" in argv[2]
    assert str(gitperms._FALLBACK_LIB) in argv
    assert str(repo / ".git") in argv
    assert "workerx" in argv
    assert kwargs.get("check") is True
    assert kwargs.get("capture_output") is True


def test_repo_without_git_dir_skips(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    calls: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(gitperms, "_is_root", lambda: True)
    monkeypatch.setenv("COXD_WORKER_USER", "workerx")

    ok = gitperms.harden(repo, runner=lambda argv, **kw: calls.append((argv, kw)))

    assert ok is False
    assert calls == []


def test_missing_lib_skips(tmp_path: Path, monkeypatch) -> None:
    repo = _make_git_dir(tmp_path)
    calls: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(gitperms, "_is_root", lambda: True)
    monkeypatch.setenv("COXD_WORKER_USER", "workerx")
    monkeypatch.setenv("COXD_GIT_PERMS", str(tmp_path / "missing.sh"))
    monkeypatch.setattr(gitperms, "_FALLBACK_LIB", tmp_path / "also-missing.sh")

    ok = gitperms.harden(repo, runner=lambda argv, **kw: calls.append((argv, kw)))

    assert ok is False
    assert calls == []


def test_real_shell_harden(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    subprocess.run(
        ["sh", "-c", 'git init -q . && git -c user.name="Test User" '
         '-c user.email="test@example.test" commit -q --allow-empty -m init'],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    monkeypatch.setenv("COXD_GIT_PERMS", str(gitperms._FALLBACK_LIB))
    if os.geteuid() == 0:
        worker = "nobody"
        monkeypatch.delenv("COXD_GIT_ROOT_OWNER", raising=False)
        wgid = subprocess.run(
            ["id", "-g", worker], capture_output=True, text=True, check=True
        ).stdout.strip()
        monkeypatch.setenv("COXD_GIT_WORKER_GROUP", wgid)
    else:
        worker = str(os.getuid())
        monkeypatch.setenv("COXD_GIT_ROOT_OWNER", f"{os.getuid()}:{os.getgid()}")
        monkeypatch.setenv("COXD_GIT_WORKER_GROUP", str(os.getgid()))
    monkeypatch.setenv("COXD_WORKER_USER", worker)

    assert gitperms.harden(repo, _force=True) is True

    g = repo / ".git"
    wt_dir = g / "worktrees"
    assert wt_dir.is_dir()
    assert stat.S_IMODE(wt_dir.stat().st_mode) == 0o2775
    assert stat.S_IMODE((g / "FETCH_HEAD").stat().st_mode) == 0o664
    assert stat.S_IMODE((g / "config").stat().st_mode) == 0o644
    assert stat.S_IMODE((g / "commondir").stat().st_mode) == 0o644


# --- symlink safety: root must never follow a link the worker planted in .git -------------

def _env(monkeypatch) -> str:
    """Point the script at identities this process may use (real root:nobody when root)."""
    monkeypatch.setenv("COXD_GIT_PERMS", str(gitperms._FALLBACK_LIB))
    if os.geteuid() == 0:
        worker = "nobody"
        monkeypatch.delenv("COXD_GIT_ROOT_OWNER", raising=False)
        gid = subprocess.run(["id", "-g", worker], capture_output=True, text=True,
                             check=True).stdout.strip()
        monkeypatch.setenv("COXD_GIT_WORKER_GROUP", gid)
    else:
        worker = str(os.getuid())
        monkeypatch.setenv("COXD_GIT_ROOT_OWNER", f"{os.getuid()}:{os.getgid()}")
        monkeypatch.setenv("COXD_GIT_WORKER_GROUP", str(os.getgid()))
    monkeypatch.setenv("COXD_WORKER_USER", worker)
    return worker


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    subprocess.run(
        ["sh", "-c", 'git init -q . && git -c user.name="Test User" '
         '-c user.email="test@example.test" commit -q --allow-empty -m init'],
        cwd=repo, check=True, capture_output=True, text=True)
    return repo


def _snap(p: Path) -> tuple[int, int, int]:
    st = p.stat()
    return stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid


def test_symlinked_worktrees_is_replaced_not_followed(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    _env(monkeypatch)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("x")
    os.chmod(victim, 0o700)
    before = _snap(victim)
    wt = repo / ".git" / "worktrees"
    wt.symlink_to(victim)

    assert gitperms.harden(repo, _force=True) is True

    assert not wt.is_symlink() and wt.is_dir()
    assert stat.S_IMODE(wt.stat().st_mode) == 0o2775
    assert wt.stat().st_gid == int(os.environ["COXD_GIT_WORKER_GROUP"])
    assert _snap(victim) == before
    assert (victim / "keep.txt").read_text() == "x"  # target untouched, not emptied


def test_existing_worktrees_dir_keeps_contents(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    _env(monkeypatch)
    wt = repo / ".git" / "worktrees"
    (wt / "t1").mkdir(parents=True)
    (wt / "t1" / "HEAD").write_text("ref: refs/heads/x\n")

    assert gitperms.harden(repo, _force=True) is True

    assert (wt / "t1" / "HEAD").read_text() == "ref: refs/heads/x\n"
    assert stat.S_IMODE(wt.stat().st_mode) == 0o2775


def test_other_planted_symlinks_never_followed(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    _env(monkeypatch)
    g = repo / ".git"
    victim_dir = tmp_path / "vdir"
    victim_dir.mkdir()
    (victim_dir / "inner").write_text("x")
    victim_file = tmp_path / "vfile"
    victim_file.write_text("secret")
    os.chmod(victim_dir, 0o700)
    os.chmod(victim_dir / "inner", 0o600)
    os.chmod(victim_file, 0o600)
    snaps = {p: _snap(p) for p in (victim_dir, victim_dir / "inner", victim_file)}

    (g / "hooks").rename(tmp_path / "hooks.bak")
    (g / "hooks").symlink_to(victim_dir)          # hooks -> dir
    (g / "modules").symlink_to(victim_dir)        # modules -> dir
    (g / "FETCH_HEAD").symlink_to(victim_file)    # FETCH_HEAD -> file
    (g / "config.worktree").symlink_to(victim_file)
    (g / "commondir").symlink_to(victim_file)
    (g / "config").unlink()
    (g / "config").symlink_to(victim_file)
    (g / "refs" / "heads" / "planted").symlink_to(victim_file)  # deep link in a sweep
    (g / "objects" / "pack" / "planted-dir").symlink_to(victim_dir)

    assert gitperms.harden(repo, _force=True) is True

    for p, snap in snaps.items():
        assert _snap(p) == snap, p
    assert victim_file.read_text() == "secret"
    for name in ("hooks", "modules", "FETCH_HEAD", "config", "config.worktree", "commondir"):
        assert not (g / name).is_symlink(), name
    assert (g / "hooks").is_dir() and (g / "modules").is_dir()
    assert (g / "FETCH_HEAD").is_file() and (g / "config").is_file()
    assert (g / "commondir").read_text() == "."
    assert (g / "worktrees").is_dir()


def test_symlinked_gitdir_is_refused(tmp_path: Path, monkeypatch) -> None:
    _env(monkeypatch)
    real = tmp_path / "real-git"
    real.mkdir()
    os.chmod(real, 0o700)
    before = _snap(real)
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    (repo / ".git").symlink_to(real)
    calls: list = []

    assert gitperms.harden(repo, runner=lambda *a, **k: calls.append(a), _force=True) is False
    assert calls == [] and _snap(real) == before
    # the script itself refuses too (entrypoint path), without touching the target
    r = subprocess.run(
        ["sh", "-c", '. "$1"; harden_git_dir "$2" "$3"', "sh", str(gitperms._FALLBACK_LIB),
         str(repo / ".git"), os.environ["COXD_WORKER_USER"]],
        capture_output=True, text=True)
    assert r.returncode != 0 and "not a real directory" in r.stderr
    assert _snap(real) == before


def test_failure_carries_script_stderr(tmp_path: Path, monkeypatch) -> None:
    repo = _make_git_dir(tmp_path)
    monkeypatch.setattr(gitperms, "_is_root", lambda: True)
    monkeypatch.setenv("COXD_WORKER_USER", "workerx")
    monkeypatch.setenv("COXD_GIT_PERMS", str(gitperms._FALLBACK_LIB))

    def boom(argv, **kw):
        raise subprocess.CalledProcessError(
            3, argv, output="", stderr="chown: Operation not permitted\n")

    try:
        gitperms.harden(repo, runner=boom)
    except gitperms.GitPermsError as e:
        assert "Operation not permitted" in str(e) and "exit 3" in str(e)
    else:
        raise AssertionError("expected GitPermsError")


def test_vanished_path_is_tolerated_other_errors_are_not() -> None:
    def run(cmd: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["sh", "-c", f'. "{gitperms._FALLBACK_LIB}"; {cmd}'], capture_output=True, text=True)

    ok = run("_gp_tolerant sh -c "
             "'echo \"chown: cannot access x: No such file or directory\" >&2; exit 1'")
    assert ok.returncode == 0, ok.stderr
    bad = run("_gp_tolerant sh -c 'echo \"chown: x: Operation not permitted\" >&2; "
              "echo \"y: No such file or directory\" >&2; exit 1'")
    assert bad.returncode != 0 and "Operation not permitted" in bad.stderr


# --- pinned paths are never group/other-writable at any point ------------------------------

_TRACE = r'''
. "$LIB"
_check() {
    bad=$(find "$G/config" "$G/hooks" "$G/modules" "$G/commondir" "$G/config.worktree" \
        ! -type l -perm /022 2>&1 | grep -v "No such file" | head -n1)
    printf '%s\t%s\n' "$1" "${bad:-ok}" >> "$LOG"
}
chmod()  { command chmod "$@";  _check "chmod $*"; }
chown()  { command chown "$@";  _check "chown $*"; }
chgrp()  { command chgrp "$@";  _check "chgrp $*"; }
mv()     { command mv "$@";     _check "mv $*"; }
_gp_chmod_sweep() { _gp_chmod_sweep_real "$@"; _rc=$?; _check "sweep $1"; return $_rc; }
harden_git_dir "$G" "$W"
'''


def test_pinned_paths_never_group_writable_and_pinned_first(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    worker = _env(monkeypatch)
    g = repo / ".git"
    (g / "modules" / "sub" / "hooks").mkdir(parents=True)
    (g / "modules" / "sub" / "config").write_text("[core]\n")
    (g / "hooks" / "pre-commit").write_text("#!/bin/sh\n")
    os.chmod(g / "hooks" / "pre-commit", 0o755)
    # baseline: the pins start out not group/other-writable (umask here may be 002); the
    # test then asserts harden_git_dir never widens them, at any intermediate step
    subprocess.run(["chmod", "-R", "go-w", str(g / "config"), str(g / "hooks"),
                    str(g / "modules")], check=True)
    # shadow the real sweep so the wrapper (defined after sourcing) can call it
    lib = tmp_path / "git-perms-traced.sh"
    lib.write_text(gitperms._FALLBACK_LIB.read_text().replace(
        "_gp_chmod_sweep() {", "_gp_chmod_sweep_real() {", 1))
    log = tmp_path / "calls.log"
    env = dict(os.environ, LIB=str(lib), G=str(g), LOG=str(log), W=worker)
    r = subprocess.run(["sh", "-c", _TRACE], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr

    rows = [ln.split("\t") for ln in log.read_text().splitlines()]
    assert rows, "no calls recorded"
    assert all(state == "ok" for _, state in rows), [x for x in rows if x[1] != "ok"]
    calls = [c for c, _ in rows]
    first_share = next(i for i, c in enumerate(calls) if c == "sweep share")
    nowrite = [i for i, c in enumerate(calls) if c == "sweep nowrite"]
    assert len(nowrite) == 2 and max(nowrite) < first_share  # hooks, modules before sharing
    pin_ops = [i for i, c in enumerate(calls) if "commondir." in c or "config." in c]
    assert pin_ops and max(pin_ops) < first_share  # pins re-created before the share sweep
    for name in ("config", "config.worktree", "commondir"):
        assert stat.S_IMODE((g / name).stat().st_mode) == 0o644
    assert stat.S_IMODE((g / "modules" / "sub" / "config").stat().st_mode) & 0o022 == 0
    assert "[core]" in (g / "config").read_text()  # content kept


def test_config_is_replaced_by_a_fresh_inode(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    _env(monkeypatch)
    cfg = repo / ".git" / "config"
    fd = os.open(cfg, os.O_WRONLY)  # a "worker" fd opened before hardening
    try:
        before, text = cfg.stat().st_ino, cfg.read_text()
        assert gitperms.harden(repo, _force=True) is True
        assert cfg.stat().st_ino != before and cfg.read_text() == text
        os.write(fd, b"[core]\n\thooksPath=/nope\n")  # stale fd writes to the orphaned inode
        assert "hooksPath=/nope" not in cfg.read_text()
    finally:
        os.close(fd)


def test_deep_nesting_does_not_fail_harden(tmp_path: Path, monkeypatch) -> None:
    repo = _init_repo(tmp_path)
    _env(monkeypatch)
    g = repo / ".git"
    cwd = os.getcwd()
    try:
        os.chdir(g / "refs" / "heads")
        for _ in range(400):  # far beyond the walk's depth cap and any recursion limit
            os.mkdir("d")
            os.chdir("d")
    finally:
        os.chdir(cwd)

    assert gitperms.harden(repo, _force=True) is True

    assert stat.S_IMODE((g / "refs" / "heads").stat().st_mode) & 0o2070 == 0o2070
    assert stat.S_IMODE((g / "config").stat().st_mode) == 0o644


def _init_named(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir()
    subprocess.run(
        ["sh", "-c", 'git init -q -b main . && git -c user.name="Test User" '
         '-c user.email="test@example.test" commit -q --allow-empty -m init'],
        cwd=repo, check=True, capture_output=True, text=True)
    return repo


def test_repo_cloned_after_startup_is_hardened_before_worktree_create(
        tmp_path: Path, monkeypatch) -> None:
    """A repo that appears after the start-up pass has no hardened `.git/worktrees`;
    worktree.create must harden it first, with hooks kept root-owned."""
    import worktree  # noqa: E402

    _env(monkeypatch)
    monkeypatch.setattr(gitperms, "_is_root", lambda: True)  # real script, test identities
    monkeypatch.setenv("COXD_WORKTREES", str(tmp_path / "work"))
    monkeypatch.setattr(worktree, "_fetch", lambda repo_path: None)
    monkeypatch.setattr(worktree, "_default_base", lambda repo_path: "main")
    monkeypatch.setattr(worktree.sandbox, "own", lambda *a, **k: None)

    alpha = _init_named(tmp_path, "repo-alpha-test")
    assert gitperms.harden(alpha) is True  # the start-up pass saw only alpha

    beta = _init_named(tmp_path, "repo-beta-test")  # "cloned after startup"
    g = beta / ".git"
    assert not (g / "worktrees").exists()

    wt = worktree.create(beta, "student-test-1")

    wt_dir = g / "worktrees"
    assert wt.is_dir() and (wt / ".git").is_file()
    assert wt_dir.is_dir() and not wt_dir.is_symlink()
    assert stat.S_IMODE(wt_dir.stat().st_mode) == 0o2775
    assert wt_dir.stat().st_gid == os.getgid() or os.geteuid() == 0
    for pinned in ("hooks", "config"):
        st = (g / pinned).stat()
        assert st.st_uid == (os.getuid() if os.geteuid() else 0)
        assert not stat.S_IMODE(st.st_mode) & 0o022
