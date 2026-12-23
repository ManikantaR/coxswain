"""Push + open PR (DESIGN-V35; survives the pivot).

The control plane pushes and opens the PR — workers never can (the no-push hook).
If the repo has no GitHub remote (a local/scratch repo), this is a no-op and the
task is simply pr_ready-local. Never raises into the loop; a push/PR failure
becomes a typed needs-human reason the caller can route.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import evidence
import gate
import greenlight
import pii
import pii_health
import registry
import sandbox
import store

_TEST_PATH_MARKERS = ("__tests__/", ".spec.ts", ".spec.tsx", ".test.ts", ".test.tsx")


def _has_gh_remote(repo_path: Path) -> bool:
    r = subprocess.run(["git", "remote", "get-url", "origin"], cwd=repo_path,
                       capture_output=True, text=True)
    return r.returncode == 0 and ("github.com" in r.stdout or "git@" in r.stdout)


def _diff_stat_lines(wt: Path, base: str) -> list[str]:
    r = sandbox.run_in_worktree(["git", "diff", "--stat", f"{base}...HEAD"], wt)
    return [ln for ln in r.stdout.splitlines() if ln.strip()]


def _new_test_count(wt: Path, base: str) -> int:
    """Heuristic count of NEW test cases: added lines opening an `it(`/`test(` block
    in a touched test file. Not exact (doesn't catch every runner's syntax, e.g.
    pytest), but cheap, honest, and right for this (TS/JS) codebase — a count, never
    a coverage-% claim we can't actually compute here."""
    r = sandbox.run_in_worktree(
        ["git", "diff", f"{base}...HEAD", "--",
         "*.spec.ts", "*.spec.tsx", "*.test.ts", "*.test.tsx", "**/__tests__/**"], wt)
    pattern = re.compile(r"^\+\s*(it|test)(\.\w+)?\(")
    return sum(1 for ln in r.stdout.splitlines() if pattern.match(ln))


def _test_evidence(wt: Path) -> str:
    """Cheap, honest proxy for 'were tests written' — a diff-stat of test files
    (never a claim about coverage %, which we can't compute without a coverage
    run). If no test files changed at all, say so plainly rather than omit it."""
    base = gate._base_ref(wt)
    all_lines = _diff_stat_lines(wt, base)
    test_lines = [ln for ln in all_lines if any(m in ln for m in _TEST_PATH_MARKERS)]
    if not test_lines:
        return "_No test files were added or modified in this change._"
    new_count = _new_test_count(wt, base)
    header = f"**{new_count} new test case(s) added** (heuristic count):\n" if new_count else ""
    return header + "```\n" + "\n".join(test_lines) + "\n```"


def _gate_checklist(gate_steps: dict) -> str:
    if not gate_steps:
        return "_Gate results unavailable._"
    icon = {"ok": "✅", "red": "❌", "skip": "⏭️ skipped", "none": "n/a (no check configured)"}
    return "\n".join(f"- {icon.get(v, v)} `{k}`" for k, v in gate_steps.items())


def _review_section(verdict: str | None, findings: list[dict]) -> str:
    if not verdict:
        return ""
    lines = [f"**Review verdict:** {verdict}"]
    if findings:
        lines.append("\nFindings (advisory — did not block landing):")
        for f in findings:
            loc = f"{f.get('file', '')}:{f.get('line', '')}".strip(":")
            lines.append(f"- [{f.get('severity', '?')}/{f.get('pillar', '?')}]"
                         f"{f' {loc} —' if loc else ''} {f.get('summary', '')}")
    return "\n".join(lines)


def _review_counts_section(verdict: str | None, findings: list[dict]) -> str:
    """Redacted stand-in for _review_section: verdict + a count of findings by severity,
    never any finding text (that is what may carry a personal name). Verdict/severity are
    normalised to the known enums so no free text from the reviewer can ride along."""
    if not verdict:
        return ""
    v = verdict if verdict in ("approve", "fix", "reject") else "unknown"
    counts = {"high": 0, "med": 0, "low": 0, "other": 0}
    for f in findings:
        sev = f.get("severity") if isinstance(f, dict) else None
        counts[sev if sev in counts else "other"] += 1
    parts = [f"{n} {k}" for k, n in counts.items() if n]
    lines = [f"**Review verdict:** {v}"]
    lines.append(f"\nFindings: {', '.join(parts) if parts else 'none'} "
                 "(details withheld from this PR body by the PII filter; see the task record)")
    return "\n".join(lines)


