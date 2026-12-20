#!/usr/bin/env python3
"""Unified model dispatch gateway for Cockatrice slice orchestration (SubQ Agent + Claude + Antigravity).

Routes agent sessions seamlessly between:
  - OpenCode CLI (`opencode.exe run --standalone --archived --auto -m opencode-go/example-model --format json`)
  - Antigravity `run_workflow` subagents (`agent(...)` callable injected by host)
  - Standalone / hybrid Claude Max CLI (`claude -p --model haiku|sonnet|opus`)

All scheduling, ownership, packing, auditing, gating, and PR merging stay in ONE
orchestrator (`desktop-runner.py`); only model/session dispatch swaps here.
"""

from __future__ import annotations

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import asyncio
import datetime
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from typing import Any, Callable

PLANS_DIR = _cfg.PLANS_DIR
BRAIN_DIR = _cfg.BRAIN_DIR
CLAUDE_PROJECTS_DIR = _cfg.CLAUDE_PROJECTS_DIR

_OC = _cfg.backend("opencode")
_CL = _cfg.backend("claude")
_CLM = _CL.get("models", {})
DEFAULT_OPENCODE_EXE = _OC.get("command", "opencode")
DEFAULT_AGENT_MODEL = _OC.get("default_model") or _cfg.AGENT_RUNNER_MODEL
DEFAULT_DESKTOP_OPENCODE_DB = os.path.expanduser("~/.local/share/opencode/opencode.db")
AGENT_RUNNER_OPENCODE_ROOT = f"{PLANS_DIR}/opencode-data"
AGENT_RUNNER_OPENCODE_DATA_HOME = f"{AGENT_RUNNER_OPENCODE_ROOT}/data"
AGENT_RUNNER_OPENCODE_STATE_HOME = f"{AGENT_RUNNER_OPENCODE_ROOT}/state"
OPENCODE_DB_PATH = f"{AGENT_RUNNER_OPENCODE_DATA_HOME}/opencode/opencode.db"
OPENCODE_AUTH_TABLES = (
    "account",
    "account_state",
    "control_account",
    "credential",
    "env_secret",
    "kv",
    "machine",
    "migration",
    "permission",
)
_ISO_DB_INIT_LOCK = threading.Lock()

# Lanes: every opencode session gets a data dir (and so a SQLite DB) of its own, picked from a pool,
# so concurrent workers stop failing with "database is locked" on one shared 600 MB store.
AGENT_RUNNER_OPENCODE_LANES_ROOT = f"{AGENT_RUNNER_OPENCODE_ROOT}/lanes"
WORKER_CONFIG_PATH = _cfg.OPENCODE_WORKER_CONFIG
OPENCODE_LANES = max(1, int(os.environ.get("AGENT_RUNNER_OPENCODE_LANES", str(_OC.get("lanes", 10)))))
_LANE_ACTIVE: dict[int, int] = {}


def lane_data_home(lane: int) -> str:
    return f"{AGENT_RUNNER_OPENCODE_LANES_ROOT}/{lane}/data"


def lane_db_path(lane: int | None) -> str:
    return OPENCODE_DB_PATH if lane is None else f"{lane_data_home(lane)}/opencode/opencode.db"


def all_opencode_db_paths() -> list[str]:
    paths = [OPENCODE_DB_PATH] + [lane_db_path(n) for n in range(OPENCODE_LANES)]
    return [p for p in paths if os.path.isfile(p)]


def _seed_opencode_db(src_path: str, dst_path: str) -> None:
    """Create dst_path with src_path's schema and only its auth/config tables' rows."""
    with _ISO_DB_INIT_LOCK:
        if os.path.isfile(dst_path):
            return
        tmp_db = f"{dst_path}.{os.getpid()}.tmp"
        if os.path.exists(tmp_db):
            os.remove(tmp_db)
        src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=30.0)
        try:
            tables = [
                r[0]
                for r in src.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                ).fetchall()
            ]
            dst = sqlite3.connect(tmp_db, timeout=10.0)
            try:
                dst.execute("PRAGMA foreign_keys = OFF;")
                for (sql,) in src.execute(
                    "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
                ).fetchall():
                    dst.execute(sql)
                auth_set = set(OPENCODE_AUTH_TABLES)
                for t in tables:
                    if t in auth_set:
                        rows = src.execute(f'SELECT * FROM "{t}"').fetchall()
                        if rows:
                            ph = ",".join("?" * len(rows[0]))
                            dst.executemany(f'INSERT OR REPLACE INTO "{t}" VALUES ({ph})', rows)
                dst.commit()
            finally:
                dst.close()
        finally:
            src.close()
        if not os.path.isfile(dst_path):
            os.replace(tmp_db, dst_path)
        elif os.path.exists(tmp_db):
            os.remove(tmp_db)


