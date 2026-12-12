"""Tests for the live-evidence gate: verdict parsing, PR-body section, tier rule, hook.

    cd coxd && python -m pytest -q test_evidence.py
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-evidence-"))

import evidence  # noqa: E402
import greenlight  # noqa: E402
import loop  # noqa: E402
import ship  # noqa: E402
import store  # noqa: E402

REPO = "repo-test-1"


def test_parse_each_verdict_case_insensitive():
    for v in evidence.VERDICTS:
        assert evidence.parse_verdict(f"x\nEVIDENCE_VERDICT: {v}\n", 0)[0] == v
        assert evidence.parse_verdict(f"evidence_verdict:{v.upper()}", 1)[0] == v


def test_last_marker_wins_and_unknown_is_inconclusive():
    out = "EVIDENCE_VERDICT: go\nEVIDENCE_VERDICT: no-go\n"
    assert evidence.parse_verdict(out, 0)[0] == "no-go"
    assert evidence.parse_verdict("EVIDENCE_VERDICT: great\n", 0)[0] == "inconclusive"


def test_no_marker_uses_exit_code_never_go():
    assert evidence.parse_verdict("all fine", 0)[0] == "inconclusive"
    assert evidence.parse_verdict("boom", 2)[0] == "no-go"
    assert evidence.parse_verdict("", None)[0] == "inconclusive"


def test_artifact_lines_reject_unsafe_paths():
    out = ("EVIDENCE_ARTIFACT: shots/a.png\nEVIDENCE_ARTIFACT: ../x.png\n"
           "EVIDENCE_ARTIFACT: /etc/passwd\nEVIDENCE_ARTIFACT: a/../../b\n"
           "EVIDENCE_ARTIFACT: shots/a.png\nEVIDENCE_VERDICT: go\n")
    assert evidence.parse_verdict(out, 0) == ("go", ["shots/a.png"])


def test_evidence_cmd_forms():
    assert evidence.evidence_cmd({}) is None
    assert evidence.evidence_cmd(None) is None
    assert evidence.evidence_cmd({"evidence": ""}) is None
    assert evidence.evidence_cmd({"evidence": 5}) is None
    assert evidence.evidence_cmd({"evidence": {"command": " "}}) is None
    assert evidence.evidence_cmd({"evidence": " make smoke "}) == "make smoke"
    assert evidence.evidence_cmd({"evidence": {"command": "make smoke"}}) == "make smoke"


def test_run_evidence_stubbed(monkeypatch, tmp_path):
    seen = {}

    def fake_run(argv, **kw):
        seen.update(argv=argv, **kw)
        return subprocess.CompletedProcess(argv, 0, "EVIDENCE_VERDICT: go\n"
                                           "EVIDENCE_ARTIFACT: out/s.png\n", "warn")
    monkeypatch.setattr(subprocess, "run", fake_run)
    ev = evidence.run_evidence(tmp_path, {"evidence": {"command": "run-it", "timeout_s": 7}})
    assert ev["verdict"] == "go" and ev["artifacts"] == ["out/s.png"]
    assert ev["command"] == "run-it" and "warn" in ev["log_tail"]
    assert seen["timeout"] == 7 and seen["cwd"] == tmp_path
    assert "COXD_HOME" in seen["env"]


def test_run_evidence_timeout_and_crash_inconclusive(monkeypatch, tmp_path):
    def boom(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1, output=b"partial")
    monkeypatch.setattr(subprocess, "run", boom)
    ev = evidence.run_evidence(tmp_path, {"evidence": "x"})
    assert ev["verdict"] == "inconclusive" and "timed out" in ev["log_tail"]

    def crash(argv, **kw):
        raise OSError("nope")
    monkeypatch.setattr(subprocess, "run", crash)
    assert evidence.run_evidence(tmp_path, {"evidence": "x"})["verdict"] == "inconclusive"


def test_run_evidence_artifact_globs(monkeypatch, tmp_path):
    monkeypatch.setattr(evidence.sandbox, "wrap", lambda argv: argv)
    (tmp_path / "shots").mkdir()
    (tmp_path / "shots" / "a.png").write_text("x")
    ev = evidence.run_evidence(tmp_path, {"evidence": {
        "command": "echo EVIDENCE_VERDICT: go", "artifacts": ["shots/*.png", "../*"]}})
    assert ev["verdict"] == "go" and ev["artifacts"] == ["shots/a.png"]


def test_section_renders_and_redacts():
    ev = {"verdict": "go", "artifacts": ["shots/a.png", "../bad"], "log_tail": "smoke ok"}
    s = evidence.section(ev)
    assert "### Live evidence" in s and "**go**" in s and "`shots/a.png`" in s
    assert "bad" not in s and "smoke ok" in s
    r = evidence.section(ev, include_log=False)
    assert "**go**" in r and "`shots/a.png`" in r and "smoke ok" not in r
    assert evidence.section(None) == ""
    assert "**inconclusive**" in evidence.section({"verdict": "weird"})


def test_latest_picks_last_event():
    evs = [{"kind": "evidence", "data": {"verdict": "go"}}, {"kind": "gate", "data": {}},
           {"kind": "evidence", "data": {"verdict": "no-go"}}]
    assert evidence.latest(evs)["verdict"] == "no-go"
    assert evidence.latest([]) is None


_ARGS = ([], "approve", ["a.py"], 5, 1, [])


def test_tier_rule():
    base = greenlight.tier(*_ARGS)
    assert base[0] == "GREEN"
    assert greenlight.tier(*_ARGS, evidence=None) == base  # not configured: unchanged
    assert greenlight.tier(*_ARGS, evidence="go") == base
    for v in ("no-surface", "inconclusive"):
        t, reasons = greenlight.tier(*_ARGS, evidence=v)
        assert t == "AMBER" and reasons == [f"live evidence: {v}"]
    t, reasons = greenlight.tier(*_ARGS, evidence="no-go")
    assert t == "RED" and any("no-go" in r for r in reasons)


def test_tier_rule_never_lowers_red_or_amber():
    sacred = ([], "approve", ["s.py"], 1, 1, ["s.py"])
    assert greenlight.tier(*sacred, evidence="inconclusive")[0] == "RED"
    big = ([], "approve", ["a.py"], 500, 1, [])
    t, reasons = greenlight.tier(*big, evidence="no-surface")
    assert t == "AMBER" and len(reasons) == 2
    assert not greenlight.is_size_only(t, reasons)


def _task(prefix, repo=REPO):
    task_id = f"{prefix}-{uuid.uuid4().hex[:8]}"  # COXD_HOME may be shared across runs
    store.create_task(task_id, repo, "brief", "/tmp/wt-none")
    return store.get_task(task_id)


def test_pr_body_has_section_only_with_event(tmp_path):
    t = _task("ev-body-1")
    assert "Live evidence" not in ship._build_body(t, tmp_path)
    store.append_event(t["id"], "evidence",
                       {"verdict": "no-surface", "artifacts": [], "log_tail": "tail-text"})
    body = ship._build_body(t, tmp_path)
    assert "### Live evidence" in body and "**no-surface**" in body and "tail-text" in body
    red = ship._build_body(t, tmp_path, redact_findings=True)
    assert "**no-surface**" in red and "tail-text" not in red


def test_ship_greenlight_uses_evidence_verdict(monkeypatch, tmp_path):
    t = _task("ev-gl-1")
    monkeypatch.setattr(ship.registry, "load", lambda r: {})
    monkeypatch.setattr(ship, "_diff_stat", lambda wt, base: (["a.py"], 3, 1))
    assert ship._greenlight(t, tmp_path)[0] == "GREEN"
    store.append_event(t["id"], "evidence", {"verdict": "inconclusive"})
    tier, header, reasons = ship._greenlight(t, tmp_path)
    assert tier == "AMBER" and "live evidence: inconclusive" in header


def test_hook_noop_without_entry_and_records_with_entry(monkeypatch, tmp_path):
    tid = _task("ev-hook")["id"]
    emitted = []

    def emit(k, d):
        emitted.append(k)
        store.append_event(tid, k, d)
    asyncio.run(loop._evidence(tid, tmp_path, {}, emit))
    assert emitted == [] and evidence.latest(store.events(tid)) is None
    monkeypatch.setattr(evidence, "run_evidence",
                        lambda wt, e: (_ for _ in ()).throw(RuntimeError("x")))
    asyncio.run(loop._evidence(tid, tmp_path, {"evidence": "cmd"}, emit))
    got = evidence.latest(store.events(tid))
    assert got["verdict"] == "inconclusive"
