"""Flaky-test quarantine (instead of rerunning CI again and again).

When a red CI check turns out to be a flaky *test* (not an infra failure) coxd opens -
or updates - ONE quarantine issue per test id in the target repo, with an owner and a
14-day expiry, and proposes a line for the repo's `.ci/quarantine.txt`.

Hard rules (see docs/DECISIONS.md D27 boundaries):
  - coxd NEVER writes `.ci/quarantine.txt`. The line is only *proposed* (inside the issue
    body); CI honours only entries that were merged through a normal reviewed PR.
  - infra failures (runner lost, service container, registry/network, disk) are never
    quarantined - they keep the single-rerun handling in ci_triage.
  - issue text carries only a trimmed, redacted failure signature - never the log.
  - expired entries are never silently kept: the board flags them and the issue gets
    exactly one comment.

`classify` / `extract_failures` / `redact` / the body builders are pure (no I/O).
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

LABEL = "flaky-quarantine"
LABEL_COLOR = "fbca04"
QUARANTINE_FILE = ".ci/quarantine.txt"
EXPIRY_DAYS = 14

_SIG_MAX_LINES = 8
_SIG_MAX_LINE_CHARS = 200
_SIG_MAX_CHARS = 1024
_MAX_RUN_LINKS = 20
_TEST_ID_MAX = 200

# --- classification -------------------------------------------------------------------
# Infra failures: never quarantined, keep the existing single-rerun handling.
_INFRA_SIGNATURES = [
    re.compile(r"The runner has received a shutdown signal", re.I),
    re.compile(r"runner .{0,40}(lost|unreachable)|lost communication with the (server|runner)",
               re.I),
    re.compile(r"The self-hosted runner: .{0,60} lost", re.I),
    re.compile(r"service container|Failed to initialize container|Initialize containers", re.I),
    re.compile(r"error connecting to results-receiver\.actions\.githubusercontent\.com"),
    re.compile(r"RequestError \[HttpError\]"),
    re.compile(r"toomanyrequests|failed to pull image|manifest unknown|"
               r"error pulling image|TLS handshake timeout|"
               r"(registry|ghcr\.io|docker\.io).{0,60}(timeout|unavailable|503|502|EOF)",
               re.I),
    re.compile(r"getaddrinfo (EAI_AGAIN|ENOTFOUND)|Temporary failure in name resolution|"
               r"ECONNRESET|Could not resolve host", re.I),
    re.compile(r"No space left on device|ENOSPC", re.I),
]

# Known per-test timeout signatures (the test itself timed out, not the runner).
_TIMEOUT_SIGNATURES = [
    re.compile(r"Hook timed out in \d+ms"),
    re.compile(r"Test timed out in \d+ms"),
    re.compile(r"Timeout of \d+ms exceeded"),
    re.compile(r"Test timeout of \d+ms exceeded"),
    re.compile(r"Failed: Timeout >\d+(\.\d+)?s"),
    re.compile(r"\+{3,} Timeout \+{3,}"),
]

# Failure headers: vitest/jest-style `FAIL  path > suite > name`, pytest `FAILED path::name`.
_FAIL_HEADER = re.compile(
    r"^\s*(?:FAIL|FAILED|✗|×|✘)\s+(?P<id>\S.*?)\s*$")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_LOG_TS = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z\s?")
_SAFE_ID = re.compile(r"[^\w./:\[\]()<>=,#@ \-]")


@dataclass(frozen=True)
class Failure:
    test_id: str
    signature: str  # trimmed + redacted; safe to put in an issue
    timed_out: bool


def infra_signature(log_text: str) -> bool:
    return any(p.search(log_text or "") for p in _INFRA_SIGNATURES)


def _clean_id(raw: str) -> str:
    tid = raw.strip()
    # pytest: "path::test - AssertionError: boom" ; vitest: "path > a > b 12ms"
    tid = re.split(r"\s+-\s+(?=\S)", tid, maxsplit=1)[0]
    tid = re.sub(r"\s+\d+(\.\d+)?m?s$", "", tid)
    tid = _SAFE_ID.sub("", tid)
    tid = re.sub(r"\s+", " ", tid).strip()
    return tid[:_TEST_ID_MAX]


# Redaction: tokens, auth headers, credentialed URLs, emails, key=value secrets, long blobs.
_REDACTIONS = [
    (re.compile(r"(?i)authorization\s*[:=].*"), "Authorization: [redacted]"),
    (re.compile(r"(?i)\bbearer\s+\S+"), "Bearer [redacted]"),
    (re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/=]{8,}"), "Basic [redacted]"),
    (re.compile(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{6,}"), "[redacted-token]"),
    (re.compile(r"\b(?:sk|pk|xox[abprs]|AKIA|ASIA|AIza)[-_A-Za-z0-9]{12,}"), "[redacted-token]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"), "[redacted-jwt]"),
    (re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/@:]+:[^\s/@]*@"), "scheme://[redacted]@"),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), "[redacted-email]"),
    (re.compile(r"(?i)\b([\w-]*(?:token|secret|passw(?:or)?d|api[_-]?key|cookie)[\w-]*)"
                r"\s*[:=]\s*\S+"), r"\1=[redacted]"),
    (re.compile(r"\b[A-Za-z0-9+/_-]{32,}={0,2}"), "[redacted-blob]"),
]


def redact(text: str) -> str:
    for pat, rep in _REDACTIONS:
        text = pat.sub(rep, text)
    return text


def _neutralize(text: str) -> str:
    """Make text inert inside a fenced code block of an issue body."""
    return text.replace("```", "'''").replace("<!--", "<!- -").replace("-->", "- ->")


def _trim_signature(lines: list[str]) -> str:
    out: list[str] = []
    total = 0
    for ln in lines:
        ln = _LOG_TS.sub("", _ANSI.sub("", ln)).rstrip()
        if not ln.strip():
            continue
        ln = _neutralize(redact(ln))[:_SIG_MAX_LINE_CHARS]
        if len(out) >= _SIG_MAX_LINES or total + len(ln) + 1 > _SIG_MAX_CHARS:
            break
        out.append(ln)
        total += len(ln) + 1
    return "\n".join(out)


def extract_failures(log_text: str) -> list[Failure]:
    """Failing tests in a CI log: test id + a short redacted signature (first failing
    lines only, never the whole log). De-duplicated by test id, in first-seen order."""
    lines = _ANSI.sub("", log_text or "").splitlines()
    heads: list[tuple[int, str]] = []
    for i, raw in enumerate(lines):
        m = _FAIL_HEADER.match(_LOG_TS.sub("", raw))
        if not m:
            continue
        tid = _clean_id(m.group("id"))
        if tid:
            heads.append((i, tid))
    found: dict[str, Failure] = {}
    for n, (i, tid) in enumerate(heads):
        end = heads[n + 1][0] if n + 1 < len(heads) else len(lines)
        window = lines[i:min(end, i + 12)]
        timed_out = any(p.search(ln) for ln in window for p in _TIMEOUT_SIGNATURES)
        # pytest puts the reason on the FAILED line itself ("path::t - Err: msg")
        sig = _trim_signature(window)
        prev = found.get(tid)
        if prev is None:
            found[tid] = Failure(tid, sig, timed_out)
        elif timed_out and not prev.timed_out:
            found[tid] = Failure(tid, prev.signature, True)
    return list(found.values())


def timeout_test_ids(log_text: str) -> set[str]:
    return {f.test_id for f in extract_failures(log_text) if f.timed_out}


def flaky_test_ids(first_fail: set[str], rerun_result: set[str] | None,
                   log_text: str) -> set[str]:
    """The failing tests that count as flaky: they passed on the single rerun of the same
    head SHA, or their failure matches a known per-test timeout signature."""
    timeouts = timeout_test_ids(log_text)
    out = set()
    for tid in first_fail:
        passed_on_rerun = rerun_result is not None and tid not in rerun_result
        if passed_on_rerun or tid in timeouts:
            out.add(tid)
    return out


def classify(first_fail: set[str] | list[str], rerun_result: set[str] | list[str] | None,
             log_text: str) -> str:
    """'flaky' | 'infra' | 'real'. Pure.

    first_fail    test ids that failed on the first run of the head SHA
    rerun_result  test ids that failed on the single rerun of the same SHA; an empty set
                  means the rerun passed; None means no rerun has happened
    log_text      failing-run log text (used for infra / timeout signatures)

    infra  : an infra signature is present - not quarantined, existing rerun handling
    flaky  : every failing test either passed on the rerun or matches a timeout signature
    real   : any test failed again (fails twice), or nothing identifies a test at all
    """
    if infra_signature(log_text):
        return "infra"
    first = set(first_fail or ())
    if not first:
        return "real"
    rerun = None if rerun_result is None else set(rerun_result)
    flaky = flaky_test_ids(first, rerun, log_text)
    return "flaky" if flaky == first else "real"


# --- GitHub plumbing -------------------------------------------------------------------

def _gh(args: list[str], input_text: str | None = None) -> tuple[int, str]:
    r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60,
                       input=input_text)
    return r.returncode, r.stdout


_labels_ready: set[str] = set()
_expiry_commented: set[tuple[str, str, str]] = set()
_RUN_LINK = re.compile(r"^https://github\.com/[\w.-]+/[\w.-]+/actions/runs/\d+(?:/job/\d+)?$")


def _marker(test_id: str) -> str:
    return f"<!-- coxd-quarantine:{hashlib.sha1(test_id.encode()).hexdigest()[:16]} -->"


def propose_entry(test_id: str, issue_url: str, expiry: date | str) -> str:
    """One line for `.ci/quarantine.txt`: `<test id> <issue url> <YYYY-MM-DD>`."""
    return f"{test_id} {issue_url} {expiry}"


def parse_entry(line: str) -> tuple[str, str, str] | None:
    """(test_id, issue_url, expiry) from a quarantine-file line, or None for blank/comment."""
    s = line.strip()
    if not s or s.startswith("#"):
        return None
    parts = s.rsplit(None, 2)
    if len(parts) != 3:
        return None
    return parts[0], parts[1], parts[2]


def _owner_of(slug: str) -> str:
    return "@" + slug.split("/", 1)[0]


def _body(test_id: str, signature: str, first_seen: str, last_seen: str, expiry: str,
          run_links: list[str], owner: str, issue_url: str | None) -> str:
    runs = "\n".join(f"- {u}" for u in run_links[-_MAX_RUN_LINKS:]) or "- (none)"
    entry = propose_entry(test_id, issue_url or "<this issue's URL>", expiry)
    return (
        f"{_marker(test_id)}\n"
        f"Flaky test quarantine, opened by coxd.\n\n"
        f"- **Test id:** `{test_id}`\n"
        f"- **Owner:** {owner}\n"
        f"- **First seen:** {first_seen}\n"
        f"- **Last seen:** {last_seen}\n"
        f"- **Expiry:** {expiry}\n\n"
        f"**Failure signature** (trimmed):\n```\n{signature or '(none captured)'}\n```\n\n"
        f"**Runs:**\n{runs}\n\n"
        f"**Proposed change** to `{QUARANTINE_FILE}` - to be merged through a normal "
        f"reviewed PR (coxd never edits this file; CI skips only reviewed entries):\n"
        f"```\n{entry}\n```\n"
        f"After the expiry the entry must be fixed or removed; the board flags it.\n"
    )


def _field(body: str, name: str) -> str | None:
    m = re.search(rf"\*\*{name}:\*\*\s*(\S+)", body)
    return m.group(1) if m else None


def _existing_runs(body: str) -> list[str]:
    m = re.search(r"\*\*Runs:\*\*\n((?:- .*\n?)+)", body)
    if not m:
        return []
    return [ln[2:].strip() for ln in m.group(1).splitlines()
            if _RUN_LINK.match(ln[2:].strip())]


def _ensure_label(slug: str) -> None:
    if slug in _labels_ready:
        return
    rc, _ = _gh(["label", "create", LABEL, "-R", slug, "--force", "--color", LABEL_COLOR,
                 "--description", "Flaky test quarantined by coxd (owner + expiry)"])
    if rc == 0:
        _labels_ready.add(slug)


def _find_open_issue(slug: str, test_id: str) -> dict | None:
    rc, out = _gh(["issue", "list", "-R", slug, "--label", LABEL, "--state", "open",
                   "--limit", "200", "--json", "number,url,body"])
    if rc != 0:
        raise RuntimeError("gh issue list failed")
    marker = _marker(test_id)
    for issue in json.loads(out or "[]"):
        if isinstance(issue, dict) and marker in (issue.get("body") or ""):
            return issue
    return None


def upsert_issue(slug: str, test_id: str, signature: str, run_links: list[str],
                 owner: str | None = None, now: datetime | None = None) -> dict:
    """Open the quarantine issue for `test_id`, or update the open one (deduplicated by
    test id): last-seen and run links move forward, first-seen and expiry are kept.
    Returns {"url", "number", "created", "expiry", "entry"}. Raises RuntimeError on a gh
    failure (callers treat quarantine as best-effort)."""
    now = now or datetime.now(UTC)
    today = now.date().isoformat()
    test_id = _clean_id(test_id)
    if not test_id:
        raise ValueError("empty test id")
    signature = _trim_signature(signature.splitlines())  # defence in depth
    links = list(dict.fromkeys(u for u in run_links if _RUN_LINK.match(u or "")))
    owner = owner or _owner_of(slug)
    _ensure_label(slug)
    existing = _find_open_issue(slug, test_id)
    if existing:
        body = existing.get("body") or ""
        runs = _existing_runs(body)
        runs += [u for u in links if u not in runs]
        expiry = _field(body, "Expiry") or (now.date() + timedelta(days=EXPIRY_DAYS)).isoformat()
        new = _body(test_id, signature, _field(body, "First seen") or today, today, expiry,
                    runs, _field_owner(body) or owner, existing["url"])
        rc, _ = _gh(["issue", "edit", str(existing["number"]), "-R", slug, "--body", new])
        if rc != 0:
            raise RuntimeError("gh issue edit failed")
        return {"url": existing["url"], "number": existing["number"], "created": False,
                "expiry": expiry, "entry": propose_entry(test_id, existing["url"], expiry)}
    expiry = (now.date() + timedelta(days=EXPIRY_DAYS)).isoformat()
    title = f"Flaky test quarantine: {test_id}"[:120]
    rc, out = _gh(["issue", "create", "-R", slug, "--title", title, "--label", LABEL,
                   "--body", _body(test_id, signature, today, today, expiry, links, owner,
                                   None)])
    if rc != 0:
        raise RuntimeError("gh issue create failed")
    url = out.strip().splitlines()[-1] if out.strip() else ""
    m = re.search(r"/issues/(\d+)$", url)
    if not m:
        raise RuntimeError("gh issue create returned no issue url")
    # now that the URL is known, put the complete proposed line into the body
    final = _body(test_id, signature, today, today, expiry, links, owner, url)
    _gh(["issue", "edit", m.group(1), "-R", slug, "--body", final])
    return {"url": url, "number": int(m.group(1)), "created": True, "expiry": expiry,
            "entry": propose_entry(test_id, url, expiry)}


def _field_owner(body: str) -> str | None:
    m = re.search(r"\*\*Owner:\*\*\s*(@[\w-]+)", body)
    return m.group(1) if m else None


# --- expiry sweep ----------------------------------------------------------------------

def read_quarantine_file(slug: str) -> str | None:
    """The MERGED quarantine list from the repo's default branch (never a local edit)."""
    rc, out = _gh(["api", "-H", "Accept: application/vnd.github.raw",
                   f"repos/{slug}/contents/{QUARANTINE_FILE}"])
    return out if rc == 0 else None


