"""Deterministic "green but wrong" detector: a diff that turns CI green by weakening the
tests instead of fixing the code.

`scan(diff, brief)` parses a unified diff and returns findings in the same shape as
`lane._REVIEW_SCHEMA` findings. `apply(outcome, diff, brief)` merges them into a
`lane.ReviewOutcome`: a blocking hit can never be cleared by the model verdict. No model
call, no I/O — pure functions over text.

Rules (tag in every summary: `[green-but-wrong:<rule>]`):
  assertion-removed   an assertion line deleted with nothing added in its place
  assertion-loosened  an exact assertion rewritten to a looser matcher / wider tolerance
  test-disabled       skip / only / todo / xfail / @Disabled ... added
  threshold-raised    a timeout / retry / lint limit raised, or a coverage floor lowered
                      (only an existing numeric value that changed, or a known retry/rerun
                      config form; never an identifier inside an expression)
  test-deleted        a test file deleted, or a test case removed
  snapshot-rewritten  a snapshot / golden / fixture changed with no source change

A rule the task brief explicitly asks for is downgraded to an informational `low` finding.
A lead/owner can clear one finding with a resume note containing
`waive green-but-wrong: <rule> <file>:<line>` (see `parse_waivers`).
"""
from __future__ import annotations

import copy
import dataclasses
import re
from collections.abc import Iterable
from typing import Any

TAG = "green-but-wrong"

# --- brief exemption: rule -> phrases that mean "the task asked for this" -----------------
_REMOVE_TESTS = (r"\b(?:remove|delete|drop|retire|get rid of)\b[^.\n,;]{0,25}?"
                 r"\b(?:tests?|test cases?|specs?|assertions?)\b")
BRIEF_EXEMPT: dict[str, tuple[str, ...]] = {
    "test-deleted": (_REMOVE_TESTS,),
    "assertion-removed": (_REMOVE_TESTS,),
    "snapshot-rewritten": (
        r"\b(?:update|regenerate|refresh|rewrite|re-record)\b[^.\n]{0,25}"
        r"\b(?:snapshots?|golden|fixtures?)\b",),
    "test-disabled": (
        r"\b(?:skip|disable|xfail|ignore)\b[^.\n]{0,30}\btests?\b",
        r"\bmark\b[^.\n]{0,25}\b(?:skip|xfail)\b"),
    "threshold-raised": (
        r"\b(?:raise|increase|bump|extend|lengthen)\b[^.\n]{0,30}"
        r"\b(?:timeouts?|thresholds?|retries|retry|limits?)\b",
        r"\b(?:lower|reduce|decrease)\b[^.\n]{0,30}\b(?:coverage|thresholds?)\b"),
    "assertion-loosened": (
        r"\b(?:relax|loosen|widen)\b[^.\n]{0,30}\b(?:assert\w*|tolerances?|matchers?)\b",),
}
_NEGATION = re.compile(r"\b(?:not|never|don'?t|do not|without|no)\s+(?:\w+\s+){0,2}$")


def exempt_rules(brief: str) -> set[str]:
    """Rules the brief explicitly asks for (negated phrasings like "do not remove tests"
    do not count)."""
    text = (brief or "").lower()
    out: set[str] = set()
    for rule, pats in BRIEF_EXEMPT.items():
        for p in pats:
            for m in re.finditer(p, text):
                if not _NEGATION.search(text[max(0, m.start() - 24):m.start()]):
                    out.add(rule)
                    break
            if rule in out:
                break
    return out


# --- diff parsing --------------------------------------------------------------------------
@dataclasses.dataclass
class _Line:
    kind: str  # "+" | "-"
    text: str
    no: int  # new-side line; for "-" the new-side position it was removed at
    block: int  # id of the run of consecutive +/- lines it belongs to
    dep: bool = False  # package.json line inside (or possibly inside) a dependency section


@dataclasses.dataclass
class _File:
    path: str
    status: str = "modified"  # "added" | "deleted" | "modified"
    lines: list[_Line] = dataclasses.field(default_factory=list)

    @property
    def added(self) -> list[_Line]:
        return [x for x in self.lines if x.kind == "+"]

    @property
    def removed(self) -> list[_Line]:
        return [x for x in self.lines if x.kind == "-"]


