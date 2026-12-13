"""Compounding repo-rules (ported from cox/rules.py, DESIGN-V35).

Cherny's "write the rule, not the correction": every review finding or captain
correction can become a durable one-line rule so the implementer stops
repeating it. Rules live in coxd's registry home (never the per-task worktree,
which is thrown away), keyed by repo, and are injected into every future
implementer brief for that repo. Append-only and captain-curated — mirrors the
"typed needs-human, no dumping ground" discipline, so this file stays a short
list of real lessons.
"""

from __future__ import annotations

import datetime
import logging
import os
import re
from pathlib import Path

import registry

log = logging.getLogger("coxd.rules")

DEFAULT_TOKEN_BUDGET = 5000  # always-loaded rule tokens per repo (COXD_RULES_TOKEN_BUDGET)
AGENTS_HEADING = "## Learned rules"


def rules_path(repo: str) -> Path:
    safe = (repo or "unknown").replace("/", "-")
    return registry.home() / "rules" / f"{safe}.md"


def retired_path(repo: str) -> Path:
    """Audit trail of retired rules (+ the reason each was retired)."""
    safe = (repo or "unknown").replace("/", "-")
    return registry.home() / "rules" / "retired" / f"{safe}.md"


def _norm(text: str) -> str:
    return " ".join((text or "").split())


def add_rule(repo: str, text: str) -> bool:
    """Append a one-line rule for *repo*. Returns False for empty/duplicate text."""
    text = _norm(text)
    if not text:
        return False
    existing = {_rule_text(ln) for ln in list_rules(repo)}
    if text in existing:
        return False
    p = rules_path(repo)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(f"- {text}  ({datetime.date.today().isoformat()})\n")
    return True


