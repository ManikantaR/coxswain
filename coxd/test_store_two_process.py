"""Two processes write to the same db at once for a few seconds: every write is there
afterwards and nothing is given up on.

    cd coxd && python test_store_two_process.py
(invented data only)
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SECONDS = 4.0

WORKER = r"""
import os, sys, time
sys.path.insert(0, sys.argv[1])
import store
who, seconds = sys.argv[2], float(sys.argv[3])
tid = "task-test-2p-" + who
store.create_task(tid, "repo-test", "brief", "/tmp/wt")
n = 0
end = time.monotonic() + seconds
while time.monotonic() < end:
    store.append_event(tid, "note", {"i": n})
    store.add_cost(tid, 0.25)
    store.set_state(tid, "working" if n % 2 == 0 else "gating", "r")
    n += 1
print(n)
"""


def main() -> int:
    home = tempfile.mkdtemp(prefix="coxd-2p-")
    env = {**os.environ, "COXD_HOME": home, "COXD_DB_BUSY_MS": "3000"}
    procs = [subprocess.Popen([sys.executable, "-c", WORKER, HERE, w, str(SECONDS)],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
             for w in ("a", "b")]
    counts = {}
    for w, p in zip(("a", "b"), procs, strict=True):
        out, err = p.communicate(timeout=120)
        if p.returncode != 0:
            print("FAIL worker", w, err[-500:])
            return 1
        counts[w] = int(out.strip().splitlines()[-1])
    os.environ["COXD_HOME"] = home
    sys.path.insert(0, HERE)
    import store
    fails = 0

    def check(name: str, ok: bool) -> None:
        nonlocal fails
        print(("ok   " if ok else "FAIL ") + name)
        fails += 0 if ok else 1

    for w, n in counts.items():
        tid = "task-test-2p-" + w
        evs = store.events(tid)
        check(f"writer {w}: all {n} note events present, in order",
              [e["data"]["i"] for e in evs if e["kind"] == "note"] == list(range(n)))
        check(f"writer {w}: one state event per set_state",
              sum(1 for e in evs if e["kind"] == "state") == n)
        check(f"writer {w}: cost = sum of its add_cost calls",
              abs(store.get_task(tid)["cost"] - 0.25 * n) < 1e-9)
    c = store._conn()
    ledger = c.execute("SELECT COALESCE(SUM(delta),0) FROM cost_ledger").fetchone()[0]
    c.close()
    check("ledger total matches", abs(ledger - 0.25 * sum(counts.values())) < 1e-9)
    store._flush_health()
    check("no give-up recorded", store.health_summary(time.time() + 1)["lock_giveups_24h"] == 0)
    print(f"writes per process: {counts}")
    print("all ok" if not fails else f"{fails} FAILED")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
