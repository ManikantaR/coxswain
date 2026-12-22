"""Post-ship CI watch + flake triage (DESIGN-V35 extension).

Encodes the ci-flake-triage protocol (previously run by hand every PR tonight)
directly into the loop: after `ship()` opens a PR, poll its GitHub Actions checks;
classify a red check as a known-flake signature (safe to rerun) or a real-looking
failure (escalate to the human, never silently retried into the ground).

Never invents a merge decision — this only decides whether the PR is worth
presenting to the human as pr_ready, or should stay in a working state a bit
longer while a flake clears.
"""

from __future__ import annotations

import json
import re
import subprocess
import time

import ci_quarantine
import sandbox

# Confirmed tonight (real MoneyPulse CI runs), not guessed: a hook-timeout in one
# e2e spec file cascades into unrelated 401/403s in NEXT tests in that file, and a
# DIFFERENT spec file fails on each rerun — the tell that distinguishes this from a
# real regression, which fails the same file deterministically every time.
_FLAKE_SIGNATURES = [
    re.compile(r"Hook timed out in \d+ms"),
    re.compile(r'Invalid value "undefined" for header "Cookie"'),
    re.compile(r"error connecting to results-receiver\.actions\.githubusercontent\.com"),
    re.compile(r"RequestError \[HttpError\]"),
]

# A variant of the same family, seen on #118's and #122's first CI runs: a shared
# beforeAll (register+login) silently yields empty cookies, so EVERY OTHER test in
# that e2e file gets a 401 it shouldn't. One or two 401s can be a real bug; a whole
# file cascading is the tell. Count-based, not a bare presence check, specifically
# so a single genuine auth regression doesn't get silently retried away.
_AUTH_CASCADE_PATTERN = re.compile(r'expected 200 "OK", got 40[13] "(Unauthorized|Forbidden)"')
_AUTH_CASCADE_MIN_COUNT = 3

_POLL_INTERVAL_S = 15
_MAX_WAIT_S = 600  # 10 min — CI here has run up to ~5 min for Docker Build alone
_MAX_RERUNS = 1  # per head SHA: never silently rerun more than once


def _run(args: list[str], cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True)


def repo_slug(repo_path) -> str | None:
    """'owner/repo' from the origin remote, or None (e.g. a local scratch repo)."""
    r = _run(["git", "remote", "get-url", "origin"], cwd=str(repo_path))
    m = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?$", r.stdout.strip())
    return m.group(1) if m else None


def _checks(pr_number: str, repo_slug: str) -> list[dict]:
    r = _run(["gh", "pr", "checks", pr_number, "-R", repo_slug, "--json",
             "name,state,link,bucket"])
    if r.returncode != 0:
        return []
    import json
    try:
        return json.loads(r.stdout)
    except (json.JSONDecodeError, ValueError):
        return []


def pr_conflicting(pr_number: str, slug: str) -> bool:
    """True when GitHub reports the PR as conflicting (mergeable=CONFLICTING or
    mergeStateStatus=DIRTY). Any gh or JSON error returns False."""
    try:
        r = _run(["gh", "pr", "view", str(pr_number), "-R", slug, "--json",
                  "mergeable,mergeStateStatus"])
    except OSError:
        return False
    if r.returncode != 0:
        return False
    try:
        data = json.loads(r.stdout)
    except (json.JSONDecodeError, ValueError, TypeError):
        return False
    if not isinstance(data, dict):
        return False
    return data.get("mergeable") == "CONFLICTING" or data.get("mergeStateStatus") == "DIRTY"


def _wait_for_resolution(pr_number: str, repo_slug: str,
                         detect_conflict: bool = True) -> list[dict]:
    """Poll until nothing is pending, or _MAX_WAIT_S elapses (returns whatever the
    last poll saw — an unresolved 'pending' check after the timeout is treated the
    same as a failure by the caller, so it never hangs pr_ready indefinitely)."""
    deadline = time.time() + _MAX_WAIT_S
    checks = _checks(pr_number, repo_slug)
    while time.time() < deadline:
        if checks and all(c.get("bucket") != "pending" for c in checks):
            return checks
        if detect_conflict and not checks and pr_conflicting(pr_number, repo_slug):
            return []
        time.sleep(_POLL_INTERVAL_S)
        checks = _checks(pr_number, repo_slug)
    return checks