def ensure_isolated_opencode_env(lane: int | None = None) -> dict[str, str]:
    """Ensure Agent OpenCode data/state dirs exist and seed auth tables if the DB is absent.

    With a lane, the data dir is that lane's own: its DB is seeded from the main Agent DB and its
    snapshot store is a junction to the main one, so file snapshots are not rebuilt per lane.
    """
    data_dir = os.path.join(AGENT_RUNNER_OPENCODE_DATA_HOME, "opencode")
    state_dir = os.path.join(AGENT_RUNNER_OPENCODE_STATE_HOME, "opencode")
    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(state_dir, exist_ok=True)

    if not os.path.isfile(OPENCODE_DB_PATH) and os.path.isfile(DEFAULT_DESKTOP_OPENCODE_DB):
        _seed_opencode_db(DEFAULT_DESKTOP_OPENCODE_DB, OPENCODE_DB_PATH)

    data_home = AGENT_RUNNER_OPENCODE_DATA_HOME
    if lane is not None and os.path.isfile(OPENCODE_DB_PATH):
        data_home = lane_data_home(lane)
        lane_dir = os.path.join(data_home, "opencode")
        os.makedirs(lane_dir, exist_ok=True)
        _seed_opencode_db(OPENCODE_DB_PATH, lane_db_path(lane))
        snap_src = os.path.join(data_dir, "snapshot")
        snap_dst = os.path.join(lane_dir, "snapshot")
        if os.path.isdir(snap_src) and not os.path.exists(snap_dst):
            subprocess.run(
                ["cmd", "/c", "mklink", "/J", os.path.normpath(snap_dst), os.path.normpath(snap_src)],
                capture_output=True,
                timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

    env = {
        **os.environ,
        "XDG_DATA_HOME": data_home,
        "XDG_STATE_HOME": AGENT_RUNNER_OPENCODE_STATE_HOME,
    }
    # Deny web search / web fetch / question tools for every Agent run (the global
    # ~/.config/opencode config, which interactive opencode uses, is left alone). `--auto` approves any
    # permission that is not explicitly denied, so the prompt-only "no web search" rule never held.
    if os.path.isfile(WORKER_CONFIG_PATH) and not os.environ.get("OPENCODE_CONFIG"):
        env["OPENCODE_CONFIG"] = WORKER_CONFIG_PATH
    return env




def acquire_opencode_lane() -> int:
    """Pick the least-busy lane in this process (ties broken at random, to spread across runners)."""
    import random

    least = min(_LANE_ACTIVE.get(n, 0) for n in range(OPENCODE_LANES))
    return random.choice([n for n in range(OPENCODE_LANES) if _LANE_ACTIVE.get(n, 0) == least])


def disarm_opencode_session(session_id: str, db_path: str = OPENCODE_DB_PATH) -> None:
    """Clear busy/suspended flags in opencode.db so nothing auto-resumes this session."""
    if not session_id or not os.path.isfile(db_path):
        return
    now_ms = int(time.time() * 1000)
    try:
        con = sqlite3.connect(db_path, timeout=5.0)
        try:
            con.execute(
                """
                UPDATE session_v2
                SET time_busy = NULL,
                    time_suspended = NULL,
                    time_idle = COALESCE(time_idle, ?),
                    resume_attempts = MAX(COALESCE(resume_attempts, 0), 99)
                WHERE id = ?
                """,
                (now_ms, session_id),
            )
            con.execute(
                """
                UPDATE job
                SET status = 'cancelled',
                    time_updated = ?
                WHERE session_id = ? AND status = 'running'
                """,
                (now_ms, session_id),
            )
            con.commit()
        finally:
            con.close()
    except Exception:
        pass


def disarm_stale_ar_sessions(min_age_sec: int = 300, db_path: str | None = None) -> int:
    """Disarm archived Agent-titled sessions left busy/suspended, in the main DB and every lane DB."""
    if db_path is None:
        return sum(_disarm_stale_in_db(min_age_sec, p) for p in all_opencode_db_paths())
    return _disarm_stale_in_db(min_age_sec, db_path)


def _disarm_stale_in_db(min_age_sec: int, db_path: str) -> int:
    """Disarm archived Agent-titled sessions left busy/suspended."""
    if not os.path.isfile(db_path):
        return 0
    now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - max(0, int(min_age_sec)) * 1000
    try:
        con = sqlite3.connect(db_path, timeout=5.0)
        try:
            cur = con.execute(
                """
                UPDATE session_v2
                SET time_busy = NULL,
                    time_suspended = NULL,
                    time_idle = COALESCE(time_idle, ?),
                    resume_attempts = MAX(COALESCE(resume_attempts, 0), 99)
                WHERE time_archived IS NOT NULL
                  AND (
                    title LIKE 'Slice %'
                    OR title LIKE 'Web %'
                    OR title LIKE 'Review %'
                    OR title LIKE 'Fix %'
                    OR title LIKE 'Refill %'
                    OR title LIKE 'Unstick %'
                  )
                  AND (time_suspended IS NOT NULL OR (time_busy IS NOT NULL AND time_idle IS NULL))
                  AND time_updated < ?
                """,
                (now_ms, cutoff_ms),
            )
            con.execute(
                """
                UPDATE job
                SET status = 'cancelled',
                    time_updated = ?
                WHERE status = 'running'
                  AND time_updated < ?
                  AND session_id IN (
                    SELECT id FROM session_v2
                    WHERE time_archived IS NOT NULL
                      AND (
                        title LIKE 'Slice %'
                        OR title LIKE 'Web %'
                        OR title LIKE 'Review %'
                        OR title LIKE 'Fix %'
                        OR title LIKE 'Refill %'
                        OR title LIKE 'Unstick %'
                      )
                  )
                """,
                (now_ms, cutoff_ms),
            )
            con.commit()
            return max(0, int(cur.rowcount or 0))
        finally:
            con.close()
    except Exception:
        return 0

CLAUDE_MODEL_NAMES = set(_CL.get("model_names", ["haiku", "sonnet", "opus"]))
_OC_PREFIXES = tuple(_OC.get("model_prefixes", ["opencode:", "opencode/"]))
_OC_SUBSTRINGS = tuple(_OC.get("model_substrings", []))

QUOTA_ERR_RE = re.compile(_cfg.quota_regex(), re.I)

DEFAULT_CLAUDE_CFG: dict[str, Any] = {
    "claude_bin": _CL.get("command", "claude"),
    "reviewer_model": _CLM.get("reviewer", "haiku"),
    "review_tiebreaker_model": _CLM.get("review_tiebreaker", "sonnet"),
    "review_effort": "low",
    "review_max_turns": 5,
    "reviewer_tools": "Read,Grep,Glob",
    "auditor_model": _CLM.get("auditor", "haiku"),
    "audit_effort": "medium",
    "audit_max_turns": 12,
    "auditor_tools": "Read,Grep,Glob",
    "worker_model": _CLM.get("worker", "sonnet"),
    "worker_effort": "medium",
    "worker_max_turns": 55,
    "worker_tools": "Bash,Read,Edit,Write,Grep,Glob",
    "permission_mode": "acceptEdits",
    "pr_conflict_model": _CLM.get("pr_conflict", "haiku"),
    "pr_fixer_model": _CLM.get("pr_fixer", "sonnet"),
    "fix_effort": "medium",
    "fix_max_turns": 30,
    "quota_cooldown_sec": _CL.get("quota_cooldown_sec", 1800),
}

DEFAULT_OPENCODE_CFG: dict[str, Any] = {
    "opencode_bin": DEFAULT_OPENCODE_EXE,
    "worker_model": DEFAULT_AGENT_MODEL,
    "reviewer_model": DEFAULT_AGENT_MODEL,
    "review_tiebreaker_model": "",
    "auditor_model": DEFAULT_AGENT_MODEL,
    "pr_conflict_model": DEFAULT_AGENT_MODEL,
    "pr_fixer_model": DEFAULT_AGENT_MODEL,
    "quota_cooldown_sec": _OC.get("quota_cooldown_sec", 300),
    "json_repair_turns": 1,
}


class QuotaExhaustedError(RuntimeError):
    """Raised when a model backend hits a rate limit / 5h or weekly cap."""

    def __init__(self, msg: str = "", backend: str = "") -> None:
        super().__init__(msg)
        self.backend = backend  # "" means the gateway's primary backend


class TransientBackendError(RuntimeError):
    """A model call failed for a local, retryable reason (e.g. opencode's SQLite DB was locked)."""


# Local, retryable failures that are NOT a provider quota: opencode's shared SQLite store ("Failed to execute
# statement", locked), git/worktree hiccups, a worker that asked for interactive input the run cannot answer
# (Web Search / question), pack-flash errors. These retry with backoff; they never pause the fleet.
TRANSIENT_ERR_RE = re.compile(
    r"(?:database is locked|Failed to execute statement|SQLITE_BUSY|SQLITE_LOCKED"
    r"|Cancelled a request for input"
    r"|index\.lock|cannot lock ref|unable to (?:create|lock|read|access)|git ls-tree failed"
    r"|recycle-worktree\.sh failed|worktree list.{0,40}timed out|timed out after \d+ seconds"
    r"|being used by another process|Connection (?:reset|aborted)|ECONNRESET|EBUSY"
    r"|pack-flash error:|pack-flash\.py failed \(4\)|exited \(\d+\); err=\s*$)",
    re.I,
)
# Only a real provider 429 / quota message pauses dispatch.
# Backend quota patterns come from config (backends[].quota_patterns); provider.go-active is opencode's own marker.
HARD_QUOTA_RE = re.compile(_cfg.quota_regex() + r"|provider\.go-active", re.I)


def classify_failure_text(text: str) -> str | None:
    """Return "quota", "transient" or None for an error string (stderr, event message, exception text)."""
    if not text:
        return None
    if HARD_QUOTA_RE.search(text):
        return "quota"
    if TRANSIENT_ERR_RE.search(text):
        return "transient"
    return None



def classify_opencode_failure(error_objs: list[Any], error_msgs: list[str], err_s: str) -> str | None:
    """Return "quota", "transient" or None for one opencode run's error events and stderr.

    Only the run's error events and stderr are checked, never the model's own output: worker
    transcripts routinely mention "429" or "rate limit" and must not pause every lane.
    """
    for obj in error_objs:
        if isinstance(obj, dict):
            for d in (obj, obj.get("data") if isinstance(obj.get("data"), dict) else {}):
                for key in ("status", "statusCode", "status_code"):
                    try:
                        if int(d.get(key) or 0) == 429:
                            return "quota"
                    except (TypeError, ValueError):
                        pass
            if str(obj.get("type") or "") == "provider.go-active":
                return "quota"
    err_text = "\n".join(error_msgs) + ("\n" + err_s if err_s else "")
    return classify_failure_text(err_text)


class WorkerStalledError(RuntimeError):
    """Raised when an active agent stops appending transcript/output events past stall_timeout_sec."""


def _norm_path(p: str) -> str:
    return p.replace("\\", "/").rstrip("/")


def resolve_opencode_bin(configured: str = "") -> str:
    """Resolve `opencode.exe`, avoiding PowerShell `.ps1` shims blocked by ExecutionPolicy."""
    cand = (configured or "").strip()
    if cand and not cand.lower().endswith(".ps1") and os.path.isfile(cand):
        return cand
    if os.path.isfile(DEFAULT_OPENCODE_EXE):
        return DEFAULT_OPENCODE_EXE
    for name in ("opencode.exe", "opencode"):
        found = shutil.which(name)
        if found and not found.lower().endswith(".ps1"):
            return found
    return DEFAULT_OPENCODE_EXE


def find_running_transcript(wt: str, slug: str, started_epoch: float) -> str | None:
    """Locate Antigravity transcript.jsonl for a recently launched agent in `wt` / `slug`."""
    if not os.path.isdir(BRAIN_DIR):
        return None
    wt_norm = _norm_path(wt).lower() if wt else ""
    slug_low = slug.lower()
    best_path = None
    best_mtime = 0.0
    for path in glob.glob(f"{BRAIN_DIR}/*/.system_generated/logs/transcript.jsonl"):
        try:
            st = os.stat(path)
            if st.st_mtime < started_epoch - 5:
                continue
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                head = f.read(6000).lower().replace("\\", "/")
            if (wt_norm and wt_norm in head) or (slug_low and slug_low in head):
                if st.st_mtime > best_mtime:
                    best_mtime = st.st_mtime
                    best_path = path
        except OSError:
            continue
    return best_path


def find_claude_session_file(session_id: str) -> str | None:
    if not session_id or not os.path.isdir(CLAUDE_PROJECTS_DIR):
        return None
    matches = glob.glob(f"{CLAUDE_PROJECTS_DIR}/*/{session_id}.jsonl")
    return matches[0] if matches else None


async def await_with_stall_watchdog(
    awaitable: Any,
    wt: str,
    slug: str,
    total_timeout_sec: int,
    *,
    stall_timeout_sec: int = 1080,
) -> Any:
    """Await an Antigravity agent while checking every 90s that its transcript is advancing."""
    task = asyncio.ensure_future(awaitable)
    started_epoch = time.time()
    deadline = time.monotonic() + total_timeout_sec
    last_progress = time.monotonic()
    last_size = -1
    tpath: str | None = None

    while not task.done():
        now = time.monotonic()
        if now >= deadline:
            task.cancel()
            try:
                await task
            except BaseException:
                pass
            raise asyncio.TimeoutError(f"{slug} exceeded total timeout ({total_timeout_sec}s)")

        if not tpath:
            tpath = find_running_transcript(wt, slug, started_epoch)
        if tpath and os.path.isfile(tpath):
            try:
                sz = os.path.getsize(tpath)
                mtime = os.path.getmtime(tpath)
                if sz != last_size:
                    last_size = sz
                    last_progress = now
                elif time.time() - mtime < 120:
                    last_progress = now
            except OSError:
                pass

        idle_sec = now - last_progress
        if idle_sec >= stall_timeout_sec:
            task.cancel()
            try:
                await task
            except BaseException:
                pass
            raise WorkerStalledError(
                f"Worker stalled with no transcript progress for {int(idle_sec)}s (likely hung subprocess/stdin)"
            )

        wait_chunk = min(90.0, max(1.0, deadline - now))
        await asyncio.wait({task}, timeout=wait_chunk)

    return task.result()


def _ensure_telemetry(state: dict[str, Any]) -> dict[str, Any]:
    t = state.setdefault(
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
    t.setdefault("opencode_calls", 0)
    t.setdefault("opencode_input_tokens", 0)
    t.setdefault("opencode_output_tokens", 0)
    t.setdefault("opencode_reasoning_tokens", 0)
    t.setdefault("opencode_cache_read_tokens", 0)
    return t


def record_claude_telemetry(state: dict[str, Any], model: str, payload: dict[str, Any]) -> float:
    t = _ensure_telemetry(state)
    cost = float(payload.get("total_cost_usd") or 0.0)
    t["total_cost_usd"] = round(float(t.get("total_cost_usd", 0.0)) + cost, 4)
    mlow = model.lower()
    if "haiku" in mlow:
        t["haiku_calls"] = int(t.get("haiku_calls", 0)) + 1
    elif "opus" in mlow:
        t["opus_calls"] = int(t.get("opus_calls", 0)) + 1
    else:
        t["sonnet_calls"] = int(t.get("sonnet_calls", 0)) + 1
    return cost


def record_opencode_telemetry(state: dict[str, Any], usage: dict[str, Any]) -> float:
    t = _ensure_telemetry(state)
    cost = float(usage.get("cost") or 0.0)
    t["total_cost_usd"] = round(float(t.get("total_cost_usd", 0.0)) + cost, 4)
    t["opencode_calls"] = int(t.get("opencode_calls", 0)) + 1
    t["opencode_input_tokens"] = int(t.get("opencode_input_tokens", 0)) + int(usage.get("input") or 0)
    t["opencode_output_tokens"] = int(t.get("opencode_output_tokens", 0)) + int(usage.get("output") or 0)
    t["opencode_reasoning_tokens"] = int(t.get("opencode_reasoning_tokens", 0)) + int(usage.get("reasoning") or 0)
    t["opencode_cache_read_tokens"] = int(t.get("opencode_cache_read_tokens", 0)) + int(usage.get("cache_read") or 0)
    return cost


def _is_claude_model_name(model: str) -> bool:
    if not model:
        return False
    mlow = model.strip().lower()
    if mlow.startswith("claude:"):
        return True
    if mlow.startswith(("ag:", "antigravity:") + _OC_PREFIXES):
        return False
    return mlow in CLAUDE_MODEL_NAMES or mlow.startswith("claude-") or any(
        k in mlow for k in ("haiku", "sonnet", "opus")
    )


def _is_opencode_model_name(model: str) -> bool:
    if not model:
        return False
    mlow = model.strip().lower()
    return (
        mlow.startswith(_OC_PREFIXES)
        or any(s in mlow for s in _OC_SUBSTRINGS)
    )


def _strip_provider_prefix(model: str) -> str:
    if ":" in model:
        prefix, rest = model.split(":", 1)
        if prefix.lower() in ("claude", "ag", "antigravity", "opencode", "agent"):
            return rest.strip()
    return model.strip()


def _extract_json_object(text: str, schema: dict[str, Any]) -> dict[str, Any] | None:
    """Extract a JSON object from LLM text output, checking required schema keys."""
    if not text:
        return None
    required = [str(k) for k in (schema.get("required") or [])]

    def _matches_schema(obj: Any) -> bool:
        return isinstance(obj, dict) and all(k in obj for k in required)

    candidates: list[dict[str, Any]] = []
    stripped = text.strip()

    # 1. Direct JSON parse
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            if _matches_schema(parsed):
                return parsed
            candidates.append(parsed)
    except Exception:
        pass

    # 2. Fenced code blocks (last to first)
    fence_re = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S | re.I)
    for m in reversed(list(fence_re.finditer(text))):
        try:
            parsed = json.loads(m.group(1))
            if isinstance(parsed, dict):
                if _matches_schema(parsed):
                    return parsed
                candidates.append(parsed)
        except Exception:
            continue

    # 3. Balanced `{...}` objects from the end of text via raw_decode
    decoder = json.JSONDecoder()
    brace_positions = [i for i, ch in enumerate(text) if ch == "{"]
    for pos in reversed(brace_positions):
        try:
            parsed, _ = decoder.raw_decode(text, pos)
            if isinstance(parsed, dict):
                if _matches_schema(parsed):
                    return parsed
                candidates.append(parsed)
        except Exception:
            continue

    if not required and candidates:
        return candidates[0]
    return None


class AntigravitySession:
    """Stateful wrapper around an Antigravity `agent(...)` handle."""

    def __init__(
        self,
        handle: Any,
        *,
        model: str,
        state: dict[str, Any],
        wt: str = "",
        slug: str = "",
        watch_transcript: bool = False,
    ) -> None:
        self._handle = handle
        self.backend = "antigravity"
        self.model = model
        self._state = state
        self._wt = wt
        self._slug = slug
        self._watch_transcript = watch_transcript
        self.conversation_id: str = getattr(handle, "conversation_id", "") or ""
        self.last_cost_usd: float = 0.0

    async def send(
        self,
        prompt: str,
        *,
        timeout_sec: int,
        stall_timeout_sec: int = 1080,
        wt: str = "",
        slug: str = "",
    ) -> Any:
        t = _ensure_telemetry(self._state)
        t["antigravity_calls"] = int(t.get("antigravity_calls", 0)) + 1
        use_wt = wt or self._wt
        use_slug = slug or self._slug
        try:
            if self._watch_transcript and use_wt and use_slug:
                return await await_with_stall_watchdog(
                    self._handle(prompt),
                    use_wt,
                    use_slug,
                    timeout_sec,
                    stall_timeout_sec=stall_timeout_sec,
                )
            return await asyncio.wait_for(self._handle(prompt), timeout=timeout_sec)
        finally:
            cid = getattr(self._handle, "conversation_id", "") or ""
            if cid:
                self.conversation_id = cid

    def __call__(self, prompt: str, **kwargs: Any) -> Any:
        return self.send(prompt, **kwargs)


class ClaudeCLISession:
    """Stateful wrapper around headless `claude -p --output-format json --json-schema ...`."""

    def __init__(
        self,
        *,
        system_prompt: str,
        cwd: str,
        model: str,
        effort: str,
        max_turns: int,
        schema: dict[str, Any],
        allowed_tools: str,
        permission_mode: str,
        state: dict[str, Any],
        claude_bin: str = "claude",
    ) -> None:
        self.backend = "claude"
        self.model = model
        self.system_prompt = system_prompt
        self.cwd = cwd
        self.effort = effort
        self.max_turns = max_turns
        self._raw_schema = schema
        self._unwrap_text = schema.get("type") == "string"
        self._effective_schema = (
            {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            }
            if self._unwrap_text
            else schema
        )
        self.allowed_tools = allowed_tools
        self.permission_mode = permission_mode
        self._state = state
        self.claude_bin = claude_bin
        self.conversation_id: str = str(uuid.uuid4())
        self.started: bool = False
        self.last_cost_usd: float = 0.0

    async def send(
        self,
        prompt: str,
        *,
        timeout_sec: int,
        stall_timeout_sec: int = 1080,
        wt: str = "",
        slug: str = "",
    ) -> Any:
        run_cwd = wt or self.cwd
        cmd = [
            self.claude_bin,
            "-p",
            "--model",
            self.model,
            "--effort",
            self.effort,
            "--max-turns",
            str(self.max_turns),
            "--output-format",
            "json",
            "--json-schema",
            json.dumps(self._effective_schema),
            "--permission-mode",
            self.permission_mode,
            "--permission-prompts",
            "none",
        ]
        cmd.extend(["--setting-sources", "project,local", "--strict-mcp-config"])
        if self.allowed_tools == "":
            cmd.extend(["--tools", ""])
        else:
            cmd.extend(["--tools", self.allowed_tools, "--allowedTools", self.allowed_tools])

        if self.started:
            cmd.extend(["--resume", self.conversation_id])
        else:
            cmd.extend(["--session-id", self.conversation_id])
            if self.system_prompt:
                cmd.extend(["--append-system-prompt", self.system_prompt])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=run_cwd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={
                **os.environ,
                # quiet-build.sh runs far past Claude's 2/10 min Bash defaults; the runner's own
                # stall/total timeouts still bound the session.
                "BASH_DEFAULT_TIMEOUT_MS": "2700000",
                "BASH_MAX_TIMEOUT_MS": "3600000",
                # Like the isolated opencode data home: no global CLAUDE.md / auto-memory in slice workers
                "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
                "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                # Sonnet lanes: compact near ~170k instead of near the full window.
                "CLAUDE_CODE_AUTO_COMPACT_WINDOW": os.environ.get(
                    "AGENT_RUNNER_CLAUDE_COMPACT_WINDOW", os.environ.get("SLICE_CLAUDE_COMPACT_WINDOW", "200000")
                ),
            },
        )

        comm_task = asyncio.create_task(proc.communicate(prompt.encode("utf-8")))
        deadline = time.monotonic() + timeout_sec
        last_progress = time.monotonic()
        last_size = -1
        session_file: str | None = None

        while not comm_task.done():
            now = time.monotonic()
            if now >= deadline:
                proc.kill()
                try:
                    await comm_task
                except BaseException:
                    pass
                raise asyncio.TimeoutError(
                    f"claude ({self.model}) exceeded total timeout ({timeout_sec}s)"
                )

            if not session_file:
                session_file = find_claude_session_file(self.conversation_id)
            if session_file and os.path.isfile(session_file):
                try:
                    sz = os.path.getsize(session_file)
                    mtime = os.path.getmtime(session_file)
                    if sz != last_size:
                        last_size = sz
                        last_progress = now
                    elif time.time() - mtime < 120:
                        last_progress = now
                except OSError:
                    pass

            idle_sec = now - last_progress
            if idle_sec >= stall_timeout_sec:
                proc.kill()
                try:
                    await comm_task
                except BaseException:
                    pass
                raise WorkerStalledError(
                    f"claude ({self.model}) stalled with no session progress for {int(idle_sec)}s"
                )

            await asyncio.wait({comm_task}, timeout=min(60.0, max(1.0, deadline - now)))

        out_b, err_b = comm_task.result()
        out_s = (out_b or b"").decode("utf-8", errors="replace").strip()
        err_s = (err_b or b"").decode("utf-8", errors="replace").strip()

        if QUOTA_ERR_RE.search(err_s) or (
            out_s and '"is_error":true' in out_s and QUOTA_ERR_RE.search(out_s)
        ):
            raise QuotaExhaustedError((err_s or out_s)[:300], "claude")

        if not out_s:
            raise RuntimeError(
                f"claude exited ({proc.returncode}) with empty stdout; stderr={err_s[:300]}"
            )

        try:
            payload = json.loads(out_s)
        except json.JSONDecodeError as exc:
            if QUOTA_ERR_RE.search(out_s):
                raise QuotaExhaustedError(out_s[:300], "claude") from exc
            raise RuntimeError(f"claude non-JSON stdout ({proc.returncode}): {out_s[:300]}") from exc

        sid = payload.get("session_id") or self.conversation_id
        self.conversation_id = sid
        self.started = True
        self.last_cost_usd = record_claude_telemetry(self._state, self.model, payload)

        if payload.get("is_error"):
            err_msg = str(payload.get("result") or err_s or payload.get("subtype") or "unknown error")
            if QUOTA_ERR_RE.search(err_msg):
                raise QuotaExhaustedError(err_msg[:300], "claude")
            raise RuntimeError(f"claude error ({payload.get('subtype')}): {err_msg[:300]}")

        structured = payload.get("structured_output")
        if isinstance(structured, dict):
            if self._unwrap_text:
                return str(structured.get("text", ""))
            return structured

        res_text = str(payload.get("result") or "")
        if payload.get("subtype") == "error_max_turns":
            raise WorkerStalledError(f"claude hit max_turns ({self.max_turns}); sid={sid}")
        try:
            parsed = json.loads(res_text)
            if isinstance(parsed, dict):
                if self._unwrap_text:
                    return str(parsed.get("text", ""))
                return parsed
        except Exception:
            pass
        if self._unwrap_text and res_text:
            return res_text
        raise RuntimeError(f"claude missing structured_output ({payload.get('subtype')}): {res_text[:240]}")

    def __call__(self, prompt: str, **kwargs: Any) -> Any:
        return self.send(prompt, **kwargs)


