"""Tests for the 3-number Spend view, pure helpers, open-state persistence, and escaping.

Standalone script (exit 0 = pass). Skips Node JS assertions with a printed message if `node`
is not installed.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-board-spend-")
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

from starlette.testclient import TestClient  # noqa: E402

import board  # noqa: E402

H = board._HTML
client = TestClient(board.app)
SERVED = client.get("/").text
assert SERVED == H, "served HTML should match board._HTML"

# --- 1. Served HTML & static markup checks -----------------------------------
assert "id=spline" not in SERVED and "#spline" not in SERVED
assert "id=fspend" not in SERVED and "#fspend" not in SERVED
assert "#spline.over" not in SERVED and "· over $" not in SERVED
assert "ready for medium" not in SERVED
assert "agyhint" not in SERVED and "achint-" not in SERVED
assert "id=spdet" not in SERVED

vsp = SERVED.split("<div id=v-spend")[1].split("<div id=v-archived")[0]
assert "<h2>Spend this month</h2>" in vsp
assert "Not a bill. This is what the work would cost at pay-per-use prices." in vsp
assert "id=mspend" in vsp and "id=sptiles" in vsp and "id=spbar" in vsp
assert "id=scwrap" in vsp and "id=scorecard" in vsp and "id=scbody" in vsp and "id=ocbody" in vsp
assert "id=agycmp" in vsp and "id=agycmpbody" in vsp
assert "id=spwk" in vsp and "id=spmodel" in vsp and "id=spall" in vsp

# Five closed <details> sections in exact order, with no `open` attribute in static HTML
details_tags = re.findall(r"<details\b[^>]*>", vsp)
assert len(details_tags) == 5, details_tags
for tag in details_tags:
    assert " open" not in tag, tag

summaries = re.findall(r"<details\b[^>]*><summary>(.*?)</summary>", vsp)
want_summaries = [
    "Last 8 weeks",
    "By project",
    "agy or Claude: who does better",
    "By model",
    "All time",
]
assert summaries == want_summaries, summaries

# CSS checks: 3-column grid without stacking media query, wrap guards, scroll wrapper
assert "#sptiles{display:grid;grid-template-columns:repeat(3,minmax(0,1fr))" in SERVED
assert "overflow-wrap:anywhere" in SERVED and "min-width:0" in SERVED
assert ".spsec-body{margin-top:10px;overflow-x:auto" in SERVED
mq640 = SERVED.split("@media(max-width:640px){.spview")[1].split("}")[0]
assert "grid-template-columns" not in mq640, mq640
print("ok test_board_spend static html")

# --- 2. Extract helpers with _fn regex and run in Node -----------------------


def _fn(name: str) -> str:
    m = re.search(
        r"^function " + name + r"\(.*?^(?=function |const |let |var |//)",
        H,
        re.S | re.M,
    )
    if m is None:
        m = re.search(r"^function " + name + r"\(.*$", H, re.M)
    assert m, name
    return m.group(0)


HELPERS = [
    "spUsd",
    "spPct",
    "spTotals",
    "spPerTask",
    "spSmoothBumpy",
    "spFixShare",
    "spBarParts",
    "applySpOpen",
    "renderSpend",
    "renderScorecard",
    "renderOutcomes",
    "renderAgyCompare",
]
EXTRACTED = [_fn(n) for n in HELPERS]

NODE = shutil.which("node")
if not NODE:
    print("SKIP test_board_spend node tests: node not found")
    sys.exit(0)

JS_TEST = r"""
const esc = s => String(s == null ? '' : s).replace(
  /[&<>"]/g,
  c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])
);
const UNK_LABEL = 'before model tracking';
const UNK_TIP = 'older result events have no model data';
const OUTCOMES = ['success', 'flawed', 'blocked', 'manual'];
const spOpen = new Set();
let spSig = null, scSig = null, ocSig = null, acSig = null;

__HELPERS__

// Minimal fake DOM to exercise renderSpend, open-state persistence, and escaping
const ids = {};
const mkEl = (id) => {
  const el = { id, innerHTML: '', hidden: false };
  ids[id] = el;
  return el;
};
const elIds = [
  'mspend', 'sptiles', 'spbar', 'spwk', 'spmodel', 'spall',
  'scwrap', 'scbody', 'ocbody', 'agycmp', 'agycmpbody',
];
for (const id of elIds) mkEl(id);

