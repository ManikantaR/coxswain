"""Notification audit log — store, notify, loop call sites, and board payload.

Standalone (coxd has no pytest harness). Throwaway home:
    cd coxd && COXD_HOME=$(mktemp -d) ../.venv/bin/python test_notify_log.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-notify-log-")
os.environ["COXD_NTFY_TOPIC"] = "test-topic"
os.environ.pop("COXD_TG_TOKEN", None)
os.environ.pop("COXD_TG_CHAT", None)
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import board  # noqa: E402
import notify  # noqa: E402
import store  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

fails = 0


def check(name: str, cond: bool) -> None:
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


def _rows() -> list[dict]:
    with store._conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM notify_log ORDER BY rowid").fetchall()]


def _clear_log() -> None:
    with store._conn() as c:
        c.execute("DELETE FROM notify_log")


# Deterministic non-quiet window for tests
notify.in_quiet_hours = lambda now=None: False  # type: ignore[assignment]
notify._ntfy = lambda *a, **k: None  # type: ignore[assignment]
notify._telegram = lambda *a, **k: None  # type: ignore[assignment]

# 1. Task-scoped send writes notify_log row and notify-sent event without message/copy_text
store.create_task("task-test-1", "repo-test", "brief", "/wt")
sent = notify.notify(
    "title-a", "secret body text", priority="high", copy_text="cmd-1",
    task_id="task-test-1", reason="gate-red",
)
check("task send returns ['ntfy']", sent == ["ntfy"])
evs = [e for e in store.events("task-test-1") if e["kind"] == "notify-sent"]
check("one notify-sent event written", len(evs) == 1)
ev_data = evs[0]["data"] if evs else {}
check(
    "notify-sent event fields match and omit message/copy_text",
    ev_data.get("channels") == ["ntfy"]
    and ev_data.get("title") == "title-a"
    and ev_data.get("priority") == "high"
    and ev_data.get("reason") == "gate-red"
    and ev_data.get("silent") is False
    and "message" not in ev_data
    and "copy_text" not in ev_data,
)
rows = _rows()
check(
    "notify_log row matches task send",
    len(rows) == 1
    and rows[0]["task_id"] == "task-test-1"
    and rows[0]["title"] == "title-a"
    and rows[0]["priority"] == "high"
    and rows[0]["reason"] == "gate-red"
    and json.loads(rows[0]["channels"]) == ["ntfy"]
    and rows[0]["silent"] == 0,
)

# 2. Failed send: notify raises, logs channels == []; notify_async swallows and logs
def _boom(*_a, **_k) -> None:
    raise RuntimeError("ntfy down")


notify._ntfy = _boom  # type: ignore[assignment]
raised = False
try:
    notify.notify("title-fail", "body", priority="default", task_id="task-test-1", reason="err")
except RuntimeError:
    raised = True
check("failed notify still raises", raised)
rows = _rows()
check(
    "failed notify logs channels == []",
    len(rows) == 2 and rows[-1]["title"] == "title-fail" and json.loads(rows[-1]["channels"]) == [],
)

async_called = threading.Event()


def _boom_async(*_a, **_k) -> None:
    async_called.set()
    raise RuntimeError("ntfy async down")


notify._ntfy = _boom_async  # type: ignore[assignment]
async_raised = False
try:
    notify.notify_async("title-async-fail", "body", priority="default", reason="async-err")
except Exception:
    async_raised = True
check("notify_async does not raise on failure", not async_raised)
check("notify_async thread executed", async_called.wait(timeout=3.0))
deadline = time.time() + 2.0
while len(_rows()) < 3 and time.time() < deadline:
    time.sleep(0.02)
rows = _rows()
check(
    "notify_async failure logged with channels == []",
    len(rows) == 3
    and rows[-1]["title"] == "title-async-fail"
    and json.loads(rows[-1]["channels"]) == [],
)

# 2b. Partial failure: ntfy succeeds, telegram raises -> logs ["ntfy"]
notify._ntfy = lambda *a, **k: None  # type: ignore[assignment]
notify._telegram = _boom  # type: ignore[assignment]
os.environ["COXD_TG_TOKEN"] = "tok-test"
os.environ["COXD_TG_CHAT"] = "chat-test-1"
part_raised = False
try:
    notify.notify("title-partial", "body")
except RuntimeError:
    part_raised = True
os.environ.pop("COXD_TG_TOKEN", None)
os.environ.pop("COXD_TG_CHAT", None)
notify._telegram = lambda *a, **k: None  # type: ignore[assignment]
rows = _rows()
check(
    "partial failure raises and logs succeeded channels",
    part_raised
    and rows[-1]["title"] == "title-partial"
    and json.loads(rows[-1]["channels"]) == ["ntfy"],
)

# 2c. Logging failure never breaks notify
_orig_log = store.log_notify
store.log_notify = _boom  # type: ignore[assignment]
res_log_err = notify.notify("title-log-err", "body")
store.log_notify = _orig_log
check("logging error does not break notify", res_log_err == ["ntfy"])

# 3. Factory-level send (no task_id) adds notify_log row and no event
with store._conn() as c:
    ev_count_before = c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
row_count_before = len(_rows())
notify.notify("title-factory", "factory body", priority="default")
with store._conn() as c:
    ev_count_after = c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
rows = _rows()
check(
    "factory-level send adds notify_log row and no event",
    len(rows) == row_count_before + 1
    and rows[-1]["task_id"] is None
    and rows[-1]["title"] == "title-factory"
    and ev_count_after == ev_count_before,
)

# 4. silent is True for priority="low"
notify.notify("title-low", "low body", priority="low", task_id="task-test-1", reason="info")
rows = _rows()
evs_low = [e for e in store.events("task-test-1") if e["kind"] == "notify-sent"]
check(
    "priority='low' logs silent=1 and event silent=True",
    rows[-1]["silent"] == 1 and evs_low[-1]["data"]["silent"] is True,
)

# 5. Unconfigured notify sends nothing but still logs the event (channels [])
os.environ.pop("COXD_NTFY_TOPIC", None)
before_unconf = len(_rows())
res_unconf = notify.notify("title-unconfigured", "body", task_id="task-test-1", reason="noop")
check(
    "unconfigured notify returns [] and logs an unsent event",
    res_unconf == [] and len(_rows()) == before_unconf + 1
    and json.loads(_rows()[-1]["channels"]) == [],
)
os.environ["COXD_NTFY_TOPIC"] = "test-topic"

# 6. notify_counts(7) groups by title and excludes timestamps older than 7 days
_clear_log()
now = 1_700_000_000.0
with store._conn() as c:
    c.executemany(
        "INSERT INTO notify_log(ts,task_id,title,priority,reason,channels,silent) "
        "VALUES(?,?,?,?,?,?,?)",
        [
            (now - 100, None, "title-b", "default", None, '["ntfy"]', 0),
            (now - 200, None, "title-a", "default", None, '["ntfy"]', 0),
            (now - 300, None, "title-a", "high", None, '["ntfy"]', 0),
            (now - 400, None, "title-c", "default", None, '["ntfy"]', 0),
            (now - 8 * 86400, None, "title-old", "default", None, '["ntfy"]', 0),
            (now - 9 * 86400, None, "title-a", "default", None, '["ntfy"]', 0),
        ],
    )
counts = store.notify_counts(7, now=now)
check(
    "notify_counts(7) groups, sorts by n DESC then title, and excludes >7d",
    counts == [
        {"title": "title-a", "n": 2},
        {"title": "title-b", "n": 1},
        {"title": "title-c", "n": 1},
    ],
)

# 7. /api/factory and board._tasks_payload()["factory"] contain alerts_7d
_clear_log()
notify.notify("title-a", "body")
notify.notify("title-a", "body")
notify.notify("title-b", "body")

client = TestClient(board.app, base_url="http://localhost:8791")
fac_api = client.get("/api/factory").json()
want_alerts = [{"title": "title-a", "n": 2}, {"title": "title-b", "n": 1}]
check("/api/factory contains alerts_7d", fac_api.get("alerts_7d") == want_alerts)
fac_payload = board._tasks_payload()["factory"]
check(
    "_tasks_payload()['factory'] contains alerts_7d",
    fac_payload.get("alerts_7d") == want_alerts,
)
check(
    "System panel renders Alerts sent (7 d) row with escaping",
    "Alerts sent (7 d)" in board._HTML
    and "id=salerts" in board._HTML
    and "esc(a.title)" in board._HTML,
)

print("OK" if not fails else f"{fails} FAILED")
raise SystemExit(1 if fails else 0)
