"""coxd CLI — dispatch | serve | tail | list (DESIGN-V35).

Run from coxd/:  .venv/bin/python cli.py serve
                 .venv/bin/python cli.py dispatch <repo> "<brief>"
COXD_HOME selects the store/registry/worktrees home.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import time

import dispatch as dispatch_mod
import store
import supervisor


def _env_concurrency() -> int:
    """Default cap: COXD_CONCURRENCY (>=1), else 1. A bad value fails loudly."""
    raw = os.environ.get("COXD_CONCURRENCY", "").strip()
    if not raw:
        return 1
    try:
        n = int(raw)
    except ValueError:
        n = 0
    if n < 1:
        raise SystemExit(f"COXD_CONCURRENCY must be an integer >= 1, got {raw!r}")
    return n


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="coxd")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("dispatch", help="queue a task (the serve runner picks it up)")
    d.add_argument("repo")
    d.add_argument("brief")

    s = sub.add_parser("serve", help="run the supervisor: board + task runner")
    s.add_argument("--port", type=int, default=8791)
    s.add_argument("--concurrency", type=int, default=None,
                   help="global cap on running tasks (default: $COXD_CONCURRENCY, else 1)")

    t = sub.add_parser("tail", help="follow a task's event log to a terminal state")
    t.add_argument("task_id")

    sub.add_parser("list", help="list tasks")

    st = sub.add_parser("status", help="print a repo's STATUS.md (refreshed first)")
    st.add_argument("--repo", required=True)

    m = sub.add_parser("mine-sessions",
                       help="mine ~/.claude session transcripts for candidate compounding rules")
    m.add_argument("--since", type=float, default=None,
                   help="unix ts; default resumes from the last run's high-water mark")
    m.add_argument("--deep", action="store_true",
                   help="fresh-context LLM review pass instead of the cheap textual scan")
    m.add_argument("--model", default=None,
                   help="model for --deep (default: COX_MODEL_REVIEW or claude-opus-5-5)")

    sub.add_parser("backfill-size", help="backfill missing task sizes from GitHub issue labels")

    a = p.parse_args(argv)

    if a.cmd == "dispatch":
        print("queued:", dispatch_mod.dispatch(a.repo, a.brief))
        return 0
    if a.cmd == "serve":
        try:
            asyncio.run(supervisor.serve(port=a.port, concurrency=(
                a.concurrency if a.concurrency is not None else _env_concurrency())))
        except (KeyboardInterrupt, SystemExit, asyncio.CancelledError):
            raise
        except BaseException as e:  # noqa: BLE001 - record for the health panel, re-raise
            if not getattr(e, "_coxd_crash_recorded", False):  # _serve_all already did
                store.record_health("crash", f"{type(e).__name__}: {str(e)[:200]}")
            raise
        return 0
    if a.cmd == "list":
        for row in store.list_tasks():
            print(f"{row['state']:<12} {row['id']:<40} ${row['cost'] or 0:.3f}")
        return 0
    if a.cmd == "status":
        import status
        print(status.write(a.repo).read_text(), end="")
        return 0
    if a.cmd == "tail":
        seen = 0
        while True:
            for e in store.events(a.task_id, seen):
                print(f"  [{e['kind']:<10}] {str(e['data'])[:100]}")
                seen = e["seq"]
            row = store.get_task(a.task_id)
            if row and row["state"] in ("pr_ready", "landed", "needs_human", "failed"):
                print(f"=> {row['state']}  {row['reason'] or ''}  ${row['cost'] or 0:.3f}")
                return 0
            time.sleep(1)
    if a.cmd == "mine-sessions":
        import session_miner
        if a.deep:
            n = asyncio.run(session_miner.run_deep(model=a.model))
        else:
            n = session_miner.run_lightweight(since=a.since)
        print(f"wrote {n} pending rule suggestion(s)")
        return 0
    if a.cmd == "backfill-size":
        import intake
        n = intake.backfill_sizes()
        print(f"backfilled {n} task size(s)")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
