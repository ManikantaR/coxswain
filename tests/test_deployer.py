import importlib.util
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

_p = Path(__file__).resolve().parent.parent / "deploy" / "deployer" / "server.py"
_spec = importlib.util.spec_from_file_location("deployer_server", _p)
srv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(srv)

TOKEN = "tok-invented-123"


def _git(cwd, *a):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t",
                           "-c", "user.email=t@example.invalid", *a],
                          capture_output=True, text=True, check=True).stdout.strip()


def head(work):
    return _git(work, "rev-parse", "HEAD")


@pytest.fixture
def svc(tmp_path):
    work = tmp_path / "widgets"
    work.mkdir()
    _git(work, "init", "-q")
    _git(work, "commit", "-q", "--allow-empty", "-m", "init")
    allow = {"widgets": {"cmd": [sys.executable, "-c",
             "import os;print('deployed in', os.getcwd())"], "cwd": str(work)}}
    d = srv.Deployer(allow, TOKEN, str(tmp_path / "logs"))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.make_handler(d))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}", work
    httpd.shutdown()


def call(url, method="GET", token=TOKEN, body=None):
    req = urllib.request.Request(url, method=method, data=body)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def wait_done(base, jid):
    for _ in range(200):
        _, b = call(f"{base}/deploys/{jid}/status")
        st = json.loads(b)
        if st["status"] != "running":
            return st
        time.sleep(0.05)
    raise AssertionError("timeout")


SHA = "0123456789abcdef0123456789abcdef01234567"


def test_unknown_repo_404(svc):
    assert call(svc[0] + "/deploy/nope/" + SHA, "POST")[0] == 404


def test_bad_token_401(svc):
    assert call(svc[0] + "/deploy/widgets/" + SHA, "POST", token="wrong")[0] == 401
    assert call(svc[0] + "/deploy/widgets/" + SHA, "POST", token=None)[0] == 401


def test_allowlisted_runs_and_streams(svc):
    base, work = svc
    code, b = call(base + "/deploy/widgets/" + head(work), "POST")
    assert code == 202
    jid = json.loads(b)["id"]
    st = wait_done(base, jid)
    assert st["status"] == "succeeded" and st["exit_code"] == 0
    code, log = call(f"{base}/deploys/{jid}/log")
    assert code == 200 and str(work).encode() in log


def test_body_cannot_change_command_or_cwd(svc, tmp_path):
    base, work = svc
    evil = json.dumps({"cmd": ["touch", str(tmp_path / "pwned")], "cwd": "/tmp"}).encode()
    code, b = call(base + "/deploy/widgets/" + SHA, "POST", body=evil)
    assert code == 202
    jid = json.loads(b)["id"]
    wait_done(base, jid)
    assert not (tmp_path / "pwned").exists()
    assert str(work).encode() in call(f"{base}/deploys/{jid}/log")[1]


def test_matching_head_succeeds_and_gets_expected_sha(tmp_path):
    work = tmp_path / "app"
    work.mkdir()
    _git(work, "init", "-q")
    _git(work, "commit", "-q", "--allow-empty", "-m", "a")
    out = tmp_path / "seen"
    d = srv.Deployer({"app": {"cmd": [sys.executable, "-c",
                      f"import os;open({str(out)!r},'w').write(os.environ['EXPECTED_SHA'])"],
                      "cwd": str(work)}}, TOKEN, str(tmp_path / "logs"))
    sha = head(work)
    j = d.start("app", sha)
    for _ in range(200):
        if j["status"] != "running":
            break
        time.sleep(0.02)
    assert j["status"] == "succeeded" and j["reason"] is None
    assert out.read_text() == sha


def test_head_at_other_commit_is_stale_source(svc):
    base, work = svc
    old = head(work)
    _git(work, "commit", "-q", "--allow-empty", "-m", "newer")
    # command does nothing, HEAD != requested (older) sha
    code, b = call(base + "/deploy/widgets/" + old, "POST")
    assert code == 202
    st = wait_done(base, json.loads(b)["id"])
    assert st["status"] == "failed" and st["reason"] == "stale-source"
    assert st["exit_code"] != 0


