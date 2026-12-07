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
    for d in "$work_dir" "$claude_dir"; do
        find "$d" -xdev \( ! -user "$u" -o ! -group "$wg" \) -exec chown -h "$u:$wg" {} +
    done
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
    h="${COXD_HOME:?}"
    mkdir -p "$h"
    chmod 711 "$h"
    for f in "$h"/coxd.sqlite*; do [ -e "$f" ] && chmod 600 "$f"; done
    [ -d "$h/repos" ] && chmod -R go-rwx "$h/repos"
    if [ -d "$h/worktrees" ]; then
        find "$h/worktrees" -xdev \( ! -user "$u" -o ! -group "$wg" \) -exec chown -h "$u:$wg" {} +
    fi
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
