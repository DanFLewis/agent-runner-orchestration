#!/usr/bin/env python3
"""Progress-first autonomous orchestrator for Webatrice slices (SubQ Agent / OpenCode edition).

Supports triple execution modes through `agent_gateway.ModelGateway`:
  1. Standalone OpenCode CLI (`python web-runner.py --backend opencode ...`) —
     dispatches via `opencode.exe run --standalone --archived --auto -m opencode-go/example-model`.
  2. Standalone CLI (`--backend claude`) — dispatches via Claude Max CLI (`haiku` / `sonnet`).
  3. Antigravity `run_workflow` — spawns `flash` subagents via `agent()`.

Completely isolated from Cockatrice state (`webatrice-runner-state.json`, `webatrice-runner-log.jsonl`,
`webatrice-runner-status.md`, `webatrice-runner-stop`), uses `web-slot.sh` for all Node/Vite/Vitest
commands so RAM and commit-charge cooperate with Cockatrice `build-slots/`, and automatically refills
`webatrice-queue.json` via `refill` when launchable slices run low or empty.
"""

from __future__ import annotations

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import argparse
import asyncio
import ctypes
import datetime
import glob
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Callable

PLANS_DIR = _cfg.PLANS_DIR
if PLANS_DIR not in sys.path:
    sys.path.insert(0, PLANS_DIR)

from agent_gateway import (
    DEFAULT_AGENT_MODEL,
    ModelGateway,
    QuotaExhaustedError,
    WorkerStalledError,
    classify_failure_text,
    check_external_pr_reviews,
    disarm_stale_ar_sessions,
    verify_pr_merge_safe,
)
from refill import RefillController

for _stream in (sys.stdout, sys.stderr):
    _stream.reconfigure(encoding="utf-8", errors="replace")
os.environ.setdefault("PYTHONUTF8", "1")

PROJECTS_DIR = _cfg.PROJECTS_DIR
MAIN_REPO = _cfg.WEBATRICE_REPO
COCKATRICE_REF_REPO = _cfg.COCKATRICE_REPO
BASH_BIN = "C:/Program Files/Git/bin/bash.exe"
WEB_SLOT_SH = f"{_cfg.script('web-slot.sh')}"

DEFAULT_QUEUE_PATH = f"{PLANS_DIR}/webatrice-queue.json"
STATE_PATH = f"{PLANS_DIR}/webatrice-runner-state.json"
LOG_PATH = f"{PLANS_DIR}/webatrice-runner-log.jsonl"
STATUS_MD_PATH = f"{PLANS_DIR}/webatrice-runner-status.md"
STOP_FILE_PATH = f"{PLANS_DIR}/webatrice-runner-stop"
CONTROL_FILE_PATH = f"{PLANS_DIR}/webatrice-runner-control.json"
HOLD_REQUESTED = False  # set by the control file; the runner exits at the next phase boundary
SCRATCH_DIR = f"{PLANS_DIR}/scratch"

PROTECTED_WORKTREE_NAMES = {
    "webatrice",
    "wt-webatrice",
    "pr-fix-web-1",
}

ATTRIB_RE = re.compile(r"(?:^|\n)\s*(?:Co-Authored-By:|Generated (?:with|by)\b)", re.I)

if "log" not in globals():
    def log(msg: str) -> None:  # type: ignore[no-redef]
        print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


if "phase" not in globals():
    def phase(title: str) -> None:  # type: ignore[no-redef]
        log(f"=== {title} ===")


# ---------------------------------------------------------------------------
# Low-level helpers (0 LLM)
# ---------------------------------------------------------------------------


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def norm_path(p: str) -> str:
    return p.replace("\\", "/").rstrip("/")


def worktree_dir_for_slug(slug: str) -> str:
    direct = f"{PROJECTS_DIR}/webatrice-{slug}"
    if len(slug) <= 28 or os.path.isdir(direct):
        return direct
    digest = hashlib.sha1(slug.encode("utf-8")).hexdigest()[:6]
    short = slug[:20].rstrip("-")
    return f"{PROJECTS_DIR}/webatrice-{short}-{digest}"


def pr_head_ref(cfg: dict[str, Any], branch: str) -> str:
    repo = str(cfg.get("repo") or _cfg.REPO_WEB)
    repo_owner = repo.split("/", 1)[0] if "/" in repo else ""
    fork_owner = str(cfg.get("fork_owner") or "").strip()
    if not fork_owner or fork_owner.lower() == repo_owner.lower():
        return branch
    return f"{fork_owner}:{branch}"


def get_free_ram_gb() -> float:
    try:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return stat.ullAvailPhys / (1024.0 ** 3)
    except Exception:
        pass
    return 8.0


NPM_SETUP_LOCK: asyncio.Lock | None = None


def _get_npm_setup_lock() -> asyncio.Lock:
    global NPM_SETUP_LOCK
    if NPM_SETUP_LOCK is None:
        NPM_SETUP_LOCK = asyncio.Lock()
    return NPM_SETUP_LOCK


