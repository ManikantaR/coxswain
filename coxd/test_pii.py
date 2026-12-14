"""PII/secret gate tests — invented data only; fake secrets built by concatenation.

Standalone:  cd coxd && ../.venv/bin/python test_pii.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-pii-")
tempfile.tempdir = tempfile.mkdtemp(prefix="coxd-tmp-")  # envscrub scratch home

import subprocess  # noqa: E402

import envscrub  # noqa: E402
import pii  # noqa: E402
import ship  # noqa: E402
import store  # noqa: E402

fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


def rules(text: str, deny: list[str] | None = None) -> set[str]:
    return {h.rule for h in pii.scan({"loc": text}, deny or [])}


SSN = "900" + "-" + "12" + "-" + "3456"  # invented
GH = "ghp" + "_" + "a1B2" * 9
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
PK = "-----BEGIN RSA PRIVATE" + " KEY-----"
ANT = "sk-ant-" + "api03-" + "x" * 30
for n, v in [("github", GH), ("aws", AWS), ("privkey", PK), ("anthropic", ANT)]:
    check(f"secret fires: {n}", rules(f"x = '{v}'") == {"secret"})
check("ssn fires", rules(f"id {SSN} here") == {"ssn"})
LUHN = "4929" + "0000" + "0000" + "0000"  # invented, Luhn-valid
check("luhn-valid card fires", pii._luhn(LUHN) and rules(f"n={LUHN}") == {"card"})
check("published test card ok", rules("4242" + "4242" + "4242" + "4242") == set())
check("non-Luhn run ok", rules("1234567890123456") == set())

# --- card windows: expiry / short groups around a card
SPACED = f"{LUHN[:4]} {LUHN[4:8]} {LUHN[8:12]} {LUHN[12:]}"
check("card + expiry group caught", rules(f"pan {SPACED} 12/25") == {"card"})
check("card with short groups before and after caught",
      rules(f"12 {SPACED} 34") == {"card"})
check("published test card + expiry still ok",
      rules("4242 4242 4242 4242 12/25") == set())


# --- 13-digit epoch-ms timestamps under JSON timestamp keys are exempt
def _luhn_with_prefix(prefix: str, length: int) -> str:
    base = prefix + "0" * (length - len(prefix) - 1)
    for d in "0123456789":
        cand = base + d
        if pii._luhn(cand):
            return cand
    raise AssertionError("no luhn check digit")


TS_MS = _luhn_with_prefix("17" + "6000" + "0000" + "00", 13)
check("epoch-ms fixture is 13-digit Luhn-valid in range",
      len(TS_MS) == 13 and pii._luhn(TS_MS) and pii._TS_MIN_MS <= int(TS_MS) < pii._TS_MAX_MS)
check("epoch-ms under when (spaced) not flagged",
      "card" not in rules('{"entries":[{"idx":0,"when": ' + TS_MS + ',"tag":"x"}]}'))
check("epoch-ms under when (compact) not flagged",
      "card" not in rules('{"entries":[{"idx":0,"when":' + TS_MS + ',"tag":"x"}]}'))
for ts_key in ("createdAt", "updated_at", "ts"):
    check(f"epoch-ms under {ts_key} not flagged",
          "card" not in rules(f'{{"{ts_key}": {TS_MS}}}'))
check("epoch-ms under card still flagged", "card" in rules(f'{{"card": {TS_MS}}}'))
check("epoch-ms in plain text still flagged", "card" in rules("number " + TS_MS))
check("epoch-ms under id still flagged", "card" in rules(f'{{"id": {TS_MS}}}'))
TS_16 = _luhn_with_prefix("17" + "6000" + "0000" + "000", 16)
check("16-digit luhn under when still flagged",
      len(TS_16) == 16 and pii._luhn(TS_16) and "card" in rules(f'{{"when": {TS_16}}}'))
OLD_TS = _luhn_with_prefix("10" + "0000" + "0000" + "00", 13)
check("out-of-range 13-digit luhn under when still flagged",
      len(OLD_TS) == 13 and pii._luhn(OLD_TS) and int(OLD_TS) < pii._TS_MIN_MS
      and "card" in rules(f'{{"when": {OLD_TS}}}'))
check("13-digit with trailing dot under when still flagged",
      "card" in rules(f'{{"when": {TS_MS}.5}}'))
# --- skip_numeric: card/ssn skipped only at the given locations; secret/denylist never
SK = {"diff:vendor/x.min.js"}
CARD16 = "4929" + "0000" + "0000" + "0000"


def srules(loc: str, text: str, deny: list[str] | None = None) -> set[str]:
    return {h.rule for h in pii.scan({loc: text}, deny or [], SK)}


check("skip_numeric: card skipped at skipped loc",
      srules("diff:vendor/x.min.js", f"n={CARD16}") == set())
check("skip_numeric: card still hits elsewhere",
      srules("diff:src/app.py", f"n={CARD16}") == {"card"})
check("skip_numeric: ssn skipped at skipped loc",
      srules("diff:vendor/x.min.js", f"id {SSN}") == set())
check("skip_numeric: denylist still hits in skipped loc",
      srules("diff:vendor/x.min.js", "hi zzterm-test-1", ["zzterm-test-1"]) == {"denylist"})
check("skip_numeric: secret still hits in skipped loc",
      srules("diff:vendor/x.min.js", f"k='{GH}'") == {"secret"})
check("matches_any: defaults + override",
      pii.matches_any("a/vendor/b.js", ["**/vendor/**"])
      and pii.matches_any("web/x.min.js", ["*.min.js"])
      and not pii.matches_any("src/app.py", ["*.min.js"]))
check("denylist whole word, any case", rules("hello ZORBLAX!", ["zorblax"]) == {"denylist"})
check("denylist not inside longer word", rules("zorblaxian", ["zorblax"]) == set())

secret_text = f"ssn {SSN} " + GH
hits = pii.scan({"f": secret_text}, [])
check("Hit never holds matched text",
      all(secret_text not in repr(h) and SSN not in repr(h) and GH not in repr(h)
          for h in hits) and hits)

# --- diff parsing: only added lines; hunk-aware
diff = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n"
        f"-ssn {SSN}\n+clean\n")
check("removed line not scanned", rules(ship._added_lines(diff)["a.py"]) == set())
# an added line that looks like a file header / dev-null header is still scanned
evil = ("diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -0,0 +1,3 @@\n"
        f"+++ {GH}\n+++ /dev/null\n+ssn {SSN}\n")
got = ship._added_lines(evil)["a.py"]
check("header-lookalike added lines scanned", GH in got and SSN in got)
check("unicode line separators don't truncate",
      SSN in ship._added_lines("+++ b/a\n@@ -0,0 +1 @@\n+x\u2028" + SSN + "\n")["a"])

# --- real git: add-then-remove history, binary-by-attributes, non-UTF-8
tmp = Path(tempfile.mkdtemp(prefix="coxd-pii-git-"))
GENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x.test",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x.test"}


def g(*a: str) -> None:
    subprocess.run(["git", *a], cwd=tmp, check=True, capture_output=True, env=GENV)


g("init", "-q", "-b", "main")
(tmp / "a.txt").write_text("base\n")
g("add", ".")
g("commit", "-qm", "base")
g("update-ref", "refs/remotes/origin/main", "HEAD")
g("checkout", "-qb", "coxd/x")
(tmp / "a.txt").write_text("base\nkey=" + GH + "\n")
(tmp / ".gitattributes").write_text("b.env -diff\n")
(tmp / "b.env").write_text("s=" + AWS + "\n")
(tmp / "l1.txt").write_bytes(b"caf\xe9 " + SSN.encode() + b"\n")
g("add", ".")
g("commit", "-qm", "add")
(tmp / "a.txt").write_text("base\n")
(tmp / "b.env").unlink()
g("rm", "-q", "--cached", "b.env", "--ignore-unmatch")
g("add", "-A")
g("commit", "-qm", "remove")
items = ship._pii_items(tmp, "origin/main", "refs/heads/coxd/x", "t", "b")
found = {(h.rule, h.location) for h in pii.scan(items, [])}
check("add-then-remove history is caught", ("secret", "diff:a.txt") in found)
check("-diff attribute file still scanned", ("secret", "diff:b.env") in found)
check("non-UTF-8 text scanned, no crash", ("ssn", "diff:l1.txt") in found)
try:
    ship._pii_items(tmp, "origin/nope", "refs/heads/coxd/x", "t", "b")
    check("unresolvable base raises (fail closed)", False)
except Exception:
    check("unresolvable base raises (fail closed)", True)


# --- base resolution: non-main default branch via origin/HEAD
alt = Path(tempfile.mkdtemp(prefix="coxd-pii-alt-"))
for cmd in (["init", "-q", "-b", "trunk"],):
    subprocess.run(["git", *cmd], cwd=alt, check=True, capture_output=True, env=GENV)
(alt / "f").write_text("x\n")
for cmd in (["add", "."], ["commit", "-qm", "b"],
            ["update-ref", "refs/remotes/origin/trunk", "HEAD"],
            ["symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk"]):
    subprocess.run(["git", *cmd], cwd=alt, check=True, capture_output=True, env=GENV)
check("non-main default branch resolves via origin/HEAD",
      ship._resolve_base(alt, None) == "origin/HEAD")
check("explicit target branch preferred", ship._resolve_base(alt, "trunk") == "origin/trunk")
try:
    ship._resolve_base(tmp.parent / "nonexistent-dir", None)
    check("no base resolves → raises", False)
except Exception:
    check("no base resolves → raises", True)

# --- merge resolution (visible only in the merge's first-parent diff) is scanned
g("checkout", "-q", "-b", "side", "origin/main")
(tmp / "side.txt").write_text("s\n")
g("add", "-A")
g("commit", "-qm", "side")
g("checkout", "-q", "coxd/x")
g("merge", "--no-ff", "--no-commit", "side")
(tmp / "evil.txt").write_text("k=" + ANT + "\n")
g("add", "-A")
g("commit", "-qm", "merge")
g("rm", "-q", "evil.txt")
g("commit", "-qm", "undo")
items = ship._pii_items(tmp, "origin/main", "refs/heads/coxd/x", "t", "b")
check("merge resolution scanned", any(h.rule == "secret" and h.location == "diff:evil.txt"
                                      for h in pii.scan(items, [])))

# --- changed file paths are scanned; a hitting path is never named in a location
(tmp / "zorblax-notes.txt").write_text("hello " + SSN + "\n")
g("add", "-A")
g("commit", "-qm", "named")
items = ship._pii_items(tmp, "origin/main", "refs/heads/coxd/x", "t", "b", ["zorblax"])
hits = pii.scan(items, ["zorblax"])
check("path hit reported neutrally",
      any(h.rule == "denylist" and h.location.startswith("path:") for h in hits)
      and any(h.rule == "ssn" and h.location.startswith("diff:path:") for h in hits)
      and not any("zorblax" in h.location for h in hits)
      and not any("zorblax" in k for k in items))

# --- ship() integration with stubbed git/gh
store.create_task("t1", "repo", "brief", "/wt", repo_path="/repo/x")
calls: list[list[str]] = []
state = {"diff": "", "log": "msg", "fail": False}


def fake_items(repo_path, base, ref, title, body, deny=None, exclude=None, skip_out=None):
    if state["fail"]:
        raise RuntimeError("boom")
    items = {f"diff:{p}": t for p, t in ship._added_lines(state["diff"]).items()}
    items["commit:0"] = state["log"]
    items["pr-title"], items["pr-body"] = title, body
    return items


def fake_run(cmd, *a, **k):
    calls.append(list(cmd))
    if cmd[:3] == ["git", "remote", "get-url"]:
        return SimpleNamespace(returncode=0, stdout="git@github.com:o/r", stderr="")
    return SimpleNamespace(returncode=0, stdout="https://github.com/o/r/pull/1", stderr="")


def hunk(path: str, line: str) -> str:
    return f"diff --git a/{path} b/{path}\n+++ b/{path}\n@@ -0,0 +1 @@\n+{line}\n"


_real_build_body = ship._build_body
ship._pii_items = fake_items
ship._git_text = lambda *a: "abc123\n"  # pinned sha for the stubbed integration
ship.subprocess.run = fake_run
ship._greenlight = lambda t, wt: ("", "", [])
ship._build_body = lambda t, wt, h="", **kw: "body"


def pushed() -> bool:
    return any(c[:2] == ["git", "push"] or c[:3] == ["gh", "pr", "create"] for c in calls)


def evs(tid: str) -> str:
    return json.dumps(store.events(tid), default=str)


state["diff"] = hunk("f.py", "tok = '" + GH + "'")
out, _ = ship.ship("t1")
check("hit: no push/pr, pii-block", out == "pii-block" and not pushed())
ev = evs("t1")
check("event has no matched text, has location", GH not in ev and "diff:f.py" in ev)

state["diff"] = ""
calls.clear()
out, _ = ship.ship("t1")
check("missing denylist: clean ship proceeds", out == "pr" and pushed())
check("denylist-missing event emitted", "pii-denylist-missing" in evs("t1"))

state["diff"] = hunk("f.py", "ssn " + SSN)  # pattern rules still run, no denylist
calls.clear()
out, _ = ship.ship("t1")
check("missing denylist still runs patterns", out == "pii-block" and not pushed())

Path(os.environ["COXD_HOME"], "pii-denylist.txt").write_text("# c\nzorblax\n")
state["diff"] = hunk("f.py", "hi Zorblax")
out, _ = ship.ship("t1")
check("denylist file loaded fresh", out == "pii-block")

state["diff"] = ""
state["log"] = "fix " + SSN
out, _ = ship.ship("t1")
check("commit message scanned", out == "pii-block")
state["log"] = "msg"

state["fail"] = True
calls.clear()
out, _ = ship.ship("t1")
check("scan error blocks", out == "pii-scan-error" and not pushed())
state["fail"] = False


# --- owner allow-list (pii-allow.txt)
check("missing allow file → no overrides", pii.load_allow() == set())
state["diff"] = hunk("f.py", "ssn " + SSN)
Path(os.environ["COXD_HOME"], "pii-allow.txt").write_text(
    "# owner\nssn|diff:f.py|other-task\nsecret|diff:f.py|t1\n")
calls.clear()
out, _ = ship.ship("t1")
check("allow for other task / secret rule does not apply", out == "pii-block" and not pushed())
Path(os.environ["COXD_HOME"], "pii-allow.txt").write_text("ssn|diff:f.py|t1\n")
calls.clear()
out, _ = ship.ship("t1")
ev = evs("t1")
check("exact allow line skips hit, event records rule+location only",
      out == "pr" and pushed() and "pii-allowed" in ev and SSN not in ev)
state["diff"] = hunk("f.py", "tok " + GH)
Path(os.environ["COXD_HOME"], "pii-allow.txt").write_text("secret|diff:f.py|t1\n")
out, _ = ship.ship("t1")
check("secret hit can never be allowed", out == "pii-block")
Path(os.environ["COXD_HOME"], "pii-allow.txt").unlink()
state["diff"] = ""
check("worker-side env never sees the real COXD_HOME (allow file unreachable)",
      envscrub.scrubbed_env()["COXD_HOME"] != os.environ["COXD_HOME"])


# --- review round: long group runs don't hang; pinned sha; quoted/UTF-8 paths

def _best_of_3(n: int) -> tuple[float, set[str]]:
    best, res = float("inf"), set()
    for _ in range(3):
        t0 = time.perf_counter()
        res = rules("1 " * n)
        best = min(best, time.perf_counter() - t0)
    return best, res


# Scaling check (machine-load independent): 4x the input must cost < 12x the time.
# Catches quadratic-or-worse backtracking without an absolute wall-clock limit.
_t1, _r1 = _best_of_3(50000)
_t4, _r4 = _best_of_3(200000)
check("long run of groups is linear-ish", _r1 == set() and _r4 == set() and _t4 < 12 * _t1 + 0.05)
check("all-zero span not a card", rules("0000 0000 0000 0000") == set())
q = 'diff --git a/x b/x\n+++ "b/we\\tird.txt"\n@@ -0,0 +1 @@\n+hi\n'
check("quoted header path unquoted", "we\\tird.txt" in ship._added_lines(q))
pushes = [c for c in calls if c[:2] == ["git", "push"]]
check("push pins the scanned sha", bool(pushes) and pushes[-1][-1] == "abc123:refs/heads/coxd/t1")
# --- name in a review finding: body-only hit → findings dropped, PR opens
import lane  # noqa: E402

check("reviewer prompt has the no-names rule", "Never write people's names" in lane._CRITERIA)
check("planner prompt has the no-names rule", "Never write people's names" in lane._PLAN_PROMPT)
check("planner prompt has the invented-identifiers rule",
      "Never copy an id, email or name" in lane._PLAN_PROMPT)

ship._build_body = _real_build_body
ship._test_evidence = lambda wt: "evidence"
store.create_task("t2", "repo", "brief", "/wt", repo_path="/repo/x")
FINDINGS = [{"severity": "med", "pillar": "advisory", "file": "a.py", "line": 3,
             "summary": "docs mention Zorblax by name"},
            {"severity": "low", "summary": "nit"}]
store.set_review("t2", "approve", FINDINGS)
state["diff"] = ""
calls.clear()
out, url = ship.ship("t2")
create = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
body = create[-1][create[-1].index("--body") + 1] if create else ""
ev = evs("t2")
check("name in finding: PR still opens", out == "pr" and url and bool(create))
check("body dropped the finding text", "zorblax" not in body.lower() and "nit" not in body)
check("body keeps verdict + severity counts + gate section",
      "approve" in body and "1 med, 1 low" in body and "### Gate results" in body)
check("pii-body-redacted event, rule+location only, no name",
      "pii-body-redacted" in ev and "pr-body" in ev and "pii-block" not in ev
      and "orblax" not in ev)

# name also in the diff → still blocks (even though the body is redactable)
state["diff"] = hunk("f.py", "hi Zorblax")
calls.clear()
store.create_task("t3", "repo", "brief", "/wt", repo_path="/repo/x")
store.set_review("t3", "approve", FINDINGS)
out, _ = ship.ship("t3")
check("diff hit still blocks", out == "pii-block" and not pushed())
check("diff hit: no redaction event", "pii-body-redacted" not in evs("t3"))
state["diff"] = ""

# name in the summary (kept part of the body) → redaction can't help → block as today
store.create_task("t4", "repo", "brief", "/wt", repo_path="/repo/x")
store.set_review("t4", "approve", FINDINGS)
with store._conn() as c:
    c.execute("UPDATE tasks SET summary=? WHERE id=?", ("done for Zorblax", "t4"))
calls.clear()
out, _ = ship.ship("t4")
check("hit survives redaction → pii-block", out == "pii-block" and not pushed()
      and "pii-body-redacted" not in evs("t4"))

# --- a denylisted term in the task id is in the pushed branch name (coxd/<id>): blocks
Path(os.environ["COXD_HOME"], "pii-denylist.txt").write_text("# c\nzork\n")
store.create_task("t-zork-1", "repo", "brief", "/wt", repo_path="/repo/x")
state["diff"] = ""
calls.clear()
out, _ = ship.ship("t-zork-1")
ev = evs("t-zork-1")
check("term in task id (footer + branch) → pii-block, nothing pushed",
      out == "pii-block" and not pushed() and "pii-body-redacted" not in ev)
check("no term logged", "zork" not in ev.lower())

# the same term in the summary (not the id) still blocks
store.create_task("t-zork-2", "repo", "brief", "/wt", repo_path="/repo/x")
with store._conn() as c:
    c.execute("UPDATE tasks SET summary=? WHERE id=?", ("done for zork", "t-zork-2"))
calls.clear()
out, _ = ship.ship("t-zork-2")
check("term in summary still pii-block", out == "pii-block" and not pushed())

# --- GitHub URL / owner/repo#N references are normalised before the scan
nr = ship._normalise_refs
check("norm: own-repo URL → #N",
      nr("see https://github.com/zork/repo/pull/12.", "repo") == "see #12.")
check("norm: own-repo issues URL → #N",
      nr("https://github.com/zork/repo/issues/5", "repo") == "#5")
check("norm: own-repo short → #N", nr("fixes zork/repo#12", "repo") == "fixes #12")
check("norm: other repo → repo#N",
      nr("https://github.com/zork/other/issues/7 and zork/other#7", "repo")
      == "other#7 and other#7")
check("norm: own repo compare is case-insensitive", nr("zork/Repo#3", "REPO") == "#3")
check("norm: URL fragment dropped",
      nr("https://github.com/zork/repo/pull/9#issuecomment-1", "repo") == "#9")
code = "```\nzork/repo#12\n```\nand `zork/repo#12` here"
check("norm: fenced + inline code untouched", nr(code, "repo") == code)
check("norm: unclosed fence is code", nr("a zork/repo#1\n```\nzork/repo#12", "repo")
      == "a #1\n```\nzork/repo#12")
check("norm: prose without refs unchanged",
      nr("plain text #4 zork", "repo") == "plain text #4 zork")
check("norm: file path before # not a ref (preceded by slash)",
      nr("see x/a/b#3", "repo") == "see x/a/b#3")
check("norm: empty text", nr("", "repo") == "")
check("norm: non-github URL untouched",
      nr("https://example.com/zork/repo/pull/12", "repo")
      == "https://example.com/zork/repo/pull/12")

ship._build_body = _real_build_body
state["diff"] = ""
REFS = [{"severity": "low", "summary": "see zork/repo#12 and https://github.com/zork/other/pull/3"}]
store.create_task("t-ref-1", "repo", "brief", "/wt", repo_path="/repo/x")
store.set_review("t-ref-1", "approve", REFS)
with store._conn() as c:
    c.execute("UPDATE tasks SET summary=? WHERE id=?",
              ("Fixes https://github.com/zork/repo/pull/12 and zork/repo#12.", "t-ref-1"))
calls.clear()
out, _ = ship.ship("t-ref-1")
create = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
body = create[-1][create[-1].index("--body") + 1] if create else ""
ev = evs("t-ref-1")
check("refs with denylisted owner: PR opens, no block", out == "pr" and bool(create)
      and "pii-block" not in ev and "pii-body-redacted" not in ev)
check("refs normalised in summary + findings, owner gone",
      "Fixes #12 and #12." in body and "see #12 and other#3" in body
      and "zork" not in body.lower())

# a reference plus a real (non-URL) hit in the summary still blocks
store.create_task("t-ref-2", "repo", "brief", "/wt", repo_path="/repo/x")
with store._conn() as c:
    c.execute("UPDATE tasks SET summary=? WHERE id=?",
              ("zork/repo#12 written for zork", "t-ref-2"))
calls.clear()
out, _ = ship.ship("t-ref-2")
check("non-reference hit still blocks", out == "pii-block" and not pushed())

# normalised ref in findings + a real hit elsewhere in findings → existing redaction path
store.create_task("t-ref-3", "repo", "brief", "/wt", repo_path="/repo/x")
store.set_review("t-ref-3", "approve", [
    {"severity": "low", "summary": "see zork/repo#12"},
    {"severity": "med", "summary": "mentions zork directly"}])
calls.clear()
out, _ = ship.ship("t-ref-3")
create = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
body = create[-1][create[-1].index("--body") + 1] if create else ""
check("finding hit still goes via pii-body-redacted",
      out == "pr" and "pii-body-redacted" in evs("t-ref-3") and "zork" not in body.lower())

# the redacted body also normalises the summary
store.create_task("t-ref-4", "repo", "brief", "/wt", repo_path="/repo/x")
rb = ship._redacted_body({**store.get_task("t-ref-4"), "summary": "zork/repo#12"},
                         Path("/wt"), "", [])
check("_redacted_body normalises refs", "#12" in rb and "zork" not in rb.lower())

check("worker brief tells the worker to use #N, not URLs",
      "#N" in lane._PREAMBLE and "GitHub URLs" in lane._PREAMBLE)
check("worker brief carries the merge-commit rule",
      'git merge -m "Merge main into <branch>" origin/main' in lane._PREAMBLE)
ship._build_body = lambda t, wt, h="", **kw: "body"
Path(os.environ["COXD_HOME"], "pii-denylist.txt").write_text("# c\nzorblax\n")

# --- slug cut at a word boundary
import dispatch  # noqa: E402

title = "fix the handling intake zorkmid pipeline"
naive = dispatch.re.sub(r"[^a-z0-9]+", "-", title.lower())[:28].strip("-")
slug = dispatch._slug(title)
check("naive cut would end mid-word on the fragment", naive.endswith("-zork"))
check("slug ends on a whole word", slug != naive and not slug.endswith("zork")
      and all(w in title.split() for w in slug.split("-")))
check("slug within limit", len(slug) <= 28)
check("slug cut exactly on a word end is kept",
      dispatch._slug("aaaaaa bbbbbb cccccc ddddddd eeee") == "aaaaaa-bbbbbb-cccccc-ddddddd")
check("short title kept whole", dispatch._slug("Fix the bug!") == "fix-the-bug")
check("single long word hard-cut", dispatch._slug("x" * 40) == "x" * 28)
check("empty title → task", dispatch._slug("") == "task" and dispatch._slug("!!!") == "task")

ship._build_body = lambda t, wt, h="", **kw: "body"

ship._build_body = lambda t, wt, h="", **kw: 1 / 0
calls.clear()
out, _ = ship.ship("t1")
check("body-build error blocks as pii-scan-error", out == "pii-scan-error" and not pushed())

print("FAILED" if fails else "all ok")
sys.exit(1 if fails else 0)