def test_not_a_git_repo_is_stale_source(tmp_path):
    d = srv.Deployer({"w": {"cmd": ["true"], "cwd": str(tmp_path)}}, TOKEN, str(tmp_path / "l"))
    j = d.start("w", SHA)
    for _ in range(200):
        if j["status"] != "running":
            break
        time.sleep(0.02)
    assert j["status"] == "failed" and j["reason"] == "head-unreadable"


def test_head_argv_scopes_safe_directory_to_cwd(tmp_path, monkeypatch):
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, SHA + "\n", "")

    monkeypatch.setattr(srv.subprocess, "run", fake_run)
    assert srv.Deployer._head(str(tmp_path)) == (SHA, "")
    assert seen == [["git", "-c", f"safe.directory={tmp_path}", "-C", str(tmp_path),
                     "rev-parse", "HEAD"]]
    assert "*" not in " ".join(seen[0])


def test_git_dubious_ownership_is_head_unreadable_not_stale(tmp_path, monkeypatch):
    def fake_run(argv, **kw):
        return subprocess.CompletedProcess(argv, 128, "", "fatal: detected dubious ownership")

    monkeypatch.setattr(srv.subprocess, "run", fake_run)
    head, err = srv.Deployer._head(str(tmp_path))
    assert head is None and "dubious" in err


def test_bad_sha_400_and_body_ignored(svc, tmp_path):
    base, _ = svc
    evil = json.dumps({"sha": SHA, "cmd": ["touch", str(tmp_path / "pwned")]}).encode()
    for bad in ("abc", "g" * 40, SHA.upper(), SHA + "0", "..%2f..%2fetc"):
        assert call(f"{base}/deploy/widgets/{bad}", "POST", body=evil)[0] == 400
    assert call(base + "/deploy/widgets", "POST", body=evil)[0] == 404  # sha is required
    assert not (tmp_path / "pwned").exists()


def test_timeout_param_clamped_to_cap(tmp_path):
    d = srv.Deployer({"w": {"cmd": ["true"], "cwd": str(tmp_path)}}, TOKEN, str(tmp_path / "l"),
                     job_timeout_s=100)
    assert d.start("w", SHA, 5)["timeout_s"] == 5
    for _ in range(100):
        if not any(j["status"] == "running" for j in d.jobs.values()):
            break
        time.sleep(0.02)
    assert d.start("w", SHA, 9999)["timeout_s"] == 100


def test_empty_token_refused():
    with pytest.raises(ValueError):
        srv.Deployer({}, "")


def _write(tmp_path, cwd):
    f = tmp_path / "allow.json"
    f.write_text(json.dumps({"app": {"cmd": ["true"], "cwd": cwd}}))
    return str(f)


