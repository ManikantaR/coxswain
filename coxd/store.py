"""Single-owner task state + event log (SQLite) — DESIGN-V35.

The old system had THREE uncoordinated state owners (CLI, watcher, LLM-reading-
prose), so meta.json could say "working" after a task had gated, reviewed, and
failed. Here `coxd` is the ONLY writer: every phase transition and event goes
through this module into one SQLite db. The board is a stateless reader over it;
if the board (or coxd) restarts, the db is the truth and sessions resume.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import random
import re
import sqlite3
import threading
import time
from pathlib import Path

import registry


def db_path() -> Path:
    return registry.home() / "coxd.sqlite"


_SCHEMA_READY: set[tuple[str, int]] = set()  # (db path, inode) already set up in this process


# --- lock-contention handling -------------------------------------------------------
# Under heavy host load a write can hit "database is locked". Each connection waits up to
# BUSY_MS inside sqlite; writes additionally retry (bounded, with jitter) so a lock wait
# never crashes the process or fails a task. Module-level so tests can shrink them.
BUSY_MS = int(os.environ.get("COXD_DB_BUSY_MS", "30000"))
RETRY_TRIES = 5            # minimum attempts per write
RETRY_BUDGET_S = 60.0      # ...and keep retrying until at least this long has passed
RETRY_BASE_S = 0.25        # backoff: base * 2**n (+ jitter), capped at RETRY_MAX_S
RETRY_MAX_S = 2.0
HEALTH_KEEP_DAYS = 30


def _is_locked(e: BaseException) -> bool:
    if not isinstance(e, sqlite3.OperationalError):
        return False
    m = str(e).lower()
    return "locked" in m or "busy" in m


class LockGiveUp(sqlite3.OperationalError):
    """A store call was still refused with 'database is locked' after all its retries.
    Subclass of OperationalError, so existing handlers keep working; carries the store
    function name and how long it waited so a caller can park, retry or fail with a reason."""

    def __init__(self, msg: str, fn_name: str = "?", waited_s: float = 0.0):
        super().__init__(msg)
        self.fn_name = fn_name
        self.waited_s = waited_s


# Which store write is running, per thread, in this process. Only used to name the holder
# in a lock_wait / lock_giveup health row; a holder in another process is simply unknown.
_HOLDERS: dict[int, tuple[str, float]] = {}
_HOLDERS_LOCK = threading.Lock()
_TLS = threading.local()  # .fast: short single attempt (see flush_deferred)


@contextlib.contextmanager
def _writing(name: str):
    tid = threading.get_ident()
    with _HOLDERS_LOCK:
        prev = _HOLDERS.get(tid)
        _HOLDERS[tid] = (name, time.monotonic())
    try:
        yield
    finally:
        with _HOLDERS_LOCK:
            if prev is None:
                _HOLDERS.pop(tid, None)
            else:
                _HOLDERS[tid] = prev


def _holder() -> tuple[str, float] | None:
    """The longest-running write in another thread of this process, as (name, seconds)."""
    me, now = threading.get_ident(), time.monotonic()
    with _HOLDERS_LOCK:
        others = [(n, now - t0) for tid, (n, t0) in _HOLDERS.items() if tid != me]
    return max(others, key=lambda x: x[1]) if others else None


def _lock_detail(name: str, waited: float, e: BaseException) -> str:
    """Health detail for a wait/give-up: function names and seconds only — never task
    ids, SQL parameters or any task content."""
    h = _holder()
    held = f" holder={h[0]} held={h[1]:.1f}s" if h else ""
    return f"fn={name} waited={waited:.1f}s{held} err={str(e)[:100]}"


def _retry_locked(fn, name: str = "?"):
    """Run fn(); on a sqlite 'locked'/'busy' error count a lock wait, back off with jitter
    and retry — at least RETRY_TRIES attempts and at least RETRY_BUDGET_S seconds in total.
    Any other error is raised at once. Past both limits record a give-up and raise
    LockGiveUp (an OperationalError)."""
    start = time.monotonic()
    attempt = 0
    if getattr(_TLS, "fast", False):  # flush_deferred: one short try, no health spam
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if not _is_locked(e):
                raise
            raise LockGiveUp(str(e), name, time.monotonic() - start) from e
    while True:
        try:
            result = fn()
        except sqlite3.OperationalError as e:
            if not _is_locked(e):
                raise
            waited = time.monotonic() - start
            record_health("lock_wait", _lock_detail(name, waited, e))
            if attempt >= RETRY_TRIES - 1 and waited >= RETRY_BUDGET_S:
                record_health("lock_giveup", _lock_detail(name, waited, e))
                raise LockGiveUp(str(e), name, waited) from e
            delay = min(RETRY_MAX_S, RETRY_BASE_S * (2 ** min(attempt, 10)))
            time.sleep(delay * (0.5 + random.random() / 2))
            attempt += 1
            continue
        if attempt:
            _flush_health()  # the lock just cleared: land any counts that could not be written
        return result


def _retry_writes(fn):
    """Decorator: run a whole write function under _retry_locked. Each write function is
    a single transaction (or one transaction plus idempotent follow-ups kept outside), so a
    retry re-runs it from a fresh connection."""
    name = fn.__qualname__.split(".<locals>")[0]

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        def attempt():
            with _writing(name):
                return fn(*a, **kw)
        return _retry_locked(attempt, name)
    return wrapper


def _retry_reads(fn):
    """Decorator: like _retry_writes, for read functions. Reads have no side effects, so
    re-running one from a fresh connection after a 'database is locked' is always safe.
    Do not stack it on a function that calls another decorated one (budgets would multiply)."""
    name = fn.__qualname__.split(".<locals>")[0]

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        return _retry_locked(lambda: fn(*a, **kw), name)
    return wrapper


class _Conn(sqlite3.Connection):
    """`with _conn() as c:` commits (or rolls back) AND closes. The stock Connection only
    ends the transaction, so the handle lived until garbage collection — and an open handle
    kept alive by a traceback or a returned object can still hold the write lock."""

    def __exit__(self, *exc):
        try:
            return super().__exit__(*exc)
        finally:
            self.close()


def _conn(busy_ms: int | None = None) -> sqlite3.Connection:
    p = db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(p, timeout=30, factory=_Conn)
    if busy_ms is None:
        busy_ms = 250 if getattr(_TLS, "fast", False) else BUSY_MS
    c.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
    try:
        return _setup(c, p)
    except BaseException:
        c.close()
        raise


def _setup(c: sqlite3.Connection, p: Path) -> sqlite3.Connection:
    c.row_factory = sqlite3.Row
    try:  # schema/migrations run once per process per db file, not on every query
        st = p.stat()
        key = (str(p), st.st_ino) if st.st_size > 0 else None  # fresh/recreated file: set up
    except OSError:
        key = None
    if key is not None and key in _SCHEMA_READY:
        return c
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS tasks(
            id TEXT PRIMARY KEY, repo TEXT, repo_path TEXT, brief TEXT, state TEXT,
            reason TEXT, session_id TEXT, worktree TEXT, cost REAL DEFAULT 0,
            pr_url TEXT, created REAL, updated REAL, title TEXT);
        CREATE TABLE IF NOT EXISTS events(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, ts REAL,
            kind TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS rule_suggestions(
            id INTEGER PRIMARY KEY AUTOINCREMENT, repo TEXT, text TEXT,
            source TEXT, evidence TEXT, status TEXT DEFAULT 'pending',
            created REAL, decided REAL, session_id TEXT);
        CREATE TABLE IF NOT EXISTS repo_streaks(
            repo TEXT PRIMARY KEY, clean_streak INTEGER NOT NULL DEFAULT 0,
            best_streak INTEGER NOT NULL DEFAULT 0, updated REAL);
        CREATE TABLE IF NOT EXISTS cost_ledger(
            task_id TEXT, ts REAL, delta REAL);
        CREATE TABLE IF NOT EXISTS notify_log(
            ts REAL, task_id TEXT, title TEXT, priority TEXT,
            reason TEXT, channels TEXT, silent INTEGER,
            kind TEXT, level TEXT);
        CREATE TABLE IF NOT EXISTS health_events(
            ts REAL, kind TEXT, detail TEXT);
        CREATE INDEX IF NOT EXISTS health_ts ON health_events(ts);
        CREATE INDEX IF NOT EXISTS cost_ts ON cost_ledger(ts);
        CREATE INDEX IF NOT EXISTS ev_task ON events(task_id, seq);
        CREATE INDEX IF NOT EXISTS notify_ts ON notify_log(ts);
        """
    )
    # migrate older dbs: CREATE TABLE IF NOT EXISTS won't add columns to an
    # existing table, so add any that are missing (self-healing schema).
    have = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
    for col, ddl in (("repo_path", "TEXT"), ("pr_url", "TEXT"), ("cost", "REAL DEFAULT 0"),
                     ("summary", "TEXT"), ("gate_steps", "TEXT"),
                     ("review_verdict", "TEXT"), ("review_findings", "TEXT"),
                     ("test_output", "TEXT"), ("archived_at", "REAL"),
                     ("intent", "TEXT"), ("resume_at", "REAL"),
                     ("greenlight_tier", "TEXT"), ("greenlight_reasons", "TEXT"),
                     ("lane", "TEXT"), ("plan_md", "TEXT"), ("base_sha", "TEXT"),
                     ("size", "TEXT"), ("title", "TEXT"),
                     ("post_grade", "TEXT"), ("post_grade_reason", "TEXT"),
                     ("post_graded_at", "REAL"), ("run_only", "INTEGER DEFAULT 0")):
        if col not in have:
            try:
                c.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError as e:  # another process added it first
                if "duplicate column" not in str(e):
                    raise
    have_nl = {r[1] for r in c.execute("PRAGMA table_info(notify_log)")}
    for col in ("kind", "level"):  # idempotent: only adds what an older db lacks
        if col not in have_nl:
            try:
                c.execute(f"ALTER TABLE notify_log ADD COLUMN {col} TEXT")
            except sqlite3.OperationalError as e:  # another process added it first
                if "duplicate column" not in str(e):
                    raise
    have_sugg = {r[1] for r in c.execute("PRAGMA table_info(rule_suggestions)")}
    if "session_id" not in have_sugg:
        try:
            c.execute("ALTER TABLE rule_suggestions ADD COLUMN session_id TEXT")
        except sqlite3.OperationalError as e:  # another process added it first
            if "duplicate column" not in str(e):
                raise
    have_streaks = {r[1] for r in c.execute("PRAGMA table_info(repo_streaks)")}
    if "best_streak" not in have_streaks:
        try:
            c.execute("ALTER TABLE repo_streaks ADD COLUMN best_streak INTEGER NOT NULL DEFAULT 0")
        except sqlite3.OperationalError as e:  # another process added it first
            if "duplicate column" not in str(e):
                raise
    backfill_ledger(c)
    backfill_best_streaks(c)
    try:
        _SCHEMA_READY.add((str(p), p.stat().st_ino))
    except OSError:
        pass
    return c