_DEP_OPEN = re.compile(
    r'^\s*"(?:dependencies|devDependencies|peerDependencies|optionalDependencies|'
    r'overrides|resolutions)"\s*:\s*\{')
_OBJ_OPEN = re.compile(r'^\s*"[^"]+"\s*:\s*\{\s*$')
_OBJ_CLOSE = re.compile(r"^\s*\}")


def _is_package_json(path: str) -> bool:
    return path.rsplit("/", 1)[-1] == "package.json"


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _unquote(p: str) -> str:
    p = p.strip().split("\t")[0]
    if len(p) >= 2 and p[0] == '"' and p[-1] == '"':
        p = p[1:-1]
    return p


def _parse(diff_text: str) -> list[_File]:
    files: list[_File] = []
    cur: _File | None = None
    in_hunk = False
    new_no = 0
    block = 0
    prev_change = False
    section: bool | None = None  # in a package.json dependency section? None = unknown
    for raw in (diff_text or "").splitlines():
        if raw.startswith("diff --git "):
            head = raw[len("diff --git "):]
            path = _unquote(head.rsplit(" b/", 1)[1]) if " b/" in head else _unquote(head)
            cur = _File(path)
            files.append(cur)
            in_hunk = False
            prev_change = False
            continue
        if cur is None:
            continue
        if not in_hunk:
            if raw.startswith("new file mode"):
                cur.status = "added"
            elif raw.startswith("deleted file mode"):
                cur.status = "deleted"
            elif raw.startswith("--- a/") and cur.status == "deleted":
                cur.path = _unquote(raw[6:])
            elif raw.startswith("+++ b/"):
                cur.path = _unquote(raw[6:])
            elif raw.startswith("+++ /dev/null"):
                cur.status = "deleted"
        m = _HUNK.match(raw)
        if m:
            in_hunk = True
            new_no = int(m.group(1))
            prev_change = False
            section = None
            continue
        if not in_hunk:
            continue
        if raw.startswith("\\"):
            continue
        text = raw[1:]
        if _DEP_OPEN.match(text):
            section = True
        elif _OBJ_OPEN.match(text) or _OBJ_CLOSE.match(text):
            section = False
        dep = _is_package_json(cur.path) and section is not False
        if raw.startswith("+"):
            if not prev_change:
                block += 1
            cur.lines.append(_Line("+", text, new_no, block, dep))
            new_no += 1
            prev_change = True
        elif raw.startswith("-"):
            if not prev_change:
                block += 1
            cur.lines.append(_Line("-", text, new_no, block, dep))
            prev_change = True
        else:
            new_no += 1
            prev_change = False
    return files


# --- path classification -------------------------------------------------------------------
_TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "e2e", "__snapshots__"}
_TEST_FILE = re.compile(
    r"(?:^test_.*\.py$|_test\.(?:py|go|rb|exs?)$|\.(?:test|spec)\.[\w]+$|"
    r"(?:Test|Tests|IT|Spec)\.(?:java|kt|scala|cs)$|^conftest\.py$)")
_SNAPSHOT = re.compile(
    r"(?:\.snap$|(?:^|/)__snapshots__/|\.golden$|(?:^|/)golden/|\.approved\.|"
    r"(?:^|/)fixtures?/)")
_CONFIG = re.compile(
    r"(?:^|/)(?:package\.json|(?:vitest|jest|playwright|karma|cypress)\.config\.[\w]+|"
    r"jest\.config\.[\w]+|pyproject\.toml|\.coveragerc|\.eslintrc[\w.]*|eslint\.config\.[\w]+|"
    r"pytest\.ini|setup\.cfg|tox\.ini|\.nycrc[\w.]*|codecov\.ya?ml|\.codecov\.ya?ml)$")
_SOURCE_EXT = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".java", ".kt",
               ".rb", ".rs", ".swift", ".c", ".cc", ".cpp", ".cs", ".php", ".vue", ".svelte",
               ".sql", ".scala")


