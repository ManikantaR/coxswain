"""Tests for gate machine/infra error detection, loop short-circuit, and triage.

    cd coxd && python -m pytest test_gate_infra.py -q
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-gate-infra-"))

import agy_handoff  # noqa: E402
import envscrub  # noqa: E402
import gate  # noqa: E402
import lane  # noqa: E402
import loop  # noqa: E402
import notify  # noqa: E402
import registry  # noqa: E402
import store  # noqa: E402
import triage  # noqa: E402

EXPECTED_NEXT_STEP = (
    "machine problem during the checks (permission / disk); it retries once; "
    "if it repeats, check the host"
)


@pytest.mark.parametrize("sig", gate.INFRA_SIGNATURES)
def test_infra_signature_detects_each_signature(sig: str) -> None:
    noisy = (
        f"step 1: building widgets\nwarning: retrying cache\n"
        f"error: {sig} at /work/cache\ndone\n"
    )
    assert gate.infra_signature(noisy) == sig


def test_infra_signature_ordinary_and_edge_cases() -> None:
    assert gate.infra_signature("FAIL src/a.test.ts expected 1 to be 2") is None
    assert gate.infra_signature("") is None
    assert gate.infra_signature(None) is None
    # Case-sensitive matching
    assert gate.infra_signature("eacces: lower case should not match") is None


@pytest.mark.parametrize("sig", gate.INFRA_SIGNATURES)
def test_run_gate_marks_infra_on_failing_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sig: str
) -> None:
    monkeypatch.delenv("COXD_WORKER_USER", raising=False)
    monkeypatch.setattr(envscrub, "scratch_home", lambda: str(tmp_path / "scratch"))

    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr=f"fatal: could not write file: {sig}\n"
        )

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    entry = {"test": "pytest", "lint": "ruff check .", "build": False}
    res = gate.run_gate(tmp_path, entry)

    assert res["passed"] is False
    assert res["failing"] == "test"
    assert res["infra"] == sig


def test_run_gate_ordinary_failure_has_no_infra_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COXD_WORKER_USER", raising=False)
    monkeypatch.setattr(envscrub, "scratch_home", lambda: str(tmp_path / "scratch"))

    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv, 1, stdout="FAIL src/a.test.ts expected 1 to be 2\n", stderr=""
        )

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    entry = {"test": "pytest", "lint": "ruff check .", "build": False}
    res = gate.run_gate(tmp_path, entry)

    assert res["passed"] is False
    assert res["failing"] == "test"
    assert "infra" not in res


def test_run_gate_detects_infra_outside_last_800_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COXD_WORKER_USER", raising=False)
    monkeypatch.setattr(envscrub, "scratch_home", lambda: str(tmp_path / "scratch"))

    sig = "No space left on device"
    tail_noise = "ordinary trailing log line\n" * 60  # > 1500 chars
    assert len(tail_noise) > 800

    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv, 1, stdout=tail_noise, stderr=f"early error: {sig}\n{tail_noise}"
        )

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    entry = {"test": "pytest", "lint": "ruff check .", "build": False}
    res = gate.run_gate(tmp_path, entry)

    assert res["passed"] is False
    assert sig not in res["reason"]
    assert res["infra"] == sig


def test_run_gate_migrate_run_infra(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COXD_WORKER_USER", raising=False)
    monkeypatch.setattr(envscrub, "scratch_home", lambda: str(tmp_path / "scratch"))
    monkeypatch.setattr(
        gate, "_migrate_run", lambda wt, entry, env: "initdb failed: No space left on device"
    )

    entry = {
        "migrate": {"cmd": "true", "dir": "db/migrations"},
        "test": "true",
        "lint": "true",
        "build": False,
    }
    res = gate.run_gate(tmp_path, entry)
    assert res["passed"] is False
    assert res["failing"] == "migrate-run"
    assert res["infra"] == "No space left on device"


@pytest.mark.parametrize("sig", gate.INFRA_SIGNATURES)
def test_loop_stops_with_gate_infra_without_fix_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sig: str
) -> None:
    monkeypatch.setenv("COXD_HOME", str(tmp_path))
    monkeypatch.setattr(notify, "notify_async", lambda *a, **k: None)
    monkeypatch.setattr(loop, "_commit_count", lambda wt: 1)

    resume_calls: list[dict] = []

    async def spy_resume_fix(*args, **kwargs):
        resume_calls.append({"args": args, "kwargs": kwargs})
        return False

    monkeypatch.setattr(loop, "_resume_fix", spy_resume_fix)
    monkeypatch.setattr(
        gate,
        "run_gate",
        lambda wt, entry: {
            "passed": False,
            "failing": "test",
            "steps": {"test": "red"},
            "reason": f"boom: {sig}",
            "infra": sig,
        },
    )

    tid = "task-test-1"
    wt = tmp_path / "wt"
    store.create_task(tid, "repo-test", "fix widget", str(wt), repo_path="/repo/repo-test")
    store.set_session(tid, "sess-test-1")

    state = asyncio.run(
        loop._gate_review_ship(
            tid,
            wt,
            "repo-test",
            {},
            "w",
            "r",
            "low",
            lambda k, d: store.append_event(tid, k, d),
        )
    )

    task = store.get_task(tid)
    assert state == "needs_human"
    assert task is not None
    assert task["state"] == "needs_human"
    assert task["reason"] == "gate-infra"
    assert resume_calls == []

    evs = store.events(tid)
    infra_evs = [e for e in evs if e["kind"] == "gate-infra"]
    assert len(infra_evs) == 1
    assert infra_evs[0]["data"]["signature"] == sig
    assert infra_evs[0]["data"]["failing"] == "test"
    assert not any(e["kind"] == "fix-trigger" for e in evs)


def test_loop_ordinary_red_gate_still_runs_fix_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COXD_HOME", str(tmp_path))
    monkeypatch.setattr(notify, "notify_async", lambda *a, **k: None)
    monkeypatch.setattr(loop, "_commit_count", lambda wt: 1)

    resume_calls: list[dict] = []

    async def spy_resume_fix(*args, **kwargs):
        resume_calls.append({"args": args, "kwargs": kwargs})
        return False

    monkeypatch.setattr(loop, "_resume_fix", spy_resume_fix)
    monkeypatch.setattr(
        gate,
        "run_gate",
        lambda wt, entry: {
            "passed": False,
            "failing": "test",
            "steps": {"test": "red"},
            "reason": "FAIL src/a.test.ts expected 1 to be 2",
        },
    )

    tid = "task-test-2"
    wt = tmp_path / "wt"
    store.create_task(tid, "repo-test", "fix widget", str(wt), repo_path="/repo/repo-test")
    store.set_session(tid, "sess-test-2")

    state = asyncio.run(
        loop._gate_review_ship(
            tid,
            wt,
            "repo-test",
            {},
            "w",
            "r",
            "low",
            lambda k, d: store.append_event(tid, k, d),
        )
    )

    task = store.get_task(tid)
    assert state == "needs_human"
    assert task is not None
    assert task["state"] == "needs_human"
    assert task["reason"] == "gate-red"
    assert len(resume_calls) == loop.MAX_FIX

    evs = store.events(tid)
    assert any(e["kind"] == "fix-trigger" for e in evs)
    assert not any(e["kind"] == "gate-infra" for e in evs)


def test_loop_stalled_rerun_gate_infra_stops_with_gate_infra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COXD_HOME", str(tmp_path))
    monkeypatch.setattr(notify, "notify_async", lambda *a, **k: None)
    monkeypatch.setattr(loop, "_commit_count", lambda wt: 1)

    results = iter(
        [
            {"passed": False, "failing": "test", "steps": {"test": "red"}, "reason": "assertion"},
            {
                "passed": False,
                "failing": "test",
                "steps": {"test": "red"},
                "reason": "ENOSPC",
                "infra": "ENOSPC",
            },
        ]
    )
    monkeypatch.setattr(gate, "run_gate", lambda wt, entry: next(results))

    async def stalled_fix(*args, **kwargs):
        return True

    monkeypatch.setattr(loop, "_resume_fix", stalled_fix)

    tid = "task-test-stalled"
    wt = tmp_path / "wt"
    store.create_task(tid, "repo-test", "fix widget", str(wt), repo_path="/repo/repo-test")
    store.set_session(tid, "sess-test-stalled")

    state = asyncio.run(
        loop._gate_review_ship(
            tid, wt, "repo-test", {}, "w", "r", "low", lambda k, d: store.append_event(tid, k, d)
        )
    )
    task = store.get_task(tid)
    assert state == "needs_human"
    assert task is not None and task["reason"] == "gate-infra"
    infra_evs = [e for e in store.events(tid) if e["kind"] == "gate-infra"]
    assert len(infra_evs) == 1 and infra_evs[0]["data"]["signature"] == "ENOSPC"


def test_loop_post_review_fix_gate_infra_stops_with_gate_infra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COXD_HOME", str(tmp_path))
    monkeypatch.setattr(notify, "notify_async", lambda *a, **k: None)
    monkeypatch.setattr(loop, "_commit_count", lambda wt: 1)
    monkeypatch.setattr(gate, "refresh_target", lambda *a, **k: False)
    monkeypatch.setattr(gate, "has_changes", lambda *a, **k: True)
    monkeypatch.setattr(gate, "head_sha", lambda wt: "a" * 40)
    monkeypatch.setattr(gate, "review_diff", lambda *a, **k: "diff")
    monkeypatch.setattr(gate, "diff", lambda *a, **k: "diff")
    monkeypatch.setattr(gate, "changed_files", lambda *a, **k: {"src/widget.py"})

    results = iter(
        [
            {"passed": True, "steps": {"test": "ok"}, "test_output": "ok"},
            {
                "passed": False,
                "failing": "build",
                "steps": {"build": "red"},
                "reason": "EACCES",
                "infra": "EACCES",
            },
        ]
    )
    monkeypatch.setattr(gate, "run_gate", lambda wt, entry: next(results))

    async def fake_review(*a, **k):
        return SimpleNamespace(
            outcome="reviewed",
            verdict="fix",
            cost=0.0,
            quota_reset_at=None,
            findings=[
                {
                    "severity": "high",
                    "pillar": "correctness",
                    "file": "src/widget.py",
                    "action": "auto-fix",
                    "message": "fix null check",
                }
            ],
        )

    async def ok_fix(*a, **k):
        return False

    monkeypatch.setattr(lane, "review", fake_review)
    monkeypatch.setattr(loop, "_resume_fix", ok_fix)

    tid = "task-test-postrev"
    wt = tmp_path / "wt"
    store.create_task(tid, "repo-test", "fix widget", str(wt), repo_path="/repo/repo-test")
    store.set_session(tid, "sess-test-postrev")

    state = asyncio.run(
        loop._gate_review_ship(
            tid, wt, "repo-test", {}, "w", "r", "low", lambda k, d: store.append_event(tid, k, d)
        )
    )
    task = store.get_task(tid)
    assert state == "needs_human"
    assert task is not None and task["reason"] == "gate-infra"
    infra_evs = [e for e in store.events(tid) if e["kind"] == "gate-infra"]
    assert len(infra_evs) == 1 and infra_evs[0]["data"]["signature"] == "EACCES"


def test_loop_agy_pickup_gate_infra_stops_without_fix_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COXD_HOME", str(tmp_path))
    monkeypatch.setattr(notify, "notify_async", lambda *a, **k: None)
    monkeypatch.setattr(registry, "load", lambda repo: {})
    monkeypatch.setattr(registry, "get_or_scout", lambda repo, wt: {})
    monkeypatch.setattr(agy_handoff, "claude_fix_pending", lambda tid: False)
    monkeypatch.setattr(agy_handoff, "fetch_into_worktree", lambda t: "b" * 40)
    monkeypatch.setattr(agy_handoff, "has_agy_work", lambda repo_path, sha: True)
    monkeypatch.setattr(agy_handoff, "agy_tokens_trailer", lambda wt, sha: None)

    round_calls: list[tuple] = []
    monkeypatch.setattr(
        agy_handoff, "next_round", lambda *a, **k: round_calls.append(("next_round", a))
    )
    monkeypatch.setattr(
        agy_handoff,
        "record_claude_round",
        lambda *a, **k: round_calls.append(("record_claude_round", a)),
    )
    monkeypatch.setattr(
        gate,
        "run_gate",
        lambda wt, entry: {
            "passed": False,
            "failing": "test",
            "steps": {"test": "red"},
            "reason": "Permission denied (os error 13)",
            "infra": "Permission denied (os error 13)",
        },
    )

    tid = "task-test-agy"
    wt = tmp_path / "wt"
    store.create_task(
        tid, "repo-test", "fix widget", str(wt), repo_path="/repo/repo-test", lane="agy-handoff"
    )
    task = store.get_task(tid)
    assert task is not None

    state = asyncio.run(
        loop._agy_continue(tid, task, lambda k, d: store.append_event(tid, k, d))
    )
    updated = store.get_task(tid)
    assert state == "needs_human"
    assert updated is not None and updated["reason"] == "gate-infra"
    assert round_calls == []
    infra_evs = [e for e in store.events(tid) if e["kind"] == "gate-infra"]
    assert len(infra_evs) == 1
    assert infra_evs[0]["data"]["signature"] == "Permission denied (os error 13)"


def test_triage_gate_infra_retries_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COXD_HOME", str(tmp_path))

    entry = triage.triage("gate-infra")
    assert entry["retry"] is True
    assert entry["next_step"] == EXPECTED_NEXT_STEP

    tid = "task-test-triage"
    store.create_task(tid, "repo-test", "fix widget", str(tmp_path / "wt"))
    store.set_state(tid, "needs_human", "gate-infra")
    task = store.get_task(tid)
    assert task is not None

    entered = max(e["ts"] for e in store.events(tid) if e["kind"] == "state")
    assert triage.retry_pending(task) is True
    assert triage.due(task, entered + triage.RETRY_DELAY_S - 1) is False
    assert triage.due(task, entered + triage.RETRY_DELAY_S) is True

    store.append_event(tid, triage.AUTO_RETRY_EVENT, {"reason": "gate-infra"})
    assert triage.retry_pending(task) is False
    assert triage.due(task, entered + triage.RETRY_DELAY_S + 100) is False


def test_board_status_line_for_gate_infra() -> None:
    import board

    assert (
        board.status_line("gate-infra", {"signature": "ENOSPC", "failing": "test"})
        == "Gate hit a machine error (ENOSPC)"
    )
    assert board.status_line("gate-infra", {"failing": "test"}) == "Gate hit a machine error"
    assert board._reason_stage("gate-infra") == 1
    assert "machine error" in board.reason_sentence("gate-infra", "needs_human")


def test_infra_signature_warning_plus_failing_tests_is_none() -> None:
    text = "WARNING  IO error: Permission denied (os error 13)\n Tests  3 failed | 10 passed"
    assert gate.infra_signature(text) is None
    assert gate.infra_signature(
        "WARNING  EACCES cache\n\x1b[31m Test Files  1 failed (1)\x1b[39m"
    ) is None


@pytest.mark.parametrize("marker", ["error TS2322", "SyntaxError", "PARSE_ERROR"])
def test_infra_signature_warning_plus_compile_error_is_none(marker: str) -> None:
    text = f"WARNING  IO error: Permission denied (os error 13)\n{marker}: unexpected token"
    assert gate.infra_signature(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "\x1b[33m  warn: EACCES cache\x1b[0m",
        "\x1b[1m\x1b[33mWARNING  IO error: Permission denied (os error 13)",
        "warning: EACCES cache dir",
        "  Warn: Permission denied (os error 13) reading optional cache",
    ],
)
def test_infra_signature_warning_only_is_none(text: str) -> None:
    assert gate.infra_signature(text) is None


def test_infra_signature_real_permission_error_returns_signature() -> None:
    assert gate.infra_signature("error: Permission denied (os error 13)") == (
        "Permission denied (os error 13)"
    )
    mixed = "WARNING  EACCES optional cache\nerror: Permission denied (os error 13) at /work/out"
    assert gate.infra_signature(mixed) == "Permission denied (os error 13)"


@pytest.mark.parametrize("sig", ["ENOSPC", "No space left on device"])
def test_infra_signature_disk_full_beats_failing_tests(sig: str) -> None:
    text = f"error: {sig} writing output\n\x1b[31m Tests  3 failed | 10 passed\x1b[39m"
    assert gate.infra_signature(text) == sig
    warn_disk = f"WARNING: {sig} on optional cache\nTests  3 failed | 10 passed"
    assert gate.infra_signature(warn_disk) is None


@pytest.mark.parametrize(
    ("sig", "marker"),
    [
        ("Permission denied (os error 13)", "\x1b[31m Tests  3 failed | 10 passed\x1b[39m"),
        ("EACCES", "Test Files  2 failed (2)"),
        ("EACCES", "FAILED tests/test_widget.py::test_save"),
        ("Permission denied (os error 13)", "error TS2322: type mismatch"),
        ("EACCES", "SyntaxError: invalid syntax"),
        ("EACCES", "PARSE_ERROR: unexpected EOF"),
    ],
)
def test_infra_signature_non_disk_error_plus_failure_marker_is_none(
    sig: str, marker: str
) -> None:
    assert gate.infra_signature(f"error: {sig}\n{marker}") is None


def test_run_gate_warning_plus_failing_tests_has_no_infra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COXD_WORKER_USER", raising=False)
    monkeypatch.setattr(envscrub, "scratch_home", lambda: str(tmp_path / "scratch"))

    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout="\x1b[31m Tests  3 failed | 10 passed\x1b[39m\n",
            stderr="\x1b[33mWARNING  IO error: Permission denied (os error 13)\x1b[0m\n",
        )

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    entry = {"test": "vitest run", "lint": "ruff check .", "build": False}
    res = gate.run_gate(tmp_path, entry)

    assert res["passed"] is False
    assert res["failing"] == "test"
    assert "infra" not in res


def test_run_gate_migrate_run_warning_plus_failure_has_no_infra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COXD_WORKER_USER", raising=False)
    monkeypatch.setattr(envscrub, "scratch_home", lambda: str(tmp_path / "scratch"))
    monkeypatch.setattr(
        gate,
        "_migrate_run",
        lambda wt, entry, env: "WARNING EACCES reading cache\nFAILED tests/test_mig.py::test_up",
    )

    entry = {
        "migrate": {"cmd": "true", "dir": "db/migrations"},
        "test": "true",
        "lint": "true",
        "build": False,
    }
    res = gate.run_gate(tmp_path, entry)
    assert res["passed"] is False
    assert res["failing"] == "migrate-run"
    assert "infra" not in res


def test_loop_warning_plus_failing_tests_runs_fix_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COXD_HOME", str(tmp_path))
    monkeypatch.delenv("COXD_WORKER_USER", raising=False)
    monkeypatch.setattr(envscrub, "scratch_home", lambda: str(tmp_path / "scratch"))
    monkeypatch.setattr(notify, "notify_async", lambda *a, **k: None)
    monkeypatch.setattr(loop, "_commit_count", lambda wt: 1)

    resume_calls: list[dict] = []

    async def spy_resume_fix(*args, **kwargs):
        resume_calls.append({"args": args, "kwargs": kwargs})
        return False

    monkeypatch.setattr(loop, "_resume_fix", spy_resume_fix)

    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(
            argv,
            1,
            stdout=" Tests  3 failed | 10 passed\n",
            stderr="WARNING  IO error: Permission denied (os error 13)\n",
        )

    monkeypatch.setattr(gate.subprocess, "run", fake_run)

    tid = "task-test-warn-1"
    wt = tmp_path / "wt"
    wt.mkdir()
    store.create_task(tid, "repo-test", "fix widget", str(wt), repo_path="/repo/repo-test")
    store.set_session(tid, "sess-test-warn-1")

    entry = {"test": "vitest run", "lint": "ruff check .", "build": False}
    state = asyncio.run(
        loop._gate_review_ship(
            tid,
            wt,
            "repo-test",
            entry,
            "w",
            "r",
            "low",
            lambda k, d: store.append_event(tid, k, d),
        )
    )

    task = store.get_task(tid)
    assert state == "needs_human"
    assert task is not None
    assert task["state"] == "needs_human"
    assert task["reason"] == "gate-red"
    assert len(resume_calls) == loop.MAX_FIX

    evs = store.events(tid)
    assert any(e["kind"] == "fix-trigger" for e in evs)
    assert not any(e["kind"] == "gate-infra" for e in evs)
