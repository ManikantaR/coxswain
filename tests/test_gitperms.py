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
    assert "worktrees" in argv[2]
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
