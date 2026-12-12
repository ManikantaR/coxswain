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
