#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Delete build folders of Cockatrice worktrees whose PR is merged or closed.
# Keeps the $KEEP most recently built merged worktrees as a recycle pool (see recycle-worktree.sh).
# Only build*/ folders are removed; worktrees, branches and sources stay.
# Usage: bash clean-builds.sh [--dry-run]
KEEP=${KEEP:-6}
REPO=$AGENT_RUNNER_COCKATRICE_REPO
DRY=$1
cd "$REPO" || exit 1
tmp=$(mktemp)
git worktree list --porcelain | awk '/^worktree/{print $2}' | while read -r wt; do
  [ "$wt" = "$REPO" ] && continue
  ls -d "$wt"/build*/ >/dev/null 2>&1 || continue
  # Never remove cockatrice-replacements (build/vcpkg_installed is shared by every build/test wrapper),
  # protected worktrees, active slice/drainer worktrees, or claimed worktrees.
  bname=$(basename "$wt")
  case "$bname" in
    cockatrice-replacements|cockatrice-cov-regen|cockatrice-cov-regen-1212|pr-fix-1|pr-fix-2) continue ;;
  esac
  [ -e "$wt/.slice-active" ] || [ -e "$wt/.drainer-active" ] && continue
  grep -qsF "$wt" $AGENT_RUNNER_PLANS_DIR/claims/*.json 2>/dev/null && continue
  br=$(git -C "$wt" branch --show-current 2>/dev/null); [ -z "$br" ] && continue
  st=$(gh pr list -R $AGENT_RUNNER_REPO_MAIN --head "$br" --state all --json state -q '.[0].state' 2>/dev/null)
  case "$st" in MERGED|CLOSED) ;; *) continue ;; esac
  # Skip a worktree that holds a build slot right now.
  grep -qsF "${wt#C:}" $AGENT_RUNNER_PLANS_DIR/build-slots/slot*/cwd && continue
  m=$(stat -c %Y "$wt"/build*/build.ninja 2>/dev/null | sort -n | tail -1)
  echo "${m:-0} $wt" >> "$tmp"
done
sort -rn "$tmp" | tail -n +$((KEEP+1)) | while read -r _ wt; do
  if [ "$DRY" = "--dry-run" ]; then echo "would clean $wt"; else rm -rf "$wt"/build*/ && echo "cleaned $wt"; fi
done
echo "pool kept:"; sort -rn "$tmp" | head -n "$KEEP" | cut -d' ' -f2-
rm -f "$tmp"
