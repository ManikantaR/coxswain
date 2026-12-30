"""Needs-you notifications (DESIGN-V35) — the AFK ping.

Fires when a task needs the captain: pr_ready (merge me) or needs_human (I'm
stuck). Zero-config default is ntfy (just a topic name — install the ntfy app,
subscribe, done); Telegram supported if a bot token+chat are configured. Config
from env (COXD_NTFY_TOPIC / COXD_NTFY_SERVER / COXD_TG_TOKEN / COXD_TG_CHAT /
COXD_BOARD_URL) or COXD_HOME/notify.json. Unconfigured = silent no-op. Sends
fire-and-forget on a daemon thread so the loop never blocks on the network.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import registry
import store


def _config() -> dict:
    cfg: dict = {}
    p = registry.home() / "notify.json"
    if p.exists():
        try:
            cfg = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            cfg = {}
    env = {
        "ntfy_topic": "COXD_NTFY_TOPIC", "ntfy_server": "COXD_NTFY_SERVER",
        "telegram_token": "COXD_TG_TOKEN", "telegram_chat": "COXD_TG_CHAT",
        "board_url": "COXD_BOARD_URL",
    }
    for key, var in env.items():
        if os.environ.get(var):
            cfg[key] = os.environ[var]
    cfg.setdefault("ntfy_server", "https://ntfy.sh")
    return cfg


def _safe_copy_text(copy_text: str | None) -> str | None:
    if not copy_text:
        return None
    if any(ch in copy_text for ch in (",", ";", "\n", "\r")):
        raise ValueError("copy_text must not contain ',', ';', or newlines")
    return copy_text


_CTX = threading.local()  # channels to skip for the part being sent (see flush_due)
TG_LIMIT = 4096  # Telegram refuses more; counted in UTF-16 units like Telegram does


class PermanentSendError(Exception):
    """A channel refused the message for good (4xx other than 429): retrying is useless."""


def _u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _clip(line: str, room: int) -> str:
    if _u16(line) <= room:
        return line
    while line and _u16(line) > room - 1:
        line = line[:-1]
    return line.rstrip() + "…"


def split_message(title: str, body: str, copy_text: str | None = None,
                  board_url: str | None = None, limit: int = TG_LIMIT) -> list[tuple[str, str]]:
    """[(title, body)] parts, each under `limit` UTF-16 units INCLUDING title, copy text
    and board link (+ slack for the sender's own framing). Breaks between lines; a line
    that alone is too long is cut with an ellipsis; a group heading is repeated at the
    top of a part that continues its list."""
    overhead = _u16(title) + _u16(copy_text or "") + _u16(board_url or "") + 400
    room = max(200, limit - overhead)
    if _u16(body) <= room:
        return [(title, body)]
    parts: list[list[str]] = [[]]
    size = 0
    heading = ""
    for raw in body.split("\n"):
        line = _clip(raw, room - 40)
        is_heading = line in GROUPS
        if is_heading:
            heading = line
        add = _u16(line) + 1
        if size + add > room and parts[-1]:
            parts.append([])
            size = 0
            if heading and not is_heading and line.strip():
                parts[-1].append(f"{heading} (cont.)")
                size = _u16(parts[-1][0]) + 1
        parts[-1].append(line)
        size += add
    n = len(parts)
    return [(f"{title} ({i}/{n})", "\n".join(p).strip("\n")) for i, p in enumerate(parts, 1)]


def notify(title: str, message: str, priority: str = "default",
           copy_text: str | None = None, *,
           task_id: str | None = None, reason: str | None = None,
           kind: str | None = None, key: str | None = None,
           renew: bool = False, data: dict | None = None) -> list[str]:
    """Route one notification by its level (see LEVELS). Returns the channels that
    fired (empty for `together`/`board`, which are queued/recorded, not sent).

    `now` goes out at once; low-priority messages, and anything inside the household
    quiet window, arrive silently (no sound/vibration) — still delivered."""
    level = level_of(kind)
    safe_copy = _safe_copy_text(copy_text)
    if level == "board":
        _log(title, priority, reason, [], False, task_id, kind, level)
        return []
    if level == "together":
        enqueue(kind or "other", title, message, key=key, task_id=task_id,
                copy_text=safe_copy, renew=renew, data=data)
        _log(title, priority, reason, [], False, task_id, kind, level)
        return []
    silent = priority == "low" or in_quiet_hours()
    sent: list[str] = []
    try:
        url = _config().get("board_url")
        for ptitle, pmsg in split_message(title, message, safe_copy, url):
            _send(ptitle, pmsg, "min" if priority == "low" else priority, silent, safe_copy,
                  out=sent)
    finally:
        _log(title, priority, reason, sent, silent, task_id, kind, level)
    return sent


def _log(title, priority, reason, sent, silent, task_id, kind, level) -> None:
    sent = list(dict.fromkeys(sent))  # a split message names each channel once
    try:  # a locked db defers the log row instead of dropping it
        store.write_or_defer(store.log_notify, title, priority, reason, sent, silent,
                             task_id=task_id, kind=kind, level=level)
    except Exception:  # noqa: BLE001 - logging must never break an alert
        pass


def _send(title: str, message: str, priority: str, silent: bool,
          copy_text: str | None, out: list[str] | None = None) -> list[str]:
    """Deliver to every configured channel; raises if a channel fails. No channel
    configured = silent no-op ([]). Tests replace this with a fake sender."""
    cfg = _config()
    url = cfg.get("board_url")
    use_ntfy = bool(cfg.get("ntfy_topic"))
    use_tg = bool(cfg.get("telegram_token") and cfg.get("telegram_chat"))
    sent: list[str] = out if out is not None else []  # filled as channels succeed
    skip = getattr(_CTX, "skip", None) or set()
    try:
        if use_ntfy and "ntfy" not in skip:
            _ntfy(cfg, title, message, url, "min" if silent else priority, copy_text=copy_text)
            sent.append("ntfy")
        if use_tg and "telegram" not in skip:
            _telegram(cfg, title, message, url, silent=silent, copy_text=copy_text)
            sent.append("telegram")
    except urllib.error.HTTPError as e:
        if 400 <= e.code < 500 and e.code != 429:
            raise PermanentSendError(f"HTTP {e.code}") from e
        raise
    return sent


def local_now() -> datetime:
    """Now in the household timezone (COXD_TZ, default America/New_York)."""
    return datetime.now(ZoneInfo(os.environ.get("COXD_TZ", "America/New_York")))


def in_quiet_hours(now: datetime | None = None) -> bool:
    """COXD_QUIET='HH:MM-HH:MM' (default 22:00-07:15), wrapping midnight."""
    now = now or local_now()
    spec = os.environ.get("COXD_QUIET", "22:00-07:15")
    try:
        a, b = (int(x[:2]) * 60 + int(x[3:5]) for x in spec.split("-"))
    except (ValueError, IndexError):
        return False
    m = now.hour * 60 + now.minute
    return (a <= m or m < b) if a > b else (a <= m < b)


def notify_async(title: str, message: str, priority: str = "default",
                 copy_text: str | None = None, *,
                 task_id: str | None = None, reason: str | None = None,
                 kind: str | None = None, key: str | None = None) -> None:
    """Fire-and-forget on a daemon thread (never blocks the event loop)."""
    def _run() -> None:
        try:
            notify(title, message, priority, copy_text=copy_text,
                   task_id=task_id, reason=reason, kind=kind, key=key)
        except Exception:  # a failed notification must never break a task
            pass
    threading.Thread(target=_run, daemon=True).start()


def _ntfy(cfg: dict, title: str, message: str, url: str | None, priority: str,
          copy_text: str | None = None) -> None:
    req = urllib.request.Request(
        f"{cfg['ntfy_server'].rstrip('/')}/{cfg['ntfy_topic']}", data=message.encode())
    req.add_header("Title", title)
    req.add_header("Priority", priority)
    if url:
        req.add_header("Click", url)
    safe_copy = _safe_copy_text(copy_text)
    if safe_copy:
        req.add_header("Actions", f"copy, Copy command, {safe_copy}")
    urllib.request.urlopen(req, timeout=10)  # noqa: S310


def _telegram(cfg: dict, title: str, message: str, url: str | None,
              silent: bool = False, copy_text: str | None = None) -> None:
    # Plain text: Markdown mode rejected messages containing task ids/states with
    # underscores (e.g. waiting_quota), and the failure was swallowed — a lost ping.
    parts = [title, message]
    if copy_text:
        parts.append(copy_text)
    if url:
        parts.append(url)
    text = "\n".join(parts)
    data = urllib.parse.urlencode(
        {"chat_id": cfg["telegram_chat"], "text": text,
         "disable_notification": "true" if silent else "false"}).encode()
    urllib.request.urlopen(  # noqa: S310
        f"https://api.telegram.org/bot{cfg['telegram_token']}/sendMessage",
        data=data, timeout=10)


# --- levels -----------------------------------------------------------------
# One table decides what every notification does. A notification means the owner
# has to do something; everything else is on the board.
#   now       sent at once (quiet hours still deliver it silently)
#   together  collected into one message at the COXD_DIGEST_TIMES slots
#   board     never sent, only recorded in the notify log
# A kind that is missing here is treated as `now`, so a new alert can never get
# lost; test_notify_levels fails until the new kind is added.
NOW, TOGETHER, BOARD = "now", "together", "board"
LEVELS: dict[str, str] = {
    "login-expired": NOW,        # Claude login expired on the host
    "needs-human-owner": NOW,    # stopped for a reason only the owner can fix
    "privacy-block": NOW,        # privacy scanner / denylist blocks work
    "deploy-failed": NOW,        # deploy failed, rolled back, held or not started
    "coxd-crash": NOW,           # coxd itself crashed
    "revert-detected": NOW,      # a merged PR was reverted; auto-merge switched off
    "ready-to-merge": TOGETHER,
    "open-decisions": TOGETHER,
    "agy-queue": TOGETHER,
    "needs-human": TOGETHER,     # other "needs you" tasks
    "needs-choice": TOGETHER,    # an agy review waiting for Send to agy / Let Claude fix
    "auto-merge-demoted": TOGETHER,
    "task-quiet": TOGETHER,
    "monthly-spend": TOGETHER,
    "denylist-review": TOGETHER,
    "ci-hold-long": TOGETHER,    # a CI hold that has lasted more than 2 hours
    "post-grade": TOGETHER,      # a landed PR graded below clean
    "ci-hold": BOARD,
    "ci-hold-release": BOARD,
    "usage-limit": BOARD,
    "deployed": BOARD,
    "auto-merge": BOARD,
}
G_READY, G_ANSWER = "Ready to merge", "Needs your answer"
G_MAC, G_OTHER = "Run on your Mac", "Other"
GROUPS = (G_READY, G_ANSWER, G_MAC, G_OTHER)  # also the priority order (first wins)
KIND_GROUP = {"ready-to-merge": G_READY, "open-decisions": G_ANSWER, "needs-choice": G_ANSWER,
              "agy-queue": G_MAC}
# A queued item is dropped at compose time when its task no longer matches: the
# task states in which each kind is still open (None = any non-terminal state).
_OPEN_STATES: dict[str, frozenset[str] | None] = {
    "ready-to-merge": frozenset({"pr_ready"}),
    "needs-human": frozenset({"needs_human", "needs_choice"}),
    "needs-choice": frozenset({"needs_choice"}),
    # decisions come from needs_human tasks, deploy-held landed tasks and parked quota tasks
    "open-decisions": frozenset({"needs_human", "landed", "waiting_quota"}),
}
# Kinds that report ABOUT a task that has already landed: the task state can never
# settle them, so they go out once in the next collected message and are then dropped
# (never repeated in the morning message). They get their own line per task.
_ABOUT_LANDED = frozenset({"post-grade", "auto-merge-demoted"})
_TERMINAL = frozenset({"landed", "failed"})
DEFAULT_DIGEST_TIMES = "08:00,13:00,18:00"
_DLOCK = threading.RLock()


def level_of(kind: str | None) -> str:
    """The level of a kind; unknown or missing = `now`."""
    return LEVELS.get(kind or "", NOW)


def digest_times(raw: str | None = None) -> list[tuple[int, int]]:
    """COXD_DIGEST_TIMES as sorted (hour, minute) pairs; any bad value = the default."""
    raw = os.environ.get("COXD_DIGEST_TIMES", "") if raw is None else raw
    for spec in (raw, DEFAULT_DIGEST_TIMES):
        try:
            out = set()
            for part in spec.split(","):
                hh, mm = part.strip().split(":")
                h, m = int(hh), int(mm)
                if not (0 <= h < 24 and 0 <= m < 60 and len(mm) == 2):
                    raise ValueError(part)
                out.add((h, m))
            if out:
                return sorted(out)
        except ValueError:
            continue
    return [(8, 0), (13, 0), (18, 0)]


def _tz() -> ZoneInfo:
    try:
        return ZoneInfo(os.environ.get("COXD_TZ", "America/New_York"))
    except Exception:  # noqa: BLE001 - bad zone name: fall back like local_now's default
        return ZoneInfo("America/New_York")


def latest_slot(now: datetime) -> tuple[str, bool] | None:
    """(slot id, is the first slot of its day) of the newest slot at or before `now`.
    Each slot is built as a local wall-clock datetime, so a DST change never skips or
    doubles one; the id is the local date+time, so it compares in order."""
    tz = _tz()
    now = now.astimezone(tz)
    times = digest_times()
    best = None
    for back in (0, 1, 2):
        d = (now - timedelta(days=back)).date()
        for h, m in times:
            at = datetime(d.year, d.month, d.day, h, m, tzinfo=tz)
            if at <= now and (best is None or at > best[0]):
                best = (at, f"{d.isoformat()}T{h:02d}:{m:02d}", (h, m) == times[0])
        if best:
            break
    return (best[1], best[2]) if best else None


def _queue_path():
    return registry.home() / "digest_queue.json"


def _load_queue() -> dict:
    try:
        raw = json.loads(_queue_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("items"), dict):
            raw.setdefault("last_slot", "")
            return raw
    except (OSError, ValueError):
        pass
    return {"items": {}, "last_slot": ""}


def _save_queue(q: dict) -> None:
    p = _queue_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(q), encoding="utf-8")
    os.replace(tmp, p)  # atomic: a crash leaves the old or the new file, never half


def enqueue(kind: str, title: str, message: str, *, key: str | None = None,
            task_id: str | None = None, group: str | None = None,
            copy_text: str | None = None, now: float | None = None,
            renew: bool = False, data: dict | None = None) -> None:
    """Add one thing to the next collected message. Reports of the same key (a task
    id, or kind+title) collapse into one line; the higher-priority group wins. An item
    already sent is not re-queued by a repeat report of the same kind (unless `renew`).
    When the line is replaced, the copy text and `data` come from the newest report."""
    group = group or KIND_GROUP.get(kind, G_OTHER)
    if key is None and task_id and kind in _ABOUT_LANDED:
        key = f"{kind}:{task_id}"  # not the task's own line (that one is settled by state)
    key = key or task_id or f"{kind}:{title}"
    line = message.strip() or title
    with _DLOCK:
        q = _load_queue()
        it = q["items"].get(key)
        if it is None:
            q["items"][key] = {"key": key, "group": group, "line": line, "kinds": [kind],
                               "task_id": task_id, "copy_text": copy_text, "data": data,
                               "first_ts": time.time() if now is None else now,
                               "sent_ts": None, "rev": 0}
        else:
            before = json.dumps(it, sort_keys=True)
            if renew:
                it["sent_ts"], it["line"] = None, line  # reported afresh (e.g. a new head)
                it["copy_text"], it["data"] = (copy_text if copy_text is not None
                                               else it.get("copy_text")), data
            if kind not in it["kinds"]:
                it["kinds"].append(kind)
                it["sent_ts"] = None  # a new kind of report about it is news
                if GROUPS.index(group) < GROUPS.index(it["group"]):
                    it["group"], it["line"] = group, line
            elif it["sent_ts"] is None and not renew:
                it["line"] = line  # same kind again, not yet sent: keep the freshest text
                it["copy_text"], it["data"] = (copy_text if copy_text is not None
                                               else it.get("copy_text")), data
            it["copy_text"] = it.get("copy_text") or copy_text
            if json.dumps(it, sort_keys=True) != before:
                it["rev"] = int(it.get("rev") or 0) + 1  # a send in flight must not close it
        _save_queue(q)


def open_item(key: str) -> dict | None:
    """The queued, not yet sent item with this key (None if there is none)."""
    with _DLOCK:
        it = _load_queue()["items"].get(key)
        return it if it and it["sent_ts"] is None else None


def dequeue(key: str) -> None:
    """Remove an item that has nothing left to say (settled before it was sent)."""
    with _DLOCK:
        q = _load_queue()
        if q["items"].pop(key, None) is not None:
            _save_queue(q)


def _deploy_held(tid: str) -> bool:
    try:
        import decisions
        return decisions._latest_deploy_held(store.events(tid)) is not None
    except Exception:  # noqa: BLE001 - can't tell: keep it rather than lose it
        return True


def _still_open(it: dict) -> bool:
    """False once what the item reported has been settled in the meantime."""
    kinds = it.get("kinds") or []
    if "ci-hold-long" in kinds:
        try:
            import ci_backpressure
            return ci_backpressure.hold_info(it["key"].split(":", 1)[-1]) is not None
        except Exception:  # noqa: BLE001
            return True
    tid = it.get("task_id")
    if not tid:
        return it.get("sent_ts") is None  # nothing to settle against: sent once, then done
    if all(k in _ABOUT_LANDED for k in kinds):
        return it.get("sent_ts") is None  # no state can settle it (even if archived)
    try:
        t = store.get_task(tid)
        if not t or store.is_archived(t):
            return False
    except Exception:  # noqa: BLE001 - can't tell: keep it rather than lose it
        return True
    for k in kinds:
        if k in _ABOUT_LANDED:
            if it.get("sent_ts") is None:
                return True  # about a landed task: sent once, then dropped
            continue
        allowed = _OPEN_STATES.get(k)
        if k == "open-decisions" and t["state"] == "landed" and not _deploy_held(tid):
            continue  # the held deploy went out meanwhile
        if (t["state"] in allowed) if allowed else (t["state"] not in _TERMINAL):
            return True
    return False


def pending(now: float | None = None) -> list[dict]:
    """What is waiting for the next collected message (still-open, never sent)."""
    with _DLOCK:
        return [it for it in _load_queue()["items"].values()
                if it["sent_ts"] is None and _still_open(it)]


_CODE_RE = re.compile(r"\[[a-z][a-z0-9_-]*\]\s*")


def _plain(text: str) -> str:
    """Strip internal codes from a line: `[review-findings] x` -> `x`; any bare
    triage reason code (gate-infra, review-findings, ...) -> plain words."""
    text = _CODE_RE.sub("", text)
    try:
        import triage
        codes = sorted((c for c in triage.TRIAGE if "-" in c), key=len, reverse=True)
    except Exception:  # noqa: BLE001
        codes = []
    for c in codes:
        text = text.replace(c, c.replace("-", " "))
    return text


def compose(items: list[dict], extra: str = "") -> tuple[str, str, str | None]:
    """(title, body, copy_text) for one collected message, grouped, each thing once."""
    by_group: dict[str, list[dict]] = {g: [] for g in GROUPS}
    for it in sorted(items, key=lambda i: (i["first_ts"], i["key"])):
        by_group.get(it["group"], by_group[G_OTHER]).append(it)
    parts = []
    for g in GROUPS:
        if by_group[g]:
            parts.append(g + "\n" + "\n".join(f"• {_plain(i['line'])}" for i in by_group[g]))
    if extra:
        parts.append(extra.strip())
    n = len(items)
    title = f"coxd · {n} thing{'s' if n != 1 else ''} for you"
    copy = next((i["copy_text"] for i in by_group[G_MAC] if i.get("copy_text")), None)
    return title, "\n\n".join(parts), copy


_SENDING = False  # a collected message is being sent right now (guarded by _DLOCK)


def flush_due(now: datetime | None = None, *, summary_fn=None) -> list[str]:
    """Send the collected message if a slot has come up since the last one. Returns
    the channels used ([] = nothing sent). Safe to call every pass: each slot is
    handled once, a failed send leaves the slot open so the next pass retries, and
    the queue is on disk so a restart in between loses nothing. New items go in
    every slot; items already sent but still open are repeated only in the first
    slot of the day (which also carries `summary_fn()`'s overnight summary).

    The lock is NOT held while sending: the items are taken under it, the message is
    sent, then the lock is taken again to mark only those items (as they were) as sent,
    so something added or replaced meanwhile stays open for the next message. A second
    flush that overlaps a send returns at once instead of sending the same message."""
    global _SENDING
    now = now or local_now()
    slot = latest_slot(now)
    if slot is None:
        return []
    slot_id, first_of_day = slot
    with _DLOCK:
        if _SENDING:
            return []
        q = _load_queue()
        if slot_id <= q["last_slot"]:
            return []
        live = {k: it for k, it in q["items"].items() if _still_open(it)}
        settled = {k: int(it.get("rev") or 0) for k, it in q["items"].items()
                   if k not in live}
        new = [i for i in live.values() if i["sent_ts"] is None]
        repeat = [i for i in live.values() if i["sent_ts"] is not None] if first_of_day else []
        items = new + repeat
        if not items:
            _commit_flush(slot_id, {}, settled, None)
            return []
        marks = {i["key"]: int(i.get("rev") or 0) for i in new}
        _SENDING = True
    try:
        extra = ""
        if first_of_day and summary_fn:
            try:
                extra = "Overnight\n" + summary_fn()
            except Exception:  # noqa: BLE001 - the summary is a bonus, never block the send
                extra = ""
        title, body, copy = compose(items, extra)
        silent = in_quiet_hours(now)
        safe = _safe_copy_text(copy) if copy else None
        parts = split_message(title, body, safe, _config().get("board_url"))
        sig = hashlib.sha1(json.dumps(parts).encode()).hexdigest()[:16]  # noqa: S324
        with _DLOCK:
            prog = _load_queue().get("progress") or {}
        done: set[str] = set(prog.get("done") or []) if (
            prog.get("slot") == slot_id and prog.get("sig") == sig) else set()
        sent: list[str] = []
        try:
            for i, (ptitle, pbody) in enumerate(parts):
                out: list[str] = []
                _CTX.skip = {c.split(":", 1)[1] for c in done if c.startswith(f"{i}:")}
                try:
                    ret = _send(ptitle, pbody, "default", silent, safe, out=out)
                    if not out and isinstance(ret, list):
                        out.extend(ret)  # a sender that only returns its channels
                finally:
                    _CTX.skip = None
                    done.update(f"{i}:{c}" for c in out)
                    sent.extend(out)
                    _save_progress(slot_id, sig, done)  # what already went out, even on failure
        except PermanentSendError:
            # refused for good: close this slot, keep every item open for the next one
            _log(title, "default", "digest-refused", [], silent, None, "digest", TOGETHER)
            _commit_flush(slot_id, {}, {}, None)
            return []
        except Exception:  # noqa: BLE001 - keep everything; the slot stays open, retried next pass
            _log(title, "default", "digest-failed", [], silent, None, "digest", TOGETHER)
            return []
        _commit_flush(slot_id, marks, settled, time.time())
        sent = list(dict.fromkeys(c.split(":", 1)[1] for c in sorted(done)))
        _log(title, "default", "digest", sent, silent, None, "digest", TOGETHER)
        return sent
    finally:
        with _DLOCK:
            _SENDING = False


def _save_progress(slot_id: str, sig: str, done: set[str]) -> None:
    with _DLOCK:
        q = _load_queue()
        q["progress"] = {"slot": slot_id, "sig": sig, "done": sorted(done)}
        _save_queue(q)


def _commit_flush(slot_id: str, marks: dict[str, int], settled: dict[str, int],
                  ts: float | None) -> None:
    """After a send: mark the items that were in the message (only if unchanged since),
    drop the ones settled at compose time (only if unchanged), and close the slot."""
    with _DLOCK:
        q = _load_queue()
        for k, rev in settled.items():
            it = q["items"].get(k)
            if it is not None and int(it.get("rev") or 0) == rev:
                del q["items"][k]
        for k, rev in marks.items():
            it = q["items"].get(k)
            if it is not None and it["sent_ts"] is None and int(it.get("rev") or 0) == rev:
                it["sent_ts"] = ts
        q["last_slot"] = slot_id
        q.pop("progress", None)
        _save_queue(q)
