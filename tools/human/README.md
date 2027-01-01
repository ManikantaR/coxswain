# tools/human — scripts the human runs

These are run by **you, on your own machine**. coxd never calls, spawns, schedules or
wraps them, and never touches `agy` or its credentials. The only interface between coxd
and agy is git branches plus the board API (`/api/task/<id>/plan`) that your own script reads.

For lead queue-ordering and model-sizing rules (`size:S` / `size:M`), see
`plugins/coxd/skills/coxd/SKILL.md` ("agy queue: lead ordering rules").

## agy-next

Install: `ln -sf "$PWD/tools/human/agy-next" ~/.local/bin/agy-next`

`export COXD_URL=http://<board-host>:<port>` in your shell profile (required; exit 2 if unset), then:

    agy-next <task_id> [--model <agy-model-id>] [--no-sandbox] [--force]
    agy-next --next [--no-sandbox]
    agy-next --prune [--dry-run]

Model: `--model`, else `$AGY_MODEL`, else `gemini-4-neon-high`. See `agy models` for ids
(Gemini models use the Gemini quota; Claude/GPT models inside Antigravity use a separate,
smaller allowance). The model is printed and recorded in the log.

It fetches the plan, fetches `~/repo/<repo>`, runs a quiet auto-prune (see below), creates/reuses
a worktree at `~/repo/<repo>.agy/<task_id>` on branch `coxd-agy/<task_id>`, writes the plan to a
temp file outside the worktree and runs `agy -p ... --output-format stream-json --print-timeout 30m`
in the foreground. It never passes `--dangerously-skip-permissions`.

Before starting agy it checks that the task is still `waiting_agy` on the board (`/api/tasks`).
If coxd has already picked up the push (`queued`, `gating`, `pr_ready`, ...) it prints
`Nothing to do: round <n> was pushed <age> ago (commit <sha>). coxd is now checking it (state: <state>).`
and exits 0 without running agy. If the board is unreachable (or does not list the task) it
skips when `origin/coxd-agy/<task_id>` already has an `agy: <task_id> round <n>` commit newer than
the task's `waiting_since`. `--force` skips both checks and runs agy anyway.

Afterwards: if nothing changed (agy can report success falsely) it prints
"agy made no changes: agy finished but changed no files; the task stays waiting_agy. Re-run, or resume it in coxd with a note."
and exits 1 without publishing. Otherwise leftovers are committed as
`agy: <task_id> round <n>`, `git diff --stat` is shown, and you are asked y/N before the
branch `coxd-agy/<task_id>` is pushed to origin. Keys pressed while agy was working are dropped
and never count as the answer. Only a clear `y` or `n` counts: anything else, also a bare Enter,
is asked again, and after five unclear answers nothing is published. After a no, the script
prints the command that publishes the kept work later. Token usage is printed and appended to
`~/.local/state/agy-next.log`. Requires `bash`, `curl`, `git`, `python3` (and optionally `gh`
for PR merge detection when pruning).

Env overrides: `AGY_REPO_ROOT` (default `~/repo`), `AGY_NEXT_LOG`, `AGY_NEXT_PRUNE=0` (disables
auto-prune on normal runs), `AGY_NEXT_MAX` (session task cap for `--next`, default `3`, hard cap `5`; it does not apply to
`--batch`, whose limit of 3 is fixed).

### Session queue driver (`--next`)

Start it yourself, in the foreground, in a plain terminal. Like every agy-next mode that runs
agy, it refuses to run (exit 2) inside Claude Code or any AI tool (see "Human-only" below).

