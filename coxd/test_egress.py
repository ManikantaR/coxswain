"""Egress policy core: listed hosts pass, non-listed are blocked/logged per mode.

    cd coxd && python3 test_egress.py      (or: pytest -q coxd/test_egress.py)
Invented hosts and task ids only; no network, no proxy.
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-egress-")

import egress  # noqa: E402
import store  # noqa: E402

ALLOW = ("allowed.example.test", "*.registry.example.test")


def _task(tid: str) -> str:
    store.create_task(tid, "repo-test", "brief", "/tmp/wt-" + tid)
    return tid


def _evs(tid: str) -> list[dict]:
    return [e for e in store.events(tid) if e["kind"] == egress.EVENT_KIND]


def test_listed_host_allowed_no_event():
    tid = _task("task-test-allowed")
    d = egress.record(tid, "allowed.example.test", 443, "enforce", ALLOW)
    assert d.allowed and not d.would_block
    assert _evs(tid) == []


def test_enforce_blocks_and_logs_once():
    tid = _task("task-test-1")
    d = egress.record(tid, "blocked.example.test", 443, "enforce", ALLOW)
    assert not d.allowed and d.would_block
    evs = _evs(tid)
    assert len(evs) == 1
    assert evs[0]["data"] == {"host": "blocked.example.test", "port": 443,
                              "mode": "enforce", "blocked": True}


def test_observe_allows_but_logs():
    tid = _task("task-test-observe")
    d = egress.record(tid, "blocked.example.test", 443, "observe", ALLOW)
    assert d.allowed and d.would_block
    evs = _evs(tid)
    assert len(evs) == 1
    assert evs[0]["data"]["mode"] == "observe" and evs[0]["data"]["blocked"] is False


def test_off_logs_nothing():
    tid = _task("task-test-off")
    d = egress.record(tid, "blocked.example.test", 443, "off", ALLOW)
    assert d.allowed and not d.would_block
    assert _evs(tid) == []


def test_wildcard_matches_subdomains_only():
    assert egress.host_allowed("a.registry.example.test", ALLOW)
    assert egress.host_allowed("a.b.registry.example.test", ALLOW)
    assert not egress.host_allowed("registry.example.test", ALLOW)
    assert not egress.host_allowed("evilregistry.example.test", ALLOW)
    assert not egress.host_allowed("registry.example.test.evil.test", ALLOW)


def test_normalization():
    assert egress.host_allowed("ALLOWED.Example.Test.", ALLOW)
    assert egress.host_allowed("allowed.example.test:8443", ALLOW)
    assert not egress.host_allowed("", ALLOW)
    assert not egress.host_allowed("allowed.example.test.evil.test", ALLOW)
    assert egress.normalize_host("[::1]:443") == "::1"


def test_allow_for_extends_without_mutating_default():
    before = egress.DEFAULT_ALLOW
    allow = egress.allow_for({"egress_ecosystems": ["npm", "bogus"],
                              "egress_allow": ["Extra.Example.Test.", "*.cdn.example.test", 5, ""]})
    assert "registry.npmjs.org" in allow and "extra.example.test" in allow
    assert "*.cdn.example.test" in allow and "api.github.com" in allow
    assert egress.DEFAULT_ALLOW == before and "registry.npmjs.org" not in before
    assert egress.allow_for(None) == egress.DEFAULT_ALLOW


def test_non_list_config_rejected():
    for key in ("egress_allow", "egress_ecosystems"):
        for bad in ("registry.npmjs.org", {"a": 1}, 5):
            try:
                egress.allow_for({key: bad})
            except ValueError as e:
                assert key in str(e)
            else:
                raise AssertionError(f"{key}={bad!r} accepted")
    assert egress.allow_for({"egress_allow": None, "egress_ecosystems": []}) == egress.DEFAULT_ALLOW


def test_record_survives_store_failure():
    import io
    real = store.append_event
    err, old = io.StringIO(), sys.stderr

    def boom(*a, **k):
        raise RuntimeError("db locked")

    store.append_event = boom
    sys.stderr = err
    try:
        d = egress.record("task-test-x", "blocked.example.test", 443, "enforce", ALLOW)
    finally:
        store.append_event = real
        sys.stderr = old
    assert not d.allowed and d.would_block
    assert "db locked" in err.getvalue()


def test_unknown_mode_falls_back_to_observe():
    assert egress.parse_mode("ENFORCE ") == "enforce"
    assert egress.parse_mode("nonsense") == "observe"
    assert egress.parse_mode(None) == "observe"
    d = egress.decide("blocked.example.test", 443, "nonsense", ALLOW)
    assert d.allowed and d.would_block


def test_event_payload_has_no_url_or_credentials():
    data = egress.event_data("blocked.example.test:443", 443, "enforce", False)
    assert set(data) == {"host", "port", "mode", "blocked"}
    assert data["host"] == "blocked.example.test"


def test_default_allow_has_model_api_and_github_only():
    assert "api.anthropic.com" in egress.DEFAULT_ALLOW
    assert "github.com" in egress.DEFAULT_ALLOW
    assert not any("npm" in h or "pypi" in h for h in egress.DEFAULT_ALLOW)


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok  ", name)
            except Exception as e:  # noqa: BLE001
                fails += 1
                print("FAIL", name, repr(e))
    print("OK" if not fails else f"{fails} FAILED")
    raise SystemExit(1 if fails else 0)