# --- writes that must not be lost -----------------------------------------------------
# A caller that cannot stop its step for a refused write (a cleanup event, an error note,
# a notify log) hands it to write_or_defer: on a give-up the call is kept in memory and
# replayed by flush_deferred() (the supervisor calls it every tick), so it is delayed, never
# dropped silently. Only single-transaction store calls belong here (a replay re-runs the
# whole call). In memory only: a crash loses the queue, which the lock_deferred health row
# makes visible.
_DEFERRED: list[tuple[str, object, tuple, dict]] = []
_DEFERRED_LOCK = threading.Lock()
DEFERRED_MAX = 1000
_FLUSH_LOCK = threading.Lock()  # one replayer at a time, or a call could land twice


def deferred_count() -> int:
    with _DEFERRED_LOCK:
        return len(_DEFERRED)


def write_or_defer(fn, *a, **kw) -> bool:
    """Run store write `fn(*a, **kw)`. True if it landed now; False if the db was locked
    past every retry and the call was queued for flush_deferred()."""
    name = str(getattr(fn, "__qualname__", "?")).split(".<locals>")[0]
    if deferred_count():
        flush_deferred()  # keep earlier writes ahead of this one
    if not deferred_count():
        try:
            fn(*a, **kw)
            return True
        except LockGiveUp:
            pass
    with _DEFERRED_LOCK:
        _DEFERRED.append((name, fn, a, kw))
        dropped = None
        if len(_DEFERRED) > DEFERRED_MAX:
            dropped = _DEFERRED.pop(0)[0]
        n = len(_DEFERRED)
    record_health("lock_deferred", f"fn={name} queued={n}"
                  + (f" overflow_dropped={dropped}" if dropped else ""))
    return False


def flush_deferred() -> int:
    """Replay queued writes in order, one short attempt each; stop at the first one that
    is still locked. A call that fails for another reason can never succeed on replay, so
    it is dropped and recorded (not retried forever). Returns how many landed. Never raises."""
    if not _FLUSH_LOCK.acquire(blocking=False):
        return 0
    done = 0
    _TLS.fast = True
    try:
        while True:
            with _DEFERRED_LOCK:
                if not _DEFERRED:
                    return done
                entry = _DEFERRED[0]
                name, fn, a, kw = entry
            try:
                fn(*a, **kw)
            except LockGiveUp:
                return done
            except Exception as e:  # noqa: BLE001 - replay must never raise into the tick
                record_health("lock_deferred", f"fn={name} replay_failed={type(e).__name__}")
            with _DEFERRED_LOCK:
                if _DEFERRED and _DEFERRED[0] is entry:  # an overflow may have dropped it
                    _DEFERRED.pop(0)
            done += 1
    finally:
        _TLS.fast = False
        _FLUSH_LOCK.release()


# --- orchestrator health counters ---------------------------------------------------
_PENDING: list[tuple[float, str, str | None]] = []  # health rows not yet persisted
_PENDING_LOCK = threading.Lock()
_HEALTH_KINDS = ("lock_wait", "lock_giveup", "lock_deferred", "restart", "crash")