def run_cmd_sync(
    cmd: list[str],
    *,
    cwd: str | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


async def run_cmd(
    cmd: list[str],
    *,
    cwd: str | None = None,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    return await asyncio.to_thread(run_cmd_sync, cmd, cwd=cwd, timeout=timeout)


async def run_bash(
    command: str,
    *,
    cwd: str | None = None,
    timeout: int = 300,
) -> subprocess.CompletedProcess[str]:
    return await run_cmd([BASH_BIN, "-c", command], cwd=cwd, timeout=timeout)


def append_event(kind: str, data: dict[str, Any]) -> None:
    os.makedirs(PLANS_DIR, exist_ok=True)
    rec = {"ts": utc_now(), "event": kind, **data}
    with open(LOG_PATH, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def load_json_file(path: str, default: Any) -> Any:
    if not os.path.isfile(path):
        return default
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def save_json_atomic(path: str, payload: Any) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def load_state() -> dict[str, Any]:
    st = load_json_file(STATE_PATH, {})
    st.setdefault("slices", {})
    st.setdefault("prs", {})
    st.setdefault("started_at", utc_now())
    st.setdefault("merged_prs", [])
    st.setdefault(
        "telemetry",
        {
            "total_cost_usd": 0.0,
            "haiku_calls": 0,
            "sonnet_calls": 0,
            "opus_calls": 0,
            "antigravity_calls": 0,
            "opencode_calls": 0,
            "opencode_input_tokens": 0,
            "opencode_output_tokens": 0,
            "opencode_reasoning_tokens": 0,
            "opencode_cache_read_tokens": 0,
            "quota_pauses": 0,
        },
    )
    return st


def save_state(state: dict[str, Any]) -> None:
    state["updated_at"] = utc_now()
    save_json_atomic(STATE_PATH, state)


def apply_control_requests(state: dict[str, Any]) -> None:
    """Apply one-shot admin requests from CONTROL_FILE_PATH, then archive the file.

    Supported keys (all optional):
      unquarantine_slices: [slug, ...]   unquarantine_all_slices: true
      unquarantine_prs: [number, ...]     unquarantine_all_prs: true
      retire_slices: [slug, ...]         retire_all_slices: true
    """
    if not os.path.isfile(CONTROL_FILE_PATH):
        return
    global HOLD_REQUESTED
    try:
        with open(CONTROL_FILE_PATH, "r", encoding="utf-8") as f:
            req = json.load(f)
    except Exception as exc:
        log(f"[control] Could not read {os.path.basename(CONTROL_FILE_PATH)}: {exc}")
        return
    if not isinstance(req, dict):
        req = {}
    if req.get("hold"):
        HOLD_REQUESTED = True
        log("[control] Hold requested: no new agents; the runner exits when the running ones finish")
    want_slices = {str(s) for s in (req.get("unquarantine_slices") or [])}
    want_prs = {str(p) for p in (req.get("unquarantine_prs") or [])}
    all_slices = bool(req.get("unquarantine_all_slices", False))
    all_prs = bool(req.get("unquarantine_all_prs", False))
    changed = 0
    for slug, rec in state["slices"].items():
        if rec.get("status") != "quarantined" or not (all_slices or slug in want_slices):
            continue
        rec["status"] = "pending"
        rec.pop("reason", None)
        changed += 1
        log(f"[control] Unquarantined slice `{slug}` (back to pending)")
    for snum, rec in state["prs"].items():
        if rec.get("status") != "quarantined" or not (all_prs or snum in want_prs):
            continue
        rec["status"] = "watching"
        for key in ("quarantined_sha", "reason"):
            rec.pop(key, None)
        rec["note"] = "unquarantined by control file"
        changed += 1
        log(f"[control] Unquarantined PR #{snum} (back to watching)")
    want_retire = {str(s) for s in (req.get("retire_slices") or [])}
    all_retire = bool(req.get("retire_all_slices", False))
    for slug, rec in state["slices"].items():
        if rec.get("status") in ("running", "done") or not (all_retire or slug in want_retire):
            continue
        rec["status"] = "done"
        rec["note"] = "retired by control file"
        rec.pop("reason", None)
        changed += 1
        log(f"[control] Retired slice `{slug}` as done")
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    applied = f"{CONTROL_FILE_PATH}.applied-{stamp}"
    try:
        os.replace(CONTROL_FILE_PATH, applied)
    except OSError as exc:
        log(f"[control] Could not archive control file: {exc}")
    if changed:
        save_state(state)
    log(f"[control] Applied {changed} request(s); archived to {os.path.basename(applied)}")


def is_protected_wt(wt: str) -> bool:
    if not wt:
        return True
    base = os.path.basename(norm_path(wt))
    return base in PROTECTED_WORKTREE_NAMES


def count_active_web_worktrees() -> int:
    count = 0
    for marker in glob.glob(f"{PROJECTS_DIR}/webatrice-*/.slice-active"):
        wt = os.path.dirname(marker)
        if not is_protected_wt(wt):
            count += 1
    return count


async def release_web_worktree(wt: str | None) -> None:
    if wt and os.path.isdir(wt) and not is_protected_wt(wt):
        marker = os.path.join(wt, ".slice-active")
        if os.path.isfile(marker):
            try:
                os.remove(marker)
            except OSError:
                pass
        await run_cmd(["git", "-C", wt, "checkout", "--detach", "HEAD"], timeout=30)


async def find_web_worktree_for_branch(branch: str) -> str | None:
    res = await run_cmd(["git", "-C", MAIN_REPO, "worktree", "list", "--porcelain"], timeout=30)
    if res.returncode != 0:
        return None
    cur_wt = ""
    for line in res.stdout.splitlines():
        if line.startswith("worktree "):
            cur_wt = norm_path(line[len("worktree ") :].strip())
        elif line.startswith("branch refs/heads/"):
            br = line[len("branch refs/heads/") :].strip()
            if br == branch and cur_wt and not is_protected_wt(cur_wt):
                return cur_wt
    return None


async def detach_web_worktree_for_branch(branch: str, git_lock: asyncio.Lock | None = None) -> None:
    """If any non-protected Webatrice worktree holds `branch`, detach it before merging."""
    if not branch:
        return

    async def _do() -> None:
        cur_wt = await find_web_worktree_for_branch(branch)
        if cur_wt:
            marker = os.path.join(cur_wt, ".slice-active")
            if os.path.isfile(marker):
                try:
                    os.remove(marker)
                except OSError:
                    pass
            await run_cmd(["git", "-C", cur_wt, "checkout", "--detach", "HEAD"], timeout=30)

    if git_lock is not None:
        async with git_lock:
            await _do()
    else:
        await _do()


async def prepare_web_worktree(
    slug: str,
    cfg: dict[str, Any],
    git_lock: asyncio.Lock,
) -> str:
    """Create/refresh `<projects_dir> from upstream/main, deps, and libs."""
    wt = worktree_dir_for_slug(slug)
    up_remote = cfg.get("upstream_remote", "origin")
    base_branch = cfg.get("base_branch", "main")
    up_ref = f"{up_remote}/{base_branch}"

    async with git_lock:
        fres = await run_cmd(
            ["git", "-C", MAIN_REPO, "fetch", "--no-recurse-submodules", up_remote, base_branch],
            timeout=90,
        )
        if fres.returncode != 0:
            raise RuntimeError(f"git fetch {up_ref} failed: {fres.stderr.strip()[:200]}")

        await run_cmd(["git", "-C", MAIN_REPO, "worktree", "prune"], timeout=30)
        holder = await find_web_worktree_for_branch(slug)
        if holder:
            await run_cmd(["git", "-C", holder, "checkout", "--detach", "HEAD"], timeout=30)

        if os.path.isdir(wt):
            clean_res = await run_cmd(["git", "-C", wt, "reset", "--hard", "HEAD"], timeout=30)
            if clean_res.returncode != 0:
                raise RuntimeError(f"git reset in {wt} failed: {clean_res.stderr.strip()[:200]}")
            await run_cmd(["git", "-C", wt, "clean", "-fd", "-e", "node_modules", "-e", "vendor"], timeout=60)
            co = await run_cmd(["git", "-C", wt, "checkout", "-B", slug, up_ref], timeout=45)
            if co.returncode != 0:
                raise RuntimeError(f"git checkout -B {slug} in {wt} failed: {co.stderr.strip()[:200]}")
        else:
            wres = await run_cmd(
                ["git", "-C", MAIN_REPO, "worktree", "add", "-B", slug, wt, up_ref],
                timeout=90,
            )
            if wres.returncode != 0:
                raise RuntimeError(f"git worktree add {wt} failed: {wres.stderr.strip()[:240]}")

        with open(os.path.join(wt, ".slice-active"), "w", encoding="utf-8", newline="\n") as af:
            af.write(f"{slug} {utc_now()}\n")

    async with _get_npm_setup_lock():
        if not os.path.isfile(os.path.join(wt, "node_modules", ".package-lock.json")):
            log(f"[{slug}] Installing npm dependencies in {wt}...")
            nres = await run_bash(
                f"cd '{wt}' && bash '{WEB_SLOT_SH}' npm ci --prefer-offline --no-audit --no-fund --ignore-scripts",
                timeout=900,
            )
            if nres.returncode != 0:
                combined = ((nres.stdout or "") + "\n" + (nres.stderr or "")).strip()
                raise RuntimeError(f"npm ci failed in {wt}: {combined[-400:]}")

    proto_probe = os.path.join(
        wt, "vendor", "cockatrice", "libcockatrice_protocol", "libcockatrice", "protocol", "pb", "serverinfo_card.proto"
    )
    if not os.path.isfile(proto_probe):
        log(f"[{slug}] Initializing sparse vendor/cockatrice submodule in {wt}...")
        sres = await run_cmd(
            ["git", "-C", wt, "submodule", "update", "--init", "--reference", COCKATRICE_REF_REPO, "vendor/cockatrice"],
            timeout=180,
        )
        if sres.returncode != 0:
            sres = await run_cmd(
                ["git", "-C", wt, "submodule", "update", "--init", "vendor/cockatrice"],
                timeout=180,
            )
        if sres.returncode != 0:
            raise RuntimeError(f"submodule update failed in {wt}: {sres.stderr.strip()[:240]}")

        sp = await run_cmd(
            ["git", "-C", os.path.join(wt, "vendor", "cockatrice"), "sparse-checkout", "set", "--no-cone", "libcockatrice_protocol/"],
            timeout=90,
        )
        if sp.returncode != 0:
            raise RuntimeError(f"sparse-checkout failed in {wt}: {sp.stderr.strip()[:200]}")

        if not os.path.isfile(proto_probe):
            raise RuntimeError(f"Expected proto missing after submodule init: {proto_probe}")

    sock_dist = os.path.join(wt, "packages", "sockatrice", "dist", "index.js")
    data_dist = os.path.join(wt, "packages", "datatrice", "dist", "index.js")
    if not (os.path.isfile(sock_dist) and os.path.isfile(data_dist)):
        log(f"[{slug}] Building @autotrice/sockatrice and @autotrice/data in {wt}...")
        bres = await run_bash(
            f"cd '{wt}' && bash '{WEB_SLOT_SH}' npm run -w @autotrice/sockatrice build && "
            f"bash '{WEB_SLOT_SH}' npm run -w @autotrice/data build",
            timeout=360,
        )
        if bres.returncode != 0:
            raise RuntimeError(f"Library build failed in {wt}: {(bres.stderr or bres.stdout).strip()[-350:]}")

    return wt


# ---------------------------------------------------------------------------
# GitHub & CI helpers
# ---------------------------------------------------------------------------


async def list_prs(repo: str, state_filter: str = "open", limit: int = 40) -> list[dict[str, Any]]:
    fields = (
        "number,title,isDraft,headRefName,headRefOid,baseRefName,mergeable,"
        "mergeStateStatus,reviewDecision,url"
    )
    try:
        res = await run_cmd(
            ["gh", "pr", "list", "-R", repo, "--state", state_filter, "--limit", str(limit), "--json", fields],
            timeout=60,
        )
    except Exception as exc:  # a slow gh must never take the runner down
        log(f"[warn] gh pr list ({state_filter}) failed: {exc}")
        return []
    if res.returncode != 0:
        log(f"[warn] gh pr list ({state_filter}) failed: {res.stderr.strip()[:200]}")
        return []
    raw = res.stdout.lstrip("\ufeff").strip()
    return json.loads(raw) if raw else []


async def get_pr_details(repo: str, num: int) -> dict[str, Any]:
    fields = (
        "number,title,body,isDraft,headRefName,headRefOid,baseRefName,mergeable,"
        "mergeStateStatus,reviewDecision,files,statusCheckRollup,url"
    )
    vres, cres = await asyncio.gather(
        run_cmd(["gh", "pr", "view", str(num), "-R", repo, "--json", fields], timeout=60),
        run_cmd(["gh", "api", f"repos/{repo}/pulls/{num}/commits"], timeout=60),
    )
    data: dict[str, Any] = {}
    if vres.returncode == 0:
        raw = vres.stdout.lstrip("\ufeff").strip()
        if raw:
            data = json.loads(raw)
    if cres.returncode == 0:
        craw = cres.stdout.lstrip("\ufeff").strip()
        if craw:
            commits_raw = json.loads(craw)
            data["commits"] = [
                {
                    "oid": c.get("sha", ""),
                    "message": (c.get("commit") or {}).get("message", ""),
                }
                for c in commits_raw
            ]
    return data


def classify_ci(checks: list[dict[str, Any]] | None) -> tuple[str, list[str]]:
    """Return (GREEN | PENDING | FAIL | NONE, failed_names)."""
    if not checks:
        return ("NONE", [])
    fails: list[str] = []
    pending = 0
    for c in checks:
        if "status" in c:
            if c.get("status") != "COMPLETED":
                pending += 1
            else:
                concl = (c.get("conclusion") or "").upper()
                if concl in ("FAILURE", "ERROR", "TIMED_OUT", "ACTION_REQUIRED", "CANCELLED"):
                    fails.append(c.get("name") or "check")
        else:
            st = (c.get("state") or "").upper()
            if st in ("PENDING", "EXPECTED"):
                pending += 1
            elif st in ("FAILURE", "ERROR"):
                fails.append(c.get("context") or "status")
    if fails:
        return ("FAIL", fails)
    if pending > 0:
        return ("PENDING", [])
    return ("GREEN", [])


async def rerun_failed_ci(repo: str, head_sha: str) -> bool:
    res = await run_cmd(
        [
            "gh",
            "run",
            "list",
            "-R",
            repo,
            "--commit",
            head_sha,
            "--limit",
            "5",
            "--json",
            "databaseId,status,conclusion",
        ],
        timeout=45,
    )
    if res.returncode != 0:
        return False
    runs = json.loads(res.stdout.lstrip("\ufeff").strip() or "[]")
    reran = False
    for r in runs:
        if r.get("status") == "completed" and (r.get("conclusion") or "").lower() in ("failure", "timed_out", "cancelled"):
            rid = str(r.get("databaseId"))
            rr = await run_cmd(["gh", "run", "rerun", rid, "-R", repo, "--failed"], timeout=45)
            if rr.returncode == 0:
                reran = True
    return reran


def check_web_pr_hygiene(
    pr: dict[str, Any],
    diff_text: str,
    item: dict[str, Any] | None,
    *,
    base_branch: str = "main",
) -> tuple[bool, list[str]]:
    """Deterministic hygiene audit for Webatrice PRs (0 LLM)."""
    problems: list[str] = []
    pr_files = [(f.get("path") or "").replace("\\", "/") for f in (pr.get("files") or [])]
    vendor_allowed = bool(item and item.get("vendor_touched"))

    for p in pr_files:
        if os.path.basename(p) in (".slice-active", ".flash-pack.md", ".slice-pack.md"):
            problems.append(f"Forbidden tracked marker file: {p}")
        if (p == "vendor/cockatrice" or p.startswith("vendor/cockatrice/")) and not vendor_allowed:
            problems.append(f"Unexpected vendor/cockatrice submodule change: {p}")
        if p == "packages/webatrice/public/version.txt":
            problems.append("Generated build artifact packages/webatrice/public/version.txt must not be committed")

    if pr.get("baseRefName") != base_branch:
        problems.append(f"Wrong base branch {pr.get('baseRefName')} (expected {base_branch})")

    body = pr.get("body") or ""
    if ATTRIB_RE.search(body):
        problems.append("PR body contains forbidden attribution line (Co-Authored-By / Generated with)")

    for cm in pr.get("commits") or []:
        msg = cm.get("message") or ((cm.get("messageHeadline") or "") + "\n" + (cm.get("messageBody") or ""))
        if ATTRIB_RE.search(msg):
            problems.append(f"Commit {str(cm.get('oid', ''))[:8]} contains forbidden attribution line")

    if not diff_text.strip():
        problems.append("PR diff is empty")

    return (len(problems) == 0, problems)


# ---------------------------------------------------------------------------
# Status dashboard renderer
# ---------------------------------------------------------------------------


def write_status_md(
    queue: dict[str, Any],
    state: dict[str, Any],
    open_prs: list[dict[str, Any]],
    running_slugs: set[str],
    *,
    gateway: ModelGateway | None = None,
) -> None:
    items_by_slug = {it["slug"]: it for it in queue.get("items", [])}
    slices_state = state.get("slices", {})
    prs_state = state.get("prs", {})
    tel = state.get("telemetry", {})

    merged_list = state.get("merged_prs", [])
    quarantined_slices = [(s, d) for s, d in slices_state.items() if d.get("status") == "quarantined"]
    quarantined_prs = [(p, d) for p, d in prs_state.items() if d.get("status") == "quarantined"]
    done_slices = [s for s, d in slices_state.items() if d.get("status") == "done"]

    backend_tag = gateway.backend if gateway else str(queue.get("config", {}).get("backend") or "opencode")
    quota_note = f" (PAUSED {gateway.quota_remaining_sec()}s: {gateway.quota_reason})" if gateway and gateway.in_quota_cooldown() else ""
    lines = [
        f"# Webatrice Orchestrator Status ({backend_tag})",
        f"- **Updated (UTC):** {utc_now()}",
        f"- **Repo:** `{queue.get('config', {}).get('repo', _cfg.REPO_WEB)}` (base `{queue.get('config', {}).get('base_branch', 'main')}`)",
        f"- **Free RAM:** {get_free_ram_gb():.2f} GB | **Active web worktrees:** {count_active_web_worktrees()} | **Runner workers:** {len(running_slugs)}",
        f"- **Telemetry:** cost_eq=${tel.get('total_cost_usd', 0.0):.2f} | OC={tel.get('opencode_calls', 0)} (in={tel.get('opencode_input_tokens', 0):,}, out={tel.get('opencode_output_tokens', 0):,}) | Haiku={tel.get('haiku_calls', 0)} | Sonnet={tel.get('sonnet_calls', 0)} | AG={tel.get('antigravity_calls', 0)} | Quota pauses={tel.get('quota_pauses', 0)}",
        f"- **Stop switch (`{os.path.basename(STOP_FILE_PATH)}`):** {'ACTIVE' if os.path.isfile(STOP_FILE_PATH) else 'off'}{quota_note}",
        f"- **Merged PRs this run:** {len(merged_list)} | **Slices Done:** {len(done_slices)} | **Quarantined:** {len(quarantined_slices)} slice(s), {len(quarantined_prs)} PR(s)",
        "",
        "## Merged PRs",
    ]
    if merged_list:
        for m in merged_list[-30:]:
            lines.append(f"- **PR #{m['pr']}** (`{m.get('branch', '')}`) — {m.get('title', '')} @ `{m.get('sha', '')[:9]}` ({m.get('ts', '')})")
    else:
        lines.append("- (none yet)")

    lines.extend(["", "## Running Now"])
    if running_slugs:
        for s in sorted(running_slugs):
            it = items_by_slug.get(s) or {}
            lines.append(f"- `{s}`: {it.get('title', '')}")
    else:
        lines.append("- (none in runner)")

    lines.extend(["", "## Open Queue PRs Being Tracked"])
    if open_prs:
        for pr in open_prs:
            num = str(pr["number"])
            ci_st, fails = classify_ci(pr.get("statusCheckRollup"))
            pinfo = prs_state.get(num, {})
            note = pinfo.get("note", "")
            lines.append(
                f"- **PR #{num}** `{pr.get('headRefName')}` | CI={ci_st}{('(' + ','.join(fails) + ')') if fails else ''} "
                f"| mergeable={pr.get('mergeable')} | state={pinfo.get('status', 'watching')} {note}"
            )
    else:
        lines.append("- (no open queue PRs)")

    lines.extend(["", "## Quarantined / Needs Review"])
    if not quarantined_slices and not quarantined_prs:
        lines.append("- (none)")
    for s, d in quarantined_slices:
        lines.append(
            f"- **Slice `{s}`**: {d.get('reason', 'unknown')} | PR={d.get('pr', 'none')} | cid=`{d.get('cid', '')}`"
        )
    for p, d in quarantined_prs:
        lines.append(
            f"- **PR #{p}** (`{d.get('branch', '')}`): {d.get('reason', 'unknown')} | cid=`{d.get('reviewer_cid', d.get('fixer_cid', ''))}`"
        )

    lines.extend(["", "## Queue Overview"])
    for it in queue.get("items", []):
        s = it["slug"]
        st = slices_state.get(s, {}).get("status", "pending")
        deps = ", ".join(it.get("depends_on", [])) or "-"
        pr_tag = f" PR#{slices_state[s]['pr']}" if slices_state.get(s, {}).get("pr") else ""
        lines.append(f"- `[{st}]` (P{it.get('priority', 1)}) `{s}`{pr_tag} — deps: {deps}")

    with open(STATUS_MD_PATH, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# Agent schemas, review, and PR fix / conflict helpers
# ---------------------------------------------------------------------------


REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["APPROVE", "REQUEST_CHANGES", "ESCALATE"]},
        "risk": {"type": "string", "enum": ["low", "medium", "high"]},
        "plan_conformance": {"type": "boolean"},
        "issues": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["verdict", "risk", "plan_conformance", "issues", "summary"],
}

WORKER_SCHEMA = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": ["pr_opened", "needs_fix", "blocked"]},
        "pr_number": {"type": "integer"},
        "head_sha": {"type": "string"},
        "tests_passed": {"type": "string"},
        "summary": {"type": "string"},
        "blocker": {"type": "string"},
    },
    "required": ["status", "summary"],
}