def expired_entries(text: str, today: date) -> list[dict]:
    """Entries past their expiry (or with an unreadable expiry - never silently kept)."""
    out = []
    for line in (text or "").splitlines():
        ent = parse_entry(line)
        if not ent:
            continue
        tid, url, exp = ent
        try:
            expired = date.fromisoformat(exp) < today
        except ValueError:
            expired = True
        if expired:
            out.append({"test_id": _clean_id(tid), "issue_url": url, "expiry": exp})
    return out


def _comment_once(slug: str, entry: dict) -> None:
    m = re.fullmatch(rf"https://github\.com/{re.escape(slug)}/issues/(\d+)",
                     entry.get("issue_url") or "")
    if not m:
        return  # never comment outside the repo that owns the entry
    key = (slug, m.group(1), str(entry["expiry"]))
    if key in _expiry_commented:
        return
    marker = f"<!-- coxd-quarantine-expired:{entry['expiry']} -->"
    rc, out = _gh(["issue", "view", m.group(1), "-R", slug, "--json", "comments"])
    if rc != 0:
        return  # try again next sweep
    try:
        comments = json.loads(out or "{}").get("comments") or []
    except (ValueError, AttributeError):
        return
    if not any(marker in (c.get("body") or "") for c in comments if isinstance(c, dict)):
        text = (f"{marker}\nThe quarantine entry for `{entry['test_id']}` expired on "
                f"{entry['expiry']} and is still listed in `{QUARANTINE_FILE}`. Fix the "
                f"test or remove the entry through a reviewed PR - coxd does not remove "
                f"it and the board keeps flagging it.")
        rc, _ = _gh(["issue", "comment", m.group(1), "-R", slug, "--body", text])
        if rc != 0:
            return
    _expiry_commented.add(key)


def sweep_expired(slug: str, today: date | None = None) -> list[dict]:
    """Flag (and comment once on) merged quarantine entries past their expiry.
    Returns the expired entries for the board; [] when the repo has no list."""
    today = today or datetime.now(UTC).date()
    text = read_quarantine_file(slug)
    if not text:
        return []
    expired = expired_entries(text, today)
    for entry in expired:
        try:
            _comment_once(slug, entry)
        except Exception:  # noqa: BLE001 - a comment failure must not hide the flag
            pass
    return expired
