"""Tests for auto-merge eligibility, cancel window, abort, and merge execution.

    cd coxd && python3 test_automerge.py
(invented repos/PRs/emails only; no network calls.)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-automerge-")
os.environ["COXD_GIT_EMAIL"] = "bot-ci@example.invalid"

import automerge  # noqa: E402
import ci_triage  # noqa: E402
import intake  # noqa: E402
import landed  # noqa: E402
import notify  # noqa: E402
import registry  # noqa: E402
import store  # noqa: E402

res: list[bool] = []


def check(name: str, cond: bool) -> None:
    res.append(bool(cond))
    print(("PASS" if cond else "FAIL"), name)


def _cp(rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


BOT = "bot-ci@example.invalid"
OWN = [(BOT, BOT)]
SLUG = "acme/orbit-gadgets"
REPO = "orbit-gadgets"


class _FakeEnv:
    """Stubs for landed._run, landed._pr_facts, intake._open_deps, notify.notify_async."""

    def __init__(self) -> None:
        self.pr_views: dict[str, dict | None] = {}
        self.issue_bodies: dict[str, str | None] = {}
        self.ci_green: dict[str, bool] = {}
        self.commits: dict[str, list[tuple[str, str]]] = {}
        self.open_deps_result: bool | Exception = False
        self.merge_rc: int = 0
        self.merge_stderr: str = ""
        self.merge_calls: list[list[str]] = []
        self.pings: list[tuple] = []
        self._orig: dict = {}

    def install(self) -> None:
        self._orig = {
            "run": landed._run,
            "pr_facts": landed._pr_facts,
            "open_deps": intake._open_deps,
            "notify": notify.notify_async,
            "slug": ci_triage.repo_slug,
        }
        landed._run = self._run
        landed._pr_facts = self._pr_facts
        intake._open_deps = self._open_deps
        notify.notify_async = self._notify
        ci_triage.repo_slug = lambda rp: f"acme/{os.path.basename(str(rp))}" if rp else None

    def restore(self) -> None:
        landed._run = self._orig["run"]
        landed._pr_facts = self._orig["pr_facts"]
        intake._open_deps = self._orig["open_deps"]
        notify.notify_async = self._orig["notify"]
        ci_triage.repo_slug = self._orig["slug"]

    def _run(self, args: list[str], cwd: str | None = None) -> subprocess.CompletedProcess:
        if args[:3] == ["gh", "pr", "view"]:
            pr_num = args[3]
            payload = self.pr_views.get(pr_num)
            if payload is None:
                return _cp(1, stderr="pr view failed")
            return _cp(0, stdout=json.dumps(payload))
        if args[:3] == ["gh", "issue", "view"]:
            issue_num = args[3]
            body = self.issue_bodies.get(issue_num)
            if body is None:
                return _cp(1, stderr="issue view failed")
            return _cp(0, stdout=json.dumps({"body": body}))
        if args[:3] == ["gh", "pr", "merge"]:
            self.merge_calls.append(list(args))
            return _cp(self.merge_rc, stderr=self.merge_stderr)
        return _cp(1, stderr=f"unexpected command: {args}")

    def _pr_facts(self, pr_url: str, slug: str) -> tuple[bool, list[tuple[str, str]]]:
        n = pr_url.rstrip("/").rsplit("/", 1)[-1]
        return (self.ci_green.get(n, True), self.commits.get(n, OWN))

    def _open_deps(self, slug: str, body: str) -> bool:
        if isinstance(self.open_deps_result, Exception):
            raise self.open_deps_result
        return bool(self.open_deps_result)

    def _notify(self, *args, **kwargs) -> None:
        self.pings.append((args, kwargs))


def _make_pr_ready(
    tid: str,
    repo: str,
    pr_num: int,
    *,
    tier: str = "GREEN",
    reasons: list[str] | None = None,
    brief: str = "Add gadget helper",
) -> dict:
    store.create_task(tid, repo, brief, f"/tmp/wt-{tid}", repo_path=f"/tmp/{repo}")
    store.set_pr_url(tid, f"https://github.com/acme/{repo}/pull/{pr_num}")
    store.set_greenlight_tier(tid, tier, reasons or [])
    store.set_state(tid, "pr_ready")
    return store.get_task(tid)


def _clean_view(sha: str, files: list[str] | None = None, **extra) -> dict:
    d = {
        "mergeStateStatus": "CLEAN",
        "mergeable": "MERGEABLE",
        "headRefOid": sha,
        "files": [{"path": p} for p in (files if files is not None else ["src/app.py"])],
    }
    d.update(extra)
    return d


def _ev_kinds(tid: str) -> list[str]:
    return [e["kind"] for e in store.events(tid)]


env = _FakeEnv()
env.install()
try:
    # --- 1. Happy path --------------------------------------------------------
    registry.save(REPO, {
        "test": "pytest",
        "merge_level": "auto",
        "sacred_globs": [".env", "**/*secret*"],
    })
    sha1 = "a" * 40
    _make_pr_ready("am-happy", REPO, 4101)
    env.pr_views["4101"] = _clean_view(sha1)
    env.ci_green["4101"] = True

    t0 = 1_700_000_000.0
    automerge.sweep(now=t0)
    evs = store.events("am-happy")
    sched = [e for e in evs if e["kind"] == "automerge-scheduled"]
    check("happy: first sweep schedules once", len(sched) == 1)
    check("happy: scheduled payload has sha, deadline=now+600, window_s=600",
          sched[0]["data"]["sha"] == sha1
          and sched[0]["data"]["deadline"] == t0 + 600
          and sched[0]["data"]["window_s"] == 600)
    check("happy: first sweep pings once with PR URL",
          len(env.pings) == 1
          and env.pings[0][0][0] == "coxd: merging in 10 min"
          and "pull/4101" in env.pings[0][0][1])
    check("happy: first sweep does not merge", len(env.merge_calls) == 0)
    check("happy: window_deadline open",
          automerge.window_deadline(store.get_task("am-happy"), evs) == t0 + 600)

    # Mid-window sweep waits without merging or re-pinging
    automerge.sweep(now=t0 + 300)
    check("happy: mid-window waits (no merge, no extra ping)",
          len(env.merge_calls) == 0 and len(env.pings) == 1)

    # After deadline: merges once with --squash --match-head-commit <sha>
    automerge.sweep(now=t0 + 601)
    check("happy: after deadline merges once", len(env.merge_calls) == 1)
    cmd = env.merge_calls[0]
    check("happy: merge uses --squash and --match-head-commit without --auto/--admin",
          cmd == ["gh", "pr", "merge", "4101", "-R", SLUG,
                  "--squash", "--match-head-commit", sha1]
          and "--auto" not in cmd and "--admin" not in cmd)
    check("happy: automerge-merged event recorded", "automerge-merged" in _ev_kinds("am-happy"))
    check("happy: window closed after merge",
          automerge.window_deadline(store.get_task("am-happy"), store.events("am-happy")) is None)

    # Another sweep before cleanup does not re-schedule or re-merge
    automerge.sweep(now=t0 + 700)
    check("happy: does not double-merge before cleanup", len(env.merge_calls) == 1)
    store.set_state("am-happy", "landed", "merged as PR #4101")

    # --- 2. Not auto (manual and proposed) ------------------------------------
    for lvl, tid, pr_n in (("manual", "am-man", 4102), ("proposed", "am-prop", 4103)):
        rname = f"repo-{lvl}"
        registry.save(rname, {"test": "pytest", "merge_level": lvl})
        _make_pr_ready(tid, rname, pr_n)
        env.pr_views[str(pr_n)] = _clean_view("b" * 40)
    env.pings.clear()
    env.merge_calls.clear()
    automerge.sweep(now=t0)
    check("manual repo never schedules", "automerge-scheduled" not in _ev_kinds("am-man"))
    check("proposed repo never schedules", "automerge-scheduled" not in _ev_kinds("am-prop"))
    check("non-auto repos send no ping and no merge", not env.pings and not env.merge_calls)

    # --- 3. Not GREEN / CI red / BEHIND, DIRTY, BLOCKED, UNKNOWN --------------
    _make_pr_ready("am-amber-sz", REPO, 4104, tier="AMBER",
                   reasons=["large diff (9 files, +200/-10)"])
    env.pr_views["4104"] = _clean_view("c" * 40)

    _make_pr_ready("am-red", REPO, 4105, tier="RED", reasons=["1 high-severity finding(s)"])
    env.pr_views["4105"] = _clean_view("d" * 40)

    _make_pr_ready("am-ci-red", REPO, 4106, tier="GREEN")
    env.pr_views["4106"] = _clean_view("e" * 40)
    env.ci_green["4106"] = False

    for idx, st_val in enumerate(("BEHIND", "DIRTY", "BLOCKED", "UNKNOWN")):
        pr_n = 4107 + idx
        _make_pr_ready(f"am-st-{st_val}", REPO, pr_n, tier="GREEN")
        env.pr_views[str(pr_n)] = _clean_view(f"{idx}" * 40, mergeStateStatus=st_val)

    env.pings.clear()
    automerge.sweep(now=t0)
    for tid in ("am-amber-sz", "am-red", "am-ci-red",
                "am-st-BEHIND", "am-st-DIRTY", "am-st-BLOCKED", "am-st-UNKNOWN"):
        check(f"{tid} produces no schedule", "automerge-scheduled" not in _ev_kinds(tid))
        store.archive_task(tid)

    # --- 4. Migration rule (default, nested, custom dir, truncated list) ------
    _make_pr_ready("am-mig-1", REPO, 4111)
    env.pr_views["4111"] = _clean_view("1" * 40, files=["migrations/001_init.sql"])
    _make_pr_ready("am-mig-2", REPO, 4112)
    env.pr_views["4112"] = _clean_view("2" * 40, files=["db/migrations/002_add.sql"])
    _make_pr_ready("am-mig-trunc", REPO, 4113)
    env.pr_views["4113"] = _clean_view("3" * 40, files=[f"src/f{i}.py" for i in range(100)])

    custom_repo = "custom-mig-repo"
    registry.save(custom_repo, {
        "test": "pytest",
        "merge_level": "auto",
        "deploy": {"migration_dirs": ["schema/changes"]},
    })
    _make_pr_ready("am-mig-custom", custom_repo, 4114)
    env.pr_views["4114"] = _clean_view("4" * 40, files=["app/schema/changes/003.sql"])

    automerge.sweep(now=t0)
    for tid in ("am-mig-1", "am-mig-2", "am-mig-trunc", "am-mig-custom"):
        check(f"migration guard blocks {tid}", "automerge-scheduled" not in _ev_kinds(tid))
        store.archive_task(tid)

    # --- 5. Sacred rule (file glob and greenlight_reasons) --------------------
    sacred_repo = "sacred-gadgets"
    registry.save(sacred_repo, {
        "test": "pytest",
        "merge_level": "auto",
        "sacred_globs": ["auth/*", "**/*secret*"],
    })
    _make_pr_ready("am-sacred-glob", sacred_repo, 4115, tier="GREEN")
    env.pr_views["4115"] = _clean_view("5" * 40, files=["auth/tokens.py"])

    _make_pr_ready("am-sacred-reason", sacred_repo, 4116, tier="GREEN",
                   reasons=["touches sacred path(s): auth/tokens.py"])
    env.pr_views["4116"] = _clean_view("6" * 40, files=["src/readme.md"])

    automerge.sweep(now=t0)
    check("sacred glob blocks GREEN PR", "automerge-scheduled" not in _ev_kinds("am-sacred-glob"))
    check("sacred reason blocks GREEN PR",
          "automerge-scheduled" not in _ev_kinds("am-sacred-reason"))
    store.archive_task("am-sacred-glob")
    store.archive_task("am-sacred-reason")

    # --- 6. Depends on rule (open, lookup error, closed) ----------------------
    brief_open = "Ship feature\n\nGitHub issue: https://github.com/acme/orbit-gadgets/issues/501"
    _make_pr_ready("am-dep-open", REPO, 4120, brief=brief_open)
    env.pr_views["4120"] = _clean_view("7" * 40)
    env.issue_bodies["501"] = "Depends on #500"
    env.open_deps_result = True
    ok, _ = automerge.eligible(store.get_task("am-dep-open"), SLUG)
    check("depends-on: open dep waits", not ok)

    # Issue body lookup error (gh issue view fails)
    env.issue_bodies["501"] = None
    env.open_deps_result = False
    ok, _ = automerge.eligible(store.get_task("am-dep-open"), SLUG)
    check("depends-on: issue body lookup error waits", not ok)

    # intake._open_deps raises
    env.issue_bodies["501"] = "Depends on #500"
    env.open_deps_result = RuntimeError("gh failed")
    ok, _ = automerge.eligible(store.get_task("am-dep-open"), SLUG)
    check("depends-on: _open_deps exception waits", not ok)

    # Closed dependency -> eligible
    env.open_deps_result = False
    ok, _ = automerge.eligible(store.get_task("am-dep-open"), SLUG)
    check("depends-on: closed dep is eligible", ok)
    store.archive_task("am-dep-open")

    # --- 7. Cancel within window + no re-schedule for same sha ----------------
    sha_c1 = "8" * 40
    _make_pr_ready("am-cancel", REPO, 4121)
    env.pr_views["4121"] = _clean_view(sha_c1)
    env.pings.clear()
    env.merge_calls.clear()

    automerge.sweep(now=t0)
    check("cancel: scheduled before cancel", "automerge-scheduled" in _ev_kinds("am-cancel"))
    ok, _ = automerge.cancel("am-cancel")
    check("cancel: returns ok while window open", ok)
    check("cancel: automerge-cancelled event recorded with sha",
          any(e["kind"] == "automerge-cancelled" and e["data"].get("sha") == sha_c1
              for e in store.events("am-cancel")))
    check("cancel: task stays pr_ready", store.get_task("am-cancel")["state"] == "pr_ready")
    check("cancel: window_deadline is None after cancel",
          automerge.window_deadline(store.get_task("am-cancel"),
                                    store.events("am-cancel")) is None)

    # Advance past deadline: no merge, no re-schedule for same sha
    automerge.sweep(now=t0 + 700)
    check("cancel: past deadline does not merge", len(env.merge_calls) == 0)
    check("cancel: task still pr_ready", store.get_task("am-cancel")["state"] == "pr_ready")
    check("cancel: same sha not re-scheduled",
          sum(e["kind"] == "automerge-scheduled" for e in store.events("am-cancel")) == 1)

    # --- 8. New head sha after cancel schedules again -------------------------
    sha_c2 = "9" * 40
    env.pr_views["4121"] = _clean_view(sha_c2)
    automerge.sweep(now=t0 + 800)
    sched_ev = [e for e in store.events("am-cancel") if e["kind"] == "automerge-scheduled"]
    check("new head after cancel schedules again",
          len(sched_ev) == 2 and sched_ev[-1]["data"]["sha"] == sha_c2)
    store.archive_task("am-cancel")

    # --- 9. Cancel with no window returns error -------------------------------
    _make_pr_ready("am-nowin", REPO, 4122)
    ok_nw, err_nw = automerge.cancel("am-nowin")
    check("cancel with no window returns error", not ok_nw and bool(err_nw))
    ok_uk, err_uk = automerge.cancel("no-such-task")
    check("cancel on unknown task returns error", not ok_uk and bool(err_uk))
    store.archive_task("am-nowin")

    # --- 10. State changes during window (head sha changes or CI turns red) ---
    # 10a: head sha changes
    _make_pr_ready("am-chg-sha", REPO, 4123)
    env.pr_views["4123"] = _clean_view("a1" * 20)
    env.merge_calls.clear()
    automerge.sweep(now=t0)
    env.pr_views["4123"] = _clean_view("a2" * 20)
    automerge.sweep(now=t0 + 601)
    check("head sha changed during window -> aborted, no merge, stays pr_ready",
          "automerge-aborted" in _ev_kinds("am-chg-sha")
          and len(env.merge_calls) == 0
          and store.get_task("am-chg-sha")["state"] == "pr_ready")
    store.archive_task("am-chg-sha")

    # 10b: CI turns red during window
    _make_pr_ready("am-chg-ci", REPO, 4124)
    env.pr_views["4124"] = _clean_view("b1" * 20)
    env.ci_green["4124"] = True
    env.merge_calls.clear()
    automerge.sweep(now=t0)
    env.ci_green["4124"] = False
    automerge.sweep(now=t0 + 601)
    check("CI turned red during window -> aborted, no merge, stays pr_ready",
          "automerge-aborted" in _ev_kinds("am-chg-ci")
          and len(env.merge_calls) == 0
          and store.get_task("am-chg-ci")["state"] == "pr_ready")
    store.archive_task("am-chg-ci")

    # --- 11. Merge failure records automerge-failed and stays pr_ready --------
    _make_pr_ready("am-fail", REPO, 4125)
    env.pr_views["4125"] = _clean_view("f1" * 20)
    env.ci_green["4125"] = True
    env.merge_calls.clear()
    automerge.sweep(now=t0)
    env.merge_rc = 1
    env.merge_stderr = "Base branch policy prohibits the merge"
    automerge.sweep(now=t0 + 601)
    fail_evs = [e for e in store.events("am-fail") if e["kind"] == "automerge-failed"]
    check("merge failure records automerge-failed with error and stays pr_ready",
          len(fail_evs) == 1
          and "prohibits" in fail_evs[0]["data"].get("error", "")
          and store.get_task("am-fail")["state"] == "pr_ready"
          and len(env.merge_calls) == 1)
    # Next sweep does not re-schedule or retry the same failed sha
    automerge.sweep(now=t0 + 700)
    check("merge failure does not re-schedule same sha",
          sum(e["kind"] == "automerge-scheduled" for e in store.events("am-fail")) == 1
          and len(env.merge_calls) == 1)
    store.archive_task("am-fail")

    # --- 12. One merge per repo per pass --------------------------------------
    env.merge_rc = 0
    env.merge_stderr = ""
    env.merge_calls.clear()
    _make_pr_ready("am-one-a", REPO, 4126)
    _make_pr_ready("am-one-b", REPO, 4127)
    env.pr_views["4126"] = _clean_view("c1" * 20)
    env.pr_views["4127"] = _clean_view("c2" * 20)
    automerge.sweep(now=t0)
    automerge.sweep(now=t0 + 601)
    check("at most one merge per repo in a single sweep pass", len(env.merge_calls) == 1)

    # --- 13. Commit identity: non-coxd / empty commit list never schedules ----
    _make_pr_ready("am-human", REPO, 4131)
    env.pr_views["4131"] = _clean_view("f1" * 20)
    env.commits["4131"] = OWN + [("person@example.invalid", "person@example.invalid")]
    _make_pr_ready("am-nocommits", REPO, 4132)
    env.pr_views["4132"] = _clean_view("f2" * 20)
    env.commits["4132"] = []
    automerge.sweep(now=t0)
    check("non-coxd commit on PR -> not scheduled",
          "automerge-scheduled" not in _ev_kinds("am-human"))
    check("empty commit list -> not scheduled",
          "automerge-scheduled" not in _ev_kinds("am-nocommits"))
    # A person pushes after scheduling: deadline re-check aborts, no merge
    _make_pr_ready("am-push", REPO, 4133)
    env.pr_views["4133"] = _clean_view("f3" * 20)
    env.merge_calls.clear()
    automerge.sweep(now=t0)
    check("clean-commit PR scheduled", "automerge-scheduled" in _ev_kinds("am-push"))
    env.commits["4133"] = OWN + [("person@example.invalid", BOT)]
    automerge.sweep(now=t0 + 601)
    check("human commit pushed in window -> aborted, no merge",
          "automerge-aborted" in _ev_kinds("am-push")
          and not any(c[3] == "4133" for c in env.merge_calls))
    for tid in ("am-human", "am-nocommits", "am-push"):
        store.archive_task(tid)

    # --- 14. Invalid deadline fails closed -------------------------------------
    _make_pr_ready("am-baddl", REPO, 4134)
    env.pr_views["4134"] = _clean_view("f4" * 20)
    store.append_event("am-baddl", "automerge-scheduled", {"sha": "f4" * 20})
    env.merge_calls.clear()
    automerge.sweep(now=t0)
    check("missing deadline -> aborted, no merge",
          "automerge-aborted" in _ev_kinds("am-baddl")
          and not any(c[3] == "4134" for c in env.merge_calls))
    store.archive_task("am-baddl")

    # --- 15. cancel() racing the merge is serialized by the window lock --------
    _make_pr_ready("am-race", REPO, 4135)
    env.pr_views["4135"] = _clean_view("f5" * 20)
    automerge.sweep(now=t0)
    race: dict = {}
    orig_run = env._run

    def _run_with_cancel(args, cwd=None):
        if args[:3] == ["gh", "pr", "merge"]:
            import threading
            th = threading.Thread(target=lambda: race.update(r=automerge.cancel("am-race")))
            th.start()
            th.join(0.3)
            race["blocked_during_merge"] = th.is_alive()
            race["th"] = th
        return orig_run(args, cwd)

    landed._run = _run_with_cancel
    try:
        automerge.sweep(now=t0 + 601)
    finally:
        landed._run = orig_run
    race["th"].join(5)
    check("cancel during merge is blocked until merge finishes, then reports no window",
          race.get("blocked_during_merge") is True
          and race["r"][0] is False
          and "automerge-merged" in _ev_kinds("am-race")
          and "automerge-cancelled" not in _ev_kinds("am-race"))
finally:
    env.restore()

sys.exit(0 if all(res) else 1)
