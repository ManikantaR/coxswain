"""Post-landing grade: seven days after a task lands, was it actually right?

A PR can pass the gate, the review and CI and still be wrong. Seven days after a task
lands, look at the default branch and grade it:

  reverted       the PR was reverted (GitHub "Revert ..." commit, or "This reverts commit")
  follow-up-fix  a later commit references the PR or its issue AND touches the PR's files,
                 or the issue was reopened
  clean          none of the above

Only landings 7 to 14 days old are graded; older ones are skipped, so the first run after
rollout does not grade months of history. A non-clean grade resets the repo's clean streak
(the one earned auto-merge counts) and withdraws a pending auto-merge proposal; the reason
is recorded on the task. It never demotes `auto` itself - `landed.check_reverts` owns
that. Everything fails closed: if GitHub cannot be read, the task stays ungraded and is
retried on the next pass; "clean" is never inferred from an error.
"""

from __future__ import annotations

import inspect
import json
import re
import time
from datetime import UTC, datetime

import ci_triage
import landed
import notify
import registry
import scorecard
import store

REVERTED = "reverted"
FOLLOW_UP_FIX = "follow-up-fix"
CLEAN = "clean"
GRADES = (REVERTED, FOLLOW_UP_FIX, CLEAN)
GRACE_S = 7 * 86400
# Landings older than this are never graded (no backfill of history on first deploy).
MAX_AGE_S = GRACE_S + 7 * 86400

_REVERTS_SHA_RE = re.compile(r"This reverts commit ([0-9a-f]{7,40})")


class GhError(Exception):
    """GitHub could not be read; the caller must leave the task ungraded."""


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _gh(args: list[str]) -> str:
    try:
        r = landed._run(["gh", "api", *args])
    except OSError as e:
        raise GhError(str(e)) from e
    if r.returncode != 0:
        raise GhError((r.stderr or "gh api failed").strip()[:200])
    return r.stdout


def _lines(out: str) -> list[dict]:
    try:
        return [json.loads(ln) for ln in out.splitlines() if ln.strip()]
    except ValueError as e:
        raise GhError(f"unparseable gh output: {e}") from e


# ---- fetchers (injectable; each raises GhError on any failure) ---------------------

def fetch_commits(slug: str, since: float, until: float) -> list[dict]:
    """[{sha, message}] on the default branch in (since, until]."""
    out = _gh([f"repos/{slug}/commits?since={_iso(since)}&until={_iso(until)}&per_page=100",
               "--paginate", "--jq", ".[] | {sha: .sha, message: .commit.message}"])
    return [{"sha": str(c.get("sha") or ""), "message": str(c.get("message") or "")}
            for c in _lines(out)]


def fetch_commit_files(slug: str, sha: str) -> list[str]:
    out = _gh([f"repos/{slug}/commits/{sha}", "--jq", ".files[].filename"])
    return [ln for ln in out.splitlines() if ln.strip()]


def fetch_pr(slug: str, number: int) -> tuple[str, list[str]]:
    """(merge commit sha, files the PR touched)."""
    sha = _gh([f"repos/{slug}/pulls/{number}", "--jq", ".merge_commit_sha"]).strip()
    files = _gh([f"repos/{slug}/pulls/{number}/files?per_page=100", "--paginate",
                 "--jq", ".[].filename"])
    return (sha if sha != "null" else ""), [ln for ln in files.splitlines() if ln.strip()]


def fetch_reopened(slug: str, issue: int) -> list[float]:
    """Epoch timestamps of every `reopened` event on the issue."""
    out = _gh([f"repos/{slug}/issues/{issue}/events?per_page=100", "--paginate", "--jq",
               '.[] | select(.event=="reopened") | {at: .created_at}'])
    try:
        return [_parse_iso(str(e["at"])) for e in _lines(out)]
    except (KeyError, ValueError) as e:
        raise GhError(f"bad reopened event: {e}") from e


# ---- pure grading ------------------------------------------------------------------

def _reverted_pr(subject: str) -> str | None:
    m = landed._REVERT_RE.match(subject)
    return m.group(1) if m else None


def _refs(message: str, number: int | None) -> bool:
    """True if `message` mentions #number as a whole token (#12 does not match #123)."""
    if number is None:
        return False
    return re.search(rf"(?<!\w)#{number}(?!\w)", message or "") is not None


def references(message: str, pr_number: int, issue_number: int | None) -> bool:
    return _refs(message, pr_number) or _refs(message, issue_number)


