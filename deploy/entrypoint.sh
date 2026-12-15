#!/bin/sh
# Runs as root before coxd starts. Sets the file boundary between the control plane
# (root: store, registry, credentials, push) and the worker user (coxd/sandbox.py).
# Idempotent; re-applied on every start because volumes keep old ownership.
set -eu
umask 007   # files coxd creates are never world-readable
u="${COXD_WORKER_USER:-}"
if [ -n "$u" ]; then
    # Worker-owned: task worktrees, its claude login (it must read its own token).
    # Only chown entries whose owner or group differs (-h avoids following worker symlinks;
    # no -L, and -xdev stays on each mount). Skipping already-owned worktrees/node_modules
    # keeps container restarts fast instead of walking every file on every boot.
    work_dir="${COXD_WORK_DIR:-/work}"
    claude_dir="${COXD_CLAUDE_DIR:-/home/$u/.claude}"
    wg="${COXD_WORKER_GROUP:-$u}"
    mkdir -p "$work_dir" "$claude_dir"
    # Control-plane state dir (also holds the ready flag, see repair_ownership below).
    h="${COXD_HOME:?}"
    mkdir -p "$h"
    # Whole-tree repair runs in the background AFTER the server starts (the board must
    # answer in seconds, not minutes). coxd's supervisor starts no task until this flag
    # exists (COXD_OWNERSHIP_READY_FILE), so workers never hit a permission error.
    ready="${COXD_OWNERSHIP_READY_FILE:-$h/.ownership-ready}"
    export COXD_OWNERSHIP_READY_FILE="$ready"
    rm -f "$ready"   # a stale flag from the previous boot must not open the gate early
    # The roots themselves are fixed synchronously (cheap); their contents in the background.
    find "$work_dir" "$claude_dir" -maxdepth 0 \( ! -user "$u" -o ! -group "$wg" \) \
        -exec chown -h "$u:$wg" {} +
    # Shared pnpm store / pip / uv caches + base venvs (same fs as worktrees → hard-links).
    cache="${COXD_CACHE_DIR:-$work_dir/.cache}"
    mkdir -p "$cache/pnpm-store" "$cache/pip" "$cache/uv" "$cache/venvs"
    find "$cache" "$cache/pnpm-store" "$cache/pip" "$cache/uv" "$cache/venvs" -maxdepth 0 \
        \( ! -user "$u" -o ! -group "$wg" \) -exec chown -h "$u:$wg" {} +
    # Worker TMPDIR is a tmpfs (compose); keep it world-writable+sticky.
    t="${COXD_WORKER_TMPDIR:-/tmp/coxd}"
    mkdir -p "$t" && chmod 1777 "$t"
    chmod 2770 "$work_dir"
    chmod 700 "$claude_dir"
    # Target repos: the worker commits in its worktree, so the shared git object store
    # and refs are group-writable (core.sharedRepository=group is set system-wide).
    # harden_git_dir (git-perms.sh) makes the .git root root:$u 3775 and pins root-owned
    # config, config.worktree, commondir and hooks/ so the worker cannot make root run its code.
    . "${COXD_GIT_PERMS:-/usr/local/bin/coxd-git-perms.sh}"
    for g in /repo/*/.git; do
        [ -d "$g" ] || continue
        harden_git_dir "$g" "$u"
    done
    # Control-plane state: root only. 711 lets the worker reach worktrees of tasks
    # dispatched before /work existed, without listing or reading anything else.
    chmod 711 "$h"
    for f in "$h"/coxd.sqlite*; do [ -e "$f" ] && chmod 600 "$f"; done
    [ -d "$h/repos" ] && chmod -R go-rwx "$h/repos"
    repair_ownership() {
        # Subshell: failures here must neither kill the entrypoint (set -e) nor open the gate.
        (
            set +e
            start=$(date +%s)
            list="$h/.own-fixed.$$"
            : > "$list"
            rc=0
            # Full repair (no pruning) whenever the worker uid:gid differs from the one the last
            # clean repair recorded, or nothing is recorded: pruned trees would otherwise keep
            # the previous owner. The marker (on the data volume) is written only after a clean pass.
            cur_uid=$(id -u "$u" 2>&1) || cur_uid="$u"
            case "$wg" in
                *[!0-9]*) cur_gid=$(getent group "$wg" | cut -d: -f3) ;;
                *) cur_gid="$wg" ;;
            esac
            [ -n "${cur_gid:-}" ] || cur_gid="$wg"
            cur_id="$cur_uid:$cur_gid"
            marker="${COXD_OWNER_MARKER:-$h/.owner-repair-uidgid}"
            last=""
            [ -f "$marker" ] && last=$(cat "$marker")
            if [ "$last" = "$cur_id" ]; then mode=pruned; else mode=full; fi
            for d in "$work_dir" "$claude_dir" "$h/worktrees"; do
                [ -d "$d" ] || continue
                # -h never follows symlinks, no -L, -xdev stays on each mount.
                if [ "$mode" = full ]; then
                    find "$d" -xdev -ignore_readdir_race \
                        \( ! -user "$u" -o ! -group "$wg" \) -print -exec chown -h "$u:$wg" {} + >> "$list" || rc=1
                else
                    # Prune dependency trees and the shared caches (the pruned directory itself
                    # is still fixed).
                    find "$d" -xdev -ignore_readdir_race \
                        \( -name node_modules -o -name .venv -o -name .turbo -o -name .next -o -path "$cache" \) -prune \
                        -a \( ! -user "$u" -o ! -group "$wg" \) -print -exec chown -h "$u:$wg" {} + \
                        -o \( ! -user "$u" -o ! -group "$wg" \) -print -exec chown -h "$u:$wg" {} + >> "$list" || rc=1
                fi
            done
            n=$(wc -l < "$list" | tr -d ' ')
            rm -f "$list"
            secs=$(( $(date +%s) - start ))
            # The flag is ALWAYS written once the pass ends: nothing else runs while the gate is
            # closed, so a leftover error (e.g. a file vanishing mid-scan) must not wedge
            # every task until the next restart. Failures are logged loudly instead.
            if [ "$rc" -eq 0 ]; then
                echo "coxd-entrypoint: ownership repair ($mode) fixed $n entries in ${secs}s"
                printf '%s\n' "$cur_id" > "$marker" \
                    || echo "coxd-entrypoint: cannot write $marker; next boot repeats the full repair" >&2
            else
                echo "coxd-entrypoint: WARNING ownership repair finished WITH ERRORS after ${secs}s ($n entries fixed); some paths may still have the wrong owner" >&2
            fi
            : > "$ready" || echo "coxd-entrypoint: cannot write ready flag $ready; tasks stay blocked" >&2
        ) &
    }
    repair_ownership
fi
# Root's own git (fetch, push, rebase in coxd/) runs in repos the worker can write to.
# Command-line-scope config beats anything in a repo's config files, so pin the settings
# that would make git run a program or recurse into worker-reachable git dirs.
export GIT_CONFIG_COUNT=5
export GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null
export GIT_CONFIG_KEY_1=core.fsmonitor GIT_CONFIG_VALUE_1=false
export GIT_CONFIG_KEY_2=fetch.recurseSubmodules GIT_CONFIG_VALUE_2=false
export GIT_CONFIG_KEY_3=submodule.recurse GIT_CONFIG_VALUE_3=false
export GIT_CONFIG_KEY_4=protocol.ext.allow GIT_CONFIG_VALUE_4=never
exec "$@"
