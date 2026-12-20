#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Compile all code in a worktree without linking the test programs. Use instead of a full build.
# Usage: bash <repo>/build/compile-only.sh <worktree>
# Then link and run only the relevant tests: pre-pr.sh <worktree> <test targets...>
# (pre-pr.sh and quiet-build.sh with no targets build and link everything.)
set -u
PLANS=$AGENT_RUNNER_PLANS_DIR
wt=$(cd "${1:?usage: compile-only.sh <worktree>}" 2>/dev/null && pwd) || { echo "FAIL: no such worktree" >&2; exit 2; }
[ -f "$wt/build/build.ninja" ] || { echo "FAIL: not configured; build one target with quiet-build.sh first" >&2; exit 2; }
cmd_file="$wt/build/.compile-only-$$.cmd"; log=$(mktemp); trap 'rm -f "$cmd_file"' EXIT
{
  echo "@echo off"
  echo "call \"C:\\Program Files (x86)\\Microsoft Visual Studio\\18\\BuildTools\\VC\\Auxiliary\\Build\\vcvars64.bat\" >nul || exit /b 1"
  echo "set \"PATH=${AGENT_RUNNER_QT_PREFIX_WIN}\\bin;C:\\Program Files\\CMake\\bin;%PATH%\""
  echo "python $AGENT_RUNNER_ROOT/build/compile-only.py || exit /b 1"
} > "$cmd_file"
cd "$wt" || exit 2
t=$(date +%s)
bash "$AGENT_RUNNER_ROOT/build/build-slot.sh" --elastic cmd.exe //c "$(cygpath -w "$cmd_file")" > "$log" 2>&1; rc=$?
if [ $rc -eq 0 ]; then echo "OK ($(( $(date +%s)-t ))s): $(grep -m1 compile-only: "$log"), no tests linked"; rm -f "$log"; exit 0; fi
echo "FAIL (exit $rc, $(( $(date +%s)-t ))s) [log: $log]"
grep -E '^FAILED:|error C|fatal error|ninja: error|CMake Error' "$log" | cut -c1-300 | head -40 || true
exit $rc