def list_rules(repo: str) -> list[str]:
    p = rules_path(repo)
    if not p.exists():
        return []
    return [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _rule_text(line: str) -> str:
    """Strip the leading '- ' and trailing '(date)' for dedupe/display."""
    s = line.strip().lstrip("-").strip()
    if s.endswith(")") and "(" in s:
        s = s[: s.rfind("(")].strip()
    return s


def known_repos() -> list[str]:
    """Repos that currently have a rules file (stem of rules/<repo>.md)."""
    d = registry.home() / "rules"
    return sorted(p.stem for p in d.glob("*.md")) if d.is_dir() else []


def estimate_tokens(text: str) -> int:
    """Cheap, deterministic token estimate (~4 chars/token, never 0 for non-empty)."""
    n = len(text or "")
    return max(1, (n + 3) // 4) if n else 0


def budget(repo: str) -> int:
    """Per-repo token budget for always-loaded rules. Registry entry key
    `rules_token_budget` overrides COXD_RULES_TOKEN_BUDGET (default ~5k)."""
    entry = registry.load(repo) or {}
    for v in (entry.get("rules_token_budget"), os.environ.get("COXD_RULES_TOKEN_BUDGET")):
        try:
            if v is not None and int(v) > 0:
                return int(v)
        except (TypeError, ValueError):
            continue
    return DEFAULT_TOKEN_BUDGET


def rule_costs(repo: str) -> list[dict]:
    """Each loaded rule with the tokens it costs every implementer brief."""
    return [{"rule": _rule_text(ln), "tokens": estimate_tokens(ln)} for ln in list_rules(repo)]


def total_tokens(repo: str) -> int:
    return sum(c["tokens"] for c in rule_costs(repo))


def over_budget(repo: str) -> bool:
    return total_tokens(repo) > budget(repo)


def budget_status(repo: str) -> dict:
    total, cap = total_tokens(repo), budget(repo)
    return {"repo": repo, "tokens": total, "budget": cap, "over_budget": total > cap,
            "rules": rule_costs(repo)}


def is_retired(repo: str, text: str) -> bool:
    p = retired_path(repo)
    if not p.exists():
        return False
    want = _norm(text)
    return any(_retired_text(ln) == want for ln in p.read_text(encoding="utf-8").splitlines())


def _retired_text(line: str) -> str:
    s = line.strip().lstrip("-").strip()
    return s.split("  (retired ", 1)[0].strip()


def retire_rule(repo: str, text: str, reason: str) -> bool:
    """Retire a rule: drop it from the loaded set and keep an audit line with the
    *reason* (evidence it caused harm or is stale). A reason is mandatory. Returns
    False if the rule is not currently loaded."""
    reason = _norm(reason)
    if not reason:
        raise ValueError("a retire reason is required")
    want = _norm(text)
    if not want:
        return False
    p = rules_path(repo)
    if not p.exists():
        return False
    lines = p.read_text(encoding="utf-8").splitlines()
    keep = [ln for ln in lines if not (ln.strip() and _rule_text(ln) == want)]
    if len(keep) == len(lines):
        return False
    p.write_text("".join(f"{ln}\n" for ln in keep), encoding="utf-8")
    rp = retired_path(repo)
    rp.parent.mkdir(parents=True, exist_ok=True)
    with rp.open("a", encoding="utf-8") as f:
        f.write(f"- {want}  (retired {datetime.date.today().isoformat()}) — reason: {reason}\n")
    return True


def agents_line(rule_text: str) -> str:
    return f"- {_norm(rule_text)}"


def _section_bounds(lines: list[str]) -> tuple[int, int] | None:
    """(start, end) of the managed '## Learned rules' section: heading line index and
    the index of the next level-1/2 heading (or EOF)."""
    for i, ln in enumerate(lines):
        if ln.strip().lower() == AGENTS_HEADING.lower():
            j = i + 1
            while j < len(lines) and not re.match(r"#{1,2}\s", lines[j]):
                j += 1
            return i, j
    return None


def render_agents_md(existing: str, rule_text: str) -> str:
    """AGENTS.md content with *rule_text* added under the managed '## Learned rules'
    section (created at the end if missing). Idempotent: an already-present rule
    leaves the content unchanged."""
    line = agents_line(rule_text)
    if line == "-":
        return existing
    lines = (existing or "").splitlines()
    b = _section_bounds(lines)
    if b is None:
        body = (existing or "").rstrip("\n")
        sep = "\n\n" if body else ""
        return f"{body}{sep}{AGENTS_HEADING}\n\n{line}\n"
    start, end = b
    if any(ln.strip() == line for ln in lines[start + 1:end]):
        return existing
    ins = end
    while ins > start + 1 and not lines[ins - 1].strip():
        ins -= 1  # keep trailing blank lines after the new bullet
    lines.insert(ins, line)
    if ins == start + 1:  # heading directly followed by the bullet: add a blank line
        lines.insert(ins, "")
    return "\n".join(lines) + "\n"


def remove_from_agents_md(existing: str, rule_text: str) -> str:
    """Inverse of render_agents_md (retire): drop the rule's bullet from the managed
    section; drop the section heading too if that leaves it empty."""
    line = agents_line(rule_text)
    lines = (existing or "").splitlines()
    b = _section_bounds(lines)
    if b is None:
        return existing
    start, end = b
    kept = [ln for k, ln in enumerate(lines)
            if not (start < k < end and ln.strip() == line)]
    if len(kept) == len(lines):
        return existing
    b2 = _section_bounds(kept)
    if b2 and not any(ln.strip() for ln in kept[b2[0] + 1:b2[1]]):
        del kept[b2[0]:b2[1]]
        while kept and not kept[-1].strip():
            kept.pop()
    return "\n".join(kept) + "\n" if kept else ""


def rules_block(repo: str) -> str:
    """The brief section injected into every implementer prompt for *repo* (active,
    i.e. non-retired, rules only). Flags the set loudly when it is over budget."""
    lines = list_rules(repo)
    if not lines:
        return ""
    head = "## Learned rules for this repo — do NOT repeat these past mistakes\n"
    total, cap = total_tokens(repo), budget(repo)
    if total > cap:
        log.warning("rules for %s over budget: ~%d tokens > %d", repo, total, cap)
        head += (f"(rules over budget: ~{total} tokens > {cap} — "
                 "the captain should retire stale rules)\n")
    return head + "\n".join(lines)
