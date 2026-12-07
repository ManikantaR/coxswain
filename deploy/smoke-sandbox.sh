#!/bin/sh
# Post-deploy proof of the worker boundary. Runs INSIDE the coxd container as root:
#   ssh nas 'docker exec -i coxd sh -s' < deploy/smoke-sandbox.sh
# Every line must say ok. Prints no secret values (only whether a read succeeded).
# SMOKE_MOUNTS_ONLY=1 SMOKE_MOUNTINFO=<file> runs just the mount check on a sample (tests).
u="${COXD_WORKER_USER:?}"
as() { setpriv --reuid="$u" --regid="$u" --init-groups --no-new-privs --inh-caps=-all "$@"; }
fail=0
ok()   { echo "ok   $1"; }
bad()  { echo "FAIL $1"; fail=1; }
denied()  { if as "$@" >/dev/null 2>&1; then bad "worker CAN: $*"; else ok "worker cannot: $*"; fi; }
allowed() { if as "$@" >/dev/null 2>&1; then ok "worker can: $*"; else bad "worker CANNOT: $*"; fi; }

mi="${SMOKE_MOUNTINFO:-/proc/self/mountinfo}"
# No NAS share, cloud-storage or document volume may be mounted in the container
# (gate for setting intake: true on a repo with data_globs). Fail-closed: every mountpoint
# and filesystem type must be on the allowlist of what compose creates; anything else fails.
# SMOKE_MOUNTINFO overrides the file read (tests feed a sample).
# mountinfo fields: $4 = mount root on the source fs, $5 = mountpoint (spaces as \040);
# fstype is the field after the "-" separator.
if [ -r "$mi" ]; then
  mounts=$(awk '{t=""; for(i=1;i<=NF;i++) if($i=="-"){t=$(i+1); break} print $5, t, $4}' "$mi")
  badmp=$(echo "$mounts" | awk -v home="${COXD_HOME:-/data/coxswain}" -v u="$u" '
    $1=="/" || $1==home || $1=="/repo" || $1=="/work" || $1=="/tmp/coxd" || $1=="/home/" u "/.claude" { next }
    $1=="/etc/hosts" || $1=="/etc/hostname" || $1=="/etc/resolv.conf" { next }
    $1 ~ /^\/(proc|sys|dev)(\/|$)/ { next }
    { print $1 }')
  [ -z "$badmp" ] && ok "only expected mountpoints present" || bad "unexpected mountpoint(s): $(echo $badmp)"
  badfs=$(echo "$mounts" | awk '$2 !~ /^(overlay|btrfs|ext[234]|xfs|proc|sysfs|tmpfs|devtmpfs|devpts|mqueue|cgroup2?|shm)$/ { print $2 }' | sort -u)
  [ -z "$badfs" ] && ok "no network/cloud filesystem mounted" || bad "unexpected filesystem type(s): $(echo $badfs)"
  # Disk/network-backed mounts must be docker-managed named volumes (or the per-container
  # resolv.conf/hostname/hosts files). A host share bound onto /repo etc. has another root.
  badroot=$(echo "$mounts" | awk '
    $2 ~ /^(btrfs|ext[0-9]*|xfs|nfs[0-9]*|cifs|smb.*|fuse.*)$/ &&
    $3 !~ /^\/(@docker|docker)\/volumes\/[^\/]+\/_data$/ &&
    $3 !~ /^\/(@docker|docker)\/containers\/[0-9a-f]{64}\/(resolv\.conf|hostname|hosts)$/ { print $1 }')
  [ -z "$badroot" ] && ok "no document/data volume mounted" || bad "mount not backed by a docker volume: $(echo $badroot)"
else
  bad "cannot read $mi to check data mounts"
fi
[ "${SMOKE_MOUNTS_ONLY:-}" = 1 ] && { [ $fail = 0 ] && echo "ALL OK" || { echo "SOME CHECKS FAILED"; exit 1; }; exit 0; }
denied cat "$COXD_HOME/coxd.sqlite"
denied ls "$COXD_HOME/repos"
denied sh -c "echo x > $COXD_HOME/probe"
denied cat /proc/1/environ
denied ls /root
[ -e /var/run/docker.sock ] && bad "docker.sock is mounted" || ok "no docker.sock"
[ -d /volume1/docker ] && bad "/volume1/docker is mounted" || ok "no /volume1/docker"
allowed sh -c 'touch /work/.probe && rm /work/.probe'
allowed test -r "/home/$u/.claude"
[ "$(stat -c '%U:%G' /work)" = "$u:$u" ] && ok "/work owned by $u:$u" || bad "/work not owned by $u:$u"
badwork=$(find /work -maxdepth 2 \( ! -user "$u" -o ! -group "$u" \) 2>/dev/null | head -n 1)
[ -z "$badwork" ] && ok "/work entries owned by $u:$u" || bad "/work entry wrong owner: $badwork"
# Disk-write cut (#206): shared caches must be writable by the worker and on the same
# filesystem as /work (hard-links), and the worker TMPDIR must be a tmpfs (no disk fsyncs).
cache="${COXD_CACHE_DIR:-/work/.cache}"
tmp="${COXD_WORKER_TMPDIR:-/tmp/coxd}"
allowed sh -c "touch $cache/pnpm-store/.probe && rm $cache/pnpm-store/.probe"
allowed sh -c "touch $cache/pip/.probe && rm $cache/pip/.probe"
allowed sh -c "touch $cache/uv/.probe && rm $cache/uv/.probe"
allowed sh -c "touch $tmp/.probe && rm $tmp/.probe"
# Tests write and run stub scripts in TMPDIR; a noexec tmpfs turns every gate red.
allowed sh -c "printf '#!/bin/sh\\nexit 0\\n' > $tmp/.probe.sh && chmod +x $tmp/.probe.sh && $tmp/.probe.sh; rc=\$?; rm -f $tmp/.probe.sh; exit \$rc"
[ "$(stat -c %d "$cache")" = "$(stat -c %d /work)" ] && ok "cache dir on the same device as /work" || bad "cache dir is NOT on the /work device (hard-links would copy)"
[ "$(stat -f -c %T "$tmp")" = "tmpfs" ] && ok "worker TMPDIR is tmpfs" || bad "worker TMPDIR $tmp is not tmpfs"
[ "$(as id -u)" = "$(id -u "$u")" ] && ok "worker uid is $(id -u "$u")" || bad "uid switch failed"
# Git boundary on the first target repo: the .git root is root:worker 3775, so the worker
# can fetch/worktree/commit with no manual chmod, but cannot touch config or hooks.
r=$(ls -d /repo/*/.git 2>&1 | head -1); r=${r%/.git}
if [ ! -d "$r/.git" ]; then
  bad "no target repo under /repo to check the git boundary"
else
  denied sh -c "echo x >> $r/.git/config"
  denied rm -f "$r/.git/config"
  denied sh -c "echo x > $r/.git/hooks/pre-commit"
  denied sh -c "touch $r/.git/hooks/pre-push"
  denied rm -f "$r/.git/commondir"
  denied sh -c "echo x > $r/.git/config.worktree"
  denied rm -f "$r/.git/config.worktree"
  denied sh -c "echo /work > $r/.git/commondir"
  denied sh -c "mv $r/.git/hooks $r/.git/hooks.x"
  denied sh -c "rm -rf $r/.git/hooks"
  denied sh -c "mkdir -p $r/.git/modules/x && echo x > $r/.git/modules/x/config"
  denied sh -c "mv $r/.git/modules $r/.git/modules.x"
  allowed git -C "$r" log -1 --format=%h
  allowed sh -c "touch $r/.git/index.lock && rm $r/.git/index.lock"
  allowed sh -c "touch $r/.git/FETCH_HEAD.probe && rm $r/.git/FETCH_HEAD.probe"
  # Local fetch (no network needed) writes FETCH_HEAD at the .git root as the worker.
  allowed git -C "$r" fetch . HEAD
  # ...and root can still write FETCH_HEAD afterwards (fs.protected_regular in the sticky root).
  git -C "$r" fetch . HEAD >/dev/null 2>&1 && ok "root fetch after worker fetch" || bad "root fetch after worker fetch"
  wt=/work/.smoke-wt
  as git -C "$r" worktree remove --force "$wt" >/dev/null 2>&1
  allowed git -C "$r" worktree add --detach "$wt" HEAD
  as git -C "$r" worktree remove --force "$wt" >/dev/null 2>&1
  as git -C "$r" worktree prune >/dev/null 2>&1
fi
coxd-claude --version >/dev/null 2>&1 && ok "coxd-claude runs" || bad "coxd-claude does not run"
[ $fail = 0 ] && echo "ALL OK" || { echo "SOME CHECKS FAILED"; exit 1; }