FIX_SCHEMA = {
    "type": "object",
    "properties": {
        "fixed": {"type": "boolean"},
        "head_sha": {"type": "string"},
        "summary": {"type": "string"},
    },
    "required": ["fixed", "summary"],
}


def build_verify_commands_text(wt: str, item: dict[str, Any] | None) -> str:
    sock_touched = bool(item and item.get("sockatrice_touched"))
    data_touched = bool(item and item.get("datatrice_touched"))
    i18n_touched = bool(item and item.get("i18n_touched"))
    specs = list((item or {}).get("vitest_specs") or [])
    files = list((item or {}).get("files") or [])

    web_specs: list[str] = []
    for sp in specs:
        s = sp.strip()
        if s.startswith("packages/webatrice/"):
            s = s[len("packages/webatrice/") :]
        if not s.startswith("packages/datatrice/") and not s.startswith("packages/sockatrice/"):
            if s not in web_specs:
                web_specs.append(s)

    if any(str(f).endswith((".tsx", ".css")) for f in files):
        guard = "src/styles/board-motion-guard.spec.ts"
        if guard not in web_specs:
            web_specs.append(guard)

    spec_args = " ".join(web_specs) if web_specs else "src/features/game/components src/styles/board-motion-guard.spec.ts"

    steps: list[str] = []
    if sock_touched:
        steps.append(
            f"& '{BASH_BIN}' -c \"cd '{wt}' && bash '{WEB_SLOT_SH}' npm run -w @autotrice/sockatrice build && "
            f"bash '{WEB_SLOT_SH}' npm run -w @autotrice/sockatrice lint && "
            f"bash '{WEB_SLOT_SH}' npm run -w @autotrice/sockatrice typecheck && "
            f"bash '{WEB_SLOT_SH}' npm run -w @autotrice/sockatrice test\""
        )
    if data_touched:
        steps.append(
            f"& '{BASH_BIN}' -c \"cd '{wt}' && bash '{WEB_SLOT_SH}' npm run -w @autotrice/data build && "
            f"bash '{WEB_SLOT_SH}' npm run -w @autotrice/data lint && "
            f"bash '{WEB_SLOT_SH}' npm run -w @autotrice/data typecheck && "
            f"bash '{WEB_SLOT_SH}' npm run -w @autotrice/data test\""
        )
    if i18n_touched:
        steps.append(
            f"& '{BASH_BIN}' -c \"cd '{wt}' && bash '{WEB_SLOT_SH}' npm run -w @autotrice/web translate && "
            f"bash '{WEB_SLOT_SH}' npm run -w @autotrice/web i18n:check\""
        )
    steps.append(
        f"& '{BASH_BIN}' -c \"cd '{wt}' && bash '{WEB_SLOT_SH}' npm run check:path-case && "
        f"bash '{WEB_SLOT_SH}' npm run -w @autotrice/web lint && "
        f"bash '{WEB_SLOT_SH}' npm run -w @autotrice/web typecheck && "
        f"bash '{WEB_SLOT_SH}' npm run -w @autotrice/web test -- {spec_args} --maxWorkers=3\""
    )
    return "\n".join(f"  {cmd}" for cmd in steps)


def split_diff_non_test_first(diff_text: str) -> tuple[str, str]:
    non_test: list[str] = []
    tests: list[str] = []
    for chunk in re.split(r"(?=^diff --git )", diff_text, flags=re.M):
        if not chunk:
            continue
        first_line = chunk.splitlines()[0] if chunk else ""
        if re.search(r"\.spec\.tsx?\b", first_line):
            tests.append(chunk)
        else:
            non_test.append(chunk)
    return ("".join(non_test), "".join(tests))


async def review_web_pr(
    repo: str,
    pr: dict[str, Any],
    diff_text: str,
    item: dict[str, Any] | None,
    extra_files: list[str],
    model: str,
    timeout_sec: int,
    *,
    gateway: ModelGateway | None = None,
) -> tuple[dict[str, Any], str, bool]:
    num = pr["number"]
    os.makedirs(SCRATCH_DIR, exist_ok=True)
    diff_file = os.path.join(SCRATCH_DIR, f"web-pr-{num}-diff.patch")
    with open(diff_file, "w", encoding="utf-8", newline="\n") as f:
        f.write(diff_text)

    non_test_diff, test_diff = split_diff_non_test_first(diff_text)
    prioritized_diff = non_test_diff + ("\n" + test_diff if test_diff else "")
    truncated_note = ""
    if len(prioritized_diff) > 36000:
        prioritized_diff = prioritized_diff[:36000]
        truncated_note = (
            f"\n[Prompt diff truncated at 36KB. Read `{norm_path(diff_file)}` with your file-read tool to inspect the rest.]\n"
        )

    spec_block = f"Planned Spec ({item['slug']}):\n{item.get('spec', '')}\n" if item else ""
    extra_block = (
        f"\nWARNING — Files modified outside expected list: {', '.join(extra_files)}\n"
        "Verify whether each extra file is strictly necessary.\n"
        if extra_files
        else ""
    )

    prompt = (
        f"You are an independent strict code & plan-conformance reviewer for `{repo}` PR #{num}.\n"
        f"PR Title: {pr.get('title')}\n"
        f"Branch: {pr.get('headRefName')} @ {pr.get('headRefOid')}\n"
        f"Repo CI Note: `{repo}` only runs `No agent attribution` (plus Cloudflare Pages) on PRs; `Web Tests` runs on `master` pushes, so absent `Web Tests` check on the PR is expected and NOT an issue.\n\n"
        f"{spec_block}"
        f"{extra_block}\n"
        "Review Checklist (FAIL-CLOSED, PURE STATIC REVIEW — FAST):\n"
        "- DO NOT run npm, vitest, eslint, or git commands. Inspect the diff below (and read remaining lines from the scratch diff file if truncated), then return the required JSON result promptly.\n"
        "1. Correctness & protocol alignment: no card-name branches, proper React hooks/cleanup, `!== undefined` on numeric IDs (never truthiness on 0), proper `board-motion` class if transitions/animations were added.\n"
        "2. Plan conformance: implements everything in Planned Spec, no scope creep, no unrelated refactors.\n"
        "3. Tests & i18n: unit/component tests cover the behavior and edge cases; if `.i18n.json` changed, `src/i18n-default.json` is updated cleanly.\n"
        "4. Repo hygiene: no unintended `vendor/cockatrice` changes, no `.slice-active`, no `public/version.txt`, no attribution lines.\n\n"
        "Return JSON matching REVIEW_SCHEMA:\n"
        "- verdict='APPROVE' ONLY if plan_conformance=true, risk!='high', and issues=[] (empty).\n"
        "- verdict='REQUEST_CHANGES' for clear fixable bugs, missing tests, stale i18n-default.json, or minor scope issues.\n"
        "- verdict='ESCALATE' ONLY for genuine design mismatches or ambiguous requirements (never escalate merely for absent Web Tests CI check on PR).\n"
        "Do NOT edit files or merge the PR.\n\n"
        f"PR Diff (non-test code first):\n```diff\n{prioritized_diff}\n```{truncated_note}"
    )

    gw = gateway or ModelGateway(
        requested_backend="opencode",
        cfg={"reviewer_model": model},
        state={},
        ag_agent_fn=globals().get("agent"),
        log_fn=log,
    )
    reviewer = gw.create_session(
        "review",
        system_prompt="You are an independent strict code and plan-conformance reviewer for Webatrice pull requests. Perform pure static diff review without running shell commands and return the required JSON.",
        role_label=f"Review Web PR #{num}",
        schema=REVIEW_SCHEMA,
        cwd=PROJECTS_DIR,
        item=item,
        model_override=model,
    )
    try:
        res = await reviewer(prompt, timeout_sec=timeout_sec)
        return (res, reviewer.conversation_id or "", False)
    except QuotaExhaustedError:
        raise
    except Exception as exc:
        return (
            {
                "verdict": "ESCALATE",
                "risk": "high",
                "plan_conformance": False,
                "issues": [f"Reviewer transient error/timeout: {exc}"],
                "summary": "Reviewer timeout/error",
            },
            reviewer.conversation_id or "",
            True,
        )


