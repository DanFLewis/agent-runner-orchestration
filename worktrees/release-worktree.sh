#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Return a worktree once its work is done. PR-WATCH calls this at release
# (after review and rebase, just before merge) instead of touching .prwatch-released itself.
# The worktree goes back to the recycle pool if the pool has fewer than KEEP idle builds;
# otherwise it is deleted on the spot. prune-worktrees.sh stays only as a backstop for
# worktrees nobody released (abandoned slices).
# Usage: bash release-worktree.sh [--dry-run] <worktree-path>
dry=0; [ "$1" = --dry-run ] && { dry=1; shift; }
wt=$1; [ -d "$wt" ] || { echo "usage: release-worktree.sh [--dry-run] <worktree-path>" >&2; exit 2; }
KEEP=${KEEP:-5}
REPO=$AGENT_RUNNER_COCKATRICE_REPO
PLANS=$AGENT_RUNNER_PLANS_DIR
case "$wt" in *cockatrice-replacements*|*e2e-server*|*-live*|*pr-fix*|*agy-*|*cov-regen*) echo "refusing protected path $wt" >&2; exit 1 ;; esac
cd "$REPO" || exit 1
LOCK=$PLANS/recycle.lock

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

acquire_lock
trap release_lock EXIT INT TERM

norm() { echo "$1" | tr 'A-Z' 'a-z' | sed 's#^c:/#/c/#; s#/$##'; }
me=$(norm "$wt")
busy=$(cat "$PLANS"/build-slots/slot*/cwd 2>/dev/null | tr 'A-Z' 'a-z' | sed 's#^c:/#/c/#')
# Idle pool = other released worktrees that still have a build and no build running in them.
idle=0
for w in $(git worktree list --porcelain | awk '/^worktree/{print $2}'); do
  [ "$(norm "$w")" = "$me" ] && continue
  [ -f "$w/.prwatch-released" ] && [ -f "$w/build/build.ninja" ] || continue
  echo "$busy" | grep -q "^$(norm "$w")" && continue
  idle=$((idle + 1))
done
if [ -f "$wt/build/build.ninja" ] && [ "$idle" -lt "$KEEP" ]; then
  [ $dry = 1 ] || touch "$wt/.prwatch-released"
  echo "kept $wt for recycling (pool $((idle + 1))/$KEEP)"
else
  if [ $dry = 1 ]; then echo "would delete $wt (pool full: $idle/$KEEP)"; exit 0; fi
  git worktree remove --force "$wt" 2>/dev/null || { rm -rf "$wt"; git worktree prune; }
  echo "deleted $wt (pool full: $idle/$KEEP)"
fi
