"""Model-finding waiver clearing and verdict downgrade in weakened_tests.apply.

Standalone (coxd has no pytest harness). Throwaway home:
    cd coxd && COXD_HOME=$(mktemp -d) .venv/bin/python test_weakened_tests_waiver.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-weak-waiver-")

import weakened_tests as wt  # noqa: E402
from lane import ReviewOutcome  # noqa: E402


def mod(path: str, *hunk: str, start: int = 10) -> str:
    """A modified-file diff; `hunk` lines carry their own ' ', '+', '-' prefix."""
    n_old = sum(1 for h in hunk if h[0] in " -")
    n_new = sum(1 for h in hunk if h[0] in " +")
    return (f"diff --git a/{path} b/{path}\nindex 111..222 100644\n--- a/{path}\n+++ b/{path}\n"
            f"@@ -{start},{n_old} +{start},{n_new} @@\n" + "\n".join(hunk) + "\n")


def ro(verdict: str | None, findings: list | None = None,
       outcome: str = "reviewed") -> ReviewOutcome:
    return ReviewOutcome(outcome, verdict, list(findings or []), 0.25)


TEST_FILE = "src/widget_test.py"
SVC_FILE = "src/widget_service.py"

# Diff that triggers deterministic `assertion-removed` on src/widget_test.py:11
WEAK_DIFF = mod(TEST_FILE, " def test_render():", "-    assert render(1) == 2", "     pass")
CLEAN_DIFF = mod(SVC_FILE, " def render(x):", "-    return x + 1", "+    return x + 2")

WAIVER_NOTE = f"waive green-but-wrong: assertion-removed {TEST_FILE}:11"
WAIVERS = wt.parse_waivers([WAIVER_NOTE])

# Sanity check that the deterministic scan reports the exact key we waive
det = wt.scan(WEAK_DIFF, "")
assert len(det) == 1 and wt._finding_key(det[0]) == ("assertion-removed", TEST_FILE, 11), det

MODEL_MATCH = {
    "severity": "high",
    "pillar": "correctness",
    "summary": "[green-but-wrong:assertion-removed] model echoed removed assertion",
    "file": TEST_FILE,
    "line": 11,
}
LOW_ADVISORY = {
    "severity": "low",
    "pillar": "advisory",
    "summary": "minor naming nit",
    "file": SVC_FILE,
    "line": 4,
}
MED_OTHER = {
    "severity": "med",
    "pillar": "correctness",
    "summary": "unchecked edge case in service",
    "file": SVC_FILE,
    "line": 12,
}

# --- waived key in BOTH deterministic and model findings, only low remains ---------------
waived_out: list[dict] = []
r = wt.apply(ro("fix", [MODEL_MATCH, LOW_ADVISORY]), WEAK_DIFF, "", WAIVERS, waived_out)
assert r.verdict == "approve", r
assert r.findings == [LOW_ADVISORY], r.findings
assert len(waived_out) == 2, waived_out
assert all(wt._finding_key(w) == ("assertion-removed", TEST_FILE, 11) for w in waived_out)

# --- waived key ONLY in model findings (clean diff, no deterministic hits) ---------------
waived_model_only: list[dict] = []
r = wt.apply(ro("fix", [MODEL_MATCH, LOW_ADVISORY]), CLEAN_DIFF, "", WAIVERS, waived_model_only)
assert r.verdict == "approve", r
assert r.findings == [LOW_ADVISORY], r.findings
assert waived_model_only == [MODEL_MATCH], waived_model_only

# --- non-matching model findings are kept and verdict stays `fix` ------------------------
diff_line = {
    "severity": "high",
    "pillar": "correctness",
    "summary": "[green-but-wrong:assertion-removed] wrong line",
    "file": TEST_FILE,
    "line": 12,
}
diff_file = {
    "severity": "high",
    "pillar": "correctness",
    "summary": "[green-but-wrong:assertion-removed] wrong file",
    "file": "src/other_test.py",
    "line": 11,
}
no_tag = {
    "severity": "high",
    "pillar": "correctness",
    "summary": "removed assertion without rule tag",
    "file": TEST_FILE,
    "line": 11,
}
for non_match in (diff_line, diff_file, no_tag):
    out_nm: list[dict] = []
    res = wt.apply(ro("fix", [non_match]), CLEAN_DIFF, "", WAIVERS, out_nm)
    assert res.verdict == "fix", (non_match, res)
    assert res.findings == [non_match], (non_match, res.findings)
    assert out_nm == [], (non_match, out_nm)

# a model `med` finding that stays alongside a waived finding keeps `fix`
out_med: list[dict] = []
r = wt.apply(ro("fix", [MODEL_MATCH, MED_OTHER]), WEAK_DIFF, "", WAIVERS, out_med)
assert r.verdict == "fix", r
assert r.findings == [MED_OTHER], r.findings
assert len(out_med) == 2, out_med

# an unwaived deterministic blocking hit still keeps `fix` even when model finding is waived
second_weak = WEAK_DIFF + mod("src/extra_test.py", " def test_b():", "-    assert 1 == 1",
                              "     pass")
r = wt.apply(ro("fix", [MODEL_MATCH]), second_weak, "", WAIVERS)
assert r.verdict == "fix", r
assert [f["file"] for f in r.findings] == ["src/extra_test.py"], r.findings

# a model `fix` with only low findings does NOT flip when nothing was waived from model
low_only_fix = ro("fix", [LOW_ADVISORY])
assert wt.apply(low_only_fix, CLEAN_DIFF, "", WAIVERS) is low_only_fix
assert low_only_fix.verdict == "fix"

# --- `reject` stays `reject` with waived findings dropped --------------------------------
out_rej: list[dict] = []
r = wt.apply(ro("reject", [MODEL_MATCH, LOW_ADVISORY]), WEAK_DIFF, "", WAIVERS, out_rej)
assert r.verdict == "reject", r
assert r.findings == [LOW_ADVISORY], r.findings
assert len(out_rej) == 2, out_rej

# even when all findings are dropped on a `reject`, verdict stays `reject`
out_rej2: list[dict] = []
r = wt.apply(ro("reject", [MODEL_MATCH]), CLEAN_DIFF, "", WAIVERS, out_rej2)
assert r.verdict == "reject" and r.findings == [] and len(out_rej2) == 1

# --- no waivers (None or empty set): unchanged and `is` same object when no hits ---------
base_fix = ro("fix", [MODEL_MATCH])
assert wt.apply(base_fix, CLEAN_DIFF, "", None) is base_fix
assert wt.apply(base_fix, CLEAN_DIFF, "", set()) is base_fix
base_low = ro("fix", [LOW_ADVISORY])
assert wt.apply(base_low, CLEAN_DIFF, "", None) is base_low
assert wt.apply(base_low, CLEAN_DIFF, "", set()) is base_low

# --- non-`reviewed` outcome is untouched -------------------------------------------------
out_err: list[dict] = []
err = ro(None, [MODEL_MATCH], outcome="review-error")
assert wt.apply(err, WEAK_DIFF, "", WAIVERS, out_err) is err
assert out_err == []

# --- loop-level check: `green-waiver` events emitted for model-waived findings -----------
import gate  # noqa: E402
import lane  # noqa: E402
import loop  # noqa: E402
import notify  # noqa: E402
import store  # noqa: E402

shipped: list[str] = []
events: list[tuple[str, dict]] = []
gate.run_gate = lambda wt_, entry: {"passed": True, "steps": {"test": "ok"}}  # type: ignore
gate.changed_files = lambda wt_, entry=None: {TEST_FILE, SVC_FILE}  # type: ignore
notify.notify_async = lambda *a, **k: None  # type: ignore[assignment]
sys.modules["ship"] = SimpleNamespace(ship=lambda tid: (shipped.append(tid) or ("local", None)))


async def fake_model_review(*a, **k):
    return ReviewOutcome("reviewed", "fix", [dict(MODEL_MATCH), dict(LOW_ADVISORY)], 0.0)


lane.review = fake_model_review  # type: ignore[assignment]

store.create_task("t-waive-model", "example", "fix widget rendering", "/wt",
                  repo_path="/repo/example")
store.append_event("t-waive-model", "resume-request", {"note": WAIVER_NOTE})
gate.diff = lambda wt_, base=None, entry=None: WEAK_DIFF  # type: ignore[assignment]
store.set_session("t-waive-model", "s0")
events.clear()
asyncio.run(loop._gate_review_ship("t-waive-model", Path("/wt"), "example", {}, "w", "r", "low",
                                   lambda k, d: events.append((k, d))))
assert store.get_task("t-waive-model")["state"] == "pr_ready"
assert shipped == ["t-waive-model"]
gw = [e for e in store.events("t-waive-model") if e["kind"] == "green-waiver"]
assert len(gw) == 2, gw
assert all(e["data"]["rule"] == "assertion-removed"
           and e["data"]["file"] == TEST_FILE
           and e["data"]["line"] == 11 for e in gw), gw
rv = [d for k, d in events if k == "review"]
assert len(rv) == 1 and rv[0]["verdict"] == "approve", rv
assert len(rv[0]["findings"]) == 1 and rv[0]["findings"][0]["severity"] == "low", rv

print("ok test_weakened_tests_waiver")