def _flush_health() -> None:
    """Best-effort write of queued health rows. Never raises, never retries, and uses a
    short busy timeout: it runs exactly when the db may be locked, so a failure just leaves
    the rows queued for the next attempt."""
    with _PENDING_LOCK:
        batch = list(_PENDING)
        del _PENDING[:]
    if not batch:
        return
    try:
        c = _conn(busy_ms=250)
        try:
            with c:
                c.executemany("INSERT INTO health_events(ts,kind,detail) VALUES(?,?,?)", batch)
                c.execute("DELETE FROM health_events WHERE ts<?",
                          (time.time() - HEALTH_KEEP_DAYS * 86400,))
        finally:
            c.close()
    except Exception:  # noqa: BLE001 - health bookkeeping must never fail a caller
        with _PENDING_LOCK:
            _PENDING[:0] = batch[-200:]  # keep order, bounded


def record_health(kind: str, detail: str | None = None, ts: float | None = None) -> None:
    """Record a health event (lock_wait / lock_giveup / restart / crash). Best-effort:
    swallows every error; rows that cannot be written now are queued and flushed later."""
    try:
        with _PENDING_LOCK:
            _PENDING.append((time.time() if ts is None else ts, kind, detail))
        _flush_health()
    except Exception:  # noqa: BLE001
        pass


def health_summary(now: float | None = None) -> dict:
    """Orchestrator health counters for the board / `/api/health`."""
    now = time.time() if now is None else now
    d1, d7 = now - 86400, now - 7 * 86400
    with _PENDING_LOCK:
        rows = list(_PENDING)
    out = {"restarts_24h": 0, "restarts_7d": 0, "last_restart_ts": None,
           "last_restart_reason": None, "lock_waits_24h": 0, "lock_giveups_24h": 0,
           "last_crash_ts": None, "last_crash_reason": None,
           "deferred_writes": deferred_count()}  # writes waiting for flush_deferred
    try:
        c = _conn()
        try:
            def n(kind: str, since: float) -> int:
                return c.execute("SELECT COUNT(*) FROM health_events WHERE kind=? AND ts>=? "
                                 "AND ts<=?", (kind, since, now)).fetchone()[0]
            out["restarts_24h"], out["restarts_7d"] = n("restart", d1), n("restart", d7)
            out["lock_waits_24h"] = n("lock_wait", d1)
            out["lock_giveups_24h"] = n("lock_giveup", d1)
            for kind, k in (("restart", "last_restart"), ("crash", "last_crash")):
                r = c.execute("SELECT ts, detail FROM health_events WHERE kind=? AND ts<=? "
                              "ORDER BY ts DESC LIMIT 1", (kind, now)).fetchone()
                if r:
                    out[k + "_ts"], out[k + "_reason"] = r["ts"], r["detail"]
        finally:
            c.close()
    except sqlite3.Error:
        pass
    for ts, kind, detail in rows:  # counts that are still queued (db was locked)
        if ts > now:
            continue
        if kind == "lock_wait" and ts >= d1:
            out["lock_waits_24h"] += 1
        elif kind == "lock_giveup" and ts >= d1:
            out["lock_giveups_24h"] += 1
        elif kind == "restart" and ts >= d7:
            out["restarts_7d"] += 1
            out["restarts_24h"] += 1 if ts >= d1 else 0
            if out["last_restart_ts"] is None or ts >= out["last_restart_ts"]:
                out["last_restart_ts"], out["last_restart_reason"] = ts, detail
        elif kind == "crash" and (out["last_crash_ts"] is None or ts >= out["last_crash_ts"]):
            out["last_crash_ts"], out["last_crash_reason"] = ts, detail
    return out


def _migrated(c: sqlite3.Connection, key: str) -> bool:
    """Read-only fast path: True if one-time migration `key` already ran. Lets every
    connection skip the BEGIN IMMEDIATE write lock once the marker exists, so concurrent
    readers (SSE ticks, /api/ci, workers) don't contend for it ("database is locked")."""
    try:
        return c.execute("SELECT 1 FROM meta WHERE key=?", (key,)).fetchone() is not None
    except sqlite3.OperationalError:  # meta table not created yet
        return False


_MARGIN = 60.0  # seconds: result events are emitted just before their add_cost row


def _ledger_plan(c: sqlite3.Connection) -> tuple[float | None, list[tuple[str, float, float]]]:
    """Read-only half of the ledger backfill: (earliest ledger ts, rows to insert). The
    duplicate check uses an in-memory per-task index of the ledger instead of one table
    scan per result event (cost_ledger has no task_id index), so it is linear, not O(N*M)."""
    first = c.execute("SELECT MIN(ts) FROM cost_ledger").fetchone()[0]
    q = "SELECT task_id, ts, data FROM events WHERE kind='result'"
    args: tuple = ()
    if first is not None:
        q += " AND ts < ?"
        args = (first - _MARGIN,)
    ledger: dict[str, list[tuple[float, float]]] = {}
    for t, ts, d in c.execute("SELECT task_id, ts, delta FROM cost_ledger"):
        ledger.setdefault(t, []).append((ts, d))
    rows: list[tuple[str, float, float]] = []
    for r in c.execute(q + " ORDER BY seq", args):
        try:
            cost = json.loads(r["data"] or "{}").get("cost")
        except (ValueError, AttributeError):
            continue
        if not isinstance(cost, (int, float)) or isinstance(cost, bool) or not cost:
            continue
        if not any(abs(ts - r["ts"]) <= _MARGIN and abs(d - cost) < 1e-9
                   for ts, d in ledger.get(r["task_id"], ())):
            rows.append((r["task_id"], r["ts"], float(cost)))
    return first, rows


def backfill_ledger(c: sqlite3.Connection) -> int:
    """One-time migration (marker 'ledger_backfill_v1'): cost_ledger was introduced after
    result events already existed, so month-to-date undercounted. Insert a ledger row
    (event ts, event cost) for each result event that predates the ledger: ts is more than
    _MARGIN before the earliest ledger row AND its task has no ledger row with the same
    delta within _MARGIN of the event. The scan runs WITHOUT the write lock (it used to run
    inside BEGIN IMMEDIATE and held every other writer off for minutes on a big db); the lock
    is taken only for the inserts, with the marker re-checked inside it so concurrent
    first-openers produce exactly one backfill. If a ledger row appeared meanwhile (the
    earliest ts moved) the plan is recomputed under the lock, which keeps it exact."""
    if _migrated(c, "ledger_backfill_v1"):
        return 0
    c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY)")
    c.commit()
    first, rows = _ledger_plan(c)
    c.execute("BEGIN IMMEDIATE")
    try:
        if c.execute("SELECT 1 FROM meta WHERE key='ledger_backfill_v1'").fetchone():
            c.rollback()
            return 0
        if c.execute("SELECT MIN(ts) FROM cost_ledger").fetchone()[0] != first:
            first, rows = _ledger_plan(c)
        c.executemany("INSERT INTO cost_ledger(task_id,ts,delta) VALUES(?,?,?)", rows)
        c.execute("INSERT INTO meta(key) VALUES('ledger_backfill_v1')")
        c.commit()
        return len(rows)
    except BaseException:
        c.rollback()
        raise