_RERUN_START_WAIT_S = 90


def _wait_for_rerun_start(pr_number: str, repo_slug: str) -> bool:
    """After `gh run rerun`, GitHub takes a moment to re-queue the checks; polling
    straight away would see the stale all-fail result of the first attempt. Wait until
    a check is pending (or nothing fails any more), bounded by _RERUN_START_WAIT_S.
    Returns False when the deadline passes with the stale fail still showing: the rerun
    never visibly started, so the next poll must not be read as the rerun's result."""
    deadline = time.time() + _RERUN_START_WAIT_S
    while time.time() < deadline:
        checks = _checks(pr_number, repo_slug)
        if checks and (any(c.get("bucket") == "pending" for c in checks)
                       or not any(c.get("bucket") == "fail" for c in checks)):
            return True
        time.sleep(_POLL_INTERVAL_S)
    return False


def _run_id_from_link(link: str) -> str | None:
    m = re.search(r"/actions/runs/(\d+)", link or "")
    return m.group(1) if m else None


_LOG_FETCH_RETRIES = 3
_LOG_FETCH_RETRY_DELAY_S = 5


def _fetch_run_logs(repo_slug: str, run_id: str) -> bytes | None:
    """The logs API can 404/empty-fail for a few seconds right after a job
    completes (archive not yet assembled) — confirmed 2026-07-26: a real,
    known auth-cascade flake (10 matches, well over threshold) got escalated
    to needs_human because this fetch failed once and the caller silently
    treated that the same as 'not a flake'. Retry before giving up."""
    for attempt in range(_LOG_FETCH_RETRIES):
        r = subprocess.run(
            ["gh", "api", f"repos/{repo_slug}/actions/runs/{run_id}/logs"],
            capture_output=True,
        )
        if r.returncode == 0 and r.stdout:
            return r.stdout
        if attempt < _LOG_FETCH_RETRIES - 1:
            time.sleep(_LOG_FETCH_RETRY_DELAY_S)
    return None


def _job_log_text(repo_slug: str, run_id: str) -> str | None:
    # `gh api .../logs` returns a ZIP archive of every job's log, not text — must be
    # unzipped in memory before matching. Fetching with text=True here would crash
    # decoding the binary payload as UTF-8 (confirmed: this silently broke every
    # flake check until caught here).
    stdout = _fetch_run_logs(repo_slug, run_id)
    if stdout is None:
        return None
    import io
    import zipfile
    try:
        with zipfile.ZipFile(io.BytesIO(stdout)) as zf:
            return "\n".join(
                zf.read(name).decode("utf-8", errors="replace")
                for name in zf.namelist()
            )
    except zipfile.BadZipFile:
        return None


def _text_matches_flake(text: str) -> bool:
    if any(sig.search(text) for sig in _FLAKE_SIGNATURES):
        return True
    return len(_AUTH_CASCADE_PATTERN.findall(text)) >= _AUTH_CASCADE_MIN_COUNT


def _job_log_matches_flake(repo_slug: str, run_id: str) -> bool:
    text = _job_log_text(repo_slug, run_id)
    return text is not None and _text_matches_flake(text)


def _head_sha(pr_number: str, slug: str) -> str:
    """Head commit of the PR (the rerun allowance is per head SHA). '' when unknown."""
    try:
        r = _run(["gh", "pr", "view", str(pr_number), "-R", slug, "--json", "headRefOid"])
        if r.returncode != 0:
            return ""
        data = json.loads(r.stdout)
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return ""
    sha = data.get("headRefOid") if isinstance(data, dict) else None
    return sha if isinstance(sha, str) else ""


def _quarantine(slug: str, first: dict, flaky_ids: set[str], run_links: list[str]) -> list[str]:
    """Open/update one quarantine issue per flaky test id. Best effort: a gh failure
    never changes the CI outcome. Returns the issue URLs."""
    urls: list[str] = []
    for tid in sorted(flaky_ids):
        try:
            issue = ci_quarantine.upsert_issue(
                slug, tid, first["sigs"].get(tid, ""), first["links"] + run_links)
            urls.append(issue["url"])
        except Exception as e:  # noqa: BLE001
            print(f"ci-quarantine: issue for a flaky test failed: {type(e).__name__}")
    return urls


