"""Supervisor waits for the entrypoint's background ownership repair (ready flag)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "coxd"))

import supervisor  # noqa: E402


def test_gate_open_when_env_unset(monkeypatch):
    monkeypatch.delenv("COXD_OWNERSHIP_READY_FILE", raising=False)
    assert supervisor._ownership_ready() is True


def test_gate_closed_until_flag_exists(monkeypatch, tmp_path):
    flag = tmp_path / "ready"
    monkeypatch.setenv("COXD_OWNERSHIP_READY_FILE", str(flag))
    assert supervisor._ownership_ready() is False
    assert supervisor._auto_retry_scan("m", "m", "low") == []
    flag.write_text("")
    assert supervisor._ownership_ready() is True


def test_background_loops_wait_for_flag(monkeypatch, tmp_path):
    import asyncio

    flag = tmp_path / "ready"
    monkeypatch.setenv("COXD_OWNERSHIP_READY_FILE", str(flag))
    calls: list[str] = []
    monkeypatch.setattr(supervisor.prune, "sweep", lambda: calls.append("prune"))

    async def go() -> None:
        t = asyncio.create_task(supervisor._prune_loop())
        await asyncio.sleep(0.3)
        assert calls == []          # gate closed: nothing pruned yet
        flag.write_text("")
        await asyncio.sleep(1.5)    # loop re-checks once a second
        t.cancel()
        assert calls == ["prune"]

    asyncio.run(go())
