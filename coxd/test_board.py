"""Regression test: /api/tasks payload must build (it crashed after the deploy-cache
refactor left a stale `__defaults__[0].clear()` call).

Standalone (coxd has no pytest harness). Throwaway home:
    cd coxd && COXD_HOME=$(mktemp -d) .venv/bin/python test_board.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-board-")
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import board  # noqa: E402
import store  # noqa: E402

store.create_task("t1", "aura-tutor", "brief", "/wt", repo_path="/repo/aura-tutor")
store.set_state("t1", "landed", "merged")

payload = board._tasks_payload()
assert any(r["id"] == "t1" for r in payload["tasks"]), payload
assert all(isinstance(r["timing"], dict) for r in payload["tasks"]), payload
assert payload["tz"]
assert board._tasks_payload() == payload  # second pass uses the TTL cache, no crash
print("ok test_board")

os.environ["COXD_HOST_LABEL"] = "mac"
fp = board._factory_payload()
assert fp["host"] == "mac" and "role" in fp and "paused" in fp, fp
del os.environ["COXD_HOST_LABEL"]
assert board._factory_payload()["host"], "default host falls back to hostname"
assert board._factory_payload()["role"] == "primary"
assert "offline-panel" in board._HTML and "coxd is not running on this machine" in board._HTML
assert "id=foff" in board._HTML and "FACTORY OFF" in board._HTML
assert "coxd-v2" in open(board.__file__).read()
assert "function timingLine" in board._HTML and "data-run=" in board._HTML
assert "waiting_quota:['b-warn'" in board._HTML
assert "t.timing" in board._HTML.split("const k=JSON.stringify")[1][:400]
print("ok test_board factory/offline")

# --- Claude-lane PLAN step (plan_first) --------------------------------------
PLAN5 = ["plan", "implement", "gate", "review", "merge"]


def _row(tid):
    return next(r for r in board._tasks_payload()["tasks"] if r["id"] == tid)


store.create_task("pl1", "aura-tutor", "brief", "/wt", repo_path="/repo/aura-tutor")
store.set_state("pl1", "planning")
store.append_event("pl1", "config", {"planner_model": "claude-opus-4-7"})
r = _row("pl1")
assert r["stages"] == PLAN5 and r["stage"] == {"i": 0, "status": "active"}, r
assert r["plan_md"] is None and r["lane"] == "claude", r
assert r["models"] == {"0": "Opus 4.7"}, r["models"]  # config fallback, no result yet

store.append_event("pl1", "result", {"model": "claude-sonnet-5-5", "cost": 0.12})
store.append_event("pl1", "plan", {"plan_md": "# Plan\n<script>x</script>",
                              "cost": 0.12, "phase": "plan"})
r = _row("pl1")
assert r["stage"] == {"i": 0, "status": "active"} and r["plan_cost"] == 0.12, r
assert r["models"]["0"] == "Sonnet 5.5", r["models"]
store.set_state("pl1", "working")
store.append_event("pl1", "result", {"model": "claude-opus-4-7", "cost": 0.5})
r = _row("pl1")
assert r["stages"] == PLAN5 and r["stage"] == {"i": 1, "status": "active"}, r
assert r["models"] == {"0": "Sonnet 5.5", "1": "Opus 4.7"}, r["models"]
assert r["plan_md"] == "# Plan\n<script>x</script>" and r["plan_cost"] == 0.12, r
assert r["lane"] == "claude"
store.set_state("pl1", "reviewing")
store.append_event("pl1", "result", {"model": "claude-sonnet-5-5", "cost": 0.1})
assert _row("pl1")["stage"]["i"] == 3 and _row("pl1")["models"]["3"] == "Sonnet 5.5"
store.set_state("pl1", "landed", "merged")
assert _row("pl1")["stage"] == {"i": 4, "status": "done"}

# No plan: today's 4 stages, untouched payload shape.
store.create_task("np1", "aura-tutor", "brief", "/wt", repo_path="/repo/aura-tutor")
store.set_state("np1", "working")
store.append_event("np1", "result", {"model": "claude-opus-4-7", "cost": 0.5})
r = _row("np1")
assert r["stages"] is None and r["plan_md"] is None and r["plan_cost"] is None, r
assert r["stage"] == board._stage("working", None)
assert r["models"] == {"0": "Opus 4.7"}, r["models"]

# _plan_info edge cases
ev = lambda k, d: {"kind": k, "data": d, "ts": 1.0}  # noqa: E731
assert board._plan_info([], "working") is None
i = board._plan_info([ev("plan", {"plan_md": "x", "cost": True})], "working")
assert i["plan_cost"] == 0.0 and i["plan_model"] is None, i
i = board._plan_info([ev("plan", {"plan_md": "x", "cost": "n/a"})], "working")
assert i["plan_cost"] == 0.0, i
i = board._plan_info([ev("config", {"planner_model": "claude-sonnet-5-5"}),
                      ev("plan", {"plan_md": "x"})], "working")
assert i["plan_model"] == "Sonnet 5.5", i

# front end: escaped markdown only, cost format, plan step
assert "function planCardHtml" in board._HTML and "mdHtml(t.plan_md)" in board._HTML
assert "(plan $" in board._HTML and "PLAN_TIP" in board._HTML
assert "t.plan_cost" in board._HTML.split("const k=JSON.stringify")[1][:400]
print("ok test_board plan step")

# --- Archived cards: badge, needs_you count, and action gating ----------------
store.create_task("ar1", "aura-tutor", "brief", "/wt", repo_path="/repo/aura-tutor")
store.set_state("ar1", "needs_human", "review-findings")
store.create_task("ar2", "aura-tutor", "brief", "/wt", repo_path="/repo/aura-tutor")
store.set_state("ar2", "needs_human", "gate-red")
store.archive_task("ar1")

def_payload = board._tasks_payload()
assert not any(r["id"] == "ar1" for r in def_payload["tasks"]), def_payload
assert any(r["id"] == "ar2" for r in def_payload["tasks"]), def_payload
assert def_payload["needs_you"] == 1, def_payload

all_payload = board._tasks_payload(show_archived=True)
ar1_row = next(r for r in all_payload["tasks"] if r["id"] == "ar1")
assert ar1_row["archived"] is True, ar1_row
assert ar1_row["needs_you"] is False and ar1_row["active"] is False, ar1_row
assert all_payload["needs_you"] == 1, all_payload

assert "ARCHIVED" in board._HTML and "b-arch" in board._HTML
assert "was: " in board._HTML
retry_seg = board._HTML.split("Stop</button>")[1].split("Approve auto-merge")[0]
assert "!t.archived&&t.state==='needs_human'" in retry_seg
assert "Retry fresh" in retry_seg and "Resume w/ note" in retry_seg
assert "!t.archived&&t.state==='pr_ready'" in retry_seg
assert "!t.archived&&t.active" in board._HTML
assert "!t.archived&&t.approve_auto" in board._HTML
assert "!t.archived&&t.deployable" in board._HTML
assert "t.archived" in board._HTML.split("const k=JSON.stringify")[1][:400]

# Age-archived landed task: no archived_at, updated older than ARCHIVE_DAYS
store.create_task("ar-age", "aura-tutor", "brief", "/wt", repo_path="/repo/aura-tutor")
store.set_state("ar-age", "landed", "merged")
old_ts = time.time() - (store.ARCHIVE_DAYS + 2) * 86400
with store._conn() as c:
    c.execute("UPDATE tasks SET updated=? WHERE id=?", (old_ts, "ar-age"))
age_payload = board._tasks_payload(show_archived=True)
age_row = next(r for r in age_payload["tasks"] if r["id"] == "ar-age")
assert age_row["archived"] is True and age_row["needs_you"] is False, age_row
assert age_row["active"] is False, age_row
print("ok test_board archived")

# --- Board UX 1/5: one-line header + System sheet ---
# The System sheet / spend strip render from snapshot fields; the contract they rely on:
sn = board._tasks_payload()
assert sn["tz"] and {"at", "taken"} <= set(sn["intake"]), sn["intake"]
assert {"text", "level"} <= set(sn["pii"]), sn["pii"]
assert {"mtd", "limit", "banner"} <= set(sn["spend"]), sn["spend"]
import intake as _intake  # noqa: E402

_saved_status = dict(_intake._status)
try:
    _intake._status.update(at=1700000000.0, taken=3)
    assert board._tasks_payload()["intake"]["taken"] == 3
    assert board._tasks_payload()["intake"]["at"] == 1700000000.0
finally:
    _intake._status.clear()
    _intake._status.update(_saved_status)

H = board._HTML
hdr = H.split("<header>")[1].split("</header>")[0]
for gone in ("id=pi", "id=pd", "id=pm", "id=fb", "id=rb", "id=lf", "id=cib", "id=pn"):
    assert gone not in hdr, gone  # nothing but the one-line essentials in the header
for keep in ("id=conn", "id=hostchip", "id=pa", "id=nb", "id=sysb"):
    assert keep in hdr, keep
assert 'id=sysb aria-label="System"' in hdr and "#sysb{width:44px;height:44px" in H
sheet = H.split("<div id=sys hidden>")[1].split("<section id=dp")[0]
for need in (
    "role=dialog", "role=switch", "id=sintake", "id=spii", "id=rb", "id=fconf", "id=rconf",
):
    assert need in sheet, need
# factory/restart use in-page confirms, not window.confirm()/alert()
sys_js = H.split("// --- System sheet")[1].split("\n", 1)[1]
sys_js = sys_js.split("document.getElementById('ryes').onclick")[0]
assert "confirm(" not in sys_js and "alert(" not in sys_js
assert "Escape" in sys_js and "aria-expanded" in sys_js
# floating Dispatch on narrow screens, 44px touch targets, no page-level horizontal scroll
assert "@media(max-width:640px){#nb{position:fixed" in H
assert "min-height:44px" in H and "html{overflow-x:hidden}" in H
assert "height:52px" in H.split("header{position:sticky")[1].split("}")[0]
# spend: one-line strip + collapsed details; stale/live connection states; intake uses the board tz
assert "id=spline" in H and "<details id=spdet hidden>" in H
assert "<details id=spdet hidden open" not in H
assert "'stale '+age+'s'" in H and "tx='live'" in H and "tx='offline'" in H
assert "Last checked '+fmt(" in H and "' of '+f.concurrency" in H
print("ok test_board header/system sheet")

# --- Board UX 3/5 (issue #176): Inbox / CI / Spend views ---
import json  # noqa: E402
import re  # noqa: E402
import shutil  # noqa: E402
import subprocess  # noqa: E402

nav = H.split("<nav id=tabs")[1].split("</nav>")[0]
for v in ("inbox", "ci", "spend"):
    assert f'href="#{v}" data-view={v}' in nav, v
assert "id=tb-inbox" in nav and "id=tb-ci" in nav
assert "id=cib" not in H.split("<body>")[1].split("<script>")[0].replace("id=cibody", "")
assert "getElementById('cib')" not in H and "setCiOpen" not in H
assert "height:calc(56px + env(safe-area-inset-bottom))" in H
assert "@media(min-width:900px){#tabs{top:52px" in H and "width:180px" in H
assert "viewFromHash" in H and "hashchange" in H and "VIEWS.includes(v)?v:'inbox'" in H
boot = "setView(viewFromHash());"
assert boot in H and H.index(boot) < H.index("\nstartWatch();")
# dispatch FAB clears the tab bar
assert "bottom:calc(72px + env(safe-area-inset-bottom))" in H
# group labels in order
grp_src = H.split("const GROUPS=[")[1].split("];")[0]
labels = [lab for _, lab in re.findall(r"\['(\w+)','([^']+)'\]", grp_src)]
want_labels = ["Needs you", "Ready to merge", "Waiting on your Mac", "Running", "Queued", "Recent"]
assert labels == want_labels, labels
# view containers
body = H.split("<body>")[1].split("<script>")[0]
vin = body.split("<div id=v-inbox")[1].split("<div id=v-ci")[0]
vci = body.split("<div id=v-ci")[1].split("<div id=v-spend")[0]
vsp = body.split("<div id=v-spend")[1].split("<nav id=tabs")[0]
assert "id=board" in vin and "id=nextup" in vin
assert "id=ciwrap" not in vin and "id=mspend" not in vin
assert "id=ciwrap" in vci and "id=board" not in vci
for need in ("id=mspend", "id=scwrap", "id=agycmp"):
    assert need in vsp and need not in vin, need
assert "id=sug" in vin
# the first thing after the filter row is the board (nothing tall above the first card)
assert vin.index("id=frow") < vin.index("id=board") and vin.index("id=dp") < vin.index("id=board")
assert vin.index("id=board") < vin.index("id=sug") < vin.index("id=nextup")


def _fn(name: str) -> str:
    m = re.search(r"^function " + name + r"\(.*?^(?=function |const |let |//)", H, re.S | re.M)
    if m is None:  # single-line function
        m = re.search(r"^function " + name + r"\(.*$", H, re.M)
    assert m, name
    return m.group(0)


if shutil.which("node"):
    js = "\n".join([
        _fn("inboxGroup"), _fn("ciBadgeCount"), _fn("nextUpRest"),
        "const T=(o)=>Object.assign({id:'task-test-1',repo:'example/repo-test'},o);",
        "const out={",
        "g:[T({state:'needs_human',needs_you:true,active:false}),T({state:'pr_ready',needs_you:true}),T({state:'waiting_agy',needs_you:true}),"
        "T({state:'working',active:true}),T({state:'queued'}),T({state:'landed'}),T({state:'pr_ready',needs_you:false,archived:true})].map(inboxGroup),",
        "b0:ciBadgeCount(undefined),b1:ciBadgeCount({}),b2:ciBadgeCount({repos:[{slug:'a/b'},null,{verdict:null}]}),",
        "b3:ciBadgeCount({repos:[{verdict:'stuck'},{verdict:{state:'failed'}},{verdict:{state:'ok'}},{verdict:'healthy'}]}),",
        "n:nextUpRest({ready:[{id:'task-test-1'},{id:'task-test-2'}],waiting:[{id:'w'}]},",
        "[T({state:'waiting_agy',agy_cmd:'agy-next task-test-1'})]),",
        "n0:nextUpRest(null,[])};",
        "console.log(JSON.stringify(out))",
    ])
    res = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    o = json.loads(res.stdout)
    assert o["g"] == ["needs", "ready", "mac", "running", "queued", "recent", "recent"], o["g"]
    assert (o["b0"], o["b1"], o["b2"], o["b3"]) == (0, 0, 0, 2), o
    assert [r["id"] for r in o["n"]["ready"]] == ["task-test-2"] and len(o["n"]["waiting"]) == 1
    assert o["n0"] is None
print("ok test_board inbox/ci/spend views")
