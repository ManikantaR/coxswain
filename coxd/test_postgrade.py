"""Tests for the 7-day post-landing grade (reverted / follow-up-fix / clean).

    cd coxd && .venv/bin/python test_postgrade.py
(invented repos/PRs only; no network calls: the postgrade fetchers are replaced by a fake
git log.)
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-postgrade-")

import ci_triage  # noqa: E402
import postgrade  # noqa: E402
import registry  # noqa: E402
import store  # noqa: E402

res: list[bool] = []


def check(name: str, cond: bool) -> None:
    res.append(bool(cond))
    print(("PASS" if cond else "FAIL"), name)


SLUG = "acme/acme-lanterns"
REPO = "acme-lanterns"
PR, ISSUE = 9001, 9002
MERGE_SHA = "a" * 40
DAY = 86400
NOW = 1_800_000_000.0
LANDED = NOW - 8 * DAY

pings: list[tuple] = []
postgrade.notify.notify_async = lambda title, body, prio="default": pings.append(title)
ci_triage.repo_slug = lambda p: SLUG

fake = {"commits": [], "files": {}, "reopened": [], "fail": False, "calls": 0}


def _boom():
    if fake["fail"]:
        raise postgrade.GhError("boom")


def f_pr(slug, n):
    _boom()
    return MERGE_SHA, ["src/a.py"]


def f_commits(slug, since, until):
    _boom()
    fake["calls"] += 1
    return [dict(c) for c in fake["commits"]]


def f_files(slug, sha):
    _boom()
    return fake["files"].get(sha, [])


def f_reopened(slug, issue):
    _boom()
    return list(fake["reopened"])


postgrade.fetch_pr = f_pr
postgrade.fetch_commits = f_commits
postgrade.fetch_commit_files = f_files
postgrade.fetch_reopened = f_reopened


def setup(tid: str, landed_at: float = LANDED, level: str = "manual", streak: int = 3):
    fake.update(commits=[], files={}, reopened=[], fail=False)
    registry.save(REPO, {"merge_level": level})
    store.create_task(tid, REPO, f"GitHub issue: https://github.com/{SLUG}/issues/{ISSUE}\nbody",
                      "/tmp/wt", repo_path="/tmp/repo")
    store.set_pr_url(tid, f"https://github.com/{SLUG}/pull/{PR}")
    store.set_state(tid, "landed", "merged")
    with store._conn() as c:  # pin the landed event's timestamp
        c.execute("UPDATE events SET ts=? WHERE task_id=? AND kind='state' "
                  "AND data LIKE '%landed%'", (landed_at, tid))
    store.reset_streak(REPO)
    for i in range(streak):
        store.create_task(f"s{tid}{i}", REPO, "b", "/tmp/wt")
        store.record_merge(REPO, True, task_id=f"s{tid}{i}")
    pings.clear()


def grade_of(tid: str):
    t = store.get_task(tid)
    return t["post_grade"], t["post_grade_reason"]


def n_events(tid: str) -> int:
    return sum(1 for e in store.events(tid) if e["kind"] == "post-landing-grade")


# revert -------------------------------------------------------------------------------
setup("t-revert", level="proposed")
fake["commits"] = [{"sha": "b" * 40, "message": f'Revert "Add lamps (#{PR})" (#9100)\n\nbody'}]
check("sweep grades one task", postgrade.sweep(NOW) == 1)
g, why = grade_of("t-revert")
check("revert -> reverted", g == "reverted")
check("reason recorded on task", "bbbbbbb" in (why or ""))
check("streak reset on revert", store.get_clean_streak(REPO) == 0)
check("proposal withdrawn", registry.merge_level(REPO) == "manual")
ev = [e for e in store.events("t-revert") if e["kind"] == "post-landing-grade"]
check("event carries grade, reason, streak_reset",
      len(ev) == 1 and ev[0]["data"]["grade"] == "reverted"
      and ev[0]["data"]["reason"] == why and ev[0]["data"]["streak_reset"] is True)
check("non-clean grade notifies", len(pings) == 1)

# "This reverts commit <merge sha>" body ------------------------------------------------
setup("t-revert-body")
body = f"Back out lamps\n\nThis reverts commit {MERGE_SHA}."
fake["commits"] = [{"sha": "c" * 40, "message": body}]
postgrade.sweep(NOW)
check("body 'This reverts commit' -> reverted", grade_of("t-revert-body")[0] == "reverted")

# revert of a different PR is not ours --------------------------------------------------
setup("t-revert-other")
fake["commits"] = [{"sha": "d" * 40, "message": 'Revert "Add fans (#7777)"'}]
postgrade.sweep(NOW)
check("revert of another PR -> clean", grade_of("t-revert-other")[0] == "clean")

# follow-up fix ------------------------------------------------------------------------
setup("t-fix")
fake["commits"] = [{"sha": "e" * 40, "message": f"Fix lamp bug (#{PR} follow-up)"}]
fake["files"] = {"e" * 40: ["src/a.py", "README.md"]}
postgrade.sweep(NOW)
g, why = grade_of("t-fix")
check("follow-up fix -> follow-up-fix", g == "follow-up-fix" and "src/a.py" in why)
check("streak reset on follow-up fix", store.get_clean_streak(REPO) == 0)

setup("t-fix-issue")
fake["commits"] = [{"sha": "f" * 40, "message": f"Fix flicker, refs #{ISSUE}"}]
fake["files"] = {"f" * 40: ["src/a.py"]}
postgrade.sweep(NOW)
check("follow-up referencing the issue -> follow-up-fix",
      grade_of("t-fix-issue")[0] == "follow-up-fix")

# unrelated commits are clean ----------------------------------------------------------
setup("t-clean-files")
fake["commits"] = [{"sha": "1" * 40, "message": f"Docs tweak (#{PR})"}]
fake["files"] = {"1" * 40: ["docs/x.md"]}
postgrade.sweep(NOW)
check("references PR but touches other files -> clean", grade_of("t-clean-files")[0] == "clean")
check("clean grade keeps the streak", store.get_clean_streak(REPO) == 3)
check("clean grade does not notify", pings == [])

setup("t-clean-noref")
fake["commits"] = [{"sha": "2" * 40, "message": "Tune lamp colour"}]
fake["files"] = {"2" * 40: ["src/a.py"]}
postgrade.sweep(NOW)
check("touches same file without PR/issue ref -> clean", grade_of("t-clean-noref")[0] == "clean")

setup("t-clean-substr")
fake["commits"] = [{"sha": "3" * 40, "message": f"Other work (#{PR}1)"},
                   {"sha": "4" * 40, "message": f"Other work #{ISSUE}7"}]
fake["files"] = {"3" * 40: ["src/a.py"], "4" * 40: ["src/a.py"]}
postgrade.sweep(NOW)
check("#90011 does not match #9001", grade_of("t-clean-substr")[0] == "clean")

setup("t-clean-merge")
fake["commits"] = [{"sha": MERGE_SHA, "message": f"Add lamps (#{PR})"}]
fake["files"] = {MERGE_SHA: ["src/a.py"]}
postgrade.sweep(NOW)
check("the landing commit itself is not a follow-up", grade_of("t-clean-merge")[0] == "clean")

setup("t-clean-empty")
postgrade.sweep(NOW)
check("no commits -> clean", grade_of("t-clean-empty") == ("clean", postgrade.grade_landing(
    PR, [])[1]))

# reopened issue -----------------------------------------------------------------------
setup("t-reopen")
fake["reopened"] = [LANDED + DAY]
postgrade.sweep(NOW)
check("reopened issue -> follow-up-fix",
      grade_of("t-reopen") == ("follow-up-fix", "issue reopened"))
check("streak reset on reopened issue", store.get_clean_streak(REPO) == 0)

setup("t-reopen-old")
fake["reopened"] = [LANDED - DAY]  # reopened before it landed: not a post-landing signal
postgrade.sweep(NOW)
check("reopen before landing is ignored", grade_of("t-reopen-old")[0] == "clean")

# precedence ---------------------------------------------------------------------------
check("revert beats follow-up fix", postgrade.grade_landing(
    PR, [{"sha": "5" * 40, "message": f"Fix (#{PR})", "files": ["src/a.py"]},
         {"sha": "6" * 40, "message": f'Revert "Add (#{PR})"'}],
    pr_files=["src/a.py"])[0] == "reverted")

# old landings (e.g. first backfill) are skipped entirely ---------------------------------
setup("t-old", landed_at=NOW - 30 * DAY, level="proposed")
fake["commits"] = [{"sha": "a1" * 20, "message": f'Revert "Add (#{PR})"'}]
check("old landing: not graded", postgrade.sweep(NOW) == 0 and grade_of("t-old")[0] is None)
check("old landing leaves streak, proposal and pings alone",
      store.get_clean_streak(REPO) == 3 and registry.merge_level(REPO) == "proposed"
      and pings == [])

# timing, idempotence, failure ---------------------------------------------------------
setup("t-young", landed_at=NOW - 6 * DAY)
fake["commits"] = [{"sha": "7" * 40, "message": f'Revert "Add (#{PR})"'}]
check("under 7 days: not graded", postgrade.sweep(NOW) == 0 and grade_of("t-young")[0] is None)
check("under 7 days: streak untouched", store.get_clean_streak(REPO) == 3)

setup("t-twice")
fake["commits"] = [{"sha": "8" * 40, "message": f'Revert "Add (#{PR})"'}]
postgrade.sweep(NOW)
before = (grade_of("t-twice"), n_events("t-twice"), len(pings))
check("second sweep grades nothing", postgrade.sweep(NOW) == 0)
after = (grade_of("t-twice"), n_events("t-twice"), len(pings))
check("second sweep changes nothing", before == after and n_events("t-twice") == 1)
check("set_post_grade is idempotent", store.set_post_grade("t-twice", "clean", "x") is False
      and grade_of("t-twice")[0] == "reverted")

setup("t-gherr")
fake["fail"] = True
check("gh failure: nothing graded", postgrade.sweep(NOW) == 0)
check("gh failure: stays ungraded, not clean", grade_of("t-gherr")[0] is None)
check("gh failure: streak untouched", store.get_clean_streak(REPO) == 3)
fake["fail"] = False
postgrade.sweep(NOW)
check("retried and graded on the next pass", grade_of("t-gherr")[0] == "clean")

# auto repos are never demoted here (check_reverts owns that) ---------------------------
setup("t-auto", level="auto")
fake["commits"] = [{"sha": "9" * 40, "message": f'Revert "Add (#{PR})"'}]
postgrade.sweep(NOW)
check("auto is not demoted by the post-landing grade", registry.merge_level(REPO) == "auto"
      and store.get_clean_streak(REPO) == 0)

# gh api failure through the real wrapper fails closed ----------------------------------
import subprocess  # noqa: E402

postgrade.landed._run = lambda args, cwd=None: subprocess.CompletedProcess(args, 1, "", "nope")
try:
    postgrade._gh(["x"])
    check("_gh raises on nonzero exit", False)
except postgrade.GhError:
    check("_gh raises on nonzero exit", True)

print(f"{sum(res)}/{len(res)} passed")
sys.exit(0 if all(res) else 1)