def backfill_best_streaks(c: sqlite3.Connection) -> int:
    """One-time migration (marker 'best_streak_backfill_v1'): populate repo_streaks.best_streak
    from historical `streak` events and existing clean_streak values."""
    if _migrated(c, "best_streak_backfill_v1"):
        return 0
    c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY)")
    c.commit()
    best_by_repo: dict[str, int] = {}
    # the scan of every streak event is read-only: do it before taking the write lock. A
    # streak event that lands meanwhile can only be <= the repo's clean_streak, which the
    # UPDATE below (inside the lock) folds in, so nothing is missed.
    for r in c.execute(
        "SELECT t.repo, e.data FROM events e JOIN tasks t ON t.id=e.task_id "
        "WHERE e.kind='streak' ORDER BY e.seq"
    ):
        repo = r["repo"]
        if not repo:
            continue
        try:
            val = json.loads(r["data"] or "{}").get("streak")
        except (ValueError, AttributeError):
            continue
        if (isinstance(val, int) and not isinstance(val, bool)
                and val > best_by_repo.get(repo, 0)):
            best_by_repo[repo] = val
    c.execute("BEGIN IMMEDIATE")
    try:
        if c.execute("SELECT 1 FROM meta WHERE key='best_streak_backfill_v1'").fetchone():
            c.rollback()
            return 0
        updated = 0
        now = time.time()
        for repo, best in best_by_repo.items():
            c.execute(
                "INSERT INTO repo_streaks(repo,clean_streak,best_streak,updated) VALUES(?,0,?,?) "
                "ON CONFLICT(repo) DO UPDATE SET "
                "best_streak=MAX(best_streak, clean_streak, excluded.best_streak)",
                (repo, best, now),
            )
            updated += 1
        cur = c.execute(
            "UPDATE repo_streaks SET best_streak=clean_streak WHERE best_streak < clean_streak"
        )
        updated += cur.rowcount or 0
        c.execute("INSERT INTO meta(key) VALUES('best_streak_backfill_v1')")
        c.commit()
        return updated
    except BaseException:
        c.rollback()
        raise


@_retry_reads
def has_meta(key: str) -> bool:
    """Return True if a migration/marker key exists in the `meta` table."""
    with _conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY)")
        return bool(c.execute("SELECT 1 FROM meta WHERE key=?", (key,)).fetchone())


@_retry_writes
def set_meta(key: str) -> None:
    """Record a migration/marker key in the `meta` table (idempotent)."""
    with _conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY)")
        c.execute("INSERT OR IGNORE INTO meta(key) VALUES(?)", (key,))


_ISSUE_URL_RE = re.compile(
    r"^GitHub issue: https://github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)\s*$",
    re.MULTILINE,
)


def size_of_labels(labels) -> str | None:
    """Return 'small', 'medium', or None from issue labels.

    Recognizes `size:S`/`size:small` -> 'small' and `size:M`/`size:medium` -> 'medium'.
    Ignores all other labels; returns None when both or neither are present.
    """
    names: set[str] = set()
    for lb in labels or ():
        if isinstance(lb, dict):
            n = lb.get("name")
            if isinstance(n, str):
                names.add(n)
        elif isinstance(lb, str):
            names.add(lb)
    has_small = bool(names & {"size:S", "size:small"})
    has_medium = bool(names & {"size:M", "size:medium"})
    if has_small and has_medium:
        return None
    if has_small:
        return "small"
    if has_medium:
        return "medium"
    return None


@_retry_writes
def _fill_size(task_id: str, size: str) -> int:
    with _conn() as c:
        return c.execute("UPDATE tasks SET size=? WHERE id=? AND size IS NULL",
                         (size, task_id)).rowcount


def backfill_task_sizes(fetch_labels, size_of=None) -> int:
    """Backfill NULL `tasks.size` via `fetch_labels(slug, number)`.

    Only updates rows where `size IS NULL` and does not touch `updated`. Returns count filled.
    """
    resolve = size_of or size_of_labels
    with _conn() as c:
        rows = c.execute(
            "SELECT id, brief FROM tasks WHERE size IS NULL AND brief IS NOT NULL"
        ).fetchall()
    filled = 0
    for r in rows:
        m = _ISSUE_URL_RE.search(r["brief"] or "")
        if not m:
            continue
        slug, num = m.group(1), int(m.group(2))
        try:
            labels = fetch_labels(slug, num)
            if labels is None:
                continue
            sz = resolve(labels)
            if sz is None:
                continue
            filled += _fill_size(r["id"], sz)
        except Exception:  # noqa: BLE001 - one failing lookup must not abort backfill
            continue
    return filled


def create_task(task_id: str, repo: str, brief: str, worktree: str,
                repo_path: str = "", intent: str = "", lane: str | None = None,
                size: str | None = None, title: str | None = None) -> None:
    """`brief` is the full implementer prompt (rules block + intent); `intent` is
    the captain's raw one-liner, kept separate so ship.py titles the PR from the
    real intent, not the prepended rules heading."""
    now = time.time()

    @_retry_writes
    def _insert() -> None:
        with _conn() as c:
            c.execute(
                "INSERT OR REPLACE INTO tasks"
                "(id,repo,repo_path,brief,intent,state,worktree,created,updated,lane,size,title) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (task_id, repo, repo_path, brief, intent or brief, "queued", worktree, now, now,
                 lane, size, title),
            )
            _insert_event(c, task_id, "created", {"repo": repo})

    _insert()
    _refresh_status(task_id, "created")


# "Run only this one" (factory off): states in which the mark stays on. Any other state
# (needs a person, ready, finished, held, ...) clears it in the same UPDATE as the move.
RUN_ONLY_KEEP = frozenset({"queued", "waiting_quota", "planning", "provisioning", "working",
                           "gating", "fixing", "reviewing", "shipping", "ci-watching"})
RUN_ONLY_SETTABLE = ("queued", "on_hold")


def _insert_event(c: sqlite3.Connection, task_id: str, kind: str, data: dict | None) -> None:
    c.execute("INSERT INTO events(task_id,ts,kind,data) VALUES(?,?,?,?)",
              (task_id, time.time(), kind, json.dumps(data or {})))


def _refresh_status(task_id: str, kind: str) -> None:
    if kind in _STATUS_KINDS:
        import status  # lazy: status imports store
        status.refresh_for_task(task_id)


def set_state(task_id: str, state: str, reason: str | None = None) -> None:
    """Move the task and record the `state` event in ONE transaction: one lock
    acquisition instead of two, and a lock give-up can no longer leave a state change
    without the event that later steps read."""
    @_retry_writes
    def _update() -> None:
        with _conn() as c:
            c.execute("UPDATE tasks SET state=?, reason=?, updated=?, "
                      "run_only=CASE WHEN ? THEN run_only ELSE 0 END WHERE id=?",
                      (state, reason, time.time(), state in RUN_ONLY_KEEP, task_id))
            _insert_event(c, task_id, "state", {"state": state, "reason": reason})

    _update()
    _refresh_status(task_id, "state")


