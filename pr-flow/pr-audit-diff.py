#!/usr/bin/env python3
"""Zero-cloud-token PR batch auditor and merge-tree conflict simulator."""

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import argparse
import json
import os
import re
import subprocess
import sys

CARD_NAME_RE = re.compile(r'(?i)(getName\(\)|\.name)\s*==\s*"[A-Z][^"]{2,}"')
ATTRIB_RE = re.compile(r"(?:Co-Authored-By|Generated with)", re.I)
STATE_SYM_RE = re.compile(r"(?:fillRulesGameState|\breset\b|\bundo\b)", re.I)
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
CI_ERR_RE = re.compile(
    r"(?:error C|error LNK|FAILED|\[  FAILED  \]|Expected:|Actual:|Assertion|CMake Error)"
)

LOCAL_REPOS = {
    _cfg.get("repo_main_legacy_fork"): (_cfg.COCKATRICE_REPO, "commander"),
    _cfg.REPO_WEB: (_cfg.WEBATRICE_REPO, "origin"),
}


def run_cmd(cmd, *, input_bytes=None, timeout=60):
    return subprocess.run(
        cmd,
        input=input_bytes,
        capture_output=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def run_gh_json(args):
    res = run_cmd(["gh", *args], timeout=45)
    if res.returncode != 0:
        err = res.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"gh {' '.join(args[:3])} failed: {err}")
    return json.loads(res.stdout.decode("utf-8-sig", errors="replace"))


def is_server_repo(repo):
    low = repo.lower()
    return "cockatrice-commander" in low or ("cockatrice" in low and "webatrice" not in low)


def is_test_path(path):
    return bool(
        re.search(r"(?:^|/)(?:tests?|mocks?)/|_tests?\b|tests?\.cpp$|_test\.", path, re.I)
    )


def looks_like_member_field(line):
    s = line.strip()
    if not s or not s.endswith(";"):
        return False
    if s.startswith(("//", "/*", "*", "#", "using ", "typedef ", "friend ", "return ", "Q_")):
        return False
    if re.match(r"^(?:enum|struct|class|namespace)\b", s):
        return False
    # Exclude method prototypes / declarations with parentheses unless default-init braces only
    if "(" in s:
        return False
    return True


def parse_diff(diff_bytes):
    """Parse raw diff bytes into added lines, CR status, and old-file hunk ranges."""
    added_lines = []  # (path, line_str)
    cr_found = False
    hunks = {}  # path -> [(start, end)]
    cur_file = ""

    for raw_line in diff_bytes.splitlines(keepends=True):
        raw_has_cr = b"\r" in raw_line
        line = raw_line.rstrip(b"\r\n").decode("utf-8", errors="replace")

        if line.startswith("diff --git "):
            m = re.match(r"^diff --git a/(.+?) b/(.+)$", line)
            if m:
                cur_file = m.group(2)
            continue
        if line.startswith("+++ "):
            p = line[4:].strip()
            if p.startswith("b/"):
                cur_file = p[2:]
            continue
        if line.startswith("--- "):
            continue
        if line.startswith("@@ "):
            hm = HUNK_RE.match(line)
            if hm and cur_file:
                start = int(hm.group(1))
                count = int(hm.group(2) or "1")
                end = start + max(count, 1) - 1
                hunks.setdefault(cur_file, []).append((start, end))
            continue
        if line.startswith("+"):
            if raw_has_cr:
                cr_found = True
            added_lines.append((cur_file, line[1:]))

    return added_lines, cr_found, hunks


def summarize_checks(checks):
    fails = []
    pend = 0
    total = len(checks or [])
    for c in checks or []:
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
        return f"FAIL({','.join(fails[:2])})", True
    if pend > 0:
        return "PENDING", False
    if total == 0:
        return "NONE", False
    return "GREEN", False