`agy-next --next [--no-sandbox]` walks the ready queue interactively:
1. Fetches `GET /api/agy/queue` and takes the first `status == "ready"` row (falling back to
   `$AGY_MODEL` or the default when the row's `model` is null). Only initial plans (`round <= 1`)
   are sent to `agy`; fix rounds (`round > 1`) are skipped and shown as waiting. If nothing is
   ready, it prints what is waiting and exits `0`.
2. Displays `#<issue> <title> · <N files> · <model>` and prompts `Run it? [y/N]` (or
   `Run next <id>? [y/N]` after a publish). Any answer other than `y`/`yes` (or EOF) stops
   immediately.
3. Runs `agy-next <id> --model <m>` in the foreground with the same guards and the `y/N` publish
   prompt before pushing. Any non-zero exit (no changes, declined publish, or error) stops the
   session immediately.
4. Stops immediately (exit `3`) if `agy` stderr or error events report a rate limit (`429`,
   `quota`, or `rate limit`), even if that task published.
5. Tracks the number of published tasks against `AGY_NEXT_MAX` (default `3`, hard-capped at `5`;
   values `< 1` or non-numeric exit `2`). When the limit is reached, it stops; otherwise it runs
   a 90-second countdown (`Ctrl-C` to stop) before re-fetching the queue.

### Batch (`--batch`)

`agy-next --batch <task-id> [<task-id> [<task-id>]]` runs up to three tasks you name, one after
another, after **one** `y`. Start it yourself in a plain terminal; like every mode that runs agy
it refuses (exit `2`) inside an AI coding tool. No option picks tasks for you: only the ids
given are run, in that order.

1. **Refused before anything runs (exit `2`):** no id, more than three ids (`AGY_NEXT_MAX` does
   not raise this), a repeated id, an invalid id, `--force`, `--no-sandbox`, or any other option.
2. **Preflight:** every id must be `waiting_agy` on the board and on round 1 (fix rounds are not
   sent to agy). If one is not, or the board cannot be reached, it says which and runs nothing
   (exit `1`).
3. **One question:** one line per task (issue, title, number of files, model), then
   `Run these N and send each to coxd for review? [y/N]`. The answer must come from a terminal:
   with no terminal on stdin it refuses (exit `2`), so nothing can pipe in a `y`.
4. **Run:** each task runs as `--next` runs it (foreground, sandbox on, session-only permissions,
   global lock), with a 90 second countdown between tasks (`Ctrl-C` stops). Just before each
   task it checks again that the task is still `waiting_agy` and still on round 1; if not, it stops.
5. **Publish:** after a good run the task is published without asking again, and only to its own
   `coxd-agy/<task-id>` branch.

The batch stops at once, publishes nothing for that task and does not start the next one when:

- agy ends with any non-zero exit status or hits its time limit, **even if files were changed**;
- the stream has no final successful result, or has an error event;
- nothing was changed;
- a usage limit is reported (exit `3`);
- access is refused (exit `4`, see below);
- the push fails.

A stopped task keeps its worktree and its changes. The last line says which tasks were sent,
which one stopped and why, and which were not started, for example
`agy-next batch: sent: a; stopped: b (failed, status 1; worktree and changes kept); not started: c`.

| Exit | Meaning |
|------|---------|
| `0`   | all tasks sent, or you answered no (nothing ran) |
| `1`   | refused by the board check (not `waiting_agy`, round 2+, board unreachable), or a task stopped: failure, no change, push failed, left `waiting_agy` |
| `2`   | refused before running: bad arguments, `--force`, `--no-sandbox`, no terminal, AI tool |
| `3`   | usage limit reported |
| `4`   | access refused |
| `130` | `Ctrl-C` |

**Access refused (also for `--next` and single runs).** If agy's stderr or an error event in its
stream contains `401`, `403`, `permission denied` or `terms of service` (or `suspended` /
`disabled` on a line that also mentions an account, access, user, project or permission), agy-next prints `agy refused access. Do not run it again until you have
checked your account.`, exits `4`, and does not offer to publish (the worktree is left as it is).
Like the usage-limit check it reads only stderr and error events, never the model's own text or
your files. A usage limit (exit `3`) wins if both appear.

`AGY_NEXT_COUNTDOWN_SECS` shortens the countdown between tasks. **It is for tests only**: never
set it in your shell profile. Values above 90 are ignored (90 is used).

### Human-only: never started by an AI tool, scheduler or loop

`agy-next` runs the Antigravity CLI under your own account, so a person must start every run, in
a plain terminal. Never start it from an AI coding tool, a scheduler or cron job, a loop, or a
background job. It refuses (exit `2`) when `CLAUDECODE` or `CLAUDE_CODE_ENTRYPOINT` is set, in
all modes: `agy-next <task_id>`, `--next` and `--prune` (`--prune --dry-run` is read-only and
allowed). The child runs that `--next` starts itself keep working: they run from the same
terminal you started, and only skip the check when their direct parent is that `--next` process.

### One agy run at a time

Only one agy run may be active across all terminals. A global lock directory
`$RUNS/.lock-global` (default `~/.local/state/agy-next/runs/.lock-global`, containing an `owner`
file with `<pid> <task_id>`) is taken for the whole run and released on exit, Ctrl-C (INT) and
TERM. A second `agy-next <task_id>` or `agy-next --next` while one is running exits `1` and names
the running task. If the recorded PID is dead (for example after `kill -9`), the lock is stale:
`agy-next <task_id>` takes it over and says so. `--next` checks the lock before it picks each
task but never holds it itself; each task it starts takes and releases the lock in turn, so the
countdown and `y/N` prompts run with the lock free.

### Per-task lock

Every single-task run (`agy-next <task_id>`, including tasks launched by `--next`) acquires a
directory lock at `$RUNS/.lock-<id>` (default `~/.local/state/agy-next/runs/.lock-<id>`) and
removes it with `rmdir` on exit. If the lock already exists, `agy-next` exits `1` without
removing it so another active terminal is protected. If a previous process was `kill -9`'d and
left a stale lock behind, remove the printed directory manually (`rmdir ~/.local/state/agy-next/runs/.lock-<id>`).

### Pruning worktrees

`agy-next --prune [--dry-run]` cleans up finished `~/repo/<repo>.agy/<task_id>` worktrees
across all `$AGY_REPO_ROOT/*.agy` directories whose main repo `$AGY_REPO_ROOT/<repo>/.git`
exists. Worktrees outside `<repo>.agy/` are never touched.

Removal rules per worktree `<repo>.agy/<id>`:
- **Eligible**: `gh pr list --head coxd-agy/<id> --state all` has a `MERGED` PR, or the board
  `/api/tasks?all=1` reports the task as `landed` or `archived`. Otherwise kept (`pr open/unknown`).
- **Clean**: kept if `git status --porcelain` is non-empty (`uncommitted changes`).
- **Inactive**: kept if `ps` shows an active `agy` or `agy-next` process referencing `<id>` or
  `<repo>.agy/<id>` (`active run`).
- **Remove**: removes the worktree (`git worktree remove --force`), deletes the local branch
  `coxd-agy/<id>`, deletes `origin/coxd-agy/<id>` if the PR was `MERGED` and the remote branch
  still exists, and runs `git worktree prune`.

`--dry-run` prints what would be removed and which remote branches would be deleted without
modifying anything. Normal `agy-next <task_id>` runs also perform an automatic quiet prune
before creating the worktree (excluding `<task_id>`, printing only when something is removed or
a remote branch is deleted, and never failing the run; set `AGY_NEXT_PRUNE=0` to disable).

### Board usage reporting

Once per confirmed publish, `agy-next` scans the saved stream (`$tmp/agy.out`) for the final
`result` event's `usage` and `duration_seconds` (falling back to `$tmp/usage.json` and
`SECONDS - run_t0` when no `result` event is present) and sends a single
`POST /api/task/<id>/agy-usage` with:

