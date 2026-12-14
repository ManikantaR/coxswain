"""Triage of review findings: which ones the worker may fix unattended (`auto-fix`) and
which need the owner (`ask-user`). Pure functions; the policy is enforced here in code,
not just in the reviewer prompt.

Conservative on purpose: `auto-fix` survives only for high-severity correctness findings
in a file that is already in the diff. A missing, invalid or non-string `action` is
`ask-user`, as is every auto-fix that fails the check.
"""
from __future__ import annotations

import posixpath

AUTO_FIX, ASK_USER, NO_OP = "auto-fix", "ask-user", "no-op"
VALID = (AUTO_FIX, ASK_USER, NO_OP)


def _path(p: object) -> str | None:
    if not isinstance(p, str) or not p.strip():
        return None
    p = posixpath.normpath(p.strip())
    for pre in ("a/", "b/"):  # diff-style prefixes the reviewer may echo
        if p.startswith(pre):
            p = p[len(pre):]
            break
    return p.lstrip("/") or None


def _auto_ok(f: dict, diff_files: set[str]) -> bool:
    if f.get("severity") != "high" or f.get("pillar") != "correctness":
        return False
    p = _path(f.get("file"))
    if p is None:
        return False
    return p in diff_files or p in {_path(d) for d in diff_files}


def normalize(findings: object, diff_files: set[str] | frozenset[str] | None) -> list[dict]:
    """A new list where every finding is a dict carrying a valid `action`."""
    files = set(diff_files or ())
    out: list[dict] = []
    for f in findings if isinstance(findings, list) else []:
        if not isinstance(f, dict):
            f = {"summary": str(f)}
        f = dict(f)
        act = f.get("action")
        if not isinstance(act, str) or act not in VALID:
            act = ASK_USER
        if act == AUTO_FIX and not _auto_ok(f, files):
            act = ASK_USER
        f["action"] = act
        out.append(f)
    return out


def needs_user(findings: list[dict]) -> bool:
    return any(f.get("action", ASK_USER) not in (AUTO_FIX, NO_OP) for f in findings)


def autofix_list(findings: list[dict]) -> list[dict]:
    return [f for f in findings if f.get("action") == AUTO_FIX]


def can_auto_fix(findings: list[dict]) -> bool:
    """True when there is something to auto-fix and nothing needs the owner."""
    return bool(autofix_list(findings)) and not needs_user(findings)
