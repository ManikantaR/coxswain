"""Label intake with `gh` mocked (invented data only).

    cd coxd && ../.venv/bin/python test_intake.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-intake-")

import ci_triage  # noqa: E402
import dispatch  # noqa: E402
import factory  # noqa: E402
import intake  # noqa: E402
import pii  # noqa: E402
import registry  # noqa: E402
import repos  # noqa: E402
import store  # noqa: E402

fails = 0
open(pii.denylist_path(), "w").write("Zebulon Quux\n")


def check(name, cond):
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


SLUG = "acme/widgets"
URL = f"https://github.com/{SLUG}/issues/"
calls: list[list[str]] = []
issues: dict[int, dict] = {}
actors: dict[int, dict] = {}
perms: dict[str, str] = {"bob": "write", "alice": "write", "rita": "read"}
dispatched: list[str] = []
edits: dict[int, tuple[str, str]] = {}
renames: dict[int, str] = {}


def fake_gh(args):
    calls.append(args)
    a = args
    if a[0] == "label" and a[1] == "list":
        return 0, json.dumps([{"name": "coxd-ready"}])
    if a[0] == "label":
        return 0, ""
    if a[0] == "issue" and a[1] == "list":
        lbl = a[a.index("--label") + 1] if "--label" in a else "coxd-ready"
        return 0, json.dumps([i for i in issues.values()
                              if lbl in [lb["name"] for lb in i["labels"]]
                              and i["state"] == "OPEN"])
    if a[0] == "issue" and a[1] == "view":
        i = issues[int(a[2])]
        return 0, json.dumps({"state": i["state"], "labels": i["labels"]})
    if a[0] == "issue" and a[1] == "edit":
        i = issues[int(a[2])]
        names = [lb["name"] for lb in i["labels"]]
        for k, v in enumerate(a):
            if v == "--remove-label":
                names = [x for x in names if x != a[k + 1]]
            if v == "--add-label":
                names.append(a[k + 1])
        i["labels"] = [{"name": n} for n in names]
        return 0, ""
    if a[0] == "api" and a[1].endswith("/timeline"):
        n = int(a[1].split("/")[4])
        lbls = [lb["name"] for lb in issues[n]["labels"]
                if lb["name"] in ("coxd-ready", "coxd-agy")] or ["coxd-ready"]
        evs = [{"event": "labeled", "label": {"name": lb},
                "created_at": "2026-03-01T00:00:00Z", "actor": actors[n]}
               for lb in lbls]
        if n in renames:
            evs.append({"event": "renamed", "created_at": "2026-03-02T00:00:00Z",
                        "actor": {"login": renames[n], "type": "User"}})
        return 0, json.dumps([evs])
    if a[0] == "api" and a[1] == "graphql":
        n = int(a[-1].split("=")[-1])
        e = edits.get(n)
        node = {"lastEditedAt": e[0], "userContentEdits": {"nodes": [
            {"editedAt": e[0], "editor": {"login": e[1], "__typename": "User"}}]}} if e else {}
        return 0, json.dumps({"data": {"repository": {"issue": node}}})
    if a[0] == "api" and "/collaborators/" in a[1]:
        who = a[1].split("/")[4]
        return 0, json.dumps({"permission": perms.get(who, "none")})
    raise AssertionError(args)


def fake_dispatch(path, brief, title=None, **_kw):
    dispatched.append(brief)
    tid = f"widgets-t{len(dispatched)}"
    store.create_task(tid, "widgets", brief, "/tmp/x", repo_path=path, title=title)
    return tid


def add(n, body="Do a thing.", labels=("coxd-ready",), who="alice", typ="User",
        created=None, title="Add a thing"):
    issues[n] = {"number": n, "title": title, "body": body, "url": URL + str(n),
                 "createdAt": created or f"2026-01-0{n}T00:00:00Z", "state": "OPEN",
                 "labels": [{"name": x} for x in labels]}
    actors[n] = {"login": who, "type": typ}


def names(n):
    return sorted(lb["name"] for lb in issues[n]["labels"])


intake._gh = fake_gh
ci_triage.repo_slug = lambda p: SLUG
dispatch.dispatch = fake_dispatch
repos.list_repos = lambda: [{"name": "widgets", "path": "/tmp/widgets"}]
registry.save("widgets", {"intake": True})

# trusted label: dispatched once, labels swap, second poll no-op
add(1)
check("poll takes 1", intake.poll_once() == 1)
check("size labels created",
      any(c[:3] == ["label", "create", "size:S"] for c in calls)
      and any(c[:3] == ["label", "create", "size:M"] for c in calls))
check("dispatched once w/ issue url", len(dispatched) == 1 and URL + "1" in dispatched[0])
check("labels swapped", names(1) == ["coxd-working"])
check("board status", intake.status()["taken"] == 1 and intake.status()["at"])
# even if the label is put back, the existing task blocks a duplicate
issues[1]["labels"] = [{"name": "coxd-ready"}]
check("second poll no dispatch", intake.poll_once() == 0 and len(dispatched) == 1)
issues[1]["state"] = "CLOSED"

# untrusted: read-only user, bot (type and login suffix)
add(2, who="rita")
add(3, who="alice[bot]", typ="Bot")
add(4, who="alice[bot]", typ="User")
n0 = len(dispatched)
check("untrusted none taken", intake.poll_once() == 0 and len(dispatched) == n0)
check("untrusted labelled", all(names(i) == ["coxd-untrusted"] for i in (2, 3, 4)))
for i in (2, 3, 4):
    issues[i]["state"] = "CLOSED"

# dependency
add(5, body="Depends on #6\nmore")
add(6, labels=())
check("dep holds", intake.poll_once() == 0 and names(5) == ["coxd-ready", "coxd-waiting"])
intake.poll_once()
check("waiting added once", names(5).count("coxd-waiting") == 1)
issues[6]["state"] = "CLOSED"
check("dep closed → dispatched", intake.poll_once() == 1 and names(5) == ["coxd-working"])
issues[5]["state"] = "CLOSED"

# a dependency on a merged PR: `gh issue view` reports state MERGED
add(150, body="Depends on #151")
add(151, labels=())
check("dep on open PR holds", intake.poll_once() == 0 and "coxd-waiting" in names(150))
issues[151]["state"] = "MERGED"
check("dep on merged PR → dispatched", intake.poll_once() == 1 and names(150) == ["coxd-working"])
issues[150]["state"] = "CLOSED"

# zero-width stripped
add(7, body="Fix\u200b the\u202e bug\ufeff", title="Ti\u200btle")
intake.poll_once()
check("zero-width stripped", "\u200b" not in dispatched[-1] and "\u202e" not in dispatched[-1]
      and "\ufeff" not in dispatched[-1] and "Fix the bug" in dispatched[-1])
issues[7]["state"] = "CLOSED"

# PII hit
open(pii.denylist_path(), "w").write("Zebulon Quux\n")
add(8, body="Contact zebulon quux about it")
add(9, body="zebu\u200blon quux sneaky")
n0, c0 = len(dispatched), len(calls)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    taken = intake.poll_once()
log = buf.getvalue()
check("pii not dispatched", taken == 0 and len(dispatched) == n0)
check("pii labelled", names(8) == ["coxd-pii-block"] and names(9) == ["coxd-pii-block"])
check("no comment", not any(c[:2] in (["issue", "comment"], ["pr", "comment"]) for c in calls))
check("no matched text in log/calls", "quux" not in (log + json.dumps(calls[c0:])).lower())
check("rule+location logged", "denylist@body" in log)
check("no events leak", all("quux" not in json.dumps(store.events(t["id"])).lower()
                            for t in store.list_tasks()))
for i in (8, 9):
    issues[i]["state"] = "CLOSED"

# max 3 per repo
for i in range(10, 15):
    add(i, created=f"2026-02-{i:02d}T00:00:00Z")
check("max 3 per poll", intake.poll_once() == 3)
for i in range(10, 15):
    issues[i]["state"] = "CLOSED"

# edited after labelling by an untrusted user -> blocked; by a trusted one -> ok
add(30, who="alice")
add(31, who="alice")
edits[30] = ("2026-03-02T00:00:00Z", "rita")
edits[31] = ("2026-03-02T00:00:00Z", "alice")
n0 = len(dispatched)
check("trusted edit ok, untrusted edit blocked",
      intake.poll_once() == 1 and len(dispatched) == n0 + 1
      and names(30) == ["coxd-untrusted"] and names(31) == ["coxd-working"])
edits.clear()
for i in (30, 31):
    issues[i]["state"] = "CLOSED"

# rename after labelling: untrusted renamer blocked, trusted renamer ok
add(32)
add(33)
renames[32] = "rita"
renames[33] = "bob"
n0 = len(dispatched)
check("rename: untrusted blocked, trusted ok",
      intake.poll_once() == 1 and len(dispatched) == n0 + 1
      and names(32) == ["coxd-untrusted"] and names(33) == ["coxd-working"])
renames.clear()
for i in (32, 33):
    issues[i]["state"] = "CLOSED"

# stuck tasks: working -> needs-human; landed later clears it
add(40, labels=("coxd-working",))
add(41, labels=("coxd-working",))
store.create_task("widgets-stuck1", "widgets", f"x\n\nGitHub issue: {URL}40", "/tmp/x",
                  repo_path="/tmp/widgets")
store.create_task("widgets-stuck2", "widgets", f"x\n\nGitHub issue: {URL}41", "/tmp/x",
                  repo_path="/tmp/widgets")
store.set_state("widgets-stuck1", "needs_human", "gate-red")
store.set_state("widgets-stuck2", "failed")
intake.poll_once()
check("stuck labels swapped", names(40) == ["coxd-needs-human"]
      and names(41) == ["coxd-needs-human"])
c0 = len(calls)
intake.poll_once()
check("stuck sync idempotent", not any(c[:2] == ["issue", "edit"] for c in calls[c0:]))
check("no comment on stuck", not any(c[:2] == ["issue", "comment"] for c in calls))
intake.clear_working("widgets", SLUG, f"x\n\nGitHub issue: {URL}40")
check("landed clears needs-human", names(40) == [])

# paused / flag off → no calls
add(20)
c0 = len(calls)
factory.set_paused(True)
check("paused → None, no calls", intake.poll_once() is None and len(calls) == c0)
factory.set_paused(False)
registry.save("widgets", {"intake": False})
check("intake false → no calls", intake.poll_once() == 0 and len(calls) == c0)
registry.save("widgets", {})
check("flag absent → no calls", intake.poll_once() == 0 and len(calls) == c0)

# landed → coxd-working removed
registry.save("widgets", {"intake": True})
add(21, labels=("coxd-working",))
intake.clear_working("widgets", SLUG, f"x\n\nGitHub issue: {URL}21")
check("working cleared on land", names(21) == [])

# --- size:S / size:M and size:small / size:medium label handling ------------
check("size_of S", intake.size_of([{"name": "size:S"}]) == "small")
check("size_of M", intake.size_of([{"name": "size:M"}]) == "medium")
check("size_of S+M -> None",
      intake.size_of([{"name": "size:S"}, {"name": "size:M"}]) is None)
check("size_of small", intake.size_of([{"name": "size:small"}]) == "small")
check("size_of medium", intake.size_of([{"name": "size:medium"}]) == "medium")
check("size_of both -> None",
      intake.size_of([{"name": "size:small"}, {"name": "size:medium"}]) is None)
check("size_of S+medium -> None",
      intake.size_of([{"name": "size:S"}, {"name": "size:medium"}]) is None)
check("size_of none -> None", intake.size_of([]) is None and intake.size_of(None) is None)
check("size_of unrelated -> None",
      intake.size_of([{"name": "bug"}, {"name": "size:L"}, {"name": "size:large"}]) is None)

dispatch_calls: list[tuple[tuple, dict]] = []


def spy_dispatch(*args, **kwargs):
    dispatch_calls.append((args, kwargs))
    path, brief = args[0], args[1]
    tid = f"widgets-sz-{len(dispatch_calls)}"
    store.create_task(tid, "widgets", brief, "/tmp/x", repo_path=path,
                      lane=kwargs.get("lane"), size=kwargs.get("size"),
                      title=kwargs.get("title"))
    return tid


dispatch.dispatch = spy_dispatch
issues[20]["state"] = "CLOSED"

# coxd-ready with no size label -> no size kwarg, cleaned title forwarded
add(50, labels=("coxd-ready",), title="Fix\u200b widget\u202e alignment\ufeff")
check("unsized ready dispatched", intake.poll_once() == 1)
check("unsized ready has no size kwarg and stores cleaned title",
      len(dispatch_calls) == 1
      and len(dispatch_calls[-1][0]) == 2
      and dispatch_calls[-1][1] == {"title": "Fix widget alignment"}
      and store.get_task(f"widgets-sz-{len(dispatch_calls)}")["title"]
      == "Fix widget alignment")
issues[50]["state"] = "CLOSED"
issues[150]["state"] = "CLOSED"

# coxd-ready with size:small -> size and title passed and stored
add(51, labels=("coxd-ready", "size:small"))
check("sized ready dispatched", intake.poll_once() == 1)
check("size:small passed to dispatch and stored",
      dispatch_calls[-1][1] == {"size": "small", "title": "Add a thing"}
      and store.get_task(f"widgets-sz-{len(dispatch_calls)}")["size"] == "small")
issues[51]["state"] = "CLOSED"

# Poll Claude lane (coxd-ready) and agy lane (coxd-agy) with size:S, size:M, and unlabelled
tid_by_url: dict[str, str] = {}


def track_dispatch(*args, **kwargs):
    tid = spy_dispatch(*args, **kwargs)
    tid_by_url[args[1].splitlines()[-1]] = tid
    return tid


dispatch.dispatch = track_dispatch

for offset, lane_label in ((60, "coxd-ready"), (70, "coxd-agy")):
    add(offset + 1, labels=(lane_label, "size:S"), created="2026-04-01T00:00:00Z")
    add(offset + 2, labels=(lane_label, "size:M"), created="2026-04-02T00:00:00Z")
    add(offset + 3, labels=(lane_label,), created="2026-04-03T00:00:00Z")

check("poll takes all 6 across claude and agy lanes", intake.poll_once() == 6)
for offset, lane_name in ((60, "claude"), (70, "agy")):
    t_s = store.get_task(tid_by_url[f"GitHub issue: {URL}{offset + 1}"])
    t_m = store.get_task(tid_by_url[f"GitHub issue: {URL}{offset + 2}"])
    t_u = store.get_task(tid_by_url[f"GitHub issue: {URL}{offset + 3}"])
    check(f"{lane_name} lane size:S stored", t_s["size"] == "small")
    check(f"{lane_name} lane size:M stored", t_m["size"] == "medium")
    check(f"{lane_name} lane unlabelled stored as None", t_u["size"] is None)
    for num in (offset + 1, offset + 2, offset + 3):
        issues[num]["state"] = "CLOSED"

# --- intake.backfill_sizes() with subprocess mocked ------------------------
import subprocess as _subproc  # noqa: E402

prev_home_bf = os.environ.get("COXD_HOME")
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-intake-bf-")
try:
    store.create_task("bf-1", "widgets", f"A\n\nGitHub issue: {URL}301", "/tmp/x")
    # same issue -> cached within a single backfill run
    store.create_task("bf-2", "widgets", f"B\n\nGitHub issue: {URL}301", "/tmp/x")
    store.create_task("bf-3", "widgets", f"C\n\nGitHub issue: {URL}302", "/tmp/x")
    sub_calls: list[list[str]] = []

    class _FakeProc:
        def __init__(self, rc: int, out: str = "", err: str = "") -> None:
            self.returncode = rc
            self.stdout = out
            self.stderr = err

    def fake_run_ok(cmd, **_kw):
        sub_calls.append(cmd)
        if cmd[-1].endswith("/301"):
            return _FakeProc(0, json.dumps({"labels": [{"name": "size:S"}]}))
        return _FakeProc(1, "", "gh: Not Found (HTTP 404)")

    orig_run = _subproc.run
    _subproc.run = fake_run_ok
    try:
        n_filled = intake.backfill_sizes()
    finally:
        _subproc.run = orig_run

    check("backfill_sizes fills 2 cached tasks and skips 404 cleanly",
          n_filled == 2
          and len(sub_calls) == 2
          and store.get_task("bf-1")["size"] == "small"
          and store.get_task("bf-2")["size"] == "small"
          and store.get_task("bf-3")["size"] is None
          and intake.last_backfill_clean() is True)

    def fake_run_net_err(cmd, **_kw):
        return _FakeProc(1, "", "connection timed out")

    _subproc.run = fake_run_net_err
    try:
        n_err = intake.backfill_sizes()
    finally:
        _subproc.run = orig_run

    check("backfill_sizes marks non-404 failure unclean without raising",
          n_err == 0 and intake.last_backfill_clean() is False)
finally:
    if prev_home_bf is None:
        os.environ.pop("COXD_HOME", None)
    else:
        os.environ["COXD_HOME"] = prev_home_bf

print("FAILED" if fails else "all passed")
sys.exit(1 if fails else 0)