def test_cwd_must_be_inside_root(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    assert srv.load_allowlist(_write(tmp_path, str(root / "app")), str(root))
    for bad in (str(tmp_path / "other"), str(root), str(root / ".." / "x")):
        with pytest.raises(ValueError):
            srv.load_allowlist(_write(tmp_path, bad), str(root))


def test_missing_or_dir_allowlist_rejected(tmp_path):
    with pytest.raises(ValueError):
        srv.load_allowlist(str(tmp_path / "nope.json"), str(tmp_path))
    with pytest.raises(ValueError):
        srv.load_allowlist(str(tmp_path), str(tmp_path))


def test_job_history_capped_and_logs_deleted(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "MAX_JOBS", 3)
    d = srv.Deployer({"w": {"cmd": [sys.executable, "-c", "pass"], "cwd": str(tmp_path)}},
                     TOKEN, str(tmp_path / "logs"))
    for _ in range(6):
        j = d.start("w", SHA)
        for _ in range(200):
            if j["status"] != "running":
                break
            time.sleep(0.02)
    assert len(d.jobs) <= 3
    assert len(list((tmp_path / "logs").glob("*.log"))) <= 3


def _init_work(tmp_path, name="widgets"):
    work = tmp_path / name
    work.mkdir()
    _git(work, "init", "-q")
    _git(work, "commit", "-q", "--allow-empty", "-m", "init")
    return work


def _run_with_entry(tmp_path, entry, timeout_s=None, job_timeout_s=srv.DEFAULT_JOB_TIMEOUT_S):
    d = srv.Deployer({"widgets": entry}, TOKEN, str(tmp_path / "logs"),
                     job_timeout_s=job_timeout_s)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.make_handler(d))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{httpd.server_port}"
        q = f"?timeout_s={timeout_s}" if timeout_s is not None else ""
        code, b = call(f"{base}/deploy/widgets/{head(Path(entry['cwd']))}{q}", "POST")
        assert code == 202
        jid = json.loads(b)["id"]
        st = wait_done(base, jid)
        _, log = call(f"{base}/deploys/{jid}/log")
        return st, log
    finally:
        httpd.shutdown()


def _append_cmd(path, text):
    line = text + "\n"
    return [sys.executable, "-c", f"open({str(path)!r}, 'a').write({line!r})"]


def test_prestep_order(tmp_path):
    work = _init_work(tmp_path)
    marker = tmp_path / "order.txt"
    entry = {
        "cmd": _append_cmd(marker, "deploy"),
        "cwd": str(work),
        "backup": {"cmd": _append_cmd(marker, "backup"), "dir": str(tmp_path / "backups")},
        "rollback": {"cmd": _append_cmd(marker, "rollback")},
    }
    st, log = _run_with_entry(tmp_path, entry)
    assert st["status"] == "succeeded" and st["exit_code"] == 0 and st["reason"] is None
    assert marker.read_text().splitlines() == ["backup", "rollback", "deploy"]
    i_b = log.index(b"deployer: step backup")
    i_r = log.index(b"deployer: step rollback")
    i_d = log.index(b"deployer: step deploy")
    assert i_b < i_r < i_d


def test_backup_dir_dated(tmp_path):
    work = _init_work(tmp_path)
    broot = tmp_path / "backups"
    entry = {
        "cmd": [sys.executable, "-c", "pass"],
        "cwd": str(work),
        "backup": {
            "cmd": [
                sys.executable, "-c",
                "import os, pathlib; "
                "(pathlib.Path(os.environ['BACKUP_DIR']) / 'db.dump')"
                ".write_text(os.environ['EXPECTED_SHA'])",
            ],
            "dir": str(broot),
        },
    }
    st, _ = _run_with_entry(tmp_path, entry)
    assert st["status"] == "succeeded"
    dated = broot / time.strftime("%Y-%m-%d")
    assert dated.is_dir()
    assert (dated / "db.dump").read_text() == head(work)


def test_backup_failure_blocks_deploy(tmp_path):
    work = _init_work(tmp_path)
    marker = tmp_path / "order.txt"
    entry = {
        "cmd": _append_cmd(marker, "deploy"),
        "cwd": str(work),
        "backup": {
            "cmd": [sys.executable, "-c", "import sys; print('dump failed'); sys.exit(3)"],
            "dir": str(tmp_path / "backups"),
        },
        "rollback": {"cmd": _append_cmd(marker, "rollback")},
    }
    st, log = _run_with_entry(tmp_path, entry)
    assert st["status"] == "failed"
    assert st["reason"] == "backup-failed"
    assert st["exit_code"] == 3
    assert not marker.exists()
    assert b"deployer: step backup" in log and b"dump failed" in log


