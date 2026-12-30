"""Notification levels: now / together / board (issue #347).

Standalone script (exit 0 = pass). Fake clock (aware datetimes passed to flush_due) and a
fake sender (notify._send replaced), throwaway COXD_HOME, invented ids only.
"""
from __future__ import annotations

import ast
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, str(HERE))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-levels-")
os.environ["COXD_NTFY_TOPIC"] = "test-topic"
os.environ["COXD_TZ"] = "America/New_York"
os.environ["COXD_QUIET"] = "22:00-07:15"
os.environ.pop("COXD_DIGEST_TIMES", None)
for v in ("COXD_TG_TOKEN", "COXD_TG_CHAT"):
    os.environ.pop(v, None)

import ci_backpressure as cb  # noqa: E402
import loop  # noqa: E402
import notify  # noqa: E402
import store  # noqa: E402

ET = ZoneInfo("America/New_York")
fails = 0
SENT: list[dict] = []
FAIL_SEND = [False]


def check(name: str, cond: bool) -> None:
    global fails
    if not cond:
        fails += 1
        print("FAIL", name)
    else:
        print("ok  ", name)


def fake_send(title, message, priority, silent, copy_text, out=None):
    if FAIL_SEND[0]:
        raise OSError("network down")
    SENT.append({"title": title, "message": message, "silent": silent})
    if out is not None:
        out.append("ntfy")
    return ["ntfy"]


notify._send = fake_send


def reset() -> None:
    SENT.clear()
    FAIL_SEND[0] = False
    p = notify._queue_path()
    if p.exists():
        p.unlink()


def at(y, mo, d, h, mi=0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=ET)


def mk(tid: str, state: str) -> None:
    store.create_task(tid, "repo-test", "brief", "/tmp/wt")
    store.set_state(tid, state)


