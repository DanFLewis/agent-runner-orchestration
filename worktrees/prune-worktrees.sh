#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Free disk by removing finished Cockatrice worktrees.
# A worktree is removable when its branch's PR is MERGED or CLOSED (or non-OPEN with zero unmerged commits),
# the tree is clean (tracked files), no build slot or active lock is using it, and nothing in it changed in the last 2 hours.
# The newest KEEP finished worktrees that still have a build are kept as the recycle-worktree.sh pool.
# Also removes stale build/ directories (>48h unmodified) on unlocked non-OPEN worktrees outside the recycle pool.
# Usage: bash prune-worktrees.sh [--dry-run] [--keep N]
dry=0; KEEP=5   # about the number of slices started at once
while [ $# -gt 0 ]; do case $1 in --dry-run) dry=1 ;; --keep) KEEP=$2; shift ;; esac; shift; done
REPO=$AGENT_RUNNER_COCKATRICE_REPO
SLOTS=$AGENT_RUNNER_PLANS_DIR/build-slots
cd "$REPO" || exit 1
git fetch -q commander develop
LOCK=$AGENT_RUNNER_PLANS_DIR/recycle.lock

acquire_lock() {
  while ! mkdir "$LOCK" 2>/dev/null; do
    if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +2 2>/dev/null)" ]; then
      rm -rf "$LOCK" 2>/dev/null
    fi
    sleep 2
  done
  echo $$ > "$LOCK/pid" 2>/dev/null || true
}

release_lock() {
  if [ -d "$LOCK" ] && [ "$(cat "$LOCK/pid" 2>/dev/null)" = "$$" ]; then
    rm -rf "$LOCK" 2>/dev/null
  fi
}

# Callers that already hold recycle.lock (recycle-worktree.sh) set PRUNE_LOCK_HELD=1.
if [ -z "$PRUNE_LOCK_HELD" ]; then
  acquire_lock
  trap release_lock EXIT INT TERM
fi

# One gh call for every PR head state (newest PR per branch wins).
pr_list=$(gh pr list -R $AGENT_RUNNER_REPO_MAIN --state all --limit 1000 --json headRefName,state \
  -q '.[] | "\(.headRefName) \(.state)"') || { echo "prune-worktrees: gh pr list failed" >&2; exit 1; }
declare -A state
while read -r br st; do
  st=${st%$'\r'}
  [ -z "${state[$br]}" ] && state[$br]=$st
done <<< "$pr_list"
busy=$(cat "$SLOTS"/slot*/cwd 2>/dev/null | tr 'A-Z' 'a-z' | sed 's#^c:/#/c/#')
now=$(date +%s)

is_skip_wt() {
  local wt="$1"
  [ "$wt" = "$REPO" ] && return 0
  # Never: the shared vcpkg tree every build points at, or PR-WATCH's own worktrees
  # (it releases those itself with a .prwatch-released marker).
  case "$wt" in *cockatrice-replacements*|*e2e-server*|*-live*|*pr-fix*|*agy-*|*cov-regen*) return 0 ;; esac
  case "$wt" in *pr-watch*|*pr-review*|*prw-*) [ -f "$wt/.prwatch-released" ] || return 0 ;; esac
  if [ -f "$wt/.slice-active" ] || [ -f "$wt/.drainer-active" ]; then return 0; fi
  local norm
  norm=$(echo "$wt" | tr 'A-Z' 'a-z' | sed 's#^c:/#/c/#')
  echo "$busy" | grep -q "^$norm" && return 0
  return 1
}

cands=()
while IFS= read -r wt; do
  [ -z "$wt" ] && continue
  is_skip_wt "$wt" && continue
  br=$(git -C "$wt" branch --show-current 2>/dev/null)
  pr_state=""
  [ -n "$br" ] && pr_state="${state[$br]}"
  # Finished = PR-WATCH released it, PR merged/closed, or PR is not OPEN and HEAD has no unmerged commits.
  if [ ! -f "$wt/.prwatch-released" ]; then
    case "$pr_state" in
      MERGED|CLOSED) ;;
      OPEN) continue ;;
      *) git -C "$wt" merge-base --is-ancestor HEAD commander/develop 2>/dev/null || continue ;;
    esac
  fi
  [ -z "$(git -C "$wt" status --porcelain --untracked-files=no)" ] || continue
  # Activity = newest of the index, build.ninja log and the worktree folder.
  t=$(stat -c %Y "$wt/.git" "$wt/build/.ninja_log" "$wt" 2>/dev/null | sort -n | tail -1)
  [ -n "$t" ] && [ $((now - t)) -lt 7200 ] && continue
  # Prefer keeping level-0 builds in the recycle pool and evicting old full-debug builds first.
  grep -q '^COCKATRICE_DEBUG_INFO_LEVEL:STRING=0$' "$wt/build/CMakeCache.txt" 2>/dev/null && t=$((t + 10000000000))
  cands+=("$t $wt")
done < <(git worktree list --porcelain | awk '/^worktree/{print $2}')

kept=0; removed=0
declare -A handled_wt
while read -r t wt; do
  [ -z "$wt" ] && continue
  if [ -f "$wt/build/build.ninja" ] && [ $kept -lt "$KEEP" ]; then
    kept=$((kept + 1))
    handled_wt["$wt"]=1
    continue
  fi
  handled_wt["$wt"]=1
  if [ $dry = 1 ]; then echo "would remove $wt"; else
    git worktree remove --force "$wt" 2>/dev/null || { rm -rf "$wt"; git worktree prune; }
    echo "removed $wt"
  fi
  removed=$((removed + 1))
done < <(printf '%s\n' "${cands[@]}" | sort -rn)

# Lossless stale-build cleanup: remove build/ (>48h unmodified) on unlocked non-OPEN worktrees not in recycle pool.
builds_removed=0
while IFS= read -r wt; do
  [ -z "$wt" ] && continue
  [ -n "${handled_wt[$wt]}" ] && continue
  is_skip_wt "$wt" && continue
  [ -d "$wt/build" ] || continue
  br=$(git -C "$wt" branch --show-current 2>/dev/null)
  pr_state=""
  [ -n "$br" ] && pr_state="${state[$br]}"
  [ "$pr_state" = "OPEN" ] && continue
  bt=$(stat -c %Y "$wt/build/.ninja_log" "$wt/build" 2>/dev/null | sort -n | tail -1)
  [ -n "$bt" ] && [ $((now - bt)) -gt 172800 ] || continue
  if [ $dry = 1 ]; then
    echo "would remove build $wt/build"
  else
    rm -rf "$wt/build" && echo "removed build $wt/build"
  fi
  builds_removed=$((builds_removed + 1))
done < <(git worktree list --porcelain | awk '/^worktree/{print $2}')

echo "kept $kept for recycling, removed $removed, removed $builds_removed stale builds"
