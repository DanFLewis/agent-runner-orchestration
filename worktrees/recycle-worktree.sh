#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Reuse a finished worktree for a new slice so the build is incremental instead of full.
# Finished = its PR is merged/closed, or PR-WATCH released it (.prwatch-released). The tree must be clean
# and have build/build.ninja. Picks the one built most recently (smallest rebuild against current
# develop). Then prunes surplus finished worktrees when C: is short.
# Usage: bash recycle-worktree.sh <new-branch>
# Prints the worktree path to use. The path keeps its old name: CMake caches absolute paths,
# so the folder must not be moved or renamed. Falls back to a fresh worktree if none qualifies.
new=$1; [ -z "$new" ] && { echo "usage: recycle-worktree.sh <new-branch>" >&2; exit 2; }
REPO=$AGENT_RUNNER_COCKATRICE_REPO
PLANS=$AGENT_RUNNER_PLANS_DIR
cd "$REPO" || exit 1
git fetch -q commander develop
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

# Auto-prune runs only once the owner has created auto-prune.on (his OK, 2026-12-06).
prune_if_low() {
  local free; free=$(df -BG --output=avail /c 2>/dev/null | tail -1 | tr -dc 0-9)
  [ -f "$PLANS/auto-prune.on" ] && [ -n "$free" ] && [ "$free" -lt 80 ] && PRUNE_LOCK_HELD=1 bash "$AGENT_RUNNER_ROOT/worktrees/prune-worktrees.sh" >&2
}

gh_ok=1
pr_list=$(gh pr list -R $AGENT_RUNNER_REPO_MAIN --state all --limit 1000 --json headRefName,state \
  -q '.[] | "\(.headRefName) \(.state)"') || gh_ok=0
declare -A state
if [ "$gh_ok" -eq 1 ]; then
  while read -r br st; do
    st=${st%$'\r'}
    [ -z "${state[$br]}" ] && state[$br]=$st
  done <<< "$pr_list"
fi
busy=$(cat "$PLANS"/build-slots/slot*/cwd 2>/dev/null | tr 'A-Z' 'a-z' | sed 's#^c:/#/c/#')
cands=()
for wt in $(git worktree list --porcelain | awk '/^worktree/{print $2}'); do
  [ "$wt" = "$REPO" ] && continue
  # Protected worktrees: never recycle.
  case "$wt" in */local-coder-ft/wt-cockatrice) continue ;; esac
  case "$wt" in *cockatrice-replacements*|*e2e-server*|*-live*|*pr-fix*|*agy-*|*cov-regen*) continue ;; esac
  [ -f "$wt/build/build.ninja" ] || continue
  br=$(git -C "$wt" branch --show-current 2>/dev/null)
  pr_state=""
  [ -n "$br" ] && pr_state="${state[$br]}"
  if [ ! -f "$wt/.prwatch-released" ]; then
    case "$wt" in *pr-watch*|*pr-review*|*prw-*|*pr-fix*|*agy-*|*cov-regen*) continue ;; esac
    [ "$gh_ok" -eq 1 ] || continue
    case "$pr_state" in
      MERGED|CLOSED) ;;
      OPEN) continue ;;
      *) git -C "$wt" merge-base --is-ancestor HEAD commander/develop 2>/dev/null || continue ;;
    esac
  fi
  norm=$(echo "$wt" | tr 'A-Z' 'a-z' | sed 's#^c:/#/c/#')
  echo "$busy" | grep -q "^$norm" && continue
  [ -z "$(git -C "$wt" status --porcelain --untracked-files=no)" ] || continue
  # Skip worktrees with recent activity: a clean tree can still belong to a live session that just
  # committed or is building (DELAYED-TRIGGER lost its tree to CI4, PR-WATCH 2026-12-07).
  # A session can also hold one explicitly with a .slice-active or .drainer-active file.
  if [ -f "$wt/.slice-active" ] || [ -f "$wt/.drainer-active" ]; then continue; fi
  gd=$(git -C "$wt" rev-parse --absolute-git-dir 2>/dev/null)
  if [ -n "$(find "$gd/index" "$gd/HEAD" "$gd/logs/HEAD" "$wt/build/.ninja_log" -maxdepth 0 -mmin -45 2>/dev/null)" ]; then
    continue
  fi
  t=$(stat -c %Y "$wt/build/.ninja_log" 2>/dev/null || echo 0)
  # Builds already at debug level 0 sort first: reusing one is incremental (FLOW-REVIEW 2026-12-07).
  grep -q '^COCKATRICE_DEBUG_INFO_LEVEL:STRING=0$' "$wt/build/CMakeCache.txt" 2>/dev/null && t=$((t + 10000000000))
  # A no-PCH build is worth a day of freshness: PCH builds are reconfigured to no-PCH by quiet-build.sh
  # on first use, which costs a full (mostly ccache-hit) rebuild.
  grep -q '^CMAKE_DISABLE_PRECOMPILE_HEADERS:[A-Z]*=ON$' "$wt/build/CMakeCache.txt" 2>/dev/null && t=$((t + 86400))
  cands+=("$t $wt")
