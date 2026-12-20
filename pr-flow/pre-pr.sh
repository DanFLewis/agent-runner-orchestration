#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Single pre-push / pre-PR gate run by slice-worker BEFORE git push and gh pr create:
# 1. Clean tracked tree check
# 2. Fetch commander/<base> & merge-base
# 3. Optional merge of commander/<base> + build/test (skipped when --stacked)
# 4. clang-format 18.x on tracked files (commits if formatted)
# 5. Hard-fail checks: forge-coverage.md guard, CR-byte increase, attribution, proto numbering
# 6. Summary line on success

set -u

usage() {
  cat <<'EOF'
Usage: bash <repo>/pr-flow/pre-pr.sh [--base develop] [--allow-coverage-doc] [--allow-test-only] [--stacked] [--no-rules-sweep] <worktree> [test_targets...]

Options:
  --base <branch>       Base branch on remote 'commander' (default: develop).
  --allow-coverage-doc  Allow modifications to docs/forge-coverage.md.
  --allow-test-only     Allow PRs that only modify files under tests/ and docs/ (e.g. intentional CI/test-only fixes).
  --stacked             Skip merging commander/<base> (for stacked slices).
  --no-rules-sweep      Skip the automatic card_script_test / expr_eval_test / valid_selector_test sweep.
  -h, --help            Show this help message and exit.
EOF
}

base="develop"
allow_coverage_doc=0
allow_test_only=0
stacked=0
no_rules_sweep=0

while [ $# -gt 0 ]; do
  case "$1" in
    --base)
      [ $# -ge 2 ] || { echo "pre-pr: --base requires an argument" >&2; exit 2; }
      base="$2"; shift 2 ;;
    --allow-coverage-doc) allow_coverage_doc=1; shift ;;
    --allow-test-only) allow_test_only=1; shift ;;
    --stacked) stacked=1; shift ;;
    --no-rules-sweep) no_rules_sweep=1; shift ;;
    -h|--help) usage; exit 0 ;;
    --) shift; break ;;
    -*) echo "pre-pr: unknown option: $1" >&2; usage >&2; exit 2 ;;
    *) break ;;
  esac
done