async def run_web_pr_fix_agent(
    cfg: dict[str, Any],
    pr: dict[str, Any],
    item: dict[str, Any] | None,
    reason: str,
    details: str,
    model: str,
    timeout_sec: int,
    *,
    is_conflict: bool = False,
    state: dict[str, Any],
    gateway: ModelGateway,
    git_lock: asyncio.Lock,
) -> tuple[dict[str, Any], str]:
    num = pr["number"]
    branch = pr["headRefName"]
    fork_remote = cfg.get("fork_remote", "origin")
    up_remote = cfg.get("upstream_remote", "origin")
    base_branch = cfg.get("base_branch", "main")

    recorded_wt = (state.get("slices") or {}).get(branch, {}).get("worktree")
    wt = await find_web_worktree_for_branch(branch) or (recorded_wt if recorded_wt and os.path.isdir(recorded_wt) else "") or worktree_dir_for_slug(branch)
    await detach_web_worktree_for_branch(branch, git_lock)
    if not os.path.isdir(wt):
        wt = await prepare_web_worktree(branch, cfg, git_lock)
    else:
        with open(os.path.join(wt, ".slice-active"), "w", encoding="utf-8", newline="\n") as af:
            af.write(f"prfix-{num} {utc_now()}\n")

    try:
        fres = await run_cmd(["git", "-C", wt, "fetch", "--no-recurse-submodules", fork_remote, branch], timeout=60)
        if fres.returncode != 0:
            return ({"fixed": False, "summary": f"git fetch {fork_remote}/{branch} failed"}, "")
        chk = await run_cmd(["git", "-C", wt, "checkout", "-B", branch, f"{fork_remote}/{branch}"], timeout=45)
        if chk.returncode != 0:
            return ({"fixed": False, "summary": f"git checkout {branch} failed: {chk.stderr.strip()[:160]}"}, "")

        verify_cmds = build_verify_commands_text(wt, item)
        if is_conflict:
            task = (
                f"Resolve merge conflicts for Webatrice PR #{num} (branch `{branch}`) in worktree `{wt}`.\n"
                f"Shell note: this shell is Windows PowerShell 5.1; wrap bash commands using `& '{BASH_BIN}' -c \"...\"`.\n\n"
                "Steps:\n"
                f"1. Run `git -C '{wt}' fetch --no-recurse-submodules {up_remote} {base_branch}` and `git -C '{wt}' merge {up_remote}/{base_branch}`.\n"
                "2. Resolve all conflicts cleanly. If `packages/webatrice/src/i18n-default.json` conflicts, resolve `*.i18n.json` first and regenerate via `npm run -w @autotrice/web translate`.\n"
                "3. Run full verification via `web-slot.sh`:\n"
                f"{verify_cmds}\n"
                "4. Ensure `git status --short` has NO `.slice-active`, NO unintended `vendor/cockatrice` diff, and NO `public/version.txt`.\n"
                f"5. Commit (NO Co-Authored-By / Generated with) and `git -C '{wt}' push {fork_remote} {branch}` (never force-push).\n"
                "6. Return JSON with fixed=true and the new head_sha. Do NOT merge the PR."
            )
        else:
            task = (
                f"Fix review/hygiene/CI issues on Webatrice PR #{num} (branch `{branch}`) in worktree `{wt}`.\n"
                f"Shell note: this shell is Windows PowerShell 5.1; wrap bash commands using `& '{BASH_BIN}' -c \"...\"`.\n"
                f"Reason: {reason}\n"
                f"Details:\n{details[:8000]}\n\n"
                "Steps:\n"
                "1. Fix the exact reported issues cleanly without expanding scope, and add/update tests if requested.\n"
                "2. Run full verification via `web-slot.sh`:\n"
                f"{verify_cmds}\n"
                "3. Ensure `git status --short` has NO `.slice-active`, NO unintended `vendor/cockatrice` diff, and NO `public/version.txt`.\n"
                f"4. Commit (LF endings, NO Co-Authored-By / Generated with) and `git -C '{wt}' push {fork_remote} {branch}`.\n"
                "5. Return JSON with fixed=true and the new head_sha. Do NOT merge the PR."
            )

        fixer = gateway.create_session(
            "pr_conflict" if is_conflict else "pr_fix",
            system_prompt="You are an autonomous Webatrice PR fixer. Resolve only the reported conflict, hygiene, CI, or review issues cleanly, verify via web-slot.sh, push without force-pushing, and return the required JSON.",
            role_label=f"Fix Web PR #{num} ({'rebase' if is_conflict else 'fix'})",
            schema=FIX_SCHEMA,
            cwd=wt,
            item=item,
            wt=wt,
            slug=f"prfix-{num}",
            model_override=model,
        )
        res = await fixer(task, timeout_sec=timeout_sec)
        return (res, fixer.conversation_id or "")
    except QuotaExhaustedError:
        raise
    except Exception as exc:
        return ({"fixed": False, "summary": f"PR fix agent failed: {exc}"}, "")
    finally:
        await release_web_worktree(wt)


# ---------------------------------------------------------------------------
# PR Drain Pass (serialized merges across queue branches)
# ---------------------------------------------------------------------------


def filter_queue_prs(
    open_prs: list[dict[str, Any]],
    queue: dict[str, Any],
    *,
    drain_all: bool = False,
) -> list[dict[str, Any]]:
    if drain_all:
        return open_prs
    slugs = {it["slug"] for it in queue.get("items", [])}
    return [pr for pr in open_prs if pr.get("headRefName") in slugs]