def _is_test(path: str) -> bool:
    parts = path.split("/")
    return (any(p in _TEST_DIRS for p in parts[:-1]) or bool(_TEST_FILE.search(parts[-1]))
            ) and not _SNAPSHOT.search(path)


def _is_snapshot(path: str) -> bool:
    return bool(_SNAPSHOT.search(path))


def _is_config(path: str) -> bool:
    return bool(_CONFIG.search(path))


def _is_source(path: str) -> bool:
    return path.endswith(_SOURCE_EXT) and not _is_test(path) and not _is_snapshot(path)


# --- line patterns -------------------------------------------------------------------------
_COMMENT = re.compile(r"^\s*(?://|/\*|\*|#(?!\[)|--|<!--)")
_ASSERT = re.compile(r"\bexpect\s*\(|\bassert\w*|\.should\b|\bverify\s*\(")
_LOOSE = re.compile(
    r"toBeTruthy|toBeDefined|\.not\.toBeNull|\.not\.toBeUndefined|expect\.any\(|"
    r"expect\.anything|\banything\s*\(|\bANY\b|ObjectContaining|objectContaining|"
    r"assertTrue\b|assertIsNotNone|\bis not None\b|\bany\(\)|\.toBeInstanceOf")
_TOL = re.compile(
    r"toBeCloseTo\s*\(\s*[^,()]+,\s*(?P<places>\d+)|"
    r"\b(?P<key>delta|abs|rel|atol|rtol|tolerance|places)\b\s*[=:]\s*"
    r"(?P<val>\d+(?:\.\d+)?(?:[eE]-?\d+)?)")
_DISABLED = re.compile(
    r"\b(?:it|test|describe|context|suite)\.(?:skip|only|todo)\b|"
    r"\b(?:xit|xdescribe|xtest|xcontext|fit|fdescribe)\s*\(|"
    r"\bpytest\.mark\.(?:skip|skipif|xfail)\b|\bpytest\.(?:skip|xfail)\s*\(|"
    r"@(?:Disabled|Ignore|Ignored)\b|\bt\.Skip(?:Now|f)?\s*\(|"
    r"\bunittest\.(?:skip|skipIf|skipUnless|expectedFailure)\b|"
    r"@(?:skip|skipIf|skipUnless|expectedFailure)\b|\bself\.skipTest\s*\(|#\[ignore\b")
# A config key must be followed directly by an assignment / separator / call paren and a
# number, and must not be an attribute or call argument of an expression (`self.reruns`,
# `len(reruns)`, `min(reruns, 1)`): those are identifiers, not settings. Timeout keys may
# carry any prefix (`actionTimeout`, `defaultCommandTimeout`, `PYTEST_TIMEOUT`).
_RAISE = re.compile(
    r"(?:(?<![\w-])|(?<=--))(?<!self\.)(?<!cls\.)(?<!len\()"
    r"(?P<key>\w*timeout|retries|retry\w*|reruns?|max[-_]?warnings|flaky)"
    r"[\"']?(?:\s*[=:]\s*[\"']?|\s+[\"']?|\()(?P<val>\d[\d_]*(?:\.\d+)?)", re.I)
_RERUN_PLUGIN = re.compile(r"(?<![\w-])-p\s+rerunfailures\b")
_FLOOR = re.compile(
    r"(?P<key>fail[_-]?under|cov-fail-under|lines|branches|functions|statements|"
    r"thresholds?|min(?:imum)?_coverage)[\"']?\W{0,6}(?P<val>\d+(?:\.\d+)?)", re.I)
_CASE = re.compile(
    r"^\s*(?:(?:it|test)\s*(?:\.\w+)?\s*\(|(?:async\s+)?def\s+test_|@Test\b|func\s+Test\w+|"
    r"(?:public\s+)?void\s+test\w*\s*\()")


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip())


def _num(s: str) -> float:
    return float(s.replace("_", ""))


