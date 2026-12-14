"""PII gate / review diff use the merge-base with a FRESHLY fetched origin/<target>, so
files merged in from main are not scanned as the task's own change.
Run: python coxd/test_pii_stale_base.py  (invented values only; local temp repos)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.pop("COXD_WORKER_USER", None)  # run git directly, not via setpriv
os.environ["COXD_HOME"] = tempfile.mkdtemp(prefix="coxd-psb-home-")
tempfile.tempdir = tempfile.mkdtemp(prefix="coxd-psb-tmp-")

import gate  # noqa: E402
import pii  # noqa: E402
import registry  # noqa: E402
import ship  # noqa: E402
import store  # noqa: E402

fails = 0
TERM = "denytoken-test-1"
Path(pii.denylist_path()).write_text(TERM + "\n")
GENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x.test",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x.test"}


def check(name: str, cond: bool) -> None:
    global fails
    fails += not cond
    print(("ok  " if cond else "FAIL"), name)


root = Path(tempfile.mkdtemp(prefix="coxd-psb-git-"))
origin, main, other = root / "origin.git", root / "main", root / "other"


def git(cwd: Path, *a: str) -> str:
    return subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True,
                          env=GENV).stdout.strip()


def write(cwd: Path, p: str, txt: str) -> None:
    (cwd / p).parent.mkdir(parents=True, exist_ok=True)
    (cwd / p).write_text(txt + "\n")


def commit(cwd: Path, files: dict[str, str], msg: str = "work") -> None:
    for p, txt in files.items():
        write(cwd, p, txt)
    git(cwd, "add", ".")
    git(cwd, "commit", "-qm", msg)


git(root, "init", "-q", "--bare", "-b", "main", str(origin))
git(root, "clone", "-q", str(origin), str(main))
git(root, "clone", "-q", str(origin), str(other))
commit(main, {"a.txt": "base", "shared.txt": "line"}, "base")
git(main, "push", "-q", "origin", "main")
git(other, "pull", "-q", "origin", "main")
stale = git(main, "rev-parse", "origin/main")

store.create_task("tsb", "psbrepo", "brief", "/wt", repo_path=str(main))
registry.save("psbrepo", {"target_branch": "main"})
ship._pr_title = lambda t: "t"
ship._greenlight = lambda t, wt: ("", "", [])
ship._build_body = lambda t, wt, h="", **kw: "b"


def scan(br: str) -> tuple[str | None, list[dict]]:
    before = len(store.events("tsb"))
    out = ship._pii_gate("tsb", store.get_task("tsb"), main, br, main)
    return out, store.events("tsb")[before:]


def payload(e: dict) -> dict:
    d = e.get("data", e.get("payload", {}))
    return json.loads(d) if isinstance(d, str) else d


def kind(e: dict) -> str:
    return e.get("kind") or e.get("type")


def new_branch(name: str) -> None:
    git(main, "branch", name, stale)
    git(main, "checkout", "-q", name)


def stale_origin() -> None:  # worst case: origin/main in the main checkout is behind
    git(main, "update-ref", "refs/remotes/origin/main", stale)


# --- main gains a file with a denylisted token AFTER the task started ------------------
commit(other, {"lib/other.txt": f"x = {TERM}"}, "other merged to main")
git(other, "push", "-q", "origin", "main")
other_sha = git(other, "rev-parse", "HEAD")

# branch with its own clean work, then merges the newest main (merge commit)
new_branch("merged")
commit(main, {"src/own.txt": "clean work"})
git(main, "fetch", "-q", "origin")
git(main, "merge", "-q", "--no-edit", "origin/main")
stale_origin()
out, evs = scan("merged")
check("files merged in from main are not flagged (stale origin ref)", out is None)
ev = [payload(e) for e in evs if kind(e) == "pii-scan"]
check("pii-scan event records base ref + merge-base sha",
      len(ev) == 1 and ev[0].get("base_ref") == "origin/main"
      and ev[0].get("base_sha") == other_sha)
check("event carries no file content", TERM not in json.dumps(ev))
stale_origin()

# the worktree-side diffs exclude the merged-in file but keep the branch's own
wt = root / "wt"
git(main, "checkout", "-q", "main")
git(main, "worktree", "add", "-q", str(wt), "merged")
stale_origin()
d_stale = gate.diff(wt, entry={"target_branch": "main"})
check("without a refresh the stale ref widens the diff (why the pass refreshes)",
      "lib/other.txt" in d_stale)
check("refresh_target updates origin/main from the main checkout",
      gate.refresh_target(main, {"target_branch": "main"}))
d = gate.diff(wt, entry={"target_branch": "main"})
check("gate.diff: merged-in main file excluded, own file kept",
      "lib/other.txt" not in d and "src/own.txt" in d)
rd = gate.review_diff(wt, {"target_branch": "main"})
check("review_diff: merged-in main file excluded, own file kept",
      "lib/other.txt" not in rd and "src/own.txt" in rd)
check("has_changes true for the branch's own change",
      gate.has_changes(wt, {"target_branch": "main"}))
git(main, "worktree", "remove", "--force", str(wt))

# --- a token added by the branch itself is still flagged -------------------------------
new_branch("own-token")
commit(main, {"src/bad.txt": f"y = {TERM}"})
git(main, "fetch", "-q", "origin")
git(main, "merge", "-q", "--no-edit", "origin/main")
stale_origin()
out, evs = scan("own-token")
hits = [h for e in evs if kind(e) == "pii-block" for h in payload(e).get("hits", [])]
check("branch's own token still blocks", out == "pii-block")
check("hit is on the branch's file, not the merged-in one",
      {h["location"] for h in hits} == {"diff:src/bad.txt"})

# --- added then removed in a later commit: history is still scanned --------------------
new_branch("added-removed")
commit(main, {"src/tmp.txt": f"z = {TERM}"})
git(main, "rm", "-q", "src/tmp.txt")
git(main, "commit", "-qm", "remove")
git(main, "fetch", "-q", "origin")
git(main, "merge", "-q", "--no-edit", "origin/main")
stale_origin()
out, _ = scan("added-removed")
check("token added then removed by the branch still blocks", out == "pii-block")

# --- token only in a merge-conflict resolution made by the branch ----------------------
commit(other, {"shared.txt": "main side"}, "main edits shared")
git(other, "push", "-q", "origin", "main")
new_branch("conflict")
commit(main, {"shared.txt": "branch side"})
git(main, "fetch", "-q", "origin")
r = subprocess.run(["git", "merge", "--no-edit", "origin/main"], cwd=main,
                   capture_output=True, env=GENV)
check("merge conflicts as intended", r.returncode != 0)
write(main, "shared.txt", f"resolved {TERM}")
git(main, "add", ".")
git(main, "commit", "-qm", "resolve")
stale_origin()
out, _ = scan("conflict")
check("token introduced in a conflict resolution blocks", out == "pii-block")

# --- fetch failure fails closed -------------------------------------------------------
new_branch("fetchfail")
commit(main, {"src/ok.txt": "fine"})
git(main, "remote", "set-url", "origin", str(root / "does-not-exist.git"))
out, evs = scan("fetchfail")
check("failed target fetch -> pii-scan-error", out == "pii-scan-error")
git(main, "remote", "set-url", "origin", str(origin))

print("FAILED" if fails else "all ok")
sys.exit(1 if fails else 0)