# 1. every notification call in the code base names a kind that has a level
bad = []
for f in sorted(HERE.glob("*.py")):
    if f.name.startswith("test_") or f.name == "notify.py":
        continue
    for node in ast.walk(ast.parse(f.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
        if name not in ("notify", "notify_async", "_notify_async", "notify_fn", "_deliver"):
            continue
        if name == "notify" and not (isinstance(fn, ast.Attribute)
                                     and getattr(fn.value, "id", "") == "notify"):
            continue
        kw = {k.arg: k.value for k in node.keywords}
        v = kw.get("kind")
        if v is None and not any(k.arg is None for k in node.keywords):
            bad.append(f"{f.name}:{node.lineno} no kind")
        elif isinstance(v, ast.Constant) and v.value not in notify.LEVELS:
            bad.append(f"{f.name}:{node.lineno} unknown kind {v.value}")
check("every notify call has a kind with a level: " + ", ".join(bad), not bad)
check("unknown kind is sent as now", notify.level_of("brand-new-kind") == "now"
      and notify.level_of(None) == "now")
check("all levels valid", set(notify.LEVELS.values()) <= {"now", "together", "board"})

# 2. login expired: sent at once, silent at night, never collected
reset()
r = notify.notify("coxd · login", "log in", "high", kind="login-expired")
check("login expired sent at once", r == ["ntfy"] and len(SENT) == 1)
check("login expired not queued", notify.pending() == [])
orig = notify.in_quiet_hours
notify.in_quiet_hours = lambda now=None: True
notify.notify("coxd · login", "log in", "high", kind="login-expired")
notify.in_quiet_hours = orig
check("quiet hours: still delivered, silently", len(SENT) == 2 and SENT[-1]["silent"] is True)

# 3. CI holds: 10 holds + 10 releases send nothing, log 20 board rows, count 0 real sends
reset()
before = store.notify_level_counts().get("board", 0)
for i in range(10):
    notify.notify(f"coxd · CI hold on repo-test-{i}", "held", kind="ci-hold")
    notify.notify(f"coxd · CI hold released on repo-test-{i}", "ok", kind="ci-hold-release")
check("10 holds + 10 releases: nothing sent, nothing queued",
      SENT == [] and notify.pending() == [])
check("20 board rows logged", store.notify_level_counts().get("board", 0) - before == 20)
check("board alert count shows only real sends",
      not any(r["title"].startswith("coxd · CI hold") for r in store.notify_counts()))

# 4. a 2h05m hold shows up once in the next message; released first -> gone
reset()
SLUG = "acme/repo-test"
state = {"repos": [{"slug": SLUG, "summary": {"jobs_waiting": 99}, "queue": [{"waited_s": 6000}]}]}
cb.reset()
import time as _t  # noqa: E402

t0 = _t.time() - 2 * 3600 - 400  # recent enough that the hold is not stale
cb.refresh(get_ci=lambda: state, notify_fn=notify.notify, now=lambda: t0)
check("hold start: nothing sent", SENT == [] and notify.pending() == [])
cb.refresh(get_ci=lambda: state, notify_fn=notify.notify, now=lambda: t0 + 2 * 3600 + 300)
cb.refresh(get_ci=lambda: state, notify_fn=notify.notify, now=lambda: t0 + 2 * 3600 + 600)
check("hold over 2h queues exactly one item", len(notify.pending()) == 1)
n1 = notify.flush_due(at(2026, 11, 2, 13, 0), summary_fn=None)
check("sent once in the next message", n1 == ["ntfy"] and len(SENT) == 1
      and "held for over 2 hours" in SENT[0]["message"])
reset()
cb.reset()
cb.refresh(get_ci=lambda: state, notify_fn=notify.notify, now=lambda: t0)
cb.refresh(get_ci=lambda: state, notify_fn=notify.notify, now=lambda: t0 + 2 * 3600 + 300)
cb.refresh(get_ci=lambda: {"repos": [{"slug": SLUG, "summary": {"jobs_waiting": 0},
                                      "queue": []}]},
           notify_fn=notify.notify, now=lambda: t0 + 2 * 3600 + 400)
check("released before the message: no line", notify.flush_due(at(2026, 11, 2, 13, 0)) == [])

# 5. one PR reported twice -> one line; merged before the slot -> no line
reset()
mk("task-test-1", "pr_ready")
notify.notify("t", "repo-test#7 Add widget", kind="ready-to-merge", task_id="task-test-1",
              key="task-test-1")
notify.notify("t2", "repo-test#7: 1 open decision", kind="open-decisions",
              task_id="task-test-1", key="task-test-1")
notify.flush_due(at(2026, 11, 2, 13, 0))
msg = SENT[-1]["message"]
check("one PR, two reports: one line", msg.count("•") == 1 and "Ready to merge" in msg)
check("no internal codes in text", "review-findings" not in msg and "gate-infra" not in msg)
reset()
mk("task-test-2", "pr_ready")
notify.notify("t", "repo-test#8 Fix", kind="ready-to-merge", task_id="task-test-2",
              key="task-test-2")
notify.notify("t2", "[review-findings] repo-test#8 gate-infra", kind="open-decisions",
              task_id="task-test-2", key="task-test-2")
store.set_state("task-test-2", "landed")
check("merged before 13:00: no line", notify.flush_due(at(2026, 11, 3, 13, 0)) == [] and not SENT)
reset()
mk("task-test-3", "needs_human")
notify.notify("t", "[review-findings] repo-test#9 gate-infra stuck", kind="needs-human",
              task_id="task-test-3", key="task-test-3")
notify.flush_due(at(2026, 11, 4, 13, 0))
check("reason codes scrubbed from text",
      "review-findings" not in SENT[-1]["message"] and "gate-infra" not in SENT[-1]["message"])
check("grouped under Other", "Other" in SENT[-1]["message"])

# 6. nothing new: nothing sent; open items repeated only at the first slot of the day
reset()
mk("task-test-4", "pr_ready")
notify.notify("t", "repo-test#10 Thing", kind="ready-to-merge", task_id="task-test-4",
              key="task-test-4")
check("first slot sends", notify.flush_due(at(2026, 11, 5, 13, 0)) == ["ntfy"])
check("same slot again: nothing", notify.flush_due(at(2026, 11, 5, 13, 30)) == [])
check("18:00 nothing new: nothing sent", notify.flush_due(at(2026, 11, 5, 18, 0)) == [])
check("next 08:00 repeats the open item", notify.flush_due(at(2026, 11, 6, 8, 0)) == ["ntfy"])
check("next 13:00 nothing new: nothing", notify.flush_due(at(2026, 11, 6, 13, 0)) == [])

# 7. restart between collecting and sending; failed send retried, nothing sent twice
reset()
mk("task-test-5", "pr_ready")
notify.notify("t", "repo-test#11 Restart", kind="ready-to-merge", task_id="task-test-5",
              key="task-test-5")
import importlib  # noqa: E402

importlib.reload(notify)  # a restart: only the file on disk survives
notify._send = fake_send
FAIL_SEND[0] = True
check("failed send: nothing delivered", notify.flush_due(at(2026, 11, 7, 13, 0)) == [] and not SENT)
check("failed send keeps the item", len(notify.pending()) == 1)
FAIL_SEND[0] = False
check("retry next pass sends", notify.flush_due(at(2026, 11, 7, 13, 5)) == ["ntfy"])
check("exactly one message in total", len(SENT) == 1)
check("and not again", notify.flush_due(at(2026, 11, 7, 13, 10)) == [])

# 8. daylight saving: each slot fires once, none skipped
for (y, mo, d, label) in ((2026, 3, 8, "spring forward"), (2026, 11, 1, "fall back")):
    reset()
    fired = 0
    for i, (h, mi) in enumerate([(7, 30), (8, 0), (9, 0), (13, 0), (13, 40), (18, 0), (19, 0)]):
        mk(f"task-test-dst-{mo}-{i}", "pr_ready")
        notify.notify("t", f"repo-test#{i} dst", kind="ready-to-merge",
                      task_id=f"task-test-dst-{mo}-{i}", key=f"task-test-dst-{mo}-{i}")
        fired += bool(notify.flush_due(at(y, mo, d, h, mi)))
    # fixed: the carried-over 18:00 slot of the day before (07:30), then 08:00, 13:00, 18:00
    check(f"{label}: each slot fires once, none skipped or doubled", fired == 4)
uniq = {notify.latest_slot(at(2026, 11, 1, 1, 30))[0],
        notify.latest_slot(datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=ET))[0]}
check("repeated 01:30 on fall-back maps to a single slot id", len(uniq) == 1)

# 9. COXD_DIGEST_TIMES
os.environ["COXD_DIGEST_TIMES"] = "09:30, 17:00"
check("custom times", notify.digest_times() == [(9, 30), (17, 0)])
for bad_val in ("nonsense", "25:00", "8:00,x", ""):
    os.environ["COXD_DIGEST_TIMES"] = bad_val
    check(f"bad value {bad_val!r} gives the default",
          notify.digest_times() == [(8, 0), (13, 0), (18, 0)])
os.environ.pop("COXD_DIGEST_TIMES")

# 10. real loop path: owner-only stops go at once, others are collected
reset()
mk("task-test-6", "needs_human")
loop._notify_async("coxd · needs you", "x", "high", task_id="task-test-6",
                   kind="needs-human-owner")
import time  # noqa: E402

time.sleep(0.3)  # notify_async runs on a daemon thread
check("owner-only reason is sent at once", len(SENT) == 1)

# 11. a slow send: the event loop keeps running, the lock is not held while sending, an
# item replaced meanwhile stays open, and two flushes together send once
import asyncio  # noqa: E402
import inspect  # noqa: E402
import threading  # noqa: E402
import time as _time  # noqa: E402

import watchdog  # noqa: E402

check("watchdog runs flush_digest off the event loop",
      "asyncio.to_thread(flush_digest)" in inspect.getsource(watchdog.run))

ENTERED, RELEASE = threading.Event(), threading.Event()


def slow_send(title, message, priority, silent, copy_text, out=None):
    ENTERED.set()
    RELEASE.wait(10)  # a fake: released by the test, never a real wait
    SENT.append({"title": title, "message": message, "silent": silent})
    return ["ntfy"]


async def slow_case() -> dict:
    res: dict = {}
    loop_ = asyncio.get_running_loop()
    ticks = [0]

    async def ticker():
        while not RELEASE.is_set():
            ticks[0] += 1
            await asyncio.sleep(0.01)

    tick_task = asyncio.create_task(ticker())
    first = asyncio.create_task(asyncio.to_thread(notify.flush_due, at(2026, 11, 9, 13, 0)))
    await loop_.run_in_executor(None, ENTERED.wait, 5)
    before = ticks[0]
    await asyncio.sleep(0.1)
    res["loop_ran"] = ticks[0] > before
    t0 = _time.monotonic()
    await asyncio.to_thread(
        notify.enqueue, "ready-to-merge", "t", "repo-test#20 NEWER", key="task-test-7",
        task_id="task-test-7", renew=True)  # from another thread, during the send
    res["enqueue_fast"] = _time.monotonic() - t0 < 1.0
    res["second_flush"] = await asyncio.to_thread(notify.flush_due, at(2026, 11, 9, 13, 5))
    RELEASE.set()
    res["first"] = await first
    tick_task.cancel()
    return res


reset()
mk("task-test-7", "pr_ready")
mk("task-test-8", "pr_ready")
notify.enqueue("ready-to-merge", "t", "repo-test#20 OLDER", key="task-test-7",
               task_id="task-test-7")
notify.enqueue("ready-to-merge", "t", "repo-test#21 Other", key="task-test-8",
               task_id="task-test-8")
notify._send = slow_send
r11 = asyncio.run(slow_case())
notify._send = fake_send
check("slow send: the event loop keeps running", r11["loop_ran"])
check("slow send: enqueue from another thread returns at once", r11["enqueue_fast"])
check("two flushes together: the second sends nothing", r11["second_flush"] == [])
check("two flushes together: sent once", r11["first"] == ["ntfy"] and len(SENT) == 1)
check("the sent message had the older text", "OLDER" in SENT[0]["message"])
left = [i["line"] for i in notify.pending()]
check("item replaced during the send is still open", left == ["repo-test#20 NEWER"])
check("the replaced item goes in the next message",
      notify.flush_due(at(2026, 11, 9, 18, 0)) == ["ntfy"] and "NEWER" in SENT[-1]["message"])
check("and then nothing is left", notify.pending() == [])
reset()
mk("task-test-9", "pr_ready")
notify.enqueue("ready-to-merge", "t", "repo-test#22 Retry", key="task-test-9",
               task_id="task-test-9")
FAIL_SEND[0] = True
check("failed send after a slow-path change: nothing sent",
      notify.flush_due(at(2026, 11, 10, 13, 0)) == [] and not SENT)
FAIL_SEND[0] = False
check("failed send is tried again, once",
      notify.flush_due(at(2026, 11, 10, 13, 5)) == ["ntfy"] and len(SENT) == 1)

# 12. a long digest arrives in parts; a failed channel is not repeated; a permanent refusal
# closes the slot; a second long hold is reported
import re  # noqa: E402
import urllib.error  # noqa: E402

reset()
for i in range(40):
    mk(f"task-test-L{i}", "pr_ready")
    notify.enqueue("ready-to-merge", "t", f"repo-test#{i} " + "word " * 30 + f"END{i}",
                   key=f"task-test-L{i}", task_id=f"task-test-L{i}")
notify.enqueue("needs-human", "t", "z" * 5000, key="task-test-LONG")
check("test digest is over the Telegram limit",
      sum(len(i["line"]) for i in notify.pending()) > 6000)
check("long digest is sent", notify.flush_due(at(2026, 11, 12, 13, 0)) == ["ntfy"])
check("in several parts", len(SENT) > 1)
check("each part is under the limit (UTF-16 units)",
      all(notify._u16(m["title"]) + notify._u16(m["message"]) + 400 <= notify.TG_LIMIT
          for m in SENT))
whole = "\n".join(m["message"] for m in SENT)
check("every item once", all(len(re.findall(rf"END{i}\b", whole)) == 1 for i in range(40)))
check("group heading repeated for a continued part", "Ready to merge (cont.)" in whole)
check("an over-long line is cut with an ellipsis", "…" in whole)
check("the 'now' path is split too",
      len(notify.split_message("t", "\n".join(["x" * 90] * 200))) > 1)

# a channel that failed does not make the others repeat
reset()
mk("task-test-C1", "pr_ready")
notify.enqueue("ready-to-merge", "t", "repo-test#50 Chan", key="task-test-C1",
               task_id="task-test-C1")
CALLS: list[str] = []
TG_FAIL = [urllib.error.URLError("down")]


importlib.reload(notify)  # the real _send again (earlier sections faked it)
notify._config = lambda: {"ntfy_topic": "t", "telegram_token": "x", "telegram_chat": "1"}
notify._ntfy = lambda *a, **k: CALLS.append("ntfy")


def tg(*a, **k):
    CALLS.append("telegram")
    if TG_FAIL:
        raise TG_FAIL[0]


notify._telegram = tg
check("telegram fails: slot stays open", notify.flush_due(at(2026, 11, 13, 13, 0)) == []
      and CALLS == ["ntfy", "telegram"])
TG_FAIL.clear()
check("next pass sends only to telegram",
      notify.flush_due(at(2026, 11, 13, 13, 5)) == ["ntfy", "telegram"]
      and CALLS == ["ntfy", "telegram", "telegram"])
check("and then nothing is open", notify.pending() == [])

# a permanent 400 closes the slot and keeps the items
reset()
mk("task-test-C2", "pr_ready")
notify.enqueue("ready-to-merge", "t", "repo-test#51 Refused", key="task-test-C2",
               task_id="task-test-C2")
CALLS.clear()
TG_FAIL.append(urllib.error.HTTPError("http://x", 400, "bad", {}, None))
check("permanent refusal: nothing sent", notify.flush_due(at(2026, 11, 14, 13, 0)) == [])
n_calls = len(CALLS)
check("slot closed: not retried every pass",
      notify.flush_due(at(2026, 11, 14, 13, 5)) == [] and len(CALLS) == n_calls)
check("items kept for the next slot", len(notify.pending()) == 1)

# a second long hold after a release is reported again
reset()
cb.reset()
notify.enqueue("ci-hold-long", "t", "held 1", key="ci-hold:repo-x")
q = notify._load_queue()
q["items"]["ci-hold:repo-x"]["sent_ts"] = 1.0
notify._save_queue(q)
notify.enqueue("ci-hold-long", "t", "held again", key="ci-hold:repo-x", renew=True)
again = notify._load_queue()["items"]["ci-hold:repo-x"]
check("renewed long hold is open again", again["sent_ts"] is None
      and again["line"] == "held again")

# back to the plain fake sender (the sections above swapped in channel-level fakes)
notify._send = fake_send
# every `together` kind, enqueued in the state it is really raised in, is delivered
# exactly once in the next message (and never repeated by the same-day slots)
def _case_task(tid, state, **kw):
    mk(tid, state)
    return dict(task_id=tid, key=kw.get("key", tid))


def _deploy_held_task(tid):
    mk(tid, "landed")
    store.append_event(tid, "deploy-held", {"reason": "needs a person"})
    return dict(task_id=tid, key=tid)


TOGETHER_CASES = {  # kind -> list of (label, setup returning notify kwargs)
    "ready-to-merge": [("pr_ready", lambda t: _case_task(t, "pr_ready"))],
    "open-decisions": [("needs_human", lambda t: _case_task(t, "needs_human")),
                       ("deploy-held landed", _deploy_held_task),
                       ("waiting_quota", lambda t: _case_task(t, "waiting_quota")),
                       ("pii-block, no task", lambda t: dict(key=f"pii-block:{t}"))],
    "agy-queue": [("no task", lambda t: dict(key="agy-queue-ready"))],
    "needs-human": [("needs_human", lambda t: _case_task(t, "needs_human"))],
    "needs-choice": [("needs_choice", lambda t: _case_task(t, "needs_choice"))],
    "auto-merge-demoted": [("landed", lambda t: _case_task(t, "landed", key=None))],
    "post-grade": [("landed", lambda t: _case_task(t, "landed", key=None))],
    "task-quiet": [("working", lambda t: _case_task(t, "working"))],
    "monthly-spend": [("no task", lambda t: {})],
    "denylist-review": [("no task", lambda t: {})],
}
check("every together kind has a delivery case",
      set(TOGETHER_CASES) | {"ci-hold-long"}
      == {k for k, v in notify.LEVELS.items() if v == "together"})
for n_case, (kind, cases) in enumerate(sorted(TOGETHER_CASES.items())):
    for label, setup in cases:
        reset()
        cb.reset()
        tid = f"task-test-T{n_case}{label[:2].replace(' ', '')}"
        kw = setup(tid)
        if kw.get("key", 0) is None:
            kw.pop("key")
        mark = f"zz-marker-{kind}-{n_case}"
        notify.notify(f"coxd · {kind}", mark, kind=kind, **kw)
        notify.flush_due(at(2026, 11, 20, 13, 0))
        once = len(SENT) == 1 and SENT[0]["message"].count(mark) == 1
        check(f"{kind} ({label}): in the next message exactly once", once)
        notify.flush_due(at(2026, 11, 20, 18, 0))
        check(f"{kind} ({label}): not repeated in the same-day slot",
              len(SENT) == 1)
reset()
cb.reset()
notify.enqueue("ci-hold-long", "t", "zz-marker-ci-hold-long", key="ci-hold:acme/repo-q")
state_q = {"repos": [{"slug": "acme/repo-q", "summary": {"jobs_waiting": 99},
                      "queue": [{"waited_s": 6000}]}]}
t1 = _t.time() - 2 * 3600 - 400
cb.refresh(get_ci=lambda: state_q, notify_fn=notify.notify, now=lambda: t1)
cb.refresh(get_ci=lambda: state_q, notify_fn=notify.notify, now=lambda: t1 + 2 * 3600 + 300)
notify.flush_due(at(2026, 11, 20, 13, 0))
check("ci-hold-long (held): in the next message exactly once",
      len(SENT) == 1 and SENT[0]["message"].count("repo-q") == 1)

# a landed PR graded below clean is delivered once, then dropped (not repeated at 08:00)
reset()
mk("task-test-G1", "landed")
notify.notify("coxd: landed PR graded B", "repo-test: PR graded below clean",
              kind="post-grade", task_id="task-test-G1")
check("post-grade on a landed task stays queued", len(notify.pending()) == 1)
notify.flush_due(at(2026, 11, 21, 13, 0))
check("post-grade delivered once", len(SENT) == 1 and "graded below clean" in SENT[0]["message"])
notify.flush_due(at(2026, 11, 22, 8, 0))
check("post-grade not repeated in the 08:00 message", len(SENT) == 1
      and notify._load_queue()["items"] == {})

# an auto-merge demotion for a PR that landed before the flush is delivered once
reset()
mk("task-test-G2", "pr_ready")
notify.notify("coxd: auto-merge demoted", "repo-test: returned to manual",
              kind="auto-merge-demoted", task_id="task-test-G2")
store.set_state("task-test-G2", "landed")
notify.flush_due(at(2026, 11, 21, 13, 0))
check("demotion that landed before the flush: delivered once",
      len(SENT) == 1 and SENT[0]["message"].count("returned to manual") == 1)
notify.flush_due(at(2026, 11, 22, 8, 0))
check("demotion not repeated", len(SENT) == 1)

# an archived landed task's grade is still delivered; ready-to-merge for it is not
reset()
mk("task-test-G3", "landed")
notify.notify("t", "graded line", kind="post-grade", task_id="task-test-G3")
notify.notify("t", "ready line", kind="ready-to-merge", task_id="task-test-G3")
notify.flush_due(at(2026, 11, 21, 13, 0))
m3 = SENT[-1]["message"] if SENT else ""
check("grade kept, stale ready line dropped", "graded line" in m3 and "ready line" not in m3)

print("OK" if not fails else f"{fails} FAILED")
raise SystemExit(1 if fails else 0)
