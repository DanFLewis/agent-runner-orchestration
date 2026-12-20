"""Progress-first autonomous overnight orchestrator for Cockatrice slices (SubQ Agent / OpenCode edition).

Supports triple execution modes through `agent_gateway.ModelGateway`:
  1. Standalone OpenCode CLI (`python desktop-runner.py --backend opencode ...`) —
     dispatches via `opencode.exe run --standalone --archived --auto -m opencode-go/example-model`.
  2. Standalone CLI (`--backend claude`) — dispatches via Claude Max CLI (`haiku` / `sonnet`).
  3. Antigravity `run_workflow` — spawns `flash` / `pro` subagents via `agent()`.

Args / CLI Flags:
  --backend (str): 'opencode' (default), 'auto', 'claude', or 'antigravity'.
  --model (str): Override OpenCode model for all roles (default 'opencode-go/example-model').
  --max-workers (int): Override max concurrent workers in memory without editing queue JSON (0 = use queue).
  --dry-run / dry_run (bool): Validate DAG, RAM, open PRs, claims, and status output; exit cleanly.
  --drain-only / drain_only (bool): Run one PR drain pass and exit without launching slice workers.
  --max-slices / max_slices (int): Optional cap on new slice launches (0 = unlimited until drained).
  --max-hours / max_hours (float): Optional override for max runtime hours.
  --queue / queue_path (str): Optional path override for overnight-queue.json.
  --shared-state (bool): Force shared overnight-state.json paths instead of overnight-runner-state.json.
"""

from __future__ import annotations

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import argparse
import asyncio
import fnmatch
import collections
import contextlib
import ctypes
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Callable

PLANS_DIR = _cfg.PLANS_DIR
if PLANS_DIR not in sys.path:
    sys.path.insert(0, PLANS_DIR)

import pr_claims
from agent_gateway import (
    DEFAULT_AGENT_MODEL,
    ModelGateway,
    QuotaExhaustedError,
    WorkerStalledError,
    classify_failure_text,
    await_with_stall_watchdog,
    check_external_pr_reviews,
    disarm_stale_ar_sessions,
    find_running_transcript,
    verify_pr_merge_safe,
)
from refill import RefillController

# Redirected stdout is cp1252 on Windows; a worker blocker with e.g. an arrow must not crash log().
for _stream in (sys.stdout, sys.stderr):
    _stream.reconfigure(encoding="utf-8", errors="replace")
os.environ.setdefault("PYTHONUTF8", "1")  # child scripts too

PROJECTS_DIR = _cfg.PROJECTS_DIR
MAIN_REPO = _cfg.COCKATRICE_REPO
BASH_BIN = "C:/Program Files/Git/bin/bash.exe"

DEFAULT_QUEUE_PATH = f"{PLANS_DIR}/overnight-queue.json"
BRAIN_DIR = _cfg.BRAIN_DIR
STATE_PATH = f"{PLANS_DIR}/overnight-state.json"
LOG_PATH = f"{PLANS_DIR}/overnight-log.jsonl"
STATUS_MD_PATH = f"{PLANS_DIR}/overnight-status.md"
STOP_FILE_PATH = f"{PLANS_DIR}/overnight-stop"
CONTROL_FILE_PATH = f"{PLANS_DIR}/overnight-control.json"
HOLD_REQUESTED = False  # set by the control file; the runner exits at the next phase boundary
# Handoff: a hold for a runner that a newer runner is replacing. It finishes its in-flight slices and
# exits, but stops reading the control file, reconciling and writing status, which the new runner owns.
HANDOFF_REQUESTED = False
LOG_TAG = ""
MY_PID = os.getpid()
try:
    import psutil as _psutil

    MY_CREATED = _psutil.Process(MY_PID).create_time()
except Exception:  # psutil missing: owner checks fall back to "unknown owner"
    _psutil = None
    MY_CREATED = 0.0
_STATE_BASE: dict[str, Any] | None = None  # state as last read from / written to disk, for 3-way merges
CLAIMS_DIR = f"{PLANS_DIR}/claims"
PR_BUSY_LOGGED: dict[int, str] = {}
PR_TASKS: dict[int, asyncio.Task[Any]] = {}  # PRs being reviewed/fixed right now, one task each
PR_LAST: dict[int, tuple[float, str]] = {}  # when each PR's last task ended, and the head SHA it worked on
PR_FIX_SLOTS = asyncio.Semaphore(3)  # fixers build code, so they are capped; reviews are not
PR_MERGE_LOCK = asyncio.Lock()
PR_NOTED: set[int] = set()  # PRs whose claim comment says this runner is working on them


async def claim_note(num: int, text: str) -> None:
    """Update the PR's claim comment. A failure never stops the work."""
    try:
        await asyncio.to_thread(pr_claims.comment, num, text)
    except Exception as exc:
        log(f"[warn] Could not update the claim comment on PR #{num}: {exc}")


async def claim_working(num: int, doing: str) -> None:
    PR_NOTED.add(num)
    await claim_note(num, f"Claimed by `runner-{os.getpid()}`: {doing}.")
CLAIMS_ARCHIVE_DIR = f"{PLANS_DIR}/claims-archive"
SCRATCH_DIR = f"{PLANS_DIR}/scratch"

if "log" not in globals():
    def log(msg: str) -> None:  # type: ignore[no-redef]
        print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {LOG_TAG}{msg}", flush=True)


if "phase" not in globals():
    def phase(title: str) -> None:  # type: ignore[no-redef]
        log(f"=== {title} ===")

PROTECTED_WORKTREE_NAMES = {
    "cockatrice",
    "cockatrice-replacements",
    "cockatrice-cov-regen",
    "cockatrice-cov-regen-1212",
    "pr-fix-1",
    "pr-fix-2",
    "wt-cockatrice",
}


# ---------------------------------------------------------------------------
# Low-level helpers (0 LLM)
# ---------------------------------------------------------------------------


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def norm_path(p: str) -> str:
    return p.replace("\\", "/").rstrip("/")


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


