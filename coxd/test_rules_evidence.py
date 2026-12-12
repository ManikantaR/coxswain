"""Rules need evidence from 2+ sessions, a token budget, retire, and AGENTS.md approval.

    cd coxd && python -m pytest test_rules_evidence.py -q
(invented data only; no network calls, no worktrees.)
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("COXD_HOME", tempfile.mkdtemp(prefix="coxd-rules-ev-"))
os.environ.pop("COXD_OWNER_USER", None)
os.environ.pop("COXD_PROXY_SECRET", None)

import board  # noqa: E402
import dispatch  # noqa: E402
import pytest  # noqa: E402
import rules  # noqa: E402
import session_miner  # noqa: E402
import store  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("COXD_HOME", str(tmp_path))
    monkeypatch.delenv("COXD_RULES_TOKEN_BUDGET", raising=False)
    yield


RULE = "Never commit generated lockfiles without running the formatter"


def test_one_session_suggestion_held_back():
    store.add_rule_suggestion("demo", RULE, "session:a.jsonl#L1", "q1", session_id="session-test-1")
    store.add_rule_suggestion("demo", RULE, "session:a.jsonl#L9", "q2", session_id="session-test-1")
    assert store.list_rule_suggestions(min_sessions=2) == []
    assert store.suggestion_sessions("demo", RULE) == 1
    c = TestClient(board.app, base_url="http://localhost:8791")
    assert c.get("/api/suggestions").json()["suggestions"] == []


def test_two_session_suggestion_surfaced_with_quotes():
    store.add_rule_suggestion("demo", RULE, "session:a.jsonl#L1", "quote one",
                              session_id="session-test-1")
    store.add_rule_suggestion("demo", "  " + RULE.upper() + " ", "session:b.jsonl#L4", "quote two",
                              session_id="session-test-2")
    got = store.list_rule_suggestions(min_sessions=2)
    assert len(got) == 1 and got[0]["sessions"] == 2
    assert got[0]["quotes"] == ["quote two", "quote one"]
    d = TestClient(board.app, base_url="http://localhost:8791").get("/api/suggestions").json()
    assert len(d["suggestions"]) == 1
    assert d["suggestions"][0]["tokens"] == rules.estimate_tokens(d["suggestions"][0]["text"])


def test_legacy_rows_count_sessions_from_source():
    with store._conn() as c:  # rows written before session_id existed
        for src in ("session:s1.jsonl#L2", "session:s2.jsonl#L7"):
            c.execute("INSERT INTO rule_suggestions(repo,text,source,evidence,status,created) "
                      "VALUES('demo',?,?,'q','pending',1)", (RULE, src))
    assert store.suggestion_sessions("demo", RULE) == 2


def test_miner_scrubs_quotes_and_records_session(tmp_path):
    q = session_miner.scrub_quote("mail me at someone@example.test ref 123456789 http://x.test/a")
    assert "example.test" not in q and "123456789" not in q and "http" not in q
    assert len(session_miner.scrub_quote("x" * 1000)) == session_miner._MAX_EVIDENCE
    assert session_miner.session_id_of(tmp_path / "session-test-1.jsonl") == "session-test-1"


def test_budget_overflow_flagged(monkeypatch):
    monkeypatch.setenv("COXD_RULES_TOKEN_BUDGET", "30")
    rules.add_rule("demo", "short rule")
    assert not rules.over_budget("demo")
    rules.add_rule("demo", "a considerably longer rule " * 6)
    st = rules.budget_status("demo")
    assert st["over_budget"] and st["budget"] == 30 and st["tokens"] > 30
    assert all(r["tokens"] > 0 for r in st["rules"]) and len(st["rules"]) == 2
    assert "over budget" in rules.rules_block("demo")


def test_default_budget_is_5k():
    assert rules.budget("demo") == 5000


def test_retire_removes_from_loaded_set():
    rules.add_rule("demo", "keep me")
    rules.add_rule("demo", RULE)
    with pytest.raises(ValueError):
        rules.retire_rule("demo", RULE, "  ")
    assert rules.retire_rule("demo", RULE, "caused needless reformatting churn")
    assert not any(RULE in ln for ln in rules.list_rules("demo"))
    assert RULE not in rules.rules_block("demo") and "keep me" in rules.rules_block("demo")
    assert "needless reformatting churn" in rules.retired_path("demo").read_text()
    assert rules.is_retired("demo", RULE)
    assert not rules.retire_rule("demo", RULE, "again")  # already gone


def test_retire_endpoint_requires_reason(monkeypatch):
    monkeypatch.setattr(board, "_repo_path_for", lambda n: None)
    rules.add_rule("demo", RULE)
    c = TestClient(board.app, base_url="http://localhost:8791")
    r = c.post("/api/rule/retire", json={"repo": "demo", "rule": RULE, "reason": ""})
    assert r.status_code == 400 and rules.list_rules("demo")
    r = c.post("/api/rule/retire", json={"repo": "demo", "rule": RULE, "reason": "stale"})
    assert r.status_code == 200 and rules.list_rules("demo") == []


def test_agents_md_render_idempotent_and_removable():
    base = "# Project\n\nSome intro.\n\n## Other\n\ntext\n"
    once = rules.render_agents_md(base, RULE)
    assert rules.render_agents_md(once, RULE) == once
    assert once.count(RULE) == 1 and rules.AGENTS_HEADING in once
    two = rules.render_agents_md(once, "second rule")
    assert two.index(RULE) < two.index("second rule")
    assert rules.remove_from_agents_md(two, "second rule") == once
    assert rules.remove_from_agents_md(once, RULE) == base
    assert rules.render_agents_md("", RULE).startswith(rules.AGENTS_HEADING)
    mid = "# P\n\n## Learned rules\n\n- a\n\n## After\n\nz\n"
    out = rules.render_agents_md(mid, "b")
    assert out.index("- b") < out.index("## After") and "- a\n- b\n" in out


def test_approve_dispatches_agents_md_task(monkeypatch):
    store.add_rule_suggestion("demo", RULE, "s", "q1", session_id="session-test-1")
    sid = store.add_rule_suggestion("demo", RULE, "s", "q2", session_id="session-test-2")
    calls = []
    monkeypatch.setattr(dispatch, "dispatch",
                        lambda path, brief, **kw: calls.append((path, brief)) or "t-1")
    monkeypatch.setattr(board, "_repo_path_for", lambda n: "/tmp/demo")
    r = TestClient(board.app, base_url="http://localhost:8791").post(f"/api/suggestion/{sid}/approve")
    assert r.status_code == 200 and r.json()["task"] == "t-1"
    assert "AGENTS.md" in calls[0][1] and RULE in calls[0][1]
    assert any(RULE in ln for ln in rules.list_rules("demo"))
    assert store.list_rule_suggestions(min_sessions=1) == []  # whole group decided


def test_approve_refuses_single_session(monkeypatch):
    sid = store.add_rule_suggestion("demo", RULE, "s", "q1", session_id="session-test-1")
    monkeypatch.setattr(dispatch, "dispatch", lambda *a, **k: pytest.fail("must not dispatch"))
    r = TestClient(board.app, base_url="http://localhost:8791").post(f"/api/suggestion/{sid}/approve")
    assert r.status_code == 400