def grade_landing(landed_pr_number: int, commits: list[dict], *,
                  issue_number: int | None = None, pr_files: list[str] | None = None,
                  merge_sha: str = "", issue_reopened: bool = False) -> tuple[str, str]:
    """(grade, reason) for a task landed as PR `landed_pr_number`.

    `commits` are the default-branch commits made after the landing, each
    {sha, message, files}; `files` need only be filled for commits that reference the PR
    or issue. Precedence: reverted > follow-up-fix > clean."""
    pr_set = set(pr_files or [])
    for c in commits:
        msg = str(c.get("message") or "")
        sha = str(c.get("sha") or "")
        if sha and merge_sha and sha == merge_sha:
            continue  # the landing commit itself is not a follow-up
        m = _reverted_pr(msg.split("\n", 1)[0])
        if m is not None and m == str(landed_pr_number):
            return REVERTED, f"reverted by {sha[:7] or 'a later commit'}"
        for rs in _REVERTS_SHA_RE.findall(msg):
            if merge_sha and merge_sha.startswith(rs):
                return REVERTED, f"reverted by {sha[:7] or 'a later commit'}"
    for c in commits:
        msg = str(c.get("message") or "")
        sha = str(c.get("sha") or "")
        if sha and merge_sha and sha == merge_sha:
            continue
        if not references(msg, landed_pr_number, issue_number):
            continue
        touched = sorted(pr_set & set(c.get("files") or []))
        if touched:
            num = landed_pr_number if _refs(msg, landed_pr_number) else issue_number
            return FOLLOW_UP_FIX, f"commit {sha[:7]} references #{num} and touches {touched[0]}"
    if issue_reopened:
        return FOLLOW_UP_FIX, "issue reopened"
    return CLEAN, "no revert, follow-up fix or reopened issue within 7 days"


# ---- sweep -------------------------------------------------------------------------

def _pr_number(pr_url: str) -> int | None:
    tail = (pr_url or "").rstrip("/").rsplit("/", 1)[-1]
    return int(tail) if tail.isdigit() else None


def grade_task(t: dict, landed_ts: float) -> tuple[str, str]:
    """Fetch the evidence for one task and grade it. Raises GhError (fail closed)."""
    slug = ci_triage.repo_slug(t["repo_path"])
    pr = _pr_number(t["pr_url"])
    if not slug or pr is None:
        raise GhError("cannot resolve repo slug or PR number")
    ref = store.issue_ref(t.get("brief"))
    issue = ref[1] if ref else None
    issue_slug = ref[0] if ref else slug
    # a commit's "#N" only means this issue when the issue lives in the same repo
    same_repo_issue = issue if issue_slug.lower() == slug.lower() else None
    until = landed_ts + GRACE_S
    merge_sha, pr_files = fetch_pr(slug, pr)
    if not pr_files:
        raise GhError("PR file list unavailable")
    commits = fetch_commits(slug, landed_ts, until)
    for c in commits:
        if references(c["message"], pr, same_repo_issue) and c["sha"] != merge_sha:
            c["files"] = fetch_commit_files(slug, c["sha"])
    reopened = False
    if issue is not None:
        reopened = any(landed_ts <= at <= until for at in fetch_reopened(issue_slug, issue))
    return grade_landing(pr, commits, issue_number=same_repo_issue, pr_files=pr_files,
                         merge_sha=merge_sha, issue_reopened=reopened)


def _notify_async(title: str, message: str, priority: str = "default", *,
                  task_id: str | None = None, reason: str | None = None,
                  kind: str | None = None) -> None:
    fn = notify.notify_async
    wanted = {"task_id": task_id, "reason": reason, "kind": kind}
    try:
        params = inspect.signature(fn).parameters
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
            kw = wanted
        else:  # an older/fake sender: pass only what it accepts
            kw = {k: v for k, v in wanted.items() if k in params}
    except (TypeError, ValueError):
        kw = wanted
    fn(title, message, priority, **kw)


def sweep(now: float | None = None) -> int:
    """One pass: grade every landed task that is 7-14 days old and not yet graded.
    Returns the number of tasks graded. Idempotent; a task whose evidence cannot be read
    stays ungraded for the next pass."""
    now = time.time() if now is None else now
    graded = 0
    for t in store.list_tasks():
        if (t.get("state") != "landed" or not t.get("pr_url") or not t.get("repo_path")
                or t.get("post_grade")):
            continue
        try:
            lts = scorecard._landed_ts(store.events(t["id"]))
            if lts is None:
                lts = scorecard._finite_ts(t.get("updated"))
            if lts is None or not GRACE_S <= now - lts <= MAX_AGE_S:
                continue
            grade, reason = grade_task(t, lts)
            act = grade != CLEAN
            if store.set_post_grade(t["id"], grade, reason, now,
                                    reset_repo=t["repo"] if act else None):
                graded += 1
                if act:
                    registry.withdraw_proposal(t["repo"])
                    _notify_async(
                        f"coxd: landed PR graded {grade}",
                        f"{t['repo']}: PR #{_pr_number(t['pr_url'])} - {reason}; "
                        "clean streak reset.", "default",
                        task_id=t["id"], reason=f"post-grade-{grade}", kind="post-grade")
        except GhError as e:
            print(f"post-landing grade skipped for {t.get('id')}: {e}")
        except Exception as e:  # noqa: BLE001 - one bad task must not block the rest
            print(f"post-landing grade failed for {t.get('id')}: {type(e).__name__}: {e}")
    return graded