def test_rollback_failure_blocks_deploy(tmp_path):
    work = _init_work(tmp_path)
    marker = tmp_path / "order.txt"
    entry = {
        "cmd": _append_cmd(marker, "deploy"),
        "cwd": str(work),
        "backup": {"cmd": _append_cmd(marker, "backup"), "dir": str(tmp_path / "backups")},
        "rollback": {"cmd": [sys.executable, "-c", "import sys; print('no img'); sys.exit(2)"]},
    }
    st, log = _run_with_entry(tmp_path, entry)
    assert st["status"] == "failed"
    assert st["reason"] == "rollback-tag-failed"
    assert st["exit_code"] == 2
    assert marker.read_text().splitlines() == ["backup"]
    assert b"deployer: step rollback" in log and b"no img" in log


def test_no_backup_config_unchanged(tmp_path):
    work = _init_work(tmp_path)
    marker = tmp_path / "order.txt"
    entry = {"cmd": _append_cmd(marker, "deploy"), "cwd": str(work)}
    st, _ = _run_with_entry(tmp_path, entry)
    assert st["status"] == "succeeded" and st["exit_code"] == 0 and st["reason"] is None
    assert marker.read_text().splitlines() == ["deploy"]


def test_prestep_oserror_and_shared_timeout(tmp_path):
    work = _init_work(tmp_path)
    marker = tmp_path / "order.txt"
    entry_missing = {
        "cmd": _append_cmd(marker, "deploy"),
        "cwd": str(work),
        "backup": {"cmd": ["/nonexistent-bin-xyz"], "dir": str(tmp_path / "backups")},
    }
    st, log = _run_with_entry(tmp_path, entry_missing)
    assert st["status"] == "failed" and st["reason"] == "backup-failed" and st["exit_code"] != 0
    assert not marker.exists() and b"failed to start" in log

    entry_timeout = {
        "cmd": _append_cmd(marker, "deploy"),
        "cwd": str(work),
        "backup": {"cmd": [sys.executable, "-c", "import time; time.sleep(0.3)"],
                   "dir": str(tmp_path / "backups")},
        "rollback": {"cmd": [sys.executable, "-c", "import time; time.sleep(5)"]},
    }
    st2, log2 = _run_with_entry(tmp_path, entry_timeout, timeout_s=2)
    assert st2["status"] == "failed" and st2["reason"] == "rollback-tag-failed"
    assert st2["exit_code"] == 124
    assert not marker.exists() and b"timed out" in log2


def test_load_allowlist_rejects_bad_backup(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    cwd = str(root / "app")
    bdir = str(root / "backups")

    def write_cfg(extra):
        f = tmp_path / "allow.json"
        f.write_text(json.dumps({"app": {"cmd": ["true"], "cwd": cwd, **extra}}))
        return str(f)

    parsed = srv.load_allowlist(
        write_cfg({"backup": {"cmd": ["pg_dump"], "dir": bdir},
                   "rollback": {"cmd": ["docker", "tag", "a:latest", "a:rollback"]}}),
        str(root),
    )
    assert parsed["app"]["backup"] == {"cmd": ["pg_dump"], "dir": bdir}
    assert parsed["app"]["rollback"] == {"cmd": ["docker", "tag", "a:latest", "a:rollback"]}

    bad_configs = [
        {"backup": "not-an-object"},
        {"backup": {"cmd": "pg_dump", "dir": bdir}},
        {"backup": {"cmd": [], "dir": bdir}},
        {"backup": {"cmd": [123], "dir": bdir}},
        {"backup": {"cmd": ["pg_dump"], "dir": "relative/dir"}},
        {"backup": {"cmd": ["pg_dump"], "dir": str(tmp_path / "outside")}},
        {"backup": {"cmd": ["pg_dump"]}},
        {"rollback": "not-an-object"},
        {"rollback": {"cmd": "docker tag a b"}},
        {"rollback": {"cmd": []}},
        {"rollback_run": "not-an-object"},
        {"rollback_run": {"cmd": "docker compose up -d"}},
        {"rollback_run": {"cmd": []}},
        {"rollback_run": {}},
        # rollback_run without the tag step that creates `:rollback`
        {"rollback_run": {"cmd": ["docker", "compose", "up", "-d"]}},
    ]
    for bad in bad_configs:
        with pytest.raises(ValueError):
            srv.load_allowlist(write_cfg(bad), str(root))

    broot = tmp_path / "alt-backups"
    broot.mkdir()
    ok = srv.load_allowlist(
        write_cfg({"backup": {"cmd": ["pg_dump"], "dir": str(broot / "app")}}),
        str(root),
        backup_root=str(broot),
    )
    assert ok["app"]["backup"]["dir"] == str(broot / "app")


def _rollback_server(tmp_path, entry):
    d = srv.Deployer({"widgets": entry}, TOKEN, str(tmp_path / "logs"))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.make_handler(d))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_port}"


