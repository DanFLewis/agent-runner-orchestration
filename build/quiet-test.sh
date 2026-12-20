#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Single-call test runner from <worktree>/build with Qt/vcpkg PATH & FORGE_CARDSFOLDER.
# Full output is saved to <worktree>/build/.last-test.log before any filtering
# (avoids broken-pipe truncation on forge_coverage_test).

set -u

usage() {
  cat <<'EOF'
Usage: bash <repo>/build/quiet-test.sh [--reason <regex>] [--dump <path>] <worktree> <target_or_exe...> [-- <extra_args...>]

Options:
  --reason <regex>  For forge_coverage_test, also print up to 25 lines matching <regex>.
  --dump <path>     Export FORGE_COVERAGE_DUMP=<path>.
  -h, --help        Show this help message and exit.
EOF
}

reason_regex=""
dump_path=""

while [ $# -gt 0 ]; do
  case "$1" in
    --reason)
      [ $# -ge 2 ] || { echo "quiet-test: --reason requires an argument" >&2; exit 2; }
      reason_regex="$2"; shift 2 ;;
    --dump)
      [ $# -ge 2 ] || { echo "quiet-test: --dump requires an argument" >&2; exit 2; }
      dump_path="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    --) shift; break ;;
    -*) echo "quiet-test: unknown option: $1" >&2; usage >&2; exit 2 ;;
    *) break ;;
  esac
done