const secKeys = ['weeks', 'project', 'agycmp', 'model', 'alltime'];
const detailsList = secKeys.map(k => ({
  dataset: { k },
  open: false,
  matches: (sel) => sel === 'details.spsec',
}));
const listeners = [];
const vSpend = {
  querySelectorAll: (sel) => sel === 'details.spsec[data-k]' ? detailsList : [],
  addEventListener: (ev, fn, cap) => listeners.push({ ev, fn, cap }),
};
ids['v-spend'] = vSpend;
const document = { getElementById: (id) => ids[id] || null };

// Wire toggle listener the same way board.py does
vSpend.addEventListener('toggle', e => {
  const d = e.target;
  if (!d || !d.matches || !d.matches('details.spsec')) return;
  const k = d.dataset && d.dataset.k;
  if (!k) return;
  if (d.open) spOpen.add(k); else spOpen.delete(k);
}, true);
function toggleSec(k, isOpen) {
  const d = detailsList.find(x => x.dataset.k === k);
  d.open = isOpen;
  for (const l of listeners) if (l.ev === 'toggle') l.fn({ target: d });
}

const out = {};

// 1. Format checks
out.fmt = {
  v99_5: spUsd(99.5),
  v99_99: spUsd(99.99),
  v100: spUsd(100),
  v1234_6: spUsd(1234.6),
  v0: spUsd(0),
  vNeg: spUsd(-2),
  vNull: spUsd(null),
  vUndef: spUsd(undefined),
  vNaN: spUsd(NaN),
  vInf: spUsd(Infinity),
  vTiny: spUsd(0.001),
};

// 2. spPct division guard
out.pct = {
  ok: spPct(25, 100),
  zeroNum: spPct(0, 100),
  zeroDen: spPct(10, 0),
  nullDen: spPct(10, null),
  nanNum: spPct(NaN, 10),
};

// 3. Bar parts: 1/3 each -> percents sum to 100, amounts sum to Claude total, zero skipped
const barThird = spBarParts(
  null,
  { total: 30, by_phase: { fix: 10, review: 10, implement: 10, plan: 0 } }
);
out.barThird = {
  count: barThird.parts.length,
  keys: barThird.parts.map(p => p.key),
  amountSum: barThird.parts.reduce((s, p) => s + p.amount, 0),
  pctSum: barThird.parts.reduce((s, p) => s + p.pct, 0),
  pcts: barThird.parts.map(p => p.pct),
};

// 4. Bar parts: sorted largest-first & fallback to pb.month across lanes
const pbSample = {
  month: {
    claude: { total: 70, by_phase: { plan: 10, implement: 35, fix: 20, review: 5 } },
    agy: { total: 30, by_phase: { plan: 15, implement: 0, fix: 5, review: 10 } },
  },
  all_time: {
    claude: { total: 200, by_phase: { plan: 20, implement: 100, fix: 50, review: 30 } },
    agy: { total: 40, by_phase: { plan: 15, implement: 0, fix: 10, review: 15 } },
  },
};
const barSorted = spBarParts(pbSample, { total: 100 });
out.barSorted = {
  labels: barSorted.parts.map(p => p.label),
  amounts: barSorted.parts.map(p => p.amount),
  amountSum: barSorted.parts.reduce((s, p) => s + p.amount, 0),
  pctSum: barSorted.parts.reduce((s, p) => s + p.pct, 0),
};

// 5. Phase sum differs from ledger total
const barDiff = spBarParts(
  null,
  {
    total: 125,
    by_phase: { fix: 20, review: 30, implement: 50, plan: 0, unattributed: 25 },
  }
);
out.barDiff = {
  basis: barDiff.basis,
  phaseSum: barDiff.total,
  ledgerTotal: barDiff.ledgerTotal,
  pctSum: barDiff.parts.reduce((s, p) => s + p.pct, 0),
  amounts: barDiff.parts.map(p => p.amount),
};