def test_rollback_runs_only_rollback_run(tmp_path):
    work = _init_work(tmp_path)
    marker = tmp_path / "rb.txt"
    entry = {"cmd": _append_cmd(marker, "deploy"), "cwd": str(work),
             "backup": {"cmd": _append_cmd(marker, "backup"), "dir": str(tmp_path / "bk")},
             "rollback": {"cmd": _append_cmd(marker, "tag")},
             "rollback_run": {"cmd": _append_cmd(marker, "rollback-run")}}
    httpd, base = _rollback_server(tmp_path, entry)
    try:
        code, b = call(f"{base}/rollback/widgets", "POST", body=b'{"cmd": ["touch", "/x"]}')
        assert code == 202
        st = wait_done(base, json.loads(b)["id"])
    finally:
        httpd.shutdown()
    # No sha/HEAD check (HEAD is never compared), no backup/tag/deploy steps.
    assert st["status"] == "succeeded" and st["exit_code"] == 0 and st["reason"] is None
    assert marker.read_text().splitlines() == ["rollback-run"]


def test_rollback_failure_reported(tmp_path):
    work = _init_work(tmp_path)
    entry = {"cmd": ["true"], "cwd": str(work), "rollback": {"cmd": ["true"]},
             "rollback_run": {"cmd": [sys.executable, "-c", "import sys; sys.exit(4)"]}}
    httpd, base = _rollback_server(tmp_path, entry)
    try:
        code, b = call(f"{base}/rollback/widgets", "POST")
        st = wait_done(base, json.loads(b)["id"])
    finally:
        httpd.shutdown()
    assert code == 202 and st["status"] == "failed" and st["exit_code"] == 4
    assert st["reason"] == "rollback-run-failed"


def test_rollback_404_401_409(tmp_path):
    work = _init_work(tmp_path)
    plain = {"cmd": ["true"], "cwd": str(work)}
    httpd, base = _rollback_server(tmp_path, plain)
    try:
        assert call(f"{base}/rollback/widgets", "POST")[0] == 404  # no rollback_run
        assert call(f"{base}/rollback/nope", "POST")[0] == 404
        assert call(f"{base}/rollback/widgets", "POST", token=None)[0] == 401
        assert call(f"{base}/rollback/widgets", "POST", token="wrong")[0] == 401
        assert call(f"{base}/rollback/widgets", "GET")[0] == 404
    finally:
        httpd.shutdown()
    slow = {"cmd": [sys.executable, "-c", "import time; time.sleep(5)"], "cwd": str(work),
            "rollback": {"cmd": ["true"]}, "rollback_run": {"cmd": ["true"]}}
    httpd, base = _rollback_server(tmp_path, slow)
    try:
        code, b = call(f"{base}/deploy/widgets/{head(work)}", "POST")
        assert code == 202
        assert call(f"{base}/rollback/widgets", "POST")[0] == 409  # deploy still running
    finally:
        httpd.shutdown()


