#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Zero-LLM live pipeline status updater for GitHub Mobile (#556) and optional push webhook.
# Usage: bash <repo>/pr-flow/post-status.sh [--comment "<1-line summary>"] [--usage "<5h% / wk%>"]

set -u

ISSUE_NUM="${STATUS_ISSUE_NUM:-556}"
REPO="$AGENT_RUNNER_REPO_MAIN"
PLANS="$AGENT_RUNNER_PLANS_DIR"

comment_note=""
usage_str=""

while [ $# -gt 0 ]; do
  case "$1" in
    --comment)
      [ $# -ge 2 ] || { echo "post-status: --comment requires an argument" >&2; exit 2; }
      comment_note="$2"; shift 2 ;;
    --usage)
      [ $# -ge 2 ] || { echo "post-status: --usage requires an argument" >&2; exit 2; }
      usage_str="$2"; shift 2 ;;
    -h|--help)
      echo "Usage: bash $0 [--comment \"<1-line summary>\"] [--usage \"<5h% / wk%>\"]"
      exit 0 ;;
    *)
      echo "post-status: unknown option: $1" >&2; exit 2 ;;
  esac
done

tmp_dir=$(mktemp -d)
cleanup() { rm -rf "$tmp_dir" 2>/dev/null || true; }
trap cleanup EXIT INT TERM

body_file="$tmp_dir/body.md"
preflight_out=$(bash "$AGENT_RUNNER_ROOT/pr-flow/pr-preflight.sh" --no-fetch 2>/dev/null || echo "pr-preflight failed")
log_out=$(bash "$PLANS/plan.sh" log 8 2>/dev/null || echo "(no log)")

lock_state="FREE"
if [ -d "$PLANS/orchestrator.lock" ]; then
  owner=$(cat "$PLANS/orchestrator.lock/owner" 2>/dev/null | head -n 1 | tr -d '\r')
  lock_state="HELD (${owner:-active})"
fi

claims_list=$(ls -1 "$PLANS/claims"/*.json 2>/dev/null | xargs -r -n1 basename | tr '\n' ' ' || true)
[ -z "${claims_list// /}" ] && claims_list="none"

state_tail=$(python - "$PLANS/orchestrator-state.md" <<'PYEOF'
import pathlib, sys
lines = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines()
idx = 0
for i, l in enumerate(lines):
    if l.startswith("## Batch "):
        idx = i
print("\n".join(lines[idx:idx+18]))
PYEOF
)

cov_line=$(git -C $AGENT_RUNNER_COCKATRICE_REPO show commander/develop:docs/forge-coverage.md 2>/dev/null | grep -m1 'Fully automated' || echo "(see docs/forge-coverage.md)")
now_str=$(date '+%Y-%m-%d %H:%M %Z')

{
  echo "# Live Pipeline Status Dashboard"
  echo ""
  echo "- **Updated:** ${now_str}"
  [ -n "$usage_str" ] && echo "- **Claude Usage:** ${usage_str}"
  echo "- **Orchestrator Lock:** ${lock_state}"
  echo "- **Active Claims:** ${claims_list}"
  echo "- **Coverage Baseline:** ${cov_line#- }"
  echo ""
  echo "## PR Preflight (\`$AGENT_RUNNER_REPO_MAIN\`)"
  echo '```text'
  printf '%s\n' "$preflight_out"
  echo '```'
  echo ""
  echo "## Latest Orchestrator Batch"
  echo '```markdown'
  printf '%s\n' "$state_tail"
  echo '```'
  echo ""
  echo "## Recent Wiki Log"
  printf '%s\n' "$log_out"
} > "$body_file"

gh issue edit "$ISSUE_NUM" -R "$REPO" --body-file "$body_file" >/dev/null || {
  echo "post-status: gh issue edit #$ISSUE_NUM failed" >&2
  exit 1
}

if [ -n "$comment_note" ]; then
  msg="[${now_str}] ${comment_note}"
  [ -n "$usage_str" ] && msg="${msg} | Usage: ${usage_str}"
  gh issue comment "$ISSUE_NUM" -R "$REPO" --body "$msg" >/dev/null || true
fi

if [ -n "${NTFY_TOPIC:-}" ]; then
  curl -fsS -H "Title: Cockatrice Batch (${now_str})" -d "${comment_note:-Dashboard updated} (${usage_str:-no usage})" "https://ntfy.sh/${NTFY_TOPIC}" >/dev/null 2>&1 || true
fi
if [ -n "${STATUS_WEBHOOK_URL:-}" ]; then
  curl -fsS -X POST -H "Content-Type: application/json" -d "{\"content\":\"[${now_str}] ${comment_note:-Dashboard updated} (${usage_str:-})\"}" "$STATUS_WEBHOOK_URL" >/dev/null 2>&1 || true
fi

echo "OK: updated $REPO#$ISSUE_NUM"
