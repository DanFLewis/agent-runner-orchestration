#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Collapse the orchestrator post-PR checklist into one shell call:
# CR-byte check, attribution check, clang-format 18, .slice-active removal,
# gh pr view state/Still-Manual check, and optional plan-log.sh entry.

set -u

usage() {
  cat <<'EOF'
Usage: bash <repo>/pr-flow/finish-slice.sh [--no-format] [--push-format] [--log "<note>"] [--close-gap "<substr>"] <worktree> <pr-num>

Options:
  --no-format         Skip git clang-format check.
  --push-format       Apply clang-format changes to tracked files, commit, and push.
  --log <note>        Append one line via plan-log.sh after checking the PR.
  --close-gap <text>  Close matching open Still-Manual.md row via manual-gap.sh --done (repeatable).
  -h, --help          Show this help message and exit.
EOF
}

no_format=0
push_format=0
log_note=""
close_gaps=()

while [ $# -gt 0 ]; do
  case "$1" in
    --no-format) no_format=1; shift ;;
    --push-format) push_format=1; shift ;;
    --log)
      [ $# -ge 2 ] || { echo "finish-slice: --log requires an argument" >&2; exit 2; }
      log_note="$2"; shift 2 ;;
    --close-gap)
      [ $# -ge 2 ] || { echo "finish-slice: --close-gap requires an argument" >&2; exit 2; }
      close_gaps+=("$2"); shift 2 ;;
    -h|--help) usage; exit 0 ;;
    --) shift; break ;;
    -*) echo "finish-slice: unknown option: $1" >&2; usage >&2; exit 2 ;;
    *) break ;;
  esac
done