// 6. Totals, per-task consistency, and smooth/bumpy unknown exclusion
const outcomesSample = {
  current: [
    {
      repo: 'repo-test-a',
      landed: 4,
      landed_known: 3,
      landed_cost: 12.6,
      post_landing: { clean: 3, graded: 4, pct: 75 },
      classes: {
        success: { count: 4, total_cost: 6.0, cost_unknown: 2 },
        flawed: { count: 2, total_cost: 9.0, cost_unknown: 1 },
        blocked: { count: 0, total_cost: null, cost_unknown: 0 },
        manual: { count: 0, total_cost: null, cost_unknown: 0 },
      },
    },
    {
      repo: 'repo-test-b <b>',
      landed: 3,
      landed_known: 2,
      landed_cost: 7.4,
      post_landing: { clean: 2, graded: 2, pct: 100 },
      classes: {
        success: { count: 3, total_cost: 4.0, cost_unknown: 1 },
        flawed: { count: 2, total_cost: null, cost_unknown: 2 },
        blocked: { count: 1, total_cost: 2.0, cost_unknown: 0 },
        manual: { count: 0, total_cost: null, cost_unknown: 0 },
      },
    },
  ],
  previous: [],
};
out.totals = spTotals({ total: 120.5 }, { runs: 4, tokens: 1200000, est_usd: 29.5 });
out.totalsNoRuns = spTotals({ total: 120.5 }, { runs: 0, tokens: 0, est_usd: 50 });
out.perTask = spPerTask(outcomesSample);
out.smoothBumpy = spSmoothBumpy(outcomesSample);
out.allUnknownBumpy = spSmoothBumpy({
  current: [{
    repo: 'repo-test-a',
    landed: 2,
    landed_known: 0,
    landed_cost: null,
    classes: {
      success: { count: 2, total_cost: null, cost_unknown: 2 },
      flawed: { count: 3, total_cost: null, cost_unknown: 3 },
    },
  }],
});
out.fixFromSp = spFixShare(
  { total: 100, by_phase: { fix: 24, review: 26, implement: 40, plan: 10 } },
  null
);
out.fixFromPb = spFixShare({ total: 100 }, pbSample);

// 7. Edge cases via renderSpend: all null, only agy, only Claude, 0 finished tasks
function renderSnapshot(sp, pb, tr, ag, oc, sc) {
  spSig = null;
  renderSpend(sp, pb, tr, ag, oc, sc);
  return {
    tiles: ids.sptiles.innerHTML,
    bar: ids.spbar.innerHTML,
    wk: ids.spwk.innerHTML,
    model: ids.spmodel.innerHTML,
    all: ids.spall.innerHTML,
  };
}
out.caseAllNull = renderSnapshot(null, null, null, null, null, null);
out.caseAgyOnly = renderSnapshot(
  null,
  null,
  [null, null],
  { runs: 3, tokens: 600000, est_usd: 18.4 },
  null,
  null
);
out.caseClaudeOnly = renderSnapshot(
  {
    total: 84.2,
    by_model: { 'Sonnet 4.5': 84.2 },
    by_phase: { fix: 21.05, review: 21.05, implement: 42.1, plan: 0 },
  },
  null,
  [null, 3.5, 4.2, null, 2.8, 3.1, 2.9, 3.4],
  { runs: 0, tokens: 0, est_usd: 0 },
  outcomesSample,
  null
);
out.caseZeroFinished = renderSnapshot(
  { total: 15, by_phase: { fix: 5, review: 5, implement: 5, plan: 0 } },
  null,
  [null, null, null, null, null, null, null, null],
  null,
  {
    current: [{
      repo: 'repo-test-a',
      landed: 0,
      landed_known: 0,
      landed_cost: null,
      classes: {
        success: { count: 0, total_cost: null, cost_unknown: 0 },
        flawed: { count: 0, total_cost: null, cost_unknown: 0 },
      },
    }],
  },
  null
);

// Ledger differs from phase sum rendered note
out.caseLedgerDiff = renderSnapshot(
  {
    total: 125,
    by_model: { 'model-test-<b>': 100, unattributed: 25 },
    by_phase: { fix: 20, review: 30, implement: 50, plan: 0, unattributed: 25 },
  },
  pbSample,
  [1.5, 2.5, null, 3.0, 4.0, 2.0, 1.0, 2.2],
  { runs: 2, tokens: 400000, est_usd: 12.5 },
  outcomesSample,
  null
);