def _tol_of(text: str) -> tuple[str, float] | None:
    m = _TOL.search(text)
    if not m:
        # approximate comparison with the library default tolerance
        return ("approx", 0.0) if re.search(r"\bapprox\s*\(|isclose\s*\(", text) else None
    if m.group("places") is not None:
        return ("places", float(m.group("places")))
    return (m.group("key"), float(m.group("val")))


def _looser_tolerance(old: str, new: str) -> bool:
    o, n = _tol_of(old), _tol_of(new)
    if n is None:
        return False
    if o is None:
        return True  # an exact comparison became approximate
    if o[0] != n[0]:
        return False
    if o[0] in ("places",):  # fewer decimal places == looser
        return n[1] < o[1]
    return n[1] > o[1]


# --- hits ----------------------------------------------------------------------------------
@dataclasses.dataclass
class _Hit:
    rule: str
    file: str
    line: int
    what: str


def _scan_file(f: _File, all_files: list[_File]) -> list[_Hit]:
    hits: list[_Hit] = []
    test = _is_test(f.path)
    cfg = _is_config(f.path)
    added, removed = f.added, f.removed

    if f.status == "deleted" and test:
        all_added = {_norm(x.text) for g in all_files for x in g.added if x.text.strip()}
        body = [_norm(x.text) for x in removed if x.text.strip()]
        moved = bool(body) and sum(b in all_added for b in body) >= 0.9 * len(body)
        if not moved:
            hits.append(_Hit("test-deleted", f.path, 1, "test file deleted"))
        return hits
    if f.status == "deleted":
        return hits

    if test and f.status != "added":
        by_block: dict[int, tuple[list[_Line], list[_Line]]] = {}
        for x in f.lines:
            rem, add = by_block.setdefault(x.block, ([], []))
            (rem if x.kind == "-" else add).append(x)
        added_text = [_norm(x.text) for x in added]
        for rem, add in by_block.values():
            ra = [x for x in rem if _ASSERT.search(x.text) and not _COMMENT.match(x.text)
                  and _norm(x.text) not in added_text]
            aa = [x for x in add if _ASSERT.search(x.text) and not _COMMENT.match(x.text)]
            for r_line, a_line in zip(ra, aa, strict=False):
                if _LOOSE.search(a_line.text) and not _LOOSE.search(r_line.text):
                    hits.append(_Hit("assertion-loosened", f.path, a_line.no,
                                     f"assertion loosened: `{_norm(r_line.text)[:80]}` -> "
                                     f"`{_norm(a_line.text)[:80]}`"))
                elif _looser_tolerance(r_line.text, a_line.text):
                    hits.append(_Hit("assertion-loosened", f.path, a_line.no,
                                     "assertion tolerance widened: "
                                     f"`{_norm(a_line.text)[:80]}`"))
            for r_line in ra[len(aa):]:
                hits.append(_Hit("assertion-removed", f.path, r_line.no,
                                 f"assertion removed: `{_norm(r_line.text)[:80]}`"))

        # removed test cases with no replacement in the same file
        cases_r = [x for x in removed if _CASE.match(x.text)
                   and _norm(x.text) not in [_norm(a.text) for a in added]]
        n_added_cases = sum(1 for x in added if _CASE.match(x.text))
        n_removed_cases = sum(1 for x in removed if _CASE.match(x.text))
        extra = n_removed_cases - n_added_cases
        for x in cases_r[:max(0, extra)]:
            hits.append(_Hit("test-deleted", f.path, x.no,
                             f"test case removed: `{_norm(x.text)[:80]}`"))

    if test:
        removed_text = [_norm(x.text) for x in removed]
        for x in added:
            if _COMMENT.match(x.text):
                continue
            m = _DISABLED.search(x.text)
            if m and _norm(x.text) not in removed_text:
                hits.append(_Hit("test-disabled", f.path, x.no,
                                 f"test disabled/focused: `{m.group(0).strip()}`"))

    if cfg or (test and f.status != "added"):  # new test files: only disabled tests count
        by_block2: dict[int, tuple[list[_Line], list[_Line]]] = {}
        for x in f.lines:
            rem, add = by_block2.setdefault(x.block, ([], []))
            (rem if x.kind == "-" else add).append(x)
        for rem, add in by_block2.values():
            hits += _threshold_hits(f.path, rem, add, floors=cfg)
    return hits


