#!/bin/sh
# Sourced by entrypoint.sh, coxd/gitperms.py (and by tests/test_entrypoint_git_perms.py).
#
# harden_git_dir <gitdir> <worker-user>
# Sets the file boundary on one /repo/*/.git so the worker can run git (fetch, worktree,
# commit) with no manual chmod, while config and hooks stay out of its reach.
#   - everything under .git: group <worker>, g+rwX, directories setgid
#   - .git root: root:<worker> 3775 (setgid + sticky): the worker can create and remove its
#     OWN files there (index.lock, FETCH_HEAD, ORIG_HEAD, packed-refs.lock) but, because of
#     the sticky bit, cannot delete or rename root-owned entries
#   - root-owned 644 pins for every git-config path a worker could otherwise plant in the
#     group-writable root: config, config.worktree (empty) and commondir ("." = this gitdir
#     is its own common dir). A planted commondir/config.worktree would make root's git
#     read worker-controlled config/hooks; as existing root-owned files under the sticky
#     bit they cannot be created, replaced or deleted by the worker.
#   - hooks/ and modules/ always exist, root-owned, not group/other-writable
#   - worktrees/ always exists as a real directory, root:<worker> 2775, so the worker can
#     create its per-worktree admin dirs (a symlink or file in its place is removed first)
# The worker can write inside .git, so root must NEVER follow a symlink it planted: every
# chown/chgrp is -h, chown/chgrp sweeps use `find -execdir` (no parent-swap following),
# recursive chmods go through _gp_chmod_sweep (fchmod on an O_NOFOLLOW fd, so a swap after
# the type check cannot redirect it; chmod(1) itself follows links named on its command
# line), and a pinned path that is not a real file/dir is replaced, not followed.
# A path that vanishes mid-walk (the worker racing us) is tolerated; any other error fails.
# COXD_GIT_ROOT_OWNER (default root:root) and COXD_GIT_WORKER_GROUP (default <worker>)
# exist only so the test can exercise this without being root.

# _gp_tolerant <cmd...>: run it; succeed if it failed only because paths vanished (ENOENT).
_gp_tolerant() {
    _gp_err=$(LC_ALL=C "$@" 2>&1 >/dev/null) && return 0
    _gp_other=$(printf '%s\n' "$_gp_err" | grep -v 'No such file or directory' | grep -v '^$' || true)
    [ -z "$_gp_other" ] && return 0
    printf '%s\n' "$_gp_err" >&2
    return 1
}

# _gp_chmod_sweep <share|nowrite> <dir>: recursive chmod that never follows a symlink.
# Each entry is opened O_NOFOLLOW relative to its (already opened) parent fd and changed with
# fchmod, so the worker swapping an entry for a link mid-walk cannot make root chmod the
# link's target. share = g+rw (+x if dir or any x bit) and g+s on dirs; nowrite = go-w.
# Entries that vanish are skipped; swapped-for-symlink entries (ELOOP) are skipped.
_gp_chmod_sweep() {
    python3 -I -c '
import os, stat, sys
mode, root = sys.argv[1], sys.argv[2]
def apply(fd, st):
    m = stat.S_IMODE(st.st_mode)
    if mode == "share":
        m |= 0o060
        if stat.S_ISDIR(st.st_mode) or m & 0o111:
            m |= 0o010
        if stat.S_ISDIR(st.st_mode):
            m |= 0o2000
    else:
        m &= ~0o022
    if m != stat.S_IMODE(st.st_mode):
        os.fchmod(fd, m)
def walk(dfd, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, dir_fd=dfd)
    except (FileNotFoundError, NotADirectoryError):
        return
    except OSError as e:
        if e.errno == 40:  # ELOOP: a symlink; leave it alone
            return
        raise
    try:
        st = os.fstat(fd)
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)):
            return
        apply(fd, st)
        if stat.S_ISDIR(st.st_mode):
            for n in os.listdir(fd):
                walk(fd, n)
    finally:
        os.close(fd)
try:
    top = os.open(os.path.dirname(root.rstrip("/")) or ".", os.O_RDONLY | os.O_DIRECTORY)
    walk(top, os.path.basename(root.rstrip("/")))
except OSError as e:
    print("git-perms: chmod sweep of %s failed: %s" % (root, e), file=sys.stderr)
    sys.exit(1)
' "$1" "$2"
}

