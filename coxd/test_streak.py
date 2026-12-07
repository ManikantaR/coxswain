"""Tests for greenlight tier storage + per-repo clean-PR streak.

    cd coxd && .venv/bin/python test_streak.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-streak-")
os.environ["COXD_GIT_EMAIL"] = "bot-ci@example.invalid"

import landed  # noqa: E402
import store  # noqa: E402

res = []


def check(name, cond):
    res.append(cond)
    print(("PASS" if cond else "FAIL"), name)


BOT = "bot-ci@example.invalid"
BOTS = [landed.coxd_identity_email(None)]
check("identity from COXD_GIT_EMAIL", BOTS == [BOT])
REPO = "acme-widgets"
# (author_email, committer_email); a Co-Authored-By trailer never appears here.
OWN = [(BOT, BOT), (BOT, BOT)]
HUMAN = [(BOT, BOT), ("bob@example.invalid", "bob@example.invalid")]

store.create_task("t1", REPO, "brief", "/tmp/wt")
store.set_greenlight_tier("t1", "GREEN")
check("tier stored", store.get_task("t1")["greenlight_tier"] == "GREEN")
check("streak starts 0", store.get_clean_streak(REPO) == 0)

check("coxd-identity commits (claude co-author ignored) are clean",
      landed.is_clean_merge("GREEN", True, OWN, BOTS))
for i in (1, 2):
    store.create_task(f"c{i}", REPO, "b", "/tmp/wt")
    store.record_merge(REPO, landed.is_clean_merge("GREEN", True, OWN, BOTS), task_id=f"c{i}")
check("streak up to 2", store.get_clean_streak(REPO) == 2)
check("other repo independent", store.get_clean_streak("zeta-gizmos") == 0)

store.record_merge(REPO, True, task_id="c2")  # second cleanup pass, same task
check("repeat pass for same task is a no-op", store.get_clean_streak(REPO) == 2)
check("only one streak event", sum(e["kind"] == "streak" for e in store.events("c2")) == 1)

check("committer-only mismatch not clean",
      not landed.is_clean_merge("GREEN", True, [(BOT, "bob@example.invalid")], BOTS))
check("AMBER without reasons not clean", not landed.is_clean_merge("AMBER", True, OWN, BOTS))
SIZE = ["large diff (9 files, +300/-10)"]
check("AMBER size-only is clean", landed.is_clean_merge("AMBER", True, OWN, BOTS, SIZE))
check("AMBER with medium finding not clean",
      not landed.is_clean_merge("AMBER", True, OWN, BOTS, ["1 medium finding(s)"] + SIZE))
check("RED not clean", not landed.is_clean_merge("RED", True, OWN, BOTS, SIZE))
check("GREEN still clean", landed.is_clean_merge("GREEN", True, OWN, BOTS, []))
check("red CI not clean", not landed.is_clean_merge("GREEN", False, OWN, BOTS))
check("no commits not clean", not landed.is_clean_merge("GREEN", True, [], BOTS))
check("no identity not clean", not landed.is_clean_merge("GREEN", True, OWN, [""]))
check("no tier not clean", not landed.is_clean_merge(None, True, OWN, BOTS))
check("extra allowlist honored",
      landed.is_clean_merge("GREEN", True, [("ci2@example.invalid",) * 2],
                            BOTS + ["ci2@example.invalid"]))

store.create_task("c3", REPO, "b", "/tmp/wt")
store.record_merge(REPO, landed.is_clean_merge("GREEN", True, HUMAN, BOTS), task_id="c3")
check("commit by another email resets to 0", store.get_clean_streak(REPO) == 0)
store.create_task("c4", REPO, "b", "/tmp/wt")
store.record_merge(REPO, True, task_id="c4")
check("streak restarts at 1", store.get_clean_streak(REPO) == 1)


# --- tier reasons stored with the task
store.create_task("r1", REPO, "b", "/tmp/wt")
store.set_greenlight_tier("r1", "AMBER", SIZE)
check("reasons stored", json.loads(store.get_task("r1")["greenlight_reasons"]) == SIZE)

# --- merge levels: streak 10 -> proposed + exactly one notification
import registry  # noqa: E402

pings = []
landed.notify.notify_async = lambda *a, **k: pings.append(a)
R2 = "orbit-gadgets"
registry.save(R2, {"test": "t"})
check("default level manual", registry.merge_level(R2) == "manual")
for i in range(9):
    store.create_task(f"m{i}", R2, "b", "/tmp/wt")
    store.record_merge(R2, True, task_id=f"m{i}")
    landed._maybe_propose_auto(R2)
check("streak 9 -> still manual, no ping", registry.merge_level(R2) == "manual" and not pings)
for i in (9, 10, 11):
    store.create_task(f"m{i}", R2, "b", "/tmp/wt")
    store.record_merge(R2, True, task_id=f"m{i}")
    landed._maybe_propose_auto(R2)
check("streak 10 -> proposed", registry.merge_level(R2) == "proposed")
check("exactly one notification (not repeated)", len(pings) == 1)

# --- nothing but approve sets auto
check("propose never sets auto", registry.propose_auto_merge(R2) is False
      and registry.merge_level(R2) == "proposed")
check("approve on unknown repo refused", registry.approve_auto_merge("no-such-repo") is False)
registry.save("plain-repo", {"test": "t"})
check("approve without proposal refused", not registry.approve_auto_merge("plain-repo")
      and registry.merge_level("plain-repo") == "manual")
for i in range(12):
    store.create_task(f"p{i}", "plain-repo", "b", "/tmp/wt")
    store.record_merge("plain-repo", True, task_id=f"p{i}")
    landed._maybe_propose_auto("plain-repo")
check("long streak alone yields proposed, not auto",
      registry.merge_level("plain-repo") == "proposed")
check("approve sets auto", registry.approve_auto_merge(R2) and registry.merge_level(R2) == "auto")
pings.clear()
orig_pr_facts = landed._pr_facts
landed._pr_facts = lambda pr_url, slug: (True, OWN)
store.create_task("m99", R2, "b", "/tmp/wt")
store.set_pr_url("m99", "https://github.com/acme/orbit-gadgets/pull/4199")
store.set_greenlight_tier("m99", "RED", ["1 high-severity finding(s)"])
landed._record_streak(store.get_task("m99"), "acme/orbit-gadgets")
check("non-clean merge on auto repo demotes to manual", registry.merge_level(R2) == "manual")
check("demotion resets streak to 0 and sends one high-priority ping",
      store.get_clean_streak(R2) == 0
      and len(pings) == 1
      and pings[0][0] == "coxd: auto-merge demoted"
      and pings[0][2] == "high")

# --- registry.demote_auto_merge guards
check("demote_auto_merge unknown repo -> False",
      registry.demote_auto_merge("no-such-repo") is False)
check("demote_auto_merge on manual repo -> False",
      registry.demote_auto_merge(R2) is False and registry.merge_level(R2) == "manual")
check("demote_auto_merge on proposed repo -> False (leaves proposed)",
      registry.demote_auto_merge("plain-repo") is False
      and registry.merge_level("plain-repo") == "proposed")


# --- demotion cases on auto repos: RED, medium finding, non-coxd commit, CI not green;
#     clean GREEN and size-only AMBER keep auto; manual/proposed unaffected; idempotent re-run
def _make_auto(repo_name: str) -> None:
    registry.save(repo_name, {"test": "t", "merge_level": "auto"})
    for idx in range(3):
        tid = f"seed-{repo_name}-{idx}"
        store.create_task(tid, repo_name, "b", "/tmp/wt")
        store.record_merge(repo_name, True, task_id=tid)


try:
    for case, tier, reasons, facts in (
        ("RED", "RED", ["1 high-severity finding(s)"], (True, OWN)),
        ("medium-finding", "AMBER", ["1 medium finding(s)"], (True, OWN)),
        ("non-coxd-commit", "GREEN", [], (True, HUMAN)),
        ("ci-not-green", "GREEN", [], (False, OWN)),
    ):
        rname = f"auto-{case}"
        _make_auto(rname)
        pings.clear()
        landed._pr_facts = lambda pr_url, slug, _f=facts: _f
        tid = f"demote-{case}"
        store.create_task(tid, rname, "b", "/tmp/wt")
        store.set_pr_url(tid, f"https://github.com/acme/{rname}/pull/4201")
        store.set_greenlight_tier(tid, tier, reasons)
        trow = store.get_task(tid)
        landed._record_streak(trow, f"acme/{rname}")
        check(f"demotion ({case}) -> manual, streak 0, 1 high ping",
              registry.merge_level(rname) == "manual"
              and store.get_clean_streak(rname) == 0
              and len(pings) == 1
              and pings[0][0] == "coxd: auto-merge demoted"
              and pings[0][2] == "high")
        # Re-running _record_streak for the same task must not ping twice
        landed._record_streak(trow, f"acme/{rname}")
        check(f"re-running _record_streak ({case}) does not ping twice", len(pings) == 1)

    # Clean GREEN and size-only AMBER keep auto (no ping)
    for case, tier, reasons in (
        ("clean-green", "GREEN", []),
        ("size-only-amber", "AMBER", SIZE),
    ):
        rname = f"keep-{case}"
        _make_auto(rname)
        pings.clear()
        landed._pr_facts = lambda pr_url, slug: (True, OWN)
        tid = f"keep-{case}-1"
        store.create_task(tid, rname, "b", "/tmp/wt")
        store.set_pr_url(tid, f"https://github.com/acme/{rname}/pull/4202")
        store.set_greenlight_tier(tid, tier, reasons)
        landed._record_streak(store.get_task(tid), f"acme/{rname}")
        check(f"{case} keeps auto with no demotion ping",
              registry.merge_level(rname) == "auto"
              and store.get_clean_streak(rname) == 4
              and not pings)

    # manual and proposed repos are unaffected by the demotion path (no demotion ping)
    for lvl in ("manual", "proposed"):
        rname = f"non-auto-{lvl}"
        registry.save(rname, {"test": "t", "merge_level": lvl})
        pings.clear()
        landed._pr_facts = lambda pr_url, slug: (False, OWN)
        tid = f"na-{lvl}-1"
        store.create_task(tid, rname, "b", "/tmp/wt")
        store.set_pr_url(tid, f"https://github.com/acme/{rname}/pull/4203")
        store.set_greenlight_tier(tid, "RED", ["1 high-severity finding(s)"])
        landed._record_streak(store.get_task(tid), f"acme/{rname}")
        check(f"{lvl} repo sends no demotion ping on non-clean merge",
              not any(p[0] == "coxd: auto-merge demoted" for p in pings))
finally:
    landed._pr_facts = orig_pr_facts

# --- a broken streak withdraws the proposal; approve then refuses
R3 = "delta-sprockets"
registry.save(R3, {"test": "t"})
for i in range(10):
    store.create_task(f"d{i}", R3, "b", "/tmp/wt")
    store.record_merge(R3, True, task_id=f"d{i}")
landed._maybe_propose_auto(R3)
check("R3 proposed", registry.merge_level(R3) == "proposed")
store.create_task("d99", R3, "b", "/tmp/wt")
store.record_merge(R3, False, task_id="d99")
check("approve refused after streak broke", store.approve_auto_merge(R3) is False
      and registry.merge_level(R3) == "manual")
store.create_task("d98", "eta-cogs", "b", "/tmp/wt")
registry.save("eta-cogs", {"test": "t"})
registry.propose_auto_merge("eta-cogs")
landed._maybe_propose_auto("eta-cogs")
check("stale proposal withdrawn on next merge", registry.merge_level("eta-cogs") == "manual")

# --- best_streak tracking + readers + legacy backfill
check("REPO best_streak preserved at 2 after reset + restart at 1",
      store.streaks()[REPO] == (1, 2) and store.best_streaks()[REPO] == 2)
for i in (5, 6):
    store.create_task(f"c{i}", REPO, "b", "/tmp/wt")
    store.record_merge(REPO, True, task_id=f"c{i}")
check("REPO best_streak advances to 3 when current passes previous best",
      store.streaks()[REPO] == (3, 3) and store.best_streaks()[REPO] == 3)
check("R2 best_streak stays 12 after dirty merge reset current to 0",
      store.streaks()[R2] == (0, 12) and store.best_streaks()[R2] == 12)
check("R3 best_streak stays 10 after dirty merge",
      store.streaks()[R3] == (0, 10))

# Legacy DB migration: repo_streaks without best_streak column gets ALTER + backfill
prev_home = os.environ["COXD_HOME"]
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-streak-mig-")
try:
    p = store.db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    lc = sqlite3.connect(p)
    lc.executescript(
        "CREATE TABLE tasks(id TEXT PRIMARY KEY, repo TEXT, repo_path TEXT, brief TEXT, "
        "state TEXT, reason TEXT, session_id TEXT, worktree TEXT, cost REAL DEFAULT 0, "
        "pr_url TEXT, created REAL, updated REAL);"
        "CREATE TABLE events(seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, ts REAL, "
        "kind TEXT, data TEXT);"
        "CREATE TABLE repo_streaks(repo TEXT PRIMARY KEY, clean_streak INTEGER NOT NULL DEFAULT 0, "
        "updated REAL);"
    )
    lc.execute("INSERT INTO tasks(id,repo,state) VALUES('lt1','legacy-app','landed')")
    lc.execute("INSERT INTO tasks(id,repo,state) VALUES('lt2','legacy-app','landed')")
    lc.execute("INSERT INTO events(task_id,ts,kind,data) VALUES('lt1',10,'streak',?)",
               (json.dumps({"clean": True, "streak": 4}),))
    lc.execute("INSERT INTO events(task_id,ts,kind,data) VALUES('lt2',20,'streak',?)",
               (json.dumps({"clean": False, "streak": 0}),))
    lc.execute("INSERT INTO repo_streaks(repo,clean_streak,updated) VALUES('legacy-app',1,30)")
    lc.execute("INSERT INTO repo_streaks(repo,clean_streak,updated) VALUES('no-ev-app',3,30)")
    lc.commit()
    lc.close()

    check("legacy db migrated and backfilled best_streak from streak events",
          store.streaks()["legacy-app"] == (1, 4))
    check("legacy db repo without events gets best = current",
          store.streaks()["no-ev-app"] == (3, 3))
finally:
    os.environ["COXD_HOME"] = prev_home

sys.exit(0 if all(res) else 1)