def cas_state(task_id: str, expect: str, state: str, reason: str | None = None,
              expect_reason: str | None = ...) -> bool:
    """Compare-and-set: change state only if it is still `expect` (and, when given,
    the reason is still `expect_reason`). Returns whether it applied."""
    sql = ("UPDATE tasks SET state=?, reason=?, updated=?, "
           "run_only=CASE WHEN ? THEN run_only ELSE 0 END WHERE id=? AND state=?")
    args = [state, reason, time.time(), state in RUN_ONLY_KEEP, task_id, expect]
    if expect_reason is not ...:
        sql += " AND reason IS ?"
        args.append(expect_reason)
    @_retry_writes
    def _update() -> bool:
        with _conn() as c:
            if c.execute(sql, args).rowcount != 1:
                return False
            _insert_event(c, task_id, "state", {"state": state, "reason": reason})
            return True

    ok = _update()
    if ok:
        _refresh_status(task_id, "state")
    return ok


@_retry_writes
def set_plan(task_id: str, plan_md: str, base_sha: str | None) -> None:
    """agy-handoff lane: the Claude plan (markdown) and the base SHA the agy branch
    was cut from."""
    with _conn() as c:
        c.execute("UPDATE tasks SET plan_md=?, base_sha=?, updated=? WHERE id=?",
                  (plan_md, base_sha, time.time(), task_id))


@_retry_writes
def set_pr_url(task_id: str, url: str) -> None:
    with _conn() as c:
        c.execute("UPDATE tasks SET pr_url=?, updated=? WHERE id=?",
                  (url, time.time(), task_id))


@_retry_writes
def set_greenlight_tier(task_id: str, tier: str | None,
                        reasons: list[str] | None = None) -> None:
    """Store the tier and its reasons (JSON) so landed.is_clean_merge can tell a
    size-only AMBER apart from one with medium findings."""
    with _conn() as c:
        c.execute("UPDATE tasks SET greenlight_tier=?, greenlight_reasons=?, updated=? WHERE id=?",
                  (tier, json.dumps(reasons or []), time.time(), task_id))


@_retry_reads
def get_clean_streak(repo: str) -> int:
    with _conn() as c:
        r = c.execute("SELECT clean_streak FROM repo_streaks WHERE repo=?", (repo,)).fetchone()
    return int(r[0]) if r else 0


@_retry_reads
def best_streaks() -> dict[str, int]:
    """Per-repo best clean-merge streak."""
    with _conn() as c:
        rows = c.execute("SELECT repo, best_streak FROM repo_streaks").fetchall()
    return {r["repo"]: int(r["best_streak"]) for r in rows}


@_retry_reads
def streaks() -> dict[str, tuple[int, int]]:
    """Per-repo (current, best) clean-merge streaks."""
    with _conn() as c:
        rows = c.execute("SELECT repo, clean_streak, best_streak FROM repo_streaks").fetchall()
    return {r["repo"]: (int(r["clean_streak"]), int(r["best_streak"])) for r in rows}


def propose_auto_merge(repo: str) -> bool:
    """If the repo's clean streak reached the threshold, move manual → proposed.
    True only on that transition (one notification, never repeated)."""
    if get_clean_streak(repo) < registry.AUTO_MERGE_STREAK:
        return False
    return registry.propose_auto_merge(repo)


def approve_auto_merge(repo: str) -> bool:
    """proposed → auto, only while the streak still justifies the proposal."""
    if get_clean_streak(repo) < registry.AUTO_MERGE_STREAK:
        registry.withdraw_proposal(repo)
        return False
    return registry.approve_auto_merge(repo)


@_retry_writes
def set_post_grade(task_id: str, grade: str, reason: str, ts: float | None = None,
                   reset_repo: str | None = None) -> bool:
    """Record the 7-day post-landing grade (reverted / follow-up-fix / clean) on the task
    plus a `post-landing-grade` event, in one transaction. Idempotent: returns False and
    changes nothing if the task is already graded (or does not exist). With `reset_repo`
    the repo's clean streak is zeroed in the same transaction (best_streak is kept)."""
    ts = time.time() if ts is None else ts
    with _conn() as c:
        cur = c.execute(
            "UPDATE tasks SET post_grade=?, post_grade_reason=?, post_graded_at=? "
            "WHERE id=? AND post_grade IS NULL", (grade, reason, ts, task_id))
        if cur.rowcount != 1:
            return False
        c.execute("INSERT INTO events(task_id,ts,kind,data) VALUES(?,?,?,?)",
                  (task_id, ts, "post-landing-grade",
                   json.dumps({"grade": grade, "reason": reason,
                               "streak_reset": reset_repo is not None})))
        if reset_repo is not None:
            c.execute(
                "INSERT INTO repo_streaks(repo,clean_streak,best_streak,updated) "
                "VALUES(?,0,0,?) ON CONFLICT(repo) DO UPDATE SET clean_streak=0, "
                "updated=excluded.updated", (reset_repo, ts))
    return True


@_retry_writes
def reset_streak(repo: str) -> None:
    """Zero the repo's current clean streak; best_streak is history and is kept."""
    with _conn() as c:
        c.execute(
            "INSERT INTO repo_streaks(repo,clean_streak,best_streak,updated) VALUES(?,0,0,?) "
            "ON CONFLICT(repo) DO UPDATE SET clean_streak=0, updated=excluded.updated",
            (repo, time.time()))


def record_merge(repo: str, clean: bool, task_id: str | None = None,
                 foreign_commits: bool | None = None) -> int:
    """A clean merge bumps the repo's streak; any non-clean merge resets it to 0.
    With task_id it is idempotent: the dedupe check, the counter update and the
    'streak' event share one transaction, so a re-run (or a crash after the update)
    never double-counts. Returns the current streak."""
    @_retry_writes
    def _db() -> tuple[int, bool]:
        return _record_merge_tx(repo, clean, task_id, foreign_commits)

    n, deduped = _db()
    if deduped:
        return n
    if task_id is not None:
        import status
        status.refresh_for_task(task_id)
    return n


def _record_merge_tx(repo: str, clean: bool, task_id: str | None,
                     foreign_commits: bool | None) -> tuple[int, bool]:
    """One record_merge transaction → (streak, deduped)."""
    with _conn() as c:
        if task_id is not None and c.execute(
                "SELECT 1 FROM events WHERE task_id=? AND kind='streak'",
                (task_id,)).fetchone():
            r = c.execute("SELECT clean_streak FROM repo_streaks WHERE repo=?",
                          (repo,)).fetchone()
            return (int(r[0]) if r else 0), True
        flag = 1 if clean else 0
        c.execute(
            "INSERT INTO repo_streaks(repo,clean_streak,best_streak,updated) VALUES(?,?,?,?) "
            "ON CONFLICT(repo) DO UPDATE SET "
            "best_streak=CASE WHEN ?=1 THEN MAX(best_streak, clean_streak+1) ELSE best_streak END, "
            "clean_streak=CASE WHEN ?=1 THEN clean_streak+1 ELSE 0 END, "
            "updated=excluded.updated",
            (repo, flag, flag, time.time(), flag, flag))
        n = int(c.execute("SELECT clean_streak FROM repo_streaks WHERE repo=?",
                          (repo,)).fetchone()[0])
        if task_id is not None:
            c.execute("INSERT INTO events(task_id,ts,kind,data) VALUES(?,?,?,?)",
                      (task_id, time.time(), "streak",
                       json.dumps({"clean": clean, "streak": n,
                                   **({"foreign_commits": foreign_commits}
                                      if foreign_commits is not None else {})})))
    return n, False


