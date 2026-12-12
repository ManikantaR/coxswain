"""Worker Stop-hook: a cheap, deterministic done-check before a session may end (#255).

When the worker tries to stop, run the task's own definition of done: the registry's
test/lint/build commands pass in the worktree, the branch has at least one commit, and
the branch added no TODO/FIXME. If not, block the stop with the failure text so the
worker keeps going — at most `MAX_CONTINUES` extra continues, then let the task end
normally (the real gate reports as today). No LLM calls; the gate/review/ship stages
are untouched. Per-repo off switch: registry `stop_hook: false`.
"""
from __future__ import annotations

import asyncio
import re
import subprocess
from collections.abc import Callable
from pathlib import Path

import envscrub
import gate
import sandbox

MAX_CONTINUES = 2
HOOK_TIMEOUT_S = 1800.0      # HookMatcher timeout; the SDK default (60s) is too short for a test run
_CMD_TIMEOUT_S = 600
_MAX_TEXT = 1500
_PER_CMD_TAIL = 500
_TODO_RE = re.compile(r"\b(TODO|FIXME)\b")

Emit = Callable[[str, dict], None]


def enabled(entry: dict | None) -> bool:
    """On by default; only a literal `stop_hook: false` in the repo's registry entry turns it off."""
    if entry is None:
        return False
    return entry.get("stop_hook") is not False


def _gate_command(name: str, cmd: str, entry: dict, base: str) -> str:
    if entry.get("runner") == "turbo":  # same affected-only scope as gate.run_gate
        return f"node_modules/.bin/turbo run {name} --filter='[{base}]'"
    return cmd


def _check_commands(worktree: Path, entry: dict, base: str) -> list[str]:
    problems: list[str] = []
    env = envscrub.scrubbed_env(entry.get("gate_env") or {})  # runs worker-written code
    for name in ("test", "lint", "build"):
        cmd = entry.get(name)
        if not cmd or not isinstance(cmd, str):  # absent / deliberately-none: nothing to run
            continue
        cmd = _gate_command(name, cmd, entry, base)
        try:
            r = subprocess.run(sandbox.wrap(["sh", "-c", cmd]), cwd=worktree, capture_output=True,
                               text=True, env=env, timeout=_CMD_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            problems.append(f"`{name}` command timed out after {_CMD_TIMEOUT_S}s")
            break
        if r.returncode != 0:
            tail = (r.stderr or r.stdout or "").strip()[-_PER_CMD_TAIL:]
            problems.append(f"`{name}` command failed (exit {r.returncode}):\n{tail}")
            break  # like the gate: the first red step is the one to fix
    return problems


def _check_commits(worktree: Path, base: str) -> str | None:
    r = sandbox.run_in_worktree(["git", "rev-list", "--count", f"{base}..HEAD"], worktree)
    if r.returncode != 0:  # base unresolvable — can't tell, don't nag
        return None
    try:
        n = int(r.stdout.strip())
    except ValueError:
        return None
    return None if n > 0 else "no commit on this branch yet — commit your work (do not push)"


def _check_todos(worktree: Path, base: str) -> str | None:
    mb = sandbox.run_in_worktree(["git", "merge-base", base, "HEAD"], worktree)
    if mb.returncode != 0:
        return None
    # merge-base vs the working tree: covers committed AND uncommitted changes to tracked files
    d = sandbox.run_in_worktree(["git", "diff", "-U0", mb.stdout.strip()], worktree)
    if d.returncode != 0:
        return None
    hits: list[str] = []
    cur = "?"
    for line in d.stdout.splitlines():
        if line.startswith("+++ "):
            cur = line[4:].removeprefix("b/")
        elif line.startswith("+") and _TODO_RE.search(line):
            if cur not in hits:
                hits.append(cur)
    if not hits:
        return None
    return "this branch added TODO/FIXME comments (resolve them) in: " + ", ".join(hits[:10])


def check_done(worktree: Path, entry: dict) -> tuple[bool, str]:
    """(ok, failure text). Blocking; call from a thread."""
    base = gate._base_ref(worktree)
    problems = _check_commands(worktree, entry, base)
    for p in (_check_commits(worktree, base), _check_todos(worktree, base)):
        if p:
            problems.append(p)
    if not problems:
        return True, ""
    text = ("Not done yet — the definition-of-done check failed. Fix these, then finish:\n"
            + "\n".join(f"- {p}" for p in problems))
    return False, text[:_MAX_TEXT]


class StopState:
    """Per-session counter; the hook is rebuilt for each run_worker so it starts at 0."""
    def __init__(self) -> None:
        self.continues = 0


def make_stop_hook(worktree: Path, entry: dict, emit: Emit,
                   max_continues: int = MAX_CONTINUES, state: StopState | None = None):
    state = state if state is not None else StopState()

    async def hook(input_data: dict, tool_use_id: str | None, context: object):
        # NB: `stop_hook_active` only says a continue is already in flight; it is NOT a
        # reason to allow the stop — our own counter bounds the loop.
        try:
            ok, text = await asyncio.to_thread(check_done, worktree, entry)
        except Exception as e:  # a broken check must never wedge a worker: fail open
            emit("stop-hook", {"passed": None, "continues": state.continues,
                               "gave_up": False, "error": f"{type(e).__name__}: {e}"[:200]})
            return {}
        if ok:
            emit("stop-hook", {"passed": True, "continues": state.continues})
            return {}
        if state.continues >= max_continues:
            emit("stop-hook", {"passed": False, "continues": state.continues, "gave_up": True})
            return {}
        state.continues += 1
        emit("stop-hook", {"passed": False, "continues": state.continues, "gave_up": False})
        return {"decision": "block", "reason": text}

    hook.state = state  # type: ignore[attr-defined]
    return hook
