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
# COXD_GIT_ROOT_OWNER (default root:root) and COXD_GIT_WORKER_GROUP (default <worker>)
# exist only so the test can exercise this without being root.
harden_git_dir() {
    g="$1"; u="$2"
    ro="${COXD_GIT_ROOT_OWNER:-root:root}"
    wg="${COXD_GIT_WORKER_GROUP:-$u}"
    chgrp -R "$wg" "$g"
    chmod -R g+rwX "$g"
    find "$g" -type d -exec chmod g+s {} +
    # Plain files at the .git root (HEAD, index, packed-refs, ...) must belong to the
    # worker: the sticky bit would otherwise stop it from renaming a root-owned one over
    # itself, which git's lock-and-rename updates need. The pinned names are excluded;
    # hooks/ is a directory and is not matched.
    find "$g" -maxdepth 1 -type f ! -name config ! -name config.worktree ! -name commondir \
        ! -name FETCH_HEAD -exec chown "$u" {} +
    # FETCH_HEAD is opened in place (O_CREAT, no rename) by both root and the worker.
    # With fs.protected_regular=2 (the NAS kernel default) such an open in a sticky,
    # group-writable directory is refused unless the file belongs to the opener or to
    # the directory owner, even for root. Owned by the directory owner, both can open it.
    [ -f "$g/FETCH_HEAD" ] || { rm -rf "$g/FETCH_HEAD"; : > "$g/FETCH_HEAD"; }
    chown "${ro%%:*}:$wg" "$g/FETCH_HEAD"
    chmod 664 "$g/FETCH_HEAD"
    chown "${ro%%:*}:$wg" "$g"
    chmod 3775 "$g"
    # Re-create the pins from scratch: a worker-planted one (any type or content) is replaced.
    rm -rf "$g/commondir" "$g/config.worktree"
    printf '.' > "$g/commondir"
    : > "$g/config.worktree"
    for f in config config.worktree commondir; do
        chown "$ro" "$g/$f"
        chmod 644 "$g/$f"
    done
    # hooks/ and modules/ (submodule git dirs, each with its own config and hooks) are
    # root-owned and not group/other-writable. Under the sticky root the worker can
    # neither replace them nor plant one, so a fetch that recurses into a submodule
    # never reads worker-controlled config or hooks.
    for d in hooks modules; do
        [ -d "$g/$d" ] || { rm -rf "$g/$d"; mkdir "$g/$d"; }
        chown -R "$ro" "$g/$d"
        chmod -R go-w "$g/$d"
    done
}