```json
{
  "input_tokens": 120000,
  "output_tokens": 30000,
  "thinking_tokens": 10000,
  "cache_read_tokens": 60000,
  "duration_seconds": 360,
  "model": "gemini-4-hydrogen-high"
}
```

- **Once per publish**: Nothing is posted if `agy` made no changes or if you decline the publish prompt.
- **Warn and continue**: The request uses `curl -m 5 --connect-timeout 3 -s -f`. If the board is
  unreachable, times out, or returns an error, `agy-next` prints a warning to stderr
  (`agy-next: warning: could not post usage to board`) and still exits `0` after pushing.
- **Board label & subscription separation**: The board renders a separate meta line on the card
  (`agy: 220k tok · 6m · ≈$1.40 (subscription)`) and a separate monthly summary line in the spend
  panel (`agy (subscription): N runs · X M tokens · ≈$Y`) with the tooltip
  `"≈ API price (paid by subscription)"`. Because `agy` runs under your subscription, its
  estimated USD is display-only and is **never** added to `spend`, `cost_ledger`, `claude_total`,
  `model_spend`, or the monthly Claude total.
- **Price table & override file**: `coxd/agyusage.py` estimates API-equivalent cost from a static
  `PRICES` table in USD per 1M tokens (including Hydrogen at `1.50` input / `7.50` output, with
  thinking tokens billed at the output rate, `cache_read` at `0.10 × input`, and a `default`
  fallback for unknown models). You can override or add model rates in
  `$COXD_HOME/agy-prices.json`; if the file is missing or malformed, `coxd` falls back to the
  built-in defaults.