def test_load_allowlist_rollback_run_requires_tag_step(tmp_path):
    root = tmp_path / "src"
    root.mkdir()

    def load(extra):
        f = tmp_path / "allow.json"
        f.write_text(json.dumps({"app": {"cmd": ["true"], "cwd": str(root / "app"), **extra}}))
        return srv.load_allowlist(str(f), str(root))

    run = {"cmd": ["docker", "compose", "up", "-d"]}
    with pytest.raises(ValueError, match="rollback_run requires the rollback tag step"):
        load({"rollback_run": run})
    ok = load({"rollback": {"cmd": ["docker", "tag", "a:latest", "a:rollback"]},
               "rollback_run": run})
    assert ok["app"]["rollback_run"] == run


# ---- deploy lock (shared with the lead's release script) ----

EXT = "ext-holder-test-1"
REC_CMD = ("import sys,time;f=open(sys.argv[1],'a');f.write(f'start {time.time()}\\n');f.flush();"
           "time.sleep(float(sys.argv[2]));f.write(f'end {time.time()}\\n');f.close();"
           "sys.exit(int(sys.argv[3]))")


def _lock_deployer(tmp_path, repos=("widgets",), sleep=0.0, rc=0, **kw):
    allow, works = {}, {}
    rec = tmp_path / "rec.txt"
    for r in repos:
        work = tmp_path / r
        work.mkdir()
        _git(work, "init", "-q")
        _git(work, "commit", "-q", "--allow-empty", "-m", "init")
        allow[r] = {"cmd": [sys.executable, "-c", REC_CMD, str(rec), str(sleep), str(rc)],
                    "cwd": str(work)}
        works[r] = work
    lock = tmp_path / "locks" / "deploy.lock"
    lock.parent.mkdir()
    kw.setdefault("lock_poll_s", 0.02)
    d = srv.Deployer(allow, TOKEN, str(tmp_path / "logs"), deploy_lock_path=str(lock), **kw)
    return d, works, lock, rec


def _run_job(d, repo, work, timeout_s=None):
    job = d.start(repo, head(work), timeout_s)
    assert "busy" not in job
    return job


def _join(job, secs=10):
    end = time.time() + secs
    while job["status"] == "running" and time.time() < end:
        time.sleep(0.02)
    assert job["status"] != "running"


def _events(job):
    return [e["event"] for e in job["events"]]


def _intervals(rec):
    starts, ends = [], []
    for ln in rec.read_text().splitlines():
        k, t = ln.split()
        (starts if k == "start" else ends).append(float(t))
    return sorted(zip(starts, ends, strict=True))


def test_fresh_foreign_lock_blocks_until_released(tmp_path):
    d, works, lock, rec = _lock_deployer(tmp_path, lock_wait_s=10)
    lock.write_text(f"{EXT} {int(time.time())}\n")
    job = _run_job(d, "widgets", works["widgets"])
    time.sleep(0.4)
    assert job["status"] == "running" and not rec.exists()
    assert "deploy-waiting-lock" in _events(job)
    lock.unlink()
    _join(job)
    assert job["status"] == "succeeded" and rec.exists()
    assert not lock.exists()  # our own lock released on success


def test_stale_foreign_lock_replaced_with_event(tmp_path):
    d, works, lock, rec = _lock_deployer(tmp_path, lock_stale_s=60, lock_wait_s=5)
    lock.write_text(f"{EXT} {int(time.time()) - 3600}\n")
    job = _run_job(d, "widgets", works["widgets"])
    _join(job)
    assert job["status"] == "succeeded" and rec.exists()
    assert "deploy-lock-replaced-stale" in _events(job)
    assert not lock.exists()


def test_lock_held_past_wait_parks_without_running(tmp_path):
    d, works, lock, rec = _lock_deployer(tmp_path, lock_wait_s=0.3)
    content = f"{EXT} {int(time.time())}\n"
    lock.write_text(content)
    job = _run_job(d, "widgets", works["widgets"])
    _join(job)
    assert job["status"] == "failed" and job["reason"] == "lock-held"
    assert "deploy-held" in _events(job)
    assert not rec.exists()
    assert lock.read_text() == content  # foreign lock untouched