class OpenCodeCLISession:
    """Stateful wrapper around headless `opencode.exe run --standalone --archived --auto --format json`."""

    def __init__(
        self,
        *,
        system_prompt: str,
        cwd: str,
        model: str,
        schema: dict[str, Any],
        state: dict[str, Any],
        opencode_bin: str = DEFAULT_OPENCODE_EXE,
        role_label: str = "",
        json_repair_turns: int = 1,
        log_fn: Callable[[str], None] = print,
    ) -> None:
        self.backend = "opencode"
        self.model = model
        self.system_prompt = system_prompt
        self.cwd = cwd
        self._raw_schema = schema
        self._unwrap_text = schema.get("type") == "string"
        self._state = state
        self.opencode_bin = resolve_opencode_bin(opencode_bin)
        self.role_label = role_label
        self.json_repair_turns = max(0, int(json_repair_turns))
        self._log = log_fn
        self.conversation_id: str = ""
        self.started: bool = False
        self.last_cost_usd: float = 0.0
        self.lane: int | None = None  # pinned on first run: a continued session must use the same DB
        self.on_session: Callable[[str, int | None], None] | None = None  # persists (session id, lane) for restart resume

    def resume(self, conversation_id: str, lane: int | None) -> None:
        """Continue an existing opencode session (after a runner restart): `--session <id>` on the same lane DB."""
        if conversation_id:
            self.conversation_id = conversation_id
            self.started = True
            self.lane = lane

    @staticmethod
    def _kill_proc_tree(proc: asyncio.subprocess.Process) -> None:
        pid = proc.pid
        if pid:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=15,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                return
            except Exception:
                pass
        try:
            proc.kill()
        except Exception:
            pass

    async def _run_once(
        self,
        prompt_text: str,
        *,
        run_cwd: str,
        timeout_sec: int,
        stall_timeout_sec: int,
        title: str,
    ) -> str:
        cmd = [
            self.opencode_bin,
            "run",
            "--standalone",
            "--archived",
            "--auto",
            "-m",
            self.model,
            "--format",
            "json",
            "--title",
            title,
        ]
        if self.started and self.conversation_id:
            cmd.extend(["--session", self.conversation_id])

        if self.lane is None:
            self.lane = acquire_opencode_lane()
        _LANE_ACTIVE[self.lane] = _LANE_ACTIVE.get(self.lane, 0) + 1
        try:
            return await self._run_in_lane(
                cmd,
                prompt_text,
                run_cwd=run_cwd,
                timeout_sec=timeout_sec,
                stall_timeout_sec=stall_timeout_sec,
            )
        finally:
            _LANE_ACTIVE[self.lane] = max(0, _LANE_ACTIVE.get(self.lane, 1) - 1)

    async def _run_in_lane(
        self,
        cmd: list[str],
        prompt_text: str,
        *,
        run_cwd: str,
        timeout_sec: int,
        stall_timeout_sec: int,
    ) -> str:
        db_path = lane_db_path(self.lane)
        iso_env = await asyncio.to_thread(ensure_isolated_opencode_env, self.lane)
        if self.lane is not None and iso_env.get("XDG_DATA_HOME") == AGENT_RUNNER_OPENCODE_DATA_HOME:
            db_path = OPENCODE_DB_PATH  # lane could not be set up; fell back to the shared store
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=run_cwd,
            env=iso_env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024 * 1024,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        # Write full prompt on stdin and close immediately so OpenCode never hangs waiting for EOF
        # and avoids the Windows 32KB command-line length limit on large review diffs.
        assert proc.stdin is not None
        assert proc.stdout is not None
        assert proc.stderr is not None
        try:
            proc.stdin.write(prompt_text.encode("utf-8"))
            await proc.stdin.drain()
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

        stderr_task = asyncio.create_task(proc.stderr.read())
        deadline = time.monotonic() + max(10, int(timeout_sec))
        last_progress = time.monotonic()

        text_chunks: list[str] = []
        raw_lines: list[str] = []
        error_msgs: list[str] = []
        error_objs: list[Any] = []
        usage = {
            "input": 0,
            "output": 0,
            "reasoning": 0,
            "cache_read": 0,
            "cost": 0.0,
        }
        stdout_buf = bytearray()

        def _process_line(line_b: bytes) -> None:
            line_s = line_b.decode("utf-8", errors="replace").strip()
            if not line_s:
                return
            raw_lines.append(line_s)

            try:
                ev = json.loads(line_s)
            except json.JSONDecodeError:
                return

            sid = str(ev.get("sessionID") or "").strip()
            if sid:
                if sid != self.conversation_id and self.on_session is not None:
                    try:
                        self.on_session(sid, self.lane)
                    except Exception:
                        pass
                self.conversation_id = sid

            etype = ev.get("type")
            part = ev.get("part") or {}
            if etype == "text":
                txt = str(part.get("text") or "")
                if txt:
                    text_chunks.append(txt)
            elif etype == "step_finish":
                toks = part.get("tokens") or {}
                cache = toks.get("cache") or {}
                usage["input"] += int(toks.get("input") or 0)
                usage["output"] += int(toks.get("output") or 0)
                usage["reasoning"] += int(toks.get("reasoning") or 0)
                usage["cache_read"] += int(cache.get("read") or 0)
                usage["cost"] += float(part.get("cost") or 0.0)
            elif etype == "error":
                eobj = ev.get("error") or part.get("message") or ev
                error_objs.append(eobj)
                error_msgs.append(str(eobj))

        async def _abort_proc() -> None:
            self._kill_proc_tree(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=10)
            except Exception:
                pass
            stderr_task.cancel()
            try:
                await stderr_task
            except BaseException:
                pass
            await asyncio.to_thread(disarm_opencode_session, self.conversation_id, db_path)

        try:
            # Read raw chunks instead of StreamReader.readline() so huge single JSON events
            # (>64 KiB tool outputs) never trigger `Separator is found, but chunk is longer than limit`.
            while True:
                now = time.monotonic()
                rem_deadline = deadline - now
                if rem_deadline <= 0:
                    await _abort_proc()
                    raise asyncio.TimeoutError(
                        f"opencode ({self.model}) exceeded total timeout ({timeout_sec}s)"
                    )

                idle_sec = now - last_progress
                rem_stall = stall_timeout_sec - idle_sec
                if rem_stall <= 0:
                    await _abort_proc()
                    raise WorkerStalledError(
                        f"opencode ({self.model}) stalled with no stream events for {int(idle_sec)}s"
                    )

                chunk_wait = min(30.0, rem_deadline, rem_stall)
                try:
                    chunk = await asyncio.wait_for(proc.stdout.read(262144), timeout=chunk_wait)
                except asyncio.TimeoutError:
                    continue

                if not chunk:
                    if stdout_buf:
                        _process_line(bytes(stdout_buf))
                        stdout_buf.clear()
                    break

                last_progress = time.monotonic()
                stdout_buf.extend(chunk)
                while True:
                    nl_idx = stdout_buf.find(b"\n")
                    if nl_idx < 0:
                        break
                    line_b = bytes(stdout_buf[:nl_idx])
                    del stdout_buf[: nl_idx + 1]
                    _process_line(line_b)

            await proc.wait()
            err_b = await stderr_task
            await asyncio.to_thread(disarm_opencode_session, self.conversation_id, db_path)
        except BaseException:
            await _abort_proc()
            raise
        err_s = (err_b or b"").decode("utf-8", errors="replace").strip()

        self.last_cost_usd = record_opencode_telemetry(self._state, usage)
        if self.conversation_id:
            self.started = True

        combined_err = "\n".join(error_msgs) + ("\n" + err_s if err_s else "")
        reply = "\n".join(text_chunks).strip()
        failure = classify_opencode_failure(error_objs, error_msgs, err_s) if (error_msgs or err_s) else None
        if failure == "quota":
            raise QuotaExhaustedError(combined_err.strip()[:300], "opencode")
        if failure == "transient" and not reply:
            raise TransientBackendError(f"opencode ({self.model}) transient: {combined_err.strip()[:300]}")

        if proc.returncode not in (0, None) and not reply:
            raise RuntimeError(
                f"opencode ({self.model}) exited ({proc.returncode}); err={combined_err.strip()[:300]}"
            )
        if error_msgs and not reply:
            raise RuntimeError(f"opencode ({self.model}) error: {error_msgs[0][:300]}")
        return reply

    async def _run_retrying(
        self,
        prompt_text: str,
        *,
        run_cwd: str,
        timeout_sec: int,
        stall_timeout_sec: int,
        title: str,
        attempts: int = 4,
    ) -> str:
        """_run_once, retried with jittered backoff on transient local errors (opencode DB locked)."""
        import random

        start = time.monotonic()
        prompt = prompt_text
        for attempt in range(1, attempts + 1):
            remaining = int(timeout_sec - (time.monotonic() - start))
            try:
                return await self._run_once(
                    prompt,
                    run_cwd=run_cwd,
                    timeout_sec=max(30, remaining),
                    stall_timeout_sec=stall_timeout_sec,
                    title=title if attempt == 1 else f"{title} (retry {attempt})",
                )
            except TransientBackendError as exc:
                delay = min(120.0, 10.0 * (2 ** (attempt - 1))) + random.uniform(0, 10)  # 10s, 20s, 40s ... capped at 120s
                if attempt >= attempts or int(timeout_sec - (time.monotonic() - start)) < delay + 60:
                    raise
                self._log(f"[agent] {title}: {str(exc)[:160]} — retry {attempt + 1}/{attempts} in {delay:.0f}s")
                await asyncio.sleep(delay)
                if self.started and self.conversation_id:
                    # The session exists and may have done part of the work: continue it, don't restart.
                    prompt = (
                        "Your previous turn was interrupted by a transient local error. "
                        "Check the current state of the files and continue the task from where it stopped, "
                        "then give your final reply in the required format."
                    )
                    if "Cancelled a request for input" in str(exc):
                        prompt += (
                            " Web search, web fetch and interactive questions are DISABLED in this run: "
                            "never call them; use only the local repo, files and shell."
                        )
        raise AssertionError("unreachable")

    async def send(
        self,
        prompt: str,
        *,
        timeout_sec: int,
        stall_timeout_sec: int = 1080,
        wt: str = "",
        slug: str = "",
        nudge_after_sec: int = 0,
        nudge_prompt: str = "",
    ) -> Any:
        run_cwd = wt or self.cwd
        if not os.path.isdir(run_cwd):
            os.makedirs(run_cwd, exist_ok=True)
        title = self.role_label or slug or "agent-task"
        start_mono = time.monotonic()

        sections: list[str] = []
        if not self.started and self.system_prompt:
            sections.append(self.system_prompt.strip())
        sections.append(prompt.strip())
        if not self._unwrap_text:
            sections.append(
                "REQUIRED FINAL OUTPUT FORMAT:\n"
                "Note: this CLI environment has no separate `finish` or `StructuredOutput` tool.\n"
                "When your work is complete, end your final assistant message with ONLY a single valid JSON object "
                "(no trailing prose) matching this exact JSON Schema:\n"
                f"```json\n{json.dumps(self._raw_schema, indent=2)}\n```"
            )
        full_prompt = "\n\n".join(sections)

        if nudge_after_sec and nudge_prompt and timeout_sec > nudge_after_sec + 300:
            # Wrap-up nudge: opencode `run` takes one prompt per process, so at nudge_after_sec the run is
            # stopped and the SAME session is continued with a wrap-up instruction for the remaining time,
            # instead of losing everything at the hard timeout.
            try:
                reply = await self._run_retrying(
                    full_prompt,
                    run_cwd=run_cwd,
                    timeout_sec=nudge_after_sec,
                    stall_timeout_sec=stall_timeout_sec,
                    title=title,
                )
            except asyncio.TimeoutError:
                if not self.conversation_id:
                    raise
                self.started = True  # the aborted run still created the session: continue it with --session
                remaining = int(timeout_sec - (time.monotonic() - start_mono))
                self._log(f"[agent] {title}: {nudge_after_sec // 60} min elapsed - sending wrap-up nudge ({remaining // 60} min left)")
                if not self._unwrap_text:
                    nudge_prompt = nudge_prompt.rstrip() + (
                        "\n\nREQUIRED FINAL OUTPUT FORMAT: end your final message with ONLY a single valid JSON object "
                        f"matching this JSON Schema:\n```json\n{json.dumps(self._raw_schema, indent=2)}\n```"
                    )
                reply = await self._run_retrying(
                    nudge_prompt,
                    run_cwd=run_cwd,
                    timeout_sec=max(60, remaining),
                    stall_timeout_sec=stall_timeout_sec,
                    title=f"{title} (wrap-up)",
                )
        else:
            reply = await self._run_retrying(
                full_prompt,
                run_cwd=run_cwd,
                timeout_sec=timeout_sec,
                stall_timeout_sec=stall_timeout_sec,
                title=title,
            )
        if self._unwrap_text:
            return reply

        parsed = _extract_json_object(reply, self._raw_schema)
        required = [str(k) for k in (self._raw_schema.get("required") or [])]

        repairs_left = self.json_repair_turns
        while (parsed is None or not all(k in parsed for k in required)) and repairs_left > 0 and self.conversation_id:
            repairs_left -= 1
            remaining = int(timeout_sec - (time.monotonic() - start_mono))
            if remaining < 20:
                break
            self._log(f"[agent] {title}: reply missing required JSON keys; sending schema repair turn")
            repair_prompt = (
                "Your previous message did not contain a valid JSON object matching the required schema.\n"
                "Do NOT call any tools or edit any files.\n"
                "Reply with ONLY a single raw JSON object matching this exact schema:\n"
                + json.dumps(self._raw_schema, indent=2)
            )
            reply = await self._run_retrying(
                repair_prompt,
                run_cwd=run_cwd,
                timeout_sec=min(180, remaining),
                stall_timeout_sec=min(stall_timeout_sec, 180),
                title=f"{title} (json-repair)",
            )
            parsed = _extract_json_object(reply, self._raw_schema)

        if isinstance(parsed, dict) and all(k in parsed for k in required):
            return parsed
        raise RuntimeError(f"opencode missing structured JSON output: {reply[:260]}")

    def __call__(self, prompt: str, **kwargs: Any) -> Any:
        return self.send(prompt, **kwargs)


