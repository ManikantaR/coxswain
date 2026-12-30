"""Stall ping (once), quiet-hours silence, and the once-a-day morning summary.

Standalone (coxd has no pytest harness). Throwaway home:
    cd coxd && COXD_HOME=$(mktemp -d) ../.venv/bin/python test_watchdog.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-wd-")

import notify  # noqa: E402
import store  # noqa: E402
import watchdog  # noqa: E402

fails = 0
sent: list[tuple] = []
notify.notify_async = lambda title, msg, priority="default", **kw: sent.append((title, msg))


def check(name: str, cond: bool) -> None:
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


ET = ZoneInfo("America/New_York")
# quiet hours (default 22:00-07:15, wraps midnight)
check("23:30 is quiet", notify.in_quiet_hours(datetime(2026, 11, 2, 23, 30, tzinfo=ET)))
check("03:00 is quiet", notify.in_quiet_hours(datetime(2026, 11, 2, 3, 0, tzinfo=ET)))
check("07:15 is not quiet", not notify.in_quiet_hours(datetime(2026, 11, 2, 7, 15, tzinfo=ET)))
check("14:00 is not quiet", not notify.in_quiet_hours(datetime(2026, 11, 2, 14, 0, tzinfo=ET)))

# stall: quiet 50 min → one ping; second pass → no repeat
store.create_task("w1", "repo", "brief", "/wt")
store.set_state("w1", "working")
store.append_event("w1", "say", {"text": "thinking"})
later = time.time() + 50 * 60
check("stalled task pinged", watchdog.check_stalls(later) == ["w1"])
check("not pinged twice", watchdog.check_stalls(later + 600) == [])
store.append_event("w1", "say", {"text": "moving again"})
check("fresh activity → no ping", watchdog.check_stalls(time.time() + 60) == [])

# summary content
store.create_task("r1", "repo", "brief", "/wt")
store.set_pr_url("r1", "https://github.com/o/r/pull/1")
store.set_state("r1", "pr_ready")
store.create_task("h1", "repo", "brief", "/wt")
store.set_state("h1", "needs_human", "gate-red")
txt = watchdog.summary_text()
check("summary lists ready PR", "Ready to merge (1)" in txt and "pull/1" in txt)
check("summary lists needs-you + reason", "Needs you (1)" in txt and "gate-red" in txt)
check("summary lists running", "Running: w1" in txt)

# grouped by repo, with deploys + merge-level changes since the previous digest
store.create_task("g1", "alpha-app", "brief", "/wt")
store.append_event("g1", "greenlight", {"tier": "GREEN"})
store.append_event("g1", "deployed", {"command": "x"})
store.create_task("g2", "beta-svc", "brief", "/wt")
store.set_state("g2", "needs_human", "gate-red")
g = watchdog.summary_text(since=time.time() - 60)
check("two repo headers", "== alpha-app ==" in g and "== beta-svc ==" in g)
check("beta needs-you under beta",
      g.index("== alpha-app ==") < g.index("== beta-svc ==") < g.index("g2"))
check("deploy + tier shown", "Deploys since last digest: 1" in g and "g1 → GREEN" in g)
check("old events excluded", "Deploys since" not in watchdog.summary_text(since=time.time() + 60))

# the 08:00 collected message replaces the morning summary: nothing new -> nothing sent,
# a queued item goes out once at the slot and the summary body rides along
import notify  # noqa: E402

notify._send = lambda title, message, priority, silent, copy_text, out=None: (
    sent.append((title, message)) or ["ntfy"])
store.create_task("m1", "alpha-app", "brief", "/tmp/wt")
store.set_state("m1", "pr_ready")
notify.enqueue("ready-to-merge", "t", "alpha PR #1", key="m1", task_id="m1")
sent.clear()
flush = watchdog.flush_digest
check("18:00 slot sends it", flush(datetime(2026, 11, 1, 18, 0, tzinfo=ET)) == ["ntfy"])
check("07:10 → nothing new", not flush(datetime(2026, 11, 2, 7, 10, tzinfo=ET)))
check("08:01 → sent", flush(datetime(2026, 11, 2, 8, 1, tzinfo=ET)) == ["ntfy"])
check("summary body carried", "Overnight" in sent[-1][1] and "alpha PR #1" in sent[-1][1])
check("13:00 nothing new → nothing", not flush(datetime(2026, 11, 2, 13, 0, tzinfo=ET)))
check("next 08:00 repeats the open item", flush(datetime(2026, 11, 3, 8, 0, tzinfo=ET)) == ["ntfy"])

print("OK" if not fails else f"{fails} FAILED")
raise SystemExit(1 if fails else 0)
