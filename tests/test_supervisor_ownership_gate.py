"""Supervisor waits for the entrypoint's background ownership repair (ready flag)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "coxd"))



def _import_supervisor():
    """CI's test env installs only the dev extras, so the web stack supervisor drags in via
    board (uvicorn, sse_starlette, ...) may be absent. Stub just the modules that are
    missing; the gate logic under test uses none of them."""
    import importlib
    import types
    from unittest import mock

    before = dict(sys.modules)
    try:
        return _import_with_stubs(importlib, types, mock)
    finally:
        # Don't leak the stubs (or the modules imported against them: lane, dispatch, ...)
        # into other test modules, which stub/import those themselves.
        for k in [k for k in sys.modules if k not in before]:
            del sys.modules[k]


def _import_with_stubs(importlib, types, mock):
    for _ in range(50):
        try:
            return importlib.import_module("supervisor")
        except ImportError as e:
            name = getattr(e, "name", None)
            if not name or name in sys.modules or name == "supervisor":
                raise
            top = name.split(".")[0]
            if top in {"board", "supervisor"} or (Path(__file__).resolve().parent.parent
                                                  / "coxd" / f"{top}.py").exists():
                raise  # a real in-repo module failing: do not mask it
            stub = mock.MagicMock(name=name)
            stub.__path__ = []
            stub.__spec__ = None
            sys.modules[name] = stub
            if isinstance(e, ModuleNotFoundError) and "." in name:
                sys.modules.setdefault(top, types.ModuleType(top))
    raise ImportError("could not stub supervisor's third-party imports")


supervisor = _import_supervisor()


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