class ModelGateway:
    """Single dispatch gateway shared by all orchestrator roles."""

    def __init__(
        self,
        *,
        requested_backend: str,
        cfg: dict[str, Any],
        state: dict[str, Any],
        ag_agent_fn: Callable[..., Any] | None = None,
        log_fn: Callable[[str], None] = print,
        opencode_model_override: str = "",
    ) -> None:
        self.cfg = cfg
        self.state = state
        self._ag_agent_fn = ag_agent_fn
        self._log = log_fn
        self._opencode_model_override = (opencode_model_override or "").strip()

        req = (requested_backend or "auto").strip().lower()
        if req == "agent":
            req = "opencode"
        cfg_backend = str(cfg.get("backend") or "auto").strip().lower()
        if cfg_backend == "agent":
            cfg_backend = "opencode"

        if req != "auto":
            self.backend = req
        elif cfg_backend != "auto":
            self.backend = cfg_backend
        elif ag_agent_fn is not None:
            self.backend = "antigravity"
        else:
            self.backend = "opencode"

        self.claude_cfg: dict[str, Any] = {
            **DEFAULT_CLAUDE_CFG,
            **(cfg.get("claude") or {}),
        }
        self.opencode_cfg: dict[str, Any] = {
            **DEFAULT_OPENCODE_CFG,
            **(cfg.get("opencode") or {}),
        }
        if self._opencode_model_override:
            for key in (
                "worker_model",
                "reviewer_model",
                "auditor_model",
                "pr_conflict_model",
                "pr_fixer_model",
            ):
                self.opencode_cfg[key] = self._opencode_model_override

        self._quota_until: dict[str, float] = {}
        self._quota_reason: dict[str, str] = {}

    def apply_opencode_cfg(self, cfg_section: dict[str, Any] | None) -> None:
        self.opencode_cfg = {**self.opencode_cfg, **(cfg_section or {})}
        if self._opencode_model_override:
            for key in (
                "worker_model",
                "reviewer_model",
                "auditor_model",
                "pr_conflict_model",
                "pr_fixer_model",
            ):
                self.opencode_cfg[key] = self._opencode_model_override

    # Cooldowns are per backend: a Claude usage cap must not stall the Agent fleet, or the reverse.
    # backend=None means the primary backend (the one roles use without a per-item override).
    def quota_remaining_sec(self, backend: str | None = None) -> int:
        return max(0, int(self._quota_until.get(backend or self.backend, 0.0) - time.monotonic()))

    def in_quota_cooldown(self, backend: str | None = None) -> bool:
        return self.quota_remaining_sec(backend) > 0

    @property
    def quota_reason(self) -> str:
        return self._quota_reason.get(self.backend, "")

    def mark_quota_hit(self, reason: Any, backend: str | None = None) -> int:
        backend = backend or getattr(reason, "backend", "") or self.backend
        if backend == "opencode":
            cooldown = int(self.opencode_cfg.get("quota_cooldown_sec", 300))
        else:
            cooldown = int(self.claude_cfg.get("quota_cooldown_sec", 1800))
        already_paused = self.in_quota_cooldown(backend)
        self._quota_until[backend] = max(self._quota_until.get(backend, 0.0), time.monotonic() + cooldown)
        self._quota_reason[backend] = str(reason)[:160]
        if not already_paused:
            t = _ensure_telemetry(self.state)
            t["quota_pauses"] = int(t.get("quota_pauses", 0)) + 1
            self._log(f"[quota] {backend} rate/quota limit hit ({self._quota_reason[backend]}) — pausing {backend} dispatches for {cooldown}s")
        return cooldown

    def item_in_quota_cooldown(self, role_kind: str, item: dict[str, Any] | None = None) -> bool:
        return self.in_quota_cooldown(self.resolve_role(role_kind, item=item)["backend"])

    def uses_claude_for(self, role_kind: str, item: dict[str, Any] | None = None, model_override: str = "") -> bool:
        spec = self.resolve_role(role_kind, item=item, model_override=model_override)
        return spec["backend"] == "claude"

    def uses_root_pack_for(self, role_kind: str, item: dict[str, Any] | None = None, model_override: str = "") -> bool:
        spec = self.resolve_role(role_kind, item=item, model_override=model_override)
        return spec["backend"] in ("claude", "opencode")

    def resolve_role(
        self,
        role_kind: str,
        item: dict[str, Any] | None = None,
        *,
        model_override: str = "",
    ) -> dict[str, Any]:
        c = self.claude_cfg
        oc = self.opencode_cfg
        cfg = self.cfg

        candidate = model_override.strip()
        cand_low = candidate.lower()

        if self.backend == "opencode":
            if not candidate and item and role_kind in ("worker", "recovery"):
                explicit_oc = str(item.get("opencode_model") or "").strip()
                legacy_m = str(item.get("model") or "").strip()
                if explicit_oc:
                    candidate = explicit_oc
                elif legacy_m.lower().startswith(("claude:", "ag:", "antigravity:", "opencode:", "agent:")) or _is_opencode_model_name(legacy_m):
                    candidate = legacy_m
                cand_low = candidate.lower()

            if cand_low.startswith("claude:"):
                backend = "claude"
            elif cand_low.startswith(("ag:", "antigravity:")):
                backend = "antigravity"
            else:
                backend = "opencode"
        else:
            if not candidate and item and role_kind in ("worker", "recovery"):
                if self.backend == "claude":
                    candidate = str(item.get("claude_model") or item.get("model") or "").strip()
                else:
                    candidate = str(item.get("model") or "").strip()
                cand_low = candidate.lower()

            if cand_low.startswith(("opencode:", "agent:")) or _is_opencode_model_name(candidate):
                backend = "opencode"
            elif cand_low.startswith("claude:") or _is_claude_model_name(candidate):
                backend = "claude"
            elif cand_low.startswith(("ag:", "antigravity:")):
                backend = "antigravity"
            else:
                backend = self.backend

        if backend == "opencode":
            role_key_map = {
                "review": "reviewer_model",
                "audit": "auditor_model",
                "pr_conflict": "pr_conflict_model",
                "pr_fix": "pr_fixer_model",
                "worker": "worker_model",
                "recovery": "worker_model",
            }
            default_model = str(oc.get(role_key_map.get(role_kind, "worker_model"), DEFAULT_AGENT_MODEL))
            if _is_opencode_model_name(candidate):
                model = _strip_provider_prefix(candidate)
            else:
                model = default_model
            return {
                "backend": "opencode",
                "model": model,
                "tiebreaker_model": str(oc.get("review_tiebreaker_model") or "") if role_kind == "review" else "",
                "type_name": "research" if role_kind in ("review", "audit") else "self",
            }

        if backend == "claude":
            if role_kind == "review":
                model = _strip_provider_prefix(candidate) if _is_claude_model_name(candidate) else str(c["reviewer_model"])
                return {
                    "backend": "claude",
                    "model": model,
                    "effort": str(c["review_effort"]),
                    "max_turns": int(c["review_max_turns"]),
                    "allowed_tools": str(c["reviewer_tools"]),
                    "permission_mode": "dontAsk",
                    "tiebreaker_model": str(c.get("review_tiebreaker_model") or ""),
                    "type_name": "research",
                }
            if role_kind == "audit":
                model = _strip_provider_prefix(candidate) if _is_claude_model_name(candidate) else str(c["auditor_model"])
                return {
                    "backend": "claude",
                    "model": model,
                    "effort": str(c["audit_effort"]),
                    "max_turns": int(c["audit_max_turns"]),
                    "allowed_tools": str(c["auditor_tools"]),
                    "permission_mode": "dontAsk",
                    "tiebreaker_model": "",
                    "type_name": "research",
                }
            if role_kind == "pr_conflict":
                model = _strip_provider_prefix(candidate) if _is_claude_model_name(candidate) else str(c["pr_conflict_model"])
                return {
                    "backend": "claude",
                    "model": model,
                    "effort": str(c["fix_effort"]),
                    "max_turns": int(c["fix_max_turns"]),
                    "allowed_tools": str(c["worker_tools"]),
                    "permission_mode": str(c["permission_mode"]),
                    "tiebreaker_model": "",
                    "type_name": "self",
                }
            if role_kind == "pr_fix":
                model = _strip_provider_prefix(candidate) if _is_claude_model_name(candidate) else str(c["pr_fixer_model"])
                return {
                    "backend": "claude",
                    "model": model,
                    "effort": str(c["fix_effort"]),
                    "max_turns": int(c["fix_max_turns"]),
                    "allowed_tools": str(c["worker_tools"]),
                    "permission_mode": str(c["permission_mode"]),
                    "tiebreaker_model": "",
                    "type_name": "self",
                }
            item_model = str((item or {}).get("claude_model") or (item or {}).get("model") or "").strip()
            if _is_claude_model_name(candidate):
                model = _strip_provider_prefix(candidate)
            elif _is_claude_model_name(item_model):
                model = _strip_provider_prefix(item_model)
            else:
                model = str(c["worker_model"])
            return {
                "backend": "claude",
                "model": model,
                "effort": str(c["worker_effort"]),
                "max_turns": int(c["worker_max_turns"]),
                "allowed_tools": str(c["worker_tools"]),
                "permission_mode": str(c["permission_mode"]),
                "tiebreaker_model": "",
                "type_name": "self",
            }

        # Antigravity workflow backend
        if role_kind == "review":
            return {
                "backend": "antigravity",
                "model": _strip_provider_prefix(candidate or str(cfg.get("reviewer_model", "flash"))),
                "type_name": "research",
                "tiebreaker_model": str(cfg.get("review_tiebreaker_model") or ""),
            }
        if role_kind == "audit":
            return {
                "backend": "antigravity",
                "model": _strip_provider_prefix(candidate or str(cfg.get("worker_model", "flash"))),
                "type_name": "research",
                "tiebreaker_model": "",
            }
        if role_kind in ("pr_conflict", "pr_fix"):
            default_fix = str(cfg.get("pr_fixer_model") or cfg.get("reviewer_model", "flash"))
            return {
                "backend": "antigravity",
                "model": _strip_provider_prefix(candidate or default_fix),
                "type_name": "self",
                "tiebreaker_model": "",
            }
        item_model = str((item or {}).get("model") or "").strip()
        return {
            "backend": "antigravity",
            "model": _strip_provider_prefix(candidate or item_model or str(cfg.get("worker_model", "flash"))),
            "type_name": "self",
            "tiebreaker_model": "",
        }

    def create_session(
        self,
        role_kind: str,
        *,
        system_prompt: str,
        role_label: str,
        schema: dict[str, Any],
        cwd: str,
        item: dict[str, Any] | None = None,
        wt: str = "",
        slug: str = "",
        watch_transcript: bool = False,
        model_override: str = "",
    ) -> AntigravitySession | ClaudeCLISession | OpenCodeCLISession:
        spec = self.resolve_role(role_kind, item=item, model_override=model_override)
        if spec["backend"] == "opencode":
            return OpenCodeCLISession(
                system_prompt=system_prompt,
                cwd=cwd,
                model=spec["model"],
                schema=schema,
                state=self.state,
                opencode_bin=str(self.opencode_cfg.get("opencode_bin", DEFAULT_OPENCODE_EXE)),
                role_label=role_label,
                json_repair_turns=int(self.opencode_cfg.get("json_repair_turns", 1)),
                log_fn=self._log,
            )

        if spec["backend"] == "claude":
            return ClaudeCLISession(
                system_prompt=system_prompt,
                cwd=cwd,
                model=spec["model"],
                effort=spec["effort"],
                max_turns=spec["max_turns"],
                schema=schema,
                allowed_tools=spec["allowed_tools"],
                permission_mode=spec["permission_mode"],
                state=self.state,
                claude_bin=str(self.claude_cfg.get("claude_bin", "claude")),
            )

        if self._ag_agent_fn is None:
            raise RuntimeError(
                f"Cannot dispatch role `{role_label}` on backend `antigravity` outside run_workflow (no `agent` callable)."
            )
        kwargs: dict[str, Any] = {
            "role": role_label,
            "model": spec["model"],
            "schema": schema,
        }
        if spec["type_name"] == "research":
            kwargs["type_name"] = "research"
        handle = self._ag_agent_fn(system_prompt, **kwargs)
        return AntigravitySession(
            handle,
            model=spec["model"],
            state=self.state,
            wt=wt,
            slug=slug,
            watch_transcript=watch_transcript,
        )