def audit_policy(repo, meta, diff_text, added_lines, cr_found):
    fails = []
    warns = []
    body = meta.get("body") or ""
    title = meta.get("title") or ""
    head_ref = meta.get("headRefName") or ""

    if is_server_repo(repo) and not re.search(r"still\s+manual", body, re.I):
        fails.append("STILL_MANUAL")

    if cr_found:
        fails.append("CR_BYTES")

    for c in meta.get("commits") or []:
        msg = f"{c.get('messageHeadline') or ''}\n{c.get('messageBody') or ''}"
        if ATTRIB_RE.search(msg):
            fails.append("ATTRIB")
            break

    card_branch_hit = False
    state_member_added = False
    for path, content in added_lines:
        low = path.lower()
        if not card_branch_hit and low.endswith((".cpp", ".h")) and not is_test_path(path):
            if CARD_NAME_RE.search(content):
                card_branch_hit = True
        if not state_member_added and (
            low.endswith("server_card.h") or low.endswith("server_game.h")
        ):
            if looks_like_member_field(content):
                state_member_added = True

    if card_branch_hit:
        warns.append("CARD_NAME_BRANCH")

    if state_member_added and not STATE_SYM_RE.search(diff_text + "\n" + body):
        warns.append("STATE_SYMMETRY")

    changed_paths = [(f.get("path") or "") for f in (meta.get("files") or [])]
    if any(p.replace("\\", "/") == "docs/forge-coverage.md" for p in changed_paths):
        if "cov-regen" not in head_ref.lower() and "cov-regen" not in title.lower():
            warns.append("COVERAGE_DOC")

    return fails, warns


def find_remote_for_repo(local_repo, repo):
    res = run_cmd(["git", "-C", local_repo, "remote", "-v"], timeout=10)
    if res.returncode == 0:
        out = res.stdout.decode("utf-8", errors="replace")
        target = repo.lower()
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2 and target in parts[1].lower():
                return parts[0]
    return LOCAL_REPOS.get(repo.lower(), ("", "origin"))[1]


def supports_merge_tree_write_tree(local_repo):
    # Check git version >= 2.38 directly via git --version
    vres = run_cmd(["git", "--version"], timeout=10)
    if vres.returncode != 0:
        return False
    m = re.search(r"(\d+)\.(\d+)", vres.stdout.decode("utf-8", errors="replace"))
    if not m:
        return False
    return (int(m.group(1)), int(m.group(2))) >= (2, 38)


def simulate_merge_trees(repo, pr_records):
    """Fetch PR heads in local repo (if present) and run non-destructive git merge-tree checks."""
    entry = LOCAL_REPOS.get(repo.lower())
    if not entry:
        return {}
    local_repo, _ = entry
    if not os.path.isdir(local_repo) or not supports_merge_tree_write_tree(local_repo):
        return {}

    remote = find_remote_for_repo(local_repo, repo)
    results = {}

    bases = sorted({r["baseRef"] for r in pr_records if r["baseRef"]})
    base_shas = {}
    for b in bases:
        fres = run_cmd(["git", "-C", local_repo, "fetch", "-q", remote, b], timeout=30)
        if fres.returncode == 0:
            rres = run_cmd(["git", "-C", local_repo, "rev-parse", "FETCH_HEAD"], timeout=10)
            if rres.returncode == 0:
                base_shas[b] = rres.stdout.decode("utf-8", errors="replace").strip()

    fetched_prs = []
    for r in pr_records:
        num = r["num"]
        sha = r["headSha"]
        bsha = base_shas.get(r["baseRef"])
        if not bsha or not sha:
            results[num] = "skipped (no base/head sha)"
            continue

        # Ensure PR head commit is available locally without touching working tree
        chk = run_cmd(["git", "-C", local_repo, "cat-file", "-e", f"{sha}^{{commit}}"], timeout=10)
        if chk.returncode != 0:
            run_cmd(["git", "-C", local_repo, "fetch", "-q", remote, f"refs/pull/{num}/head"], timeout=30)
            chk = run_cmd(["git", "-C", local_repo, "cat-file", "-e", f"{sha}^{{commit}}"], timeout=10)
        if chk.returncode != 0:
            results[num] = "skipped (commit unavailable locally)"
            continue

        mt = run_cmd(["git", "-C", local_repo, "merge-tree", "--write-tree", bsha, sha], timeout=20)
        notes = []
        if mt.returncode == 0:
            notes.append("base=clean")
        else:
            out = mt.stdout.decode("utf-8", errors="replace")
            cfiles = [ln.split("\t")[-1] for ln in out.splitlines() if "CONFLICT" in ln]
            notes.append(f"base=CONFLICT({','.join(cfiles[:2]) or 'tree'})")

        # Pairwise conflict simulation against earlier fetched PRs on the same base
        pair_conflicts = []
        for prev in fetched_prs:
            if prev["baseRef"] != r["baseRef"]:
                continue
            if not (r["files"] & prev["files"]):
                continue
            pmt = run_cmd(
                [
                    "git",
                    "-C",
                    local_repo,
                    "merge-tree",
                    "--write-tree",
                    f"--merge-base={bsha}",
                    prev["headSha"],
                    sha,
                ],
                timeout=20,
            )
            if pmt.returncode != 0:
                pair_conflicts.append(f"#{prev['num']}")
        if pair_conflicts:
            notes.append(f"batch-conflict={','.join(pair_conflicts)}")
        elif fetched_prs:
            notes.append("batch=clean")

        results[num] = ", ".join(notes)
        fetched_prs.append(r)

    return results