_SUMMARY_MAX_CHARS = 2000

# Code to leave untouched: a fenced block (an unclosed fence runs to end of text), or an
# inline backtick span on a single line.
_CODE_RE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.DOTALL)
_REF_URL_RE = re.compile(
    r"https://github\.com/[A-Za-z0-9_.-]+/([A-Za-z0-9_.-]+)/(?:issues|pull)/(\d+)"
    r"(?:/?(?:#[\w-]*)?)(?![\w/])", re.IGNORECASE)
_REF_SHORT_RE = re.compile(
    r"(?<![\w/.@-])[A-Za-z0-9_.-]+/([A-Za-z0-9_.-]+)#(\d+)\b")


def _normalise_refs(text: str, own_repo: str) -> str:
    """Rewrite GitHub issue/PR references (full URLs and `owner/repo#N`) to `#N` when the repo is
    the task's own, else `repo#N`, so an owner/org name never reaches the PII scan via a
    reference. Fenced blocks and inline code spans are left untouched."""
    if not text:
        return text
    own = (own_repo or "").lower()

    def sub(m: re.Match) -> str:
        repo, n = m.group(1), m.group(2)
        return f"#{n}" if repo.lower() == own else f"{repo}#{n}"

    def norm(seg: str) -> str:
        return _REF_SHORT_RE.sub(sub, _REF_URL_RE.sub(sub, seg))

    out, pos = [], 0
    for m in _CODE_RE.finditer(text):
        out.append(norm(text[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(norm(text[pos:]))
    return "".join(out)


def _diff_stat(wt: Path, base: str = "origin/main") -> tuple[list[str], int, int]:
    """Files changed + total +/- for the branch vs base — the greenlight diff-size
    input. Best-effort; a git failure yields an empty stat."""
    r = sandbox.run_in_worktree(["git", "diff", "--numstat", f"{base}...HEAD"], wt)
    files: list[str] = []
    added = deleted = 0
    if r.returncode == 0:
        for line in r.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                a, d, path = parts
                files.append(path)
                added += int(a) if a.isdigit() else 0
                deleted += int(d) if d.isdigit() else 0
    return files, added, deleted


def _greenlight(t: dict, wt: Path) -> tuple[str, str, list[str]]:
    """(tier, header) for this PR from coxd's own signal (gate green by construction,
    review verdict/findings, diff size, per-repo sacred_globs). Advisory — a failure
    here never blocks the ship."""
    try:
        entry = registry.load(t["repo"]) or {}
        files, added, deleted = _diff_stat(wt, f"origin/{entry.get('target_branch', 'main')}")
        findings = json.loads(t.get("review_findings") or "[]")
        ev = evidence.latest(store.events(t["id"]))
        tier, reasons = greenlight.tier(findings, t.get("review_verdict"),
                                        files, added, deleted, entry.get("sacred_globs") or [],
                                        evidence=(ev or {}).get("verdict"))
        return tier, greenlight.header(tier, reasons, findings), list(reasons)
    except Exception:  # noqa: BLE001 — greenlight is advisory, never fail a ship over it
        return "", "", []


def _build_body(t: dict, wt: Path, gl_header: str = "", redact_findings: bool = False) -> str:
    own_repo = t.get("repo") or ""
    summary = _normalise_refs(t.get("summary") or "", own_repo) \
        or "_(worker produced no summary text)_"
    if len(summary) > _SUMMARY_MAX_CHARS:
        summary = summary[:_SUMMARY_MAX_CHARS].rstrip() + "\n\n_(summary truncated)_"
    gate_steps = json.loads(t.get("gate_steps") or "{}")
    verdict = t.get("review_verdict")
    findings = json.loads(t.get("review_findings") or "[]")
    findings = [{**f, "summary": _normalise_refs(str(f.get("summary", "")), own_repo)}
                if isinstance(f, dict) and f.get("summary") else f for f in findings]

    sections = [
        *([gl_header, "\n---"] if gl_header else []),
        summary,
        "\n---\n### Test evidence",
        _test_evidence(wt),
        "\n### Gate results",
        _gate_checklist(gate_steps),
    ]
    try:
        ev_section = evidence.section(evidence.latest(store.events(t["id"])),
                                      include_log=not redact_findings)
    except Exception:  # noqa: BLE001 — evidence is advisory
        ev_section = ""
    if ev_section:
        sections.append(ev_section)
    test_output = t.get("test_output")
    if test_output:
        sections += ["\n<details><summary>Test run output (tail)</summary>\n\n```\n"
                     + test_output + "\n```\n</details>"]
    review = (_review_counts_section(verdict, findings) if redact_findings
              else _review_section(verdict, findings))
    if review:
        sections += ["\n### Review", review]
    sections += [f"\n---\nDispatched via coxd (`{t['id']}`) · cost ${t['cost'] or 0:.3f} · 🤖 coxd"]
    return "\n".join(sections)


def _pr_title(t: dict) -> str:
    """PR title from the captain's raw intent — never the prepended rules block.
    Older tasks predate the `intent` column; fall back to stripping a leading
    rules block off `brief`. Trailing 'GitHub issue: <url>' is dropped so the
    title stays the intent, not a URL."""
    src = t.get("intent") or t.get("brief") or ""
    lines = [ln for ln in src.strip().splitlines() if ln.strip()]
    # Skip a leading learned-rules block if this is a legacy row without intent.
    if lines and lines[0].lstrip().startswith("## Learned rules"):
        lines = [ln for ln in lines[1:] if not ln.lstrip().startswith("- ")]
    first = (lines[0] if lines else "coxd task").strip()
    first = re.split(r"\s*GitHub issue:\s*", first, maxsplit=1)[0].strip() or first
    if t.get("lane") == "agy-handoff":
        return ("[agy] " + first)[:70]
    return first[:70]


_HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _added_lines(diff: str) -> dict[str, str]:
    """Added lines only of unified-diff text, keyed by file path. Hunk-aware: line
    counts from each `@@` header decide what is content, so an added line that merely
    looks like a `+++ ` header (or `--- `) is still scanned. Splits on newline only."""
    out: dict[str, list[str]] = {}
    cur: str | None = None
    old = new = 0
    for ln in diff.split("\n"):
        if old > 0 or new > 0:  # inside a hunk body
            if ln.startswith("+"):
                new -= 1
                if cur is not None:
                    out[cur].append(ln[1:])
            elif ln.startswith("-"):
                old -= 1
            elif ln.startswith("\\"):
                pass  # "\ No newline at end of file"
            else:
                old -= 1
                new -= 1
            continue
        if ln.startswith("\x01") or ln.startswith("diff --git"):
            cur = None
        elif ln.startswith("+++ "):
            p = ln[4:].strip()
            if len(p) > 1 and p.startswith('"') and p.endswith('"'):
                p = p[1:-1]  # quoted (tab/quote/backslash); quotePath=false handles UTF-8
            if p == "/dev/null":
                cur = None
            else:
                cur = p[2:] if p.startswith("b/") else p
                out.setdefault(cur, [])
        else:
            m = _HUNK_RE.match(ln)
            if m:
                old = int(m.group(1)) if m.group(1) is not None else 1
                new = int(m.group(2)) if m.group(2) is not None else 1
    return {k: "\n".join(v) for k, v in out.items()}


def _git_text(repo_path: Path, *args: str) -> str:
    """Run git in the MAIN checkout (never the worker-owned worktree); raise on failure.
    Output decoded with errors='replace' so non-UTF-8 bytes can't crash the scan."""
    r = subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=repo_path,
                       capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed")
    return r.stdout.decode("utf-8", errors="replace")


_PATCH_FLAGS = ("--no-color", "-U0", "--text", "--no-ext-diff", "--no-textconv")


def _resolve_base(repo_path: Path, preferred: str | None = None) -> str:
    """The base the worktree was branched from: the registry's explicit target branch,
    else origin/HEAD, origin/main, origin/master. Raises (fail closed) if none resolves."""
    cands = ([f"origin/{preferred}"] if preferred else []) + [
        "origin/HEAD", "origin/main", "origin/master"]
    for ref in cands:
        r = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                           cwd=repo_path, capture_output=True)
        if r.returncode == 0:
            return ref
    raise RuntimeError("no base ref resolves")


def _fetch_target(repo_path: Path, target: str | None) -> None:
    """Refresh origin's target branch in the main checkout so the scan base is current
    (a stale origin/<target> makes everything merged into main since the task started
    look like the task's own change). Scratch repos with no remote → skip. A repo WITH
    a remote whose fetch fails raises — the scan fails closed (pii-scan-error)."""
    if not _git_text(repo_path, "remote").split():
        return
    if target and not target.startswith("-"):
        args = ["fetch", "--quiet", "origin", target]
    else:
        args = ["fetch", "--quiet", "origin"]
    r = subprocess.run(["git", *args], cwd=repo_path, capture_output=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError("git fetch failed")


def _merge_own(repo_path: Path, base: str, ref: str) -> tuple[dict[str, str], set[str]]:
    """What the merge commits in base..ref add that is NOT content brought in from the
    merged-in parent(s): conflict resolutions / manual edits made in the merge. A merge's
    first-parent patch alone would show everything the other side brought (e.g. main
    merged into the branch), which is not this task's change. Returns
    ({path: added text}, {paths newly added by the merge itself})."""
    out: dict[str, str] = {}
    added: set[str] = set()
    merges = _git_text(repo_path, "log", "--merges", "--format=%H %P", f"{base}..{ref}")
    for ln in merges.splitlines():
        m, first, *others = ln.split()
        mine = _added_lines(_git_text(repo_path, "diff", *_PATCH_FLAGS, first, m))
        theirs: dict[str, set[str]] = {}
        theirs_paths: set[str] = set()
        for o in others:
            patch = _git_text(repo_path, "diff", *_PATCH_FLAGS, first, o)
            for pth, txt in _added_lines(patch).items():
                theirs.setdefault(pth, set()).update(txt.split("\n"))
            theirs_paths.update(x for x in _git_text(
                repo_path, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=AC",
                first, o).split("\0") if x)
        for pth, txt in mine.items():
            own = "\n".join(x for x in txt.split("\n") if x not in theirs.get(pth, ()))
            if own.strip():
                out[pth] = out.get(pth, "") + "\n" + own
        added.update(x for x in _git_text(
            repo_path, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=AC",
            first, m).split("\0") if x and x not in theirs_paths)
    return out, added


def _pii_items(repo_path: Path, base: str, ref: str, title: str, body: str,
               deny: list[str] | None = None, exclude: list[str] | None = None,
               skip_out: dict[str, str | None] | None = None) -> dict[str, str]:
    """What publishing `ref` would expose, as scan items: each commit's own patch
    (add-then-remove history; merges diffed against the first parent), the net diff,
    changed file paths, every commit message, the PR title and body. Author/committer
    names are NOT scanned. Changed paths are scanned too; a path that itself hits is
    reported only as `path:<i>` / `diff:path:<i>`, never by name.
    If `skip_out` is given, it receives {diff location: path} for every diff whose path
    matches the `exclude` globs (gate._pii_skip_patterns: vendored/minified assets and generated
    migration metadata, where numeric rules don't apply). The
    value is None for a path that itself hits a rule — it must not be named."""
    _git_text(repo_path, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    _git_text(repo_path, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    # --no-merges: a merge commit's first-parent patch is everything the OTHER side
    # brought in (e.g. main merged into the branch), which is not this task's change.
    # Conflict resolutions made in a merge are still covered by the net diff below.
    patches = _git_text(repo_path, "log", "-p", "--no-merges", "--format=%x01%H",
                        *_PATCH_FLAGS, f"{base}..{ref}")
    merge_own, _ = _merge_own(repo_path, base, ref)
    net = _git_text(repo_path, "diff", *_PATCH_FLAGS, f"{base}...{ref}")
    names = (_git_text(repo_path, "log", "--name-only", "-z", "--format=", "--no-merges",
                       f"{base}..{ref}")
             + "\0" + _git_text(repo_path, "diff", "--name-only", "-z", f"{base}...{ref}"))
    paths = sorted({x for x in names.split("\0") if x} | set(merge_own))
    msgs = _git_text(repo_path, "log", "--format=%B%x00", f"{base}..{ref}")
    idx = {pth: i for i, pth in enumerate(paths)}
    dirty = {pth for pth in paths if pii.scan({"p": pth}, deny or [])}
    items: dict[str, str] = {}
    for pth in paths:
        items[f"path:{idx[pth]}"] = pth
    for added in (_added_lines(patches), merge_own, _added_lines(net)):
        for pth, txt in added.items():
            loc = f"diff:path:{idx[pth]}" if pth in dirty and pth in idx else f"diff:{pth}"
            items[loc] = items.get(loc, "") + "\n" + txt
            if skip_out is not None and exclude and pii.matches_any(pth, exclude):
                skip_out[loc] = None if pth in dirty else pth
    for i, msg in enumerate(x for x in msgs.split("\0") if x.strip()):
        items[f"commit:{i}"] = msg
    items["pr-title"] = title
    items["pr-body"] = body
    return items


def _added_paths(repo_path: Path, base: str, ref: str) -> list[str]:
    """Sorted paths ADDED anywhere in base..ref (any commit, even if later removed) or
    in the net diff."""
    flt = ("--name-only", "--no-renames", "--diff-filter=AC", "-z")  # rename/copy => add
    names = (_git_text(repo_path, "log", *flt, "--format=", "--no-merges", f"{base}..{ref}")
             + "\0" + _git_text(repo_path, "diff", *flt, f"{base}...{ref}"))
    return sorted({x for x in names.split("\0") if x} | _merge_own(repo_path, base, ref)[1])


def _pii_block(task_id: str, reason: str, data: dict) -> str:
    store.append_event(task_id, "pii-block", {"reason": reason, **data})
    return reason


def _redacted_body(t: dict, wt: Path, tier: str, reasons: list[str]) -> str:
    """The PR body without the review-findings text: summary, gate results, greenlight
    tier (header rebuilt with NO findings) and a per-severity count of findings."""
    header = greenlight.header(tier, reasons, []) if tier else ""
    return _build_body(t, wt, header, redact_findings=True)


def _published_branch(t: dict) -> str:
    """The branch name ship publishes this task under (see ship())."""
    tid = t["id"]
    return f"coxd-agy/{tid}" if t.get("lane") == "agy-handoff" else f"coxd/{tid}"


def _origin_tip(repo_path: Path, t: dict) -> str | None:
    """The sha of the task's published branch on origin, fetched so its objects are
    local; None if the repo has no remote or the branch is not there. Asks the remote
    (no reliance on local tracking refs) and raises on any failure, so callers fail
    closed."""
    if not _git_text(repo_path, "remote").split():
        return None
    ref = f"refs/heads/{_published_branch(t)}"
    r = subprocess.run(["git", "ls-remote", "--heads", "origin", ref],
                       cwd=repo_path, capture_output=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError("git ls-remote failed")
    tip = None
    for ln in r.stdout.decode("utf-8", errors="replace").splitlines():
        parts = ln.split()
        if len(parts) == 2 and parts[1] == ref:
            tip = parts[0]
    if tip is None:
        return None
    have = subprocess.run(["git", "cat-file", "-e", f"{tip}^{{commit}}"],
                          cwd=repo_path, capture_output=True)
    if have.returncode != 0:
        f = subprocess.run(["git", "fetch", "--quiet", "origin", ref],
                           cwd=repo_path, capture_output=True, timeout=300)
        if f.returncode != 0:
            raise RuntimeError("git fetch failed")
    return tip


def _squash_message(first_msg: str, task_id: str, deny: list[str]) -> str:
    """The first commit's message minus every line the scan flags (never logged); the
    generic subject if nothing is left or the result still hits as a whole."""
    fallback = f"coxd: {task_id}"
    kept = [ln for ln in first_msg.splitlines() if not pii.scan({"m": ln}, deny)]
    msg = "\n".join(kept).strip()
    if not msg or pii.scan({"m": msg}, deny):
        return fallback
    return msg


def squash_unpushed(task_id: str) -> str:
    """Squash the task branch's never-published commits into one so a fixed privacy hit
    is not still carried by an earlier commit (the scan reads history). Returns
    'squashed' | 'noop' | 'error'.
    - Not on origin: squash merge-base..HEAD.
    - On origin and origin's tip is an ancestor of HEAD: squash only tip..HEAD (the
      commits that were never published). Commits already on origin are never rewritten.
    - On origin and the tip is NOT an ancestor (or merges came in after the push, which
      a squash would flatten into false hits): change nothing ('noop').
    Any failure (fetch, ls-remote, ref update) fails closed: 'error', no rewrite.
    Plumbing only (commit-tree + compare-and-swap update-ref) in the main checkout: the
    tree is unchanged, so the worker's worktree, index and files are untouched. Events
    carry counts/reasons only, never message text or a flagged value."""
    t = store.get_task(task_id)
    try:
        if t is None or not t["repo_path"]:
            return "error"
        repo_path = Path(t["repo_path"])
        branch = f"coxd/{task_id}"
        tip = _origin_tip(repo_path, t)
        sha = _git_text(repo_path, "rev-parse", "--verify",
                        f"refs/heads/{branch}^{{commit}}").strip()
        entry = registry.load(t["repo"]) or {}
        _fetch_target(repo_path, entry.get("target_branch"))
        if tip is None:
            base = _resolve_base(repo_path, entry.get("target_branch"))
            parent = _git_text(repo_path, "merge-base", base, sha).strip()
        else:
            anc = subprocess.run(["git", "merge-base", "--is-ancestor", tip, sha],
                                 cwd=repo_path, capture_output=True)
            if anc.returncode not in (0, 1):
                return "error"
            merges = _git_text(repo_path, "rev-list", "--merges", f"{tip}..{sha}").split()
            if anc.returncode == 1 or merges:
                why = "origin-not-ancestor" if anc.returncode == 1 else "merge-after-push"
                store.append_event(task_id, "pii-squash-skipped", {"reason": why})
                return "noop"
            parent = tip
        revs = _git_text(repo_path, "rev-list", "--reverse", f"{parent}..{sha}").split()
        if len(revs) <= 1:
            return "noop"
        first = revs[0]
        first_msg = _git_text(repo_path, "log", "-1", "--format=%B", first)
        deny, _missing = pii.load_denylist()
        msg = _squash_message(first_msg, task_id, deny)
        ident = _git_text(repo_path, "log", "-1", "--format=%an%x00%ae%x00%aI", first).strip()
        an, ae, ad = (ident.split("\0") + ["", "", ""])[:3]
        env = {**os.environ, "GIT_AUTHOR_NAME": an or "coxd",
               "GIT_AUTHOR_EMAIL": ae or "coxd@localhost",
               "GIT_COMMITTER_NAME": "coxd", "GIT_COMMITTER_EMAIL": "coxd@localhost"}
        if ad:
            env["GIT_AUTHOR_DATE"] = ad
        r = subprocess.run(["git", "commit-tree", f"{sha}^{{tree}}", "-p", parent, "-F", "-"],
                           cwd=repo_path, input=msg.encode("utf-8"), capture_output=True, env=env)
        if r.returncode != 0:
            return "error"
        new = r.stdout.decode().strip()
        u = subprocess.run(["git", "update-ref", f"refs/heads/{branch}", new, sha],
                           cwd=repo_path, capture_output=True)
        if u.returncode != 0:
            return "error"
        store.append_event(task_id, "pii-squash", {"commits": len(revs)})
        return "squashed"
    except Exception as e:  # noqa: BLE001 — fail closed: never rewrite on doubt
        store.append_event(task_id, "pii-squash-error", {"error": type(e).__name__})
        return "error"


def hit_in_pushed_history(task_id: str) -> bool:
    """True if the scan flags something in commits ALREADY on origin for this task's
    branch (messages or patches in base..origin-tip): history that can't be rewritten
    without a force-push, so only the owner can clear it. Same scan, same skip/allow
    rules as _pii_gate. Any error (or no remote / branch not pushed) -> False, i.e. the
    ordinary worker-fixable pii-block. Never logs a value."""
    try:
        t = store.get_task(task_id)
        if t is None or not t["repo_path"]:
            return False
        repo_path = Path(t["repo_path"])
        tip = _origin_tip(repo_path, t)
        if tip is None:
            return False
        entry = registry.load(t["repo"]) or {}
        base = _resolve_base(repo_path, entry.get("target_branch"))
        deny, _missing = pii.load_denylist()
        excl = gate._pii_skip_patterns(entry)
        skipped: dict[str, str | None] = {}
        hits = pii.scan(_pii_items(repo_path, base, tip, "", "", deny, excl, skipped),
                        deny, set(skipped))
        allow = pii.load_allow()
        return any(h.rule == "secret" or (h.rule, h.location, task_id) not in allow
                   for h in hits)
    except Exception:  # noqa: BLE001 — fail closed to the ordinary block
        return False


def _pii_gate(task_id: str, t: dict, repo_path: Path, branch: str, wt: Path,
              ctx: dict | None = None) -> str | None:
    """None if clean, else the block reason ('pii-block' | 'pii-scan-error').
    Fails closed on ANY error, including building the title/body. If the only hits are
    in the PR body (not diff/branch/title/commits), retry once with the review findings
    dropped from the body; if that scans clean, ship it and emit `pii-body-redacted`.
    The pushed branch name (`coxd/<task_id>`) is scanned too, so a denylisted term in the
    task id blocks instead of leaking through the ref name."""
    try:
        title = _pr_title(t)
        _tier, gl_header, _reasons = _greenlight(t, wt)
        body = _build_body(t, wt, gl_header)
        # Pin the exact commit: scan this sha and push this sha (no check-then-use gap).
        sha = _git_text(repo_path, "rev-parse", "--verify",
                        f"refs/heads/{branch}^{{commit}}").strip()
        if ctx is not None:
            ctx.update(sha=sha, title=title, body=body, tier=_tier, reasons=_reasons)
        entry = registry.load(t["repo"]) or {}
        _fetch_target(repo_path, entry.get("target_branch"))
        base = _resolve_base(repo_path, entry.get("target_branch"))
        base_sha = _git_text(repo_path, "merge-base", base, sha).strip()
        deny, missing = pii.load_denylist()
        if pii_health.status()["level"] == "blocked" and (
                entry.get("intake") is True or entry.get("data_globs")):
            why = "denylist-missing" if missing else "denylist-empty"
            return _pii_block(task_id, "pii-scan-error", {"error": why})
        if missing:
            store.append_event(task_id, "pii-denylist-missing", {})
        excl = gate._pii_skip_patterns(entry)
        skipped: dict[str, str | None] = {}
        hits = pii.scan(_pii_items(repo_path, base, sha, title, body, deny, excl, skipped),
                        deny, set(skipped))
        remote = f"coxd-agy/{task_id}" if t.get("lane") == "agy-handoff" else branch
        hits += pii.scan({"branch": remote}, deny, {"branch"})  # the ref name is published on push
        names = sorted({n[:gate._PATH_CLIP] for n in skipped.values() if n})
        ev: dict = {"base_ref": base, "base_sha": base_sha}  # no file content
        if names:  # paths only, never content
            ev.update(numeric_skipped_paths=names[:gate._LIST_CAP],
                      numeric_skipped_total=len(names))
        store.append_event(task_id, "pii-scan", ev)
        dg, fxd = entry.get("data_globs"), entry.get("fixture_dir")
        if dg is not None and (not isinstance(dg, list) or not all(isinstance(x, str) for x in dg)
                               or not (fxd is None or isinstance(fxd, str))):
            return _pii_block(task_id, "pii-scan-error", {"error": "invalid-data-globs"})
        if dg:  # document repo: new data files only under fixture_dir
            hits += pii.data_file_hits(_added_paths(repo_path, base, sha),
                                       entry.get("data_globs"), entry.get("fixture_dir"))
        allow = pii.load_allow()
        kept = []
        for h in hits:  # `secret` is never overridable (load_allow drops it too)
            if h.rule != "secret" and (h.rule, h.location, task_id) in allow:
                store.append_event(task_id, "pii-allowed", {"rule": h.rule, "location": h.location})
            else:
                kept.append(h)
        hits = kept
        if hits and all(h.location == "pr-body" for h in hits):
            body = _redacted_body(t, wt, _tier, _reasons)
            skipped2: dict[str, str | None] = {}
            again = pii.scan(_pii_items(repo_path, base, sha, title, body, deny, excl,
                                        skipped2), deny, set(skipped2))
            again = [h for h in again if not (
                h.rule != "secret" and (h.rule, h.location, task_id) in allow)]
            if not again:
                if ctx is not None:
                    ctx["body"] = body
                store.append_event(task_id, "pii-body-redacted", {
                    "hits": [{"rule": h.rule, "location": h.location} for h in hits]})
                hits = []
    except Exception as e:  # noqa: BLE001 — fail closed
        return _pii_block(task_id, "pii-scan-error", {"error": type(e).__name__})
    if hits:
        return _pii_block(task_id, "pii-block", {
            "hits": [{"rule": h.rule, "location": h.location} for h in hits]})
    return None


def ship(task_id: str) -> tuple[str, str | None]:
    """Returns (outcome, pr_url). outcome: 'pr' | 'local' | 'push-error' | 'pr-error'
    | 'pii-block' | 'pii-scan-error'."""
    t = store.get_task(task_id)
    wt = Path(t["worktree"])
    repo_path = Path(t["repo_path"]) if t["repo_path"] else None
    branch = f"coxd/{task_id}"
    # agy handoff: the PR comes from the branch the human pushed (coxd-agy/<id>); the
    # local worktree branch is only what we scan. Nothing new is pushed unless Claude
    # added commits on top (a fast-forward of that same branch).
    remote_branch = (f"coxd-agy/{task_id}" if t.get("lane") == "agy-handoff" else branch)

    if repo_path is None or not _has_gh_remote(repo_path):
        return ("local", None)  # nothing to push to — the work is on the local branch

    ctx: dict = {}
    reason = _pii_gate(task_id, t, repo_path, branch, wt, ctx)
    if reason:  # loop.py owns the state transition (needs_human / <reason>)
        return (reason, None)

    # From the main checkout, never from the worker-owned worktree (see sandbox.py):
    # the branch ref is shared, and root's config/hooks there are not worker-writable.
    sha = ctx.get("sha")
    refspec = [f"{sha}:refs/heads/{remote_branch}"] if sha else (
        [branch] if remote_branch == branch else [f"{branch}:refs/heads/{remote_branch}"])
    push = subprocess.run(["git", "push", "origin", *refspec], cwd=repo_path,
                          capture_output=True, text=True)
    if push.returncode != 0:
        store.append_event(task_id, "ship-error", {"stage": "push", "err": push.stderr[-300:]})
        return ("push-error", None)

    if t.get("pr_url"):
        # A follow-up round on a task whose PR is already open (human resume from
        # pr_ready): the push above updated that PR; never open a second one.
        return ("pr", t["pr_url"])

    if ctx:  # reuse exactly what was scanned
        title, body, tier = ctx["title"], ctx["body"], ctx["tier"]
        tier_reasons = ctx.get("reasons") or []
    else:
        title = _pr_title(t)
        tier, gl_header, tier_reasons = _greenlight(t, wt)
        body = _build_body(t, wt, gl_header)
    pr = subprocess.run(
        ["gh", "pr", "create", "--title", title, "--body", body, "--head", remote_branch],
        cwd=repo_path, capture_output=True, text=True)
    if pr.returncode != 0:
        store.append_event(task_id, "ship-error", {"stage": "pr", "err": pr.stderr[-300:]})
        return ("pr-error", None)
    url = pr.stdout.strip().splitlines()[-1] if pr.stdout.strip() else None
    if url:
        store.set_pr_url(task_id, url)
        if tier:
            store.set_greenlight_tier(task_id, tier, tier_reasons)
            store.append_event(task_id, "greenlight", {"tier": tier})
        if tier == "GREEN":  # pre-label low-risk PRs for one-click merge (best-effort)
            subprocess.run(["gh", "label", "create", "coxd-greenlight", "--color", "0E8A16",
                            "--description", "coxd: low-risk, safe to one-click merge", "--force"],
                           cwd=repo_path, capture_output=True, text=True)
            subprocess.run(["gh", "pr", "edit", url, "--add-label", "coxd-greenlight"],
                           cwd=repo_path, capture_output=True, text=True)
    return ("pr", url)
