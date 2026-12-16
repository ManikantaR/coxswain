"""Unit tests for active task counting across board._ACTIVE, _tasks_payload, and /api/factory.

Standalone script (coxd has no pytest harness). Run with a throwaway home:
    cd coxd && COXD_HOME=$(mktemp -d) .venv/bin/python test_factory_active.py

Verifies:
  - Every state in `board._ACTIVE` sets `active=True` on its board row and is
    counted by `_factory_payload()["active_count"]`, `GET /api/factory`, and
    `_tasks_payload()["active"]`.
  - An `agy-handoff` task with an `agy-pickup` event in `gating` counts as active.
  - Non-active states (`queued`, `needs_human`, `pr_ready`, `landed`, `needs_choice`,
    `waiting_agy`, `waiting_quota`) are NOT counted as active.
    Note: `needs_choice` is intentionally excluded from `board._ACTIVE` because no
    worker/loop coroutine is running while waiting on a human choice; including it
    would make `_reclaim_orphans` and `watchdog` treat it as an orphan/stall and
    make `/api/restart` block on human input.
  - Archived tasks in an active state are excluded from `active_count`.
  - `POST /api/restart` refuses with 409 using the same shared active count.
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-factory-active-")
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import board  # noqa: E402
import store  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

fails = 0


def check(name: str, cond: bool, detail: object = "") -> None:
    global fails
    if not cond:
        fails += 1
    suffix = f" ({detail})" if detail and not cond else ""
    print(f"{'PASS' if cond else 'FAIL'} {name}{suffix}")


def run() -> None:
    client = TestClient(board.app, base_url="http://localhost:8791")

    # Empty store starts at 0.
    fp0 = board._factory_payload()
    api0 = client.get("/api/factory").json()
    check("empty store: _factory_payload active_count == 0", fp0["active_count"] == 0, fp0)
    check("empty store: GET /api/factory active_count == 0", api0["active_count"] == 0, api0)

    # Create one task for every running state in board._ACTIVE.
    active_ids: list[str] = []
    for i, state in enumerate(sorted(board._ACTIVE), start=1):
        tid = f"task-test-active-{i}"
        store.create_task(tid, "repo-test-1", f"brief {state}", f"/wt/{tid}")
        store.set_state(tid, state)
        active_ids.append(tid)

    # Also add an agy_pickup task currently in gating.
    agy_tid = "task-test-agy-pickup-gating"
    store.create_task(agy_tid, "repo-test-1", "agy pickup brief", f"/wt/{agy_tid}",
                      lane="agy-handoff")
    store.append_event(agy_tid, "agy-pickup", {"sha": "abc1234deadbeef"})
    store.set_state(agy_tid, "gating")
    active_ids.append(agy_tid)

    # Non-active states must NOT count as active.
    # `needs_choice` waits for a human click (no worker running), so it stays out of _ACTIVE.
    inactive_states = [
        "queued",
        "needs_human",
        "pr_ready",
        "landed",
        "needs_choice",
        "waiting_agy",
        "waiting_quota",
    ]
    inactive_ids: list[str] = []
    for i, state in enumerate(inactive_states, start=1):
        tid = f"task-test-inactive-{i}"
        store.create_task(tid, "repo-test-1", f"brief {state}", f"/wt/{tid}")
        store.set_state(tid, state)
        inactive_ids.append(tid)

    # Archived task in an active state must NOT be counted.
    arch_tid = "task-test-archived-working"
    store.create_task(arch_tid, "repo-test-1", "archived brief", f"/wt/{arch_tid}")
    store.set_state(arch_tid, "working")
    store.archive_task(arch_tid)

    check("needs_choice is not in board._ACTIVE", "needs_choice" not in board._ACTIVE)

    payload = board._tasks_payload(show_archived=True)
    rows = {r["id"]: r for r in payload["tasks"]}

    for tid in active_ids:
        check(f"row active=True for {tid} ({rows[tid]['state']})",
              rows[tid]["active"] is True, rows[tid])
    check("agy_pickup row has agy_pickup metadata and active=True",
          rows[agy_tid]["agy_pickup"] is not None and rows[agy_tid]["active"] is True,
          rows[agy_tid])

    for tid in inactive_ids:
        check(f"row active=False for {tid} ({rows[tid]['state']})",
              rows[tid]["active"] is False, rows[tid])
    check("archived working row active=False", rows[arch_tid]["active"] is False, rows[arch_tid])

    expected_active = len(active_ids)
    fp = board._factory_payload()
    api_fp = client.get("/api/factory").json()
    check("_tasks_payload active matches expected",
          payload["active"] == expected_active, (payload["active"], expected_active))
    check("_factory_payload active_count matches expected",
          fp["active_count"] == expected_active, (fp["active_count"], expected_active))
    check("GET /api/factory active_count matches expected",
          api_fp["active_count"] == expected_active, (api_fp["active_count"], expected_active))

    # /api/restart must refuse with 409 while active tasks exist.
    restart_resp = client.post("/api/restart")
    check("POST /api/restart refuses with 409 when active > 0",
          restart_resp.status_code == 409
          and f"{expected_active} task(s) still active" in restart_resp.json().get("error", ""),
          (restart_resp.status_code, restart_resp.text))

    # Move all active tasks to landed -> active_count drops to 0.
    for tid in active_ids:
        store.set_state(tid, "landed", "merged")
    fp_done = client.get("/api/factory").json()
    check("GET /api/factory active_count drops to 0 once all active tasks land",
          fp_done["active_count"] == 0, fp_done)
    check("_tasks_payload active drops to 0 once all active tasks land",
          board._tasks_payload()["active"] == 0)

    print("\nALL PASS" if not fails else f"\n{fails} FAILED")
    sys.exit(0 if not fails else 1)


if __name__ == "__main__":
    run()