if [ $# -lt 1 ]; then
  usage >&2
  exit 2
fi

wt_arg="$1"
shift
test_targets=("$@")

PLANS="$AGENT_RUNNER_PLANS_DIR"

wt=$(cd "$wt_arg" 2>/dev/null && pwd)
if [ -z "$wt" ] || ! git -C "$wt" rev-parse --git-dir >/dev/null 2>&1; then
  echo "pre-pr: invalid worktree '$wt_arg'" >&2
  exit 2
fi

cd "$wt" || exit 2

# 1. Verify no unstaged or uncommitted tracked changes (untracked like .slice-active is fine).
if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "pre-pr: dirty tracked files in worktree; commit or revert them first:" >&2
  { git diff --name-only; git diff --cached --name-only; } | sort -u >&2
  exit 2
fi

# 2. Fetch base and compute merge-base.
if ! git fetch -q commander "$base"; then
  echo "pre-pr: failed to fetch commander/$base" >&2
  exit 2
fi

mb=$(git merge-base HEAD "commander/$base" 2>/dev/null || true)
if [ -z "$mb" ]; then
  echo "pre-pr: cannot find merge-base with commander/$base" >&2
  exit 2
fi

# 3. Merge base unless --stacked, then build/test if requested or build/build.ninja exists.
ran_targets_in_merge=0
if [ "$stacked" -eq 0 ]; then
  base_head=$(git rev-parse "commander/$base" 2>/dev/null || true)
  if [ -n "$base_head" ] && [ "$mb" != "$base_head" ]; then
    if ! git merge --no-edit "commander/$base"; then
      echo "pre-pr: merge conflict with commander/$base:" >&2
      git diff --name-only --diff-filter=U >&2
      git merge --abort 2>/dev/null || true
      exit 3
    fi
    if [ ${#test_targets[@]} -gt 0 ] || [ -f "$wt/build/build.ninja" ]; then
      bash "$AGENT_RUNNER_ROOT/build/quiet-build.sh" "$wt" "${test_targets[@]}" || exit $?
      if [ ${#test_targets[@]} -gt 0 ]; then
        bash "$AGENT_RUNNER_ROOT/build/quiet-test.sh" "$wt" "${test_targets[@]}" || exit $?
        ran_targets_in_merge=1
      fi
    fi
    mb=$(git merge-base HEAD "commander/$base" 2>/dev/null || true)
  fi
fi

# 3a. No merge happened (base already merged, or --stacked): the named targets still have to be built and run.
if [ "$ran_targets_in_merge" -eq 0 ] && [ ${#test_targets[@]} -gt 0 ]; then
  bash "$AGENT_RUNNER_ROOT/build/quiet-build.sh" "$wt" "${test_targets[@]}" || exit $?
  bash "$AGENT_RUNNER_ROOT/build/quiet-test.sh" "$wt" "${test_targets[@]}" || exit $?
  ran_targets_in_merge=1
fi

# 3b. Fast local rules regression sweep when rules or server game files changed.
changed_files=$(git diff --name-only "$mb" HEAD)
if [ "$no_rules_sweep" -eq 0 ] && [ -f "$wt/build/build.ninja" ] && printf '%s\n' "$changed_files" | grep -qE '^(libcockatrice_rules|libcockatrice_network)/'; then
  sweep_targets=()
  for st in card_script_test expr_eval_test valid_selector_test; do
    already_ran=0
    if [ "$ran_targets_in_merge" -eq 1 ]; then
      for tt in "${test_targets[@]}"; do
        if [ "$tt" = "$st" ]; then
          already_ran=1
          break
        fi
      done
    fi
    if [ "$already_ran" -eq 0 ]; then
      sweep_targets+=("$st")
    fi
  done
  if [ ${#sweep_targets[@]} -gt 0 ]; then
    bash "$AGENT_RUNNER_ROOT/build/quiet-build.sh" "$wt" "${sweep_targets[@]}" || exit $?
    bash "$AGENT_RUNNER_ROOT/build/quiet-test.sh" "$wt" "${sweep_targets[@]}" || exit $?
  fi
fi

# 4. Run clang-format 18.x (same discovery logic as finish-slice.sh).
cf_bin=""
for cand in \
  "${CLANG_FORMAT_BIN:-}" \
  "$(printf %s "$AGENT_RUNNER_CLANG_FORMAT_CANDIDATES" | cut -d"|" -f1)" \
  "$(printf %s "$AGENT_RUNNER_CLANG_FORMAT_CANDIDATES" | cut -d"|" -f2)" \
  "$(command -v clang-format-18 2>/dev/null || true)"; do
  [ -n "$cand" ] && [ -x "$cand" ] || continue
  if "$cand" --version 2>/dev/null | grep -q 'version 18\.'; then
    cf_bin="$cand"
    break
  fi
done

gcf_bin="$(command -v git-clang-format 2>/dev/null || true)"
if [ -z "$gcf_bin" ] && [ -f "/c/Program Files/LLVM/bin/git-clang-format" ]; then
  gcf_bin="/c/Program Files/LLVM/bin/git-clang-format"
fi

# Git Bash drops the .exe from command -v, so check for it: the exe must not go through python.
[ -n "$gcf_bin" ] && [ -f "${gcf_bin%.exe}.exe" ] && gcf_bin="${gcf_bin%.exe}.exe"

if [ -n "$cf_bin" ] && [ -n "$gcf_bin" ]; then
  cf_err=""
  case "$gcf_bin" in
    *.exe|*.EXE) cf_err=$("$gcf_bin" --binary "$cf_bin" "$mb" 2>&1 >/dev/null) || echo "WARN FORMAT: ${cf_err}" >&2 ;;
    *) cf_err=$(python "$gcf_bin" --binary "$cf_bin" "$mb" 2>&1 >/dev/null) || echo "WARN FORMAT: ${cf_err}" >&2 ;;
  esac
  if ! git diff --quiet; then
    git add -u
    git commit -qm "Format: clang-format" || exit 1
    echo "FORMAT: committed $(git rev-parse --short HEAD)"
  fi
else
  echo "FORMAT: skipped (clang-format 18 not found)"
fi

# 5. Hard-fail checks.
failed=0
changed_files=$(git diff --name-only "$mb" HEAD)

if [ "$allow_coverage_doc" -eq 0 ]; then
  if printf '%s\n' "$changed_files" | grep -qx 'docs/forge-coverage.md'; then
    echo "FAIL: docs/forge-coverage.md is modified (use --allow-coverage-doc if intentional)" >&2
    failed=1
  fi
fi

if [ "$allow_test_only" -eq 0 ] && [ "$allow_coverage_doc" -eq 0 ] && [ -n "$changed_files" ]; then
  if ! printf '%s\n' "$changed_files" | grep -qvE '^(tests|docs)/'; then
    echo "FAIL TEST-ONLY: no production files changed outside tests/ and docs/ (do not open pin-only PRs; pass --allow-test-only for intentional CI/test-only fixes)" >&2
    failed=1
  fi
fi

while IFS= read -r f; do
  [ -z "$f" ] && continue
  h=$(git show "HEAD:$f" 2>/dev/null | tr -cd '\r' | wc -c | tr -d ' ')
  b=$(git show "$mb:$f" 2>/dev/null | tr -cd '\r' | wc -c | tr -d ' ')
  if [ "${h:-0}" -gt "${b:-0}" ]; then
    echo "FAIL CR: $f increased CR bytes (base=${b:-0} -> head=${h:-0})" >&2
    failed=1
  fi
done <<< "$changed_files"

attrib_cnt=$(git log "$mb..HEAD" --format=%B 2>/dev/null | grep -ciE 'co-authored-by|generated-with|generated with' || true)
if [ "${attrib_cnt:-0}" -gt 0 ]; then
  echo "FAIL ATTRIB: ${attrib_cnt} forbidden attribution line(s) in commit messages ($mb..HEAD)" >&2
  failed=1
fi

if printf '%s\n' "$changed_files" | grep -qE '(\.proto$|^docs/proto-registry\.md$)'; then
  if ! "/c/Program Files/CMake/bin/cmake.exe" -DPROTO_DIR="$wt/libcockatrice_protocol" -P "$wt/tests/protocol/check_proto_numbers.cmake"; then
    echo "FAIL PROTO: check_proto_numbers.cmake failed" >&2
    failed=1
  fi
fi

if [ "$failed" -ne 0 ]; then
  exit 1
fi

# 6. Success.
echo "PRE-PR OK: head=$(git rev-parse --short HEAD) base=$base"
exit 0
