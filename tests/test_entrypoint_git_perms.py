"""deploy/git-perms.sh: run harden_git_dir against a temp repo and assert modes/owners.

As non-root the root/worker identities collapse onto the current user (via the script's
COXD_GIT_* overrides), so modes, pinned contents and idempotence are checked. As real root
the same test additionally asserts the true root:worker ownership split.
"""
import os
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIB = ROOT / "deploy" / "git-perms.sh"
ENTRY = (ROOT / "deploy" / "entrypoint.sh").read_text()


def _sh(cmd, cwd, env=None):
    r = subprocess.run(["sh", "-c", cmd], cwd=cwd, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout


def test_harden_git_dir_modes_owners_and_pins(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _sh("git init -q . && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m x", repo)
    g = repo / ".git"
    # worker-planted attack paths + a missing hooks/ dir
    (g / "commondir").write_text("/tmp/evil")
    (g / "config.worktree").write_text("[core]\n\thooksPath=/tmp/evil\n")
    (g / "hooks").rename(tmp_path / "hooks.bak")
    (g / "modules" / "sub").mkdir(parents=True)
    (g / "modules" / "sub" / "config").write_text("[core]\n\thooksPath=/tmp/evil\n")
    os.chmod(g / "modules", 0o777)

    env = dict(os.environ)
    if os.geteuid() == 0:
        worker = "nobody"
        env.pop("COXD_GIT_ROOT_OWNER", None)
        env.pop("COXD_GIT_WORKER_GROUP", None)
        wgid = subprocess.run(["id", "-g", worker], capture_output=True, text=True).stdout.strip()
        uid_out = subprocess.run(["id", "-u", worker], capture_output=True, text=True).stdout
        worker_uid = int(uid_out)
        env["COXD_GIT_WORKER_GROUP"] = wgid
    else:
        worker = str(os.getuid())
        env["COXD_GIT_ROOT_OWNER"] = f"{os.getuid()}:{os.getgid()}"
        env["COXD_GIT_WORKER_GROUP"] = str(os.getgid())
        worker_uid = os.getuid()

    for _ in range(2):  # idempotent: re-applied on every container start
        _sh(f'. "{LIB}"; harden_git_dir "{g}" "{worker}"', repo, env)

        m = g.stat()
        assert stat.S_IMODE(m.st_mode) == 0o3775
        assert m.st_gid == int(env["COXD_GIT_WORKER_GROUP"])
        for name in ("config", "config.worktree", "commondir"):
            st = (g / name).stat()
            assert stat.S_IMODE(st.st_mode) == 0o644, name
            assert (g / name).is_file()
            if os.geteuid() == 0:
                assert st.st_uid == 0, name
        assert (g / "commondir").read_text() == "."
        assert (g / "config.worktree").read_text() == ""
        hooks = g / "hooks"
        assert hooks.is_dir()
        assert not stat.S_IMODE(hooks.stat().st_mode) & 0o022
        modules = g / "modules"
        assert modules.is_dir()
        for p in [modules, *modules.rglob("*")]:
            assert not stat.S_IMODE(p.stat().st_mode) & 0o022, p
        fh = (g / "FETCH_HEAD").stat()
        assert stat.S_IMODE(fh.st_mode) == 0o664
        assert fh.st_gid == int(env["COXD_GIT_WORKER_GROUP"])
        if os.geteuid() == 0:
            assert fh.st_uid == 0  # directory owner: both root and worker may open it
            assert hooks.stat().st_uid == 0
            assert modules.stat().st_uid == 0
            assert (g / "HEAD").stat().st_uid == worker_uid
        # subdirectories stay group-writable and setgid
        refs = stat.S_IMODE((g / "refs").stat().st_mode)
        assert refs & 0o2000 and refs & 0o020

    # the hardened repo still works for git
    assert _sh("git rev-parse HEAD", repo).strip()
    assert _sh("git status --short", repo) == ""


def test_entrypoint_uses_helper():
    assert "harden_git_dir" in ENTRY
    assert "coxd-git-perms.sh" in ENTRY


def _entrypoint_git_env() -> dict:
    """The GIT_CONFIG_* pins entrypoint.sh exports for root's git."""
    env = {}
    for line in ENTRY.splitlines():
        line = line.strip()
        if not line.startswith("export GIT_CONFIG_"):
            continue
        for pair in line[len("export "):].split():
            k, _, v = pair.partition("=")
            env[k] = v
    return env


def test_root_git_pins_beat_repo_config(tmp_path):
    pins = _entrypoint_git_env()
    assert int(pins["GIT_CONFIG_COUNT"]) == 5
    repo = tmp_path / "r"
    repo.mkdir()
    _sh("git init -q .", repo)
    # what a worker would plant if it could reach the repo config
    for k, v in (("core.hooksPath", "/tmp/evil"), ("core.fsmonitor", "/tmp/evil"),
                 ("fetch.recurseSubmodules", "true"), ("submodule.recurse", "true")):
        _sh(f"git config {k} {v}", repo)
    env = {**os.environ, **pins}
    want = {"core.hooksPath": "/dev/null", "core.fsmonitor": "false",
            "fetch.recurseSubmodules": "false", "submodule.recurse": "false",
            "protocol.ext.allow": "never"}
    for k, v in want.items():
        assert _sh(f"git config --get {k}", repo, env).strip() == v, k