done
claim_worktree() {
  local target_wt="$1"
  mkdir -p "$PLANS/claims"
  touch "$target_wt/.slice-active"
  local started_at
  started_at=$(date -u +"%Y-%m-%dT%H:%M:%SZ")
  python - "$PLANS/claims/$new.json" "$new" "$target_wt" "$started_at" <<'PYEOF'
import json, sys
path, slug, wt, started_at = sys.argv[1:5]
with open(path, "w", encoding="utf-8", newline="\n") as f:
    json.dump({"slug": slug, "worktree": wt, "started_at": started_at, "files": []}, f)
    f.write("\n")
PYEOF
}

branch_checked_out_wt=$(git worktree list --porcelain | awk -v target="branch refs/heads/$new" '
  /^worktree / { w = substr($0, 10) }
  $0 == target { print w; exit }
')

while read -r t wt; do
  [ -z "$wt" ] && continue
  if [ -n "$branch_checked_out_wt" ] && [ "$branch_checked_out_wt" != "$wt" ]; then
    continue
  fi
  git -C "$wt" switch -q -C "$new" commander/develop || continue
  git -C "$wt" clean -fd -q --exclude=/build/ --exclude=/.prwatch-released
  rm -f "$wt/.prwatch-released"
  prune_if_low
  claim_worktree "$wt"
  echo "$wt"; exit 0
done < <(printf '%s\n' "${cands[@]}" | sort -rn)
prune_if_low
wt_slug="$new"
if [ "${#wt_slug}" -gt 22 ]; then
  wt_hash=$(printf '%s' "$new" | sha1sum | cut -c1-6)
  wt_slug="${new:0:15}-${wt_hash}"
fi
wt="$AGENT_RUNNER_WORKTREE_ROOT/cockatrice-$wt_slug"
if [ -d "$wt" ]; then
  wt_registered=$(git worktree list --porcelain | grep -Fxc "worktree $wt" || true)
  wt_norm=$(echo "$wt" | tr 'A-Z' 'a-z' | sed 's#^c:/#/c/#')
  wt_busy=0
  echo "$busy" | grep -q "^$wt_norm" && wt_busy=1
  if [ "$wt_registered" -gt 0 ] && [ ! -f "$wt/.slice-active" ] && [ ! -f "$wt/.drainer-active" ] && [ "$wt_busy" -eq 0 ] && ( [ -z "$branch_checked_out_wt" ] || [ "$branch_checked_out_wt" = "$wt" ] ); then
    git -C "$wt" reset --hard -q && git -C "$wt" switch -q -C "$new" commander/develop && git -C "$wt" clean -fd -q --exclude=/build/ --exclude=/.prwatch-released && rm -f "$wt/.prwatch-released" && {
      prune_if_low
      claim_worktree "$wt"
      echo "$wt"; exit 0
    }
  fi
  wt="$AGENT_RUNNER_WORKTREE_ROOT/cockatrice-${wt_slug}-r$$"
fi
git worktree add -q -B "$new" "$wt" commander/develop || exit $?
claim_worktree "$wt"
echo "$wt"