if [ $# -lt 2 ]; then
  usage >&2
  exit 2
fi

wt_arg="$1"
pr_num="$2"

wt=$(cd "$wt_arg" 2>/dev/null && pwd)
if [ -z "$wt" ]; then
  echo "finish-slice: invalid worktree '$wt_arg'" >&2
  exit 2
fi

cd "$wt" || exit 2

mb=$(git merge-base HEAD commander/develop 2>/dev/null || git merge-base HEAD origin/develop 2>/dev/null || true)
if [ -z "$mb" ]; then
  echo "finish-slice: cannot find merge-base with develop" >&2
  exit 2
fi

# 1. CR-byte check (inlined crblob.sh)
cr_warns=()
while IFS= read -r f; do
  [ -z "$f" ] && continue
  h=$(git show "HEAD:$f" 2>/dev/null | tr -cd '\r' | wc -c | tr -d ' ')
  if [ "${h:-0}" -gt 0 ]; then
    b=$(git show "$mb:$f" 2>/dev/null | tr -cd '\r' | wc -c | tr -d ' ')
    cr_warns+=("WARN CR: $f base=${b:-0} head=$h")
  fi
done < <(git diff --name-only "$mb" HEAD)

if [ ${#cr_warns[@]} -eq 0 ]; then
  echo "CR: clean"
else
  printf '%s\n' "${cr_warns[@]}" | head -n 3
  [ ${#cr_warns[@]} -gt 3 ] && echo "WARN CR: ...and $(( ${#cr_warns[@]} - 3 )) more file(s)"
fi

# 2. Attribution check
attrib_cnt=$(git log "$mb..HEAD" --format=%B 2>/dev/null | grep -ciE 'co-authored-by|generated-with|generated with' || true)
if [ "${attrib_cnt:-0}" -eq 0 ]; then
  echo "ATTRIB: clean"
else
  echo "WARN ATTRIB: ${attrib_cnt} matching line(s) in commit messages"
fi

# 3. Format check (clang-format 18.x only, matching CI)
if [ "$no_format" -eq 1 ]; then
  echo "FORMAT: skipped (--no-format)"
else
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

  if [ -n "$cf_bin" ] && [ -n "$gcf_bin" ]; then
    run_gcf() {
      case "$gcf_bin" in
        *.exe|*.EXE) "$gcf_bin" "$@" ;;
        *) python "$gcf_bin" "$@" ;;
      esac
    }
    if [ "$push_format" -eq 1 ]; then
      cf_err=$(run_gcf --binary "$cf_bin" "$mb" 2>&1 >/dev/null) || echo "WARN FORMAT: ${cf_err}" >&2
      if ! git diff --quiet; then
        git add -u
        if git commit -qm "Format: clang-format" && git push -q commander HEAD; then
          echo "FORMAT: pushed $(git rev-parse --short HEAD)"
        else
          echo "WARN FORMAT: commit/push failed"
        fi
      else
        echo "FORMAT: clean"
      fi
    else
      cf_err_file=$(mktemp)
      cf_diff=$(run_gcf --diff --binary "$cf_bin" "$mb" 2>"$cf_err_file")
      cf_rc=$?
      cf_err=$(cat "$cf_err_file" 2>/dev/null || true)
      rm -f "$cf_err_file" 2>/dev/null || true
      if [ "$cf_rc" -ne 0 ] && [ "$cf_rc" -ne 1 ]; then
        echo "WARN FORMAT: check failed (${cf_err:-exit $cf_rc})"
      elif printf '%s\n' "$cf_diff" | grep -q '^diff --git'; then
        diff_cnt=$(printf '%s\n' "$cf_diff" | grep -cE '^[+-]' || true)
        echo "WARN FORMAT: unformatted diff lines (${diff_cnt:-0})"
      else
        echo "FORMAT: clean"
      fi
    fi
  else
    echo "FORMAT: skipped (clang-format 18 not found; install 'pip install clang-format==18.1.3' or set CLANG_FORMAT_BIN)"
  fi
fi

# 4. Release slice worktree lock & claim
PLANS=$AGENT_RUNNER_PLANS_DIR
rm -f "$wt/.slice-active"
cur_br=$(git -C "$wt" branch --show-current 2>/dev/null || true)
if [ -n "$cur_br" ]; then
  rm -f "$PLANS/claims/${cur_br}.json"
fi

# 5. PR state & Still-Manual check
pr_state=""
pr_json=$(gh pr view "$pr_num" -R $AGENT_RUNNER_REPO_MAIN --json title,state,mergeable,mergeStateStatus,headRefOid,body 2>/dev/null || true)
if [ -n "$pr_json" ]; then
  pr_state=$(PR_JSON="$pr_json" python - <<'PYEOF' 2>/dev/null | tr -d '\r' || true
import json, os
raw = os.environ.get("PR_JSON", "").lstrip("\ufeff")
try:
    print((json.loads(raw).get("state") or "").strip())
except Exception:
    pass
PYEOF
)
  PR_JSON="$pr_json" python - "$pr_num" <<'PYEOF'
import json, os, re, sys
pr = sys.argv[1]
raw = os.environ.get("PR_JSON", "").lstrip("\ufeff")
d = json.loads(raw)
head = (d.get("headRefOid") or "")[:9]
print(f"PR #{pr}: state={d.get('state')} mergeable={d.get('mergeable')} mergeState={d.get('mergeStateStatus')} head={head}")
body = d.get("body") or ""
if re.search(r"still\s+manual", body, re.I):
    print("STILL-MANUAL: present")
else:
    print('WARN STILL-MANUAL: missing "Still manual" section in PR body')

sm_path = os.path.join(os.environ["AGENT_RUNNER_WIKI_DIR"], "Still-Manual.md")
title = d.get("title") or ""
if os.path.isfile(sm_path) and title:
    stop = {
        "server", "rules", "tests", "support", "forms", "cards", "effect", "effects",
        "still", "manual", "update", "stale", "expectations", "automate", "automated",
        "more", "other", "player", "players", "card", "trigger", "triggers", "static",
        "statics", "change", "changes", "using", "allow", "fixes", "their", "instead",
        "moves", "grant", "grants", "another", "between", "through", "after", "before",
    }
    raw_tokens = re.findall(r"[A-Za-z0-9_$]{3,}", title)
    weighted = {}
    for tok in raw_tokens:
        low = tok.lower().rstrip("$")
        if len(low) < 4 and "$" not in tok and not tok.isupper():
            continue
        if low in stop:
            continue
        is_strong = ("$" in tok) or any(c.isupper() for c in tok[1:]) or tok.isupper()
        w = 2 if is_strong else 1
        if len(low) >= 5 or is_strong:
            weighted[low] = max(weighted.get(low, 0), w)
    if weighted:
        cands = []
        with open(sm_path, encoding="utf-8") as f:
            for idx, line in enumerate(f, 1):
                if not line.startswith("| open |"):
                    continue
                parts = [p.strip() for p in re.split(r"(?<!\\)\|", line)[1:-1]]
                if len(parts) < 6:
                    continue
                area = parts[1].replace("\\|", "|")
                what = parts[2].replace("\\|", "|")
                src = parts[4].replace("\\|", "|")
                hay = f"{area} {what}".lower()
                score = sum(wt for k, wt in weighted.items() if k in hay)
                if f"#{pr}" in src:
                    score += 2
                if score >= 2:
                    cands.append((score, idx, area, what))
        cands.sort(key=lambda x: (-x[0], x[1]))
        for _, idx, area, what in cands[:3]:
            print(f"STILL-MANUAL CANDIDATE (close via --close-gap or manual-gap.sh --done if resolved): L{idx} [{area}] {what}")
PYEOF
else
  echo "WARN PR #${pr_num}: gh pr view failed"
fi

# 5a. Release worktree if PR is MERGED/CLOSED, and auto-prune if C: is low
cd "$PLANS" || true
case "$pr_state" in
  MERGED|CLOSED)
    if ! bash $AGENT_RUNNER_ROOT/worktrees/release-worktree.sh "$wt"; then
      echo "WARN RELEASE: release-worktree.sh failed for $wt" >&2
    fi
    ;;
esac
if [ -f "$PLANS/auto-prune.on" ]; then
  dfree=$(df -BG --output=avail /c 2>/dev/null | tail -1 | tr -dc 0-9)
  if [ -n "$dfree" ] && [ "$dfree" -lt 80 ]; then
    if ! bash $AGENT_RUNNER_ROOT/worktrees/prune-worktrees.sh; then
      echo "WARN PRUNE: prune-worktrees.sh failed" >&2
    fi
  fi
fi

# 5b. Optional Still-Manual closures
if [ ${#close_gaps[@]} -gt 0 ]; then
  for gap in "${close_gaps[@]}"; do
    if ! bash "$PLANS/manual-gap.sh" --done "$gap" "#${pr_num}"; then
      echo "WARN CLOSE-GAP: failed for '$gap'" >&2
    fi
  done
fi

# 6. Optional plan-log
if [ -n "$log_note" ]; then
  bash $AGENT_RUNNER_PLANS_DIR/plan-log.sh "$log_note"
fi
