"""Auto-rebase during ci-watching when a PR conflicts and CI checks do not start.

Standalone (temp local repos + a local bare "remote", no network, invented data):
    cd coxd && COXD_HOME=$(mktemp -d) python test_rebase_ci.py
"""
from __future__ import annotations

import asyncio
import gc
import json
import os
import subprocess
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-rb-ci-")
os.environ.pop("COXD_WORKER_USER", None)
os.environ.pop("COXD_NTFY_TOPIC", None)
os.environ.pop("COXD_TG_CHAT", None)
os.environ["GH_TOKEN"] = "fake-gh-ci"
os.environ["COXD_TG_TOKEN"] = "fake-tg-ci"
os.environ["COXD_GIT_NAME"] = "ci-test-bot"
os.environ["COXD_GIT_EMAIL"] = "ci-bot@example.test"
tempfile.tempdir = tempfile.mkdtemp(prefix="coxd-ci-tmp-")

try:
    import claude_agent_sdk  # noqa: F401
except ImportError:
    _sdk_stub = types.ModuleType("claude_agent_sdk")
    for _n in (
        "AssistantMessage",
        "ClaudeSDKClient",
        "RateLimitEvent",
        "TextBlock",
        "ToolUseBlock",
        "query",
    ):
        setattr(_sdk_stub, _n, type(_n, (), {}))
    for _n in ("ClaudeAgentOptions", "HookMatcher"):
        setattr(_sdk_stub, _n, type(_n, (), {"__init__": lambda self, **kw: None}))
    _sdk_stub.ResultMessage = type("ResultMessage", (), {"__init__": lambda self, **kw: None})
    sys.modules["claude_agent_sdk"] = _sdk_stub

try:
    import board  # noqa: F401
except ImportError:
    _board_stub = types.ModuleType("board")
    _board_stub.HUMAN_RESUME = "human-resume"
    sys.modules["board"] = _board_stub

import ci_triage  # noqa: E402
import gate  # noqa: E402
import loop  # noqa: E402
import notify  # noqa: E402
import rebase  # noqa: E402
import ship  # noqa: E402
import store  # noqa: E402

fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


BOT_WHO = ("ci-test-bot", "ci-bot@example.test")
FOREIGN_WHO = ("Avery Tester", "avery@example.test")