def test_failure_and_timeout_release_own_lock(tmp_path):
    d, works, lock, rec = _lock_deployer(tmp_path, rc=3)
    job = _run_job(d, "widgets", works["widgets"])
    _join(job)
    assert job["status"] == "failed" and job["exit_code"] == 3
    assert not lock.exists()
    tmp2 = tmp_path / "t2"
    tmp2.mkdir()
    d, works, lock, rec = _lock_deployer(tmp2, sleep=30)
    job = _run_job(d, "widgets", works["widgets"], timeout_s=0.5)
    _join(job)
    assert job["status"] == "failed" and job["exit_code"] == 124
    assert not lock.exists()


def test_release_never_removes_foreign_lock(tmp_path):
    lock = tmp_path / "x.lock"
    dl = srv.DeployLock(str(lock))
    lock.write_text(f"{EXT} 123\n")
    dl.release("coxd-deployer-other")
    assert lock.read_text() == f"{EXT} 123\n"
    dl.release(EXT)
    assert not lock.exists()
    dl.release(EXT)  # missing file is fine


def test_lock_path_never_in_log_or_events(tmp_path):
    d, works, lock, rec = _lock_deployer(tmp_path, lock_stale_s=60, lock_wait_s=0.2)
    lock.write_text(f"{EXT} {int(time.time())}\n")
    job = _run_job(d, "widgets", works["widgets"])
    _join(job)
    lock.write_text(f"{EXT} {int(time.time()) - 3600}\n")
    job2 = _run_job(d, "widgets", works["widgets"])
    _join(job2)
    for j in (job, job2):
        blob = Path(j["log"]).read_text() + json.dumps(j["events"])
        assert str(lock) not in blob and "deploy.lock" not in blob


def test_unusable_lock_path_fails_closed(tmp_path):
    d, works, lock, rec = _lock_deployer(tmp_path)
    lock.parent.rmdir()  # create fails with ENOENT
    job = _run_job(d, "widgets", works["widgets"])
    _join(job)
    assert job["status"] == "failed" and job["reason"] == "lock-error"
    assert not rec.exists()


def test_two_jobs_and_external_holder_never_overlap(tmp_path):
    d, works, lock, rec = _lock_deployer(tmp_path, repos=("widgets", "gadgets"),
                                         sleep=0.2, lock_wait_s=20)
    ext = srv.DeployLock(str(lock), poll_s=0.02, wait_s=20)

    def external():
        ext.acquire(EXT, lambda e: None)
        try:
            with open(rec, "a") as f:
                f.write(f"start {time.time()}\n")
            time.sleep(0.4)
            with open(rec, "a") as f:
                f.write(f"end {time.time()}\n")
        finally:
            ext.release(EXT)

    t = threading.Thread(target=external)
    t.start()
    time.sleep(0.05)
    jobs = [_run_job(d, r, works[r]) for r in ("widgets", "gadgets")]
    t.join()
    for j in jobs:
        _join(j)
        assert j["status"] == "succeeded"
    iv = _intervals(rec)
    assert len(iv) == 3
    for (_, e1), (s2, _) in zip(iv, iv[1:], strict=False):
        assert e1 <= s2
    assert not lock.exists()


@pytest.mark.parametrize("path", [None, ""])
def test_lock_disabled_creates_nothing(tmp_path, path):
    work = tmp_path / "widgets"
    work.mkdir()
    _git(work, "init", "-q")
    _git(work, "commit", "-q", "--allow-empty", "-m", "init")
    rec = tmp_path / "rec.txt"
    allow = {"widgets": {"cmd": [sys.executable, "-c", REC_CMD, str(rec), "0", "0"],
                         "cwd": str(work)}}
    d = srv.Deployer(allow, TOKEN, str(tmp_path / "logs"), deploy_lock_path=path)
    assert d.deploy_lock is None
    job = _run_job(d, "widgets", work)
    _join(job)
    assert job["status"] == "succeeded" and job["events"] == []
    assert not [p for p in tmp_path.rglob("*") if "lock" in p.name]
