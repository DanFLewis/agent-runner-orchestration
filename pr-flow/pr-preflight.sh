#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Zero-token PR preflight: inspects default-branch CI and all open PRs,
# classifying them into P0_GATE, FAST_TRACK_GREEN, CI_PENDING, NEEDS_LOCAL, DEFERRED, SKIP.

set -u

usage() {
  cat <<'EOF'
Usage: bash <repo>/pr-flow/pr-preflight.sh [--repo <owner/repo>] [--no-fetch]

Options:
  --repo <owner/repo>  GitHub repo (default: repo_main from config)
  --no-fetch           Skip read-only git fetch on the local clone
  -h, --help           Show this help message and exit
EOF
}

repo="$AGENT_RUNNER_REPO_MAIN"
no_fetch=0

while [ $# -gt 0 ]; do
  case "$1" in
    --repo)
      [ $# -ge 2 ] || { echo "pr-preflight: --repo requires an argument" >&2; exit 2; }
      repo="$2"; shift 2 ;;
    --no-fetch)
      no_fetch=1; shift ;;
    -h|--help)
      usage; exit 0 ;;
    *)
      echo "pr-preflight: unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

case "$repo" in
  $AGENT_RUNNER_REPO_MAIN|$AGENT_RUNNER_REPO_MAIN_LEGACY_FORK)
    base="develop"
    remote="commander"
    local_repo="$AGENT_RUNNER_COCKATRICE_REPO"
    workflow="Server Tests"
    kind="server"
    ;;
  $AGENT_RUNNER_REPO_WEB|$AGENT_RUNNER_REPO_WEB_LEGACY)
    base="main"
    remote="origin"
    local_repo="$AGENT_RUNNER_WEBATRICE_REPO"
    workflow="Web Tests"
    kind="web"
    ;;
  *)
    base="main"
    remote="origin"
    local_repo=""
    workflow=""
    kind="other"
    ;;
esac

if [ "$no_fetch" -eq 0 ] && [ -n "$local_repo" ] && [ -d "$local_repo" ]; then
  if [ "$kind" = "web" ]; then
    git -C "$local_repo" fetch -q --no-recurse-submodules "$remote" "$base" 2>/dev/null || true
  else
    git -C "$local_repo" fetch -q "$remote" "$base" 2>/dev/null || true
  fi
fi

tmp_dir=$(mktemp -d)
cleanup() {
  rm -rf "$tmp_dir" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

runs_json="$tmp_dir/runs.json"
prs_json="$tmp_dir/prs.json"
issues_json="$tmp_dir/issues.json"

gh run list -R "$repo" --branch "$base" -L 10 --json databaseId,workflowName,status,conclusion,headSha > "$runs_json" || exit 1
gh pr list -R "$repo" --state open --limit 50 \
  --json number,title,isDraft,author,headRefName,headRefOid,baseRefName,mergeable,mergeStateStatus,body,files,comments,reviews,statusCheckRollup \
  > "$prs_json" || exit 1
gh issue list -R "$repo" --state open --label slice-ready --limit 20 --json number,title,labels > "$issues_json" 2>/dev/null || echo "[]" > "$issues_json"

python - "$repo" "$base" "$workflow" "$kind" "$runs_json" "$prs_json" "$local_repo" "$remote" "$no_fetch" "$issues_json" <<'PYEOF'
import datetime
import glob
import json
import os
import re
import subprocess
import sys
import time

repo, base, workflow, kind, runs_path, prs_path, local_repo, remote, no_fetch_str, issues_path = sys.argv[1:11]
no_fetch = (no_fetch_str == "1")

def load_json(path):
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)

runs = load_json(runs_path)
prs = load_json(prs_path)
try:
    raw_issues = load_json(issues_path) if issues_path and os.path.isfile(issues_path) else []
except Exception:
    raw_issues = []

ctrl_re = re.compile(r"[\x00-\x1f\x7f]+")
slice_ready_issues = []
for iss in raw_issues:
    labels = sorted({((lb.get("name") if isinstance(lb, dict) else str(lb)) or "") for lb in (iss.get("labels") or []) if lb})
    if kind == "server" and "web-ui" in labels:
        continue
    num = int(iss.get("number") or 0)
    title = " ".join(ctrl_re.sub(" ", str(iss.get("title") or "")).split())
    is_bug = 0 if "bug" in labels else 1
    slice_ready_issues.append((is_bug, num, labels, title))
