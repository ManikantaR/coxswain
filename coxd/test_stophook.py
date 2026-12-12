"""Stop-hook done-check (#255): blocks failing/uncommitted/TODO work, bounded, with an off switch."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-sh-"))
os.environ.pop("COXD_WORKER_USER", None)  # sandbox.wrap is a no-op off the NAS

import lane  # noqa: E402
import scorecard  # noqa: E402
import stophook  # noqa: E402


def _git(wt: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                   cwd=wt, check=True, capture_output=True)


def _repo(base_files: dict[str, str] | None = None, branch_commit: bool = True,
          branch_files: dict[str, str] | None = None) -> Path:
    wt = Path(tempfile.mkdtemp(prefix="coxd-sh-wt-"))
    _git(wt, "init", "-q", "-b", "main")
    for name, body in (base_files or {"a.txt": "base\n"}).items():
        (wt / name).write_text(body)
    _git(wt, "add", "-A")
    _git(wt, "commit", "-qm", "base")
    _git(wt, "checkout", "-qb", "work")
    if branch_commit:
        for name, body in (branch_files or {"b.txt": "work\n"}).items():
            (wt / name).write_text(body)
        _git(wt, "add", "-A")
        _git(wt, "commit", "-qm", "work")
    return wt


def _call(hook, **inp):
    return asyncio.run(hook({"hook_event_name": "Stop", **inp}, None, None))


def _hook(wt: Path, entry: dict, **kw):
    events: list[tuple[str, dict]] = []
    return stophook.make_stop_hook(wt, entry, lambda k, d: events.append((k, d)), **kw), events


def test_failing_test_blocks():
    hook, events = _hook(_repo(), {"test": "echo boom-output; false"})
    out = _call(hook)
    assert out["decision"] == "block"
    assert "`test` command failed" in out["reason"] and "boom-output" in out["reason"]
    assert events == [("stop-hook", {"passed": False, "continues": 1, "gave_up": False})]


def test_passing_allows():
    hook, events = _hook(_repo(), {"test": "true", "lint": "true", "build": False})
    assert _call(hook) == {}
    assert events == [("stop-hook", {"passed": True, "continues": 0})]


def test_gives_up_after_two_continues():
    hook, events = _hook(_repo(), {"test": "false"})
    assert _call(hook)["decision"] == "block"
    assert _call(hook, stop_hook_active=True)["decision"] == "block"  # active flag != allow
    assert _call(hook, stop_hook_active=True) == {}
    assert [e[1]["continues"] for e in events] == [1, 2, 2]
    assert events[-1][1] == {"passed": False, "continues": 2, "gave_up": True}


def test_off_switch():
    assert stophook.enabled({}) and stophook.enabled({"stop_hook": True})
    assert not stophook.enabled({"stop_hook": False})
    assert not stophook.enabled(None)
    boundary = lambda *a: None  # noqa: E731
    wt = Path("/tmp")
    assert "Stop" in lane.worker_hooks(wt, boundary, lambda *a: None, {"test": "true"})
    assert "Stop" not in lane.worker_hooks(wt, boundary, lambda *a: None, {"stop_hook": False})
    assert "Stop" not in lane.worker_hooks(wt, boundary, lambda *a: None, None)
    assert list(lane.worker_hooks(wt, boundary, lambda *a: None, None)) == ["PreToolUse"]


def test_no_commit_blocks():
    hook, events = _hook(_repo(branch_commit=False), {"test": "true"})
    out = _call(hook)
    assert out["decision"] == "block" and "no commit" in out["reason"]


def test_added_todo_blocks_but_preexisting_does_not():
    hook, _ = _hook(_repo(branch_files={"b.py": "x = 1  # TODO: later\n"}), {"test": "true"})
    out = _call(hook)
    assert out["decision"] == "block" and "b.py" in out["reason"]

    hook, _ = _hook(_repo(base_files={"a.py": "# FIXME old\n"}, branch_files={"b.py": "ok = 1\n"}),
                    {"test": "true"})
    assert _call(hook) == {}


def test_internal_error_fails_open(monkeypatch=None):
    def boom(*a, **k):
        raise RuntimeError("kaput")
    orig = stophook.check_done
    stophook.check_done = boom
    try:
        hook, events = _hook(_repo(), {"test": "false"})
        assert _call(hook) == {}
    finally:
        stophook.check_done = orig
    assert events[0][1]["error"].startswith("RuntimeError") and events[0][1]["passed"] is None


def test_scorecard_summary():
    def ev(**d):
        return {"kind": "stop-hook", "data": d}
    tasks = [{"id": "t1", "repo": "r"}, {"id": "t2", "repo": "r"}, {"id": "t3", "repo": "r"}]
    events = {"t1": [ev(passed=False, continues=1, gave_up=False), ev(passed=True, continues=1)],
              "t2": [ev(passed=False, continues=1, gave_up=False),
                     ev(passed=False, continues=2, gave_up=False),
                     ev(passed=False, continues=2, gave_up=True)],
              "t3": []}
    rows = scorecard.build(tasks, events)
    total = [r for r in rows if r["is_total"]][0]
    assert (total["stop_hook_tasks"], total["stop_hook_passed"],
            total["stop_hook_gave_up"], total["stop_hook_continues"]) == (2, 1, 1, 3)


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_"):
            f()
    print("ok")