// 8. Open-state persistence across changed data AND signature-skip re-render
spSig = null;
renderSpend(
  { total: 50, by_phase: { fix: 10, implement: 40 } },
  pbSample, [1, 2], null, outcomesSample, null
);
out.openInitial = detailsList.map(d => [d.dataset.k, d.open]);
toggleSec('weeks', true);
toggleSec('model', true);
// Changed data re-render
renderSpend(
  { total: 75, by_phase: { fix: 15, implement: 60 } },
  pbSample, [1, 3], null, outcomesSample, null
);
out.openAfterChange = detailsList.map(d => [d.dataset.k, d.open]);
// Unchanged data (spSig hit) re-render
renderSpend(
  { total: 75, by_phase: { fix: 15, implement: 60 } },
  pbSample, [1, 3], null, outcomesSample, null
);
out.openAfterSkip = detailsList.map(d => [d.dataset.k, d.open]);
toggleSec('weeks', false);
renderSpend(
  { total: 80, by_phase: { fix: 20, implement: 60 } },
  pbSample, [1, 4], null, outcomesSample, null
);
out.openAfterClose = detailsList.map(d => [d.dataset.k, d.open]);

// 9. XSS escaping across By project (scorecard + outcomes) and By model
const scorecardRows = [
  {
    repo: 'repo-test-b <b>', lane: 'claude', is_total: false,
    landed: 2, needs_you: 0,
    first_review_pct: 100, first_review_passed: 2, first_review_total: 2,
    first_gate_pct: 100, first_gate_passed: 2, first_gate_total: 2,
    median_cost: 3.7, total_cost: 7.4,
    streak_current: 2, streak_best: 2,
    post_clean_pct: 100, post_clean: 2, post_graded: 2,
  },
  {
    repo: 'all', lane: 'all', is_total: true,
    landed: 2, needs_you: 0,
    first_review_pct: 100, first_review_passed: 2, first_review_total: 2,
    first_gate_pct: 100, first_gate_passed: 2, first_gate_total: 2,
    median_cost: 3.7, total_cost: 7.4,
    streak_current: null, streak_best: null,
    post_clean_pct: 100, post_clean: 2, post_graded: 2,
  },
];
renderScorecard(scorecardRows);
renderOutcomes(outcomesSample);
renderAgyCompare({
  groups: [{
    size: 'small', lane: 'claude', tasks: 2, finished: 2,
    first_pass_pct: null, spark: [],
  }],
  hint: { state: 'ready', text: 'ready for medium' },
});
out.xss = {
  scbody: ids.scbody.innerHTML,
  ocbody: ids.ocbody.innerHTML,
  agycmp: ids.agycmpbody.innerHTML,
  model: out.caseLedgerDiff.model,
};