def _diff_files(wt) -> list[str]:
    """Files the PR's own diff changes (`git diff --name-only <base>...HEAD`)."""
    import gate
    base = gate._base_ref(wt)
    r = sandbox.run_in_worktree(["git", "diff", "--name-only", f"{base}...HEAD"], wt)
    return [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]


_SRC_PATH = re.compile(
    r"(?<![\w@.\-/])((?:\./|/)?(?:[\w@\-][\w@.\-]*/)*[\w@\-][\w@.\-]*"
    r"\.(?:tsx?|jsx?|mjs|cjs|py))(?![\w])")
_VENDOR_DIRS = ("node_modules/", "site-packages/", "dist-packages/")
_TIMEOUT_CONTEXT = 5  # log lines around a flake/timeout line searched for a file path
_FAIL_WINDOW = 12     # same window extract_failures uses for a failure's own lines


def _norm_path(p: str) -> str:
    p = p.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _paths_in(text: str) -> set[str]:
    out = set()
    for m in _SRC_PATH.finditer(text):
        p = _norm_path(m.group(1))
        if p and not any(v in p for v in _VENDOR_DIRS):
            out.add(p)
    return out


def _failing_files(text: str, failures) -> set[str]:
    """Source/spec files the failing tests live in: paths in the failure ids and
    signatures, in the lines of each failure block, and in the lines around a
    known timeout/flake line (stack frames `at x (path:1:2)`, `path:12`, `path::test`)."""
    files: set[str] = set()
    for f in failures:
        files |= _paths_in(f.test_id)
        files |= _paths_in(f.signature)
    lines = ci_quarantine._ANSI.sub("", text or "").splitlines()
    lines = [ci_quarantine._LOG_TS.sub("", ln) for ln in lines]
    for i, ln in enumerate(lines):
        if ci_quarantine._FAIL_HEADER.match(ln):
            files |= _paths_in("\n".join(lines[i:i + _FAIL_WINDOW]))
        elif any(sig.search(ln) for sig in _FLAKE_SIGNATURES):
            lo = max(0, i - _TIMEOUT_CONTEXT)
            files |= _paths_in("\n".join(lines[lo:i + _TIMEOUT_CONTEXT + 1]))
    return files


def _same_file(a: str, b: str) -> bool:
    a, b = _norm_path(a), _norm_path(b)
    return a == b or a.endswith("/" + b) or b.endswith("/" + a)


_TOUCHES_TESTS_MSG = ("ci-red and this PR's own diff touches e2e/test files and the "
                      "failing test file could not be identified — not auto-retrying "
                      "a change that could plausibly be a real regression in that area")


def _guard_decision(diff_files: list[str], failing_files: set[str]) -> tuple[bool, str]:
    """(rerun allowed, reason). The reason is '' when nothing needs explaining.
    A failing file that the PR itself changed could be a real regression, so it
    blocks the rerun; a failure in a file the PR did not touch is the known flake."""
    if failing_files:
        for d in sorted(diff_files):
            if any(_same_file(d, f) for f in failing_files):
                return (False, f"blocked: failing file in diff: {_norm_path(d)}")
        return (True, "rerun_allowed: failing file not in diff")
    if any("e2e" in ln or "/test/" in ln for ln in diff_files):
        return (False, "blocked: no failing file identified and the diff touches tests")
    return (True, "")


