"""Tests for the revert watcher: a revert of a coxd-landed PR drops the repo to manual.

    cd coxd && .venv/bin/python test_revert_demote.py
(invented repos/PRs only; no network calls.)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-revert-")

import ci_triage  # noqa: E402
import landed  # noqa: E402
import registry  # noqa: E402
import store  # noqa: E402

res: list[bool] = []


def check(name: str, cond: bool) -> None:
    res.append(bool(cond))
    print(("PASS" if cond else "FAIL"), name)


SLUG = "acme/acme-lanterns"
REPO = "acme-lanterns"
pings: list[tuple] = []
landed.notify.notify_async = lambda title, body, prio="default": pings.append((title, body, prio))
ci_triage.repo_slug = lambda p: SLUG

gh = {"rc": 0, "commits": []}


def fake_run(args, cwd=None):
    if gh["rc"]:
        return subprocess.CompletedProcess(args, gh["rc"], "", "boom")
    out = "\n".join(json.dumps({"sha": s, "msg": m}) for s, m in gh["commits"])
    return subprocess.CompletedProcess(args, 0, out, "")


landed._run = fake_run


def setup(level: str, streak: int, state: str = "landed", pr: int = 4310, tid: str = "t1"):
    registry.save(REPO, {"merge_level": level})
    store.create_task(tid, REPO, "brief", "/tmp/wt", repo_path="/tmp/repo")
    store.set_pr_url(tid, f"https://github.com/{SLUG}/pull/{pr}")
    store.set_state(tid, state, "x")
    store.reset_streak(REPO)
    for i in range(streak):
        store.create_task(f"s{tid}{i}", REPO, "b", "/tmp/wt")
        store.record_merge(REPO, True, task_id=f"s{tid}{i}")
    pings.clear()


REVERT = [("a" * 40, 'Revert "Add lantern dimmer (#4310)" (#4320)\n\nThis reverts commit x.'),
          ("b" * 40, "Unrelated change (#4311)")]

# auto + streak 5 -> manual, streak 0, one high ping
gh["commits"] = REVERT
setup("auto", 5)
check("precondition streak 5", store.get_clean_streak(REPO) == 5)
landed.check_reverts()
check("auto demoted to manual", registry.merge_level(REPO) == "manual")
check("streak reset", store.get_clean_streak(REPO) == 0)
check("best streak kept", store.streaks()[REPO][1] == 5)
check("one high ping", len(pings) == 1 and pings[0][2] == "high"
      and pings[0][0].startswith("coxd: revert detected"))
ev = [e for e in store.events("t1") if e["kind"] == "revert-detected"]
check("revert-detected event with sha", len(ev) == 1 and ev[0]["data"]["revert_sha"] == "a" * 40)
landed.check_reverts()
check("re-run does not ping twice", len(pings) == 1)

# proposed -> manual
setup("proposed", 3, tid="t2")
landed.check_reverts()
check("proposed demoted to manual", registry.merge_level(REPO) == "manual" and len(pings) == 1)

# revert of a PR coxd did not land
setup("auto", 4, pr=9999, tid="t3")
landed.check_reverts()
check("other PR revert ignored", registry.merge_level(REPO) == "auto"
      and store.get_clean_streak(REPO) == 4 and not pings)

# non-landed task
setup("auto", 4, state="pr_ready", tid="t4")
landed.check_reverts()
check("non-landed task ignored", registry.merge_level(REPO) == "auto" and not pings)

# unrelated subjects only
gh["commits"] = [("c" * 40, "Revert the thing"), ("d" * 40, "Add lantern dimmer (#4310)")]
setup("auto", 4, tid="t5")
landed.check_reverts()
check("non-revert subjects ignored", registry.merge_level(REPO) == "auto" and not pings)

# gh failure
gh["commits"] = REVERT
gh["rc"] = 1
setup("auto", 4, tid="t6")
try:
    landed.check_reverts()
    ok = True
except Exception:  # noqa: BLE001
    ok = False
check("gh failure: no raise, no change", ok and registry.merge_level(REPO) == "auto" and not pings)
gh["rc"] = 0

# direct guards
check("demote unknown repo False", registry.demote_to_manual("nope-nothing") is False)
registry.save("acme-already", {"merge_level": "manual"})
check("demote already-manual False", registry.demote_to_manual("acme-already") is False)
store.reset_streak("fresh-repo")
check("reset_streak on new repo", store.get_clean_streak("fresh-repo") == 0)

sys.exit(0 if all(res) else 1)
