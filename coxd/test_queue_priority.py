"""Per-repo queue priority via COXD_REPO_PRIORITY in store.queued_tasks().

    cd coxd && python test_queue_priority.py
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-priority-")

import store  # noqa: E402

fails = 0


def check(name: str, ok: bool) -> None:
    global fails
    print(("ok   " if ok else "FAIL ") + name)
    fails += 0 if ok else 1


def _reset() -> None:
    os.environ.pop("COXD_REPO_PRIORITY", None)
    with store._conn() as c:
        c.execute("DELETE FROM tasks")
        c.execute("DELETE FROM events")


def _seed(task_id: str, repo: str, created: float, state: str = "queued") -> None:
    store.create_task(task_id, repo, "brief", f"/tmp/wt-{task_id}")
    if state != "queued":
        store.set_state(task_id, state, "test")
    with store._conn() as c:
        c.execute("UPDATE tasks SET created=? WHERE id=?", (created, task_id))


def _ids() -> list[str]:
    return [t["id"] for t in store.queued_tasks()]


def _run_checks() -> int:
    global fails
    fails = 0
    saved = os.environ.get("COXD_REPO_PRIORITY")
    try:
        # 1. Listed repo priority overrides older age.
        _reset()
        _seed("t-beta", "repo-beta", 100.0)
        _seed("t-alpha", "repo-alpha", 200.0)
        os.environ["COXD_REPO_PRIORITY"] = "repo-alpha,repo-beta"
        check("listed priority beats older age", _ids() == ["t-alpha", "t-beta"])

        # 2. Unlisted repos come after listed ones and keep age order among themselves.
        _reset()
        _seed("t-gamma-old", "repo-gamma", 50.0)
        _seed("t-delta-mid", "repo-delta", 75.0)
        _seed("t-beta", "repo-beta", 100.0)
        _seed("t-alpha", "repo-alpha", 200.0)
        os.environ["COXD_REPO_PRIORITY"] = "repo-alpha,repo-beta"
        check(
            "unlisted repos follow listed in age order",
            _ids() == ["t-alpha", "t-beta", "t-gamma-old", "t-delta-mid"],
        )

        # 3. Unset and empty settings both give plain created order.
        _reset()
        _seed("t-beta", "repo-beta", 100.0)
        _seed("t-gamma", "repo-gamma", 150.0)
        _seed("t-alpha", "repo-alpha", 200.0)
        os.environ.pop("COXD_REPO_PRIORITY", None)
        check("unset setting keeps created order", _ids() == ["t-beta", "t-gamma", "t-alpha"])
        os.environ["COXD_REPO_PRIORITY"] = ""
        check("empty setting keeps created order", _ids() == ["t-beta", "t-gamma", "t-alpha"])
        os.environ["COXD_REPO_PRIORITY"] = " ,  , "
        check("whitespace/comma-only setting keeps created order",
              _ids() == ["t-beta", "t-gamma", "t-alpha"])

        # 4. Whitespace, empty entries, unknown names, and duplicates are handled cleanly.
        _reset()
        _seed("t-gamma", "repo-gamma", 50.0)
        _seed("t-beta", "repo-beta", 100.0)
        _seed("t-alpha", "repo-alpha", 200.0)
        os.environ["COXD_REPO_PRIORITY"] = " repo-alpha , ,nonexistent,repo-beta "
        check(
            "ignores whitespace, empty entries, and unknown names",
            _ids() == ["t-alpha", "t-beta", "t-gamma"],
        )
        os.environ["COXD_REPO_PRIORITY"] = "repo-alpha,repo-alpha,repo-beta"
        check(
            "duplicate listed name keeps first rank ahead of unlisted",
            _ids() == ["t-alpha", "t-beta", "t-gamma"],
        )

        # 5. Tasks from the same repo keep created order.
        _reset()
        _seed("t-a2", "repo-alpha", 300.0)
        _seed("t-a1", "repo-alpha", 100.0)
        _seed("t-a3", "repo-alpha", 200.0)
        _seed("t-b1", "repo-beta", 50.0)
        os.environ["COXD_REPO_PRIORITY"] = "repo-alpha,repo-beta"
        check(
            "same-repo tasks keep created order",
            _ids() == ["t-a1", "t-a3", "t-a2", "t-b1"],
        )

        # 6. Non-queued tasks, such as running ones, are still excluded.
        _reset()
        _seed("t-alpha-run", "repo-alpha", 10.0, state="running")
        _seed("t-alpha-done", "repo-alpha", 5.0, state="landed")
        _seed("t-alpha-q", "repo-alpha", 200.0)
        _seed("t-beta-q", "repo-beta", 100.0)
        os.environ["COXD_REPO_PRIORITY"] = "repo-alpha,repo-beta"
        check("non-queued tasks stay excluded", _ids() == ["t-alpha-q", "t-beta-q"])
    finally:
        if saved is None:
            os.environ.pop("COXD_REPO_PRIORITY", None)
        else:
            os.environ["COXD_REPO_PRIORITY"] = saved
    return fails


def test_queue_priority() -> None:
    assert _run_checks() == 0, f"{fails} failed"


if __name__ == "__main__":
    n_fails = _run_checks()
    print("all ok" if not n_fails else f"{n_fails} failed")
    sys.exit(1 if n_fails else 0)