def git(cwd, *a, who=BOT_WHO):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": who[0],
        "GIT_AUTHOR_EMAIL": who[1],
        "GIT_COMMITTER_NAME": who[0],
        "GIT_COMMITTER_EMAIL": who[1],
    }
    return subprocess.run(
        ["git", *a], cwd=cwd, check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def commit(cwd, fname, text, who=BOT_WHO):
    (Path(cwd) / fname).write_text(text)
    git(cwd, "add", ".", who=who)
    git(cwd, "commit", "-q", "-m", f"edit {fname}", who=who)


def cp(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["gh"], returncode=rc, stdout=stdout, stderr=stderr)


# ---------------------------------------------------------------------------
# 1. pr_conflicting parsing
# ---------------------------------------------------------------------------
real_ci_run = ci_triage._run


def run_pr_conflicting_case(payload: str, rc: int = 0) -> bool:
    seen_args: list[list[str]] = []

    def fake_run(args: list[str], cwd: str | None = None):
        seen_args.append(args)
        return cp(rc, payload)

    ci_triage._run = fake_run
    try:
        res = ci_triage.pr_conflicting("42", "o/r")
    finally:
        ci_triage._run = real_ci_run
    check(
        f"pr_conflicting command shape ({payload[:16]!r}, rc={rc})",
        seen_args == [["gh", "pr", "view", "42", "-R", "o/r", "--json",
                       "mergeable,mergeStateStatus"]],
    )
    return res


check("pr_conflicting: CONFLICTING -> True",
      run_pr_conflicting_case(json.dumps({"mergeable": "CONFLICTING",
                                          "mergeStateStatus": "CLEAN"})))
check("pr_conflicting: DIRTY -> True",
      run_pr_conflicting_case(json.dumps({"mergeable": "UNKNOWN",
                                          "mergeStateStatus": "DIRTY"})))
check("pr_conflicting: MERGEABLE -> False",
      not run_pr_conflicting_case(json.dumps({"mergeable": "MERGEABLE",
                                              "mergeStateStatus": "CLEAN"})))
check("pr_conflicting: UNKNOWN -> False",
      not run_pr_conflicting_case(json.dumps({"mergeable": "UNKNOWN",
                                              "mergeStateStatus": "UNKNOWN"})))
check("pr_conflicting: malformed JSON -> False",
      not run_pr_conflicting_case("{not-json"))
check("pr_conflicting: non-dict JSON -> False",
      not run_pr_conflicting_case("[]"))
check("pr_conflicting: gh error -> False",
      not run_pr_conflicting_case(json.dumps({"mergeable": "CONFLICTING"}), rc=1))

# ---------------------------------------------------------------------------
# 2. _wait_for_resolution early exit & watch_and_triage outcomes
# ---------------------------------------------------------------------------
real_sleep = ci_triage.time.sleep
real_max_wait = ci_triage._MAX_WAIT_S
real_poll_interval = ci_triage._POLL_INTERVAL_S


def run_watch_case(
    pr_view_result: subprocess.CompletedProcess,
    checks_stdout: str = "[]",
    detect_conflict: bool = True,
):
    sleeps: list[float] = []
    gh_calls: list[list[str]] = []

    def fake_run(args: list[str], cwd: str | None = None):
        gh_calls.append(args)
        if args[:3] == ["gh", "pr", "checks"]:
            return cp(0, checks_stdout)
        if args[:3] == ["gh", "pr", "view"]:
            return pr_view_result
        return cp(1, "")

    ci_triage._run = fake_run
    ci_triage.time.sleep = lambda s: sleeps.append(s)
    ci_triage._MAX_WAIT_S = 0.05
    ci_triage._POLL_INTERVAL_S = 0.01
    try:
        out = ci_triage.watch_and_triage(
            "https://github.com/o/r/pull/101",
            "o/r",
            Path("."),
            detect_conflict=detect_conflict,
        )
    finally:
        ci_triage._run = real_ci_run
        ci_triage.time.sleep = real_sleep
        ci_triage._MAX_WAIT_S = real_max_wait
        ci_triage._POLL_INTERVAL_S = real_poll_interval
    return out, sleeps, gh_calls


out_c, sleeps_c, _ = run_watch_case(
    cp(0, json.dumps({"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}))
)
check("watch_and_triage: CONFLICTING exits early without sleeping",
      out_c == ("conflict", "pr-conflicting") and len(sleeps_c) == 0)

out_d, sleeps_d, _ = run_watch_case(
    cp(0, json.dumps({"mergeable": "UNKNOWN", "mergeStateStatus": "DIRTY"}))
)
check("watch_and_triage: DIRTY exits early without sleeping",
      out_d == ("conflict", "pr-conflicting") and len(sleeps_d) == 0)

out_m, _, _ = run_watch_case(
    cp(0, json.dumps({"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}))
)
check("watch_and_triage: MERGEABLE with no checks -> needs_human/ci-checks-unavailable",
      out_m == ("needs_human", "ci-checks-unavailable"))

out_e, _, _ = run_watch_case(cp(1, "", "gh failed"))
check("watch_and_triage: gh error with no checks -> needs_human/ci-checks-unavailable",
      out_e == ("needs_human", "ci-checks-unavailable"))

# Conflict appearing on a later poll still exits early after that poll.
poll_views = iter([
    cp(0, json.dumps({"mergeable": "UNKNOWN", "mergeStateStatus": "UNKNOWN"})),
    cp(0, json.dumps({"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"})),
    cp(0, json.dumps({"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"})),
])
late_sleeps: list[float] = []


def fake_late_conflict(args: list[str], cwd: str | None = None):
    if args[:3] == ["gh", "pr", "checks"]:
        return cp(0, "[]")
    if args[:3] == ["gh", "pr", "view"]:
        return next(poll_views)
    return cp(1, "")


ci_triage._run = fake_late_conflict
ci_triage.time.sleep = lambda s: late_sleeps.append(s)
ci_triage._MAX_WAIT_S = 60.0
ci_triage._POLL_INTERVAL_S = 1.0
try:
    out_late = ci_triage.watch_and_triage("https://github.com/o/r/pull/102", "o/r", Path("."))
finally:
    ci_triage._run = real_ci_run
    ci_triage.time.sleep = real_sleep
    ci_triage._MAX_WAIT_S = real_max_wait
    ci_triage._POLL_INTERVAL_S = real_poll_interval
check("watch_and_triage: late conflict exits on second poll (1 sleep)",
      out_late == ("conflict", "pr-conflicting") and len(late_sleeps) == 1)

# detect_conflict=False skips pr_conflicting during polling and checks once after the loop.
out_post_c, sleeps_post_c, calls_post_c = run_watch_case(
    cp(0, json.dumps({"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"})),
    detect_conflict=False,
)
view_calls_post_c = [c for c in calls_post_c if c[:3] == ["gh", "pr", "view"]]
check("watch_and_triage (detect_conflict=False): CONFLICTING -> pr-conflicting-after-rebase",
      out_post_c == ("conflict", "pr-conflicting-after-rebase")
      and len(sleeps_post_c) >= 1
      and len(view_calls_post_c) == 1)

out_post_m, sleeps_post_m, calls_post_m = run_watch_case(
    cp(0, json.dumps({"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"})),
    detect_conflict=False,
)
view_calls_post_m = [c for c in calls_post_m if c[:3] == ["gh", "pr", "view"]]
check("watch_and_triage (detect_conflict=False): MERGEABLE -> ci-checks-unavailable",
      out_post_m == ("needs_human", "ci-checks-unavailable")
      and len(sleeps_post_m) >= 1
      and len(view_calls_post_m) == 1)

out_post_e, sleeps_post_e, calls_post_e = run_watch_case(
    cp(1, "", "gh failed"),
    detect_conflict=False,
)
view_calls_post_e = [c for c in calls_post_e if c[:3] == ["gh", "pr", "view"]]
check("watch_and_triage (detect_conflict=False): gh error -> ci-checks-unavailable",
      out_post_e == ("needs_human", "ci-checks-unavailable")
      and len(sleeps_post_e) >= 1
      and len(view_calls_post_e) == 1)

# ---------------------------------------------------------------------------
# 3. Local git repo + bare remote fixtures for rebase_ci_watching & _ship_tail
# ---------------------------------------------------------------------------
root = Path(tempfile.mkdtemp(prefix="coxd-ci-rbrepo-"))
remote = root / "remote.git"
git(root, "init", "-q", "--bare", "-b", "main", str(remote))
git(remote, "config", "receive.denyNonFastForwards", "false")
repo = root / "repo"
git(root, "clone", "-q", str(remote), str(repo))
git(repo, "checkout", "-q", "-b", "main")
commit(repo, "shared.txt", "base\n")
commit(repo, "other.txt", "base\n")
git(repo, "push", "-q", "-u", "origin", "main")


def make_task(tid: str, fname: str, text: str, pr_num: int, who=BOT_WHO) -> Path:
    wt = root / "wt" / tid
    git(repo, "worktree", "add", "-q", "-b", f"coxd/{tid}", str(wt), "origin/main")
    commit(wt, fname, text, who=who)
    git(repo, "push", "-q", "origin", f"coxd/{tid}")
    git(repo, "fetch", "-q")
    store.create_task(tid, "ci-rb-repo", "test brief", str(wt), repo_path=str(repo))
    store.set_session(tid, f"sess-{tid}")
    store.set_pr_url(tid, f"https://github.com/o/r/pull/{pr_num}")
    store.set_state(tid, "ci-watching")
    return wt


wt_clean = make_task("task-ci-1", "feat1.txt", "clean change\n", 201)
wt_conf = make_task("task-ci-2", "shared.txt", "branch conflict\n", 202)
wt_foreign = make_task("task-ci-3", "feat3.txt", "foreign change\n", 203, who=FOREIGN_WHO)
wt_gate_red = make_task("task-ci-4", "feat4.txt", "gate red change\n", 204)
wt_clean_loop = make_task("task-ci-5", "feat5.txt", "loop clean\n", 205)
wt_conf_loop = make_task("task-ci-6", "shared.txt", "loop conflict\n", 206)
wt_no_checks = make_task("task-ci-7", "feat7.txt", "no checks\n", 207)
wt_foreign_loop = make_task("task-ci-8", "feat8.txt", "foreign loop\n", 208, who=FOREIGN_WHO)
wt_cap = make_task("task-ci-9", "feat9.txt", "cap loop\n", 209)
wt_cas = make_task("task-ci-10", "feat10.txt", "cas check\n", 210)
wt_mid_cas = make_task("task-ci-11", "feat11.txt", "mid cas check\n", 211)
wt_pii = make_task("task-ci-12", "feat12.txt", "pii check\n", 212)
wt_noid = make_task("task-ci-13", "feat13.txt", "no id check\n", 213)
wt_post_rb_conf = make_task("task-ci-14", "feat14.txt", "post rebase conflict\n", 214)
wt_mc = make_task("task-ci-15", "shared.txt", "merge conflict loop\n", 215)
wt_unavail = make_task("task-ci-16", "shared.txt", "checks unavailable conflict\n", 216)

# Advance origin/main so every branch above is behind (and shared.txt conflicts).
commit(repo, "shared.txt", "upstream change\n")
git(repo, "push", "-q", "origin", "main")
target_sha = git(repo, "rev-parse", "origin/main")

# Stub external dependencies cleanly.
notify.notify_async = lambda *a, **k: None
ci_triage.repo_slug = lambda p: "o/r"
rebase.ci_triage.repo_slug = lambda p: "o/r"

gate_ok = {"v": True}
gate_calls: list[str] = []
pii_calls: list[str] = []


def fake_gate(wt, entry, path="full"):
    gate_calls.append(str(wt))
    return {"passed": gate_ok["v"], "failing": None if gate_ok["v"] else "test", "steps": {}}


def fake_pii(tid, t, rp, branch, wt, ctx=None):
    pii_calls.append(tid)
    if ctx is not None:
        ctx["sha"] = git(rp, "rev-parse", f"refs/heads/{branch}")
    return None


gate.run_gate = fake_gate
ship._pii_gate = fake_pii

pushes: list[list[str]] = []
real_sub_run = subprocess.run


def spy_run(cmd, *a, **k):
    if isinstance(cmd, list) and cmd[:2] == ["git", "push"]:
        pushes.append(cmd)
    return real_sub_run(cmd, *a, **k)


rebase.subprocess.run = spy_run


def remote_sha(tid: str) -> str:
    return git(remote, "rev-parse", f"refs/heads/coxd/{tid}")


def kinds(tid: str) -> list[str]:
    return [e["kind"] for e in store.events(tid)]


# ---------------------------------------------------------------------------
# 4. rebase_ci_watching: clean rebase + once-per-target-sha
# ---------------------------------------------------------------------------
before_1 = remote_sha("task-ci-1")
pushes.clear()
res_1 = rebase.rebase_ci_watching("task-ci-1")
ev_1 = [e for e in store.events("task-ci-1") if e["kind"] == "rebased"]
t1 = store.get_task("task-ci-1")
check("clean ci-watching rebase: outcome rebased, rebased event recorded",
      res_1 == "rebased" and len(ev_1) == 1 and ev_1[0]["data"]["target_sha"] == target_sha)
check("clean ci-watching rebase: state restored to ci-watching",
      t1["state"] == "ci-watching" and t1["reason"] is None)
check("clean ci-watching rebase: pushed with --force-with-lease",
      len(pushes) == 1
      and pushes[0][2].startswith("--force-with-lease=refs/heads/coxd/task-ci-1:")
      and pushes[0][-1].endswith(":refs/heads/coxd/task-ci-1")
      and "--force" not in pushes[0])
check("clean ci-watching rebase: remote branch contains origin/main",
      git(repo, "merge-base", "--is-ancestor", "origin/main", "refs/heads/coxd/task-ci-1") == ""
      and remote_sha("task-ci-1") != before_1)

# Second call for same target_sha -> no-op
events_before = len(store.events("task-ci-1"))
pushes.clear()
res_1_again = rebase.rebase_ci_watching("task-ci-1")
check("once per target sha: second call does not re-attempt",
      res_1_again == rebase.ALREADY_TRIED
      and len(store.events("task-ci-1")) == events_before and not pushes)

# ---------------------------------------------------------------------------
# 5. rebase_ci_watching: real file conflict
# ---------------------------------------------------------------------------
before_2 = remote_sha("task-ci-2")
pushes.clear()
res_2 = rebase.rebase_ci_watching("task-ci-2")
t2 = store.get_task("task-ci-2")
resume_evs_2 = [e for e in store.events("task-ci-2") if e["kind"] == "resume-request"]
check("conflict ci-watching: outcome rebase-conflict, queued/human-resume with note",
      res_2 == "rebase-conflict"
      and t2["state"] == "queued" and t2["reason"] == "human-resume"
      and "rebase-conflict" in kinds("task-ci-2")
      and len(resume_evs_2) == 1
      and "resolve the conflicts" in resume_evs_2[0]["data"]["note"]
      and git(wt_conf, "status", "--porcelain") == ""
      and remote_sha("task-ci-2") == before_2
      and not pushes)

# ---------------------------------------------------------------------------
# 6. rebase_ci_watching: foreign commits + state restored
# ---------------------------------------------------------------------------
before_3 = remote_sha("task-ci-3")
pushes.clear()
res_3 = rebase.rebase_ci_watching("task-ci-3")
t3 = store.get_task("task-ci-3")
sk_3 = [e for e in store.events("task-ci-3") if e["kind"] == "rebase-skipped"]
check("foreign commits: rebase-skipped, no push, state restored to ci-watching",
      res_3 == "rebase-skipped"
      and len(sk_3) == 1 and sk_3[0]["data"]["reason"] == "foreign commits"
      and remote_sha("task-ci-3") == before_3 and not pushes
      and t3["state"] == "ci-watching" and t3["reason"] is None)

# ---------------------------------------------------------------------------
# 7. State CAS protection (another writer wins before or during rebase)
# ---------------------------------------------------------------------------
store.set_state("task-ci-10", "queued", "human-resume")
pushes.clear()
res_10 = rebase.rebase_ci_watching("task-ci-10")
check("claim refuses when another writer already changed state",
      res_10 is None and store.get_task("task-ci-10")["state"] == "queued" and not pushes)

# Mid-rebase state change by another writer: finally CAS must not clobber it.
real_rebase_task = rebase.rebase_task


def clobbering_rebase_task(t, slug, target, sha, who):
    store.set_state(t["id"], "queued", "human-resume")
    return "rebase-skipped"


rebase.rebase_task = clobbering_rebase_task
try:
    rebase.rebase_ci_watching("task-ci-11")
finally:
    rebase.rebase_task = real_rebase_task
t11 = store.get_task("task-ci-11")
check("finally CAS restore refuses after concurrent writer changed state",
      t11["state"] == "queued" and t11["reason"] == "human-resume")

# No identity -> rebase_ci_watching returns None, leaves state at ci-watching, no push
real_identity = rebase.identity
pushes.clear()
rebase.identity = lambda p: None
try:
    res_13 = rebase.rebase_ci_watching("task-ci-13")
finally:
    rebase.identity = real_identity
t13 = store.get_task("task-ci-13")
check("no identity: returns None, state stays ci-watching, no push",
      res_13 is None and t13["state"] == "ci-watching" and not pushes)

# ---------------------------------------------------------------------------
# 8. loop._ship_tail integration
# ---------------------------------------------------------------------------
real_ship = ship.ship


def run_ship_tail(tid: str, wt: Path, pr_num: int):
    # Collect unclosed sqlite3.Connection refcycles from prior store calls (Python 3.14).
    gc.collect()
    url = f"https://github.com/o/r/pull/{pr_num}"

    def fake_ship(task_id: str):
        store.set_pr_url(task_id, url)
        return ("pr", url)

    def emit(kind: str, data: dict):
        store.append_event(tid, kind, data)

    ship.ship = fake_ship
    try:
        return asyncio.run(loop._ship_tail(tid, wt, emit))
    finally:
        ship.ship = real_ship


# 8a. Clean rebase during _ship_tail -> watch_and_triage runs once more -> pr_ready
pushes.clear()
watch_n = {"c": 0}
real_watch = ci_triage.watch_and_triage
real_pr_conflicting = ci_triage.pr_conflicting


def watch_conflict_then_green(pr_url, slug, wt, detect_conflict=True, on_event=None):
    watch_n["c"] += 1
    if watch_n["c"] == 1:
        return ("conflict", "pr-conflicting")
    return ("green", "all checks passed")


ci_triage.watch_and_triage = watch_conflict_then_green
try:
    st_5 = run_ship_tail("task-ci-5", wt_clean_loop, 205)
finally:
    ci_triage.watch_and_triage = real_watch
t5 = store.get_task("task-ci-5")
rb_evs_5 = [e for e in store.events("task-ci-5") if e["kind"] == "ci-rebase"]
check("_ship_tail clean rebase: watches twice, emits ci-rebase, ends pr_ready",
      st_5 == "pr_ready" and t5["state"] == "pr_ready"
      and watch_n["c"] == 2 and len(pushes) == 1
      and len(rb_evs_5) == 1 and rb_evs_5[0]["data"]["outcome"] == "rebased")

# 8b. Real conflict during _ship_tail -> queued/human-resume, _terminal not called
pushes.clear()
ci_triage.watch_and_triage = lambda u, s, w, *a, **k: ("conflict", "pr-conflicting")
try:
    st_6 = run_ship_tail("task-ci-6", wt_conf_loop, 206)
finally:
    ci_triage.watch_and_triage = real_watch
t6 = store.get_task("task-ci-6")
rb_evs_6 = [e for e in store.events("task-ci-6") if e["kind"] == "ci-rebase"]
check("_ship_tail conflict: returns queued/human-resume without overwriting state",
      st_6 == "queued" and t6["state"] == "queued" and t6["reason"] == "human-resume"
      and len(rb_evs_6) == 1 and rb_evs_6[0]["data"]["outcome"] == "rebase-conflict"
      and not pushes)

# 8c. Gate-red during _ship_tail -> keeps needs_human/gate-red (not overwritten)
gate_ok["v"] = False
ci_triage.watch_and_triage = lambda u, s, w, *a, **k: ("conflict", "pr-conflicting")
try:
    st_4 = run_ship_tail("task-ci-4", wt_gate_red, 204)
finally:
    gate_ok["v"] = True
    ci_triage.watch_and_triage = real_watch
t4 = store.get_task("task-ci-4")
check("_ship_tail gate-red: preserves needs_human/gate-red",
      st_4 == "needs_human" and t4["state"] == "needs_human" and t4["reason"] == "gate-red")

# 8c-ii. PII block during _ship_tail -> keeps needs_human/pii-block (not overwritten)
ship._pii_gate = lambda tid, t, rp, branch, wt, ctx=None: "pii-block"
ci_triage.watch_and_triage = lambda u, s, w, *a, **k: ("conflict", "pr-conflicting")
try:
    st_12 = run_ship_tail("task-ci-12", wt_pii, 212)
finally:
    ship._pii_gate = fake_pii
    ci_triage.watch_and_triage = real_watch
t12 = store.get_task("task-ci-12")
check("_ship_tail pii-block: preserves needs_human/pii-block",
      st_12 == "needs_human" and t12["state"] == "needs_human" and t12["reason"] == "pii-block")

# 8d. Clean PR with no checks (MERGEABLE) -> needs_human/ci-checks-unavailable, rebase never called
rebase_called = {"n": 0}


def spy_rebase_task(*a, **k):
    rebase_called["n"] += 1
    return real_rebase_task(*a, **k)


rebase.rebase_task = spy_rebase_task
ci_triage._run = lambda args, cwd=None: (
    cp(0, "[]") if args[:3] == ["gh", "pr", "checks"]
    else cp(0, json.dumps({"mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN"}))
)
ci_triage.time.sleep = lambda s: None
ci_triage._MAX_WAIT_S = 0.02
ci_triage._POLL_INTERVAL_S = 0.01
try:
    st_7 = run_ship_tail("task-ci-7", wt_no_checks, 207)
finally:
    rebase.rebase_task = real_rebase_task
    ci_triage._run = real_ci_run
    ci_triage.time.sleep = real_sleep
    ci_triage._MAX_WAIT_S = real_max_wait
    ci_triage._POLL_INTERVAL_S = real_poll_interval
t7 = store.get_task("task-ci-7")
check("_ship_tail clean no checks: needs_human/ci-checks-unavailable, rebase_task never called",
      st_7 == "needs_human" and t7["state"] == "needs_human"
      and t7["reason"] == "ci-red: ci-checks-unavailable"
      and rebase_called["n"] == 0)

# 8e. Foreign commits in _ship_tail -> rebase-skipped, no push, loop stops with needs_human
pushes.clear()
ci_triage.watch_and_triage = lambda u, s, w, *a, **k: ("conflict", "pr-conflicting")
try:
    st_8 = run_ship_tail("task-ci-8", wt_foreign_loop, 208)
finally:
    ci_triage.watch_and_triage = real_watch
t8 = store.get_task("task-ci-8")
sk_8 = [e for e in store.events("task-ci-8") if e["kind"] == "rebase-skipped"]
check("_ship_tail foreign commits: rebase-skipped, no push, stops needs_human",
      st_8 == "needs_human" and t8["state"] == "needs_human"
      and t8["reason"] == "ci-red: pr-conflicting"
      and len(sk_8) == 1 and sk_8[0]["data"]["reason"] == "foreign commits"
      and not pushes)

# 8f. Only one rebase loop allowed even if second watch_and_triage still sees conflict
watch_cap_n = {"c": 0}
rb_cap_n = {"c": 0}
real_rebase_ci = rebase.rebase_ci_watching


def counting_rebase_ci(tid: str):
    rb_cap_n["c"] += 1
    return real_rebase_ci(tid)


def always_conflict(pr_url, slug, wt, detect_conflict=True, on_event=None):
    watch_cap_n["c"] += 1
    return ("conflict", "pr-conflicting")


rebase.rebase_ci_watching = counting_rebase_ci
ci_triage.watch_and_triage = always_conflict
try:
    st_9 = run_ship_tail("task-ci-9", wt_cap, 209)
finally:
    rebase.rebase_ci_watching = real_rebase_ci
    ci_triage.watch_and_triage = real_watch
t9 = store.get_task("task-ci-9")
check("_ship_tail caps rebase loop to one attempt",
      st_9 == "needs_human" and t9["state"] == "needs_human"
      and rb_cap_n["c"] == 1 and watch_cap_n["c"] == 2)

# 8g. Post-rebase PR still conflicting with no checks -> needs_human/pr-conflicting-after-rebase
pushes.clear()
rb_after_n = {"c": 0}
watch_after_args: list[bool] = []


def spy_rebase_after(tid: str):
    rb_after_n["c"] += 1
    return real_rebase_ci(tid)


def spy_watch_after(pr_url, slug, wt, detect_conflict=True, on_event=None):
    watch_after_args.append(detect_conflict)
    return real_watch(pr_url, slug, wt, detect_conflict)


rebase.rebase_ci_watching = spy_rebase_after
ci_triage.watch_and_triage = spy_watch_after
ci_triage._run = lambda args, cwd=None: (
    cp(0, "[]") if args[:3] == ["gh", "pr", "checks"]
    else cp(0, json.dumps({"mergeable": "CONFLICTING", "mergeStateStatus": "DIRTY"}))
)
ci_triage.time.sleep = lambda s: None
ci_triage._MAX_WAIT_S = 0.02
ci_triage._POLL_INTERVAL_S = 0.01
try:
    st_14 = run_ship_tail("task-ci-14", wt_post_rb_conf, 214)
finally:
    rebase.rebase_ci_watching = real_rebase_ci
    ci_triage.watch_and_triage = real_watch
    ci_triage._run = real_ci_run
    ci_triage.time.sleep = real_sleep
    ci_triage._MAX_WAIT_S = real_max_wait
    ci_triage._POLL_INTERVAL_S = real_poll_interval
t14 = store.get_task("task-ci-14")
check("_ship_tail post-rebase conflict: needs_human/merge-conflict, 1 rebase",
      st_14 == "needs_human" and t14["state"] == "needs_human"
      and t14["reason"] == "merge-conflict"
      and rb_after_n["c"] == 1
      and watch_after_args == [True, False]
      and len(pushes) == 1)

# 9. Conflict while CI-watching: one resume carrying the note (lockfile advice), then a
# second conflict on the same target commit stops as merge-conflict (no second resume).
pushes.clear()
ci_triage.watch_and_triage = lambda u, s, w, d=True, *a, **k: ("conflict", "pr-conflicting")
try:
    st_15a = run_ship_tail("task-ci-15", wt_mc, 215)
    resumes_15a = [e for e in store.events("task-ci-15") if e["kind"] == "resume-request"]
    # the worker "resumed" but the PR still conflicts: back to ci-watching, same target sha
    store.set_state("task-ci-15", "ci-watching")
    st_15b = run_ship_tail("task-ci-15", wt_mc, 215)
finally:
    ci_triage.watch_and_triage = real_watch
resumes_15b = [e for e in store.events("task-ci-15") if e["kind"] == "resume-request"]
t15 = store.get_task("task-ci-15")
check("conflict while ci-watching: first time -> exactly one resume with lockfile note",
      st_15a == "queued" and len(resumes_15a) == 1
      and "lockfile" in resumes_15a[0]["data"]["note"]
      and "origin/main" in resumes_15a[0]["data"]["note"])
check("conflict again on same target commit -> needs_human/merge-conflict, no 2nd resume",
      st_15b == "needs_human" and t15["state"] == "needs_human"
      and t15["reason"] == "merge-conflict" and len(resumes_15b) == 1)

# 10. ci-checks-unavailable but the PR is conflicting -> same single attempt
ci_triage.watch_and_triage = lambda u, s, w, d=True, *a, **k: (
    "needs_human", "ci-checks-unavailable")
ci_triage.pr_conflicting = lambda n, s: True
try:
    st_16 = run_ship_tail("task-ci-16", wt_unavail, 216)
finally:
    ci_triage.watch_and_triage = real_watch
    ci_triage.pr_conflicting = real_pr_conflicting
resumes_16 = [e for e in store.events("task-ci-16") if e["kind"] == "resume-request"]
check("ci-checks-unavailable + conflicting PR -> one resume attempt",
      st_16 == "queued" and len(resumes_16) == 1)

# 11. A new target-branch commit allows a new attempt
commit(repo, "other.txt", "another upstream change\n")
git(repo, "push", "-q", "origin", "main")
store.set_state("task-ci-15", "ci-watching")
ci_triage.watch_and_triage = lambda u, s, w, d=True, *a, **k: ("conflict", "pr-conflicting")
try:
    st_15c = run_ship_tail("task-ci-15", wt_mc, 215)
finally:
    ci_triage.watch_and_triage = real_watch
resumes_15c = [e for e in store.events("task-ci-15") if e["kind"] == "resume-request"]
check("new target commit -> a fresh attempt is allowed",
      st_15c == "queued" and len(resumes_15c) == 2)

print("OK" if not fails else f"{fails} FAILED")
raise SystemExit(1 if fails else 0)
