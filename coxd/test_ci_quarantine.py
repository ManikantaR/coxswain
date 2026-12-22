"""Flaky-test quarantine: classifier, rerun cap, dedupe, hygiene, expiry sweep.

All `gh` access is faked; ids/links/emails are invented.
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-quar-"))

import ci_quarantine as q  # noqa: E402
import ci_triage  # noqa: E402

SLUG = "owner-test/repo-test"
TID = "suite/test_checkout_flow"
NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
RUN = f"https://github.com/{SLUG}/actions/runs/101"


# ---- classifier ----------------------------------------------------------------------

def test_flaky_when_test_passes_on_rerun():
    assert q.classify({TID}, set(), "FAIL  suite/test_checkout_flow\nboom") == "flaky"


def test_flaky_on_known_timeout_signature():
    log = f"FAIL  {TID}\n  Error: Hook timed out in 10000ms.\n"
    assert q.classify({TID}, None, log) == "flaky"


def test_timeout_for_a_different_test_does_not_make_this_one_flaky():
    log = ("FAIL  suite/test_other\n  Hook timed out in 10000ms.\n"
           f"FAIL  {TID}\n  AssertionError: expected 1 got 2\n")
    assert q.classify({TID}, {TID}, log) == "real"


def test_infra_signatures_are_not_flaky():
    for sig in ("The runner has received a shutdown signal",
                "Failed to initialize container postgres service container",
                "error pulling image: toomanyrequests",
                "error connecting to results-receiver.actions.githubusercontent.com",
                "No space left on device"):
        log = f"FAIL  {TID}\n{sig}\n"
        assert q.classify({TID}, set(), log) == "infra", sig


def test_real_failure_fails_twice():
    log = f"FAIL  {TID}\nAssertionError: expected 1 got 2\n"
    assert q.classify({TID}, {TID}, log) == "real"


def test_no_identifiable_test_is_real():
    assert q.classify(set(), set(), "something broke") == "real"


def test_extract_failures_ids():
    log = ("FAILED suite/test_a.py::test_x - AssertionError: no\n"
           " FAIL  e2e/a.spec.ts > suite > does a thing 120ms\n")
    ids = [f.test_id for f in q.extract_failures(log)]
    assert ids == ["suite/test_a.py::test_x", "e2e/a.spec.ts > suite > does a thing"]


# ---- hygiene -------------------------------------------------------------------------

def _dirty_log() -> str:
    lines = [f"FAIL  {TID}",
             "Error: Hook timed out in 10000ms",
             "token=ghp_FAKE0123456789abcdefghij",
             "Authorization: Bearer abc.def.ghi-FAKE",
             "contact avery@example.test about this",
             "curl https://user:hunter2@example.test/x"]
    lines += [f"noise line {i} with output" for i in range(500)]
    return "\n".join(lines)


def test_signature_is_trimmed_and_redacted():
    (f,) = q.extract_failures(_dirty_log())
    assert f.timed_out
    for bad in ("ghp_FAKE", "Bearer abc", "avery@example.test", "hunter2"):
        assert bad not in f.signature
    assert "noise line 100" not in f.signature
    assert len(f.signature) <= 1024 and len(f.signature.splitlines()) <= 8


class FakeGh:
    def __init__(self):
        self.calls: list[list[str]] = []
        self.issues: dict[int, dict] = {}
        self.comments: dict[int, list[str]] = {}
        self.files: dict[str, str] = {}

    def __call__(self, args, input_text=None):
        self.calls.append(list(args))
        a = args
        if a[:2] == ["label", "create"]:
            return 0, ""
        if a[:2] == ["issue", "list"]:
            return 0, json.dumps([{"number": n, "url": i["url"], "body": i["body"]}
                                  for n, i in self.issues.items()])
        if a[:2] == ["issue", "create"]:
            n = len(self.issues) + 1
            url = f"https://github.com/{SLUG}/issues/{n}"
            self.issues[n] = {"url": url, "body": a[a.index("--body") + 1],
                              "title": a[a.index("--title") + 1]}
            return 0, url + "\n"
        if a[:2] == ["issue", "edit"]:
            self.issues[int(a[2])]["body"] = a[a.index("--body") + 1]
            return 0, ""
        if a[:2] == ["issue", "view"]:
            return 0, json.dumps({"comments": [{"body": b} for b in
                                                self.comments.get(int(a[2]), [])]})
        if a[:2] == ["issue", "comment"]:
            self.comments.setdefault(int(a[2]), []).append(a[a.index("--body") + 1])
            return 0, ""
        if a[0] == "api":
            path = a[-1]
            return (0, self.files[path]) if path in self.files else (1, "")
        return 1, ""

    def count(self, *prefix):
        return sum(1 for c in self.calls if c[:len(prefix)] == list(prefix))


def _fresh(monkeypatch) -> FakeGh:
    g = FakeGh()
    monkeypatch.setattr(q, "_gh", g)
    q._labels_ready.clear()
    q._expiry_commented.clear()
    return g


def test_issue_text_has_no_secrets_or_extra_lines(monkeypatch):
    g = _fresh(monkeypatch)
    (f,) = q.extract_failures(_dirty_log())
    q.upsert_issue(SLUG, f.test_id, f.signature, [RUN], now=NOW)
    body = g.issues[1]["body"]
    for bad in ("ghp_FAKE", "Bearer abc", "avery@example.test", "hunter2", "noise line 50"):
        assert bad not in body


# ---- dedupe + expiry -----------------------------------------------------------------

def test_dedupe_by_test_id_and_14_day_expiry(monkeypatch):
    g = _fresh(monkeypatch)
    a = q.upsert_issue(SLUG, TID, "sig", [RUN], now=NOW)
    later = datetime(2026, 12, 15, tzinfo=UTC)
    b = q.upsert_issue(SLUG, TID, "sig", [f"https://github.com/{SLUG}/actions/runs/202"],
                       now=later)
    assert a["created"] and not b["created"] and a["url"] == b["url"]
    assert g.count("issue", "create") == 1
    body = g.issues[1]["body"]
    assert "**Expiry:** 2026-12-25" in body  # 14 days after the first sighting, kept
    assert "**First seen:** 2026-12-11" in body and "**Last seen:** 2026-12-15" in body
    assert "runs/101" in body and "runs/202" in body
    assert f"{TID} {a['url']} 2026-12-25" in body  # proposed quarantine-file line
    q.upsert_issue(SLUG, "suite/test_other", "sig", [], now=NOW)
    assert g.count("issue", "create") == 2


def test_never_writes_quarantine_file(monkeypatch):
    g = _fresh(monkeypatch)
    q.upsert_issue(SLUG, TID, "sig", [RUN], now=NOW)
    q.sweep_expired(SLUG, date(2026, 12, 11))
    for c in g.calls:
        assert c[0] in ("label", "issue", "api")
        if c[0] == "api":
            assert "-X" not in c and "--method" not in c and "PUT" not in c
        assert not (c[0] == "pr" or "commit" in c)


def test_expired_entry_commented_once_and_flagged(monkeypatch):
    g = _fresh(monkeypatch)
    url = f"https://github.com/{SLUG}/issues/7"
    g.files[f"repos/{SLUG}/contents/.ci/quarantine.txt"] = (
        "# comment\n"
        f"{TID} {url} 2026-12-01\n"
        f"suite/ok test {url} 2027-01-01\n")
    out = q.sweep_expired(SLUG, date(2026, 12, 11))
    assert [e["test_id"] for e in out] == [TID]
    out2 = q.sweep_expired(SLUG, date(2026, 12, 12))
    assert [e["test_id"] for e in out2] == [TID]  # still flagged
    assert g.count("issue", "comment") == 1  # but commented once
    q._expiry_commented.clear()  # even across a restart the marker dedupes
    q.sweep_expired(SLUG, date(2026, 12, 13))
    assert g.count("issue", "comment") == 1


def test_sweep_without_list_returns_empty(monkeypatch):
    _fresh(monkeypatch)
    assert q.sweep_expired(SLUG, date(2026, 12, 11)) == []


def test_comment_never_targets_another_repo(monkeypatch):
    g = _fresh(monkeypatch)
    g.files[f"repos/{SLUG}/contents/.ci/quarantine.txt"] = (
        f"{TID} https://github.com/someone-else/repo/issues/3 2026-01-01\n")
    assert len(q.sweep_expired(SLUG, date(2026, 12, 11))) == 1
    assert g.count("issue", "comment") == 0


# ---- rerun cap in watch_and_triage ----------------------------------------------------

def _zip(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("job.txt", text)
    return buf.getvalue()


class FakePr:
    """A PR whose checks are red until `green_after` reruns happened."""

    def __init__(self, first_log, second_log, green_after=None, sha="a" * 40,
                 requeue=True):
        self.reruns: list[str] = []
        self.requeue = requeue  # False: GitHub keeps showing the stale first-attempt fail
        self.pending_polls = 0
        self.logs = [first_log, second_log]
        self.green_after = green_after
        self.sha = sha

    def run(self, args, cwd=None):
        class R:
            returncode = 0
            stdout = ""
            stderr = ""
        r = R()
        if args[:3] == ["gh", "pr", "checks"]:
            green = self.green_after is not None and len(self.reruns) >= self.green_after
            bucket = "pass" if green else "fail"
            if self.pending_polls:
                self.pending_polls -= 1
                bucket = "pending"
            r.stdout = json.dumps([{"name": "e2e", "state": "x", "bucket": bucket,
                                    "link": f"https://github.com/{SLUG}/actions/runs/101"}])
        elif args[:3] == ["gh", "pr", "view"]:
            r.stdout = json.dumps({"headRefOid": self.sha})
        elif args[:3] == ["gh", "run", "rerun"]:
            self.reruns.append(args[3])
            self.pending_polls = 1 if self.requeue else 0
        return r

    def fetch(self, slug, run_id):
        return _zip(self.logs[1 if self.reruns else 0])


def _patch_triage(monkeypatch, pr, gh):
    monkeypatch.setattr(ci_triage, "_run", pr.run)
    monkeypatch.setattr(ci_triage, "_fetch_run_logs", pr.fetch)
    monkeypatch.setattr(ci_triage, "_diff_files", lambda wt: [])
    monkeypatch.setattr(ci_triage, "_MAX_WAIT_S", 0.05)
    monkeypatch.setattr(ci_triage, "_RERUN_START_WAIT_S", 0.02)
    monkeypatch.setattr(ci_triage, "_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(ci_triage.time, "sleep", lambda s: None)
    monkeypatch.setattr(q, "_gh", gh)


COOKIE_FLAKE = 'Invalid value "undefined" for header "Cookie"'


def test_never_a_second_rerun_for_the_same_sha(monkeypatch):
    gh = _fresh(monkeypatch)
    log = f"FAIL  {TID}\n{COOKIE_FLAKE}\n"
    pr = FakePr(log, log)
    _patch_triage(monkeypatch, pr, gh)
    out, detail = ci_triage.watch_and_triage(
        f"https://github.com/{SLUG}/pull/5", SLUG, Path("."))
    assert out == "needs_human" and len(pr.reruns) == 1
    assert gh.count("issue", "create") == 0  # fails twice -> real, not quarantined


def test_failure_without_known_signature_is_not_rerun(monkeypatch):
    gh = _fresh(monkeypatch)
    log = f"FAIL  {TID}\nAssertionError: expected 1 got 2\n"
    pr = FakePr(log, "", green_after=1)
    _patch_triage(monkeypatch, pr, gh)
    out, detail = ci_triage.watch_and_triage(
        f"https://github.com/{SLUG}/pull/5", SLUG, Path("."))
    assert out == "needs_human" and "known flake signature" in detail
    assert len(pr.reruns) == 0 and gh.count("issue", "create") == 0


def test_rerun_not_started_is_reported_not_treated_as_second_red(monkeypatch):
    gh = _fresh(monkeypatch)
    log = f"FAIL  {TID}\nError: Hook timed out in 10000ms\n"
    pr = FakePr(log, "", requeue=False)
    _patch_triage(monkeypatch, pr, gh)
    out, detail = ci_triage.watch_and_triage(
        f"https://github.com/{SLUG}/pull/5", SLUG, Path("."))
    assert out == "needs_human" and detail.startswith("rerun-not-started")
    assert len(pr.reruns) == 1 and gh.count("issue", "create") == 0


def test_timeout_twice_quarantines_but_stays_red(monkeypatch):
    gh = _fresh(monkeypatch)
    log = f"FAIL  {TID}\nError: Hook timed out in 10000ms\n"
    pr = FakePr(log, log)
    _patch_triage(monkeypatch, pr, gh)
    out, detail = ci_triage.watch_and_triage(
        f"https://github.com/{SLUG}/pull/5", SLUG, Path("."))
    assert out == "needs_human" and len(pr.reruns) == 1
    assert gh.count("issue", "create") == 1 and "quarantine proposed" in detail


def test_pass_on_rerun_is_flaky_cleared_and_quarantined(monkeypatch):
    gh = _fresh(monkeypatch)
    log = f"FAIL  {TID}\n{COOKIE_FLAKE}\n"
    pr = FakePr(log, "", green_after=1)
    _patch_triage(monkeypatch, pr, gh)
    out, detail = ci_triage.watch_and_triage(
        f"https://github.com/{SLUG}/pull/5", SLUG, Path("."))
    assert out == "flaky-cleared" and len(pr.reruns) == 1
    assert gh.count("issue", "create") == 1


def test_infra_failure_reruns_once_and_is_not_quarantined(monkeypatch):
    gh = _fresh(monkeypatch)
    log = (f"FAIL  {TID}\n"
           "error connecting to results-receiver.actions.githubusercontent.com\n")
    pr = FakePr(log, "", green_after=1)
    _patch_triage(monkeypatch, pr, gh)
    out, _ = ci_triage.watch_and_triage(
        f"https://github.com/{SLUG}/pull/5", SLUG, Path("."))
    assert out == "green" and len(pr.reruns) == 1
    assert gh.count("issue", "create") == 0


def test_new_sha_gets_a_fresh_allowance(monkeypatch):
    gh = _fresh(monkeypatch)
    log = f"FAIL  {TID}\nError: Hook timed out in 10000ms\n"
    pr = FakePr(log, log)
    _patch_triage(monkeypatch, pr, gh)
    orig = pr.run

    def run(args, cwd=None):
        if args[:3] == ["gh", "run", "rerun"]:
            pr.sha = "b" * 40  # someone pushed a new head after our rerun
        return orig(args, cwd)
    monkeypatch.setattr(ci_triage, "_run", run)
    ci_triage.watch_and_triage(f"https://github.com/{SLUG}/pull/5", SLUG, Path("."))
    assert len(pr.reruns) == 2  # one per head SHA, never two for the same one


def test_unknown_sha_after_rerun_never_reruns_again(monkeypatch):
    gh = _fresh(monkeypatch)
    log = f"FAIL  {TID}\nError: Hook timed out in 10000ms\n"
    pr = FakePr(log, log)
    _patch_triage(monkeypatch, pr, gh)
    orig = pr.run

    def run(args, cwd=None):
        r = orig(args, cwd)
        if args[:3] == ["gh", "pr", "view"] and pr.reruns:
            r.returncode = 1  # head lookup fails after the rerun
        return r
    monkeypatch.setattr(ci_triage, "_run", run)
    out, _ = ci_triage.watch_and_triage(f"https://github.com/{SLUG}/pull/5", SLUG, Path("."))
    assert out == "needs_human" and len(pr.reruns) == 1


def test_run_links_deduplicated_on_create(monkeypatch):
    g = _fresh(monkeypatch)
    q.upsert_issue(SLUG, TID, "sig", [RUN, RUN], now=NOW)
    assert g.issues[1]["body"].count("runs/101") == 1


# ---- rerun guard: failing file vs the PR's own diff ------------------------------------

UNTOUCHED = "e2e/checkout-a.spec.ts"
OTHER = "e2e/cart-b.spec.ts"
TIMEOUT_LOG = f"FAIL  {UNTOUCHED} > flow\nError: Hook timed out in 60000ms\n"


def _run_guard(monkeypatch, log, diff, second_log="", green_after=1):
    gh = _fresh(monkeypatch)
    pr = FakePr(log, second_log, green_after=green_after)
    _patch_triage(monkeypatch, pr, gh)
    monkeypatch.setattr(ci_triage, "_diff_files", lambda wt: diff)
    events = []
    res = ci_triage.watch_and_triage(
        f"https://github.com/{SLUG}/pull/5", SLUG, Path("."),
        on_event=lambda k, d: events.append((k, d)))
    return res, pr, events


def test_timeout_in_untouched_spec_reruns_when_diff_touches_another_spec(monkeypatch):
    (out, _), pr, events = _run_guard(monkeypatch, TIMEOUT_LOG, [OTHER])
    assert out in ("green", "flaky-cleared") and len(pr.reruns) == 1
    assert events and events[0][0] == "ci-rerun-guard"
    assert events[0][1]["reason"] == "rerun_allowed: failing file not in diff"


def test_failure_in_spec_the_diff_touches_is_not_rerun(monkeypatch):
    (out, detail), pr, events = _run_guard(monkeypatch, TIMEOUT_LOG, [UNTOUCHED, OTHER])
    assert out == "needs_human" and len(pr.reruns) == 0
    reason = f"blocked: failing file in diff: {UNTOUCHED}"
    assert reason in detail and events[0][1]["reason"] == reason


def test_no_identifiable_file_and_diff_touches_tests_is_not_rerun(monkeypatch):
    log = "FAIL  some suite name\nError: Hook timed out in 60000ms\n"
    (out, detail), pr, events = _run_guard(monkeypatch, log, [OTHER])
    assert out == "needs_human" and len(pr.reruns) == 0
    assert "not auto-retrying" in detail
    assert events and events[0][1]["reason"].startswith("blocked:")


def test_no_identifiable_file_and_diff_touches_no_tests_reruns(monkeypatch):
    log = "FAIL  some suite name\nError: Hook timed out in 60000ms\n"
    (out, _), pr, events = _run_guard(monkeypatch, log, ["src/app.ts"])
    assert out in ("green", "flaky-cleared") and len(pr.reruns) == 1
    assert events == []


def test_second_failure_on_same_sha_with_guard_allowing_is_needs_human(monkeypatch):
    (out, _), pr, _ = _run_guard(monkeypatch, TIMEOUT_LOG, [OTHER],
                                 second_log=TIMEOUT_LOG, green_after=None)
    assert out == "needs_human" and len(pr.reruns) == 1


def test_guard_still_requires_a_known_flake_signature(monkeypatch):
    log = f"FAIL  {UNTOUCHED} > flow\nAssertionError: expected 1 got 2\n"
    (out, detail), pr, _ = _run_guard(monkeypatch, log, [OTHER])
    assert out == "needs_human" and "known flake signature" in detail
    assert len(pr.reruns) == 0


def test_failing_files_from_stack_line_pytest_id_and_prefix():
    log = ("FAIL  suite one\nError: Hook timed out in 60000ms\n"
           "  at afterAll (/home/runner/work/r/r/e2e/stack-c.spec.ts:12:3)\n")
    f = ci_triage._failing_files(log, q.extract_failures(log))
    assert "/home/runner/work/r/r/e2e/stack-c.spec.ts" in f
    log2 = "FAILED tests/test_x.py::test_y - AssertionError: boom\n"
    assert ci_triage._failing_files(log2, q.extract_failures(log2)) == {"tests/test_x.py"}
    log3 = "FAIL  ./e2e/d.spec.ts > t\n"
    assert ci_triage._failing_files(log3, q.extract_failures(log3)) == {"e2e/d.spec.ts"}
    # runner-workspace prefix still matches the repo-relative diff path
    assert ci_triage._guard_decision(["e2e/stack-c.spec.ts"], f)[0] is False
    assert ci_triage._guard_decision(["e2e/other.spec.ts"], f)[0] is True
    # vendored frames are not the failing file
    log4 = "Error: Hook timed out in 1ms\n at x (node_modules/vitest/dist/a.js:1:1)\n"
    assert ci_triage._failing_files(log4, []) == set()