@_retry_writes
def set_resume_at(task_id: str, ts: float | None) -> None:
    """When a task parked at `waiting_quota` may continue (epoch seconds)."""
    with _conn() as c:
        c.execute("UPDATE tasks SET resume_at=?, updated=? WHERE id=?",
                  (ts, time.time(), task_id))


@_retry_reads
def waiting_quota_tasks() -> list[dict]:
    with _conn() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM tasks WHERE state='waiting_quota' ORDER BY created")]


@_retry_writes
def set_session(task_id: str, session_id: str | None) -> None:
    with _conn() as c:
        c.execute("UPDATE tasks SET session_id=?, updated=? WHERE id=?",
                  (session_id, time.time(), task_id))


@_retry_writes
def add_cost(task_id: str, delta: float | None) -> None:
    if not delta:
        return
    with _conn() as c:
        now = time.time()
        c.execute("UPDATE tasks SET cost=cost+?, updated=? WHERE id=?",
                  (delta, now, task_id))
        c.execute("INSERT INTO cost_ledger(task_id,ts,delta) VALUES(?,?,?)",
                  (task_id, now, delta))


@_retry_writes
def set_summary(task_id: str, summary: str | None) -> None:
    """The worker's own final wrap-up text — feeds the PR body (see ship.py)."""
    if not summary:
        return
    with _conn() as c:
        c.execute("UPDATE tasks SET summary=?, updated=? WHERE id=?",
                  (summary, time.time(), task_id))


@_retry_writes
def set_gate_steps(task_id: str, steps: dict | None, test_output: str | None = None) -> None:
    with _conn() as c:
        c.execute("UPDATE tasks SET gate_steps=?, test_output=?, updated=? WHERE id=?",
                  (json.dumps(steps or {}), test_output, time.time(), task_id))


@_retry_writes
def set_review(task_id: str, verdict: str | None, findings: list[dict] | None) -> None:
    with _conn() as c:
        c.execute("UPDATE tasks SET review_verdict=?, review_findings=?, updated=? WHERE id=?",
                  (verdict, json.dumps(findings or []), time.time(), task_id))


def findings_of(task: dict) -> list[dict]:
    """The stored review findings of a task row (empty list when none / malformed)."""
    try:
        v = json.loads(task.get("review_findings") or "[]")
    except (TypeError, ValueError):
        return []
    return [f for f in v if isinstance(f, dict)] if isinstance(v, list) else []


def archive_task(task_id: str, only_state: str | None = None) -> bool:
    """Manually archive a task now, regardless of age — the board's per-tile Archive
    button. Distinct from the age-based auto-archive in board.py's `_is_archived`,
    which this timestamp also satisfies once set (both checks share the same field).
    With `only_state`, archives only if the task is still in that state and not yet
    archived (atomic); returns whether it applied."""
    sql = "UPDATE tasks SET archived_at=?, updated=?, run_only=0 WHERE id=?"
    args: list = [time.time(), time.time(), task_id]
    if only_state is not None:
        sql += " AND state=? AND archived_at IS NULL"
        args.append(only_state)
    @_retry_writes
    def _update() -> bool:
        with _conn() as c:
            return c.execute(sql, args).rowcount == 1

    ok = _update()
    if ok:
        import status  # lazy: status imports store
        status.refresh_for_task(task_id)
    return ok


def unarchive_task(task_id: str) -> None:
    @_retry_writes
    def _update() -> None:
        with _conn() as c:
            c.execute("UPDATE tasks SET archived_at=NULL, updated=? WHERE id=?",
                      (time.time(), task_id))

    _update()
    append_event(task_id, "unarchived", {})  # lets auto-archive restart its clock
    import status  # lazy: status imports store
    status.refresh_for_task(task_id)


_STATUS_KINDS = {"created", "state", "deployed", "streak"}


def append_event(task_id: str, kind: str, data: dict | None = None) -> None:
    @_retry_writes
    def _insert() -> None:
        with _conn() as c:
            _insert_event(c, task_id, kind, data)

    _insert()
    _refresh_status(task_id, kind)


def log_notify(title: str, priority: str, reason: str | None, channels: list[str],
               silent: bool, task_id: str | None = None,
               kind: str | None = None, level: str | None = None) -> None:
    """Record every notification event with its level (also `board` and queued
    `together` ones, which have no channels) — metadata only — never message body or copy_text).
    When task_id is set, also appends a `notify-sent` event on that task."""
    ch = list(channels)
    is_silent = bool(silent)
    @_retry_writes
    def _insert() -> None:
        with _conn() as c:
            c.execute(
                "INSERT INTO notify_log(ts,task_id,title,priority,reason,channels,silent,"
                "kind,level) VALUES(?,?,?,?,?,?,?,?,?)",
                (time.time(), task_id, title, priority, reason, json.dumps(ch),
                 1 if is_silent else 0, kind, level),
            )
            if task_id and ch:  # a real send only (not a queued/board record); same txn
                _insert_event(c, task_id, "notify-sent", {
                    "title": title, "priority": priority, "reason": reason,
                    "channels": ch, "silent": is_silent})

    _insert()


@_retry_reads
def notify_counts(days: float = 7, now: float | None = None) -> list[dict]:
    """Counts of notifications really sent (at least one channel fired), by title,
    over the last `days` days. Queued and `board` events are logged but not counted."""
    cutoff = (time.time() if now is None else now) - days * 86400
    with _conn() as c:
        rows = c.execute(
            "SELECT title, COUNT(*) n FROM notify_log WHERE ts >= ? AND channels != '[]' "
            "GROUP BY title ORDER BY n DESC, title",
            (cutoff,),
        ).fetchall()
    return [{"title": r["title"], "n": int(r["n"])} for r in rows]


@_retry_reads
def notify_level_counts(days: float = 7, now: float | None = None) -> dict[str, int]:
    """Every logged notification event by level (now/together/board), sent or not —
    for measuring alert volume."""
    cutoff = (time.time() if now is None else now) - days * 86400
    with _conn() as c:
        rows = c.execute(
            "SELECT COALESCE(level,'now') lv, COUNT(*) n FROM notify_log WHERE ts >= ? "
            "GROUP BY lv", (cutoff,)).fetchall()
    return {r["lv"]: int(r["n"]) for r in rows}


@_retry_reads
def get_task(task_id: str) -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return dict(r) if r else None


