"""Deployer — the only container with docker.sock. Fixed command allowlist, shared-token auth.

Stdlib only. Config (JSON, deployer's own file, mounted read-only) maps repo name ->
{"cmd": [argv...], "cwd": "/abs/path"} with optional pre-steps "backup"
({"cmd": [argv...], "dir": "/abs/backup/root"}) and "rollback" ({"cmd": [argv...]}), plus
"rollback_run" ({"cmd": [argv...]}) which `POST /rollback/<repo>` runs on its own.
Request bodies are never read, so nothing a caller sends can change what runs.
Commands run as argv (no shell).

  POST /deploy/<repo>/<sha>[?timeout_s=N]
                             start a deploy of commit <sha> (40 hex, else 400)
                                                     -> 202 {"id", "repo", "status"}
                             Runs optional pre-steps (backup, then rollback) before the main
                             cmd, sharing the job timeout budget. Backup gets BACKUP_DIR =
                             <dir>/<YYYY-MM-DD> (created first) plus EXPECTED_SHA. A failed
                             pre-step sets reason "backup-failed" or "rollback-tag-failed" and
                             skips the main cmd.
                             The main command gets EXPECTED_SHA in its env and must sync the
                             source to it; afterwards `git rev-parse HEAD` in cwd must equal
                             it, else the job fails with reason "stale-source" (or "head-unreadable"
                             if git cannot read HEAD at all).
                             timeout_s (clamped to the deployer's own cap) lets the per-repo
                             deploy.timeout_s reach the job.
  POST /rollback/<repo>[?timeout_s=N]
                             start the repo's allowlisted "rollback_run" cmd (starts the
                             `:rollback` image after a failed health check). No body, no sha:
                             only that fixed argv runs, in the repo's cwd, with no pre-steps and
                             no HEAD check. 404 if the repo has no rollback_run, 409 if a job
                             (deploy or rollback) is already running for the repo.
  GET  /deploys/<id>/status  status              -> {"id","repo","status","exit_code","reason"}
  GET  /deploys/<id>/log     stream log (chunked until the deploy finishes)
Deploy lock: when COXD_DEPLOY_LOCK names a file, every job first takes the lock the lead's
release script uses (see deploy/README.md "Deploy lock contract"); empty = disabled.
Auth: `Authorization: Bearer <DEPLOYER_TOKEN>` on every request.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
STALE_RC = 65  # exit_code reported when the command succeeded but HEAD != EXPECTED_SHA


MAX_JOBS = 50
DEFAULT_JOB_TIMEOUT_S = 45 * 60  # a hung build must not block the repo's deploys forever
DEFAULT_SRC_ROOT = "/volume1/docker"

DEFAULT_LOCK_STALE_S = 6 * 3600  # same default as the lead's release script
DEFAULT_LOCK_WAIT_S = 900


class LockHeld(Exception):
    """The deploy lock stayed held by someone else for the whole wait budget."""


class DeployLock:
    """Exclusive lock file shared with the lead's release script (see deploy/README.md).

    Atomic O_EXCL create (like `set -C`), content `<token> <epoch-seconds>`, released only
    if the token still matches, replaceable once older than `stale_s`. The path is never
    logged: events and log lines only ever say `deploy-lock`.
    """

    def __init__(self, path: str, stale_s: float = DEFAULT_LOCK_STALE_S,
                 wait_s: float = DEFAULT_LOCK_WAIT_S, poll_s: float = 1.0,
                 notice_s: float = 30.0):
        self.path = path
        self.stale_s = stale_s
        self.wait_s = wait_s
        self.poll_s = poll_s
        self.notice_s = notice_s

    def _read(self) -> str | None:
        try:
            with open(self.path, encoding="utf-8", errors="replace") as f:
                return f.read(256)
        except OSError:
            return None

    def _is_stale(self, content: str) -> bool:
        parts = content.split()
        try:
            return time.time() - int(parts[1]) > self.stale_s
        except (IndexError, ValueError):
            pass
        try:  # unparseable: fall back to the file's age
            return time.time() - os.stat(self.path).st_mtime > self.stale_s
        except OSError:
            return False

    def _try_create(self, token: str) -> bool:
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            return False
        try:
            os.write(fd, f"{token} {int(time.time())}\n".encode())
        finally:
            os.close(fd)
        return True

    def acquire(self, token: str, on_event, wait_s: float | None = None) -> None:
        """Take the lock or raise LockHeld after `wait_s`. Other OSErrors propagate."""
        budget = self.wait_s if wait_s is None else wait_s
        deadline = time.monotonic() + budget
        next_notice = 0.0
        while True:
            if self._try_create(token):
                return
            content = self._read()
            if content is not None and self._is_stale(content):
                # Only remove the exact stale lock we judged; re-check right before unlink.
                if self._read() == content:
                    try:
                        os.unlink(self.path)
                    except FileNotFoundError:
                        pass
                    on_event("deploy-lock-replaced-stale")
                continue  # retry the atomic create; losing the race just loops
            now = time.monotonic()
            if content is None and not os.path.lexists(self.path):
                continue  # vanished between create and read: retry immediately
            if now >= deadline:
                raise LockHeld()
            if now >= next_notice:
                on_event("deploy-waiting-lock")
                next_notice = now + self.notice_s
            time.sleep(max(0.0, min(self.poll_s, deadline - time.monotonic())))

    def release(self, token: str) -> None:
        """Remove the lock only if it is still ours. Never touches a foreign lock."""
        content = self._read()
        parts = (content or "").split()
        if not parts or parts[0] != token:
            return
        try:
            os.unlink(self.path)
        except OSError:
            pass


def _inside(root: str, path: str) -> bool:
    root, path = os.path.realpath(root), os.path.realpath(path)
    return path != root and os.path.commonpath([root, path]) == root


def _inside_any(path: str, *roots: str | None) -> bool:
    return any(_inside(r, path) for r in roots if r)


def _check_cmd(cmd: object, label: str) -> list[str]:
    if not (isinstance(cmd, list) and cmd and all(isinstance(a, str) for a in cmd)):
        raise ValueError(f"{label} must be a non-empty list of strings")
    return list(cmd)


def load_allowlist(path: str, src_root: str = DEFAULT_SRC_ROOT,
                   backup_root: str | None = None) -> dict[str, dict]:
    if os.path.isdir(path):
        raise ValueError(f"allowlist path {path} is a directory (missing file bind-mounted?)")
    if not os.path.isfile(path):
        raise ValueError(f"allowlist file {path} not found")
    with open(path, encoding="utf-8") as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        raise ValueError("allowlist must be a JSON object")
    out: dict[str, dict] = {}
    for name, ent in raw.items():
        if not isinstance(ent, dict):
            raise ValueError(f"{name}: entry must be a JSON object with cmd and cwd")
        if not REPO_RE.match(name):
            raise ValueError(f"bad repo name {name!r}")
        cmd = _check_cmd(ent.get("cmd"), f"{name}: cmd")
        cwd = ent.get("cwd")
        if not (isinstance(cwd, str) and os.path.isabs(cwd)):
            raise ValueError(f"{name}: cwd must be an absolute path")
        if not _inside(src_root, cwd):
            raise ValueError(f"{name}: cwd {cwd} must be inside source root {src_root}")
        entry: dict = {"cmd": cmd, "cwd": cwd}
        backup = ent.get("backup")
        if backup is not None:
            if not isinstance(backup, dict):
                raise ValueError(f"{name}: backup must be a JSON object with cmd and dir")
            bcmd = _check_cmd(backup.get("cmd"), f"{name}: backup.cmd")
            bdir = backup.get("dir")
            if not (isinstance(bdir, str) and os.path.isabs(bdir)):
                raise ValueError(f"{name}: backup.dir must be an absolute path")
            if not _inside_any(bdir, src_root, backup_root):
                raise ValueError(f"{name}: backup.dir {bdir} must be inside allowed root")
            entry["backup"] = {"cmd": bcmd, "dir": bdir}
        rollback = ent.get("rollback")
        if rollback is not None:
            if not isinstance(rollback, dict):
                raise ValueError(f"{name}: rollback must be a JSON object with cmd")
            entry["rollback"] = {"cmd": _check_cmd(rollback.get("cmd"), f"{name}: rollback.cmd")}
        rollback_run = ent.get("rollback_run")
        if rollback_run is not None:
            if rollback is None:  # `:rollback` is only ever produced by that tag step
                raise ValueError(f"{name}: rollback_run requires the rollback tag step "
                                 "(nothing else creates the :rollback image)")
            if not isinstance(rollback_run, dict):
                raise ValueError(f"{name}: rollback_run must be a JSON object with cmd")
            entry["rollback_run"] = {"cmd": _check_cmd(rollback_run.get("cmd"),
                                                       f"{name}: rollback_run.cmd")}
        out[name] = entry
    return out


class Deployer:
    def __init__(self, allowlist: dict[str, dict], token: str, log_dir: str | None = None,
                 src_root: str | None = None, job_timeout_s: float = DEFAULT_JOB_TIMEOUT_S,
                 backup_root: str | None = None, deploy_lock_path: str | None = None,
                 lock_stale_s: float = DEFAULT_LOCK_STALE_S,
                 lock_wait_s: float = DEFAULT_LOCK_WAIT_S, lock_poll_s: float = 1.0):
        if not token:
            raise ValueError("DEPLOYER_TOKEN is empty; refusing to start")
        self.allowlist = allowlist
        self.job_timeout_s = job_timeout_s
        self.src_root = src_root  # when set, cwd is re-checked right before every spawn
        self.backup_root = backup_root
        self.token = token
        self.log_dir = log_dir or tempfile.mkdtemp(prefix="deployer-")
        os.makedirs(self.log_dir, exist_ok=True)
        self.lock = threading.Lock()
        self.deploy_lock = (DeployLock(deploy_lock_path, lock_stale_s, lock_wait_s, lock_poll_s)
                            if deploy_lock_path else None)
        self.jobs: dict[str, dict] = {}

    def auth_ok(self, header: str | None) -> bool:
        if not header or not header.startswith("Bearer "):
            return False
        return hmac.compare_digest(header[7:].encode(), self.token.encode())

    def start(self, repo: str, sha: str, timeout_s: float | None = None,
              kind: str = "deploy") -> dict | None:
        """Job dict; {'busy': id} if one is already running; None if repo not allowlisted
        (or, for kind="rollback", has no rollback_run)."""
        ent = self.allowlist.get(repo)
        if ent is None or (kind == "rollback" and "rollback_run" not in ent):
            return None
        with self.lock:
            for j in self.jobs.values():
                if j["repo"] == repo and j["status"] == "running":
                    return {"busy": j["id"]}
            jid = uuid.uuid4().hex
            job = {"id": jid, "repo": repo, "sha": sha, "kind": kind, "status": "running",
                   "exit_code": None, "reason": None, "events": [],
                   "timeout_s": (min(timeout_s, self.job_timeout_s)
                                 if timeout_s and timeout_s > 0 else self.job_timeout_s),
                   "log": os.path.join(self.log_dir, jid + ".log")}
            open(job["log"], "wb").close()
            self.jobs[jid] = job
            self._prune()
        threading.Thread(target=self._run, args=(job, ent), daemon=True).start()
        return job

    def _prune(self) -> None:
        """Keep at most MAX_JOBS jobs (oldest finished first), deleting pruned logs.

        Caller holds the lock.
        """
        for jid in list(self.jobs):
            if len(self.jobs) <= MAX_JOBS:
                break
            if self.jobs[jid]["status"] == "running":
                continue
            old = self.jobs.pop(jid)
            try:
                os.remove(old["log"])
            except OSError:
                pass

    @staticmethod
    def _exec(cmd: list[str], cwd: str, env: dict[str, str], log, timeout: float) -> int:
        p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL,
                             stdout=log, stderr=subprocess.STDOUT,
                             env=env, start_new_session=True)
        try:
            return p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                p.kill()
            p.wait()
            log.write(f"\ndeployer: timed out after {timeout:.0f}s, killed\n".encode())
            return 124

    def _run(self, job: dict, ent: dict) -> None:
        code = -1
        try:
            with open(job["log"], "ab") as log:
                try:
                    # Re-check at spawn time: a symlink swapped in since startup must not
                    # redirect the command outside the source root.
                    if self.src_root is not None and not _inside(self.src_root, ent["cwd"]):
                        raise OSError(f"cwd {ent['cwd']} is no longer inside {self.src_root}")
                except OSError as e:
                    log.write(f"deployer: failed to start: {e}\n".encode())
                    return

                base_env = {**os.environ, "EXPECTED_SHA": job["sha"]}
                steps: list[tuple[str, str | None, list[str], dict[str, str]]] = []
                is_rollback = job.get("kind") == "rollback"
                backup = None if is_rollback else ent.get("backup")
                if backup is not None:
                    bdir = os.path.join(backup["dir"], time.strftime("%Y-%m-%d"))
                    steps.append(("backup", "backup-failed", backup["cmd"],
                                  {**base_env, "BACKUP_DIR": bdir}))
                rollback = None if is_rollback else ent.get("rollback")
                if rollback is not None:
                    steps.append(("rollback", "rollback-tag-failed", rollback["cmd"], base_env))
                if is_rollback:
                    steps.append(("rollback-run", "rollback-run-failed",
                                  ent["rollback_run"]["cmd"], base_env))
                else:
                    steps.append(("deploy", None, ent["cmd"], base_env))

                def event(name: str) -> None:
                    job["events"].append({"t": time.time(), "event": name})
                    log.write(f"deployer: {name}\n".encode())
                    log.flush()

                lock_token = f"coxd-deployer-{job['id']}"
                locked = False
                if self.deploy_lock is not None:
                    try:
                        self.deploy_lock.acquire(
                            lock_token, event, min(self.deploy_lock.wait_s, job["timeout_s"]))
                        locked = True
                    except LockHeld:
                        event("deploy-held")
                        job["reason"] = "lock-held"
                        code = 75
                        return
                    except OSError as e:  # fail closed: never deploy without the lock
                        log.write(f"deployer: deploy-lock unavailable: "
                                  f"{e.strerror or type(e).__name__}\n".encode())
                        job["reason"] = "lock-error"
                        return
                try:
                    deadline = time.monotonic() + job["timeout_s"]
                    for idx, (step_name, fail_reason, step_cmd, step_env) in enumerate(steps):
                        prefix = "" if idx == 0 else "\n"
                        log.write(f"{prefix}deployer: step {step_name}\n".encode())
                        log.flush()
                        try:
                            if step_name == "backup":
                                if self.src_root is not None and not _inside_any(
                                        backup["dir"], self.src_root, self.backup_root):
                                    raise OSError(f"backup dir {backup['dir']} is no longer "
                                                  "inside allowed root")
                                os.makedirs(step_env["BACKUP_DIR"], exist_ok=True)
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                msg = f"\ndeployer: timed out after {job['timeout_s']:.0f}s\n"
                                log.write(msg.encode())
                                step_code = 124
                            else:
                                step_code = self._exec(step_cmd, ent["cwd"], step_env,
                                                       log, remaining)
                        except OSError as e:
                            log.write(f"deployer: failed to start: {e}\n".encode())
                            step_code = -1
                        if step_code != 0:
                            code = step_code
                            if fail_reason is not None:
                                job["reason"] = fail_reason
                            return

                    code = 0
                    if is_rollback:
                        return  # no source to verify: the previous image is what runs
                    head, err = self._head(ent["cwd"])
                    if head is None:
                        log.write(f"\ndeployer: head-unreadable: {err}\n".encode())
                        job["reason"] = "head-unreadable"
                        code = STALE_RC
                    elif head != job["sha"]:
                        log.write(f"\ndeployer: stale-source: HEAD is {head}, "
                                  f"expected {job['sha']}\n".encode())
                        job["reason"] = "stale-source"
                        code = STALE_RC
                finally:
                    if locked:
                        self.deploy_lock.release(lock_token)
        finally:
            job["exit_code"] = code
            job["status"] = "succeeded" if code == 0 else "failed"

    @staticmethod
    def _head_argv(cwd: str) -> list[str]:
        # safe.directory scoped to this one allowlisted cwd (checkouts are often owned by a
        # different uid than the deployer); never a global wildcard.
        return ["git", "-c", f"safe.directory={cwd}", "-C", cwd, "rev-parse", "HEAD"]

    @staticmethod
    def _head(cwd: str) -> tuple[str | None, str]:
        """(HEAD sha, "") or (None, why git could not read it)."""
        try:
            r = subprocess.run(Deployer._head_argv(cwd), capture_output=True, text=True,
                               timeout=30, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError) as e:
            return None, str(e)
        if r.returncode != 0:
            return None, (r.stderr or "").strip()[-300:] or f"git exited {r.returncode}"
        return r.stdout.strip().lower(), ""

    @staticmethod
    def public(job: dict) -> dict:
        return {k: job[k] for k in ("id", "repo", "status", "exit_code", "reason")}


def make_handler(d: Deployer):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _json(self, code: int, obj: dict) -> None:
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _gate(self) -> bool:
            if not d.auth_ok(self.headers.get("Authorization")):
                self.close_connection = True  # unread body must not be parsed as a request
                self._json(401, {"error": "unauthorized"})
                return False
            return True

        def do_POST(self):
            # Body deliberately never read; close so leftover bytes aren't parsed as a request.
            self.close_connection = True
            if not self._gate():
                return
            u = urllib.parse.urlsplit(self.path)
            m = re.fullmatch(r"/deploy/([^/]+)/([^/]+)", u.path)
            rb = re.fullmatch(r"/rollback/([^/]+)", u.path)
            if not m and not rb:
                return self._json(404, {"error": "not found"})
            if m and not SHA_RE.match(m.group(2)):
                return self._json(400, {"error": "bad sha: need 40 lowercase hex characters"})
            t = None
            try:
                raw = urllib.parse.parse_qs(u.query).get("timeout_s", [None])[0]
                t = float(raw) if raw is not None else None
                if t is not None and not (0 < t < float("inf")):
                    raise ValueError
            except ValueError:
                return self._json(400, {"error": "bad timeout_s"})
            if rb:
                job = d.start(rb.group(1), "", t, kind="rollback")
            else:
                job = d.start(m.group(1), m.group(2), t)
            if job is None:
                return self._json(404, {"error": "unknown repo or no rollback_run"
                                        if rb else "unknown repo"})
            if "busy" in job:
                return self._json(409, {"error": "deploy already running", "id": job["busy"]})
            self._json(202, d.public(job))

        def do_GET(self):
            cl = (self.headers.get("Content-Length") or "0").strip()
            if cl != "0" or self.headers.get("Transfer-Encoding"):  # also non-numeric
                self.close_connection = True  # unread body must not be parsed as a request
            if not self._gate():
                return
            m = re.fullmatch(r"/deploys/([0-9a-f]{32})/(status|log)", self.path)
            job = d.jobs.get(m.group(1)) if m else None
            if not job:
                return self._json(404, {"error": "not found"})
            if m.group(2) == "status":
                return self._json(200, d.public(job))
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                with open(job["log"], "rb") as f:
                    while True:
                        done = job["status"] != "running"
                        chunk = f.read(65536)
                        if chunk:
                            self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                            self.wfile.flush()
                        elif done:
                            break
                        else:
                            time.sleep(0.2)
                self.wfile.write(b"0\r\n\r\n")
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

    return H


def main() -> None:
    token = os.environ.get("DEPLOYER_TOKEN", "")
    cfg = os.environ.get("DEPLOYER_CONFIG", "/etc/deployer/allowlist.json")
    root = os.environ.get("DEPLOYER_SRC_ROOT", DEFAULT_SRC_ROOT)
    broot = os.environ.get("DEPLOYER_BACKUP_ROOT") or None
    try:
        d = Deployer(load_allowlist(cfg, root, broot), token, os.environ.get("DEPLOYER_LOG_DIR"),
                     root, float(os.environ.get("DEPLOYER_JOB_TIMEOUT_S") or DEFAULT_JOB_TIMEOUT_S),
                     broot,
                     os.environ.get("COXD_DEPLOY_LOCK") or None,
                     float(os.environ.get("COXD_DEPLOY_LOCK_STALE_S") or DEFAULT_LOCK_STALE_S),
                     float(os.environ.get("COXD_DEPLOY_LOCK_WAIT_S") or DEFAULT_LOCK_WAIT_S))
    except (ValueError, OSError) as e:
        print(f"deployer: FATAL config error: {e}. See deploy/README.md (deployer setup).",
              flush=True)
        raise SystemExit(78) from e
    srv = ThreadingHTTPServer((os.environ.get("DEPLOYER_BIND", "0.0.0.0"),
                               int(os.environ.get("DEPLOYER_PORT", "8792"))), make_handler(d))
    srv.serve_forever()


if __name__ == "__main__":
    main()