async def drain_open_prs(
    queue: dict[str, Any],
    state: dict[str, Any],
    drain_lock: asyncio.Lock,
    git_lock: asyncio.Lock,
    queue_path: str = DEFAULT_QUEUE_PATH,
    *,
    gateway: ModelGateway | None = None,
    drain_all: bool = False,
) -> list[dict[str, Any]]:
    async with drain_lock:
        cfg = queue["config"]
        repo = cfg["repo"]
        up_remote = cfg.get("upstream_remote", "origin")
        base_branch = cfg.get("base_branch", "main")
        all_open = await list_prs(repo, "open", limit=60)
        open_prs = filter_queue_prs(all_open, queue, drain_all=drain_all)
        if not open_prs:
            return []

        gw = gateway or ModelGateway(
            requested_backend="opencode",
            cfg=cfg,
            state=state,
            ag_agent_fn=globals().get("agent"),
            log_fn=log,
        )
        if gw.in_quota_cooldown():
            return open_prs

        conflict_model = gw.resolve_role("pr_conflict")["model"]
        fix_model = gw.resolve_role("pr_fix")["model"]
        review_model = gw.resolve_role("review")["model"]

        items_by_slug = {it["slug"]: it for it in queue.get("items", [])}
        prs_state = state["prs"]

        for pr_summary in open_prs:
            if pr_summary.get("isDraft"):
                continue
            num = pr_summary["number"]
            pr = await get_pr_details(repo, num)
            if not pr:
                pr = pr_summary
            snum = str(num)
            branch = pr.get("headRefName") or ""
            head_sha = pr.get("headRefOid") or ""
            mergeable = (pr.get("mergeable") or "UNKNOWN").upper()
            ci_status, ci_fails = classify_ci(pr.get("statusCheckRollup"))
            item = items_by_slug.get(branch)

            rec = prs_state.setdefault(
                snum,
                {
                    "branch": branch,
                    "title": pr.get("title", ""),
                    "status": "watching",
                    "fix_turns": 0,
                    "conflict_turns": 0,
                    "ci_reruns": {},
                    "reviewed_sha": "",
                },
            )
            rec["branch"] = branch
            rec["title"] = pr.get("title", "")

            if rec.get("status") == "quarantined" and rec.get("quarantined_sha") == head_sha:
                continue
            if rec.get("status") == "quarantined" and rec.get("quarantined_sha") != head_sha:
                rec["status"] = "watching"

            if branch in state["slices"]:
                state["slices"][branch]["pr"] = num

            if mergeable == "CONFLICTING":
                if rec.get("conflict_turns", 0) < 2:
                    log(f"[drain] PR #{num} ({branch}) CONFLICTING — merging {base_branch} ({conflict_model})")
                    rec["conflict_turns"] = rec.get("conflict_turns", 0) + 1
                    rec["status"] = "rebasing"
                    save_state(state)
                    try:
                        fres, fcid = await run_web_pr_fix_agent(
                            cfg,
                            pr,
                            item,
                            f"Merge conflict with {base_branch}",
                            "",
                            conflict_model,
                            cfg.get("fix_timeout_sec", 1800),
                            is_conflict=True,
                            state=state,
                            gateway=gw,
                            git_lock=git_lock,
                        )
                    except QuotaExhaustedError as qexc:
                        gw.mark_quota_hit(str(qexc))
                        rec["conflict_turns"] = max(0, rec.get("conflict_turns", 1) - 1)
                        rec["status"] = "watching"
                        rec["note"] = "paused on quota"
                        save_state(state)
                        break
                    rec["fixer_cid"] = fcid
                    rec["note"] = fres.get("summary", "")[:120]
                    rec["status"] = "watching" if fres.get("fixed") else "quarantined"
                    if not fres.get("fixed"):
                        rec["quarantined_sha"] = head_sha
                        rec["reason"] = f"Conflict rebase failed: {fres.get('summary', '')}"
                    save_state(state)
                else:
                    rec["status"] = "quarantined"
                    rec["quarantined_sha"] = head_sha
                    rec["reason"] = "Merge conflict persisted after 2 rebase attempts"
                    save_state(state)
                continue

            if ci_status == "PENDING":
                rec["status"] = "ci_pending"
                rec["note"] = "waiting on CI"
                continue

            if ci_status == "FAIL":
                reruns_for_sha = rec.setdefault("ci_reruns", {}).get(head_sha, 0)
                if reruns_for_sha < int(cfg.get("max_ci_reruns", 1)):
                    log(f"[drain] PR #{num} CI failed ({','.join(ci_fails)}) — triggering 1 flake rerun")
                    if await rerun_failed_ci(repo, head_sha):
                        rec["ci_reruns"][head_sha] = reruns_for_sha + 1
                        rec["status"] = "ci_rerun"
                        rec["note"] = "rerun triggered"
                        save_state(state)
                        continue
                if rec.get("fix_turns", 0) < cfg["max_fix_turns"]:
                    rec["fix_turns"] = rec.get("fix_turns", 0) + 1
                    rec["status"] = "fixing_ci"
                    save_state(state)
                    try:
                        fres, fcid = await run_web_pr_fix_agent(
                            cfg,
                            pr,
                            item,
                            f"CI checks failed: {', '.join(ci_fails)}",
                            f"Failed checks: {', '.join(ci_fails)}. Inspect locally via web-slot.sh.",
                            fix_model,
                            cfg.get("fix_timeout_sec", 1800),
                            state=state,
                            gateway=gw,
                            git_lock=git_lock,
                        )
                    except QuotaExhaustedError as qexc:
                        gw.mark_quota_hit(str(qexc))
                        rec["fix_turns"] = max(0, rec.get("fix_turns", 1) - 1)
                        rec["status"] = "watching"
                        rec["note"] = "paused on quota"
                        save_state(state)
                        break
                    rec["fixer_cid"] = fcid
                    rec["note"] = fres.get("summary", "")[:120]
                    if fres.get("fixed"):
                        rec["status"] = "watching"
                    else:
                        rec["status"] = "quarantined"
                        rec["quarantined_sha"] = head_sha
                        rec["reason"] = f"CI fix failed: {fres.get('summary', '')}"
                    save_state(state)
                else:
                    rec["status"] = "quarantined"
                    rec["quarantined_sha"] = head_sha
                    rec["reason"] = f"CI failed ({','.join(ci_fails)}) after {rec.get('fix_turns', 0)} fix turns"
                    save_state(state)
                continue

            if ci_status not in ("GREEN", "NONE"):
                rec["note"] = f"waiting (ci={ci_status}, mergeable={mergeable})"
                continue

            if mergeable == "UNKNOWN":
                await asyncio.sleep(4)
                vr = await run_cmd(
                    ["gh", "pr", "view", str(num), "-R", repo, "--json", "mergeable,headRefOid"],
                    timeout=30,
                )
                if vr.returncode == 0:
                    vdata = json.loads(vr.stdout.lstrip("\ufeff") or "{}")
                    mergeable = (vdata.get("mergeable") or "UNKNOWN").upper()
                    head_sha = vdata.get("headRefOid") or head_sha
            if mergeable != "MERGEABLE":
                rec["note"] = f"waiting (ci={ci_status}, mergeable={mergeable})"
                continue

            diff_res = await run_cmd(["gh", "pr", "diff", str(num), "-R", repo], timeout=60)
            diff_text = diff_res.stdout if diff_res.returncode == 0 else ""
            hygiene_ok, hygiene_problems = check_web_pr_hygiene(
                pr, diff_text, item, base_branch=base_branch
            )
            if not hygiene_ok:
                log(f"[drain] PR #{num} failed hygiene: {'; '.join(hygiene_problems)}")
                if rec.get("fix_turns", 0) < cfg["max_fix_turns"]:
                    rec["fix_turns"] = rec.get("fix_turns", 0) + 1
                    try:
                        fres, fcid = await run_web_pr_fix_agent(
                            cfg,
                            pr,
                            item,
                            "PR hygiene audit failed",
                            "\n".join(f"- {p}" for p in hygiene_problems),
                            fix_model,
                            cfg.get("fix_timeout_sec", 1800),
                            state=state,
                            gateway=gw,
                            git_lock=git_lock,
                        )
                    except QuotaExhaustedError as qexc:
                        gw.mark_quota_hit(str(qexc))
                        rec["fix_turns"] = max(0, rec.get("fix_turns", 1) - 1)
                        rec["status"] = "watching"
                        rec["note"] = "paused on quota"
                        save_state(state)
                        break
                    rec["fixer_cid"] = fcid
                    rec["status"] = "watching" if fres.get("fixed") else "quarantined"
                    if not fres.get("fixed"):
                        rec["quarantined_sha"] = head_sha
                        rec["reason"] = f"Hygiene unfixed: {'; '.join(hygiene_problems)[:200]}"
                else:
                    rec["status"] = "quarantined"
                    rec["quarantined_sha"] = head_sha
                    rec["reason"] = f"Hygiene failed: {'; '.join(hygiene_problems)[:200]}"
                save_state(state)
                continue

            ext_rev = await check_external_pr_reviews(repo, num, rec.get("handled_external_ids"), run_cmd)
            if ext_rev.get("ok"):
                if ext_rev.get("isDraft") or ext_rev.get("state") != "OPEN":
                    continue
                if ext_rev.get("headRefOid") and ext_rev["headRefOid"] != head_sha:
                    log(f"[drain] PR #{num} moved HEAD to {ext_rev['headRefOid'][:9]} — deferring")
                    continue
                unaddr = ext_rev.get("unaddressed_ids") or []
                if unaddr:
                    if rec.get("fix_turns", 0) < cfg["max_fix_turns"]:
                        log(f"[drain] PR #{num} ({branch}) has {len(unaddr)} unaddressed external review/comment(s) — dispatching fixer ({fix_model})")
                        rec["fix_turns"] = rec.get("fix_turns", 0) + 1
                        rec["status"] = "fixing_external_review"
                        save_state(state)
                        try:
                            fres, fcid = await run_web_pr_fix_agent(
                                cfg,
                                pr,
                                item,
                                "External GitHub review feedback",
                                ext_rev.get("feedback_text", ""),
                                fix_model,
                                cfg.get("fix_timeout_sec", 1800),
                                state=state,
                                gateway=gw,
                                git_lock=git_lock,
                            )
                        except QuotaExhaustedError as qexc:
                            gw.mark_quota_hit(str(qexc))
                            rec["fix_turns"] = max(0, rec.get("fix_turns", 1) - 1)
                            rec["status"] = "watching"
                            rec["note"] = "paused on quota"
                            save_state(state)
                            break
                        rec["fixer_cid"] = fcid
                        rec["note"] = fres.get("summary", "")[:120]
                        if fres.get("fixed"):
                            handled = list(rec.get("handled_external_ids") or [])
                            for eid in unaddr:
                                if eid not in handled:
                                    handled.append(eid)
                            rec["handled_external_ids"] = handled
                            rec["status"] = "awaiting_rereview" if ext_rev.get("changes_requested") else "watching"
                            rec["rereview_sha"] = head_sha if ext_rev.get("changes_requested") else ""
                            reply = f"Addressed review feedback: {fres.get('summary', '')[:240]}"
                            await run_cmd(["gh", "pr", "comment", str(num), "-R", repo, "--body", reply], timeout=30)
                        else:
                            rec["status"] = "quarantined"
                            rec["quarantined_sha"] = head_sha
                            rec["reason"] = f"External review fix failed: {fres.get('summary', '')}"
                    else:
                        rec["status"] = "quarantined"
                        rec["quarantined_sha"] = head_sha
                        rec["reason"] = f"External review feedback unaddressed after {rec.get('fix_turns', 0)} fix turns"
                    save_state(state)
                    continue
                if ext_rev.get("changes_requested"):
                    if rec.get("status") != "awaiting_rereview":
                        log(f"[drain] PR #{num} ({branch}) has CHANGES_REQUESTED — holding for external re-review")
                    rec["status"] = "awaiting_rereview"
                    rec["rereview_sha"] = head_sha
                    rec["note"] = "awaiting external re-review (CHANGES_REQUESTED)"
                    save_state(state)
                    continue

            pr_files = [(f.get("path") or "").replace("\\", "/") for f in (pr.get("files") or [])]
            extra_files: list[str] = []
            if item:
                allowed = set(item.get("files", []))
                extra_files = [p for p in pr_files if p not in allowed and not re.search(r"\.spec\.tsx?$", p)]

            log(f"[drain] PR #{num} ({branch}) Hygiene PASS — running independent review ({review_model})")
            try:
                review, rcid, is_transient = await review_web_pr(
                    repo,
                    pr,
                    diff_text,
                    item,
                    extra_files,
                    review_model,
                    cfg["review_timeout_sec"],
                    gateway=gw,
                )
            except QuotaExhaustedError as qexc:
                gw.mark_quota_hit(str(qexc))
                rec["note"] = "paused on quota"
                save_state(state)
                break
            rec["reviewer_cid"] = rcid
            if is_transient:
                retries = rec.get("review_retries", 0) + 1
                rec["review_retries"] = retries
                if retries < 2:
                    log(f"[drain] PR #{num} reviewer transient timeout ({retries}/2) — retrying next tick")
                    rec["note"] = "reviewer timeout; retrying next tick"
                    save_state(state)
                    continue

            rec["reviewed_sha"] = head_sha
            verdict = review.get("verdict", "ESCALATE")
            risk = review.get("risk", "high")
            issues = review.get("issues") or []
            conforms = bool(review.get("plan_conformance", False))

            if verdict == "APPROVE" and conforms and risk != "high" and not issues:
                merge_safe, merge_block_why = await verify_pr_merge_safe(repo, num, head_sha, run_cmd)
                if not merge_safe:
                    log(f"[drain] PR #{num} ({branch}) merge aborted: {merge_block_why}")
                    if "CHANGES_REQUESTED" in merge_block_why:
                        rec["status"] = "awaiting_rereview"
                        rec["rereview_sha"] = head_sha
                    rec["note"] = f"merge blocked: {merge_block_why}"[:120]
                    save_state(state)
                    continue
                await detach_web_worktree_for_branch(branch, git_lock)
                mres = await run_cmd(
                    [
                        "gh",
                        "pr",
                        "merge",
                        str(num),
                        "-R",
                        repo,
                        "--squash",
                        "--match-head-commit",
                        head_sha,
                    ],
                    timeout=90,
                )
                if mres.returncode == 0:
                    log(f"[drain] MERGED PR #{num} ({branch}) @ {head_sha[:9]} — {review.get('summary', '')[:120]}")
                    rec["status"] = "merged"
                    rec["note"] = review.get("summary", "")[:120]
                    state["merged_prs"].append(
                        {
                            "pr": num,
                            "branch": branch,
                            "title": pr.get("title", ""),
                            "sha": head_sha,
                            "ts": utc_now(),
                            "reviewer_cid": rcid,
                        }
                    )
                    srec = state["slices"].setdefault(branch, {})
                    srec["status"] = "done"
                    srec.pop("transient_fails", None); srec.pop("pack_fails", None)
                    srec["pr"] = num
                    srec["merged_sha"] = head_sha
                    await release_web_worktree(srec.get("worktree"))

                    async with git_lock:
                        await run_cmd(
                            ["git", "-C", MAIN_REPO, "fetch", "-q", "--no-recurse-submodules", up_remote, base_branch],
                            timeout=60,
                        )
                    append_event("web_pr_merged", {"pr": num, "branch": branch, "sha": head_sha, "reviewer_cid": rcid})
                    save_state(state)
                else:
                    log(f"[drain] gh pr merge #{num} failed: {mres.stderr.strip()[:200]}")
                    rec["note"] = f"merge failed: {mres.stderr.strip()[:120]}"
                    save_state(state)
            elif verdict == "REQUEST_CHANGES" and risk != "high" and rec.get("fix_turns", 0) < cfg["max_fix_turns"]:
                log(f"[drain] PR #{num} REQUEST_CHANGES ({len(issues)} issue(s)) — dispatching fixer ({fix_model})")
                rec["fix_turns"] = rec.get("fix_turns", 0) + 1
                rec["status"] = "fixing_review"
                save_state(state)
                try:
                    fres, fcid = await run_web_pr_fix_agent(
                        cfg,
                        pr,
                        item,
                        "Code review requested changes",
                        "\n".join(f"- {x}" for x in issues) + f"\nSummary: {review.get('summary', '')}",
                        fix_model,
                        cfg.get("fix_timeout_sec", 1800),
                        state=state,
                        gateway=gw,
                        git_lock=git_lock,
                    )
                except QuotaExhaustedError as qexc:
                    gw.mark_quota_hit(str(qexc))
                    rec["fix_turns"] = max(0, rec.get("fix_turns", 1) - 1)
                    rec["status"] = "watching"
                    rec["note"] = "paused on quota"
                    save_state(state)
                    break
                rec["fixer_cid"] = fcid
                rec["note"] = fres.get("summary", "")[:120]
                if fres.get("fixed"):
                    rec["status"] = "watching"
                else:
                    rec["status"] = "quarantined"
                    rec["quarantined_sha"] = head_sha
                    rec["reason"] = f"Review fix failed: {fres.get('summary', '')}"
                save_state(state)
            else:
                reason = f"Review {verdict} (risk={risk}, conforms={conforms}): {'; '.join(issues[:3]) or review.get('summary', '')}"
                log(f"[drain] PR #{num} QUARANTINED: {reason[:180]}")
                rec["status"] = "quarantined"
                rec["quarantined_sha"] = head_sha
                rec["reason"] = reason[:400]
                if branch in state["slices"]:
                    state["slices"][branch]["status"] = "quarantined"
                    state["slices"][branch]["reason"] = rec["reason"]
                append_event("web_pr_quarantined", {"pr": num, "branch": branch, "reason": rec["reason"], "reviewer_cid": rcid})
                save_state(state)

        return filter_queue_prs(await list_prs(repo, "open", limit=60), queue, drain_all=drain_all)