### Board limits reporting

After a run has ended (published, declined, or no changes, including a rate-limited stop),
`agy-next` runs `agy usage` exactly once with a 20 second limit (no run started means no call).
It takes only the two `Gemini Models` rows (`Weekly` and `Five Hour Limit Remaining`) and sends
them with the same address and headers as the usage post to `POST /api/agy-limits`:

```json
{"five_hour": {"left_pct": 92, "resets_at": 1893000000.0},
 "weekly": {"left_pct": 95, "resets_at": null}}
```

`resets_at` is the date column in epoch seconds. An ISO 8601 time such as
`2027-03-05T12:03:52Z` (seconds optional, ending in `Z` or an offset like `-05:00`) is read in the
zone it names. The older `YYYY-MM-DD HH:MM` form is read as this computer's local time. It is `null`
while a limit is untouched and the date is missing. An old `agy` without `usage`, a time-out,
changed text, a missing row or an unreachable board gives at most one short warning line on
stderr and never changes the exit code.

## Sandbox and safety

agy runs with `--sandbox` (terminal restrictions) by default; `--no-sandbox` turns it off
for one run. Tests and builds execute repo code as you, so the allow-list is a guard rail,
not isolation: watch the run, and keep the y/N publish step.

The raw agy stream of each run is kept in `~/.local/state/agy-next/runs/` (newest 20) so a
denied command can be diagnosed after the run.

## Permissions

File access is granted per run by agy-next itself (`write_file`/`read_file` for that run's
worktree, by absolute path, via `agy --settings`); do not add file rules to the global file.
Also clear any old "always allow" approvals saved by the Antigravity app
(`~/.gemini/config/config.json` -> `userSettings.globalPermissionGrants`): they are added to
every run and can be far broader than these lists.

Merge the `permissions` allow/deny lists (read-only commands limited to paths inside the
worktree, tests/builds, git add/commit; no chaining, redirects or `$()`) from `agy-settings.example.json` into
`~/.gemini/antigravity-cli/settings.json` (create it if missing; append to existing
arrays rather than replacing them).

## Google consumer-plan rules

The terms now permit running the unmodified Antigravity CLI in headless mode from scripts.
But accounts have still been suspended without a stated cause, so be careful: keep batches
small (`--batch` takes at most 3 tasks) and keep every run person-started, in the foreground,
from your own login. coxd, timers, cron and schedulers must still never start agy-next.
If agy-next exits `4` (access refused), do not run it again until you have checked your account.

In the Antigravity app, turn **Enable Telemetry** off (Settings) before using it on
private repos.