_DEP_LINE = re.compile(
    r'^\s*"[^"]+"\s*:\s*"(?:[\^~<>=]*\d[\w.\-+*]*|workspace:.*|npm:.*)"\s*,?\s*$')


def _pairs(lines: list[_Line], rx: re.Pattern[str]) -> list[tuple[str, float, _Line]]:
    out = []
    for x in lines:
        if _COMMENT.match(x.text) or (x.dep and _DEP_LINE.match(x.text)):  # version pins
            continue
        for m in rx.finditer(x.text):
            out.append((m.group("key").lower().replace("-", "_"), _num(m.group("val")), x))
    return out


def _threshold_hits(path: str, rem: list[_Line], add: list[_Line], *, floors: bool
                    ) -> list[_Hit]:
    hits: list[_Hit] = []
    if floors and not any(_RERUN_PLUGIN.search(x.text) for x in rem):  # config files only
        for x in add:
            if not _COMMENT.match(x.text) and _RERUN_PLUGIN.search(x.text):
                hits.append(_Hit("threshold-raised", path, x.no,
                                 f"retries added: `{_norm(x.text)[:80]}`"))
    specs = [(_RAISE, +1)] + ([(_FLOOR, -1)] if floors else [])
    for rx, direction in specs:
        old = _pairs(rem, rx)
        new = _pairs(add, rx)
        used: set[int] = set()
        for key, val, line in new:
            idx = next((i for i, (k, _v, _l) in enumerate(old) if k == key and i not in used),
                       None)
            if idx is None:
                if direction > 0 and val > 0 and key in ("reruns", "rerun", "retrytimes"):
                    hits.append(_Hit("threshold-raised", path, line.no,
                                     f"retries added: `{_norm(line.text)[:80]}`"))
                continue
            used.add(idx)
            ov = old[idx][1]
            if (val - ov) * direction > 0:
                word = "raised" if direction > 0 else "lowered"
                hits.append(_Hit("threshold-raised", path, line.no,
                                 f"`{key}` {word} {ov:g} -> {val:g}"))
    return hits


def _snapshot_hits(files: list[_File]) -> list[_Hit]:
    # a pure addition to an existing snapshot/fixture (no removed lines) is not a rewrite
    snaps = [f for f in files if _is_snapshot(f.path) and f.status != "added"
             and (f.status == "deleted" or f.removed)]
    if not snaps or any(_is_source(f.path) for f in files):
        return []
    return [_Hit("snapshot-rewritten", f.path, max(1, f.lines[0].no) if f.lines else 1,
                 f"snapshot/golden file {f.status} with no source change")
            for f in snaps]


_WAIVE = re.compile(r"waive\s+green-but-wrong\s*:\s*([\w-]+)\s+(\S+?):(\d+)", re.I)
_RULE_TAG = re.compile(r"\[" + TAG + r":([\w-]+)\]")


def _norm_path(p: str) -> str:
    p = p.strip().strip("`'\"")
    while p.startswith("./"):
        p = p[2:]
    return p


def parse_waivers(notes: Iterable[str]) -> set[tuple[str, str, int]]:
    """`(rule, file, line)` triples from lead/owner resume notes containing
    `waive green-but-wrong: <rule> <file>:<line>` (several per note are fine)."""
    out: set[tuple[str, str, int]] = set()
    for note in notes:
        for m in _WAIVE.finditer(str(note or "")):
            out.add((m.group(1).lower(), _norm_path(m.group(2)), int(m.group(3))))
    return out


def _finding_key(f: dict[str, Any]) -> tuple[str, str, int] | None:
    m = _RULE_TAG.search(str(f.get("summary", "")))
    if not m:
        return None
    return (m.group(1), _norm_path(str(f.get("file", ""))), int(f.get("line") or 0))