# ---------------------------------------------------------------------------
# Slice Worker Runner
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Transient retry + worker rules hook (reliability 2026-12-20)
# ---------------------------------------------------------------------------

TRANSIENT_MAX_TRIES = 6
WORKER_RULES_PATH = _cfg.WORKER_PROMPT_RULES


def transient_backoff_sec(tries: int) -> int:
    return int(min(600, 30 * (2 ** max(0, tries - 1))))


def worker_prompt_rules() -> str:
    """Extra worker rules maintained in worker-prompt-rules.md (read at each dispatch; absent file = none)."""
    try:
        with open(WORKER_RULES_PATH, encoding="utf-8") as f:
            txt = f.read().strip()
    except OSError:
        return ""
    return ("\n\nADDITIONAL WORKER RULES:\n" + txt) if txt else ""


async def run_web_slice_worker(
    item: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any],
    git_lock: asyncio.Lock,
    *,
    gateway: ModelGateway | None = None,
) -> None:
    slug = item["slug"]
    gw = gateway or ModelGateway(
        requested_backend="opencode",
        cfg=cfg,
        state=state,
        ag_agent_fn=globals().get("agent"),
        log_fn=log,
    )
    worker_spec = gw.resolve_role("worker", item=item)
    srec = state["slices"].setdefault(slug, {"status": "running", "attempts": 0})
    srec["status"] = "running"
    srec["attempts"] = srec.get("attempts", 0) + 1
    srec["started_at"] = utc_now()
    save_state(state)

    wt = worktree_dir_for_slug(slug)
    worker = None
    res: dict[str, Any] = {}
    try:
        wt = await prepare_web_worktree(slug, cfg, git_lock)
        srec["worktree"] = wt
        save_state(state)

        repo = cfg["repo"]
        fork_remote = cfg.get("fork_remote", "origin")
        base_branch = cfg.get("base_branch", "main")
        head_ref = pr_head_ref(cfg, slug)
        verify_cmds = build_verify_commands_text(wt, item)

        spec_doc_note = ""
        if item.get("spec_doc"):
            spec_doc_note = f"Read `{PLANS_DIR}/{item['spec_doc']}` first alongside the target files.\n"

        files_list = "\n".join(f"- `{p}`" for p in item.get("files", []))
        standing = (
            f"You are an autonomous Webatrice UI/client worker implementing `{slug}` in worktree `{wt}` (branch `{slug}`).\n"
            f"Shell note: your shell is Windows PowerShell 5.1 (never use `&&` directly in PowerShell). Wrap ALL npm/npx/vitest/eslint/tsc commands in Git Bash + `web-slot.sh`, e.g.:\n"
            f"  `& '{BASH_BIN}' -c \"cd '{wt}' && bash '{WEB_SLOT_SH}' <cmd>\"`\n"
            "STRICT RULES:\n"
            "- Stay strictly inside the planned scope. Never add card-name branches or modify `vendor/cockatrice` unless the slice explicitly asks for a submodule bump.\n"
            "- NEVER modify or commit `.slice-active` or `packages/webatrice/public/version.txt`.\n"
            "- Web search, web fetch and interactive questions are DISABLED in this run (they cannot be answered and abort the run): never call WebSearch, WebFetch or a question tool; use the local repo, files and shell only.\n"
            "- Batch reads: read several files per step and prefer grep over re-reading; do not re-read a file you already have.\n"
            "- Shell calls running npm/vitest/tsc/eslint through `web-slot.sh` MUST pass `timeout: 600000` (ms) in the shell tool call; the default is too short.\n"
            "- Commit locally after each green test run so progress is never lost.\n"
            "- Keep context small: once your context passes roughly 150k tokens, stop exploring, commit what works, and finish the slice or report status='blocked' with a clear summary.\n"
            "- Any TSX component adding Tailwind `transition-*` / `animate-*` utility classes MUST keep `board-motion` on the animation owner so `board-motion-guard.spec.ts` passes.\n"
            "- If you modify `packages/webatrice/**/*.i18n.json`, regenerate `packages/webatrice/src/i18n-default.json` via `npm run -w @autotrice/web translate` (never hand-edit `i18n-default.json`) and pass `i18n:check`.\n"
            "- Keep LF line endings. NEVER include `Co-Authored-By` or `Generated with` lines in commits or PR bodies. NEVER force-push.\n"
            f"- Push branch `{slug}` to `{fork_remote}` and open a PR against `{repo}` (`gh pr create -R {repo} --base {base_branch} --head {head_ref} ...`). Do NOT merge the PR.\n"
            "- Always end by returning the required structured JSON receipt."
            + worker_prompt_rules()
        )

        worker = gw.create_session(
            "worker",
            system_prompt=standing,
            role_label=f"Web {slug}",
            schema=WORKER_SCHEMA,
            cwd=wt,
            item=item,
            wt=wt,
            slug=slug,
            watch_transcript=True,
        )
        if hasattr(worker, "on_session"):
            def _persist_session(sid: str, lane: Any, _rec: dict[str, Any] = srec) -> None:
                _rec["cid"] = sid
                _rec["lane"] = lane
                save_state(state)
            worker.on_session = _persist_session

        turn1_prompt = (
            f"{spec_doc_note}"
            f"Title: {item.get('title')}\n"
            f"Worktree: `{wt}` (branch `{slug}` branched from `{cfg.get('upstream_remote', 'origin')}/{base_branch}`; `@autotrice/sockatrice` & `@autotrice/data` are pre-built).\n\n"
            f"Target Files:\n{files_list}\n\n"
            f"Spec:\n{item.get('spec', '')}\n\n"
            "Execute:\n"
            "1. Read the target files and existing `.spec.ts`/`.spec.tsx` tests carefully to match repo idioms.\n"
            "2. Implement the changes cleanly and add/update the required tests.\n"
            "3. Run full verification via `web-slot.sh` (in PowerShell via Git Bash):\n"
            f"{verify_cmds}\n"
            f"4. Verify `git -C '{wt}' status --short` shows only intended files (NEVER stage `.slice-active`, unintended `vendor/cockatrice`, or `public/version.txt`), commit with LF line endings and NO attribution lines.\n"
            f"5. Push `{fork_remote} {slug}` and open the PR on `{repo}` targeting `{base_branch}` (`--head {head_ref}`). Do NOT merge.\n"
            "6. Return structured JSON with status='pr_opened', pr_number, head_sha, tests_passed, and summary."
        )

        log(f"[{slug}] Launching {worker_spec['backend']}:{worker_spec['model']} worker in {wt}")
        nudge_kw: dict[str, Any] = {}
        if worker_spec["backend"] == "opencode" and int(cfg.get("nudge_after_sec", 3600)) > 0:
            nudge_kw = {
                "nudge_after_sec": int(cfg.get("nudge_after_sec", 3600)),
                "nudge_prompt": (
                    "TIME CHECK: you have been working about an hour and the hard limit is near. Stop exploring now. "
                    f"Run the verification once, commit (LF only), push `{slug}`, open the PR, and finish. "
                    "If it cannot be done, commit and push what works and report status='blocked' with a precise summary."
                ),
            }
        res = await worker(
            turn1_prompt,
            timeout_sec=cfg["worker_timeout_sec"],
            stall_timeout_sec=int(cfg.get("stall_timeout_sec", 900)),
            wt=wt,
            slug=slug,
            **nudge_kw,
        )
        srec["cid"] = worker.conversation_id or ""
        save_state(state)

        for fix_idx in range(cfg["max_fix_turns"]):
            pr_list = filter_queue_prs(await list_prs(repo, "open", limit=60), {"items": [item]})
            matched_pr = next((p for p in pr_list if p.get("headRefName") == slug), None)

            if res.get("status") == "blocked":
                raise RuntimeError(f"Worker reported blocked: {res.get('blocker') or res.get('summary')}")

            if matched_pr and res.get("status") == "pr_opened":
                detailed_pr = await get_pr_details(repo, matched_pr["number"]) or matched_pr
                diff_res = await run_cmd(["gh", "pr", "diff", str(matched_pr["number"]), "-R", repo], timeout=60)
                hygiene_ok, hygiene_problems = check_web_pr_hygiene(
                    detailed_pr,
                    diff_res.stdout if diff_res.returncode == 0 else "",
                    item,
                    base_branch=base_branch,
                )
                if hygiene_ok:
                    srec["status"] = "pr_open"
                    srec.pop("transient_fails", None); srec.pop("pack_fails", None)
                    srec["pr"] = matched_pr["number"]
                    srec["head_sha"] = matched_pr.get("headRefOid", "")
                    srec["summary"] = res.get("summary", "")[:240]
                    log(f"[{slug}] PR #{matched_pr['number']} opened & hygiene passed!")
                    append_event("web_slice_pr_opened", {"slug": slug, "pr": matched_pr["number"], "cid": srec["cid"]})
                    await release_web_worktree(wt)
                    save_state(state)
                    return
                problems = hygiene_problems
            else:
                problems = []
                if not matched_pr:
                    problems.append(f"No open PR found on `{repo}` with head branch `{slug}`.")
                if res.get("status") != "pr_opened":
                    problems.append(f"Worker returned status={res.get('status')}: {res.get('summary')}")

            log(f"[{slug}] Post-turn check failed — sending fix turn {fix_idx + 1}/{cfg['max_fix_turns']}")
            fix_prompt = (
                "Your previous turn did not finish cleanly:\n"
                + "\n".join(f"- {p}" for p in problems)[:4000]
                + f"\n\nFix these issues in `{wt}`, rerun verification via `web-slot.sh`, commit, push `{fork_remote} {slug}`, ensure PR is open on `{repo}` (`--base {base_branch} --head {head_ref}`), and return structured JSON."
            )
            res = await worker(fix_prompt, timeout_sec=cfg["worker_timeout_sec"])
            srec["cid"] = worker.conversation_id or srec.get("cid", "")
            save_state(state)

        pr_list = filter_queue_prs(await list_prs(repo, "open", limit=60), {"items": [item]})
        matched_pr = next((p for p in pr_list if p.get("headRefName") == slug), None)
        if matched_pr:
            detailed_pr = await get_pr_details(repo, matched_pr["number"]) or matched_pr
            diff_res = await run_cmd(["gh", "pr", "diff", str(matched_pr["number"]), "-R", repo], timeout=60)
            hygiene_ok, _ = check_web_pr_hygiene(
                detailed_pr,
                diff_res.stdout if diff_res.returncode == 0 else "",
                item,
                base_branch=base_branch,
            )
            if hygiene_ok:
                srec["status"] = "pr_open"
                srec.pop("transient_fails", None); srec.pop("pack_fails", None)
                srec["pr"] = matched_pr["number"]
                srec["head_sha"] = matched_pr.get("headRefOid", "")
                srec["summary"] = res.get("summary", "")[:240]
                log(f"[{slug}] PR #{matched_pr['number']} opened after fix turns!")
                append_event("web_slice_pr_opened", {"slug": slug, "pr": matched_pr["number"], "cid": srec["cid"]})
                await release_web_worktree(wt)
                save_state(state)
                return

        raise RuntimeError(
            f"Web slice did not open clean PR after {cfg['max_fix_turns']} fix turns "
            f"(pr={matched_pr['number'] if matched_pr else 'none'}, summary={res.get('summary', '')[:160]})"
        )
    except QuotaExhaustedError as qexc:
        gw.mark_quota_hit(str(qexc))
        srec["status"] = "pending"
        srec["attempts"] = max(0, srec.get("attempts", 1) - 1)
        srec["note"] = "paused on quota"
        await release_web_worktree(wt)
        save_state(state)
    except Exception as exc:
        reason = str(exc)[:400]
        if classify_failure_text(reason) == "transient":
            n = int(srec.get("transient_fails", 0)) + 1
            srec["transient_fails"] = n
            if n < TRANSIENT_MAX_TRIES:
                wait = transient_backoff_sec(n)
                log(f"[{slug}] transient failure (transient_fails {n}/{TRANSIENT_MAX_TRIES}) - retry in {wait}s, no quarantine: {reason[:200]}")
                srec["status"] = "pending"
                srec["attempts"] = max(0, srec.get("attempts", 1) - 1)
                srec["note"] = f"transient: {reason[:160]}"
                srec["retry_after"] = time.time() + wait
                append_event("web_slice_transient_retry", {"slug": slug, "n": n, "reason": reason[:300]})
                await release_web_worktree(wt)
                save_state(state)
                return
        log(f"[{slug}] QUARANTINED: {reason}")
        srec["status"] = "quarantined"
        srec["reason"] = reason
        append_event("web_slice_quarantined", {"slug": slug, "reason": reason, "cid": srec.get("cid", "")})
        await release_web_worktree(wt)
        save_state(state)
    finally:
        if worker is not None:
            del worker