if [ $# -lt 2 ]; then
  usage >&2
  exit 2
fi

wt_arg="$1"
shift

targets=()
extra_args=()
seen_sep=0
for arg in "$@"; do
  if [ "$seen_sep" -eq 0 ] && [ "$arg" = "--" ]; then
    seen_sep=1
    continue
  fi
  if [ "$seen_sep" -eq 0 ]; then
    targets+=("$arg")
  else
    extra_args+=("$arg")
  fi
done

if [ ${#targets[@]} -eq 0 ]; then
  usage >&2
  exit 2
fi

if [ ${#targets[@]} -gt 1 ]; then
  case " ${extra_args[*]} " in
    *" --gtest_filter"*)
      echo "FAIL (exit 2): --gtest_filter cannot be combined with multiple test targets" >&2
      exit 2
      ;;
  esac
fi

wt=$(cd "$wt_arg" 2>/dev/null && pwd)
if [ -z "$wt" ] || [ ! -d "$wt/build" ]; then
  echo "FAIL (exit 2): missing build dir in '$wt_arg'" >&2
  exit 2
fi

export PATH="$(cygpath -u "$AGENT_RUNNER_QT_PREFIX" 2>/dev/null || echo "$AGENT_RUNNER_QT_PREFIX")/bin:$AGENT_RUNNER_VCPKG_INSTALLED_DIR/x64-windows/debug/bin:$AGENT_RUNNER_VCPKG_INSTALLED_DIR/x64-windows/bin:$PATH"
export FORGE_CARDSFOLDER="${FORGE_CARDSFOLDER:-$AGENT_RUNNER_FORGE_CARDSFOLDER}"
if [ -n "$dump_path" ]; then
  export FORGE_COVERAGE_DUMP="$dump_path"
fi

cd "$wt/build" || exit 2
log="$wt/build/.last-test.log"
first_fail_log=""
last_pass_log=""
overall_rc=0

resolve_exe() {
  local name="$1"
  if [ -f "$name" ]; then
    echo "$name"
    return 0
  fi
  if [ -f "$name.exe" ]; then
    echo "$name.exe"
    return 0
  fi
  find . -maxdepth 4 -type f \( -name "$name.exe" -o -name "$name" \) 2>/dev/null \
    | awk '{print length($0), $0}' | sort -n | head -n 1 | cut -d' ' -f2-
}

for target in "${targets[@]}"; do
  suite_filter=""
  exe=$(resolve_exe "$target")
  if { [ -z "$exe" ] || [ ! -f "$exe" ]; } && [ -f "$wt/build/test-suite-map.tsv" ]; then
    map_line=$(awk -F'\t' -v t="$target" '$1==t {print $2 "\t" $3; exit}' "$wt/build/test-suite-map.tsv" 2>/dev/null || true)
    if [ -n "$map_line" ]; then
      suite_exe=${map_line%%$'\t'*}
      suite_filter=${map_line#*$'\t'}
      exe=$(resolve_exe "$suite_exe")
    fi
  fi
  if [ -z "$exe" ] || [ ! -f "$exe" ]; then
    echo "FAIL ${target}: executable not found under $wt/build"
    [ "$overall_rc" -eq 0 ] && overall_rc=2
    continue
  fi

  bname=$(basename "$target")
  target_log="$wt/build/.last-test-${bname}.log"
  run_args=("${extra_args[@]}")
  if [ -n "$suite_filter" ]; then
    case " ${extra_args[*]} " in
      *" --gtest_filter"*) ;;
      *) run_args=("--gtest_filter=$suite_filter" "${run_args[@]}") ;;
    esac
  fi
  start_ts=$(date +%s)
  "$exe" "${run_args[@]}" > "$target_log" 2>&1
  rc=$?
  elapsed=$(( $(date +%s) - start_ts ))

  zero_tests=0
  if [ "$rc" -eq 0 ] && grep -q 'Running 0 tests from 0 test suites' "$target_log" 2>/dev/null; then
    rc=1
    zero_tests=1
  fi

  if [ "$rc" -eq 0 ]; then
    last_pass_log="$target_log"
  elif [ -z "$first_fail_log" ]; then
    first_fail_log="$target_log"
  fi

  if [ "$bname" = "forge_coverage_test" ]; then
    if [ "$rc" -eq 0 ]; then
      echo "PASS ${bname} (${elapsed}s)"
    else
      echo "FAIL ${bname} (exit ${rc}, ${elapsed}s) [log: ${target_log}]"
      [ "$overall_rc" -eq 0 ] && overall_rc="$rc"
    fi
    awk '/^Forge coverage:/{p=1} p{print; if(/^[[:space:]]*$/) exit}' "$target_log" | tr -d '\r'
    grep -aE '^\[  (PASSED|FAILED)  \]' "$target_log" 2>/dev/null | tr -d '\r' || true
    if [ -n "$reason_regex" ]; then
      grep -aE "$reason_regex" "$target_log" 2>/dev/null | head -n 25 | tr -d '\r' || true
    fi
    if [ "$rc" -ne 0 ]; then
      if [ "$zero_tests" -eq 1 ]; then
        echo "Running 0 tests from 0 test suites (check --gtest_filter)"
      else
        fc_err=$(grep -aE 'Failure|Expected:|Actual:|error:|ASSERT|FATAL' "$target_log" 2>/dev/null | head -n 30 | tr -d '\r')
        if [ -n "$fc_err" ]; then
          printf '%s\n' "$fc_err"
        else
          tail -n 30 "$target_log" 2>/dev/null | tr -d '\r'
        fi
      fi
    fi
  else
    if [ "$rc" -eq 0 ]; then
      summary=$(grep -aE '^\[  PASSED  \]|All tests passed|^Totals:' "$target_log" 2>/dev/null | tail -n 1 | tr -d '\r')
      echo "PASS ${bname}: ${summary:-ok} (${elapsed}s)"
    else
      echo "FAIL ${bname} (exit ${rc}, ${elapsed}s) [log: ${target_log}]"
      [ "$overall_rc" -eq 0 ] && overall_rc="$rc"
      if [ "$zero_tests" -eq 1 ]; then
        echo "Running 0 tests from 0 test suites (check --gtest_filter)"
      else
        fail_lines=$(grep -aE '\[  FAILED  \]|Failure|Expected:|Actual:|error:' "$target_log" 2>/dev/null | head -n 40 | tr -d '\r')
        if [ -n "$fail_lines" ]; then
          printf '%s\n' "$fail_lines"
        else
          tail -n 35 "$target_log" 2>/dev/null | tr -d '\r'
        fi
      fi
    fi
  fi
done

if [ -n "$first_fail_log" ] && [ -f "$first_fail_log" ]; then
  cp "$first_fail_log" "$log" 2>/dev/null || true
elif [ -n "$last_pass_log" ] && [ -f "$last_pass_log" ]; then
  cp "$last_pass_log" "$log" 2>/dev/null || true
fi

exit "$overall_rc"