@_retry_reads
def list_tasks() -> list[dict]:
    with _conn() as c:
        return [dict(r) for r in c.execute("SELECT * FROM tasks ORDER BY created DESC")]


def repo_priority() -> list[str]:
    """Repo names from COXD_REPO_PRIORITY (comma-separated, highest priority first).
    Read on every call; blanks are ignored and duplicates keep their first position."""
    seen: dict[str, None] = {}
    for p in os.environ.get("COXD_REPO_PRIORITY", "").split(","):
        if p.strip():
            seen.setdefault(p.strip(), None)
    return list(seen)


@_retry_writes
def set_run_only(task_id: str) -> bool:
    """Mark one queued/on_hold, unarchived task as allowed to run while the factory is
    off. One conditional UPDATE; False if the task is not in such a state."""
    with _conn() as c:
        return c.execute(
            "UPDATE tasks SET run_only=1 WHERE id=? AND archived_at IS NULL "
            "AND state IN ('queued','on_hold')", (task_id,)).rowcount == 1


@_retry_writes
def clear_run_only(task_id: str) -> None:
    with _conn() as c:
        c.execute("UPDATE tasks SET run_only=0 WHERE id=? AND run_only<>0", (task_id,))


@_retry_reads
def run_only_count() -> int:
    """Marked tasks that are still live (not archived, in a state that keeps the mark,
    or held/queued waiting to be started)."""
    keep = sorted(RUN_ONLY_KEEP)
    with _conn() as c:
        r = c.execute("SELECT COUNT(*) FROM tasks WHERE run_only=1 AND archived_at IS NULL "
                      f"AND state IN ({','.join('?' * len(keep))})", keep).fetchone()
    return int(r[0] or 0)


@_retry_reads
def queued_tasks(run_only_only: bool = False) -> list[dict]:
    """Return unarchived queued tasks ordered by COXD_REPO_PRIORITY, then age.

    Unlisted repos follow listed ones in created order; empty/unset keeps created
    order. The scheduler's `supervisor.fair_order` honours the same priority.
    With `run_only_only`, only tasks marked "run only this one" (factory-off mode).
    """
    sql = ("SELECT * FROM tasks WHERE state='queued' AND archived_at IS NULL"
           + (" AND run_only=1" if run_only_only else "") + " ORDER BY created")
    with _conn() as c:
        rows = [dict(r) for r in c.execute(sql)]
    rank = {name: i for i, name in enumerate(repo_priority())}
    if not rank:
        return rows
    return sorted(rows, key=lambda t: (rank.get(t["repo"], len(rank)), t["created"]))


def issue_ref(brief: str | None) -> tuple[str, int] | None:
    """(owner/repo, issue number) from the `GitHub issue: <url>` line, if any."""
    m = _ISSUE_URL_RE.search(brief or "")
    return (m.group(1), int(m.group(2))) if m else None


@_retry_reads
def newer_live_task(task: dict) -> dict | None:
    """The newest task for the same repo + issue that was created after `task`, is not
    archived and has not failed (so it is active or landed). None if there is none."""
    ref = issue_ref(task.get("brief"))
    if ref is None or not task.get("repo"):
        return None
    best = None
    with _conn() as c:
        rows = c.execute(
            "SELECT * FROM tasks WHERE repo=? AND id<>? AND archived_at IS NULL "
            "AND state<>'failed' AND brief LIKE ?",
            (task["repo"], task["id"], f"%/issues/{ref[1]}%")).fetchall()
    for r in rows:
        r = dict(r)
        if issue_ref(r.get("brief")) != ref:
            continue
        key = (r.get("created") or 0, r["id"])
        if key <= (task.get("created") or 0, task["id"]):
            continue
        if best is None or key > (best.get("created") or 0, best["id"]):
            best = r
    return best


def supersede_task(task_id: str, reason: str, by: str | None = None) -> bool:
    """Take a queued/waiting_agy task out of play because its work is done or covered
    by a newer task: state failed/`superseded`, an event naming why, then archived."""
    ok = (cas_state(task_id, "queued", "failed", "superseded")
          or cas_state(task_id, "waiting_agy", "failed", "superseded"))
    if not ok:
        return False
    append_event(task_id, "superseded", {"reason": reason, "by": by})
    archive_task(task_id)
    return True


def dequeue_task(task_id: str, reason: str) -> bool:
    """Remove a queued or waiting_agy task from play: state failed/`reason`,
    archived. Returns False if it is no longer queued or waiting_agy."""
    ok = (cas_state(task_id, "queued", "failed", reason)
          or cas_state(task_id, "waiting_agy", "failed", reason))
    if not ok:
        return False
    archive_task(task_id)
    return True


HOLDABLE_PARKED = ("queued", "waiting_quota", "needs_human")


def hold_task(task_id: str, from_states,
              extra: dict | None = None) -> tuple[str, str | None] | None:
    """Put a task `on_hold` if (and only if) it is still in one of `from_states`.

    One transaction: the state flip and the `held` event (which remembers the old state,
    reason and usage-limit reset time, so `continue` can undo the hold) commit together.
    Returns (previous_state, previous_reason), or None if the task moved on, was never
    there, or lost the race to a concurrent claim (the supervisor's queued->working CAS and
    this are both single conditional UPDATEs: exactly one of them wins)."""
    states = tuple(from_states)

    @_retry_writes
    def _hold() -> tuple[str, str | None] | None:
        with _conn() as c:
            r = c.execute("SELECT state, reason, resume_at, session_id FROM tasks WHERE id=?",
                          (task_id,)).fetchone()
            if r is None or r["state"] not in states:
                return None
            now = time.time()
            if c.execute("UPDATE tasks SET state='on_hold', reason=?, resume_at=NULL, updated=?, "
                         "run_only=0 "
                         "WHERE id=? AND state=? AND reason IS ?",
                         (f"held-{r['state']}", now, task_id, r["state"], r["reason"])
                         ).rowcount != 1:
                return None
            data = {"from_state": r["state"], "from_reason": r["reason"],
                    "resume_at": r["resume_at"], "had_session": bool(r["session_id"]),
                    **(extra or {})}
            c.execute("INSERT INTO events(task_id,ts,kind,data) VALUES(?,?,?,?)",
                      (task_id, now, "held", json.dumps(data)))
            c.execute("INSERT INTO events(task_id,ts,kind,data) VALUES(?,?,?,?)",
                      (task_id, now, "state", json.dumps({"state": "on_hold",
                                                          "reason": f"held-{r['state']}"})))
            return r["state"], r["reason"]

    out = _hold()
    if out:
        import status  # lazy: status imports store
        status.refresh_for_task(task_id)
    return out


def held_info(task_id: str) -> dict:
    """What the latest `held` event remembered: from_state, from_reason, resume_at,
    had_session. {} if there is none."""
    for e in reversed(events(task_id)):
        if e["kind"] == "held":
            return e["data"]
    return {}


def continue_task(task_id: str, state: str, reason: str | None) -> bool:
    """Take a task off hold: CAS on_hold -> `state`/`reason`. False if it is no longer held."""
    return cas_state(task_id, "on_hold", state, reason)