# ---------------------------------------------------------------------------
# Reconcile state with live GitHub PRs
# ---------------------------------------------------------------------------


async def reconcile_state(
    queue: dict[str, Any],
    state: dict[str, Any],
    *,
    drain_all: bool = False,
    clear_orphaned_running: bool = False,
) -> list[dict[str, Any]]:
    cfg = queue["config"]
    repo = cfg["repo"]
    merged_prs = await list_prs(repo, "merged", limit=50)
    open_prs = filter_queue_prs(await list_prs(repo, "open", limit=50), queue, drain_all=drain_all)

    merged_branches = {p.get("headRefName"): p for p in merged_prs if p.get("headRefName")}
    open_branches = {p.get("headRefName"): p for p in open_prs if p.get("headRefName")}

    for it in queue.get("items", []):
        slug = it["slug"]
        srec = state["slices"].setdefault(slug, {"status": "pending"})
        if slug in merged_branches:
            mpr = merged_branches[slug]
            if srec.get("status") != "done":
                srec["status"] = "done"
                srec.pop("transient_fails", None); srec.pop("pack_fails", None)
                srec["pr"] = mpr["number"]
                srec["merged_sha"] = mpr.get("headRefOid", "")
                log(f"[reconcile] `{slug}` already merged via PR #{mpr['number']}")
                await release_web_worktree(srec.get("worktree"))
        elif slug in open_branches:
            if srec.get("status") not in ("done", "quarantined"):
                srec["status"] = "pr_open"
                srec.pop("transient_fails", None); srec.pop("pack_fails", None)
                srec["pr"] = open_branches[slug]["number"]
        elif clear_orphaned_running and srec.get("status") == "running":
            srec["status"] = "pending"
            srec["attempts"] = max(0, int(srec.get("attempts", 1)) - 1)
            log(f"[reconcile] Reset orphaned running slice `{slug}` -> pending")
            await release_web_worktree(srec.get("worktree"))

    save_state(state)
    return open_prs


# ---------------------------------------------------------------------------
# Main scheduler loop & CLI
# ---------------------------------------------------------------------------


def recover_interrupted_work(state: dict[str, Any], *, shared: bool) -> None:
    """A fresh runner has no tasks, so a slice still marked 'running' was interrupted.

    Requeue it and drop its stale .slice-active marker, or the worker cap stays full and the
    slice (and everything depending on it) never runs again. Skipped with --shared-state, where
    another live runner may own the entry.
    """
    if shared:
        return
    worktrees: set[str] = set()
    requeued = 0
    for slug, rec in state["slices"].items():
        if rec.get("status") != "running":
            continue
        rec["status"] = "pending"
        rec.pop("started_at", None)
        if rec.get("worktree"):
            worktrees.add(norm_path(rec["worktree"]))
        requeued += 1
        log(f"[recover] Requeued interrupted slice `{slug}`")
    if requeued:
        save_state(state)
    for marker in glob.glob(f"{PROJECTS_DIR}/webatrice-*/.slice-active"):
        wt = norm_path(os.path.dirname(marker))
        if wt in worktrees:
            try:
                os.remove(marker)
                log(f"[recover] Removed stale .slice-active in {os.path.basename(wt)}")
            except OSError:
                pass


def configure_runtime_paths(
    runtime_args: dict[str, Any],
    effective_backend: str,
) -> None:
    global STATE_PATH, LOG_PATH, STATUS_MD_PATH, STOP_FILE_PATH, CONTROL_FILE_PATH
    shared = bool(runtime_args.get("shared_state", False))
    if shared:
        prefix = "webatrice"
    elif effective_backend == "opencode":
        prefix = "webatrice-runner"
    elif effective_backend == "claude":
        prefix = "webatrice-claude"
    else:
        prefix = "webatrice"
    STATE_PATH = str(runtime_args.get("state_path") or f"{PLANS_DIR}/{prefix}-state.json")
    LOG_PATH = str(runtime_args.get("log_path") or f"{PLANS_DIR}/{prefix}-log.jsonl")
    STATUS_MD_PATH = str(runtime_args.get("status_path") or f"{PLANS_DIR}/{prefix}-status.md")
    STOP_FILE_PATH = str(runtime_args.get("stop_file") or f"{PLANS_DIR}/{prefix}-stop")
    CONTROL_FILE_PATH = str(runtime_args.get("control_file") or f"{PLANS_DIR}/{prefix}-control.json")