def _parse_iso_dt(raw: str | None) -> datetime.datetime | None:
    if not raw:
        return None
    try:
        return datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except Exception:
        return None


def _is_bot_login(login: str) -> bool:
    low = (login or "").strip().lower()
    return (
        not low
        or low.endswith("[bot]")
        or low in (
            "github-actions",
            "github-actions[bot]",
            "cloudflare-workers-and-pages",
            "cloudflare-workers-and-pages[bot]",
            "dependabot",
            "dependabot[bot]",
            "renovate",
            "renovate[bot]",
            "copilot",
            "coderabbitai",
        )
    )


def _is_automation_comment(body: str) -> bool:
    b = (body or "").strip()
    if not b:
        return True
    if "<!-- pr-claim -->" in b or "Claim released by " in b:
        return True
    if b.startswith((
        "Review notes (did not block the merge):",
        "Addressed ",
        "Confirmed ",
        "Resolved ",
    )):
        return True
    return False


async def check_external_pr_reviews(
    repo: str,
    num: int,
    handled_ids: list[str] | set[str] | None,
    run_cmd_fn: Callable[..., Any],
) -> dict[str, Any]:
    """Inspect live GitHub reviewDecision, reviews, inline review comments, and non-automation issue comments."""
    handled_set = {str(x) for x in (handled_ids or [])}
    fields = "state,isDraft,mergeable,headRefOid,reviewDecision,reviews,comments,commits"
    vres, ires = await asyncio.gather(
        run_cmd_fn(["gh", "pr", "view", str(num), "-R", repo, "--json", fields], timeout=45),
        run_cmd_fn(["gh", "api", f"repos/{repo}/pulls/{num}/comments"], timeout=45),
    )
    out: dict[str, Any] = {
        "ok": False,
        "state": "OPEN",
        "isDraft": False,
        "headRefOid": "",
        "reviewDecision": "",
        "changes_requested": False,
        "unaddressed_ids": [],
        "feedback_text": "",
    }
    if vres.returncode != 0:
        return out

    pr_data = json.loads((vres.stdout or "").lstrip("\ufeff") or "{}")
    inline_comments: list[dict[str, Any]] = []
    if ires.returncode == 0 and (ires.stdout or "").strip():
        try:
            parsed_inline = json.loads((ires.stdout or "").lstrip("\ufeff"))
            if isinstance(parsed_inline, list):
                inline_comments = parsed_inline
        except Exception:
            inline_comments = []

    out["ok"] = True
    out["state"] = str(pr_data.get("state") or "OPEN").upper()
    out["isDraft"] = bool(pr_data.get("isDraft", False))
    out["headRefOid"] = str(pr_data.get("headRefOid") or "")
    decision = str(pr_data.get("reviewDecision") or "").upper()
    out["reviewDecision"] = decision
    out["changes_requested"] = decision == "CHANGES_REQUESTED"

    # Latest commit timestamp on this PR
    head_commit_dt: datetime.datetime | None = None
    for c in pr_data.get("commits") or []:
        dt = _parse_iso_dt(c.get("committedDate") or c.get("authoredDate"))
        if dt is not None and (head_commit_dt is None or dt > head_commit_dt):
            head_commit_dt = dt

    unaddressed_ids: list[str] = []
    feedback_parts: list[str] = []

    for r in pr_data.get("reviews") or []:
        author = ((r.get("author") or {}).get("login") or "").strip()
        if _is_bot_login(author):
            continue
        rstate = str(r.get("state") or "").upper()
        body = (r.get("body") or "").strip()
        if rstate not in ("CHANGES_REQUESTED", "COMMENTED"):
            continue
        if rstate == "COMMENTED" and not body:
            continue
        rid = f"review:{r.get('id') or r.get('submittedAt') or author}"
        sub_dt = _parse_iso_dt(r.get("submittedAt"))
        if rid in handled_set:
            continue
        if head_commit_dt is not None and sub_dt is not None and sub_dt < head_commit_dt:
            continue
        unaddressed_ids.append(rid)
        feedback_parts.append(f"[Review {rstate} by @{author} at {r.get('submittedAt', '')}]\n{body or '(no body)'}")

    for ic in inline_comments:
        author = ((ic.get("user") or {}).get("login") or "").strip()
        if _is_bot_login(author):
            continue
        body = (ic.get("body") or "").strip()
        if not body:
            continue
        cid = f"inline:{ic.get('id')}"
        c_dt = _parse_iso_dt(ic.get("created_at"))
        if cid in handled_set:
            continue
        if head_commit_dt is not None and c_dt is not None and c_dt < head_commit_dt:
            continue
        path = ic.get("path") or ""
        line = ic.get("line") or ic.get("original_line") or ""
        unaddressed_ids.append(cid)
        feedback_parts.append(f"[Inline review comment by @{author} on {path}:{line}]\n{body}")

    for cm in pr_data.get("comments") or []:
        author = ((cm.get("author") or {}).get("login") or "").strip()
        if _is_bot_login(author) or author.lower() == str(_cfg.get("owner_login", "<none>")).lower():
            continue
        body = (cm.get("body") or "").strip()
        if _is_automation_comment(body):
            continue
        cid = f"comment:{cm.get('id') or cm.get('createdAt') or author}"
        c_dt = _parse_iso_dt(cm.get("createdAt"))
        if cid in handled_set:
            continue
        if head_commit_dt is not None and c_dt is not None and c_dt < head_commit_dt:
            continue
        unaddressed_ids.append(cid)
        feedback_parts.append(f"[PR comment by @{author} at {cm.get('createdAt', '')}]\n{body}")

    out["unaddressed_ids"] = unaddressed_ids
    out["feedback_text"] = "\n\n".join(feedback_parts)
    return out


async def verify_pr_merge_safe(
    repo: str,
    num: int,
    expected_sha: str,
    run_cmd_fn: Callable[..., Any],
) -> tuple[bool, str]:
    """Final pre-merge recheck: block merge if PR became draft, moved HEAD, closed, or has CHANGES_REQUESTED."""
    res = await run_cmd_fn(
        ["gh", "pr", "view", str(num), "-R", repo, "--json", "state,isDraft,headRefOid,reviewDecision"],
        timeout=30,
    )
    if res.returncode != 0:
        return (False, f"pre-merge gh pr view failed: {(res.stderr or '').strip()[:120]}")
    data = json.loads((res.stdout or "").lstrip("\ufeff") or "{}")
    if str(data.get("state") or "").upper() != "OPEN":
        return (False, f"state={data.get('state')}")
    if data.get("isDraft"):
        return (False, "PR is draft")
    if expected_sha and data.get("headRefOid") and data.get("headRefOid") != expected_sha:
        return (False, f"head SHA moved ({data.get('headRefOid', '')[:9]})")
    if str(data.get("reviewDecision") or "").upper() == "CHANGES_REQUESTED":
        return (False, "reviewDecision=CHANGES_REQUESTED")
    return (True, "")
