#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Pre-warm idle clean recycle worktrees onto current commander/develop HEAD,
# switch stale MSVC link.exe configures to lld-link.exe, and warm ccache/ninja for shared libs.
# Skips protected, claimed, active (.slice-active/.drainer-active), dirty, or slot-busy worktrees.
# Usage: bash warm-pool.sh [--dry-run] [--limit N] [--heavy]

set -u

REPO=$AGENT_RUNNER_COCKATRICE_REPO
PLANS=$AGENT_RUNNER_PLANS_DIR
TARGETS="card_script_test expr_eval_test valid_selector_test gap_guard_test"
DRY=0
LIMIT=6
SLOT_FLAG="--light"

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY=1; shift ;;
    --heavy) SLOT_FLAG="--heavy"; shift ;;
    --limit) LIMIT="${2:?missing N}"; shift 2 ;;
    -h|--help)
      echo "Usage: bash warm-pool.sh [--dry-run] [--limit N] [--heavy]"
      exit 0
      ;;
    *) echo "warm-pool: unknown option: $1" >&2; exit 2 ;;
  esac
done

cd "$REPO" || exit 1
git fetch -q commander develop || { echo "warm-pool: fetch failed" >&2; exit 1; }
target_sha=$(git rev-parse commander/develop)

pr_list=$(gh pr list -R $AGENT_RUNNER_REPO_MAIN --state all --limit 400 --json headRefName,state \
  -q '.[] | "\(.headRefName) \(.state)"' 2>/dev/null) || {
  echo "warm-pool: gh pr list failed" >&2
  exit 1
}

declare -A pr_state
while read -r br st; do
  st=${st%$'\r'}
  [ -z "${pr_state[$br]:-}" ] && pr_state[$br]="$st"
done <<< "$pr_list"

busy=$(cat "$PLANS"/build-slots/slot*/cwd 2>/dev/null | tr 'A-Z' 'a-z' | sed 's#^c:/#/c/#')
cands=()

while IFS= read -r wt; do
  [ "$wt" = "$REPO" ] && continue
  bname=$(basename "$wt")
  case "$bname" in
    cockatrice-replacements|cockatrice-cov-regen|cockatrice-cov-regen-1212|pr-fix-1|pr-fix-2|pr-fix-web-1|cockatrice-e2e-server) continue ;;
    *pr-fix*|*agy-*|*cov-regen*|*-live*) continue ;;
  esac
  [ -f "$wt/build/build.ninja" ] || continue
  [ -f "$wt/.slice-active" ] || [ -f "$wt/.drainer-active" ] && continue
  grep -qsF "$wt" "$PLANS"/claims/*.json 2>/dev/null && continue

  norm=$(echo "$wt" | tr 'A-Z' 'a-z' | sed 's#^c:/#/c/#')
  echo "$busy" | grep -q "^$norm$" && continue
  [ -z "$(git -C "$wt" status --porcelain --untracked-files=no 2>/dev/null)" ] || continue

  br=$(git -C "$wt" branch --show-current 2>/dev/null)
  st=""
  [ -n "$br" ] && st="${pr_state[$br]:-}"
  if [ -n "$br" ] && [ "$st" != "MERGED" ] && [ "$st" != "CLOSED" ]; then
    git -C "$wt" merge-base --is-ancestor HEAD commander/develop 2>/dev/null || continue
  fi

  head_sha=$(git -C "$wt" rev-parse HEAD 2>/dev/null)
  has_lld=0
  grep -q 'lld-link\.exe' "$wt/build/CMakeCache.txt" 2>/dev/null && has_lld=1
  if [ "$head_sha" = "$target_sha" ] && [ "$has_lld" -eq 1 ]; then
    continue
  fi

  m=$(stat -c %Y "$wt/build/.ninja_log" 2>/dev/null || echo 0)
  cands+=("$m $has_lld $head_sha $wt")
done < <(git worktree list --porcelain | awk '/^worktree/{print $2}')

if [ ${#cands[@]} -eq 0 ]; then
  echo "warm-pool: all eligible clean recycle worktrees already warm on ${target_sha:0:9} + lld-link"
  exit 0
fi

count=0
while IFS=' ' read -r _ has_lld head_sha wt; do
  [ -z "$wt" ] && continue
  count=$((count + 1))
  [ "$count" -gt "$LIMIT" ] && break

  reason=""
  [ "$head_sha" != "$target_sha" ] && reason="sha(${head_sha:0:9}->${target_sha:0:9})"
  [ "$has_lld" -eq 0 ] && reason="${reason:+$reason +}lld-link"

  if [ "$DRY" -eq 1 ]; then
    echo "DRY_RUN would warm $wt [$reason]"
    continue
  fi

  echo "WARM $wt [$reason]..."
  git -C "$wt" checkout -q --detach "$target_sha" || { echo "WARN: checkout failed in $wt"; continue; }
  cfg_flag=""
  [ "$has_lld" -eq 0 ] && cfg_flag="--configure"
  bash "$AGENT_RUNNER_ROOT/build/quiet-build.sh" $SLOT_FLAG $cfg_flag "$wt" $TARGETS || echo "WARN: build failed in $wt"
done < <(printf '%s\n' "${cands[@]}" | sort -rn)