def fetch_ci_log_excerpt(repo, head_sha):
    if not head_sha:
        return []
    try:
        runs = run_gh_json(
            [
                "run",
                "list",
                "-R",
                repo,
                "--commit",
                head_sha,
                "-L",
                "5",
                "--json",
                "databaseId,conclusion,name",
            ]
        )
    except Exception:
        return []

    failed_ids = [
        r["databaseId"]
        for r in runs
        if (r.get("conclusion") or "").lower()
        in ("failure", "timed_out", "startup_failure", "action_required")
    ]
    extracted = []
    for rid in failed_ids[:2]:
        res = run_cmd(["gh", "run", "view", str(rid), "-R", repo, "--log-failed"], timeout=45)
        if res.returncode != 0:
            continue
        text = res.stdout.decode("utf-8", errors="replace")
        for line in text.splitlines():
            if CI_ERR_RE.search(line):
                cleaned = line.strip()
                if cleaned and cleaned not in extracted:
                    extracted.append(cleaned[:160])
                if len(extracted) >= 34:
                    return extracted
    return extracted


def run_local_llm_review(repo, meta, diff_text):
    packet = (
        f"Repo: {repo}\n"
        f"PR #{meta.get('number')}: {meta.get('title')}\n"
        f"Branch: {meta.get('headRefName')} -> {meta.get('baseRefName')}\n"
        f"Diff:\n{diff_text}"
    )
    if len(packet.encode("utf-8", errors="replace")) > 18000:
        packet = packet[:17500] + "\n[...diff truncated...]"

    cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        _cfg.LOCAL_LLM_PS1,
        "review-diff",
        "-Tier",
        "code",
        "-UnloadAfter",
    ]
    try:
        res = run_cmd(cmd, input_bytes=packet.encode("utf-8"), timeout=120)
    except Exception:
        return ["LLM: skipped (timeout/error)"]
    if res.returncode != 0:
        return ["LLM: skipped (Ollama unavailable)"]
    lines = [ln.strip() for ln in res.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    return lines[:4] if lines else ["LLM: (empty response)"]


def hunks_overlap(hunks_a, hunks_b):
    for sa, ea in hunks_a:
        for sb, eb in hunks_b:
            if sa <= eb and sb <= ea:
                return True
    return False


def main():
    parser = argparse.ArgumentParser(description="Zero-token PR diff & conflict auditor")
    parser.add_argument("--repo", default=_cfg.REPO_MAIN)
    parser.add_argument("--ci-log", action="store_true", help="Extract failed CI log lines")
    parser.add_argument("--local-llm", action="store_true", help="Run local Ollama semantic diff review")
    parser.add_argument("pr_nums", nargs="+", type=lambda s: int(s.lstrip("#")), help="PR numbers")
    args = parser.parse_args()

    records = []
    for num in args.pr_nums:
        meta = run_gh_json(
            [
                "pr",
                "view",
                str(num),
                "-R",
                args.repo,
                "--json",
                "number,title,headRefName,headRefOid,baseRefName,mergeable,body,files,statusCheckRollup,commits",
            ]
        )
        dres = run_cmd(["gh", "pr", "diff", str(num), "-R", args.repo], timeout=60)
        if dres.returncode != 0:
            err = dres.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"gh pr diff {num} failed: {err}")

        diff_bytes = dres.stdout
        diff_text = diff_bytes.decode("utf-8", errors="replace")
        added_lines, cr_found, hunks = parse_diff(diff_bytes)
        fails, warns = audit_policy(args.repo, meta, diff_text, added_lines, cr_found)
        ci_summary, ci_failed = summarize_checks(meta.get("statusCheckRollup"))
        files_set = {(f.get("path") or "") for f in (meta.get("files") or []) if f.get("path")}

        ci_lines = fetch_ci_log_excerpt(args.repo, meta.get("headRefOid")) if (args.ci_log and ci_failed) else []
        llm_lines = run_local_llm_review(args.repo, meta, diff_text) if args.local_llm else []

        records.append(
            {
                "num": num,
                "meta": meta,
                "headSha": meta.get("headRefOid") or "",
                "baseRef": meta.get("baseRefName") or "",
                "files": files_set,
                "hunks": hunks,
                "fails": fails,
                "warns": warns,
                "ci_summary": ci_summary,
                "ci_lines": ci_lines,
                "llm_lines": llm_lines,
            }
        )

    merge_results = simulate_merge_trees(args.repo, records)

    for rec in records:
        num = rec["num"]
        meta = rec["meta"]
        lines = []
        lines.append(
            f"=== PR #{num} [{meta.get('mergeable') or 'UNKNOWN'} | ci:{rec['ci_summary']}] {(meta.get('title') or '')[:65]} ==="
        )
        lines.append(
            f"Branch: {meta.get('headRefName')} -> {rec['baseRef']} ({rec['headSha'][:9]}) | Files: {len(rec['files'])}"
        )

        if not rec["fails"] and not rec["warns"]:
            lines.append("Policy: PASS")
        else:
            parts = []
            if rec["fails"]:
                parts.append(f"FAIL=[{','.join(rec['fails'])}]")
            if rec["warns"]:
                parts.append(f"WARN=[{','.join(rec['warns'])}]")
            lines.append("Policy: " + " ".join(parts))

        overlaps = []
        for other in records:
            if other["num"] == num:
                continue
            shared = sorted(rec["files"] & other["files"])
            if not shared:
                continue
            hunk_hit = any(
                hunks_overlap(rec["hunks"].get(f, []), other["hunks"].get(f, []))
                for f in shared
            )
            tag = "hunk" if hunk_hit else "file"
            sample = ",".join(os.path.basename(p) for p in shared[:2])
            if len(shared) > 2:
                sample += f"+{len(shared) - 2}"
            overlaps.append(f"#{other['num']}({tag}:{sample})")

        lines.append(
            f"BatchOverlap: {', '.join(overlaps)}" if overlaps else "BatchOverlap: none"
        )

        if num in merge_results:
            lines.append(f"MergeTree: {merge_results[num]}")

        budget = 15 - len(lines)
        if rec["llm_lines"] and budget > 0:
            take_llm = min(len(rec["llm_lines"]), 4 if not rec["ci_lines"] else min(4, max(1, budget // 2)))
            for ln in rec["llm_lines"][:take_llm]:
                lines.append(f"  LLM: {ln[:140]}")
            budget = 15 - len(lines)

        if rec["ci_lines"] and budget > 0:
            take_ci = min(len(rec["ci_lines"]), budget)
            for ln in rec["ci_lines"][:take_ci]:
                lines.append(f"  CI: {ln[:140]}")

        print("\n".join(lines[:15]))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"pr-audit-diff error: {exc}", file=sys.stderr)
        sys.exit(1)