def run_cmd_sync(
    cmd: list[str],
    *,
    cwd: str | None = None,
    timeout: int = 120,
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
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    return await asyncio.to_thread(run_cmd_sync, cmd, cwd=cwd, timeout=timeout)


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
    global _STATE_BASE
    _STATE_BASE = json.loads(json.dumps(st))
    return st


@contextlib.contextmanager
def _state_file_lock():
    """Cross-process lock around read-merge-write of STATE_PATH (two runners during a handoff)."""
    fd = os.open(f"{STATE_PATH}.lock", os.O_RDWR | os.O_CREAT)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + 30
            while not locked:
                try:
                    os.lseek(fd, 0, 0)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                except OSError:
                    if time.monotonic() > deadline:
                        log("[state] Lock wait over 30s; saving without it")
                        break
                    time.sleep(0.05)
        yield
    finally:
        if locked:
            try:
                os.lseek(fd, 0, 0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


_MISSING = object()


def _merge_keyed(mine: dict, disk: dict, base: dict) -> None:
    """Per key: what this process changed since `base` wins, anything else takes the disk value.

    Records are updated in place, so tasks holding a reference to one keep seeing it.
    """
    for k in set(mine) | set(disk) | set(base):
        mv, dv, bv = mine.get(k, _MISSING), disk.get(k, _MISSING), base.get(k, _MISSING)
        if mv != bv or mv == dv:
            continue
        if dv is _MISSING:
            mine.pop(k, None)
        elif isinstance(mv, dict) and isinstance(dv, dict):
            mv.clear()
            mv.update(dv)
        else:
            mine[k] = dv


def merge_state_from_disk(state: dict[str, Any], disk: dict[str, Any], base: dict[str, Any]) -> None:
    for coll in ("slices", "prs"):
        _merge_keyed(state.setdefault(coll, {}), disk.get(coll) or {}, base.get(coll) or {})
    tm, td, tb = state.setdefault("telemetry", {}), disk.get("telemetry") or {}, base.get("telemetry") or {}
    for k in set(tm) | set(td):
        if all(isinstance(x, (int, float)) for x in (tm.get(k, 0), td.get(k, 0), tb.get(k, 0))):
            tm[k] = td.get(k, 0) + (tm.get(k, 0) - tb.get(k, 0))
        elif tm.get(k, _MISSING) == tb.get(k, _MISSING) and k in td:
            tm[k] = td[k]
    mm, md, mb = state.setdefault("merged_prs", []), disk.get("merged_prs") or [], base.get("merged_prs") or []
    added = [x for x in mm if x not in mb]
    mm[:] = list(md) + [x for x in added if x not in md]


def save_state(state: dict[str, Any]) -> None:
    """Write state, first folding in what another runner on the same file saved since our last sync."""
    global _STATE_BASE
    with _state_file_lock():
        if _STATE_BASE is not None and os.path.isfile(STATE_PATH):
            try:
                disk = load_json_file(STATE_PATH, {})
                if isinstance(disk, dict):
                    merge_state_from_disk(state, disk, _STATE_BASE)
            except Exception as exc:
                log(f"[state] Could not merge state from disk (writing ours): {exc}")
        state["updated_at"] = utc_now()
        save_json_atomic(STATE_PATH, state)
        _STATE_BASE = json.loads(json.dumps(state))


def owner_alive(rec: dict[str, Any]) -> bool | None:
    """Is the runner that launched this slice still running? None when the slice has no owner tag."""
    pid = rec.get("runner_pid")
    if not pid:
        return None
    if pid == MY_PID:
        return True
    if _psutil is None:
        return None
    try:
        created = _psutil.Process(int(pid)).create_time()
    except Exception:
        return False
    return abs(created - float(rec.get("runner_created") or created)) < 2.0


def live_peer_slices(state: dict[str, Any]) -> list[str]:
    return [
        slug
        for slug, rec in state["slices"].items()
        if rec.get("status") == "running" and rec.get("runner_pid") not in (None, MY_PID) and owner_alive(rec)
    ]


def apply_control_requests(state: dict[str, Any]) -> None:
    """Apply one-shot admin requests from CONTROL_FILE_PATH, then archive the file.

    Supported keys (all optional):
      unquarantine_slices: [slug, ...]   unquarantine_all_slices: true
      unquarantine_prs: [number, ...]     unquarantine_all_prs: true
      retire_slices: [slug, ...]         retire_all_slices: true
    """
    global HOLD_REQUESTED, HANDOFF_REQUESTED, LOG_TAG
    if HANDOFF_REQUESTED or not os.path.isfile(CONTROL_FILE_PATH):
        return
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
    if req.get("handoff"):
        HOLD_REQUESTED = True
        HANDOFF_REQUESTED = True
        log(f"[control] Handoff requested (pid {MY_PID}): finishing in-flight slices only; a new runner takes over the rest")
        LOG_TAG = f"[retiring {MY_PID}] "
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


def recover_interrupted_work(state: dict[str, Any], *, shared: bool, dead_owners_only: bool = False) -> None:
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
        alive = owner_alive(rec)
        if alive or (dead_owners_only and alive is None):
            continue  # a live runner (this one, or one handing off) still owns it
        if alive is False:
            log(f"[recover] Runner pid {rec.get('runner_pid')} that owned `{slug}` is gone")
        rec["status"] = "pending"
        rec.pop("started_at", None)
        if rec.get("worktree"):
            worktrees.add(norm_path(rec["worktree"]))
        # The leftover claim would otherwise block the slice's own relaunch.
        archive_claim(slug)
        requeued += 1
        log(f"[recover] Requeued interrupted slice `{slug}`")
    if requeued:
        save_state(state)
    if not worktrees:
        return
    for marker in glob.glob(f"{PROJECTS_DIR}/cockatrice*/.slice-active"):
        wt = norm_path(os.path.dirname(marker))
        if wt in worktrees:
            try:
                os.remove(marker)
                log(f"[recover] Removed stale .slice-active in {os.path.basename(wt)}")
            except OSError:
                pass


def is_protected_wt(wt: str) -> bool:
    if not wt:
        return True
    base = os.path.basename(norm_path(wt))
    return base in PROTECTED_WORKTREE_NAMES


def read_design_excerpt(design_doc: str, line_ranges: list[int]) -> str:
    if not design_doc:
        return ""
    full = os.path.join(PLANS_DIR, design_doc)
    if not os.path.isfile(full):
        return ""
    with open(full, "r", encoding="utf-8", errors="replace") as f:
        all_lines = f.read().splitlines()
    if not line_ranges or len(line_ranges) % 2 != 0:
        return "\n".join(all_lines[:160])
    chunks: list[str] = []
    for i in range(0, len(line_ranges), 2):
        s = max(1, int(line_ranges[i]))
        e = min(len(all_lines), int(line_ranges[i + 1]))
        if s <= e:
            chunks.append(f"--- {design_doc}:{s}-{e} ---")
            chunks.extend(all_lines[s - 1 : e])
    return "\n".join(chunks)


def count_active_local_worktrees() -> int:
    """Count non-protected worktrees currently holding .slice-active."""
    count = 0
    for marker in glob.glob(f"{PROJECTS_DIR}/cockatrice*/.slice-active"):
        wt = os.path.dirname(marker)
        if not is_protected_wt(wt):
            count += 1
    return count


def load_active_claims() -> dict[str, dict[str, Any]]:
    claims: dict[str, dict[str, Any]] = {}
    if not os.path.isdir(CLAIMS_DIR):
        return claims
    for path in glob.glob(os.path.join(CLAIMS_DIR, "*.json")):
        try:
            data = load_json_file(path, {})
            slug = data.get("slug") or os.path.splitext(os.path.basename(path))[0]
            data["_path"] = path
            claims[slug] = data
        except Exception:
            continue
    return claims


def archive_claim(slug: str) -> None:
    src = os.path.join(CLAIMS_DIR, f"{slug}.json")
    if not os.path.isfile(src):
        return
    os.makedirs(CLAIMS_ARCHIVE_DIR, exist_ok=True)
    dst = os.path.join(CLAIMS_ARCHIVE_DIR, f"{slug}.json")
    if os.path.exists(dst):
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        dst = os.path.join(CLAIMS_ARCHIVE_DIR, f"{slug}-{stamp}.json")
    try:
        shutil.move(src, dst)
    except Exception:
        pass


async def release_worktree(
    wt: str | None,
    slug: str,
    *,
    archive: bool = True,
    clean: bool = False,
) -> None:
    if wt and os.path.isdir(wt) and not is_protected_wt(wt):
        marker = os.path.join(wt, ".slice-active")
        if os.path.isfile(marker):
            try:
                os.remove(marker)
            except OSError:
                pass
        if clean:
            await run_cmd(["git", "-C", wt, "reset", "--hard", "-q"], timeout=30)
            await run_cmd(
                ["git", "-C", wt, "clean", "-fd", "-q", "--exclude=/build/", "--exclude=/.prwatch-released"],
                timeout=30,
            )
        await run_cmd(["git", "-C", wt, "checkout", "--force", "--detach", "HEAD"], timeout=30)
    if archive:
        archive_claim(slug)


async def detach_worktree_for_branch(branch: str) -> None:
    """If any non-protected local worktree has `branch` checked out, detach it before merging."""
    if not branch:
        return
    res = await run_cmd(["git", "-C", MAIN_REPO, "worktree", "list", "--porcelain"], timeout=30)
    if res.returncode != 0:
        return
    cur_wt = ""
    for line in res.stdout.splitlines():
        if line.startswith("worktree "):
            cur_wt = norm_path(line[len("worktree ") :].strip())
        elif line.startswith("branch refs/heads/"):
            br = line[len("branch refs/heads/") :].strip()
            if br == branch and cur_wt and not is_protected_wt(cur_wt):
                marker = os.path.join(cur_wt, ".slice-active")
                if os.path.isfile(marker):
                    try:
                        os.remove(marker)
                    except OSError:
                        pass
                await run_cmd(["git", "-C", cur_wt, "checkout", "--force", "--detach", "HEAD"], timeout=30)


async def cleanup_stale_branch(slug: str) -> None:
    """Delete a stale local branch `<slug>` if no active worktree checks it out."""
    if not slug:
        return
    await detach_worktree_for_branch(slug)
    await run_cmd(["git", "-C", MAIN_REPO, "branch", "-D", slug], timeout=30)


# ---------------------------------------------------------------------------
# GitHub & CI helpers
# ---------------------------------------------------------------------------


async def list_prs(repo: str, state_filter: str = "open", limit: int = 80) -> list[dict[str, Any]]:
    fields = (
        "number,title,isDraft,headRefName,headRefOid,baseRefName,mergeable,"
        "mergeStateStatus,reviewDecision,files,statusCheckRollup,url,body"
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


async def check_owned_blocking(files: list[str]) -> tuple[bool, str]:
    if not files:
        return (True, "")
    res = await run_cmd(
        [BASH_BIN, f"{PLANS_DIR}/owned.sh", "--blocking", *files],
        timeout=45,
    )
    out = res.stdout.strip()
    if res.returncode != 0:
        return (False, f"owned.sh error: {res.stderr.strip()[:160]}")
    if out:
        return (False, "; ".join(out.splitlines()[:4]))
    return (True, "")


# ---------------------------------------------------------------------------
# Soft file allowlist + one-time respec of blocked slices
# ---------------------------------------------------------------------------

PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]+\.(?:cpp|h|proto|tsx|ts|cmake)\b")


async def unowned_files(files: list[str], ignore: tuple[str, ...] = ()) -> set[str]:
    """Subset of `files` with no blocking owner per owned.sh. `ignore` drops the caller's own PR/claim hits."""
    if not files:
        return set()
    res = await run_cmd([BASH_BIN, f"{PLANS_DIR}/owned.sh", "--blocking", *files], timeout=45)
    if res.returncode != 0:
        return set()
    hits = [ln for ln in res.stdout.splitlines() if ln.strip() and not ln.startswith(ignore or ("\0",))]
    return {f for f in files if not any(h.endswith(f) for h in hits)}


def declared_extra_files(body: str, extra_files: list[str]) -> list[str]:
    """Extra files the PR body names under an "Extra files" heading (full path or file name)."""
    m = re.search(r"(?im)^[ \t]*(?:#+[ \t]*|\*\*)?extra files\b.*$", body or "")
    if not m:
        return []
    section = re.split(r"(?m)^[ \t]*#+[ \t]", body[m.start() :][len(m.group(0)) :])[0]
    section = m.group(0) + section
    named = set(PATH_TOKEN_RE.findall(section))
    return [f for f in extra_files if f in named or os.path.basename(f) in named]


def needed_files_from_blocker(res: dict[str, Any], repo_files: list[str], listed: list[str]) -> list[str]:
    text = " ".join(res.get("needed_files") or []) or f"{res.get('blocker') or ''} {res.get('summary') or ''}"
    out: list[str] = []
    for tok in PATH_TOKEN_RE.findall(norm_path(text)):
        hits = [tok] if tok in repo_files else [f for f in repo_files if f.endswith("/" + tok)]
        if len(hits) != 1:
            continue
        f = hits[0]
        if f in listed or f in out or f.startswith(("tests/", "build/")):
            continue
        out.append(f)
    return out


async def auto_respec_blocked(item: dict[str, Any], res: dict[str, Any], queue_path: str) -> str | None:
    """Requeue a blocked slice once, as <slug>-v2, with the unowned files its worker named."""
    slug = item["slug"]
    if re.search(r"-v\d+$", slug):
        return None
    ls = await run_cmd(["git", "-C", MAIN_REPO, "ls-tree", "-r", "--name-only", "commander/develop"], timeout=60)
    if ls.returncode != 0:
        return None
    extra = needed_files_from_blocker(res, ls.stdout.split(), item.get("files", []))
    if not extra or len(extra) > 6:
        return None
    if await unowned_files(extra, ignore=(f"CLAIM:{slug} ",)) != set(extra):
        log(f"[auto-respec] `{slug}` not requeued: owned file among {', '.join(extra)}")
        return None

    # No await between load and save, so parallel tasks cannot overwrite each other.
    queue = load_json_file(queue_path, None)
    new_slug = f"{slug}-v2"
    if not queue or any(it["slug"] == new_slug for it in queue["items"]):
        return None
    spec = re.sub(r"\s*Edit only the listed files[^.]*?widening\.", "", item.get("spec", ""))
    blocker = str(res.get("blocker") or res.get("summary") or "")[:800]
    new_item = dict(item)
    new_item.update(
        slug=new_slug,
        files=[*item.get("files", []), *extra],
        spec=f"{spec}\nRE-RUN: the first worker reported blocked and these files were added: {', '.join(extra)}. Its report: {blocker}",
    )
    at = next((i for i, it in enumerate(queue["items"]) if it["slug"] == slug), len(queue["items"]) - 1)
    queue["items"].insert(at + 1, new_item)
    for it in queue["items"]:
        it["depends_on"] = [new_slug if d == slug else d for d in it.get("depends_on", [])]
    save_json_atomic(queue_path, queue)
    log(f"[auto-respec] Queued `{new_slug}` with extra files: {', '.join(extra)}")
    append_event("auto_respec", {"slug": new_slug, "files": extra})
    return new_slug


def skip_blocked_slice(slug: str, queue_path: str) -> bool:
    """A blocked slice must not stop its train: what waited on it waits on what the blocked slice waited on."""
    if not slug.startswith("train-"):
        return False
    queue = load_json_file(queue_path, None)
    item = next((it for it in (queue or {}).get("items", []) if it["slug"] == slug), None)
    waiting = [it for it in (queue or {}).get("items", []) if slug in it.get("depends_on", [])]
    if not item or not waiting:
        return False
    for it in waiting:
        deps = [p for d in it["depends_on"] for p in (item.get("depends_on", []) if d == slug else [d])]
        it["depends_on"] = list(dict.fromkeys(deps))
    save_json_atomic(queue_path, queue)
    log(f"[skip-blocked] `{slug}` blocked; its train continues with {', '.join(it['slug'] for it in waiting)}")
    append_event("unfinished_skipped", {"slug": slug})
    return True


BACKLOG_PATH = f"{PLANS_DIR}/leftover-backlog.md"
REQUEUE_MIN_CARDS = 10


def split_leftovers(rest: str) -> list[str]:
    """One entry per top-level bullet (or paragraph) under `## Next`."""
    return [p.strip() for p in re.split(r"\n(?=[-*][ \t])|\n[ \t]*\n", rest) if p.strip()]


def add_to_backlog(slug: str, num: int, leftovers: list[str]) -> None:
    head = "# Leftover backlog\n\nWork that merged train PRs left out. Nothing here is queued; the owner picks what to promote.\n"
    text = head
    if os.path.isfile(BACKLOG_PATH):
        with open(BACKLOG_PATH, encoding="utf-8") as f:
            text = f.read()
    title = f"## PR #{num} (`{slug}`)"
    if title in text:
        return
    lines = "\n".join(p if p[0] in "-*" else f"- {p}" for p in leftovers)
    with open(BACKLOG_PATH, "w", encoding="utf-8", newline="\n") as f:
        f.write(f"{text.rstrip()}\n\n{title}\n{lines}\n")


def queue_unfinished_part(slug: str, num: int, body: str, queue_path: str) -> str | None:
    """Sort a merged train PR's `## Next` list: parts many cards need get one follow-up slice, the rest the backlog."""
    if not slug.startswith("train-"):
        return None
    m = re.search(r"^##+[ \t]*Next\b[^\n]*\n(.*?)(?=^##+[ \t]|\Z)", (body or "").replace("\r\n", "\n"), re.M | re.S | re.I)
    rest = m.group(1).strip() if m else ""
    if not rest or re.match(r"[-*\s`_]*(none|nothing|n/?a)\b", rest, re.I):
        return None

    def wanted(part: str) -> bool:
        count = re.search(r"\((\d+) cards?\b", part)
        return bool(count) and int(count.group(1)) >= REQUEUE_MIN_CARDS and "separate feature" not in part.lower()

    parts = split_leftovers(rest)
    queue = load_json_file(queue_path, None)
    new_slug = f"{slug}-rest"
    at = next((i for i, it in enumerate((queue or {}).get("items", [])) if it["slug"] == slug), None)
    can_queue = (
        at is not None
        and not re.search(r"-rest\d*(-v\d+)?$", slug)
        and not any(it["slug"] == new_slug for it in queue["items"])
    )
    todo = [p for p in parts if can_queue and wanted(p)]
    later = [p for p in parts if p not in todo]
    if later:
        add_to_backlog(slug, num, later)
        log(f"[unfinished] PR #{num} (`{slug}`): {len(later)} leftover(s) added to leftover-backlog.md")
        append_event("unfinished_backlog", {"slug": slug, "pr": num, "count": len(later)})
    if not todo:
        return None
    item = dict(queue["items"][at])
    item.update(
        slug=new_slug,
        depends_on=[slug],
        title=f"{item.get('title', slug)} (unfinished part)",
        spec=(
            item.get("spec", "").split("\nCONTINUATION:")[0]
            + f"\nCONTINUATION: PR #{num} merged part of this slice. Do only these unfinished parts:\n"
            + "\n".join(todo)[:3000]
        ),
    )
    for it in queue["items"]:
        it["depends_on"] = [new_slug if d == slug else d for d in it.get("depends_on", [])]
    queue["items"].insert(at + 1, item)
    save_json_atomic(queue_path, queue)
    log(f"[unfinished] Queued `{new_slug}` next in its train (from PR #{num})")
    append_event("unfinished_queued", {"slug": new_slug, "pr": num})
    return new_slug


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
    if HANDOFF_REQUESTED:
        return  # the runner that took over owns the status page
    items_by_slug = {it["slug"]: it for it in queue.get("items", [])}
    parent_items = {it["slug"]: it for it in queue.get("parent_in_flight", [])}
    slices_state = state.get("slices", {})
    prs_state = state.get("prs", {})
    tel = state.get("telemetry", {})

    merged_list = state.get("merged_prs", [])
    quarantined_slices = [
        (s, d) for s, d in slices_state.items() if d.get("status") == "quarantined"
    ]
    quarantined_prs = [
        (p, d) for p, d in prs_state.items() if d.get("status") == "quarantined"
    ]
    done_slices = [s for s, d in slices_state.items() if d.get("status") == "done"]

    backend_tag = gateway.backend if gateway else str(queue.get("config", {}).get("backend") or "auto")
    quota_note = ""
    if gateway and gateway.in_quota_cooldown():
        quota_note = f" | **Quota cooldown:** {gateway.quota_remaining_sec()}s ({gateway.quota_reason})"

    lines = [
        f"# Overnight Orchestrator Status ({backend_tag})",
        f"- **Updated (UTC):** {utc_now()}",
        f"- **Free RAM:** {get_free_ram_gb():.2f} GB | **Active worktrees:** {count_active_local_worktrees()} | **Runner workers:** {len(running_slugs)}",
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
            it = items_by_slug.get(s) or parent_items.get(s) or {}
            lines.append(f"- `{s}` ({it.get('kind', 'active')}): {it.get('title', '')}")
    else:
        lines.append("- (none in runner)")

    lines.extend(["", "## Open PRs Being Tracked"])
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
        lines.append("- (no open PRs)")

    lines.extend(["", "## Quarantined / Needs Morning Review"])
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
        lines.append(f"- `[{st}]` (P{it.get('priority', 2)}) `{s}`{pr_tag} — deps: {deps}")

    with open(STATUS_MD_PATH, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# Agent-driven PR fix, conflict resolution, and independent diff review
# ---------------------------------------------------------------------------


REVIEW_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["APPROVE", "REQUEST_CHANGES", "ESCALATE"]},
        "risk": {"type": "string", "enum": ["low", "medium", "high"]},
        "plan_conformance": {"type": "boolean"},
        "issues": {"type": "array", "items": {"type": "string"}},
        "notes": {"type": "array", "items": {"type": "string"}},
        "still_manual_note": {"type": "string"},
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
        "needed_files": {"type": "array", "items": {"type": "string"}},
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


def split_diff_non_test_first(diff_text: str) -> tuple[str, str]:
    """Split unified diff into non-test and test sections."""
    non_test: list[str] = []
    tests: list[str] = []
    for chunk in re.split(r"(?=^diff --git )", diff_text, flags=re.M):
        if not chunk:
            continue
        first_line = chunk.splitlines()[0] if chunk else ""
        if re.search(r" b/(?:tests?|mocks?)/", first_line):
            tests.append(chunk)
        else:
            non_test.append(chunk)
    return ("".join(non_test), "".join(tests))


def normalize_review(res: dict[str, Any]) -> dict[str, Any]:
    """REQUEST_CHANGES with no blocking issue is an approval."""
    if (
        res.get("verdict") == "REQUEST_CHANGES"
        and not res.get("issues")
        and res.get("risk") != "high"
        and res.get("plan_conformance")
    ):
        res["verdict"] = "APPROVE"
    return res


async def review_pr_with_flash(
    repo: str,
    pr: dict[str, Any],
    audit_text: str,
    item: dict[str, Any] | None,
    extra_files: list[str],
    model: str,
    timeout_sec: int,
    *,
    only_still_manual: bool = False,
    declared_extra: list[str] | None = None,
    gateway: ModelGateway | None = None,
) -> tuple[dict[str, Any], str, bool]:
    num = pr["number"]
    diff_res = await run_cmd(["gh", "pr", "diff", str(num), "-R", repo], timeout=60)
    diff_text = diff_res.stdout if diff_res.returncode == 0 else ""

    os.makedirs(SCRATCH_DIR, exist_ok=True)
    diff_file = os.path.join(SCRATCH_DIR, f"pr-{num}-diff.patch")
    with open(diff_file, "w", encoding="utf-8", newline="\n") as f:
        f.write(diff_text)

    non_test_diff, test_diff = split_diff_non_test_first(diff_text)
    prioritized_diff = non_test_diff + ("\n" + test_diff if test_diff else "")
    truncated_note = ""
    if len(prioritized_diff) > 36000:
        prioritized_diff = prioritized_diff[:36000]
        truncated_note = (
            f"\n[Prompt diff truncated at 36KB (non-test code placed first). "
            f"Use your file-read tool (`read_file` or `Read`) with StartLine/EndLine on `{norm_path(diff_file)}` to inspect the rest — DO NOT escalate just because the inline prompt snippet was truncated.]\n"
        )

    clean_audit = audit_text
    if only_still_manual:
        clean_audit = clean_audit.replace(
            "Policy: FAIL=[STILL_MANUAL]",
            "Policy: PASS (orchestrator will auto-append missing '## Still manual' section before merge; populate `still_manual_note`)",
        )

    design_block = ""
    spec_block = ""
    if item:
        spec_block = f"Planned Spec ({item['slug']}):\n{item.get('spec', '')}\n"
        if item.get("design_doc"):
            excerpt = read_design_excerpt(item["design_doc"], item.get("design_lines", []))
            if excerpt:
                design_block = f"\nDesign Doc Excerpt:\n{excerpt[:12000]}\n"

    extra_block = (
        f"\nWARNING — Files modified outside declared slice scope: {', '.join(extra_files)}\n"
        "Verify whether each extra file is strictly necessary or represents scope creep.\n"
        if extra_files
        else ""
    )

    if declared_extra:
        extra_block += (
            f"\nDeclared extra files (not in the spec's list, unowned, named under 'Extra files' in the PR body): {', '.join(declared_extra)}\n"
            "The file list is not a hard limit: these are allowed. Verify only that each change is needed for the spec.\n"
        )

    prompt = (
        f"You are an independent strict code & plan-conformance reviewer for `{_cfg.REPO_MAIN}` PR #{num}.\n"
        f"PR Title: {pr.get('title')}\n"
        f"Branch: {pr.get('headRefName')} @ {pr.get('headRefOid')}\n"
        f"PR Body:\n{(pr.get('body') or '')[:4000]}\n\n"
        "Repo CI Note: `cockatrice-commander` runs GitHub CI (`Server Tests`) on `develop` pushes rather than PR events, so `ci:NONE` on a PR is expected and NOT an issue.\n\n"
        f"Deterministic Audit Output:\n{clean_audit}\n"
        f"{extra_block}"
        f"{spec_block}"
        f"{design_block}\n"
        "Review Checklist (PURE STATIC REVIEW — FAST):\n"
        f"- DO NOT run builds, tests, git commands, or shell commands. Inspect the diff below (and if truncated, read remaining lines from `{norm_path(diff_file)}` with `read_file`/`Read`), then return the structured JSON verdict promptly.\n"
        "BLOCKING — the only things that go in `issues`:\n"
        "1. A real bug you can show from the diff: wrong game behavior, broken undo/state symmetry, a crash, a refusal that skips gaplog::recordGap, or a card-name branch. Name the file and the input or card that goes wrong.\n"
        "2. Behavior that contradicts the Planned Spec or design doc, or a required part of the spec that is missing and not listed under `## Next` in the PR body.\n"
        "NOT BLOCKING — put these in `notes`, never in `issues`: missing or thin tests, style, naming, comments, formatting, refactor ideas, harmless extra changes, and anything you could not verify from the diff, which forms the slice chose to build first, and forms listed under `## Next` (those go to a follow-up slice; never ask for them in this PR). "
        "An empty Planned Spec is not an issue. If you are unsure whether something is a bug, it is a note.\n\n"
        "Return structured JSON matching the schema (via `finish` / StructuredOutput):\n"
        "- plan_conformance=false ONLY for a blocking item of type 2.\n"
        "- verdict='APPROVE' when issues=[] and risk!='high', even if there are notes.\n"
        "- verdict='REQUEST_CHANGES' ONLY when `issues` has at least one blocking item.\n"
        "- verdict='ESCALATE' ONLY for genuine architectural/design-doc deviations, high-risk bugs, or ambiguous rules questions (never escalate merely for `ci:NONE` or missing `## Still manual`).\n"
        "Do NOT edit any files or merge the PR.\n\n"
        f"PR Diff (non-test code first):\n```diff\n{prioritized_diff}\n```{truncated_note}"
    )

    gw = gateway or ModelGateway(
        requested_backend="auto",
        cfg={"reviewer_model": model},
        state={},
        ag_agent_fn=globals().get("agent"),
        log_fn=log,
    )
    role_spec = gw.resolve_role("review", model_override=model)

    async def _run_one(use_model: str) -> tuple[dict[str, Any], str, bool]:
        reviewer = gw.create_session(
            "review",
            system_prompt="",
            role_label=f"Review PR #{num}",
            schema=REVIEW_SCHEMA,
            cwd=SCRATCH_DIR,
            model_override=use_model,
        )
        try:
            res = await reviewer(prompt, timeout_sec=timeout_sec)
            return (normalize_review(res), reviewer.conversation_id or "", False)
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

    res, rcid, is_transient = await _run_one(role_spec["model"])
    tiebreaker = role_spec.get("tiebreaker_model") or ""
    if tiebreaker and tiebreaker != role_spec["model"] and (res.get("verdict") == "ESCALATE" or is_transient):
        log(f"[drain] PR #{num} primary review ({role_spec['model']}) escalated/errored — running {tiebreaker} tiebreaker")
        return await _run_one(tiebreaker)
    return (res, rcid, is_transient)


def extract_identifiers_from_issues(issues: list[str]) -> str:
    tokens: list[str] = []
    for text in issues:
        for tok in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]{3,}\b", text):
            if tok not in ("this", "that", "with", "from", "when", "instead", "without", "because", "return", "true", "false"):
                if tok not in tokens:
                    tokens.append(tok)
    return ",".join(tokens[:10])


def auto_queue_followup_item(
    queue: dict[str, Any],
    queue_path: str,
    pr: dict[str, Any],
    review: dict[str, Any],
    parent_item: dict[str, Any] | None,
) -> str | None:
    """Append a P1 follow-up slice into overnight-queue.json from REQUEST_CHANGES/issues on an externally merged PR."""
    num = int(pr["number"])
    branch = pr.get("headRefName") or f"pr-{num}"
    followup_slug = f"{branch}-fix-{num}"
    existing_slugs = {it["slug"] for it in queue.get("items", [])}
    if followup_slug in existing_slugs:
        return None
    if num == 1119 and "f1-7b-pause-fixes" in existing_slugs:
        return None

    issues = [x.strip() for x in (review.get("issues") or []) if x and x.strip()]
    if not issues:
        return None

    pr_paths = [(f.get("path") or "").replace("\\", "/") for f in (pr.get("files") or [])]
    non_test_files = [
        p for p in pr_paths
        if p and not p.startswith("tests/") and p != "docs/forge-coverage.md"
    ]
    if not non_test_files:
        return None

    rules_tests = [
        os.path.splitext(os.path.basename(p))[0]
        for p in pr_paths
        if p.startswith("tests/rules/") and p.endswith(".cpp") and p != "tests/rules/card_script_test.cpp"
    ]
    mc_tests = [
        os.path.splitext(os.path.basename(p))[0]
        for p in pr_paths
        if p.startswith("tests/movecard_tests/") and p.endswith(".cpp")
    ]

    is_foundation = (parent_item or {}).get("kind") == "foundation" or any(
        k in branch for k in ("f1-", "f2-", "f3-", "s4-", "s5-", "empty-mana")
    )
    item: dict[str, Any] = {
        "slug": followup_slug,
        "priority": 1 if is_foundation else 2,
        "kind": "foundation" if is_foundation else "wave",
        "title": f"Auto-followup fixes for merged PR #{num} ({branch})",
        "depends_on": [branch] if branch in existing_slugs or branch in {p["slug"] for p in queue.get("parent_in_flight", [])} else [],
        "outside_waves": f"Post-merge review follow-up fixes for PR #{num} ({branch})",
        "files": non_test_files,
        "grep": extract_identifiers_from_issues(issues),
        "sibling_tests": ["gap_guard_test"],
        "spec": (
            f"IN SCOPE: Fix concrete bugs found by static review of merged PR #{num} (`{branch}`) and add regression tests covering each fix:\n"
            + "\n".join(f"- {iss}" for iss in issues)
            + "\nOUT OF SCOPE: Do not expand beyond the listed issues or revert unrelated behavior from the merged PR."
        ),
    }
    if rules_tests:
        item["rules_test"] = rules_tests[0]
        item["sibling_tests"].extend(rules_tests[1:3])
    if mc_tests:
        item["movecard_test"] = mc_tests[0]
        item["sibling_tests"].extend(mc_tests[1:3])
    if parent_item and parent_item.get("design_doc"):
        item["design_doc"] = parent_item["design_doc"]
        item["design_lines"] = parent_item.get("design_lines", [])

    queue["items"].insert(0, item)
    save_json_atomic(queue_path, queue)
    log(f"[auto-pack] Queued `{followup_slug}` in overnight-queue.json ({len(issues)} issue(s) from PR #{num})")
    append_event("auto_queued_followup", {"slug": followup_slug, "pr": num, "issues": len(issues)})
    return followup_slug


async def run_pr_fix_agent(
    repo: str, pr: dict[str, Any], reason: str, *args: Any, **kwargs: Any
) -> tuple[dict[str, Any], str]:
    async with PR_FIX_SLOTS:
        await claim_working(pr["number"], f"fixing ({reason})")
        return await _run_pr_fix_agent(repo, pr, reason, *args, **kwargs)


async def _run_pr_fix_agent(
    repo: str,
    pr: dict[str, Any],
    reason: str,
    details: str,
    model: str,
    timeout_sec: int,
    *,
    is_conflict: bool = False,
    state: dict[str, Any] | None = None,
    gateway: ModelGateway | None = None,
) -> tuple[dict[str, Any], str]:
    num = pr["number"]
    branch = pr["headRefName"]
    slug = f"prfix-{num}-{int(time.time()) % 10000}"

    # Reuse the slice's warm worktree if it exists, is unprotected, and isn't actively claimed
    reused_wt = ""
    if state is not None:
        cand_wt = norm_path((state.get("slices", {}).get(branch, {}).get("worktree") or ""))
        if (
            cand_wt
            and os.path.isdir(cand_wt)
            and not is_protected_wt(cand_wt)
            and not os.path.isfile(os.path.join(cand_wt, ".slice-active"))
        ):
            reused_wt = cand_wt

    await detach_worktree_for_branch(branch)
    if reused_wt:
        wt = reused_wt
        try:
            with open(os.path.join(wt, ".slice-active"), "w", encoding="utf-8") as af:
                af.write(f"prfix-{num} {utc_now()}\n")
        except OSError:
            pass
        log(f"[drain] Reusing warm worktree {wt} for PR #{num}")
    else:
        rec = await run_cmd([BASH_BIN, f"{_cfg.script('recycle-worktree.sh')}", slug], timeout=90)
        if rec.returncode != 0:
            return ({"fixed": False, "summary": f"recycle-worktree failed: {rec.stderr.strip()[:200]}"}, "")
        wt = norm_path([ln.strip() for ln in rec.stdout.splitlines() if ln.strip()][-1])

    try:
        co = await run_cmd(
            ["git", "-C", wt, "fetch", "commander", branch],
            timeout=60,
        )
        if co.returncode != 0:
            return ({"fixed": False, "summary": f"git fetch {branch} failed"}, "")
        chk = await run_cmd(["git", "-C", wt, "checkout", "-B", branch, f"commander/{branch}"], timeout=45)
        if chk.returncode != 0:
            return ({"fixed": False, "summary": f"git checkout {branch} failed: {chk.stderr.strip()[:160]}"}, "")

        if is_conflict:
            task = (
                f"Resolve merge conflict for PR #{num} (branch `{branch}`) in worktree `{wt}`.\n"
                "Steps:\n"
                "1. Run `git fetch commander develop && git merge commander/develop`.\n"
                "2. Resolve conflicts cleanly (keep alphabetical order in tests/rules/CMakeLists.txt and tests/movecard_tests/test-list.cmake; never touch docs/forge-coverage.md).\n"
                "3. Run `python " + _cfg.PLANS_DIR + "/flash-gate.py --worktree " + wt + "` and targeted tests (`quiet-build.sh` + `quiet-test.sh` for tests modified by this PR + `gap_guard_test`).\n"
                "4. Commit (LF only, NO Co-Authored-By / Generated with) and `git push commander " + branch + "`.\n"
                "5. Call `finish` with fixed=true and the new head_sha. Do NOT merge the PR."
            )
        else:
            pr_non_test = [
                (f.get("path") or "").replace("\\", "/")
                for f in (pr.get("files") or [])
                if f.get("path") and not str(f.get("path")).startswith("tests/")
            ]
            pack_note = ""
            role_kind = "pr_conflict" if is_conflict else "pr_fix"
            gw = gateway or ModelGateway(
                requested_backend="auto",
                cfg={"pr_fixer_model": model, "reviewer_model": model},
                state=state or {},
                ag_agent_fn=globals().get("agent"),
                log_fn=log,
            )
            use_root_pack = gw.uses_root_pack_for(role_kind, model_override=model)
            if pr_non_test:
                grep_tok = extract_identifiers_from_issues([reason, *details.splitlines()[:8]])
                pcmd = [
                    sys.executable,
                    f"{_cfg.script('pack-flash.py')}",
                    "--slug",
                    branch,
                    "--worktree",
                    wt,
                    "--files",
                    ",".join(pr_non_test[:8]),
                    "--spec",
                    f"Fix PR #{num} issues:\n{reason}\n{details[:1200]}",
                ]
                if use_root_pack:
                    pcmd.extend(["--out", f"{wt}/.flash-pack.md"])
                if grep_tok:
                    pcmd.extend(["--grep", grep_tok])
                pres = await run_cmd(pcmd, timeout=120)
                if pres.returncode == 0:
                    fpath = f"{wt}/.flash-pack.md" if use_root_pack else f"{wt}/build/.flash-pack.md"
                    if not os.path.isfile(fpath):
                        fpath = f"{wt}/.flash-pack.md"
                    if os.path.isfile(fpath):
                        pack_note = f"Context pack with verbatim code hunks & idioms written to `{fpath}` — read it first.\n"

            task = (
                f"Fix issues on PR #{num} (branch `{branch}`) in worktree `{wt}`.\n"
                f"{pack_note}"
                f"Reason: {reason}\n"
                f"Details:\n{details[:8000]}\n\n"
                "Steps:\n"
                "1. Fix the exact reported issues cleanly without expanding scope, and add regression test(s) if missing.\n"
                "2. Strip any CRLF introduced by edits; verify LF endings.\n"
                "3. Iterate on the 1 primary new test target + `gap_guard_test` FIRST via `quiet-build.sh` + `quiet-test.sh`; compile/run additional sibling test targets ONCE at the end when all edits are final (NEVER build all).\n"
                "4. Run `python " + _cfg.PLANS_DIR + "/flash-gate.py --worktree " + wt + "` and fix every FAIL.\n"
                "5. Commit (NO Co-Authored-By / Generated with) and `git push commander " + branch + "`.\n"
                "6. Call `finish` (or return final structured JSON) with fixed=true and new head_sha. Do NOT merge the PR."
            )

        gw_run = gateway or ModelGateway(
            requested_backend="auto",
            cfg={"pr_fixer_model": model, "reviewer_model": model},
            state=state or {},
            ag_agent_fn=globals().get("agent"),
            log_fn=log,
        )
        fixer = gw_run.create_session(
            "pr_conflict" if is_conflict else "pr_fix",
            system_prompt="",
            role_label=f"Fix PR #{num} ({'rebase' if is_conflict else 'fix'})",
            schema=FIX_SCHEMA,
            cwd=wt,
            wt=wt,
            slug=slug,
            model_override=model,
        )
        # Run the fix in the slice worker's own session when its worktree is being reused: it already knows the code and spec
        if reused_wt and state is not None and hasattr(fixer, "resume"):
            orig = state.get("slices", {}).get(branch, {})
            if orig.get("cid") and orig.get("lane") is not None and norm_path(orig.get("worktree") or "") == reused_wt:
                fixer.resume(str(orig["cid"]), orig.get("lane"))
                log(f"[drain] PR #{num}: fix turn continues original worker session {str(orig['cid'])[:14]}")
        res = await fixer(task, timeout_sec=timeout_sec)
        return (res, fixer.conversation_id or "")
    except QuotaExhaustedError:
        raise
    except Exception as exc:
        return ({"fixed": False, "summary": f"PR fix agent failed: {exc}"}, "")
    finally:
        await release_worktree(wt, slug, archive=False)


# ---------------------------------------------------------------------------
# PR Drain Pass (serialized merges, non-blocking skips)
# ---------------------------------------------------------------------------


async def drain_one_pr(pr: dict[str, Any], queue: dict[str, Any], state: dict[str, Any], *args: Any) -> None:
    num = pr["number"]
    try:
        await _drain_one_pr(pr, queue, state, *args)
    finally:
        if num in PR_NOTED:
            PR_NOTED.discard(num)
            status = state["prs"].get(str(num), {}).get("status", "unknown")
            if pr_claims.holder(num) is None:
                await claim_note(num, f"Claim released by `runner-{os.getpid()}`. Status: {status}.")


def _is_non_blocking_file(path: str) -> bool:
    """Hot additive files that never serialize slices (mirrors owned.sh is_non_blocking)."""
    path = path.replace("\\", "/")
    return (
        fnmatch.fnmatch(path, "*script_support.cpp")
        or fnmatch.fnmatch(path, "*server_card_effects.cpp")
        or fnmatch.fnmatch(path, "*tests/*CMakeLists.txt")
        or fnmatch.fnmatch(path, "*tests/movecard_tests/test-list.cmake")
        or path in ("docs/forge-coverage.md", "docs/proto-registry.md")
    )


# ---------------------------------------------------------------------------
# Failure classification + transient retry (reliability 2026-12-20)
# ---------------------------------------------------------------------------

TRANSIENT_MAX_TRIES = 6  # worker-side transient failures (SQLite, git, network) before a slice is quarantined
PACK_MAX_TRIES = 3  # pack-flash failures per slice before that slice (only) is quarantined
PACK_BREAKER_WINDOW_SEC = 300
PACK_BREAKER_PAUSE_SEC = 420
_PACK_FAIL_TIMES: list[float] = []
_PACK_BREAKER_UNTIL = 0.0
WORKER_RULES_PATH = _cfg.WORKER_PROMPT_RULES


class PackFlashError(RuntimeError):
    def __init__(self, rc: int, err: str) -> None:
        super().__init__(f"pack-flash.py failed ({rc}): {err}")
        self.rc = rc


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


def note_pack_failure(slug: str) -> None:
    """Circuit breaker: several pack-flash failures in a short window means a shared cause (git ref/lock), so stop dispatching for a while."""
    global _PACK_BREAKER_UNTIL
    now = time.monotonic()
    _PACK_FAIL_TIMES.append(now)
    _PACK_FAIL_TIMES[:] = [t for t in _PACK_FAIL_TIMES if now - t <= PACK_BREAKER_WINDOW_SEC]
    if len(_PACK_FAIL_TIMES) >= 3 and now >= _PACK_BREAKER_UNTIL:
        _PACK_BREAKER_UNTIL = now + PACK_BREAKER_PAUSE_SEC
        log(f"[pack-breaker] {len(_PACK_FAIL_TIMES)} pack-flash failures in {PACK_BREAKER_WINDOW_SEC}s (last `{slug}`) - pausing new dispatch {PACK_BREAKER_PAUSE_SEC}s; no slice quarantined for it")


def pack_breaker_active() -> bool:
    return time.monotonic() < _PACK_BREAKER_UNTIL


async def pr_patch_id(repo: str, num: int) -> str:
    """`git patch-id --stable` of the PR diff: unchanged by a clean rebase (line offsets and index hashes are ignored)."""
    try:
        r = await run_cmd(["gh", "pr", "diff", str(num), "-R", repo], timeout=60)
        if r.returncode != 0 or not r.stdout.strip():
            return ""
        out = await asyncio.to_thread(
            subprocess.run,
            ["git", "patch-id", "--stable"],
            input=r.stdout,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        parts = (out.stdout or "").split()
        return parts[0] if out.returncode == 0 and parts else ""
    except Exception:
        return ""


def launch_order(items: list[dict[str, Any]], state: dict[str, Any]) -> list[dict[str, Any]]:
    """Order launch candidates: priority, then hotspot-first, then queue order.

    A slice on a file that many pending slices also touch heads a serial chain (one slice per
    file at a time), so starting it early keeps the chain from becoming the tail of the run.
    """
    pending = [it for it in items if state["slices"].get(it["slug"], {}).get("status", "pending") == "pending"]
    counts = collections.Counter(
        f for it in pending for f in set(it.get("files") or []) if not _is_non_blocking_file(f)
    )

    def heat(it: dict[str, Any]) -> int:
        return max((counts[f] for f in it.get("files") or [] if not _is_non_blocking_file(f)), default=0)

    index = {id(it): i for i, it in enumerate(items)}
    return sorted(items, key=lambda x: (int(x.get("priority", 2)), -heat(x), index[id(x)]))


def _wait_quota(gw: ModelGateway, rec: dict[str, Any]) -> bool:
    """True if a model step must wait for the quota cooldown (non-model drain steps keep going)."""
    if gw.in_quota_cooldown():
        rec["note"] = f"waiting on quota ({gw.quota_remaining_sec()}s)"
        return True
    return False


async def _drain_one_pr(
    pr: dict[str, Any],
    queue: dict[str, Any],
    state: dict[str, Any],
    queue_path: str,
    gw: ModelGateway,
) -> None:
    """Take one PR as far as it can go now: rebase, CI fix, review, then merge or fix."""
    cfg = queue["config"]
    repo = cfg["repo"]
    conflict_model = gw.resolve_role("pr_conflict")["model"]
    fix_model = gw.resolve_role("pr_fix")["model"]
    review_model = gw.resolve_role("review")["model"]

    items_by_slug = {it["slug"]: it for it in queue.get("items", [])}
    parent_by_slug = {it["slug"]: it for it in queue.get("parent_in_flight", [])}
    prs_state = state["prs"]

    def on_busy(num: int, who: str) -> None:
        if PR_BUSY_LOGGED.get(num) != who:
            PR_BUSY_LOGGED[num] = who
            log(f"[drain] PR #{num} is claimed by {who} — skipping")

    for pr in pr_claims.claimed([pr], f"runner-{os.getpid()}", os.getpid(), on_busy):
        PR_BUSY_LOGGED.pop(pr["number"], None)
        if pr.get("isDraft"):
            continue
        num = pr["number"]
        snum = str(num)
        branch = pr.get("headRefName") or ""
        head_sha = pr.get("headRefOid") or ""
        mergeable = (pr.get("mergeable") or "UNKNOWN").upper()
        ci_status, ci_fails = classify_ci(pr.get("statusCheckRollup"))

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

        # If quarantined at this exact head SHA, skip until a new commit arrives
        if rec.get("status") == "quarantined" and rec.get("quarantined_sha") == head_sha:
            continue

        # New commit clears previous quarantine
        if rec.get("status") == "quarantined" and rec.get("quarantined_sha") != head_sha:
            rec["status"] = "watching"

        # Match queue item (if any)
        item = items_by_slug.get(branch)
        parent_item = parent_by_slug.get(branch)
        if branch in state["slices"]:
            state["slices"][branch]["pr"] = num

        # 1. Conflict handling (auto-rebase does not count as slice failure)
        if mergeable == "CONFLICTING":
            if rec.get("conflict_turns", 0) < 2:
                if _wait_quota(gw, rec):
                    continue
                log(f"[drain] PR #{num} ({branch}) CONFLICTING — running auto-rebase ({conflict_model})")
                rec["conflict_turns"] = rec.get("conflict_turns", 0) + 1
                rec["status"] = "rebasing"
                save_state(state)
                try:
                    fres, fcid = await run_pr_fix_agent(
                        repo,
                        pr,
                        "Merge conflict with develop",
                        "",
                        conflict_model,
                        cfg.get("fix_timeout_sec", 3600),
                        is_conflict=True,
                        state=state,
                        gateway=gw,
                    )
                except QuotaExhaustedError as qexc:
                    gw.mark_quota_hit(qexc)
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

        # 2. CI Pending — skip without blocking
        if ci_status == "PENDING":
            rec["status"] = "ci_pending"
            rec["note"] = "waiting on CI"
            continue

        # 3. CI Failure — rerun once for flake, else targeted fix up to max_fix_turns
        if ci_status == "FAIL":
            reruns_for_sha = rec.setdefault("ci_reruns", {}).get(head_sha, 0)
            if reruns_for_sha < cfg["max_ci_reruns"]:
                log(f"[drain] PR #{num} CI failed ({','.join(ci_fails)}) — triggering 1 flake rerun")
                if await rerun_failed_ci(repo, head_sha):
                    rec["ci_reruns"][head_sha] = reruns_for_sha + 1
                    rec["status"] = "ci_rerun"
                    rec["note"] = "rerun triggered"
                    save_state(state)
                    continue

            if rec.get("fix_turns", 0) < cfg["max_fix_turns"]:
                if _wait_quota(gw, rec):
                    continue
                audit = await run_cmd(
                    [sys.executable, f"{_cfg.script('pr-audit-diff.py')}", "--ci-log", str(num)],
                    timeout=90,
                )
                log(f"[drain] PR #{num} CI still red — dispatching fixer ({fix_model}, turn {rec.get('fix_turns', 0) + 1})")
                rec["fix_turns"] = rec.get("fix_turns", 0) + 1
                rec["status"] = "fixing_ci"
                save_state(state)
                try:
                    fres, fcid = await run_pr_fix_agent(
                        repo,
                        pr,
                        f"CI checks failed: {', '.join(ci_fails)}",
                        audit.stdout + "\n" + audit.stderr,
                        fix_model,
                        cfg.get("fix_timeout_sec", 3600),
                        state=state,
                        gateway=gw,
                    )
                except QuotaExhaustedError as qexc:
                    gw.mark_quota_hit(qexc)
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
                if branch in state["slices"]:
                    state["slices"][branch]["status"] = "quarantined"
                    state["slices"][branch]["reason"] = rec["reason"]
                append_event("pr_quarantined", {"pr": num, "branch": branch, "reason": rec["reason"]})
                save_state(state)
            continue

        # 4. CI is GREEN or NONE (cockatrice-commander runs Server Tests on develop pushes, so PRs often have [no-pr-ci])
        if ci_status not in ("GREEN", "NONE"):
            rec["note"] = f"waiting (ci={ci_status}, mergeable={mergeable})"
            continue
        if mergeable == "UNKNOWN":
            # GitHub briefly reports UNKNOWN right after a sibling PR merges; re-poll once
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

        # Gate A: Deterministic pr-audit-diff.py
        audit = await run_cmd(
            [sys.executable, f"{_cfg.script('pr-audit-diff.py')}", str(num)],
            timeout=90,
        )
        audit_out = audit.stdout.strip()
        only_still_manual = (
            audit.returncode == 0
            and "Policy: FAIL=[STILL_MANUAL]" in audit_out
            and "CR_BYTES" not in audit_out
            and "ATTRIB" not in audit_out
        )
        if audit.returncode != 0 or ("Policy: FAIL" in audit_out and not only_still_manual):
            log(f"[drain] PR #{num} failed deterministic policy audit")
            if rec.get("fix_turns", 0) < cfg["max_fix_turns"]:
                if _wait_quota(gw, rec):
                    continue
                rec["fix_turns"] = rec.get("fix_turns", 0) + 1
                try:
                    fres, fcid = await run_pr_fix_agent(
                        repo,
                        pr,
                        "Deterministic policy audit failed",
                        audit_out,
                        fix_model,
                        cfg.get("fix_timeout_sec", 3600),
                        state=state,
                        gateway=gw,
                    )
                except QuotaExhaustedError as qexc:
                    gw.mark_quota_hit(qexc)
                    rec["fix_turns"] = max(0, rec.get("fix_turns", 1) - 1)
                    rec["status"] = "watching"
                    rec["note"] = "paused on quota"
                    save_state(state)
                    break
                rec["fixer_cid"] = fcid
                rec["status"] = "watching" if fres.get("fixed") else "quarantined"
                if not fres.get("fixed"):
                    rec["quarantined_sha"] = head_sha
                    rec["reason"] = f"Policy fail unfixed: {audit_out[:240]}"
            else:
                rec["status"] = "quarantined"
                rec["quarantined_sha"] = head_sha
                rec["reason"] = f"Policy audit failed: {audit_out[:240]}"
            save_state(state)
            continue

        # Gate B: Deterministic file scope check
        pr_files = [(f.get("path") or "").replace("\\", "/") for f in (pr.get("files") or [])]
        forbidden = [
            f for f in pr_files
            if f == "docs/forge-coverage.md" or os.path.basename(f) in (".slice-active", ".flash-pack.md", ".slice-pack.md")
        ]
        if forbidden:
            rec["status"] = "quarantined"
            rec["quarantined_sha"] = head_sha
            rec["reason"] = f"Forbidden file in PR: {', '.join(forbidden)}"
            save_state(state)
            continue

        extra_files: list[str] = []
        if item:
            allowed = set(item.get("files", [])) | {
                "libcockatrice_rules/libcockatrice/rules/script_support.cpp",
                "tests/rules/CMakeLists.txt",
                "tests/movecard_tests/test-list.cmake",
            }
            for f in pr_files:
                if f.startswith("tests/") or f in allowed:
                    continue
                # Allow new header/source pairs explicitly mentioned in spec (e.g., lose_abilities, server_lost_abilities)
                if item.get("slug") == "f3-pr5-lose-abilities" and (
                    "lose_abilities" in f or "server_lost_abilities" in f
                ):
                    continue
                extra_files.append(f)

        declared_extra: list[str] = []
        if extra_files:
            named = declared_extra_files(pr.get("body") or "", extra_files)
            free = await unowned_files(
                named, ignore=(f"#{num} ", f"CLAIM:{branch} ", f"CLAIM:prfix-{num}-")
            )
            declared_extra = [f for f in named if f in free]
            extra_files = [f for f in extra_files if f not in free]

        # The list is from the start of this pass: someone may have merged or pushed to the PR since
        now_res = await run_cmd(["gh", "pr", "view", str(num), "-R", repo, "--json", "state,headRefOid"], timeout=30)
        if now_res.returncode == 0:
            now = json.loads(now_res.stdout.lstrip("\ufeff") or "{}")
            if now.get("state") != "OPEN" or now.get("headRefOid") != head_sha:
                log(f"[drain] PR #{num} changed since this pass started ({now.get('state')}) — skipping until next pass")
                continue

        # Gate B2: Check live GitHub reviewDecision + external reviews/comments BEFORE AI review or merge
        ext_rev = await check_external_pr_reviews(repo, num, rec.get("handled_external_ids"), run_cmd)
        if ext_rev.get("ok"):
            if ext_rev.get("isDraft") or ext_rev.get("state") != "OPEN":
                continue
            if ext_rev.get("headRefOid") and ext_rev["headRefOid"] != head_sha:
                log(f"[drain] PR #{num} moved HEAD to {ext_rev['headRefOid'][:9]} — deferring to next pass")
                continue
            unaddr = ext_rev.get("unaddressed_ids") or []
            if unaddr:
                if rec.get("fix_turns", 0) < cfg["max_fix_turns"]:
                    if _wait_quota(gw, rec):
                        continue
                    log(f"[drain] PR #{num} has {len(unaddr)} unaddressed external review/comment(s) — dispatching fixer ({fix_model})")
                    rec["fix_turns"] = rec.get("fix_turns", 0) + 1
                    rec["status"] = "fixing_external_review"
                    save_state(state)
                    try:
                        fres, fcid = await run_pr_fix_agent(
                            repo,
                            pr,
                            "External GitHub review feedback",
                            ext_rev.get("feedback_text", ""),
                            fix_model,
                            cfg.get("fix_timeout_sec", 3600),
                            state=state,
                            gateway=gw,
                        )
                    except QuotaExhaustedError as qexc:
                        gw.mark_quota_hit(qexc)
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

        # Gate C: Independent fresh static code + plan-conformance review.
        # During a quota cooldown, a clean approval already given at this exact SHA is reused so
        # the merge can go ahead; with none, the PR waits for the cooldown to end.
        cached = rec.get("approved_review") if gw.in_quota_cooldown() else None
        rebase_cached = None
        ap = rec.get("approved_review")
        if not (cached and cached.get("sha") == head_sha) and ap and ap.get("patch_id") and ap.get("sha") != head_sha:
            cur_pid = await pr_patch_id(repo, num)
            if cur_pid and cur_pid == ap["patch_id"]:
                rebase_cached = ap
        if rebase_cached:
            log(f"[drain] PR #{num} ({branch}) head moved {str(rebase_cached.get('sha'))[:9]} -> {head_sha[:9]} with an identical patch-id (clean rebase) - reusing approval")
            rebase_cached["sha"] = head_sha
            review, rcid, is_transient = rebase_cached["review"], rebase_cached.get("rcid", ""), False
        elif cached and cached.get("sha") == head_sha:
            log(f"[drain] PR #{num} ({branch}) quota cooldown — reusing approval given at {head_sha[:9]}")
            review, rcid, is_transient = cached["review"], cached.get("rcid", ""), False
        elif _wait_quota(gw, rec):
            continue
        else:
            log(f"[drain] PR #{num} ({branch}) CI GREEN + Policy PASS — running independent review ({review_model})")
            await claim_working(num, "reviewing")
            try:
                review, rcid, is_transient = await review_pr_with_flash(
                    repo,
                    pr,
                    audit_out,
                    item,
                    extra_files,
                    review_model,
                    cfg["review_timeout_sec"],
                    only_still_manual=only_still_manual,
                    declared_extra=declared_extra,
                    gateway=gw,
                )
            except QuotaExhaustedError as qexc:
                gw.mark_quota_hit(qexc)
                rec["note"] = "paused on quota"
                save_state(state)
                break
        rec["reviewer_cid"] = rcid
        if is_transient:
            retries = rec.get("review_retries", 0) + 1
            rec["review_retries"] = retries
            if retries < 2:
                log(f"[drain] PR #{num} reviewer transient timeout ({retries}/2) — will retry next tick")
                rec["note"] = "reviewer timeout; retrying next tick"
                save_state(state)
                continue
        rec["reviewed_sha"] = head_sha
        verdict = review.get("verdict", "ESCALATE")
        risk = review.get("risk", "high")
        issues = review.get("issues") or []
        conforms = bool(review.get("plan_conformance", False))

        if verdict == "APPROVE" and conforms and risk != "high" and not issues:
            rec["approved_review"] = {"sha": head_sha, "review": review, "rcid": rcid, "patch_id": await pr_patch_id(repo, num)}
            # If PR body only lacked a "Still manual" section, append it cleanly before merge
            if only_still_manual:
                body_res = await run_cmd(["gh", "pr", "view", str(num), "-R", repo, "--json", "body"], timeout=30)
                if body_res.returncode == 0:
                    cur_body = (json.loads(body_res.stdout.lstrip("\ufeff") or "{}").get("body") or "").rstrip()
                    sm_note = (review.get("still_manual_note") or "Unsupported/out-of-scope edge cases continue to refuse cleanly with gaplog::recordGap.").strip()
                    new_body = f"{cur_body}\n\n## Still manual\n- {sm_note}\n"
                    await run_cmd(["gh", "pr", "edit", str(num), "-R", repo, "--body", new_body], timeout=30)

            # Gate D: Final live recheck (CHANGES_REQUESTED / draft / SHA), detach worktree, then serialized squash merge
            await detach_worktree_for_branch(branch)
            async with PR_MERGE_LOCK:
                merge_safe, merge_block_why = await verify_pr_merge_safe(repo, num, head_sha, run_cmd)
                if not merge_safe:
                    log(f"[drain] PR #{num} ({branch}) merge aborted: {merge_block_why}")
                    if "CHANGES_REQUESTED" in merge_block_why:
                        rec["status"] = "awaiting_rereview"
                        rec["rereview_sha"] = head_sha
                    rec["note"] = f"merge blocked: {merge_block_why}"[:120]
                    save_state(state)
                    continue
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
                if review.get("notes"):
                    note_body = "Review notes (did not block the merge):\n" + "\n".join(f"- {x}" for x in review["notes"])
                    try:
                        await run_cmd(["gh", "pr", "comment", str(num), "-R", repo, "--body", note_body], timeout=30)
                    except Exception as exc:
                        log(f"[warn] Could not post review notes on PR #{num}: {exc}")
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
                # Mark matching slice done & archive claim
                if branch in items_by_slug or branch in parent_by_slug or branch in state["slices"]:
                    srec = state["slices"].setdefault(branch, {})
                    queue_unfinished_part(branch, num, pr.get("body") or "", queue_path)
                    srec["status"] = "done"
                    srec.pop("transient_fails", None); srec.pop("pack_fails", None)
                    srec["pr"] = num
                    srec["merged_sha"] = head_sha
                    if parent_item:
                        await release_worktree(parent_item.get("worktree"), branch, archive=True)
                    else:
                        await release_worktree(srec.get("worktree"), branch, archive=True)
                else:
                    archive_claim(branch)

                # Keep main local repo ref fresh for merge-tree checks
                await run_cmd(["git", "-C", MAIN_REPO, "fetch", "-q", cfg["remote"], cfg["base_branch"]], timeout=60)
                append_event("pr_merged", {"pr": num, "branch": branch, "sha": head_sha, "reviewer_cid": rcid})
                save_state(state)
            else:
                log(f"[drain] gh pr merge #{num} failed: {mres.stderr.strip()[:200]}")
                rec["note"] = f"merge failed: {mres.stderr.strip()[:120]}"
                save_state(state)
        elif verdict == "REQUEST_CHANGES" and risk != "high" and rec.get("fix_turns", 0) < cfg["max_fix_turns"]:
            vr = await run_cmd(["gh", "pr", "view", str(num), "-R", repo, "--json", "state"], timeout=30)
            pr_state_now = (
                (json.loads(vr.stdout.lstrip("\ufeff") or "{}").get("state") or "").upper()
                if vr.returncode == 0
                else "OPEN"
            )
            if pr_state_now == "MERGED":
                rec["status"] = "merged_external"
                rec["external_checked"] = True
                auto_queue_followup_item(load_json_file(queue_path, queue), queue_path, pr, review, item or parent_item)
                save_state(state)
                continue

            log(f"[drain] PR #{num} REQUEST_CHANGES ({len(issues)} issue(s)) — auto-packing & dispatching fixer ({fix_model})")
            rec["fix_turns"] = rec.get("fix_turns", 0) + 1
            rec["status"] = "fixing_review"
            save_state(state)
            try:
                fres, fcid = await run_pr_fix_agent(
                    repo,
                    pr,
                    "Code review requested changes",
                    "\n".join(f"- {x}" for x in issues) + f"\nSummary: {review.get('summary', '')}",
                    fix_model,
                    cfg.get("fix_timeout_sec", 3600),
                    state=state,
                    gateway=gw,
                )
            except QuotaExhaustedError as qexc:
                gw.mark_quota_hit(qexc)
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
            append_event("pr_quarantined", {"pr": num, "branch": branch, "reason": rec["reason"], "reviewer_cid": rcid})
            save_state(state)


async def drain_open_prs(
    queue: dict[str, Any],
    state: dict[str, Any],
    drain_lock: asyncio.Lock,
    queue_path: str = DEFAULT_QUEUE_PATH,
    *,
    gateway: ModelGateway | None = None,
    wait: bool = True,
) -> list[dict[str, Any]]:
    """Start a task for every open PR that isn't already being handled. With wait, also see them through."""
    async with drain_lock:
        cfg = queue["config"]
        repo = cfg["repo"]
        listed_at = time.monotonic()
        open_prs = await list_prs(repo, "open", limit=60)
        gw = gateway or ModelGateway(
            requested_backend="auto",
            cfg=cfg,
            state=state,
            ag_agent_fn=globals().get("agent"),
            log_fn=log,
        )
        if not open_prs:
            return open_prs

        for pr in open_prs:
            if HOLD_REQUESTED:
                break
            num = pr["number"]
            sha = pr.get("headRefOid") or ""
            rec = state["prs"].get(str(num), {})
            if pr.get("isDraft") or num in PR_TASKS:
                continue
            if rec.get("status") == "quarantined" and rec.get("quarantined_sha") == sha:
                continue
            ended, last_sha = PR_LAST.get(num, (0.0, ""))
            # Skip if this list predates the end of its last task, or that task just looked at the same commit
            if num in PR_LAST and (ended >= listed_at or (last_sha == sha and time.monotonic() - ended < 60)):
                continue

            def finished(task: asyncio.Task[Any], num: int = num, sha: str = sha) -> None:
                PR_TASKS.pop(num, None)
                PR_LAST[num] = (time.monotonic(), sha)
                if not task.cancelled() and task.exception():
                    log(f"[warn] PR #{num} task raised error: {task.exception()}")

            task = asyncio.create_task(drain_one_pr(pr, queue, state, queue_path, gw))
            PR_TASKS[num] = task
            task.add_done_callback(finished)

    if wait:
        await asyncio.gather(*PR_TASKS.values(), return_exceptions=True)
        return await list_prs(repo, "open", limit=60)
    return open_prs


# ---------------------------------------------------------------------------
# Slice Worker Runner (isolated per slice, stateful fix turns)
# ---------------------------------------------------------------------------


async def run_slice_worker(
    item: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any],
    pack_lock: asyncio.Lock | None = None,
    *,
    gateway: ModelGateway | None = None,
    queue_path: str = DEFAULT_QUEUE_PATH,
) -> None:
    res: dict[str, Any] = {}
    slug = item["slug"]
    gw = gateway or ModelGateway(
        requested_backend="auto",
        cfg=cfg,
        state=state,
        ag_agent_fn=globals().get("agent"),
        log_fn=log,
    )
    uses_root_pack = gw.uses_root_pack_for("worker", item=item)
    worker_spec = gw.resolve_role("worker", item=item)
    srec = state["slices"].setdefault(slug, {"status": "running", "attempts": 0})
    srec["status"] = "running"
    srec["attempts"] = srec.get("attempts", 0) + 1
    srec["started_at"] = utc_now()
    srec["runner_pid"] = MY_PID
    srec["runner_created"] = MY_CREATED
    save_state(state)

    wt = ""
    worker = None
    try:
        # Step 1: Optional read-only audit (e.g., F3 PR 5 faceOf callers)
        audit_md = ""
        if item.get("needs_audit") and item.get("audit_prompt"):
            os.makedirs(SCRATCH_DIR, exist_ok=True)
            audit_file = os.path.join(SCRATCH_DIR, f"audit-{slug}.md")
            if os.path.isfile(audit_file):
                with open(audit_file, "r", encoding="utf-8", errors="replace") as f:
                    audit_md = f.read()
            else:
                audit_spec = gw.resolve_role("audit", item=item)
                log(f"[{slug}] Running read-only pre-implementation audit ({audit_spec['model']})...")
                auditor = gw.create_session(
                    "audit",
                    system_prompt="",
                    role_label=f"Audit {slug}",
                    schema={"type": "string"},
                    cwd=PROJECTS_DIR,
                    item=item,
                )
                audit_prompt = (
                    item["audit_prompt"]
                    + "\nDo NOT modify any files. Return a concise markdown audit report via `finish` (or StructuredOutput)."
                )
                audit_md = await auditor(audit_prompt, timeout_sec=cfg["review_timeout_sec"])
                with open(audit_file, "w", encoding="utf-8", newline="\n") as f:
                    f.write(audit_md + "\n")
                srec["audit_cid"] = auditor.conversation_id or ""
                log(f"[{slug}] Audit complete ({len(audit_md)} chars)")

        # Step 2: Pack + prepare clean worktree + claim (0 LLM)
        pack_cmd = [
            sys.executable,
            f"{_cfg.script('pack-flash.py')}",
            "--slug",
            slug,
            "--prepare-worktree",
            "--files",
            ",".join(item.get("files", [])),
            "--spec",
            item.get("spec", ""),
        ]
        if item.get("row"):
            pack_cmd.extend(["--row", item["row"]])
        elif item.get("outside_waves"):
            pack_cmd.extend(["--outside-waves", item["outside_waves"]])
        if item.get("grep"):
            pack_cmd.extend(["--grep", item["grep"]])
        if item.get("blockers"):
            pack_cmd.extend(["--blockers", item["blockers"]])
        for eh in item.get("extra_hunks", []):
            pack_cmd.extend(["--extra-hunk", eh])
        test_target = item.get("movecard_test") or item.get("rules_test") or ""
        if test_target:
            pack_cmd.extend(["--test-target", test_target])

        if pack_lock is not None:
            async with pack_lock:
                await cleanup_stale_branch(slug)
                pres = await run_cmd(pack_cmd, timeout=180)
        else:
            await cleanup_stale_branch(slug)
            pres = await run_cmd(pack_cmd, timeout=180)
        if pres.returncode == 3:
            # File collision caught cleanly at 0 tokens — return slice to pending for next tick
            log(f"[{slug}] Pack skipped (file collision): {pres.stderr.strip()[:160]}")
            srec["status"] = "pending"
            save_state(state)
            return
        if pres.returncode != 0:
            raise PackFlashError(pres.returncode, (pres.stderr.strip() or pres.stdout.strip())[:700])

        # Read worktree path from freshly written claim
        claim_path = os.path.join(CLAIMS_DIR, f"{slug}.json")
        claim = load_json_file(claim_path, {})
        wt = norm_path(claim.get("worktree") or "")
        if not wt or not os.path.isdir(wt):
            raise RuntimeError(f"pack-flash.py did not produce a valid worktree (got '{wt}')")
        srec["worktree"] = wt
        save_state(state)

        # Append design doc excerpt & audit report directly to .flash-pack.md.
        # Claude Code denies Read(./build/**), and placing `.flash-pack.md` at `<wt>/.flash-pack.md` works cleanly for OpenCode/Claude.
        build_pack_path = os.path.join(wt, "build", ".flash-pack.md")
        root_pack_path = os.path.join(wt, ".flash-pack.md")
        if uses_root_pack:
            if os.path.isfile(build_pack_path):
                shutil.move(build_pack_path, root_pack_path)
            pack_path = root_pack_path
        else:
            pack_path = build_pack_path if os.path.isfile(build_pack_path) else root_pack_path
        extra_sections: list[str] = []
        if item.get("design_doc"):
            excerpt = read_design_excerpt(item["design_doc"], item.get("design_lines", []))
            if excerpt:
                extra_sections.append(f"\n## Authoritative Design Doc ({item['design_doc']})\n\n{excerpt}\n")
        if audit_md:
            extra_sections.append(f"\n## Pre-Implementation Read-Only Audit\n\n{audit_md[:16000]}\n")
        if extra_sections and os.path.isfile(pack_path):
            with open(pack_path, "a", encoding="utf-8", newline="\n") as f:
                f.write("\n".join(extra_sections))

        # Step 3: Scaffold tests (0 LLM)
        targets: list[str] = []
        scaf_cmd = [
            sys.executable,
            f"{_cfg.script('scaffold-slice.py')}",
            "--worktree",
            wt,
            "--slug",
            slug,
            "--title",
            item.get("title", slug),
            "--desc",
            item.get("title", slug),
        ]
        if item.get("rules_test"):
            scaf_cmd.extend(["--rules-test", item["rules_test"]])
            targets.append(item["rules_test"])
        if item.get("movecard_test"):
            scaf_cmd.extend(["--movecard-test", item["movecard_test"]])
            targets.append(item["movecard_test"])
        if targets:
            sres = await run_cmd(scaf_cmd, timeout=60)
            if sres.returncode != 0:
                log(f"[{slug}] scaffold-slice warning: {sres.stderr.strip()[:200]}")

        siblings = item.get("sibling_tests", [])
        all_targets = " ".join(dict.fromkeys([*targets, *siblings, "gap_guard_test"]))

        # Step 4: Stateful worker (Turn 1 implement + up to max_fix_turns fix-ups)
        standing = (
            f"You are an autonomous Cockatrice slice worker implementing `{slug}` in worktree `{wt}`.\n"
            "STRICT RULES:\n"
            "- Stay inside the spec's scope. The files listed in `.flash-pack.md` are the expected set, not a hard limit (this overrides any 'edit only the listed files' wording). "
            f"Before editing an unlisted non-test file run `bash {PLANS_DIR}/owned.sh --blocking --claim {slug} {wt} <every listed file> <every extra file so far>` (--claim replaces your claim's file list, so pass them all). "
            "Exit 0: edit it, and name it with a one-line reason under a `## Extra files` heading in the PR body. "
            "Exit 1 (it prints an owner): do not edit it; report status='blocked'.\n"
            "- If you report 'blocked' because you need files, put their repo paths in `needed_files`.\n"
            "- NEVER modify `docs/forge-coverage.md`. NEVER add card-name branches. NEVER add Co-Authored-By or Generated with lines.\n"
            "- Web search, web fetch and interactive questions are DISABLED in this run (they cannot be answered and abort the run): never call WebSearch, WebFetch or a question tool; use the local repo, files and shell only.\n"
            "- Batch reads: read several files per step and prefer grep over re-reading; do not re-read a file you already have.\n"
            "- Shell calls that run `quiet-build.sh`, `quiet-test.sh` or `pre-pr.sh` MUST pass `timeout: 600000` (ms) in the shell tool call; the default is too short and the build would be killed.\n"
            "- Commit locally after each green test target so progress is never lost.\n"
            "- Keep context small: once your context passes roughly 150k tokens, stop exploring, commit what works, and finish the slice or report status='blocked' with a clear summary rather than continuing to grow the context.\n"
            "- Keep LF line endings only (strip \\r if edits introduce CRLF). Insert CMake entries alphabetically, never at EOF.\n"
            "- Call `gaplog::recordGap(...)` before any manual refusal.\n"
            "- Build ONLY named targets via `C:/Program Files/Git/bin/bash.exe " + _cfg.script('quiet-build.sh') + "` (NEVER build all, NEVER run compile-only.sh).\n"
            "- Run `python " + _cfg.PLANS_DIR + "/flash-gate.py --worktree " + wt + "` and `pre-pr.sh` before pushing.\n"
            "- Push branch `" + slug + "` to `commander` and open a PR against `develop` (`gh pr create -R " + _cfg.REPO_MAIN + " --base develop --head " + slug + " ...`). ALWAYS include a `## Still manual` section in the PR body listing what intentionally stays manual (required by pr-audit-diff.py). Do NOT merge the PR.\n"
            "- Always end by calling `finish` (or returning the structured JSON receipt)."
            + worker_prompt_rules()
        )
        worker = gw.create_session(
            "worker",
            system_prompt=standing,
            role_label=f"Slice {slug}",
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

        primary_target = targets[0] if targets else (siblings[0] if siblings else "card_script_test")
        turn1_prompt = (
            f"Read `{norm_path(pack_path)}` and the scaffolded test file(s) ({', '.join(targets) or 'create focused tests'}).\n"
            f"Title: {item.get('title')}\n"
            f"Primary test target for fast iteration: `{primary_target}`\n"
            f"Full final targets: `{all_targets}`\n\n"
            "Execute:\n"
            "1. Replace scaffold TODO tests with real behavioral tests covering all spec requirements (confirm they fail before your fix where practical).\n"
            "2. Implement the slice cleanly per the spec and design doc.\n"
            f"3. Iterate on ONLY `{primary_target}` first (`quiet-build.sh {wt} {primary_target}` and `quiet-test.sh {wt} {primary_target}`) so header edits do not rebuild siblings repeatedly.\n"
            f"4. Once code & headers are final, run `quiet-build.sh {wt} {all_targets}` + `quiet-test.sh {wt} {all_targets}`, `python {PLANS_DIR}/flash-gate.py --worktree {wt}`, commit (LF only), and run `pre-pr.sh {wt} {all_targets}`.\n"
            f"5. Push `commander {slug}` and open the PR on `{_cfg.REPO_MAIN}`.\n"
            "6. Call `finish` (or return structured JSON) with status='pr_opened', pr_number, head_sha, tests_passed, and summary."
        )

        log(f"[{slug}] Launching {worker_spec['backend']}:{worker_spec['model']} worker in {wt}")
        try:
            nudge_kw: dict[str, Any] = {}
            if worker_spec["backend"] == "opencode" and int(cfg.get("nudge_after_sec", 3600)) > 0:
                nudge_kw = {
                    "nudge_after_sec": int(cfg.get("nudge_after_sec", 3600)),
                    "nudge_prompt": (
                        "TIME CHECK: you have been working about an hour and the hard limit is near. Stop exploring now. "
                        f"Run `flash-gate.py` and the targeted tests once, commit (LF only), push `{slug}` to `commander`, "
                        "open the PR against `develop` (with a `## Still manual` section), and finish. If it cannot be done, "
                        "commit and push what works and report status='blocked' with a precise summary."
                    ),
                }
            res = await worker(
                turn1_prompt,
                timeout_sec=cfg["worker_timeout_sec"],
                stall_timeout_sec=int(cfg.get("stall_timeout_sec", 1080)),
                wt=wt,
                slug=slug,
                **nudge_kw,
            )
            srec["cid"] = worker.conversation_id or ""
        except (WorkerStalledError, asyncio.TimeoutError) as stall_exc:
            st_res = await run_cmd(["git", "-C", wt, "status", "--short"], timeout=30)
            log_res = await run_cmd(["git", "-C", wt, "log", "commander/develop..HEAD", "--oneline"], timeout=30)
            has_progress = bool(st_res.stdout.strip() or log_res.stdout.strip())
            if not has_progress:
                raise RuntimeError(f"Worker stalled/timed out with no edits in {wt}: {stall_exc}") from stall_exc
            log(f"[{slug}] {stall_exc} — preserving partial work in {wt} and launching fresh recovery agent")
            recovery = gw.create_session(
                "recovery",
                system_prompt=standing
                + "\nCRITICAL RECOVERY RULE: NEVER run bare `clang-format-diff` without `git diff ... |` (it hangs on stdin).\n",
                role_label=f"Unstick {slug}",
                schema=WORKER_SCHEMA,
                cwd=wt,
                item=item,
                wt=wt,
                slug=slug,
                watch_transcript=True,
            )
            worker = recovery
            rec_prompt = (
                f"The previous worker stalled/timed out after writing changes in `{wt}` ({stall_exc}).\n"
                f"Git status:\n{st_res.stdout[:1500]}\n"
                f"Commits:\n{log_res.stdout[:1000]}\n\n"
                f"Inspect `git diff`, finish verifying & formatting (NEVER bare clang-format-diff), run `quiet-build.sh {wt} {all_targets}` + `quiet-test.sh`, run `flash-gate.py` + `pre-pr.sh`, commit, push `{slug}`, open PR with `## Still manual`, and call `finish` (or return structured JSON)."
            )
            res = await recovery(
                rec_prompt,
                timeout_sec=cfg.get("fix_timeout_sec", 2400),
                stall_timeout_sec=int(cfg.get("stall_timeout_sec", 1080)),
                wt=wt,
                slug=slug,
            )
            srec["cid"] = recovery.conversation_id or ""
        save_state(state)

        # Verify locally + run up to max_fix_turns if gate fails or PR not yet opened
        for fix_idx in range(cfg["max_fix_turns"]):
            gate = await run_cmd([sys.executable, f"{PLANS_DIR}/flash-gate.py", "--worktree", wt], timeout=45)
            pr_list = await list_prs(cfg["repo"], "open", limit=60)
            matched_pr = next((p for p in pr_list if p.get("headRefName") == slug), None)

            if gate.returncode == 0 and matched_pr and res.get("status") == "pr_opened":
                srec["status"] = "pr_open"
                srec.pop("transient_fails", None); srec.pop("pack_fails", None)
                srec["pr"] = matched_pr["number"]
                srec["head_sha"] = matched_pr.get("headRefOid", "")
                srec["summary"] = res.get("summary", "")[:240]
                log(f"[{slug}] PR #{matched_pr['number']} opened & passed flash-gate.py!")
                append_event("slice_pr_opened", {"slug": slug, "pr": matched_pr["number"], "cid": srec["cid"]})
                # Detach worktree & archive claim since GitHub PR now tracks file ownership in owned.sh
                await release_worktree(wt, slug, archive=True, clean=True)
                save_state(state)
                return

            if res.get("status") == "blocked":
                raise RuntimeError(f"Worker reported blocked: {res.get('blocker') or res.get('summary')}")

            problems: list[str] = []
            if gate.returncode != 0:
                problems.append(f"flash-gate.py FAILED:\n{gate.stdout}\n{gate.stderr}")
            if not matched_pr:
                problems.append(f"No open PR found on branch `{slug}` yet.")
            if res.get("status") != "pr_opened":
                problems.append(f"Worker returned status={res.get('status')}: {res.get('summary')}")

            log(f"[{slug}] Post-turn check failed — sending fix turn {fix_idx + 1}/{cfg['max_fix_turns']}")
            fix_prompt = (
                "Your previous turn did not finish cleanly:\n"
                + "\n".join(problems)[:6000]
                + f"\n\nFix these exact issues in `{wt}`, rerun `flash-gate.py` + targeted tests, commit, push `{slug}`, ensure the PR is open, and call `finish` (or return structured JSON)."
            )
            res = await worker(fix_prompt, timeout_sec=cfg["worker_timeout_sec"])
            srec["cid"] = worker.conversation_id or srec.get("cid", "")
            save_state(state)

        # Final verification after fix turns
        gate = await run_cmd([sys.executable, f"{PLANS_DIR}/flash-gate.py", "--worktree", wt], timeout=45)
        pr_list = await list_prs(cfg["repo"], "open", limit=60)
        matched_pr = next((p for p in pr_list if p.get("headRefName") == slug), None)
        if gate.returncode == 0 and matched_pr:
            srec["status"] = "pr_open"
            srec.pop("transient_fails", None); srec.pop("pack_fails", None)
            srec["pr"] = matched_pr["number"]
            srec["head_sha"] = matched_pr.get("headRefOid", "")
            srec["summary"] = res.get("summary", "")[:240]
            log(f"[{slug}] PR #{matched_pr['number']} opened after fix turns!")
            append_event("slice_pr_opened", {"slug": slug, "pr": matched_pr["number"], "cid": srec["cid"]})
            await release_worktree(wt, slug, archive=True, clean=True)
            save_state(state)
            return

        raise RuntimeError(
            f"Slice did not pass gate/open PR after {cfg['max_fix_turns']} fix turns "
            f"(gate={gate.returncode}, pr={matched_pr['number'] if matched_pr else 'none'}, summary={res.get('summary', '')[:160]})"
        )

    except QuotaExhaustedError as qexc:
        gw.mark_quota_hit(qexc)
        srec["status"] = "pending"
        srec["attempts"] = max(0, srec.get("attempts", 1) - 1)
        srec["note"] = "paused on quota"
        # Release the claim: pack-flash.py writes a fresh one on relaunch, and a kept claim
        # blocks this slug (and any slice sharing its files) via owned.sh forever.
        await release_worktree(wt, slug, archive=True)
        save_state(state)
    except Exception as exc:
        reason = str(exc)[:400]
        # Transient failures (SQLite, git, pack-flash, network) retry with capped backoff and never pause the
        # fleet; only a failure that keeps repeating quarantines this one slice.
        is_pack = isinstance(exc, PackFlashError)
        kind = classify_failure_text(reason)
        if is_pack or kind == "transient":
            key, cap = ("pack_fails", PACK_MAX_TRIES) if is_pack else ("transient_fails", TRANSIENT_MAX_TRIES)
            n = int(srec.get(key, 0)) + 1
            srec[key] = n
            if is_pack:
                note_pack_failure(slug)
            if n < cap:
                wait = transient_backoff_sec(n)
                log(f"[{slug}] transient failure ({key} {n}/{cap}) - retry in {wait}s, no quarantine: {reason[:200]}")
                srec["status"] = "pending"
                srec["attempts"] = max(0, srec.get("attempts", 1) - 1)
                srec["note"] = f"transient: {reason[:160]}"
                srec["retry_after"] = time.time() + wait
                append_event("slice_transient_retry", {"slug": slug, "n": n, "reason": reason[:300]})
                await release_worktree(wt, slug, archive=True)
                save_state(state)
                return
        log(f"[{slug}] QUARANTINED: {reason}")
        srec["status"] = "quarantined"
        srec["reason"] = reason
        append_event("slice_quarantined", {"slug": slug, "reason": reason, "cid": srec.get("cid", "")})
        # Always release worktree so other slices aren't starved
        await release_worktree(wt, slug, archive=True, clean=True)
        save_state(state)
        if res.get("status") == "blocked":
            try:
                if not await auto_respec_blocked(item, res, queue_path):
                    skip_blocked_slice(slug, queue_path)
            except Exception as respec_exc:
                log(f"[auto-respec] `{slug}` failed: {respec_exc}")
    finally:
        if worker is not None:
            del worker


# ---------------------------------------------------------------------------
# Reconcile state with live GitHub + claims
# ---------------------------------------------------------------------------


async def reconcile_state(
    queue: dict[str, Any],
    state: dict[str, Any],
    queue_path: str = DEFAULT_QUEUE_PATH,
    *,
    review_external: bool = True,
    gateway: ModelGateway | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    cfg = queue["config"]
    repo = cfg["repo"]
    merged_prs = await list_prs(repo, "merged", limit=100)
    open_prs = await list_prs(repo, "open", limit=60)
    claims = load_active_claims()

    merged_branches = {p.get("headRefName"): p for p in merged_prs if p.get("headRefName")}
    open_branches = {p.get("headRefName"): p for p in open_prs if p.get("headRefName")}

    items_by_slug = {it["slug"]: it for it in queue.get("items", [])}
    all_tracked = [it["slug"] for it in queue.get("parent_in_flight", [])] + [
        it["slug"] for it in queue.get("items", [])
    ]
    parent_by_slug = {it["slug"]: it for it in queue.get("parent_in_flight", [])}

    for slug in all_tracked:
        srec = state["slices"].setdefault(slug, {"status": "pending"})
        if slug in merged_branches:
            mpr = merged_branches[slug]
            if srec.get("status") != "done":
                queue_unfinished_part(slug, int(mpr["number"]), mpr.get("body") or "", queue_path)
                srec["status"] = "done"
                srec.pop("transient_fails", None); srec.pop("pack_fails", None)
                srec["pr"] = mpr["number"]
                log(f"[reconcile] `{slug}` already merged via PR #{mpr['number']}")
                if slug in parent_by_slug:
                    await release_worktree(parent_by_slug[slug].get("worktree"), slug, archive=True)
                else:
                    archive_claim(slug)

            mnum = str(mpr["number"])
            prec = state["prs"].setdefault(mnum, {"branch": slug, "title": mpr.get("title", ""), "status": "merged_external"})
            msha = mpr.get("headRefOid") or ""
            is_interesting = (slug in parent_by_slug) or ((items_by_slug.get(slug) or {}).get("kind") == "foundation")
            if (
                review_external
                and is_interesting
                and prec.get("status") != "merged"
                and not prec.get("external_checked")
                and mpr["number"] != 1119
            ):
                log(f"[reconcile] External merge detected for PR #{mnum} (`{slug}`) — running post-merge static review")
                audit = await run_cmd([sys.executable, f"{_cfg.script('pr-audit-diff.py')}", mnum], timeout=60)
                only_sm = "Policy: FAIL=[STILL_MANUAL]" in audit.stdout and "CR_BYTES" not in audit.stdout and "ATTRIB" not in audit.stdout
                gw_rec = gateway or ModelGateway(
                    requested_backend="auto",
                    cfg=cfg,
                    state=state,
                    ag_agent_fn=globals().get("agent"),
                    log_fn=log,
                )
                if not gw_rec.in_quota_cooldown():
                    rev_model = gw_rec.resolve_role("review")["model"]
                    try:
                        review, rcid, is_transient = await review_pr_with_flash(
                            repo,
                            mpr,
                            audit.stdout,
                            items_by_slug.get(slug) or parent_by_slug.get(slug),
                            [],
                            rev_model,
                            cfg["review_timeout_sec"],
                            only_still_manual=only_sm,
                            gateway=gw_rec,
                        )
                    except QuotaExhaustedError as qexc:
                        gw_rec.mark_quota_hit(qexc)
                        review, rcid, is_transient = ({}, "", True)
                    prec["reviewer_cid"] = rcid
                    prec["reviewed_sha"] = msha
                    if not is_transient:
                        prec["external_checked"] = True
                        if review.get("issues"):
                            auto_queue_followup_item(
                                queue,
                                queue_path,
                                mpr,
                                review,
                                items_by_slug.get(slug) or parent_by_slug.get(slug),
                            )
        elif slug in open_branches:
            if srec.get("status") not in ("done", "quarantined"):
                srec["status"] = "pr_open"
                srec.pop("transient_fails", None); srec.pop("pack_fails", None)
                srec["pr"] = open_branches[slug]["number"]
        elif slug in parent_by_slug:
            # Still running in parent session if its claim exists
            if slug in claims:
                srec["status"] = "parent_in_flight"
            elif srec.get("status") == "parent_in_flight":
                # Claim disappeared without merge/open PR — leave as pending_external
                srec["status"] = "parent_cleared"

    save_state(state)
    return (open_prs, claims)


# ---------------------------------------------------------------------------
# Main progress-first scheduler loop
# ---------------------------------------------------------------------------


def configure_runtime_paths(
    runtime_args: dict[str, Any],
    effective_backend: str,
) -> None:
    global STATE_PATH, LOG_PATH, STATUS_MD_PATH, STOP_FILE_PATH, CONTROL_FILE_PATH
    shared = bool(runtime_args.get("shared_state", False))
    if shared:
        prefix = "overnight"
    elif effective_backend == "opencode":
        prefix = "overnight-runner"
    elif effective_backend == "claude":
        prefix = "overnight-claude"
    else:
        prefix = "overnight"
    STATE_PATH = str(runtime_args.get("state_path") or f"{PLANS_DIR}/{prefix}-state.json")
    LOG_PATH = str(runtime_args.get("log_path") or f"{PLANS_DIR}/{prefix}-log.jsonl")
    STATUS_MD_PATH = str(runtime_args.get("status_path") or f"{PLANS_DIR}/{prefix}-status.md")
    STOP_FILE_PATH = str(runtime_args.get("stop_file") or f"{PLANS_DIR}/{prefix}-stop")
    CONTROL_FILE_PATH = str(runtime_args.get("control_file") or f"{PLANS_DIR}/{prefix}-control.json")


def parse_cli_args(argv: list[str] | None = None) -> dict[str, Any]:
    parser = argparse.ArgumentParser(description="SubQ Agent / OpenCode Cockatrice overnight slice orchestrator")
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
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--drain-only", action="store_true")
    parser.add_argument("--no-refill", action="store_true")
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

    max_hours = float(rargs.get("max_hours") or cfg.get("max_runtime_hours", 12.0))
    deadline = time.monotonic() + max_hours * 3600.0

    state = load_state()
    recover_interrupted_work(state, shared=bool(rargs.get("shared_state", False)))
    if peers := live_peer_slices(state):
        log(f"[handoff] Another runner still owns {len(peers)} running slice(s): {', '.join(sorted(peers))}; leaving them and their opencode sessions alone")
    elif gateway_disarmed := disarm_stale_ar_sessions():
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
    pack_lock = asyncio.Lock()

    phase(f"Reconcile & Preflight ({gateway.backend})")
    open_prs, claims = await reconcile_state(
        queue,
        state,
        queue_path,
        review_external=not dry_run,
        gateway=gateway,
    )
    ram_gb = get_free_ram_gb()
    active_wts = count_active_local_worktrees()
    rev_spec = gateway.resolve_role("review")
    wrk_spec = gateway.resolve_role("worker")
    log(
        f"Queue loaded ({gateway.backend}: worker={wrk_spec['model']}, review={rev_spec['model']}): "
        f"{len(queue['items'])} items | RAM={ram_gb:.2f}GB | "
        f"open PRs={len(open_prs)} | active claims={len(claims)} | active worktrees={active_wts}"
    )

    # Validate DAG (no unknown dependencies or cycles)
    known_slugs = {it["slug"] for it in queue["items"]} | {it["slug"] for it in queue.get("parent_in_flight", [])}
    bad_deps = []
    for it in queue["items"]:
        for dep in it.get("depends_on", []):
            if dep not in known_slugs:
                bad_deps.append(f"{it['slug']}->{dep}")
    if bad_deps:
        raise RuntimeError(f"Unknown dependencies in queue: {', '.join(bad_deps)}")

    write_status_md(queue, state, open_prs, set(), gateway=gateway)

    if dry_run:
        ready_preview = []
        blocked_preview = []
        for it in sorted(queue["items"], key=lambda x: x.get("priority", 2)):
            s = it["slug"]
            st = state["slices"].get(s, {}).get("status", "pending")
            if st != "pending":
                continue
            unmet = [d for d in it.get("depends_on", []) if state["slices"].get(d, {}).get("status") != "done"]
            if unmet:
                blocked_preview.append(f"{s} (waits: {','.join(unmet)})")
                continue
            ok, why = await check_owned_blocking(it.get("files", []))
            if ok:
                ready_preview.append(s)
            else:
                blocked_preview.append(f"{s} (owned: {why})")
        summary = {
            "mode": "dry_run",
            "backend": gateway.backend,
            "worker_model": wrk_spec["model"],
            "reviewer_model": rev_spec["model"],
            "state_path": STATE_PATH,
            "free_ram_gb": round(ram_gb, 2),
            "open_prs": len(open_prs),
            "active_worktrees": active_wts,
            "ready_now": ready_preview,
            "blocked_now": blocked_preview[:10],
            "status_md": STATUS_MD_PATH,
        }
        log(f"DRY RUN OK ({gateway.backend}): ready_now={ready_preview}")
        return summary

    if drain_only:
        phase(f"Drain Only ({gateway.backend})")
        open_prs = await drain_open_prs(queue, state, drain_lock, queue_path, gateway=gateway)
        write_status_md(queue, state, open_prs, set(), gateway=gateway)
        return {
            "mode": "drain_only",
            "backend": gateway.backend,
            "merged_this_run": len(state.get("merged_prs", [])),
            "open_prs_remaining": len(open_prs),
        }

    phase(f"Overnight Autonomous Loop ({gateway.backend})")
    running_tasks: dict[asyncio.Task[Any], str] = {}
    launched_count = 0
    auto_refill = (not bool(rargs.get("no_refill", False))) and gateway.backend == "opencode" and max_slices == 0
    refill_mgr = RefillController(
        repo_kind="cockatrice",
        queue_path=queue_path,
        state_path=STATE_PATH,
    )

    async def _launch_pass() -> int:
        """Fill free worker slots (RAM guard, quota, stop/hold, deps, ownership). Returns the free slots left."""
        nonlocal launched_count
        stop_requested = os.path.isfile(STOP_FILE_PATH)
        free_slots = 0
        launched_this_tick = 0
        if not stop_requested and not HOLD_REQUESTED and not gateway.in_quota_cooldown() and not pack_breaker_active() and (max_slices == 0 or launched_count < max_slices):
            # Compute effective capacity respecting both runner tasks & external active worktrees
            local_wts = count_active_local_worktrees()
            in_flight_total = max(len(running_tasks), local_wts)
            ram_gb = get_free_ram_gb()
            max_workers = max_workers_override if max_workers_override > 0 else int(cfg.get("max_concurrent_workers", 5))
            min_ram = float(cfg.get("min_free_ram_gb", 3.0))

            if ram_gb < min_ram:
                log(f"[throttle] Free RAM {ram_gb:.2f}GB < {min_ram:.1f}GB — waiting before new launch")
            else:
                free_slots = max(0, max_workers - in_flight_total)
                if free_slots > 0:
                    candidates = launch_order(queue["items"], state)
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
                        if gateway.item_in_quota_cooldown("worker", it):  # e.g. a Sonnet slice during a Claude cap
                            continue
                        # Check DAG dependencies, from disk: a merge since this tick's reload may have put an
                        # unfinished part in front of this slice
                        disk_items = load_json_file(queue_path, queue)["items"]
                        it = next((x for x in disk_items if x["slug"] == s), it)
                        unmet = [
                            d for d in it.get("depends_on", [])
                            if state["slices"].get(d, {}).get("status") != "done"
                        ]
                        if unmet:
                            continue
                        # Check live file ownership (open PRs + active claims)
                        ok, _why = await check_owned_blocking(it.get("files", []))
                        if not ok:
                            continue
                        # Double-check RAM before each individual launch
                        if get_free_ram_gb() < min_ram:
                            log("[throttle] RAM dipped below threshold mid-batch; pausing further spawns")
                            break

                        task = asyncio.create_task(
                            run_slice_worker(it, cfg, state, pack_lock, gateway=gateway, queue_path=queue_path)
                        )
                        running_tasks[task] = s
                        launched_count += 1
                        launched_this_tick += 1
                        free_slots -= 1
                        log(f"[schedule] Dispatched `{s}` (P{it.get('priority', 2)}) — active runner tasks: {len(running_tasks)}")
                        # Brief stagger so pack-flash.py claim writes serialize cleanly
                        await asyncio.sleep(5)
        return free_slots

    while time.monotonic() < deadline:
        refill_done = refill_mgr.poll_task(log)
        if refill_done and refill_done.get("added_count", 0) > 0:
            log(f"[refill:cockatrice] Loaded {refill_done['added_count']} new slices into queue")

        # Reload queue each tick so the owner or refill can edit priorities/items live on disk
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

        # Pick up what a runner on the other side of a handoff saved, and requeue slices of one that died
        try:
            save_state(state)
            recover_interrupted_work(state, shared=bool(rargs.get("shared_state", False)), dead_owners_only=True)
        except Exception as exc:
            log(f"[warn] State sync raised error: {exc}")

        # 1. Reconcile + keep PR drain running asynchronously so a slow PR fix doesn't freeze worker launches
        if HANDOFF_REQUESTED:
            open_prs = []  # the new runner reconciles and drains; this one only finishes its slices
        else:
            open_prs, _ = await reconcile_state(
                queue, state, queue_path, review_external=True, gateway=gateway
            )
        if open_prs and not HOLD_REQUESTED:
            try:
                await drain_open_prs(queue, state, drain_lock, queue_path, gateway=gateway, wait=False)
            except Exception as exc:
                log(f"[warn] PR drain pass raised error: {exc}")
            await asyncio.sleep(1)

        # 2. Launch unblocked slices if stop switch not set, not cooling down on quota, and slots + RAM available
        stop_requested = os.path.isfile(STOP_FILE_PATH)
        free_slots = await _launch_pass()

        write_status_md(queue, state, open_prs, set(running_tasks.values()), gateway=gateway)

        # 3. Auto-refill when launchable slices run low or queue empties, then check termination
        pending_actionable = [
            it["slug"]
            for it in queue["items"]
            if state["slices"].get(it["slug"], {}).get("status", "pending") == "pending"
            and not any(
                state["slices"].get(d, {}).get("status") == "quarantined"
                for d in it.get("depends_on", [])
            )
        ]
        parent_active = [
            it["slug"]
            for it in queue.get("parent_in_flight", [])
            if state["slices"].get(it["slug"], {}).get("status") == "parent_in_flight"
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
            draining_empty = (not pending_actionable) and (not running_tasks) and (not active_open_prs) and (not parent_active)
            # If free_slots > 0 remained after scheduling loop, ready_launchable was effectively exhausted
            ready_est = 1 if free_slots == 0 else 0
            if refill_mgr.can_trigger(
                ready_launchable=ready_est,
                free_slots=free_slots,
                pending_total=len(pending_actionable),
                draining_empty=draining_empty,
            ):
                refill_mgr.start(
                    need=max(free_slots + 2, 6),
                    gateway=gateway,
                    state=state,
                    log_fn=log,
                )

        if not running_tasks and not PR_TASKS and not active_open_prs and not parent_active and refill_mgr.task is None:
            if stop_requested or (max_slices > 0 and launched_count >= max_slices):
                log("[done] Queue drained or stop condition reached cleanly.")
                break
            if not pending_actionable and ((not auto_refill) or refill_mgr.marked_exhausted):
                log("[done] Queue drained and no further Agent refill slices available.")
                break

        # 4. Wait for either the first worker/drain/refill task to complete OR drain_interval_sec
        poll_sec = int(cfg.get("drain_interval_sec", 90))
        wait_targets: set[asyncio.Task[Any]] = set(running_tasks.keys())
        wait_targets.update(PR_TASKS.values())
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
                if dt in running_tasks:  # PR tasks log their own errors
                    slug_done = running_tasks.pop(dt)
                    try:
                        dt.result()
                    except Exception as exc:
                        log(f"[warn] Task `{slug_done}` raised unhandled exception: {exc}")
                    # Backfill the freed slot right away (same RAM/quota/ownership guards) instead of after the next reconcile+drain
                    try:
                        await _launch_pass()
                    except Exception as exc:
                        log(f"[warn] Backfill launch after `{slug_done}` raised error: {exc}")
        else:
            sleep_for = min(poll_sec, gateway.quota_remaining_sec()) if gateway.in_quota_cooldown() else poll_sec
            await asyncio.sleep(max(10, sleep_for))

        if HOLD_REQUESTED and not running_tasks and not PR_TASKS and refill_mgr.task is None:
            log("[hold] No agents running; exiting at a phase boundary.")
            break

    # Graceful final wait for any remaining running workers if deadline hit
    if refill_mgr.task is not None:
        await asyncio.gather(refill_mgr.task, return_exceptions=True)
    if PR_TASKS:
        await asyncio.gather(*PR_TASKS.values(), return_exceptions=True)
    if running_tasks:
        log(f"[shutdown] Waiting for {len(running_tasks)} in-flight worker(s) to finish cleanly...")
        await asyncio.gather(*running_tasks.keys(), return_exceptions=True)
        if not HANDOFF_REQUESTED:  # after a handoff the new runner drains PRs
            open_prs = await drain_open_prs(queue, state, drain_lock, queue_path, gateway=gateway)

    write_status_md(queue, state, open_prs, set(), gateway=gateway)
    return {
        "mode": "overnight",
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
