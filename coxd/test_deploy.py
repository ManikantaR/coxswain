"""Unit test for landed._maybe_deploy — auto-deploy-after-merge decision logic.

Standalone (coxd has no pytest harness). Throwaway home:
    cd coxd && COXD_HOME=$(mktemp -d) .venv/bin/python test_deploy.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time as _t

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-dep-")

import landed  # noqa: E402
import registry  # noqa: E402
import store  # noqa: E402


class FakeProc:
    def __init__(self, rc: int = 0, out: str = "") -> None:
        self.returncode, self.stdout, self.stderr = rc, out, ""


ci = {"status": "completed", "conclusion": "success"}
deploy_rc = 0
deploy_ran: list = []


def fake_run(args, cwd=None):
    if args[:3] == ["gh", "run", "list"]:
        return FakeProc(0, json.dumps([ci]))
    return FakeProc(0)


SHA = "a" * 40
streamed: list = []


def fake_stream(tid, repo, timeout_s, sha, on_start=None):  # the deployer call
    deploy_ran.append(repo)
    streamed.append((repo, sha, timeout_s))
    if on_start:
        on_start()
    return deploy_rc, ""


landed._run = fake_run  # type: ignore[assignment]
real_stream = landed._stream_deploy
landed._stream_deploy = fake_stream  # type: ignore[assignment]
landed._branch_head = lambda slug, branch: SHA  # type: ignore[assignment]


def mk(tid: str) -> dict:
    store.create_task(tid, "aura-tutor", "brief", "/wt", repo_path="/repo/aura-tutor")
    store.set_pr_url(tid, "https://github.com/o/aura-tutor/pull/1")
    store.set_state(tid, "landed", "merged")
    return store.get_task(tid)


def kinds(tid: str) -> list:
    return [e["kind"] for e in store.events(tid)]


def set_deploy(cfg: dict) -> None:
    registry.save("aura-tutor", {"deploy": cfg})


res = []
def check(name, cond):
    res.append(cond)
    print(("PASS" if cond else "FAIL"), name)


# 1. disabled → no deploy
set_deploy({"enabled": False, "command": "./deploy-to-nas.sh"})
deploy_ran.clear()
landed.run_deploy(mk("t1"), "o/aura-tutor")
check("disabled → no deploy", not deploy_ran and "deploy-start" not in kinds("t1"))

# 2. enabled + CI red → skip
ci = {"status": "completed", "conclusion": "failure"}
set_deploy({"enabled": True, "command": "./deploy-to-nas.sh", "gate_on_ci": True, "branch": "main"})
deploy_ran.clear()
landed.run_deploy(mk("t2"), "o/aura-tutor")
check("CI red → skipped", not deploy_ran and "deploy-skipped" in kinds("t2"))

# 3. enabled + CI ok → deploy
ci = {"status": "completed", "conclusion": "success"}
landed._deploy_stamp("aura-tutor").unlink(missing_ok=True)
deploy_ran.clear()
landed.run_deploy(mk("t3"), "o/aura-tutor")
check("CI ok → deployed", bool(deploy_ran) and "deployed" in kinds("t3"))

# 4. recently deployed (t3 just stamped) → coalesce
deploy_ran.clear()
landed.run_deploy(mk("t4"), "o/aura-tutor")
check("recent deploy of same sha → coalesced",
      not deploy_ran and "deploy-coalesced" in kinds("t4"))
landed.run_deploy(mk("t4a"), "o/aura-tutor", sha="b" * 40)
check("different sha is NOT coalesced",
      deploy_ran == ["aura-tutor"] and streamed[-1][1] == "b" * 40)

# 4b. post-merge hook: deploys the merged commit unless the PR touches migrations (#53)
pings0: list = []
landed.notify.notify_async = (  # type: ignore[assignment]
    lambda title, body, prio="default": pings0.append(title))
os.environ["COXD_DEPLOYER_URL"] = "http://unused.invalid:1"
merge_sha, hold = "c" * 40, None
_real_hold = landed._migration_hold
base_ref = "main"
landed._pr_base = lambda url, slug: base_ref  # type: ignore[assignment]
landed._pr_merge_sha = lambda url, slug: merge_sha  # type: ignore[assignment]
landed._migration_hold = (  # type: ignore[assignment]
    lambda slug, repo, sha, dirs=None: hold)
_real_bg = landed._deploy_bg
landed._deploy_bg = lambda t, slug, manual, sha=None: (  # type: ignore[assignment]
    landed.run_deploy(t, slug, manual=manual, sha=sha) or True)
deploy_ran.clear()
landed._deploy_stamp("aura-tutor").unlink(missing_ok=True)
landed._maybe_deploy(mk("t4b"), "o/aura-tutor")
check("post-merge → deploys the merge commit",
      deploy_ran == ["aura-tutor"] and streamed[-1][1] == merge_sha
      and "deployed" in kinds("t4b") and "deploy-held" not in kinds("t4b"))
hold = 'changes since the last deploy include migrations'
merge_sha = "e" * 40
deploy_ran.clear()
landed._maybe_deploy(mk("t4e"), "o/aura-tutor")
check("post-merge with migrations → held, not deployed",
      not deploy_ran and "deploy-held" in kinds("t4e") and "deploy-start" not in kinds("t4e")
      and "coxd: deploy held" in pings0)
hold = 'could not compare'
merge_sha = "f" * 40
landed._maybe_deploy(mk("t4f"), "o/aura-tutor")
check("post-merge, migrations unknown → held", not deploy_ran and "deploy-held" in kinds("t4f"))
hold = None
merge_sha = None
landed._maybe_deploy(mk("t4g"), "o/aura-tutor")
check("post-merge, no merge sha → held", not deploy_ran and "deploy-held" in kinds("t4g"))
base_ref = "develop"
deploy_ran.clear()
landed._maybe_deploy(mk("t4h"), "o/aura-tutor")
check("PR merged into other branch → held",
      not deploy_ran and "deploy-held" in kinds("t4h"))
base_ref = None
landed._maybe_deploy(mk("t4i"), "o/aura-tutor")
check("unknown base branch → held", not deploy_ran and "deploy-held" in kinds("t4i"))
os.environ.pop("COXD_DEPLOYER_URL")

# real _migration_hold against a fake gh compare
landed._migration_hold = _real_hold  # type: ignore[assignment]
cmp_out: dict = {}
landed._run = lambda args, cwd=None: (  # type: ignore[assignment]
    FakeProc(0, json.dumps(cmp_out)) if cmp_out else FakeProc(1))
landed._deployed_sha_file("hr").unlink(missing_ok=True)
check("no baseline → held", "baseline" in (landed._migration_hold("o/hr", "hr", "c" * 40) or ""))
landed._record_deployed("hr", "a" * 40)
cmp_out.update(status="ahead", files=["src/x.py"], n=1)
check("ahead, no migrations → proceeds", landed._migration_hold("o/hr", "hr", "c" * 40) is None)
cmp_out.update(files=["src/x.py", "db/migrations/001.sql"], n=2)
check("migration earlier in range → held",
      "migrations" in (landed._migration_hold("o/hr", "hr", "c" * 40) or ""))
cmp_out.update(status="behind", files=[], n=0)
check("older sha → held", "not ahead" in (landed._migration_hold("o/hr", "hr", "c" * 40) or ""))
cmp_out.clear()
check("compare error → held", landed._migration_hold("o/hr", "hr", "c" * 40) is not None)
check("multi-segment migration dir matches",
      landed._in_migration_dir("app/db/migrations/001.sql", ["db/migrations"])
      and not landed._in_migration_dir("app/db/other/001.sql", ["db/migrations"]))
landed._run = fake_run  # type: ignore[assignment]
landed._deploy_bg = _real_bg  # type: ignore[assignment]

# 4c. manual deploy without COXD_DEPLOYER_URL → clear error, nothing runs
os.environ.pop("COXD_DEPLOYER_URL", None)
deploy_ran.clear()
r = landed.run_deploy(mk("t4c"), "o/aura-tutor", manual=True)
check("manual w/o deployer URL → error",
      "not configured" in r.get("error", "") and not deploy_ran)

# 4d. board path: sync error when the URL is unset (no silent background no-op)
landed.ci_triage.repo_slug = lambda path: "o/aura-tutor"  # type: ignore[assignment]
r = landed.deploy_task_async(mk("t4d")["id"])
check("deploy_task_async w/o URL → sync error", "not configured" in r.get("error", ""))

# 5/6. real client against a fake deployer (the real deployer server, harmless commands)
import threading  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

_here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_here, "..", "deploy", "deployer"))
import server as deployer_server  # noqa: E402

root = tempfile.mkdtemp(prefix="fake-src-")
import subprocess  # noqa: E402

_git = ["git", "-C", root, "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
subprocess.run(_git + ["init", "-q"], check=True)
subprocess.run(_git + ["commit", "-q", "--allow-empty", "-m", "x"], check=True)
HEAD = subprocess.run(_git + ["rev-parse", "HEAD"], capture_output=True, text=True,
                      check=True).stdout.strip()
landed._branch_head = lambda slug, branch: HEAD  # type: ignore[assignment]
allow = {
    "okrepo": {"cmd": ["sh", "-c", "echo building; echo done"], "cwd": root},
    "badrepo": {"cmd": ["sh", "-c", "echo oops; exit 3"], "cwd": root},
    "stalerepo": {"cmd": ["sh", "-c", "echo synced nothing"], "cwd": root},
    "slowrepo": {"cmd": ["sh", "-c", "sleep 20"], "cwd": root},
}
dep = deployer_server.Deployer(allow, "tok-test")
srv = ThreadingHTTPServer(("127.0.0.1", 0), deployer_server.make_handler(dep))
threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ["COXD_DEPLOYER_URL"] = f"http://127.0.0.1:{srv.server_address[1]}"
os.environ["COXD_DEPLOYER_TOKEN"] = "tok-test"
landed._PROGRESS_EVERY_S = 0.0
landed._stream_deploy = real_stream  # type: ignore[assignment]
pings: list = []
pings_body: list = []
landed.notify.notify_async = (  # type: ignore[assignment]
    lambda title, body, prio="default": (pings.append((title, prio)), pings_body.append(body)))
landed._latest_ci_failing = lambda slug, branch: False  # type: ignore[assignment]
landed._run = lambda args, cwd=None: FakeProc(0)  # type: ignore[assignment]

def mk_repo(tid: str, repo: str) -> dict:
    store.create_task(tid, repo, "brief", "/wt", repo_path=f"/repo/{repo}")
    store.set_pr_url(tid, f"https://github.com/o/{repo}/pull/1")
    store.set_state(tid, "landed", "merged")
    return store.get_task(tid)

for repo in ("okrepo", "badrepo", "stalerepo"):
    registry.save(repo, {"deploy": {"enabled": True, "command": "x", "gate_on_ci": False}})

pings.clear()
res_ok = landed.run_deploy(mk_repo("t5", "okrepo"), "o/okrepo", manual=True)
check("fake deployer success → deployed event",
      res_ok.get("ok") and "deployed" in kinds("t5") and "deploy-failed" not in kinds("t5"))
check("success relays log as progress", "deploy-progress" in kinds("t5"))

pings.clear()
res_bad = landed.run_deploy(mk_repo("t5b", "badrepo"), "o/badrepo", manual=True)
ev = [e for e in store.events("t5b") if e["kind"] == "deploy-failed"]
check("fake deployer failure → deploy-failed event + ping",
      "error" in res_bad and len(ev) == 1 and "oops" in json.dumps(ev[0]) and
      any(p[1] == "high" for p in pings))

# stale source: command exits 0 but HEAD != requested sha → deploy-failed(stale-source)
pings.clear()
res_stale = landed.run_deploy(mk_repo("t5c", "stalerepo"), "o/stalerepo", manual=True,
                              sha="d" * 40)
ev = [e for e in store.events("t5c") if e["kind"] == "deploy-failed"]
check("stale source → deploy-failed stale-source, never 'deployed'",
      "error" in res_stale and len(ev) == 1 and "stale-source" in json.dumps(ev[0])
      and "deployed" not in kinds("t5c"))
rc, out = landed._stream_deploy("t6", "okrepo", 5, "not-a-sha")
check("bad sha refused client-side", rc == 127 and "bad commit sha" in out)

# 409: busy deployer → deploy-skipped, no stamp written
landed._deploy_stamp("stalerepo").unlink(missing_ok=True)
registry.save("stalerepo", {"deploy": {"enabled": True, "command": "x", "gate_on_ci": False}})
_orig_req = landed._deployer_req
def _busy(method, path, timeout=30.0):
    raise landed.DeployerError("deployer refused: busy", 409)
landed._deployer_req = _busy  # type: ignore[assignment]
r409 = landed.run_deploy(mk_repo("t5d", "stalerepo"), "o/stalerepo", manual=True)
landed._deployer_req = _orig_req  # type: ignore[assignment]
check("409 → deploy-skipped, no coalesce stamp",
      "error" in r409 and "deploy-skipped" in kinds("t5d")
      and not landed._deploy_stamp("stalerepo").exists())

# 6. deadline → rc 124; unknown repo / bad token → rc 127
rc, out = landed._stream_deploy("t6", "slowrepo", 1, HEAD)
check("stream: timeout rc 124", rc == 124 and "timed out" in out)
rc, out = landed._stream_deploy("t6", "nope", 5, HEAD)
check("unknown repo → rc 127", rc == 127 and "allowlist" in out)
os.environ["COXD_DEPLOYER_TOKEN"] = "wrong"
rc, out = landed._stream_deploy("t6", "okrepo", 5, HEAD)
check("bad token → rc 127", rc == 127)
os.environ["COXD_DEPLOYER_TOKEN"] = "tok-test"

# 6b. post-deploy health check + automatic rollback (#52)
marker = os.path.join(root, "rollback-marker")
allow.update({
    "healthrepo": {"cmd": ["sh", "-c", "echo up"], "cwd": root,
                   "rollback_run": {"cmd": ["sh", "-c", f"echo rolled >> {marker}"]}},
    "sickrepo": {"cmd": ["sh", "-c", "echo up"], "cwd": root,
                 "rollback_run": {"cmd": ["sh", "-c", f"echo rolled >> {marker}"]}},
    "brokenrollrepo": {"cmd": ["sh", "-c", "echo up"], "cwd": root,
                       "rollback_run": {"cmd": ["sh", "-c", "echo nope; exit 4"]}},
    "norollbackrepo": {"cmd": ["sh", "-c", "echo up"], "cwd": root},
})


class _Health(BaseHTTPRequestHandler):
    fail_first = 0  # answer 503 this many times, then 200
    code_always = None
    seen = 0

    def do_GET(self):
        type(self).seen += 1
        code = self.code_always or (503 if type(self).seen <= type(self).fail_first else 200)
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


def health_server(fail_first=0, code_always=None):
    h = type("H", (_Health,), {"fail_first": fail_first, "code_always": code_always, "seen": 0})
    s = ThreadingHTTPServer(("127.0.0.1", 0), h)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s, h, f"http://127.0.0.1:{s.server_address[1]}/health"


def deploy_cfg(url, **kw):
    return {"enabled": True, "command": "x", "gate_on_ci": False, "health_url": url,
            "health_timeout_s": 5, "health_interval_s": 0.1, **kw}


for r in ("healthrepo", "sickrepo", "brokenrollrepo", "norollbackrepo"):
    registry.save(r, {"deploy": deploy_cfg("http://127.0.0.1:1/h")})

real_poll = landed._poll_health
real_compare = landed._compare
landed._compare = lambda slug, base, head: (  # type: ignore[assignment]
    (cmp_out["status"], cmp_out["files"], False) if cmp_out else None)
polls: list = []
poll_result = True
poll_seq: list = []  # scripted answers, consumed first; then poll_result
landed._poll_health = lambda url, t, i: (  # type: ignore
    polls.append((url, t, i)) or (poll_seq.pop(0) if poll_seq else poll_result))

# healthy → deployed (healthy), baseline recorded, no rollback
landed._deployed_sha_file("healthrepo").unlink(missing_ok=True)
pings.clear()
os.path.exists(marker) and os.remove(marker)
r_h = landed.run_deploy(mk_repo("t8", "healthrepo"), "o/healthrepo", manual=True)
ev = [e for e in store.events("t8") if e["kind"] == "deployed"]
check("healthy → deployed, polled the configured URL",
      r_h.get("ok") and len(ev) == 1 and "true" in json.dumps(ev[0]).lower()
      and "deploy-rolled-back" not in kinds("t8")
      and polls[-1] == ("http://127.0.0.1:1/h", 5.0, 0.1)
      and landed._last_deployed_sha("healthrepo") == HEAD and not os.path.exists(marker))

# never healthy → rollback runs, reported, ping high, baseline untouched
landed._record_deployed("sickrepo", "1" * 40)
cmp_out.update(status="ahead", files=["src/x.py"], n=1)  # range has no migrations
poll_result = False
poll_seq[:] = [False, True]  # unhealthy after deploy, healthy again after the rollback
pings.clear()
r_s = landed.run_deploy(mk_repo("t8b", "sickrepo"), "o/sickrepo", manual=True)
ev = [e for e in store.events("t8b") if e["kind"] == "deploy-rolled-back"]
check("never healthy → rollback ran and is reported",
      r_s.get("error") == "deploy-rolled-back" and len(ev) == 1
      and os.path.exists(marker) and open(marker).read().strip() == "rolled"
      and "deployed" not in kinds("t8b") and "deploy-failed" not in kinds("t8b")
      and ("coxd: deploy ROLLED BACK", "high") in pings
      and landed._last_deployed_sha("sickrepo") == "1" * 40
      and "recovered" in json.dumps(ev[0]) and ev[0]["data"]["recovered"] is True
      and r_s.get("recovered") is True and len(polls) >= 2)

# (4) rollback ran but the old version is still unhealthy → reported as such, loud ping
poll_seq[:] = []
pings.clear()
os.path.exists(marker) and os.remove(marker)
r_s2 = landed.run_deploy(mk_repo("t8b2", "sickrepo"), "o/sickrepo", manual=True)
ev = [e for e in store.events("t8b2") if e["kind"] == "deploy-rolled-back"]
check("rollback ran, still unhealthy → recovered=false, high ping says so",
      r_s2.get("error") == "deploy-rolled-back" and r_s2.get("recovered") is False
      and len(ev) == 1 and ev[0]["data"]["recovered"] is False and os.path.exists(marker)
      and any(p[1] == "high" and p[0] == "coxd: deploy ROLLED BACK" for p in pings)
      and any("STILL UNHEALTHY" in b for b in pings_body))

# (1) migrations in the deployed range → never auto-rollback: hold + high ping
cmp_out.update(status="ahead", files=["src/x.py", "migrations/002.sql"], n=2)
os.path.exists(marker) and os.remove(marker)
pings.clear()
r_m = landed.run_deploy(mk_repo("t8h", "sickrepo"), "o/sickrepo", manual=True)
ev = [e for e in store.events("t8h") if e["kind"] == "deploy-failed"]
check("migrations in range → rollback held, not run, high ping",
      "held" in r_m.get("error", "") and not os.path.exists(marker)
      and len(ev) == 1 and "rollback_held" in ev[0]["data"]
      and "deploy-rolled-back" not in kinds("t8h") and "deployed" not in kinds("t8h")
      and ("coxd: deploy UNHEALTHY, rollback HELD", "high") in pings
      and landed._last_deployed_sha("sickrepo") == "1" * 40)
# …and when the range cannot be determined (compare fails) → also held
cmp_out.clear()
pings.clear()
r_m2 = landed.run_deploy(mk_repo("t8i", "sickrepo"), "o/sickrepo", manual=True)
check("range undeterminable → rollback held, not run",
      "held" in r_m2.get("error", "") and not os.path.exists(marker)
      and "deploy-rolled-back" not in kinds("t8i")
      and ("coxd: deploy UNHEALTHY, rollback HELD", "high") in pings)
cmp_out.update(status="ahead", files=["src/x.py"], n=1)

# (3) malformed health_url → clear config error before anything ships, no crash
for i, bad in enumerate((123, ["http://x"], {"u": 1}, "", "ftp://h/x", "http://[bad")):
    registry.save("healthrepo", {"deploy": deploy_cfg(bad)})
    tid = f"t8u{i}"
    pings.clear()
    r_bad = landed.run_deploy(mk_repo(tid, "healthrepo"), "o/healthrepo", manual=True)
    check(f"bad health_url {bad!r} → config error, nothing deployed",
          "health_url" in r_bad.get("error", "") and "deploy-start" not in kinds(tid)
          and "deployed" not in kinds(tid) and "deploy-skipped" in kinds(tid)
          and any(p[1] == "high" for p in pings))
registry.save("healthrepo", {"deploy": deploy_cfg("http://127.0.0.1:1/h")})
poll_result = False

# rollback command itself fails → deploy-failed + high ping
pings.clear()
r_b = landed.run_deploy(mk_repo("t8c", "brokenrollrepo"), "o/brokenrollrepo", manual=True)
ev = [e for e in store.events("t8c") if e["kind"] == "deploy-failed"]
check("rollback fails → deploy-failed, high ping, not rolled-back",
      "error" in r_b and len(ev) == 1 and "production may be down" in json.dumps(ev[0])
      and "deploy-rolled-back" not in kinds("t8c") and "deployed" not in kinds("t8c")
      and any(p[1] == "high" for p in pings))

# no rollback_run allowlisted → rollback refused (404) → deploy-failed
r_n = landed.run_deploy(mk_repo("t8d", "norollbackrepo"), "o/norollbackrepo", manual=True)
check("no rollback_run → deploy-failed",
      "error" in r_n and "deploy-failed" in kinds("t8d") and "deployed" not in kinds("t8d"))

# no health_url → unchanged: no poll at all
polls.clear()
registry.save("healthrepo", {"deploy": {"enabled": True, "command": "x", "gate_on_ci": False}})
r_u = landed.run_deploy(mk_repo("t8e", "healthrepo"), "o/healthrepo", manual=True)
ev = [e for e in store.events("t8e") if e["kind"] == "deployed"]
check("no health_url → no poll, plain deployed event",
      r_u.get("ok") and not polls and len(ev) == 1 and "healthy" not in json.dumps(ev[0]))
landed._poll_health = real_poll  # type: ignore[assignment]

# real polling against a local server
s1, h1, u1 = health_server(fail_first=3)
check("eventually healthy (503 x3 then 200) → True", real_poll(u1, 10, 0.1) and h1.seen == 4)
s1.shutdown()
s2, h2, u2 = health_server(code_always=500)
t0 = _t.monotonic()
check("always 500 → False after ~timeout", not real_poll(u2, 1, 0.2) and h2.seen >= 2
      and _t.monotonic() - t0 < 4)
s2.shutdown()
check("connection refused → False", not real_poll("http://127.0.0.1:1/h", 0.3, 0.1))
check("non-http URL refused", not real_poll("file:///etc/hostname", 1, 0.1)
      and not real_poll("ftp://127.0.0.1/x", 1, 0.1) and not real_poll("", 1, 0.1))

# end-to-end: real poll never healthy → rollback via the real deployer
s3, h3, u3 = health_server(code_always=500)
registry.save("sickrepo", {"deploy": deploy_cfg(u3, health_timeout_s=1, health_interval_s=0.2)})
os.path.exists(marker) and os.remove(marker)
r_e = landed.run_deploy(mk_repo("t8f", "sickrepo"), "o/sickrepo", manual=True)
check("e2e: 500s → deploy-rolled-back + rollback executed",
      r_e.get("error") == "deploy-rolled-back" and os.path.exists(marker)
      and "deploy-rolled-back" in kinds("t8f"))
s3.shutdown()
s4, h4, u4 = health_server(fail_first=2)
registry.save("sickrepo", {"deploy": deploy_cfg(u4, health_timeout_s=5, health_interval_s=0.1)})
os.path.exists(marker) and os.remove(marker)
r_e2 = landed.run_deploy(mk_repo("t8g", "sickrepo"), "o/sickrepo", manual=True)
check("e2e: recovers in time → deployed, no rollback",
      r_e2.get("ok") and "deployed" in kinds("t8g") and not os.path.exists(marker))
s4.shutdown()
landed._compare = real_compare  # type: ignore[assignment]

# 7. a crash inside the background thread still lands a terminal deploy-failed event
def boom(*a, **k):
    raise RuntimeError("kaboom")
landed.ci_triage.repo_slug = lambda path: "o/aura-tutor"  # type: ignore[assignment]
orig = landed.run_deploy
landed.run_deploy = boom  # type: ignore[assignment]
mk("t7")
landed.deploy_task_async("t7")
for _ in range(50):
    if "deploy-failed" in kinds("t7"):
        break
    _t.sleep(0.05)
landed.run_deploy = orig  # type: ignore[assignment]
check("bg crash → deploy-failed event", "deploy-failed" in kinds("t7"))

print("\nALL PASS ✓" if all(res) else "\nSOME FAILED ✗")
sys.exit(0 if all(res) else 1)
