#!/usr/bin/env bash
# Run every coxd/test_*.py from the repo root. Most are standalone scripts (python FILE,
# exit 0 = pass); files with `def test_` and no __main__/sys.exit are pytest files.
set -uo pipefail
export PY=${PYTHON:-python}
scripts=() pytests=() rc=0
for f in coxd/test_*.py; do
  if grep -qE '^(async )?def test_' "$f" && ! grep -qE '__main__|sys\.exit' "$f"; then
    pytests+=("$f")
  else
    scripts+=("$f")
  fi
done
echo "coxd tests: ${#scripts[@]} scripts, ${#pytests[@]} pytest files"
printf '%s\0' "${scripts[@]}" | xargs -0 -P "${JOBS:-4}" -I{} bash -c \
  'out=$(timeout 120 "$PY" "$1" 2>&1) || { printf "FAIL %s\n%s\n" "$1" "$out"; exit 1; }' _ {} || rc=1
"$PY" -m pytest -q "${pytests[@]}" || rc=1
exit $rc