def watch_and_triage(pr_url: str, repo_slug: str, wt,
                     detect_conflict: bool = True, on_event=None) -> tuple[str, str]:
    """Returns (outcome, detail).

    outcome: 'green' | 'flaky-cleared' | 'conflict' | 'needs_human'.
    detect_conflict=False skips the conflict early-exit during polling (used right
    after our own rebase push, when GitHub may still report stale DIRTY
    mergeability), then checks pr_conflicting once after the poll loop ends if
    no checks appeared and returns ('conflict', 'pr-conflicting-after-rebase').
    on_event(name, data), if given, is called with the rerun-guard reason.
    """
    pr_number = pr_url.rstrip("/").rsplit("/", 1)[-1]
    reruns: dict[str, int] = {}  # head sha -> reruns done (cap: _MAX_RERUNS)
    first: dict | None = None  # what the first red of the current head sha looked like
    last_sha = ""
    while True:
        checks = _wait_for_resolution(pr_number, repo_slug, detect_conflict)
        if not checks:
            if detect_conflict and pr_conflicting(pr_number, repo_slug):
                return ("conflict", "pr-conflicting")
            elif not detect_conflict and pr_conflicting(pr_number, repo_slug):
                return ("conflict", "pr-conflicting-after-rebase")
            return ("needs_human", "ci-checks-unavailable")
        failing = [c for c in checks if c.get("bucket") == "fail"]
        sha = _head_sha(pr_number, repo_slug) if (failing or first) else ""
        if not sha:
            sha = last_sha  # lookup failed: keep counting against the last known head
        else:
            last_sha = sha
        if first is not None and first["sha"] != sha:
            first = None  # head moved: a new SHA starts over
        if not failing:
            if first is not None and reruns.get(sha, 0):
                # the failed tests passed on the single rerun of the same SHA
                ids = set(first["sigs"])
                if ci_quarantine.classify(ids, set(), first["text"]) == "flaky":
                    urls = _quarantine(repo_slug, first, ids, [])
                    if urls:
                        return ("flaky-cleared", "flaky test(s) passed on rerun; "
                                "quarantine proposed: " + ", ".join(urls))
            return ("green", "all checks passed")
        names = ", ".join(c["name"] for c in failing)
        run_ids = {_run_id_from_link(c.get("link", "")) for c in failing}
        run_ids.discard(None)
        links = [c["link"] for c in failing if c.get("link")]
        if reruns.get(sha, 0) >= _MAX_RERUNS:
            detail = f"ci-red after {reruns.get(sha, 0)} rerun(s): {names}"
            if first is not None:
                texts = [_job_log_text(repo_slug, rid) or "" for rid in run_ids if rid]
                text2 = "\n".join(texts)
                ids2 = {f.test_id for f in ci_quarantine.extract_failures(text2)}
                combined = first["text"] + "\n" + text2
                if ids2 and ci_quarantine.classify(set(first["sigs"]), ids2,
                                                   combined) == "flaky":
                    flaky = ci_quarantine.flaky_test_ids(set(first["sigs"]), ids2, combined)
                    urls = _quarantine(repo_slug, first, flaky, links)
                    if urls:
                        detail += " (known timeout, quarantine proposed: " + ", ".join(urls) + ")"
            return ("needs_human", detail)
        if not sha:
            return ("needs_human", "ci-red and the head SHA is unknown: not rerunning "
                                   "without knowing whether this SHA was already rerun")
        text = "\n".join(_job_log_text(repo_slug, rid) or "" for rid in run_ids if rid)
        failures = ci_quarantine.extract_failures(text)
        if not _text_matches_flake(text):
            # only a known flake signature earns an automatic rerun; a failing test
            # with an extractable id but no known signature is a real failure
            return ("needs_human", "ci-red, does not match a known flake signature: "
                                   + names)
        # A PR that edits the failing file could have caused the failure; one that
        # only touches other files did not (the hook timeout in an untouched spec).
        allowed, reason = _guard_decision(_diff_files(wt), _failing_files(text, failures))
        if reason and on_event is not None:
            try:
                on_event("ci-rerun-guard", {"sha": sha, "reason": reason})
            except Exception as e:  # noqa: BLE001 - reporting never changes the outcome
                print(f"ci-triage: on_event failed: {type(e).__name__}")
        if not allowed:
            if reason.startswith("blocked: failing file in diff"):
                return ("needs_human", "ci-red and a failing test file is in this PR's "
                                       "own diff — not auto-retrying a possible real "
                                       f"regression ({reason})")
            return ("needs_human", _TOUCHES_TESTS_MSG)
        first = {"sha": sha, "text": text, "links": links,
                 "sigs": {f.test_id: f.signature for f in failures}}
        for rid in run_ids:
            if rid:
                _run(["gh", "run", "rerun", rid, "--failed", "-R", repo_slug])
        reruns[sha] = reruns.get(sha, 0) + 1
        if not _wait_for_rerun_start(pr_number, repo_slug):
            return ("needs_human", "rerun-not-started: " + names)
