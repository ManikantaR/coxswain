"""Label-driven intake: an open issue labelled `coxd-ready` becomes a coxd task.

Polled from the supervisor (see `run`). Per repo it is opt-in (`intake: true` in the
registry entry; default off). Merge stays human. Safety notes:
  - the label must have been added by a human with write/maintain/admin (checked via
    the permissions API - never the issue author);
  - title/body are stripped of invisible/bidi characters and PII-scanned before they
    reach a brief; a hit adds a label only - never a comment, and the matched text and
    rule detail never leave the machine (log: rule + location only).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time

import ci_triage
import dispatch
import factory
import pii
import registry
import repos
import store

READY, WORKING, WAITING = "coxd-ready", "coxd-working", "coxd-waiting"
UNTRUSTED, PII_BLOCK = "coxd-untrusted", "coxd-pii-block"
NEEDS_HUMAN = "coxd-needs-human"
AGY = "coxd-agy"  # agy-handoff lane: Claude plans, the human runs agy on their Mac
LANE_AGY = "agy-handoff"
LABELS = {
    AGY: ("Claude plans, then you run agy locally (agy-next)", "5319e7"),
    READY: ("Queued for coxd pickup", "0e8a16"),
    WORKING: ("coxd is working on this", "1d76db"),
    WAITING: ("Waiting on a dependency issue", "fbca04"),
    UNTRUSTED: ("coxd-ready was added by an untrusted user", "b60205"),
    PII_BLOCK: ("coxd blocked: possible sensitive data", "b60205"),
    NEEDS_HUMAN: ("coxd task needs a human look", "d93f0b"),
    "size:S": ("agy queue: small task (Hydrogen)", "c5def5"),
    "size:M": ("agy queue: medium task (Neon)", "bfd4f2"),
}
MAX_PER_REPO = 3
_TRUSTED_PERMS = {"write", "maintain", "admin"}
_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]|\[bot\])*$")
_INVISIBLE_RE = re.compile("[\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e"
                           "\u2060-\u206f\ufeff]")
_DEP_RE = re.compile(
    r"^[ \t>*-]*depends\s+on\s+(?:#(\d+)|https://github\.com/([\w.-]+/[\w.-]+)/issues/(\d+))\b",
    re.IGNORECASE | re.MULTILINE)

_status: dict = {"at": None, "taken": 0}
_labels_ready: set[str] = set()


def interval_s() -> float:
    try:
        return max(1.0, float(os.environ.get("COXD_INTAKE_INTERVAL_S", "300")))
    except ValueError:
        return 300.0


def status() -> dict:
    return dict(_status)


def _gh(args: list[str]) -> tuple[int, str]:
    r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout


def _json(args: list[str]):
    rc, out = _gh(args)
    if rc != 0:
        raise RuntimeError(f"gh {args[0]} failed")
    return json.loads(out or "null")


def clean(text: str) -> str:
    return _INVISIBLE_RE.sub("", text or "")


def size_of(labels) -> str | None:
    """Return 'small', 'medium', or None from issue labels.

    Recognizes `size:S`/`size:small` -> 'small' and `size:M`/`size:medium` -> 'medium'.
    Ignores all other labels; returns None when both or neither are present."""
    return store.size_of_labels(labels)


def _relabel(slug: str, number: int, add: str | None = None,
             remove: str | list[str] | None = None) -> None:
    args = ["issue", "edit", str(number), "-R", slug]
    for r in ([remove] if isinstance(remove, str) else remove or []):
        args += ["--remove-label", r]
    if add:
        args += ["--add-label", add]
    rc, _out = _gh(args)
    if rc != 0:
        raise RuntimeError("label update failed")


def _ensure_labels(slug: str) -> None:
    if slug in _labels_ready:
        return
    have = {x.get("name") for x in _json(
        ["label", "list", "-R", slug, "--json", "name", "--limit", "200"]) or []}
    for name, (desc, color) in LABELS.items():
        if name not in have:
            _gh(["label", "create", name, "-R", slug, "--description", desc,
                 "--color", color])
    _labels_ready.add(slug)


def _labeller(slug: str, number: int, label: str = READY) -> tuple[dict | None, str, list[dict]]:
    """(actor, created_at, renamers) of the most recent `labeled coxd-ready` timeline
    event, plus the actors of any `renamed` events after it (a title edit)."""
    pages = _json(["api", f"repos/{slug}/issues/{number}/timeline",
                   "--paginate", "--slurp"]) or []
    events = [e for p in pages for e in (p if isinstance(p, list) else [p])]
    last = None
    for e in events:
        if e.get("event") == "labeled" and (e.get("label") or {}).get("name") == label:
            last = e
    last = last or {}
    at = str(last.get("created_at") or "")
    renamers = [e.get("actor") or {} for e in events
                if e.get("event") == "renamed" and at
                and str(e.get("created_at") or "") > at]
    return last.get("actor") or None, at, renamers


_EDIT_Q = ("query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){"
           "issue(number:$n){lastEditedAt userContentEdits(first:1){nodes{"
           "editedAt editor{login __typename}}}}}}")


def _edited_after(slug: str, number: int, label_at: str) -> dict | None:
    """The editor of the issue title/body if it was edited after the label was added
    (a maintainer approved the text they saw, not a later rewrite). {} if the editor
    is unknown. None if not edited since. Raises if the lookup fails."""
    owner, repo = slug.split("/", 1)
    d = _json(["api", "graphql", "-f", f"query={_EDIT_Q}", "-f", f"o={owner}",
               "-f", f"r={repo}", "-F", f"n={number}"]) or {}
    issue = (((d.get("data") or {}).get("repository") or {}).get("issue")) or {}
    edited = issue.get("lastEditedAt")
    if not edited or not label_at or edited <= label_at:  # ISO-8601 UTC sorts lexically
        return None
    nodes = (issue.get("userContentEdits") or {}).get("nodes") or []
    ed = (nodes[0].get("editor") if nodes else None) or {}
    return {"login": ed.get("login"),
            "type": "User" if ed.get("__typename") == "User" else ed.get("__typename")}


def _is_trusted(slug: str, actor: dict | None) -> bool | None:
    """True/False, or None when the permission lookup itself failed (retry later)."""
    if not actor:
        return False
    login = str(actor.get("login") or "")
    if (actor.get("type") != "User" or login.endswith("[bot]")
            or not _LOGIN_RE.match(login)):
        return False
    try:
        d = _json(["api", f"repos/{slug}/collaborators/{login}/permission"]) or {}
    except Exception:  # noqa: BLE001
        return None
    return d.get("permission") in _TRUSTED_PERMS or d.get("role_name") in _TRUSTED_PERMS


def _open_deps(slug: str, body: str) -> bool:
    """True while any `Depends on` issue or PR is open (or cannot be looked up)."""
    for m in _DEP_RE.finditer(body):
        dep_slug, num = (slug, m.group(1)) if m.group(1) else (m.group(2), m.group(3))
        try:
            state = (_json(["issue", "view", num, "-R", dep_slug,
                            "--json", "state"]) or {}).get("state")
        except Exception:  # noqa: BLE001
            return True
        if state not in ("CLOSED", "MERGED"):  # a merged PR reports MERGED
            return True
    return False


def _has_task(url: str) -> bool:
    pat = re.compile(r"^GitHub issue: " + re.escape(url) + r"\s*$", re.MULTILINE)
    return any(pat.search(t.get("brief") or "") for t in store.list_tasks()
               if not store.is_archived(t))


def _process_repo(name: str, path: str, label: str = READY) -> int:
    slug = ci_triage.repo_slug(path)
    if not slug:
        return 0
    issues = _json(["issue", "list", "-R", slug, "--label", label, "--state", "open",
                    "--json", "number,title,body,url,createdAt,labels",
                    "--limit", "100"]) or []
    issues = [i for i in issues  # defence in depth: only issues really carrying `label`
              if label in {lb.get("name") for lb in i.get("labels") or []}]
    if not issues:
        return 0
    _ensure_labels(slug)
    deny, _missing = pii.load_denylist()
    taken = 0
    for it in sorted(issues, key=lambda i: i.get("createdAt") or ""):
        if taken >= MAX_PER_REPO:
            break
        n, url = int(it["number"]), it["url"]
        try:
            if _has_task(url):
                continue
            actor, label_at, renamers = _labeller(slug, n, label)
            trusted = _is_trusted(slug, actor)
            if trusted is None:
                continue
            if not trusted:
                _relabel(slug, n, add=UNTRUSTED, remove=label)
                print(f"intake: {name}#{n} untrusted label - blocked")
                continue
            editor = _edited_after(slug, n, label_at)
            editors = ([editor] if editor is not None else []) + renamers
            verdicts = [_is_trusted(slug, e) if e.get("login") else False
                        for e in editors]
            if None in verdicts:
                continue
            if not all(verdicts):
                _relabel(slug, n, add=UNTRUSTED, remove=label)
                print(f"intake: {name}#{n} edited after labelling - blocked")
                continue
            title, body = clean(it.get("title")), clean(it.get("body"))
            if _open_deps(slug, body):
                if WAITING not in {lb.get("name") for lb in it.get("labels") or []}:
                    _relabel(slug, n, add=WAITING)
                continue
            hits = pii.scan({"title": title, "body": body}, deny)
            if hits:
                _relabel(slug, n, add=PII_BLOCK, remove=label)
                print(f"intake: {name}#{n} pii-block "
                      + ", ".join(f"{h.rule}@{h.location}" for h in hits))
                continue
            brief = f"{title}\n\n{body}\n\nGitHub issue: {url}".strip()
            size = size_of(it.get("labels"))
            kw: dict = {}
            if label == AGY:
                kw["lane"] = LANE_AGY
            if size is not None:
                kw["size"] = size
            kw["title"] = title
            dispatch.dispatch(path, brief, **kw)
            taken += 1
            _relabel(slug, n, add=WORKING, remove=label)
            if WAITING in {lb.get("name") for lb in it.get("labels") or []}:
                _relabel(slug, n, remove=WAITING)
        except Exception as e:  # noqa: BLE001 - one bad issue must not stop the poll
            print(f"intake: {name}#{n} failed: {type(e).__name__}")
    return taken


_synced: dict[str, float] = {}


def _issue_of(slug: str, brief: str) -> int | None:
    m = re.search(r"^GitHub issue: https://github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)\s*$",
                  brief or "", re.MULTILINE)
    return int(m.group(2)) if m and m.group(1) == slug else None


def _reconcile_stuck(name: str, path: str) -> None:
    """Tasks that ended without landing (needs_human / failed / archived): swap
    `coxd-working` for `coxd-needs-human` on their issue. Labels only, no comment."""
    slug = ci_triage.repo_slug(path)
    if not slug:
        return
    for t in store.list_tasks():
        if t.get("repo_path") != path and t["repo"] != name:
            continue
        if not (t["state"] in ("needs_human", "failed")
                or (store.is_archived(t) and t["state"] != "landed")):
            continue
        mark = t["updated"] or 0
        n = _issue_of(slug, t.get("brief"))
        if n is None or _synced.get(t["id"]) == mark:
            continue
        try:
            _ensure_labels(slug)
            have = {lb.get("name") for lb in (_json(
                ["issue", "view", str(n), "-R", slug, "--json", "labels"]) or {})
                .get("labels") or []}
            if WORKING in have or NEEDS_HUMAN not in have:
                _relabel(slug, n, add=None if NEEDS_HUMAN in have else NEEDS_HUMAN,
                         remove=WORKING if WORKING in have else None)
            _synced[t["id"]] = mark
        except Exception as e:  # noqa: BLE001
            print(f"intake: {name}#{n} stuck-label sync failed: {type(e).__name__}")


def enabled_repos() -> list[dict]:
    return [r for r in repos.list_repos()
            if (registry.load(r["name"]) or {}).get("intake") is True]


def poll_once() -> int | None:
    """One pass over opted-in repos. None (and zero calls) while the factory is paused."""
    if factory.is_paused():
        return None
    import pii_health
    st = pii_health.status()
    if st["level"] == "blocked":  # fail closed: PII denylist missing/empty
        why = "missing" if not st["exists"] else "empty"
        print(f"intake: paused — PII denylist {why}")
        for r in enabled_repos():  # housekeeping continues; nothing new is taken
            try:
                _reconcile_stuck(r["name"], r["path"])
            except Exception as e:  # noqa: BLE001
                print(f"intake: {r['name']} reconcile failed: {type(e).__name__}")
        _status.update(at=time.time(), taken=0, blocked=f"pii-denylist-{why}")
        return 0
    _status.pop("blocked", None)
    taken = 0
    for r in enabled_repos():
        try:
            _reconcile_stuck(r["name"], r["path"])
            taken += _process_repo(r["name"], r["path"])
            taken += _process_repo(r["name"], r["path"], AGY)
        except Exception as e:  # noqa: BLE001
            print(f"intake: {r['name']} poll failed: {type(e).__name__}")
    _status.update(at=time.time(), taken=taken)
    return taken


def clear_working(repo_name: str, slug: str, brief: str) -> None:
    """A task landed: drop `coxd-working` / `coxd-needs-human` from its issue
    (intake-enabled repos only)."""
    if (registry.load(repo_name) or {}).get("intake") is not True:
        return
    n = _issue_of(slug, brief)
    if n is not None:
        _ensure_labels(slug)
        _relabel(slug, n, remove=[WORKING, NEEDS_HUMAN])


_last_backfill_clean = True


def last_backfill_clean() -> bool:
    """Whether the most recent `backfill_sizes()` finished without network/lookup errors."""
    return _last_backfill_clean


def backfill_sizes() -> int:
    """Backfill NULL `tasks.size` from GitHub issue labels via `gh api`."""
    global _last_backfill_clean
    cache: dict[tuple[str, int], list | None] = {}
    had_error = False

    def fetch_labels(slug: str, number: int) -> list | None:
        nonlocal had_error
        key = (slug, number)
        if key in cache:
            return cache[key]
        try:
            r = subprocess.run(
                ["gh", "api", f"repos/{slug}/issues/{number}"],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except Exception as e:  # noqa: BLE001
            had_error = True
            print(f"intake: size backfill failed for {slug}#{number}: {type(e).__name__}")
            cache[key] = None
            return None
        if r.returncode != 0:
            err = r.stderr or ""
            if "404" in err or "not found" in err.lower():
                cache[key] = None
                return None
            had_error = True
            print(f"intake: size backfill failed for {slug}#{number} (rc={r.returncode})")
            cache[key] = None
            return None
        try:
            data = json.loads(r.stdout or "{}")
        except Exception as e:  # noqa: BLE001
            had_error = True
            print(f"intake: size backfill parse error for {slug}#{number}: {type(e).__name__}")
            cache[key] = None
            return None
        labels = data.get("labels") if isinstance(data, dict) else None
        if not isinstance(labels, list):
            labels = []
        cache[key] = labels
        return labels

    try:
        return store.backfill_task_sizes(fetch_labels, size_of=size_of)
    finally:
        _last_backfill_clean = not had_error


async def run() -> None:
    while True:
        try:
            await asyncio.to_thread(poll_once)
        except Exception as e:  # noqa: BLE001
            print(f"intake pass failed: {type(e).__name__}")
        await asyncio.sleep(interval_s())