@_retry_reads
def cost_today(repo: str, now: float | None = None) -> float:
    """USD spent today (local midnight onward) on a repo's tasks, summed from the
    timestamped per-spend ledger — unrelated task updates (merge, archive) don't count."""
    import datetime as _dt
    n = _dt.datetime.fromtimestamp(now if now is not None else time.time())
    midnight = n.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    with _conn() as c:
        r = c.execute("SELECT COALESCE(SUM(l.delta),0) FROM cost_ledger l "
                      "JOIN tasks t ON t.id=l.task_id WHERE t.repo=? AND l.ts>=?",
                      (repo, midnight)).fetchone()
    return float(r[0] or 0)


@_retry_reads
def events(task_id: str, after_seq: int = 0) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT seq,ts,kind,data FROM events WHERE task_id=? AND seq>? ORDER BY seq",
            (task_id, after_seq),
        ).fetchall()
    return [{"seq": r["seq"], "ts": r["ts"], "kind": r["kind"], "data": json.loads(r["data"])}
            for r in rows]


@_retry_reads
def last_event_ts(task_id: str) -> float | None:
    """Return the latest event timestamp for `task_id`, or None if no events exist."""
    with _conn() as c:
        row = c.execute("SELECT MAX(ts) FROM events WHERE task_id=?", (task_id,)).fetchone()
    val = row[0] if row else None
    return float(val) if val is not None else None


@_retry_reads
def events_for(task_ids: list[str]) -> dict[str, list[dict]]:
    """Bulk `events()`: {task_id: [event, ...]} in seq order, one query per 500 ids
    instead of one connection per task. Every requested id is present (maybe [])."""
    out: dict[str, list[dict]] = {tid: [] for tid in task_ids}
    ids = list(out)
    with _conn() as c:
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            for r in c.execute(
                f"SELECT seq,task_id,ts,kind,data FROM events WHERE task_id IN ({marks}) "
                "ORDER BY seq", chunk):
                out[r["task_id"]].append({"seq": r["seq"], "ts": r["ts"], "kind": r["kind"],
                                          "data": json.loads(r["data"])})
    return out


def data_stamp() -> tuple:
    """Cheap change marker for the db (mtime+size of the file and its WAL): differs
    after any write. Used to memoize read-only board payloads. Never raises."""
    p = db_path()
    out: list[tuple[int, int]] = []
    for f in (p, p.with_name(p.name + "-wal")):
        try:
            st = f.stat()
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append((0, 0))
    return tuple(out)


@_retry_writes
def add_rule_suggestion(repo: str, text: str, source: str, evidence: str = "",
                        session_id: str = "") -> int:
    """Record a machine-discovered candidate rule (pending captain review). Never
    auto-applied — the board approves/rejects (see rules.py's add_rule).
    *session_id* names the transcript session the evidence came from; a suggestion
    only reaches the captain once >=2 distinct sessions back the same rule text."""
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO rule_suggestions(repo,text,source,evidence,status,created,session_id) "
            "VALUES(?,?,?,?,'pending',?,?)",
            (repo, text, source, evidence, time.time(), session_id or None),
        )
        return cur.lastrowid


def _norm_text(text: str) -> str:
    return " ".join((text or "").split()).casefold()


def _row_session(r: dict) -> str:
    """The evidence row's session: the stored id, else derived from the legacy
    `source` tag ('session:<file>#L12' / 'session-deep:<file>') so old rows count
    once per transcript instead of being dropped."""
    if r.get("session_id"):
        return r["session_id"]
    src = (r.get("source") or "").split("#", 1)[0]
    name = src.split(":", 1)[1] if ":" in src else src
    return name.rsplit(".", 1)[0] if name.endswith(".jsonl") else name


@_retry_reads
def list_rule_suggestions(status: str = "pending", min_sessions: int = 1) -> list[dict]:
    """Suggestions grouped by (repo, normalized text) — one entry per candidate rule,
    newest first. Each carries `ids` (every evidence row), `sessions` (distinct session
    count) and `quotes` (short evidence quotes, one per distinct quote). Groups backed
    by fewer than *min_sessions* distinct sessions are held back."""
    with _conn() as c:
        if status:
            rows = c.execute(
                "SELECT * FROM rule_suggestions WHERE status=? ORDER BY created DESC, id DESC",
                (status,),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM rule_suggestions ORDER BY created DESC, id DESC").fetchall()
    groups: dict[tuple[str, str], dict] = {}
    for r in map(dict, rows):
        key = (r["repo"], _norm_text(r["text"]))
        g = groups.get(key)
        if g is None:
            g = groups[key] = {**r, "ids": [], "_sessions": set(), "quotes": []}
        g["ids"].append(r["id"])
        g["_sessions"].add(_row_session(r))
        q = (r.get("evidence") or "").strip()
        if q and q not in g["quotes"]:
            g["quotes"].append(q)
    out = []
    for g in groups.values():
        sess = g.pop("_sessions")
        g["sessions"] = len(sess)
        if g["sessions"] >= min_sessions:
            out.append(g)
    return out


def suggestion_sessions(repo: str, text: str) -> int:
    """Distinct sessions backing the (repo, text) candidate across all statuses."""
    key = _norm_text(text)
    return max((g["sessions"] for g in list_rule_suggestions(status="")
                if g["repo"] == repo and _norm_text(g["text"]) == key), default=0)


@_retry_reads
def get_rule_suggestion(sid: int) -> dict | None:
    with _conn() as c:
        r = c.execute("SELECT * FROM rule_suggestions WHERE id=?", (sid,)).fetchone()
    return dict(r) if r else None


@_retry_writes
def decide_rule_suggestion(sid: int, status: str) -> None:
    """status is 'approved' or 'rejected' — rejected rows are kept for audit and
    never resurfaced (status filter in list_rule_suggestions excludes them). The
    decision covers every pending evidence row for the same (repo, text) candidate."""
    with _conn() as c:
        r = c.execute("SELECT repo,text FROM rule_suggestions WHERE id=?", (sid,)).fetchone()
        ids = {sid}
        if r:
            key = _norm_text(r["text"])
            for o in c.execute("SELECT id,text FROM rule_suggestions WHERE repo=? AND "
                               "status='pending'", (r["repo"],)):
                if _norm_text(o["text"]) == key:
                    ids.add(o["id"])
        c.executemany("UPDATE rule_suggestions SET status=?, decided=? WHERE id=?",
                      [(status, time.time(), i) for i in ids])


# Terminal, resolved states eligible for silent age-based archiving (see board.py).
ARCHIVABLE = {"landed", "failed"}
ARCHIVE_DAYS = float(os.environ.get("COXD_ARCHIVE_DAYS", "14"))


def is_archived(t: dict) -> bool:
    if t.get("archived_at"):  # manually archived via the board's per-tile button
        return True
    if t["state"] not in ARCHIVABLE:
        return False
    age_days = (time.time() - (t["updated"] or t["created"] or 0)) / 86400
    return age_days > ARCHIVE_DAYS
