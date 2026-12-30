"""Dedupe usage-limit notifications in quota.park() and honor COXD_NOTIFY_QUOTA.

Standalone (coxd has no pytest harness). Throwaway home:
    cd coxd && COXD_HOME=$(mktemp -d) ../.venv/bin/python test_quota_notify.py
"""
from __future__ import annotations

import os
import re
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-quota-notify-")

import notify  # noqa: E402
import quota  # noqa: E402
import store  # noqa: E402

fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


sent: list[tuple[str, str, str]] = []


def fake_notify_async(title: str, message: str, priority: str = "default",
                      copy_text: str | None = None, **kw) -> None:
    sent.append((title, message, priority))


notify.notify_async = fake_notify_async

TASKS = ("task-test-1", "task-test-2", "task-test-3")
for tid in TASKS:
    store.create_task(tid, "example/repo", "test brief", f"/tmp/wt-{tid}")


def reset_case() -> None:
    sent.clear()
    quota._notified_windows.clear()
    os.environ.pop("COXD_NOTIFY_QUOTA", None)
    for tid in TASKS:
        store.set_resume_at(tid, None)
        store.set_state(tid, "queued", "test-reset")


base_reset = time.time() + 3600

# Case 1: default (env unset) behaves like once — 3 tasks in same window → 1 alert
reset_case()
quota.park("task-test-1", base_reset, "implement")
quota.park("task-test-2", base_reset, "implement")
quota.park("task-test-3", base_reset, "review")
check("default unset env: 3 tasks same reset_at → 1 message", len(sent) == 1)
check("all 3 tasks parked in waiting_quota",
      all(store.get_task(tid)["state"] == "waiting_quota" for tid in TASKS))
title, body, priority = sent[0]
check("title matches usage-limit pause", title == "coxd · paused for usage limit")
check("priority is low", priority == "low")
check("first message body mentions count", "1 task" in body)
check("first message body mentions resume time",
      re.search(r"resume ~\d{2}:\d{2}", body) is not None)

# Case 2: later park with a different reset_at (+5h) produces a second message
quota.park("task-test-1", base_reset + 5 * 3600, "implement")
check("different reset_at (+5h) → second message", len(sent) == 2)
check("second message body reflects waiting task count", "3 tasks" in sent[1][1])
check("second message body mentions resume time",
      re.search(r"resume ~\d{2}:\d{2}", sent[1][1]) is not None)

# Case 3: slightly different fallback reset_at within same 5-minute bucket → 1 message
reset_case()
aligned_reset = (int(time.time() + 3600) // 300) * 300
quota.park("task-test-1", aligned_reset, "implement")
quota.park("task-test-2", aligned_reset + 12.5, "implement")
check("fallback jitter within same bucket → 1 message", len(sent) == 1)

# Case 4: COXD_NOTIFY_QUOTA=off → 0 messages, tasks still parked in waiting_quota
reset_case()
os.environ["COXD_NOTIFY_QUOTA"] = "off"
quota.park("task-test-1", base_reset, "implement")
quota.park("task-test-2", base_reset + 5 * 3600, "review")
check("COXD_NOTIFY_QUOTA=off → 0 messages", len(sent) == 0)
check("COXD_NOTIFY_QUOTA=off: task-test-1 still waiting_quota",
      store.get_task("task-test-1")["state"] == "waiting_quota")
check("COXD_NOTIFY_QUOTA=off: task-test-2 still waiting_quota",
      store.get_task("task-test-2")["state"] == "waiting_quota")

# Case 5: unknown COXD_NOTIFY_QUOTA value behaves like once
reset_case()
os.environ["COXD_NOTIFY_QUOTA"] = "unexpected-value"
quota.park("task-test-1", base_reset, "implement")
quota.park("task-test-2", base_reset, "implement")
check("unknown COXD_NOTIFY_QUOTA behaves like once", len(sent) == 1)

print("OK" if not fails else f"{fails} FAILED")
raise SystemExit(1 if fails else 0)