console.log(JSON.stringify(out));
""".replace("__HELPERS__", "\n".join(EXTRACTED))

res = subprocess.run([NODE, "-e", JS_TEST], capture_output=True, text=True, timeout=30)
assert res.returncode == 0, res.stderr
o = json.loads(res.stdout)

# Check format
assert o["fmt"]["v99_5"] == "$99.50", o["fmt"]
assert o["fmt"]["v99_99"] == "$99.99", o["fmt"]
assert o["fmt"]["v100"] == "$100", o["fmt"]
assert o["fmt"]["v1234_6"] == "$1,235", o["fmt"]
for zero_k in ("v0", "vNeg", "vNull", "vUndef", "vNaN", "vInf"):
    assert o["fmt"][zero_k] == "—", (zero_k, o["fmt"][zero_k])
assert o["fmt"]["vTiny"] != "$0.00" and "NaN" not in o["fmt"]["vTiny"], o["fmt"]

# Check spPct
assert o["pct"]["ok"] == 25 and o["pct"]["zeroNum"] == 0
assert o["pct"]["zeroDen"] is None
assert o["pct"]["nullDen"] is None
assert o["pct"]["nanNum"] is None

# Check bar parts (1/3 each + sorted largest-first + ledger difference)
assert o["barThird"]["count"] == 3 and "plan" not in o["barThird"]["keys"], o["barThird"]
assert abs(o["barThird"]["amountSum"] - 30.0) < 1e-9, o["barThird"]
assert o["barThird"]["pctSum"] == 100 and o["barThird"]["pcts"] == [34, 33, 33], o["barThird"]

assert o["barSorted"]["labels"] == ["Writing", "Fixing", "Planning", "Reviewing"], o["barSorted"]
assert abs(o["barSorted"]["amountSum"] - 100.0) < 1e-9, o["barSorted"]
assert o["barSorted"]["pctSum"] == 100, o["barSorted"]

assert o["barDiff"]["basis"] == "phase_sum"
assert abs(o["barDiff"]["phaseSum"] - 100.0) < 1e-9
assert abs(o["barDiff"]["ledgerTotal"] - 125.0) < 1e-9
assert o["barDiff"]["pctSum"] == 100
assert "Tracked by step: $100 of Claude's $125 month total." in o["caseLedgerDiff"]["bar"]

# Check totals, per-task, smooth/bumpy, fix share
assert abs(o["totals"]["total"] - 150.0) < 1e-9
assert o["totalsNoRuns"]["agy"] is None and abs(o["totalsNoRuns"]["total"] - 120.5) < 1e-9

pt = o["perTask"]
assert pt["known"] == 5 and pt["landed"] == 7 and abs(pt["cost"] - 20.0) < 1e-9
assert abs(pt["avg"] * pt["known"] - pt["cost"]) / pt["cost"] < 0.01, pt

sb = o["smoothBumpy"]
# smooth: (6.0 + 4.0) / ((4-2) + (3-1)) = 10.0 / 4 = 2.5
# bumpy: (9.0 + 0) / ((2-1) + (2-2)) = 9.0 / 1 = 9.0
assert abs(sb["smooth"] - 2.5) < 1e-9 and sb["smoothKnown"] == 4, sb
assert abs(sb["bumpy"] - 9.0) < 1e-9 and sb["bumpyKnown"] == 1, sb
assert o["allUnknownBumpy"]["smooth"] is None and o["allUnknownBumpy"]["bumpy"] is None

assert o["fixFromSp"]["pct"] == 24 and o["fixFromPb"]["pct"] == 25

# Check edge-case rendered outputs: never NaN, Infinity, or $0.00
edge_cases = (
    "caseAllNull",
    "caseAgyOnly",
    "caseClaudeOnly",
    "caseZeroFinished",
    "caseLedgerDiff",
)
for case_name in edge_cases:
    blob = "\n".join(o[case_name].values())
    assert "NaN" not in blob, (case_name, blob)
    assert "Infinity" not in blob, (case_name, blob)
    assert "$0.00" not in blob, (case_name, blob)

# Specific edge-case assertions
assert "agy about $18.40" in o["caseAgyOnly"]["tiles"]
assert "of Claude's —" in o["caseAgyOnly"]["tiles"]
assert "Claude $84.20" in o["caseClaudeOnly"]["tiles"]
assert "agy about" not in o["caseClaudeOnly"]["tiles"]
assert (
    "bumpy = many review rounds, or restarted by hand more than once"
    in o["caseClaudeOnly"]["tiles"]
)
assert "5 of 7 finished tasks have a known cost" in o["caseClaudeOnly"]["tiles"]
assert "class=sr-only" in o["caseClaudeOnly"]["tiles"]
assert "W-7" in o["caseClaudeOnly"]["wk"] and "W-0" in o["caseClaudeOnly"]["wk"]
assert "0 of 0 finished tasks have a known cost" in o["caseZeroFinished"]["tiles"]

# Check open-state persistence
assert o["openInitial"] == [
    ["weeks", False], ["project", False], ["agycmp", False], ["model", False], ["alltime", False],
]
assert o["openAfterChange"] == [
    ["weeks", True], ["project", False], ["agycmp", False], ["model", True], ["alltime", False],
]
assert o["openAfterSkip"] == [
    ["weeks", True], ["project", False], ["agycmp", False], ["model", True], ["alltime", False],
]
assert o["openAfterClose"] == [
    ["weeks", False], ["project", False], ["agycmp", False], ["model", True], ["alltime", False],
]

# Check XSS escaping & no ready-for-medium text in agycmp
assert "repo-test-b &lt;b&gt;" in o["xss"]["scbody"]
assert "repo-test-b <b>" not in o["xss"]["scbody"]
assert "repo-test-b &lt;b&gt;" in o["xss"]["ocbody"]
assert "repo-test-b <b>" not in o["xss"]["ocbody"]
assert "model-test-&lt;b&gt;" in o["xss"]["model"]
assert "model-test-<b>" not in o["xss"]["model"]
assert "ready for medium" not in o["xss"]["agycmp"]

print("ok test_board_spend")
sys.exit(0)
