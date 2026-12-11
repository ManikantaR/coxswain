---
name: coxswain-worker-checklist
description: Pre-commit checklist for an agent changing the coxswain repo (coxd worker, or any session editing coxd/) - run ruff check and the focused pytest files the gate and CI run, apply the race and fail-closed checklist on hotspot files (board.py, supervisor.py, gate.py, rebase.py, store.py), keep PR and commit text generic for this public repo, stop instead of opening an empty PR, and never touch .github/workflows or tools/human. Use before every commit, before opening or updating a PR, when the gate is red on lint or tests, or when resuming after a review round.
---

# coxswain worker checklist

Most gate rounds on this repo are lint red (line length) and test red. Most blocking review findings are error handling, races, docs and tests, concentrated in `coxd/board.py`. Walk this list before you commit.

## 1. Run the gate locally before every commit

From the repo root:

```bash
ruff check .                      # line-length = 100; fix, don't add noqa
mypy                              # the configured scope only
pytest -q tests/<touched>.py      # focused files for what you changed
pytest -q coxd/test_<module>*.py  # coxd's own tests for the touched module
pytest -q                         # full tests/ suite (what CI runs) before push
```

- Fix every ruff finding in files you touched. Do not add per-file ignores or `# noqa` to get green.
- Tests must use a temporary `COXD_HOME` and temp git repos. Never point a test at a real store, a real repo, or the network.

## 2. Hotspot files: race and fail-closed checklist

For changes to `coxd/board.py`, `coxd/supervisor.py`, `coxd/gate.py`, `coxd/rebase.py`, `coxd/store.py`, `coxd/quota.py` or `coxd/landed.py`, answer each of these in the PR body:

- **Races:** what else can touch this state at the same time (supervisor loop, watchdog, board request, cleanup loop, a second task in the same repo)? Which lock, transaction or compare-and-set makes it safe?
- **Fail closed:** on an exception, timeout, missing file or unparseable output, does the code stop, park the task at `needs_human`, or refuse? It must never ship, merge, deploy or skip a gate.
- **State transitions:** every new state or transition gets a docstring line saying who moves into it, who moves out of it, and what happens on restart.
- **Error paths have tests:** a test for the failure branch, not only the happy path.
- **Security surfaces stay intact:** board POSTs keep their auth check, the PII gate, envscrub and sandbox are never weakened, and secrets are never logged.

## 3. Scope

- **Never edit `.github/workflows/*`.** The worker token cannot push them, and the push will be rejected.
- Never edit `tools/human/*`. Those are human-run tools changed only through a reviewed PR the captain asks for.
- Do not touch the retired `cox/` package unless the issue says so.
- Update `docs/` when you change behavior the lead or captain relies on (states, endpoints, env vars).

## 4. Before push

- `git fetch origin && git merge origin/main` (merge, don't rebase), then re-run the focused tests.
- Never push over a branch tip you did not write.
- **If there is nothing to change** (the work already exists on main, or the issue is already solved), say so and stop. Do not open an empty PR.

## 5. Text hygiene (public repo)

- PR titles, PR bodies, commit messages, tests, fixtures and docs use invented names only (`acme-widgets`, `https://example.invalid/...`): no real people, hostnames, IPs, domains, account numbers or amounts.
- Write merge commits as `git merge -m "Merge main into <branch>" origin/main`. A default message that includes a URL can trip the PII gate.