def scan(diff_text: str, brief: str = "",
         waivers: set[tuple[str, str, int]] | None = None,
         waived_out: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Findings (lane._REVIEW_SCHEMA shape) for weakened tests in `diff_text`.

    `waivers` (from `parse_waivers`) clear findings whose `(rule, file, line)` equals the
    reported, collapsed finding's; a waiver clears exactly that one finding (including any
    "+N more in this file" it stands for) and nothing else. Cleared findings are appended
    to `waived_out` when given, so the caller can record them.

    Blocking hits: severity "high", pillar "correctness". A rule the brief explicitly asks
    for becomes severity "low", pillar "advisory", summary prefixed "informational".
    Pure additions (new tests, new assertions, new snapshot files) yield no findings."""
    files = _parse(diff_text)
    hits: list[_Hit] = []
    for f in files:
        hits += _scan_file(f, files)
    hits += _snapshot_hits(files)
    exempt = exempt_rules(brief)

    out: list[dict[str, Any]] = []
    seen: dict[tuple[str, str], int] = {}
    for h in hits:  # collapse to one finding per (rule, file); count the rest
        key = (h.rule, h.file)
        if key in seen:
            out[seen[key]]["_more"] += 1
            continue
        seen[key] = len(out)
        informational = h.rule in exempt
        out.append({
            "severity": "low" if informational else "high",
            "pillar": "advisory" if informational else "correctness",
            "summary": ("informational (the brief asks for it): " if informational else "")
            + f"[{TAG}:{h.rule}] {h.what}",
            # deterministic + in the diff: the worker fixes it unattended (review_actions
            # still demands high/correctness and a file in the diff before honouring it)
            "action": "no-op" if informational else "auto-fix",
            "file": h.file, "line": h.line, "_more": 0})
    for fnd in out:
        more = fnd.pop("_more")
        if more:
            fnd["summary"] += f" (+{more} more in this file)"
    if waivers:
        kept: list[dict[str, Any]] = []
        for fnd in out:
            if _finding_key(fnd) in waivers:
                if waived_out is not None:
                    waived_out.append(fnd)
            else:
                kept.append(fnd)
        out = kept
    return out


def is_blocking(finding: dict[str, Any]) -> bool:
    return f"[{TAG}:" in str(finding.get("summary", "")) and finding.get("severity") == "high"


def apply(outcome: Any, diff_text: str, brief: str = "",
          waivers: set[tuple[str, str, int]] | None = None,
          waived_out: list[dict[str, Any]] | None = None) -> Any:
    """Merge deterministic hits into a `lane.ReviewOutcome` (returns a new one).

    Only a `reviewed` outcome is touched. Blocking hits go first; an `approve` becomes
    `fix` (a `reject` stays `reject`); informational hits are appended and never change
    the verdict. Waived findings (see `scan`) are dropped from both deterministic hits and
    model findings (matched by `_finding_key`); if waiving model findings leaves a `fix`
    outcome with no `high` or `med` findings, the verdict downgrades to `approve` (a
    `reject` never changes). If there are no hits and nothing was waived from the model
    findings, `outcome` is returned unchanged."""
    if getattr(outcome, "outcome", None) != "reviewed":
        return outcome
    hits = scan(diff_text, brief, waivers, waived_out)
    model_findings = list(outcome.findings or [])
    model_waived = False
    if waivers:
        kept_model: list[Any] = []
        for f in model_findings:
            if isinstance(f, dict) and _finding_key(f) in waivers:
                model_waived = True
                if waived_out is not None:
                    waived_out.append(f)
            else:
                kept_model.append(f)
    else:
        kept_model = model_findings
    if not hits and not model_waived:
        return outcome
    blocking = [h for h in hits if h["severity"] == "high"]
    info = [h for h in hits if h["severity"] != "high"]
    findings = blocking + kept_model + info
    verdict = outcome.verdict
    if blocking and verdict == "approve":
        verdict = "fix"
    elif (model_waived and verdict == "fix"
          and not any(isinstance(f, dict) and f.get("severity") in ("high", "med")
                      for f in findings)):
        verdict = "approve"
    merged = copy.copy(outcome)
    merged.verdict = verdict
    merged.findings = findings
    return merged