def parse_cli_args(argv: list[str] | None = None) -> dict[str, Any]:
    parser = argparse.ArgumentParser(description="Autonomous Webatrice slice orchestrator (SubQ Agent / OpenCode)")
    parser.add_argument("--backend", choices=["opencode", "auto", "claude", "antigravity"], default="opencode")
    parser.add_argument("--model", dest="model", default=DEFAULT_AGENT_MODEL)
    parser.add_argument("--max-workers", dest="max_workers", type=int, default=0)
    parser.add_argument("--queue", dest="queue_path", default=DEFAULT_QUEUE_PATH)
    parser.add_argument("--state", dest="state_path", default="")
    parser.add_argument("--log", dest="log_path", default="")
    parser.add_argument("--status", dest="status_path", default="")
    parser.add_argument("--stop-file", dest="stop_file", default="")
    parser.add_argument("--control-file", dest="control_file", default="")
    parser.add_argument("--shared-state", action="store_true")
    parser.add_argument("--drain-all", action="store_true")
    parser.add_argument("--no-refill", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--drain-only", action="store_true")
    parser.add_argument("--max-slices", type=int, default=0)
    parser.add_argument("--max-hours", type=float, default=0.0)
    return vars(parser.parse_args(argv))


async def main(
    runtime_args: dict[str, Any] | None = None,
    *,
    ag_agent: Callable[..., Any] | None = None,
    ag_log: Callable[..., None] | None = None,
    ag_phase: Callable[..., None] | None = None,
) -> dict[str, Any]:
    global log, phase
    if ag_log is not None:
        log = ag_log
    if ag_phase is not None:
        phase = ag_phase

    rargs = runtime_args if runtime_args is not None else {}
    dry_run = bool(rargs.get("dry_run", False))
    drain_only = bool(rargs.get("drain_only", False))
    drain_all = bool(rargs.get("drain_all", False))
    max_slices = int(rargs.get("max_slices", 0))
    max_workers_override = int(rargs.get("max_workers") or 0)
    opencode_model_override = str(rargs.get("model") or "").strip()
    queue_path = str(rargs.get("queue_path") or DEFAULT_QUEUE_PATH)
    requested_backend = str(rargs.get("backend") or "opencode").strip().lower()

    queue = load_json_file(queue_path, {})
    if not queue or "items" not in queue:
        raise RuntimeError(f"Invalid or missing queue file: {queue_path}")

    cfg = queue["config"]
    probe_gw = ModelGateway(
        requested_backend=requested_backend,
        cfg=cfg,
        state={},
        ag_agent_fn=ag_agent,
        log_fn=log,
        opencode_model_override=opencode_model_override,
    )
    configure_runtime_paths(rargs, probe_gw.backend)

    max_hours = float(rargs.get("max_hours") or cfg.get("max_runtime_hours", 8.0))
    deadline = time.monotonic() + max_hours * 3600.0

    state = load_state()
    recover_interrupted_work(state, shared=bool(rargs.get("shared_state", False)))
    if gateway_disarmed := disarm_stale_ar_sessions():
        log(f"[opencode] Disarmed {gateway_disarmed} stale archived Agent session(s) in opencode.db")
    gateway = ModelGateway(
        requested_backend=requested_backend,
        cfg=cfg,
        state=state,
        ag_agent_fn=ag_agent,
        log_fn=log,
        opencode_model_override=opencode_model_override,
    )
    drain_lock = asyncio.Lock()
    git_lock = asyncio.Lock()

    phase(f"Webatrice Reconcile & Preflight ({gateway.backend})")
    open_prs = await reconcile_state(
        queue, state, drain_all=drain_all, clear_orphaned_running=not dry_run
    )
    ram_gb = get_free_ram_gb()
    active_wts = count_active_web_worktrees()
    rev_spec = gateway.resolve_role("review")
    wrk_spec = gateway.resolve_role("worker")

    up_remote = cfg.get("upstream_remote", "origin")
    fork_remote = cfg.get("fork_remote", "origin")
    base_branch = cfg.get("base_branch", "main")
    async with git_lock:
        await run_cmd(
            ["git", "-C", MAIN_REPO, "fetch", "-q", "--no-recurse-submodules", up_remote, base_branch],
            timeout=60,
        )
    up_chk = await run_cmd(["git", "-C", MAIN_REPO, "ls-tree", f"{up_remote}/{base_branch}", "vendor/cockatrice"], timeout=30)
    origin_chk = await run_cmd(["git", "-C", MAIN_REPO, "remote", "get-url", fork_remote], timeout=30)
    if up_chk.returncode != 0 or not up_chk.stdout.strip():
        raise RuntimeError(f"Missing {up_remote}/{base_branch} vendor/cockatrice ref in {MAIN_REPO}")
    if origin_chk.returncode != 0:
        raise RuntimeError(f"Missing fork remote `{fork_remote}` in {MAIN_REPO}")

    known_slugs = {it["slug"] for it in queue["items"]}
    for it in queue["items"]:
        for dep in it.get("depends_on", []):
            if dep not in known_slugs:
                raise RuntimeError(f"Unknown dependency in queue: {it['slug']}->{dep}")

    log(
        f"Webatrice queue loaded ({gateway.backend}: worker={wrk_spec['model']}, review={rev_spec['model']}): "
        f"{len(queue['items'])} items | RAM={ram_gb:.2f}GB | open PRs={len(open_prs)} | "
        f"active web worktrees={active_wts} | vendor={up_chk.stdout.strip().split()[2][:9]}"
    )

    write_status_md(queue, state, open_prs, set(), gateway=gateway)

    if dry_run:
        ready_preview = []
        blocked_preview = []
        for it in sorted(queue["items"], key=lambda x: x.get("priority", 1)):
            s = it["slug"]
            st = state["slices"].get(s, {}).get("status", "pending")
            if st != "pending":
                continue
            unmet = [d for d in it.get("depends_on", []) if state["slices"].get(d, {}).get("status") != "done"]
            if unmet:
                blocked_preview.append(f"{s} (waits: {','.join(unmet)})")
            else:
                ready_preview.append(s)
        summary = {
            "mode": "dry_run",
            "backend": gateway.backend,
            "repo": cfg["repo"],
            "worker_model": wrk_spec["model"],
            "reviewer_model": rev_spec["model"],
            "state_path": STATE_PATH,
            "vendor_sha": up_chk.stdout.strip().split()[2][:9],
            "free_ram_gb": round(ram_gb, 2),
            "open_prs": len(open_prs),
            "ready_now": ready_preview,
            "blocked_now": blocked_preview,
            "status_md": STATUS_MD_PATH,
        }
        log(f"DRY RUN OK ({gateway.backend}): ready_now={ready_preview}")
        return summary

    if drain_only:
        phase(f"Webatrice Drain Only ({gateway.backend})")
        open_prs = await drain_open_prs(
            queue, state, drain_lock, git_lock, queue_path, gateway=gateway, drain_all=drain_all
        )
        write_status_md(queue, state, open_prs, set(), gateway=gateway)
        return {
            "mode": "drain_only",
            "backend": gateway.backend,
            "merged_this_run": len(state.get("merged_prs", [])),
            "open_prs_remaining": len(open_prs),
        }

    phase(f"Webatrice Parallel Orchestrator Loop ({gateway.backend})")
    running_tasks: dict[asyncio.Task[Any], str] = {}
    drain_task: asyncio.Task[Any] | None = None
    next_drain_mono: float = 0.0
    launched_count = 0
    auto_refill = (not bool(rargs.get("no_refill", False))) and gateway.backend == "opencode" and max_slices == 0
    refill_mgr = RefillController(
        repo_kind="webatrice",
        queue_path=queue_path,
        state_path=STATE_PATH,
    )

    async def _launch_pass() -> int:
        """Fill free worker slots (RAM guard, quota, stop/hold, deps). Returns the free slots left."""
        nonlocal launched_count
        stop_requested = os.path.isfile(STOP_FILE_PATH)
        free_slots = 0
        if not stop_requested and not HOLD_REQUESTED and not gateway.in_quota_cooldown() and (max_slices == 0 or launched_count < max_slices):
            local_wts = count_active_web_worktrees()
            in_flight_total = max(len(running_tasks), local_wts)
            ram_gb = get_free_ram_gb()
            max_workers = max_workers_override if max_workers_override > 0 else int(cfg.get("max_concurrent_workers", 3))
            min_ram = float(cfg.get("min_free_ram_gb", 3.0))

            if ram_gb < min_ram:
                log(f"[throttle] Free RAM {ram_gb:.2f}GB < {min_ram:.1f}GB — waiting before new launch")
            else:
                free_slots = max(0, max_workers - in_flight_total)
                if free_slots > 0:
                    candidates = sorted(
                        queue["items"],
                        key=lambda x: (int(x.get("priority", 1)), queue["items"].index(x)),
                    )
                    for it in candidates:
                        if free_slots <= 0:
                            break
                        if max_slices > 0 and launched_count >= max_slices:
                            break
                        s = it["slug"]
                        if s in running_tasks.values():
                            continue
                        st = state["slices"].get(s, {}).get("status", "pending")
                        if st != "pending":
                            continue
                        if float(state["slices"].get(s, {}).get("retry_after") or 0) > time.time():
                            continue  # transient-failure backoff
                        unmet = [
                            d for d in it.get("depends_on", [])
                            if state["slices"].get(d, {}).get("status") != "done"
                        ]
                        if unmet:
                            continue
                        if get_free_ram_gb() < min_ram:
                            log("[throttle] RAM dipped below threshold mid-batch; pausing further spawns")
                            break

                        task = asyncio.create_task(
                            run_web_slice_worker(it, cfg, state, git_lock, gateway=gateway)
                        )
                        running_tasks[task] = s
                        launched_count += 1
                        free_slots -= 1
                        log(f"[schedule] Dispatched `{s}` — active web workers: {len(running_tasks)}")
                        await asyncio.sleep(3)
        return free_slots

    while time.monotonic() < deadline:
        refill_done = refill_mgr.poll_task(log)
        if refill_done and refill_done.get("added_count", 0) > 0:
            log(f"[refill:webatrice] Loaded {refill_done['added_count']} new slices into queue")

        try:
            queue = load_json_file(queue_path, queue)
            cfg = queue["config"]
            gateway.cfg = cfg
            gateway.claude_cfg = {**gateway.claude_cfg, **(cfg.get("claude") or {})}
            gateway.apply_opencode_cfg(cfg.get("opencode"))
        except Exception as exc:
            log(f"[warn] Could not reload queue JSON: {exc}")

        # Apply admin requests (unquarantine, ...) written to the control file since the last tick
        try:
            apply_control_requests(state)
        except Exception as exc:
            log(f"[warn] Control file handling raised error: {exc}")

        if drain_task is not None and drain_task.done():
            try:
                drain_task.result()
            except Exception as exc:
                log(f"[warn] PR drain pass raised error: {exc}")
            drain_task = None
            next_drain_mono = time.monotonic() + int(cfg.get("drain_interval_sec", 60))

        open_prs = await reconcile_state(queue, state, drain_all=drain_all)
        if open_prs and drain_task is None and not HOLD_REQUESTED and not gateway.in_quota_cooldown() and time.monotonic() >= next_drain_mono:
            drain_task = asyncio.create_task(
                drain_open_prs(
                    queue, state, drain_lock, git_lock, queue_path, gateway=gateway, drain_all=drain_all
                )
            )
            await asyncio.sleep(1)

        stop_requested = os.path.isfile(STOP_FILE_PATH)
        free_slots = await _launch_pass()

        write_status_md(queue, state, open_prs, set(running_tasks.values()), gateway=gateway)

        pending_actionable = [
            it["slug"]
            for it in queue["items"]
            if state["slices"].get(it["slug"], {}).get("status", "pending") == "pending"
            and not any(
                state["slices"].get(d, {}).get("status") == "quarantined"
                for d in it.get("depends_on", [])
            )
        ]
        active_open_prs = [
            p for p in open_prs
            if not p.get("isDraft")
            and not (
                state["prs"].get(str(p["number"]), {}).get("status") == "quarantined"
                and state["prs"].get(str(p["number"]), {}).get("quarantined_sha") == p.get("headRefOid")
            )
            and not (
                state["prs"].get(str(p["number"]), {}).get("status") == "awaiting_rereview"
                and str(p.get("reviewDecision") or "").upper() == "CHANGES_REQUESTED"
            )
        ]

        if auto_refill and not stop_requested and not HOLD_REQUESTED and not gateway.in_quota_cooldown():
            draining_empty = (not pending_actionable) and (not running_tasks) and (not active_open_prs) and (drain_task is None)
            ready_est = 1 if free_slots == 0 else 0
            if refill_mgr.can_trigger(
                ready_launchable=ready_est,
                free_slots=free_slots,
                pending_total=len(pending_actionable),
                draining_empty=draining_empty,
            ):
                refill_mgr.start(
                    need=max(free_slots + 2, 4),
                    gateway=gateway,
                    state=state,
                    log_fn=log,
                )

        if not running_tasks and drain_task is None and not active_open_prs and refill_mgr.task is None:
            if stop_requested or (max_slices > 0 and launched_count >= max_slices):
                log("[done] Webatrice queue stop condition reached cleanly.")
                break
            if not pending_actionable and ((not auto_refill) or refill_mgr.marked_exhausted):
                log("[done] Webatrice queue drained and no further Agent refill slices available.")
                break

        poll_sec = int(cfg.get("drain_interval_sec", 60))
        wait_targets: set[asyncio.Task[Any]] = set(running_tasks.keys())
        if drain_task is not None:
            wait_targets.add(drain_task)
        if refill_mgr.task is not None:
            wait_targets.add(refill_mgr.task)
        if wait_targets:
            done_set, _ = await asyncio.wait(
                wait_targets,
                timeout=poll_sec,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for dt in done_set:
                if dt is refill_mgr.task:
                    continue
                if dt is drain_task:
                    try:
                        dt.result()
                    except Exception as exc:
                        log(f"[warn] PR drain task raised error: {exc}")
                    drain_task = None
                    next_drain_mono = time.monotonic() + int(cfg.get("drain_interval_sec", 60))
                else:
                    slug_done = running_tasks.pop(dt)
                    next_drain_mono = 0.0
                    try:
                        dt.result()
                    except Exception as exc:
                        log(f"[warn] Task `{slug_done}` raised unhandled exception: {exc}")
                    try:  # backfill the freed slot right away (same RAM/quota guards)
                        await _launch_pass()
                    except Exception as exc:
                        log(f"[warn] Backfill launch after `{slug_done}` raised error: {exc}")
        else:
            sleep_for = min(poll_sec, gateway.quota_remaining_sec()) if gateway.in_quota_cooldown() else poll_sec
            await asyncio.sleep(max(10, sleep_for))

        if HOLD_REQUESTED and not running_tasks and drain_task is None and refill_mgr.task is None:
            log("[hold] No agents running; exiting at a phase boundary.")
            break

    if refill_mgr.task is not None:
        await asyncio.gather(refill_mgr.task, return_exceptions=True)
    if drain_task is not None:
        await asyncio.gather(drain_task, return_exceptions=True)
    if running_tasks:
        log(f"[shutdown] Waiting for {len(running_tasks)} in-flight web worker(s) to finish cleanly...")
        await asyncio.gather(*running_tasks.keys(), return_exceptions=True)
        open_prs = await drain_open_prs(
            queue, state, drain_lock, git_lock, queue_path, gateway=gateway, drain_all=drain_all
        )

    write_status_md(queue, state, open_prs, set(), gateway=gateway)
    return {
        "mode": "webatrice",
        "backend": gateway.backend,
        "launched": launched_count,
        "merged_prs": len(state.get("merged_prs", [])),
        "done_slices": sum(1 for d in state["slices"].values() if d.get("status") == "done"),
        "quarantined_slices": sum(1 for d in state["slices"].values() if d.get("status") == "quarantined"),
        "quarantined_prs": sum(1 for d in state["prs"].values() if d.get("status") == "quarantined"),
        "telemetry": state.get("telemetry", {}),
        "status_md": STATUS_MD_PATH,
    }


if __name__ == "__main__":
    cli_args = parse_cli_args()
    result = asyncio.run(main(cli_args, ag_agent=None))
    print(json.dumps(result, indent=2))
