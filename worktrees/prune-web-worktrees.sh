#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Free disk by removing finished Webatrice worktrees.
# A worktree is removable when its branch's PR is MERGED or CLOSED, the tree is clean (tracked files),
# no web-slot is using it, and nothing in it changed in the last 2 hours.
# Usage: bash prune-web-worktrees.sh [--dry-run] [--keep N]
dry=0; KEEP=3
while [ $# -gt 0 ]; do case $1 in --dry-run) dry=1 ;; --keep) KEEP=$2; shift ;; esac; shift; done
REPO=$AGENT_RUNNER_WEBATRICE_REPO
SLOTS=$AGENT_RUNNER_PLANS_DIR/web-slots
cd "$REPO" || exit 1
LOCK=$AGENT_RUNNER_PLANS_DIR/web-recycle.lock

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

declare -A state
while read -r br st; do [ -z "${state[$br]}" ] && state[$br]=$st; done < <(
  gh pr list -R $AGENT_RUNNER_REPO_WEB --state all --limit 1000 --json headRefName,state \
    -q '.[] | "\(.headRefName) \(.state)"')
busy=$(cat "$SLOTS"/slot*/cwd 2>/dev/null | tr 'A-Z' 'a-z' | sed 's#^c:/#/c/#')
now=$(date +%s)
cands=()
for wt in $(git worktree list --porcelain | awk '/^worktree/{print $2}'); do
  [ "$wt" = "$REPO" ] && continue
  case "$wt" in *e2e*|*-live*) continue ;; esac
  case "$wt" in *pr-watch*|*pr-review*|*prw-*) [ -f "$wt/.prwatch-released" ] || continue ;; esac
  br=$(git -C "$wt" branch --show-current 2>/dev/null)
  [ -z "$br" ] && [ ! -f "$wt/.prwatch-released" ] && continue
  if [ ! -f "$wt/.prwatch-released" ]; then
    case "${state[$br]}" in MERGED|CLOSED) ;; *) continue ;; esac
  fi
  norm=$(echo "$wt" | tr 'A-Z' 'a-z' | sed 's#^c:/#/c/#')
  echo "$busy" | grep -q "^$norm" && continue
  [ -z "$(git -C "$wt" status --porcelain --untracked-files=no)" ] || continue
  t=$(stat -c %Y "$wt/.git" "$wt" 2>/dev/null | sort -n | tail -1)
  [ $((now - t)) -lt 7200 ] && continue
  cands+=("$t $wt")
done
kept=0; removed=0
while read -r t wt; do
  [ -z "$wt" ] && continue
  if [ $kept -lt "$KEEP" ]; then kept=$((kept + 1)); continue; fi
  if [ $dry = 1 ]; then echo "would remove $wt"; else
    git worktree remove --force "$wt" 2>/dev/null || { rm -rf "$wt"; git worktree prune; }
    echo "removed $wt"
  fi
  removed=$((removed + 1))
done < <(printf '%s\n' "${cands[@]}" | sort -rn)
echo "kept $kept, removed $removed"
