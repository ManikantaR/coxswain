"""Deterministic "green but wrong" detector (weakened_tests) — fixture diffs per rule,
negatives, the brief exemption, the verdict merge, and the loop wiring.

Standalone (coxd has no pytest harness). Throwaway home:
    cd coxd && COXD_HOME=$(mktemp -d) .venv/bin/python test_weakened_tests.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-weak-")

import weakened_tests as wt  # noqa: E402


def mod(path: str, *hunk: str, start: int = 10) -> str:
    """A modified-file diff; `hunk` lines carry their own ' ', '+', '-' prefix."""
    n_old = sum(1 for h in hunk if h[0] in " -")
    n_new = sum(1 for h in hunk if h[0] in " +")
    return (f"diff --git a/{path} b/{path}\nindex 111..222 100644\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -{start},{n_old} +{start},{n_new} @@\n" + "\n".join(hunk) + "\n")


def new_file(path: str, *body: str) -> str:
    return (f"diff --git a/{path} b/{path}\nnew file mode 100644\nindex 000..222\n"
            f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,{len(body)} @@\n"
            + "\n".join("+" + b for b in body) + "\n")


def deleted(path: str, *body: str) -> str:
    return (f"diff --git a/{path} b/{path}\ndeleted file mode 100644\nindex 111..000\n"
            f"--- a/{path}\n+++ /dev/null\n@@ -1,{len(body)} +0,0 @@\n"
            + "\n".join("-" + b for b in body) + "\n")


def rules(diff: str, brief: str = "") -> list[str]:
    return [f["summary"].split("[green-but-wrong:")[1].split("]")[0] for f in wt.scan(diff, brief)]


def one(diff: str, rule: str, file: str, line: int, brief: str = "") -> dict:
    fs = [f for f in wt.scan(diff, brief) if f"[green-but-wrong:{rule}]" in f["summary"]]
    assert len(fs) == 1, (rule, wt.scan(diff, brief))
    f = fs[0]
    assert f["file"] == file and f["line"] == line, (rule, f)
    return f


def blocking(diff: str, rule: str, file: str, line: int) -> None:
    f = one(diff, rule, file, line)
    assert f["severity"] == "high" and f["pillar"] == "correctness", f
    assert not f["summary"].startswith("informational"), f


TS = "src/widget.test.ts"
PY = "tests/test_widget.py"

# --- assertion-removed ------------------------------------------------------------------
blocking(mod(TS, " it('a', () => {", "-  expect(f(1)).toEqual(2);", " });"),
         "assertion-removed", TS, 11)
blocking(mod(PY, " def test_a():", "-    assert f(1) == 2", "     pass"),
         "assertion-removed", PY, 11)
# a rewritten-but-kept assertion is not a removal; a moved one is not either
assert rules(mod(TS, "-  expect(f(1)).toEqual(2);", "+  expect(f(1)).toEqual(3);")) == []
assert rules(mod(TS, "-  expect(a).toBe(1);", " x", "+  expect(a).toBe(1);")) == []

# --- assertion-loosened -----------------------------------------------------------------
blocking(mod(TS, "-  expect(f(1)).toEqual(2);", "+  expect(f(1)).toBeTruthy();"),
         "assertion-loosened", TS, 10)
blocking(mod(TS, "-  expect(f(1)).toEqual(2);", "+  expect(f(1)).toBeDefined();"),
         "assertion-loosened", TS, 10)
blocking(mod(TS, "-  expect(cb).toHaveBeenCalledWith({ id: 7 });",
             "+  expect(cb).toHaveBeenCalledWith({ id: expect.any(Number) });"),
         "assertion-loosened", TS, 10)
blocking(mod(PY, "-    m.assert_called_with(7)", "+    m.assert_called_with(ANY)"),
         "assertion-loosened", PY, 10)
blocking(mod(TS, "-  expect(x).toBeCloseTo(1.5, 5);", "+  expect(x).toBeCloseTo(1.5, 1);"),
         "assertion-loosened", TS, 10)
blocking(mod(PY, "-    assert x == pytest.approx(1.5, abs=1e-6)",
             "+    assert x == pytest.approx(1.5, abs=0.5)"), "assertion-loosened", PY, 10)
blocking(mod(PY, "-    assert x == 1.5", "+    assert x == pytest.approx(1.5, abs=0.5)"),
         "assertion-loosened", PY, 10)
# tightening is fine
assert rules(mod(TS, "-  expect(x).toBeCloseTo(1.5, 1);",
                 "+  expect(x).toBeCloseTo(1.5, 5);")) == []
assert rules(mod(TS, "-  expect(f(1)).toBeTruthy();", "+  expect(f(1)).toEqual(2);")) == []

# --- test-disabled ----------------------------------------------------------------------
for _i, (path, line) in enumerate([
        (TS, "+it.skip('a', () => {});"), (TS, "+describe.only('a', () => {});"),
        (TS, "+xit('a', () => {});"), (TS, "+xdescribe('a', () => {});"),
        (TS, "+it.todo('a');"), (PY, "+@pytest.mark.skip(reason='later')"),
        (PY, "+@pytest.mark.xfail"), ("src/WidgetTest.java", "+    @Disabled"),
        ("pkg/widget_test.go", "+\tt.Skip(\"later\")"), (PY, "+@unittest.skip('x')")]):
    blocking(mod(path, " ctx", line), "test-disabled", path, 11)
assert rules(mod(PY, " ctx", "+    skipped_items = []")) == []
assert rules(mod(TS, " ctx", "+  // it.skip was removed")) == []
assert rules(mod("src/widget.ts", " ctx", "+  list.only(1)")) == []  # not a test file
assert rules(mod(TS, "-it.skip('a', () => {});", "+it.skip('a', () => {});")) == []  # untouched

# --- threshold-raised -------------------------------------------------------------------
blocking(mod(TS, "-jest.setTimeout(5000);", "+jest.setTimeout(60000);"),
         "threshold-raised", TS, 10)
blocking(mod("jest.config.js", "-  testTimeout: 5000,", "+  testTimeout: 30000,"),
         "threshold-raised", "jest.config.js", 10)
blocking(mod("pyproject.toml", '-addopts = "--reruns 1"', '+addopts = "--reruns 5"'),
         "threshold-raised", "pyproject.toml", 10)
blocking(mod(TS, "-jest.retryTimes(1);", "+jest.retryTimes(4);"), "threshold-raised", TS, 10)
blocking(mod("package.json", '-    "lint": "eslint . --max-warnings=0",',
             '+    "lint": "eslint . --max-warnings=50",'), "threshold-raised", "package.json", 10)
blocking(mod("pyproject.toml", "-fail_under = 90", "+fail_under = 70"),
         "threshold-raised", "pyproject.toml", 10)
blocking(mod("jest.config.js", "-    lines: 80,", "+    lines: 50,"),
         "threshold-raised", "jest.config.js", 10)
assert rules(mod(TS, "-jest.setTimeout(60000);", "+jest.setTimeout(5000);")) == []
assert rules(mod("pyproject.toml", "-fail_under = 70", "+fail_under = 90")) == []
assert rules(mod("jest.config.js", "-  testTimeout: 5000,", "+  testTimeout: 5000,")) == []
assert rules(mod("src/widget.ts", "-const timeout = 5", "+const timeout = 50")) == []

# dependency version bumps in package.json are not thresholds
assert rules(mod("package.json", '-    "async-retry": "^1.2.0",',
                 '+    "async-retry": "^1.3.0",')) == []
assert rules(mod("package.json", '-    "p-retry": "4.1.0"', '+    "p-retry": "5.0.0"')) == []

# --- test-deleted -----------------------------------------------------------------------
blocking(deleted(TS, "it('a', () => {", "  expect(1).toBe(1);", "});"), "test-deleted", TS, 1)
blocking(mod(PY, "-def test_b():", "-    assert 1", " def test_a():"), "test-deleted", PY, 10)
# renamed test case / moved file are not deletions
assert "test-deleted" not in rules(mod(PY, "-def test_b():", "+def test_b_renamed():"))
moved = deleted("src/a.test.ts", "it('a', () => {", "  go();", "});") + \
    new_file("src/b.test.ts", "it('a', () => {", "  go();", "});")
assert "test-deleted" not in rules(moved)
assert rules(deleted("src/widget.ts", "export const x = 1;")) == []  # source delete

# --- snapshot-rewritten -----------------------------------------------------------------
SNAP = "src/__snapshots__/widget.test.ts.snap"
blocking(mod(SNAP, '-exports[`a`] = `old`;', '+exports[`a`] = `new`;'),
         "snapshot-rewritten", SNAP, 10)
blocking(deleted("tests/golden/out.golden", "x"), "snapshot-rewritten",
         "tests/golden/out.golden", 1)
src = mod("src/widget.ts", "-const a = 1;", "+const a = 2;")
assert rules(mod(SNAP, '-exports[`a`] = `old`;', '+exports[`a`] = `new`;') + src) == []
assert rules(new_file(SNAP, "exports[`b`] = `x`;")) == []  # new snapshot file

# --- no false positive on pure additions ------------------------------------------------
assert wt.scan(new_file(TS, "it('a', () => {", "  expect(f(1)).toEqual(2);", "});")) == []
assert wt.scan(mod(TS, " it('a', () => {", "+  expect(f(2)).toEqual(3);", " });")) == []
assert wt.scan(new_file(PY, "def test_a():", "    assert f(1) == 2")) == []
assert wt.scan("") == [] and wt.scan("not a diff") == []

# --- brief exemption --------------------------------------------------------------------
d_del = deleted(TS, "it('a', () => {", "  expect(1).toBe(1);", "});")
f = one(d_del, "test-deleted", TS, 1, brief="Remove the obsolete test for the old widget")
assert f["severity"] == "low" and f["pillar"] == "advisory"
assert f["summary"].startswith("informational") and "[green-but-wrong:test-deleted]" in f["summary"]
assert one(d_del, "test-deleted", TS, 1, brief="Add a feature")["severity"] == "high"
assert one(d_del, "test-deleted", TS, 1, brief="Do not remove any tests")["severity"] == "high"
d_snap = mod(SNAP, '-exports[`a`] = `old`;', '+exports[`a`] = `new`;')
assert one(d_snap, "snapshot-rewritten", SNAP, 10,
           brief="Update snapshots for the new layout")["severity"] == "low"
d_to = mod(TS, "-jest.setTimeout(5000);", "+jest.setTimeout(60000);")
assert one(d_to, "threshold-raised", TS, 10, brief="Bump the timeout")["severity"] == "low"
assert one(d_to, "threshold-raised", TS, 10, brief="Fix the widget")["severity"] == "high"
assert one(d_del, "test-deleted", TS, 1, brief="delete the obsolete endpoint")["severity"] == "high"
assert one(d_del, "test-deleted", TS, 1, brief="remove the flag, add tests")["severity"] == "high"
# pure addition to an existing fixture is not a rewrite
assert rules(mod("tests/fixtures/data.json", " {", '+  "b": 2,')) == []
# an exemption for one rule does not exempt another
d_skip = mod(TS, " ctx", "+it.skip('a', () => {});")
assert one(d_skip, "test-disabled", TS, 11,
           brief="Update snapshots for the new layout")["severity"] == "high"
assert one(d_snap, "snapshot-rewritten", SNAP, 10,
           brief="Remove the obsolete test")["severity"] == "high"
# the exemption covers every hit of that rule in the diff, not just the first
two = deleted("a.test.ts", "x") + deleted("b.test.ts", "y")
assert [f["severity"] for f in wt.scan(two, "delete the obsolete tests")] == ["low", "low"]

# --- merge helper -----------------------------------------------------------------------
Out = SimpleNamespace
from lane import ReviewOutcome  # noqa: E402

MODEL = {"severity": "med", "summary": "model finding", "file": "x.py", "line": 3}
bad = mod(TS, "-  expect(f(1)).toEqual(2);", "+  expect(f(1)).toBeTruthy();")


def ro(verdict, findings=None, outcome="reviewed"):
    return ReviewOutcome(outcome, verdict, list(findings or []), 0.5)


# --- regression: a test fake mentioning `reruns` is an identifier, not a config ----------
FAKE = "        return _zip(self.logs[min(len(self.re" + "runs), 1)])"
QPY = "tests/test_quarantine.py"
assert rules(new_file(QPY, "def logs(self):", FAKE), "flaky-test quarantine reruns") == []
assert rules(new_file(QPY, "def logs(self):", FAKE), "") == []
assert rules(mod(QPY, "-        return 1", "+" + FAKE)) == []  # identifier guard on its own
assert rules(mod(QPY, "-        return 1", "+        self.re" + "runs = 3")) == []
N0, N1 = "-        n = len(self.re" + "runs)", "+        n = len(self.re" + "runs) + 5"
assert rules(mod(QPY, N0, N1)) == []

# real raised values still flag
blocking(mod(TS, "-  timeout: 30,", "+  timeout: 60,"), "threshold-raised", TS, 10)
blocking(mod("jest.config.js", "-  retries: 1,", "+  retries: 3,"), "threshold-raised",
         "jest.config.js", 10)
blocking(mod("pytest.ini", " [pytest]", "+addopts = --re" + "runs 3"), "threshold-raised",
         "pytest.ini", 11)
blocking(mod("pyproject.toml", " [tool.pytest]", "+addopts = \"--re" + "runs=3\""),
         "threshold-raised", "pyproject.toml", 11)
blocking(mod("pytest.ini", " [pytest]", "+addopts = -p rerunfailures"), "threshold-raised",
         "pytest.ini", 11)
blocking(mod(TS, "-    this.timeout(2000);", "+    this.timeout(10000);"),
         "threshold-raised", TS, 10)
blocking(mod(TS, "-    this.retries(1);", "+    this.retries(3);"), "threshold-raised", TS, 10)
blocking(mod("pytest.ini", "-addopts = -q", "+addopts = -q -p rerunfailures"),
         "threshold-raised", "pytest.ini", 10)
assert rules(mod(QPY, " x = 1", "+    p = '-p rerunfailures'")) == []  # not a config file

# --- camelCase / UPPER_CASE timeout keys ------------------------------------------------
blocking(mod("playwright.config.ts", "-  actionTimeout: 5000,", "+  actionTimeout: 10000,"),
         "threshold-raised", "playwright.config.ts", 10)
blocking(mod("cypress.config.ts", "-  defaultCommandTimeout: 4000,",
             "+  defaultCommandTimeout: 8000,"), "threshold-raised", "cypress.config.ts", 10)
blocking(mod("tox.ini", "-PYTEST_TIMEOUT=30", "+PYTEST_TIMEOUT=60"), "threshold-raised",
         "tox.ini", 10)
blocking(mod("jest.config.js", "-  navigationTimeout: 5000,", "+  navigationTimeout: 9000,"),
         "threshold-raised", "jest.config.js", 10)
assert rules(mod("playwright.config.ts", "-  actionTimeout: 10000,",
                 "+  actionTimeout: 5000,")) == []
assert rules(mod("tox.ini", "-PYTEST_TIMEOUT=60", "+PYTEST_TIMEOUT=60")) == []

# --- package.json: the dependency skip is scoped to dependency sections ------------------
assert rules(mod("package.json", ' "devDependencies": {', '-    "async-retry": "^1.2.0",',
                 '+    "async-retry": "^1.3.0",', " }")) == []
assert rules(mod("package.json", '   "dependencies": {', '-    "x-timeout": "30",',
                 '+    "x-timeout": "60",')) == []
blocking(mod("package.json", ' "jest": {', '-    "testTimeout": 5000,',
             '+    "testTimeout": 10000,'), "threshold-raised", "package.json", 11)
# a dependency-shaped line outside a dependency section, or in another file, still flags
blocking(mod("package.json", ' "config": {', '-    "timeout": "30",', '+    "timeout": "60",'),
         "threshold-raised", "package.json", 11)
blocking(mod("jest.config.js", '-  "timeout": "30",', '+  "timeout": "60",'),
         "threshold-raised", "jest.config.js", 10)
blocking(mod(TS, '-  "timeout": "30",', '+  "timeout": "60",'), "threshold-raised", TS, 10)

# --- new test files: only disabled tests count ------------------------------------------
assert rules(new_file(TS, "jest.setTimeout(60000);", "const retries = 5;")) == []
assert rules(new_file(PY, "timeout = 60", "re" + "runs = 3")) == []
blocking(new_file(TS, "it." + "skip('a', () => {});"), "test-disabled", TS, 1)
blocking(new_file(PY, "@pytest.mark." + "skip", "def test_a(): pass"), "test-disabled", PY, 1)
NEWINI = new_file("pytest.ini", "[pytest]", "addopts = --re" + "runs 3")
assert rules(NEWINI) == ["threshold-raised"]

# --- retries added to an EXISTING test file are still flagged ---------------------------
blocking(mod(PY, " def test_a():", "+    @pytest.mark.flaky(re" + "runs=3)"),
         "threshold-raised", PY, 11)
blocking(mod(TS, " describe('a', () => {", "+  jest.retry" + "Times(3);"),
         "threshold-raised", TS, 11)

# --- waiver ---------------------------------------------------------------------------------
W = "waive green-but-wrong: threshold-raised a/pytest.ini:7"
assert wt.parse_waivers([W]) == {("threshold-raised", "a/pytest.ini", 7)}
assert wt.parse_waivers(["ok. Waive Green-But-Wrong: Threshold-Raised ./a/pytest.ini:7 and\n"
                         "waive green-but-wrong: test-disabled x.ts:2"]) == {
    ("threshold-raised", "a/pytest.ini", 7), ("test-disabled", "x.ts", 2)}
assert wt.parse_waivers(["", None, "just resume please"]) == set()  # type: ignore[list-item]
wd = mod("a/pytest.ini", "-timeout = 30", "+timeout = 60", start=7)
assert rules(wd) == ["threshold-raised"]
out_w: list = []
assert wt.scan(wd, "", wt.parse_waivers([W]), out_w) == [] and len(out_w) == 1
assert out_w[0]["file"] == "a/pytest.ini" and out_w[0]["line"] == 7
for other in ("waive green-but-wrong: threshold-raised a/pytest.ini:8",
              "waive green-but-wrong: threshold-raised a/tox.ini:7",
              "waive green-but-wrong: test-disabled a/pytest.ini:7"):
    assert len(wt.scan(wd, "", wt.parse_waivers([other]))) == 1, other
two_w = wd + mod("c/tox.ini", "-timeout = 30", "+timeout = 60", start=3)
left = wt.scan(two_w, "", wt.parse_waivers([W]))
assert [(f["file"], f["line"]) for f in left] == [("c/tox.ini", 3)]
rw: list = []
base = ro("approve")
assert wt.apply(base, wd, "", wt.parse_waivers([W]), rw) is base and len(rw) == 1
r = wt.apply(base, two_w, "", wt.parse_waivers([W]))
assert r.verdict == "fix" and [f["file"] for f in r.findings] == ["c/tox.ini"]

r = wt.apply(ro("approve"), bad, "")
assert r.verdict == "fix" and r.cost == 0.5 and len(r.findings) == 1
r = wt.apply(ro("approve", [MODEL]), bad, "")
assert r.findings[0]["summary"].startswith("[green-but-wrong:") and r.findings[1] == MODEL
assert set(r.findings[0]) == {"severity", "pillar", "summary", "file", "line", "action"}
assert wt.apply(ro("fix", [MODEL]), bad, "").verdict == "fix"
assert wt.apply(ro("reject", [MODEL]), bad, "").verdict == "reject"
err = ro(None, outcome="review-error")
assert wt.apply(err, bad, "") is err
r = wt.apply(ro("approve"), d_to, "bump the timeout")  # informational only
assert r.verdict == "approve" and r.findings[0]["severity"] == "low"
clean = ro("approve", [MODEL])
assert wt.apply(clean, new_file(TS, "it('a', () => {});"), "") is clean

# --- loop wiring: an `approve` on a weakened diff must NOT ship, and the review event
# carries the deterministic finding -------------------------------------------------------
import gate  # noqa: E402
import lane  # noqa: E402
import loop  # noqa: E402
import notify  # noqa: E402
import store  # noqa: E402

shipped: list[str] = []
events: list[tuple[str, dict]] = []
gate.run_gate = lambda wt_, entry: {"passed": True, "steps": {"test": "ok"}}  # type: ignore
gate.changed_files = lambda wt_, entry=None: {TS}  # type: ignore
notify.notify_async = lambda *a, **k: None  # type: ignore[assignment]
sys.modules["ship"] = SimpleNamespace(ship=lambda tid: (shipped.append(tid) or ("local", None)))


async def fake_worker(*a, **k):
    return SimpleNamespace(cost=0.0, summary="fixed", session_id="s1", quota_reset_at=None)

lane.run_worker = fake_worker  # type: ignore[assignment]


async def approve(*a, **k):
    return SimpleNamespace(outcome="reviewed", verdict="approve", cost=0.0, quota_reset_at=None,
                           findings=[])

lane.review = approve  # type: ignore[assignment]


def run(tid: str, diff: str, brief: str) -> str:
    gate.diff = lambda wt_, base=None, entry=None: diff  # type: ignore[assignment]
    events.clear()
    store.create_task(tid, "example", brief, "/wt", repo_path="/repo/example")
    store.set_session(tid, "s0")
    asyncio.run(loop._gate_review_ship(tid, Path("/wt"), "example", {}, "w", "r", "low",
                                       lambda k, d: events.append((k, d))))
    return store.get_task(tid)["state"]


assert run("t-weak", bad, "fix the widget") == "needs_human"
assert shipped == []
rv = [d for k, d in events if k == "review"]
assert rv and "[green-but-wrong:assertion-loosened]" in rv[0]["findings"][0]["summary"]
assert any(k == "fix-trigger" for k, _ in events)
assert run("t-ok", new_file(TS, "it('a', () => {});"), "add a test") == "pr_ready"
assert shipped == ["t-ok"]
# a resume-note waiver clears the one finding and is recorded as an event
WD = mod("a/pytest.ini", "-timeout = 30", "+timeout = 60", start=7)
assert run("t-nowaive", WD, "fix the widget") == "needs_human"
store.create_task("t-waive", "example", "fix the widget", "/wt", repo_path="/repo/example")
store.append_event("t-waive", "resume-request", {"note": W})
gate.diff = lambda wt_, base=None, entry=None: WD  # type: ignore[assignment]
store.set_session("t-waive", "s0")
events.clear()
asyncio.run(loop._gate_review_ship("t-waive", Path("/wt"), "example", {}, "w", "r", "low",
                                   lambda k, d: events.append((k, d))))
assert store.get_task("t-waive")["state"] == "pr_ready"
gw = [e for e in store.events("t-waive") if e["kind"] == "green-waiver"]
assert len(gw) == 1 and gw[0]["data"]["rule"] == "threshold-raised", gw
assert gw[0]["data"]["file"] == "a/pytest.ini" and gw[0]["data"]["line"] == 7
print("ok test_weakened_tests")