# _gp_install <path> <owner[:group]> <mode> <content>: replace <path> with a fresh regular
# file. Built under a random O_EXCL name and renamed into place, so a symlink planted at
# <path> is replaced, never written through; the result is verified.
_gp_install() {
    _gp_t=$(mktemp "$1.XXXXXX") || return 1
    if ! { printf '%s' "$4" > "$_gp_t" && chown -h "$2" "$_gp_t" && chmod "$3" "$_gp_t"; }; then
        rm -f "$_gp_t"; return 1
    fi
    rm -rf "$1"
    mv -fT "$_gp_t" "$1" || { rm -f "$_gp_t"; return 1; }
    if [ -L "$1" ] || [ ! -f "$1" ]; then
        echo "git-perms: $1 is not a regular file after install" >&2; return 1
    fi
}

# _gp_real_dir <path> <owner:group> <mode>: ensure <path> is a real directory (a symlink or
# file in its place is removed, not followed), owned and moded as given.
_gp_real_dir() {
    if [ -L "$1" ] || [ ! -d "$1" ]; then rm -rf "$1"; mkdir "$1" || return 1; fi
    chown -h "$2" "$1" || return 1
    # root-owned now, so the worker cannot swap it; re-check before chmod follows links
    if [ -L "$1" ] || [ ! -d "$1" ]; then
        echo "git-perms: $1 is not a real directory" >&2; return 1
    fi
    chmod "$3" "$1"
}

# _gp_own_file <path> <owner[:group]> <mode>: chown/chmod an existing regular file without
# following a symlink; a path that is not a real file is replaced by an empty one.
_gp_own_file() {
    if [ -L "$1" ] || [ ! -f "$1" ]; then
        _gp_install "$1" "$2" "$3" "" || return 1
        return 0
    fi
    chown -h "$2" "$1" || return 1
    # root-owned now, so the worker cannot swap it; re-check before chmod follows links
    if [ -L "$1" ] || [ ! -f "$1" ]; then
        echo "git-perms: $1 was swapped for a non-file" >&2; return 1
    fi
    chmod "$3" "$1"
}

harden_git_dir() {
    g="$1"; u="$2"
    ro="${COXD_GIT_ROOT_OWNER:-root:root}"
    wg="${COXD_GIT_WORKER_GROUP:-$u}"
    if [ -L "$g" ] || [ ! -d "$g" ]; then
        echo "git-perms: $g is not a real directory" >&2; return 1
    fi
    _gp_tolerant find "$g" -execdir chgrp -h "$wg" {} + || return 1
    _gp_chmod_sweep share "$g" || return 1
    # Plain files at the .git root (HEAD, index, packed-refs, ...) must belong to the
    # worker: the sticky bit would otherwise stop it from renaming a root-owned one over
    # itself, which git's lock-and-rename updates need. The pinned names are excluded;
    # hooks/ is a directory and is not matched.
    _gp_tolerant find "$g" -maxdepth 1 -type f ! -name config ! -name config.worktree \
        ! -name commondir ! -name FETCH_HEAD -execdir chown -h "$u" {} + || return 1
    # FETCH_HEAD is opened in place (O_CREAT, no rename) by both root and the worker.
    # With fs.protected_regular=2 (the NAS kernel default) such an open in a sticky,
    # group-writable directory is refused unless the file belongs to the opener or to
    # the directory owner, even for root. Owned by the directory owner, both can open it.
    _gp_own_file "$g/FETCH_HEAD" "${ro%%:*}:$wg" 664 || return 1
    chown -h "${ro%%:*}:$wg" "$g" || return 1
    chmod 3775 "$g"
    # Re-create the pins from scratch: a worker-planted one (any type or content) is replaced.
    _gp_install "$g/commondir" "$ro" 644 "." || return 1
    _gp_install "$g/config.worktree" "$ro" 644 "" || return 1
    _gp_own_file "$g/config" "$ro" 644 || return 1
    # hooks/ and modules/ (submodule git dirs, each with its own config and hooks) are
    # root-owned and not group/other-writable. Under the sticky root the worker can
    # neither replace them nor plant one, so a fetch that recurses into a submodule
    # never reads worker-controlled config or hooks.
    for d in hooks modules; do
        if [ -L "$g/$d" ] || [ ! -d "$g/$d" ]; then rm -rf "$g/$d"; mkdir "$g/$d" || return 1; fi
        _gp_tolerant find "$g/$d" -execdir chown -h "$ro" {} + || return 1
        _gp_chmod_sweep nowrite "$g/$d" || return 1
    done
    # worktrees/: the worker creates its per-worktree admin dirs here. Root-owned, group
    # <worker>, setgid; a planted symlink is replaced, never chowned through.
    _gp_real_dir "$g/worktrees" "${ro%%:*}:$wg" 2775 || return 1
}