slice_ready_issues.sort(key=lambda x: (x[0], x[1]))

newest_pending_sha = None
saw_matching_run = False
last_completed_tag = None
last_completed_detail = "UNKNOWN"
last_completed_sha = ""
head_red = False
failed_run_id = None
failed_workflow = ""

for r in runs:
    if workflow and r.get("workflowName") != workflow:
        continue
    if not saw_matching_run:
        saw_matching_run = True
        if r.get("status") != "completed":
            newest_pending_sha = (r.get("headSha") or "")[:9] or "unknown"
    if r.get("status") == "completed":
        concl = (r.get("conclusion") or "").lower()
        if concl in ("cancelled", "skipped"):
            continue
        last_completed_sha = (r.get("headSha") or "")[:9]
        if concl == "success":
            last_completed_tag = "GREEN"
            last_completed_detail = "GREEN"
        else:
            head_red = True
            failed_run_id = r.get("databaseId")
            failed_workflow = workflow or (r.get("workflowName") or "CI")
        break

is_build_failure = False
failed_steps = []
if head_red:
    is_build_failure = True
    if failed_run_id:
        try:
            jr = subprocess.run(
                ["gh", "run", "view", str(failed_run_id), "-R", repo, "--json", "jobs"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if jr.returncode == 0 and jr.stdout.strip():
                jdata = json.loads(jr.stdout)
                for job in jdata.get("jobs") or []:
                    for st in job.get("steps") or []:
                        if (st.get("conclusion") or "").lower() == "failure":
                            name = (st.get("name") or "").strip()
                            if name:
                                failed_steps.append(name)
                if failed_steps:
                    build_re = re.compile(r"\b(configure|build|compile|typecheck|install|checkout)\b", re.I)
                    test_re = re.compile(r"\b(test|tests|ctest|sim|vitest|jest|playwright|e2e|lint)\b", re.I)
                    is_build_failure = any(
                        bool(build_re.search(s)) or (not test_re.search(s))
                        for s in failed_steps
                    )
        except Exception:
            is_build_failure = True
    step_tag = ", ".join(failed_steps[:2]) if failed_steps else "unknown"
    if is_build_failure:
        last_completed_tag = "RED_BUILD"
        last_completed_detail = f"RED_BUILD ({failed_workflow} failed_steps={step_tag})"
    else:
        last_completed_tag = "RED_TESTS"
        last_completed_detail = f"RED_TESTS ({failed_workflow} failed_steps={step_tag})"

hard_p0_gate = (newest_pending_sha is None) and head_red and is_build_failure
soft_p0_red = (newest_pending_sha is None) and head_red and (not is_build_failure)

open_nums = {p["number"] for p in prs}
now = datetime.datetime.now(datetime.timezone.utc)
cutoff_legacy = datetime.datetime(2026, 12, 5, 21, 50, tzinfo=datetime.timezone.utc)

claim_re = re.compile(r"(?:^\s*(?:reviewing|taking|claiming)\b|\bCLAIM(?:ED|ING)?\b|reviewing this now|taking this PR|adversarial pass)", re.I | re.M)
release_re = re.compile(r"\bRELEASED\b|review done|\bUNCLAIM\b|\bLGTM\b|\bapproved\b|changes requested|requesting changes", re.I)
stack_re = re.compile(r"(?:Includes|stacked\s+on|depends\s+on|merge\s+after)\s+#(\d+)", re.I)
p0_title_re = re.compile(r"(?:^CI[- ]?fix\b|\bP0\b)", re.I)
p0_branch_re = re.compile(r"(?:^ci[-_]?fix\b|\bp0\b)", re.I)

def parse_ts(s):
    if not s:
        return None
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None

def load_drainer_claims(target_repo):
    claimed = {}
    pattern = os.environ["AGENT_RUNNER_PLANS_DIR"] + "/claims/drainer-*.json"
    now_epoch = now.timestamp()
    for path in glob.glob(pattern):
        try:
            mtime = os.path.getmtime(path)
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        claim_repo = data.get("repo")
        if claim_repo and claim_repo.lower() != target_repo.lower():
            continue
        status = str(data.get("status") or "").lower()
        if data.get("released") is True or status in ("released", "done", "closed"):
            continue
        ts_val = None
        for k in ("updatedAt", "claimedAt", "createdAt", "timestamp"):
            if isinstance(data.get(k), str):
                ts_val = parse_ts(data.get(k))
                if ts_val:
                    break
        age_sec = (now - ts_val).total_seconds() if ts_val else (now_epoch - mtime)
        if age_sec > 3600:
            continue
        owner = str(data.get("drainer") or data.get("agent") or data.get("owner") or os.path.splitext(os.path.basename(path))[0])
        nums = []
        for k in ("pr", "pr_number", "prNumber", "number"):
            if data.get(k) is not None:
                try:
                    nums.append(int(str(data[k]).lstrip("#")))
                except ValueError:
                    pass
        for k in ("prs", "prNumbers", "claimed"):
            vals = data.get(k)
            if isinstance(vals, list):
                for v in vals:
                    try:
                        nums.append(int(str(v).lstrip("#")))
                    except ValueError:
                        pass
        for n in nums:
            claimed[n] = owner
    return claimed

drainer_claims = load_drainer_claims(repo)

def active_external_claim(comments, reviews=None):
    by_author = {}
    for c in comments or []:
        author = (c.get("author") or {}).get("login") or ""
        body = c.get("body") or ""
        ts = parse_ts(c.get("createdAt"))
        if not author or not ts:
            continue
        if re.search(r"\bPR-WATCH\b", body, re.I):
            continue
        if author.lower() == os.environ.get("AGENT_RUNNER_LEGACY_CONTRIBUTOR_LOGIN", "<none>").lower() and ts < cutoff_legacy:
            continue
        by_author.setdefault(author, []).append((ts, "comment", body))
    for r in reviews or []:
        author = (r.get("author") or {}).get("login") or ""
        state = (r.get("state") or "").upper()
        ts = parse_ts(r.get("submittedAt"))
        if not author or not ts or state == "PENDING":
            continue
        if author.lower() == os.environ.get("AGENT_RUNNER_LEGACY_CONTRIBUTOR_LOGIN", "<none>").lower() and ts < cutoff_legacy:
            continue
        by_author.setdefault(author, []).append((ts, "review", state))
    for author, entries in by_author.items():
        entries.sort(key=lambda x: x[0])
        claimed_at = None
        for ts, kind_ev, payload in entries:
            if kind_ev == "review":
                claimed_at = None
            elif release_re.search(payload):
                claimed_at = None
            elif claim_re.search(payload):
                claimed_at = ts
        if claimed_at and (now - claimed_at).total_seconds() <= 3600:
            return author
    return None

def has_changes_requested(reviews, head_oid):
    latest = {}
    for r in reviews or []:
        author = (r.get("author") or {}).get("login") or ""
        state = (r.get("state") or "").upper()
        ts = parse_ts(r.get("submittedAt"))
        if not author or not ts or state not in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            continue
        prev = latest.get(author)
        if prev is None or ts >= prev[0]:
            latest[author] = (ts, state, ((r.get("commit") or {}).get("oid") or ""))
    for _, state, commit_oid in latest.values():
        if state == "CHANGES_REQUESTED" and (not commit_oid or not head_oid or commit_oid == head_oid):
            return True
    return False

def resolve_unknown_mergeables(prs_list):
    candidates = []
    for p in prs_list:
        author = ((p.get("author") or {}).get("login") or "")
        if p.get("isDraft") or "dependabot" in author.lower() or p.get("baseRefName") != base:
            continue
        if (p.get("mergeable") or "UNKNOWN") not in ("MERGEABLE", "CONFLICTING"):
            candidates.append(p)
    if not candidates:
        return {}

    resolved = {}

    if local_repo and os.path.isdir(local_repo):
        base_sha = None
        try:
            r = subprocess.run(
                ["git", "-C", local_repo, "rev-parse", "--verify", f"refs/remotes/{remote}/{base}^{{commit}}"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if r.returncode == 0 and r.stdout.strip():
                base_sha = r.stdout.strip()
        except Exception:
            base_sha = None

        if base_sha:
            missing = []
            for p in candidates:
                head_sha = p.get("headRefOid") or ""
                if not head_sha:
                    continue
                try:
                    c = subprocess.run(
                        ["git", "-C", local_repo, "cat-file", "-e", f"{head_sha}^{{commit}}"],
                        capture_output=True,
                        timeout=10,
                    )
                    if c.returncode != 0:
                        missing.append(p["number"])
                except Exception:
                    missing.append(p["number"])

            if missing and not no_fetch:
                fetch_base = ["git", "-C", local_repo, "fetch", "-q"]
                if kind == "web":
                    fetch_base.append("--no-recurse-submodules")
                fetch_base.append(remote)
                try:
                    f = subprocess.run(
                        fetch_base + [f"refs/pull/{n}/head" for n in missing],
                        capture_output=True,
                        timeout=45,
                    )
                    if f.returncode != 0 and len(missing) > 1:
                        for n in missing:
                            try:
                                subprocess.run(
                                    fetch_base + [f"refs/pull/{n}/head"],
                                    capture_output=True,
                                    timeout=20,
                                )
                            except Exception:
                                pass
                except Exception:
                    pass

            for p in candidates:
                num = p["number"]
                head_sha = p.get("headRefOid") or ""
                if not head_sha:
                    continue
                try:
                    c = subprocess.run(
                        ["git", "-C", local_repo, "cat-file", "-e", f"{head_sha}^{{commit}}"],
                        capture_output=True,
                        timeout=10,
                    )
                    if c.returncode != 0:
                        continue
                    mt = subprocess.run(
                        ["git", "-C", local_repo, "merge-tree", "--write-tree", base_sha, head_sha],
                        capture_output=True,
                        timeout=20,
                    )
                    if mt.returncode == 0:
                        resolved[num] = ("MERGEABLE", "local-clean")
                    elif mt.returncode == 1:
                        resolved[num] = ("CONFLICTING", None)
                except Exception:
                    pass

    def query_gh_mergeable(pr_num):
        try:
            qr = subprocess.run(
                ["gh", "pr", "view", str(pr_num), "-R", repo, "--json", "mergeable"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if qr.returncode == 0 and qr.stdout.strip():
                val = json.loads(qr.stdout).get("mergeable")
                if val in ("MERGEABLE", "CONFLICTING"):
                    return val
        except Exception:
            pass
        return None

    remaining = [p["number"] for p in candidates if p["number"] not in resolved]
    if remaining:
        still_unresolved = []
        for num in remaining:
            val = query_gh_mergeable(num)
            if val:
                resolved[num] = (val, None)
            else:
                still_unresolved.append(num)
        if still_unresolved:
            time.sleep(1.5)
            for num in still_unresolved:
                val = query_gh_mergeable(num)
                if val:
                    resolved[num] = (val, None)

    return resolved

resolved_mergeables = resolve_unknown_mergeables(prs)

buckets = {
    "P0_GATE": [],
    "FAST_TRACK_GREEN": [],
    "CI_PENDING": [],
    "NEEDS_LOCAL": [],
    "DEFERRED": [],
    "SKIP": [],
}

for p in sorted(prs, key=lambda x: x["number"]):
    num = p["number"]
    title = p.get("title") or ""
    body = p.get("body") or ""
    head_ref = p.get("headRefName") or ""
    sha = (p.get("headRefOid") or "")[:9]
    author = ((p.get("author") or {}).get("login") or "")
    flags = []

    if kind == "server" and not re.search(r"still\s+manual", body, re.I):
        flags.append("no-still-manual")

    if p.get("isDraft") or "dependabot" in author.lower() or p.get("baseRefName") != base:
        if p.get("isDraft"):
            flags.append("draft")
        if "dependabot" in author.lower():
            flags.append("dependabot")
        if p.get("baseRefName") != base:
            flags.append(f"base:{p.get('baseRefName')}")
        buckets["SKIP"].append((num, sha, flags, title))
        continue

    stacked = sorted({int(m) for m in stack_re.findall(f"{title}\n{body}") if int(m) != num and int(m) in open_nums})
    claimer = active_external_claim(p.get("comments"), p.get("reviews")) or drainer_claims.get(num)
    if stacked or claimer:
        for s in stacked:
            flags.append(f"stacked:#{s}")
        if claimer:
            flags.append(f"claimed:{claimer}")
        buckets["DEFERRED"].append((num, sha, flags, title))
        continue

    mergeable = p.get("mergeable") or "UNKNOWN"
    mergeable_note = None
    if mergeable not in ("MERGEABLE", "CONFLICTING") and num in resolved_mergeables:
        mergeable, mergeable_note = resolved_mergeables[num]
    if mergeable == "CONFLICTING":
        flags.append("conflict")
    elif mergeable != "MERGEABLE":
        flags.append(f"mergeable:{mergeable}")
    elif mergeable_note:
        flags.append(mergeable_note)

    checks = p.get("statusCheckRollup") or []
    fails = []
    pend = 0
    for c in checks:
        if "status" in c:
            if c.get("status") != "COMPLETED":
                pend += 1
            else:
                concl = c.get("conclusion") or ""
                if concl in ("FAILURE", "ERROR", "TIMED_OUT", "ACTION_REQUIRED"):
                    fails.append(c.get("name") or "check")
        else:
            st = c.get("state") or ""
            if st in ("PENDING", "EXPECTED"):
                pend += 1
            elif st in ("FAILURE", "ERROR"):
                fails.append(c.get("context") or "status")

    if fails:
        flags.append(f"ci-fail:{','.join(fails[:2])}")
    elif pend > 0:
        flags.append("ci-pending")
    elif len(checks) == 0:
        flags.append("no-pr-ci")

    paths = [(f.get("path") or "") for f in (p.get("files") or [])]
    if kind == "server":
        if any(pt.endswith(".proto") or pt == "docs/proto-registry.md" for pt in paths):
            flags.append("proto")
        if any(pt.endswith("server_card_effects.cpp") for pt in paths):
            flags.append("core")
    elif kind == "web":
        if any("vendor/cockatrice" in pt or pt.endswith(".proto") or "websocket" in pt.lower() for pt in paths):
            flags.append("core")

    changes_requested = has_changes_requested(p.get("reviews"), p.get("headRefOid") or "")
    if changes_requested:
        flags.append("changes-requested")

    if p0_title_re.search(title) or p0_branch_re.search(head_ref):
        buckets["P0_GATE"].append((num, sha, flags, title))
        continue

    needs_local = (
        mergeable == "CONFLICTING"
        or bool(fails)
        or changes_requested
    )

    if needs_local:
        buckets["NEEDS_LOCAL"].append((num, sha, flags, title))
    elif pend > 0 or mergeable != "MERGEABLE":
        buckets["CI_PENDING"].append((num, sha, flags, title))
    else:
        buckets["FAST_TRACK_GREEN"].append((num, sha, flags, title))

print(f"=== PR PREFLIGHT: {repo} (base: {base}) ===")
if newest_pending_sha is not None:
    if last_completed_tag:
        lc_str = f"{last_completed_tag} ({last_completed_sha})" if last_completed_sha else last_completed_tag
    else:
        lc_str = "UNKNOWN"
    print(f"HEAD_CI: PENDING ({newest_pending_sha}) [last_completed: {lc_str}]")
elif hard_p0_gate:
    print(f"HEAD_CI: {last_completed_detail} ({last_completed_sha}) -- HARD P0 GATE")
elif soft_p0_red:
    print(f"HEAD_CI: {last_completed_detail} ({last_completed_sha}) -- SOFT P0")
elif last_completed_tag == "GREEN":
    print(f"HEAD_CI: GREEN ({last_completed_sha})")
else:
    print("HEAD_CI: UNKNOWN")

counts = " ".join(f"{k}={len(v)}" for k, v in buckets.items())
print(f"COUNTS: {counts}")
print(f"SLICE_READY_ISSUES={len(slice_ready_issues)}")

if hard_p0_gate:
    print("ACTION: HEAD build is RED -- process ONLY P0_GATE PRs first; hold all other buckets.")
elif soft_p0_red:
    print("ACTION: HEAD has test-only failures -- prioritize P0_GATE / 1 parallel ci-fix slot, but keep merging clean FAST_TRACK_GREEN PRs and launching disjoint feature slices.")

for name in ("P0_GATE", "FAST_TRACK_GREEN", "CI_PENDING", "NEEDS_LOCAL", "DEFERRED", "SKIP"):
    items = buckets[name]
    if not items:
        continue
    print(f"\n[{name}] ({len(items)})")
    for num, sha, flags, title in items:
        fstr = f"[{','.join(flags)}] " if flags else ""
        print(f"  #{num} {sha} {fstr}{title[:65]}")

if slice_ready_issues:
    print(f"\n[SLICE_READY_ISSUES] ({len(slice_ready_issues)})")
    for _, num, labels, title in slice_ready_issues:
        lstr = f"[{','.join(labels)}] " if labels else ""
        print(f"  #{num} {lstr}{title[:65]}")
PYEOF
