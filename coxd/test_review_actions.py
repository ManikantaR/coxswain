"""review_actions: auto-fix is kept only for high/correctness findings in the diff.

Standalone: cd coxd && python test_review_actions.py   (also runs under pytest)
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import review_actions as ra  # noqa: E402

FILES = {"src/example.py"}


def F(**k):
    base = {"severity": "high", "pillar": "correctness", "file": "src/example.py",
            "summary": "s", "action": "auto-fix"}
    base.update(k)
    return base


def act(f, files=FILES):
    return ra.normalize([f], files)[0]["action"]


def test_missing_action_is_ask_user():
    f = F()
    del f["action"]
    assert act(f) == "ask-user"


def test_invalid_action_is_ask_user():
    assert act(F(action="yolo")) == "ask-user"
    assert act(F(action=["auto-fix"])) == "ask-user"
    assert act(F(action=None)) == "ask-user"


def test_non_dict_finding_is_ask_user():
    out = ra.normalize(["oops"], FILES)
    assert out[0]["action"] == "ask-user"


def test_auto_fix_downgrades():
    assert act(F(severity="med")) == "ask-user"
    assert act(F(pillar="security")) == "ask-user"
    assert act(F(file="src/other.py")) == "ask-user"
    assert act(F(file=None)) == "ask-user"
    assert act(F(), files=set()) == "ask-user"  # unknown diff fails closed


def test_valid_auto_fix_kept_and_path_prefix_tolerated():
    assert act(F()) == "auto-fix"
    assert act(F(file="./src/example.py")) == "auto-fix"
    assert act(F(file="b/src/example.py")) == "auto-fix"


def test_no_op_and_ask_user_preserved():
    assert act(F(action="no-op", severity="low")) == "no-op"
    assert act(F(action="ask-user")) == "ask-user"


def test_input_not_mutated():
    f = F(severity="med")
    ra.normalize([f], FILES)
    assert f["action"] == "auto-fix"


def test_routing_helpers():
    a, n, u = (ra.normalize([F(), F(action="no-op"), F(action="ask-user")], FILES))
    assert ra.can_auto_fix([a]) and ra.can_auto_fix([a, n])
    assert not ra.can_auto_fix([a, u]) and ra.needs_user([a, u])
    assert not ra.can_auto_fix([n])  # nothing actionable -> not an auto-fix round
    assert not ra.can_auto_fix([])
    assert ra.autofix_list([a, n, u]) == [a]


if __name__ == "__main__":
    for k, v in sorted(globals().items()):
        if k.startswith("test_"):
            v()
            print("ok", k)
