#!/bin/sh
# Runs as root before coxd starts. Sets the file boundary between the control plane
# (root: store, registry, credentials, push) and the worker user (coxd/sandbox.py).
# Idempotent; re-applied on every start because volumes keep old ownership.
set -eu
umask 007   # files coxd creates are never world-readable
u="${COXD_WORKER_USER:-}"
if [ -n "$u" ]; then
    # Worker-owned: task worktrees, its claude login (it must read its own token).
    mkdir -p /work "/home/$u/.claude"
    # Only touch what is wrong: a blanket `chown -R` rewrites every inode of a 12 GB tree
    # (incl. the shared package caches) on each restart. Missing -xdev is fine: no nested mounts.
    chown "$u:$u" /work
    find /work -xdev \( ! -user "$u" -o ! -group "$u" \) -exec chown -h "$u:$u" {} +
    chown -R "$u:$u" "/home/$u/.claude"
    # Shared pnpm store / pip / uv caches + base venvs (same fs as worktrees → hard-links).
    cache="${COXD_CACHE_DIR:-/work/.cache}"
    mkdir -p "$cache/pnpm-store" "$cache/pip" "$cache/uv" "$cache/venvs"
    chown "$u:$u" "$cache" "$cache/pnpm-store" "$cache/pip" "$cache/uv" "$cache/venvs"
    # Worker TMPDIR is a tmpfs (compose); keep it world-writable+sticky.
    t="${COXD_WORKER_TMPDIR:-/tmp/coxd}"
    mkdir -p "$t" && chmod 1777 "$t"
    chmod 2770 /work
    chmod 700 "/home/$u/.claude"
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
    [ -d "$h/worktrees" ] && chown -R "$u:$u" "$h/worktrees"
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
