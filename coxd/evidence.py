"""Live-evidence gate (slice 1) — drive the change against the app on DEMO data.

An optional per-repo registry key `evidence` names the command that starts the app on
seeded demo data and runs a smoke check. It is either a non-empty string or
`{"command": str, "timeout_s": int, "artifacts": [relative paths/globs]}`. The command
prints `EVIDENCE_VERDICT: go|no-go|inconclusive|no-surface` (last marker wins) and may
print `EVIDENCE_ARTIFACT: <path relative to the worktree>` lines. Without a marker a bare
exit 0 is NOT `go` (it is `inconclusive`); a non-zero exit is `no-go`. A repo with no
`evidence` key behaves exactly as before. Artifacts must be demo data only; the PR body
section is built by `_build_body`, so it passes the PII gate like the rest of the body.
"""
from __future__ import annotations

import glob
import re
import subprocess
from pathlib import Path

import envscrub
import sandbox

VERDICTS = ("go", "no-go", "inconclusive", "no-surface")
DEFAULT_TIMEOUT_S = 600
MAX_TIMEOUT_S = 3600
MAX_ARTIFACTS = 10
LOG_TAIL_CHARS = 1500

_VERDICT_RE = re.compile(r"^\s*EVIDENCE_VERDICT:\s*(\S+)\s*$", re.IGNORECASE | re.MULTILINE)
_ARTIFACT_RE = re.compile(r"^\s*EVIDENCE_ARTIFACT:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


def _spec(entry: dict | None) -> dict | None:
    raw = (entry or {}).get("evidence")
    if isinstance(raw, str):
        return {"command": raw.strip()} if raw.strip() else None
    if isinstance(raw, dict):
        cmd = raw.get("command")
        if isinstance(cmd, str) and cmd.strip():
            return {**raw, "command": cmd.strip()}
    return None


def evidence_cmd(entry: dict | None) -> str | None:
    """The configured evidence command, or None (absent/invalid → feature off)."""
    spec = _spec(entry)
    return spec["command"] if spec else None


def _timeout(spec: dict) -> int:
    t = spec.get("timeout_s")
    if isinstance(t, bool) or not isinstance(t, int) or t <= 0:
        return DEFAULT_TIMEOUT_S
    return min(t, MAX_TIMEOUT_S)


def _safe_rel(p: str) -> bool:
    if not p or p.startswith(("/", "~", "\\")) or "\x00" in p or re.match(r"^[A-Za-z]:", p):
        return False
    return ".." not in Path(p.replace("\\", "/")).parts


def clean_artifacts(paths: list[str]) -> list[str]:
    out: list[str] = []
    for p in paths:
        p = p.strip()
        if _safe_rel(p) and p not in out:
            out.append(p)
    return out[:MAX_ARTIFACTS]


def parse_verdict(stdout: str, returncode: int | None) -> tuple[str, list[str]]:
    """(verdict, artifacts) from the command's output + exit code."""
    stdout = stdout or ""
    artifacts = clean_artifacts(_ARTIFACT_RE.findall(stdout))
    marks = _VERDICT_RE.findall(stdout)
    if marks:
        v = marks[-1].lower()
        return (v if v in VERDICTS else "inconclusive"), artifacts
    if returncode is None:
        return "inconclusive", artifacts
    return ("inconclusive" if returncode == 0 else "no-go"), artifacts


def _tail(text: str) -> str:
    return (text or "").strip()[-LOG_TAIL_CHARS:]


def run_evidence(wt: Path, entry: dict) -> dict:
    """Run the configured command in the sandbox with a scrubbed env. Never raises:
    a timeout/crash is `inconclusive`. Returns {verdict, artifacts, log_tail, command}."""
    spec = _spec(entry)
    if spec is None:
        raise ValueError("no evidence command configured")
    cmd = spec["command"]
    try:
        r = subprocess.run(sandbox.wrap(["sh", "-c", cmd]), cwd=wt,
                           capture_output=True, text=True, timeout=_timeout(spec),
                           env=envscrub.scrubbed_env(entry.get("gate_env") or {}),
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as e:
        out = e.stdout or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
        return {"verdict": "inconclusive", "artifacts": [],
                "log_tail": _tail(out + "\n[evidence command timed out]"), "command": cmd}
    except Exception as e:  # noqa: BLE001 — evidence never fails a task
        return {"verdict": "inconclusive", "artifacts": [],
                "log_tail": _tail(f"[evidence command failed to run: {type(e).__name__}]"),
                "command": cmd}
    verdict, artifacts = parse_verdict(r.stdout, r.returncode)
    globs = [g for g in (spec.get("artifacts") or []) if isinstance(g, str) and _safe_rel(g)]
    for g in globs:
        for m in sorted(glob.glob(g, root_dir=wt, recursive=True)):
            # skip symlinks / anything resolving outside the worktree
            if (wt / m).is_symlink() or not (wt / m).resolve().is_relative_to(wt.resolve()):
                continue
            artifacts.append(m)
    return {"verdict": verdict, "artifacts": clean_artifacts(artifacts),
            "log_tail": _tail((r.stdout or "") + "\n" + (r.stderr or "")), "command": cmd}


def latest(events: list[dict]) -> dict | None:
    """Data of the most recent `evidence` event, or None."""
    for e in reversed(events or []):
        if e.get("kind") == "evidence" and isinstance(e.get("data"), dict):
            return e["data"]
    return None


_ICON = {"go": "✅", "no-go": "❌", "inconclusive": "❔", "no-surface": "➖"}


def section(ev: dict | None, include_log: bool = True) -> str:
    """The PR-body "Live evidence" section ('' when no evidence event exists)."""
    if not ev:
        return ""
    v = str(ev.get("verdict") or "inconclusive")
    if v not in VERDICTS:
        v = "inconclusive"
    out = ["\n### Live evidence", f"{_ICON[v]} Verdict: **{v}**"]
    arts = clean_artifacts([a for a in (ev.get("artifacts") or []) if isinstance(a, str)])
    if arts:
        out.append("Artifacts (demo data only):")
        out += [f"- `{a}`" for a in arts]
    log = _tail(str(ev.get("log_tail") or ""))
    if include_log and log:
        out.append("\n<details><summary>Evidence run output (tail)</summary>\n\n```\n"
                   + log.replace("```", "'''") + "\n```\n</details>")
    return "\n".join(out)
