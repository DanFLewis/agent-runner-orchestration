#!/usr/bin/env python3
"""Autonomous queue refiller for SubQ Agent orchestrators (Cockatrice + Webatrice).

Replaces Claude-only `refill-queue.py` so Agent (`opencode-go/example-model`) can
top up `overnight-queue.json` and `webatrice-queue.json` whenever launchable work runs
low or drains completely.

Used in two ways:
  1. In-process by `desktop-runner.py` and `web-runner.py`
     via `RefillController` / `refill_queue_once(...)`.
  2. Standalone CLI (`python refill.py --once` or `--watch` daemon) so an
     already-running orchestrator receives fresh slices on disk without restarting.
"""

from __future__ import annotations

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import argparse
import asyncio
import datetime
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Callable

PLANS_DIR = _cfg.PLANS_DIR
WIKI_DIR = _cfg.WIKI_DIR
COCKATRICE_REPO = _cfg.COCKATRICE_REPO
WEBATRICE_REPO = _cfg.WEBATRICE_REPO
BASH_BIN = "C:/Program Files/Git/bin/bash.exe"

if PLANS_DIR not in sys.path:
    sys.path.insert(0, PLANS_DIR)

from agent_gateway import (
    DEFAULT_AGENT_MODEL,
    ModelGateway,
    QuotaExhaustedError,
    _norm_path,
)

REFILL_SCHEMA = {
    "type": "object",
    "properties": {
        "added_count": {"type": "integer"},
        "added_slugs": {"type": "array", "items": {"type": "string"}},
        "exhausted": {"type": "boolean"},
        "notes": {"type": "string"},
    },
    "required": ["added_count", "added_slugs", "exhausted", "notes"],
}

P5_SHELVED_RE = re.compile(
    r"\b(?:planechase|chaosensues|planeswalkedto|archenemy|setinmotion|"
    r"perpetual|conjure|specializes|makecard\.definedname|"
    r"bookkeeping|crankcontraption|stickers|attractions|ante|subgame)\b",
    re.I,
)


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _load_json(path: str, default: Any) -> Any:
    if not os.path.isfile(path):
        return default
    with open(path, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def _save_json_atomic(path: str, payload: Any) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def _run_sync(
    cmd: list[str],
    *,
    cwd: str | None = None,
    timeout: int = 90,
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


async def _run_async(
    cmd: list[str],
    *,
    cwd: str | None = None,
    timeout: int = 90,
) -> subprocess.CompletedProcess[str]:
    return await asyncio.to_thread(_run_sync, cmd, cwd=cwd, timeout=timeout)


def _slug_ok(slug: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]{2,64}", slug or ""))


async def _collect_cockatrice_context(queue: dict[str, Any]) -> str:
    cfg = queue.get("config") or {}
    repo_slug = cfg.get("repo", _cfg.REPO_MAIN)
    upstream_ref = cfg.get("upstream_ref", "commander/develop")

    # Fetch latest develop + open PRs + open issues (0 LLM)
    await _run_async(["git", "-C", COCKATRICE_REPO, "fetch", "-q", "commander", "develop"], timeout=60)
    log_res, pr_res, iss_res, card_sup_res, val_tgt_res = await asyncio.gather(
        _run_async(["git", "-C", COCKATRICE_REPO, "log", "-n", "35", "--oneline", upstream_ref], timeout=30),
        _run_async(["gh", "pr", "list", "-R", repo_slug, "--state", "open", "--limit", "50", "--json", "number,headRefName,title,isDraft"], timeout=45),
        _run_async(["gh", "issue", "list", "-R", repo_slug, "--state", "open", "--limit", "40", "--json", "number,title,labels,url"], timeout=45),
        _run_async(["git", "-C", COCKATRICE_REPO, "show", f"{upstream_ref}:libcockatrice_protocol/libcockatrice/protocol/pb/response_card_support.proto"], timeout=30),
        _run_async(["git", "-C", COCKATRICE_REPO, "show", f"{upstream_ref}:libcockatrice_protocol/libcockatrice/protocol/pb/response_valid_targets.proto"], timeout=30),
    )

    sup_text = card_sup_res.stdout or ""
    tgt_text = val_tgt_res.stdout or ""
    u5_missing = "ability_key" not in sup_text or "activation_zone" not in sup_text
    u6_missing = "min_targets" not in tgt_text or "max_targets" not in tgt_text

    return (
        f"Git HEAD commits on `{upstream_ref}` (do NOT re-queue shipped work):\n"
        f"```text\n{(log_res.stdout or '').strip()[:3000]}\n```\n\n"
        f"Protocol readiness for Webatrice Train U:\n"
        f"- U5-S (`Response_CardSupport.Ability` zone + ability_key): {'NEEDED' if u5_missing else 'ALREADY IN PROTO'}\n"
        f"- U6-S (`Response_ValidTargets` min_targets + max_targets): {'NEEDED' if u6_missing else 'ALREADY IN PROTO'}\n\n"
        f"Open PRs on `{repo_slug}` (skip overlaps):\n"
        f"```json\n{(pr_res.stdout or '[]').strip()[:4000]}\n```\n\n"
        f"Open GitHub Issues on `{repo_slug}` (inspect actionable C++ bug/unautomated gaps via `gh issue view <N> -R {repo_slug}`):\n"
        f"```json\n{(iss_res.stdout or '[]').strip()[:5000]}\n```"
    )


async def _collect_webatrice_context(queue: dict[str, Any]) -> str:
    cfg = queue.get("config") or {}
    repo_slug = cfg.get("repo", _cfg.REPO_WEB)
    up_remote = cfg.get("upstream_remote", "origin")
    base_branch = cfg.get("base_branch", "main")
    ref = f"{up_remote}/{base_branch}"

    await _run_async(
        ["git", "-C", WEBATRICE_REPO, "fetch", "-q", "--no-recurse-submodules", up_remote, base_branch],
        timeout=60,
    )
    log_res, pr_res, iss_res, pin_res, sup_res, tgt_res, srv_sup_res, srv_tgt_res = await asyncio.gather(
        _run_async(["git", "-C", WEBATRICE_REPO, "log", "-n", "25", "--oneline", ref], timeout=30),
        _run_async(["gh", "pr", "list", "-R", repo_slug, "--state", "open", "--limit", "40", "--json", "number,headRefName,title,isDraft"], timeout=45),
        _run_async(["gh", "issue", "list", "-R", repo_slug, "--state", "open", "--limit", "40", "--json", "number,title,labels,url"], timeout=45),
        _run_async(["git", "-C", WEBATRICE_REPO, "ls-tree", ref, "vendor/cockatrice"], timeout=20),
        _run_async(["git", "-C", COCKATRICE_REPO, "show", "commander/develop:libcockatrice_protocol/libcockatrice/protocol/pb/response_card_support.proto"], timeout=20),
        _run_async(["git", "-C", COCKATRICE_REPO, "show", "commander/develop:libcockatrice_protocol/libcockatrice/protocol/pb/response_valid_targets.proto"], timeout=20),
        _run_async(["git", "-C", COCKATRICE_REPO, "rev-parse", "--short=9", "commander/develop"], timeout=20),
        _run_async(["git", "-C", COCKATRICE_REPO, "show", "commander/develop:docs/proto-registry.md"], timeout=20),
    )

    sup_ok = ("ability_key" in (sup_res.stdout or "")) and ("zone" in (sup_res.stdout or ""))
    tgt_ok = ("min_targets" in (tgt_res.stdout or "")) and ("max_targets" in (tgt_res.stdout or ""))
    pin_line = (pin_res.stdout or "").strip()

    return (
        f"Latest commits on `{ref}` (do NOT re-queue shipped items):\n"
        f"```text\n{(log_res.stdout or '').strip()[:2500]}\n```\n\n"
        f"Submodule state: pinned `{pin_line}` vs server `commander/develop` `{(srv_sup_res.stdout or '').strip()}`\n"
        f"- Server `Response_CardSupport` has zone+ability_key: {sup_ok}\n"
        f"- Server `Response_ValidTargets` has min_targets+max_targets: {tgt_ok}\n\n"
        f"Open PRs on `{repo_slug}` (skip items already in open PRs):\n"
        f"```json\n{(pr_res.stdout or '[]').strip()[:3500]}\n```\n\n"
        f"Open GitHub Issues on `{repo_slug}` (inspect details via `gh issue view <N> -R {repo_slug}`):\n"
        f"```json\n{(iss_res.stdout or '[]').strip()[:5000]}\n```"
    )


def _validate_cockatrice_new_items(
    base_items: list[dict[str, Any]],
    candidate_items: list[dict[str, Any]],
    slices_st: dict[str, Any],
    log_fn: Callable[[str], None],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Filter staged Cockatrice slices through slug, P5, and `spec-check.py` gates."""
    base_slugs = {it["slug"] for it in base_items if it.get("slug")}
    done_or_existing = set(base_slugs)

    kept_new: list[dict[str, Any]] = []
    valid_after_slugs = set(base_slugs)

    check_q_path = f"{PLANS_DIR}/scratch/spec-check-{os.getpid()}-{int(time.time() * 1000)}.json"
    os.makedirs(f"{PLANS_DIR}/scratch", exist_ok=True)
    try:
        _save_json_atomic(check_q_path, {"items": [it for it in candidate_items if isinstance(it, dict)]})
        for it in candidate_items:
            if not isinstance(it, dict):
                continue
            slug = str(it.get("slug") or "").strip()
            if slug in base_slugs:
                continue
            if not slug or slug in done_or_existing or not _slug_ok(slug):
                log_fn(f"[refill] Dropped invalid/duplicate slug: `{slug}`")
                continue
            if slices_st.get(slug, {}).get("status") in ("done", "running", "pr_open", "quarantined"):
                log_fn(f"[refill] Dropped already-active/done/quarantined slug: `{slug}`")
                continue
            spec = str(it.get("spec") or "").strip()
            files = it.get("files") or []
            if not spec or not isinstance(files, list) or not files:
                log_fn(f"[refill] Dropped `{slug}` (missing spec or files)")
                continue
            if P5_SHELVED_RE.search(f"{slug} {it.get('title', '')} {spec}"):
                log_fn(f"[refill] Dropped `{slug}` (matches P5 shelved mechanic)")
                continue

            sc = _run_sync(
                [sys.executable, f"{PLANS_DIR}/spec-check.py", "--queue", check_q_path, slug],
                cwd=PLANS_DIR,
                timeout=45,
            )
            if sc.returncode != 0:
                err = (sc.stderr or sc.stdout or "").strip().splitlines()[-1:] or ["spec-check failed"]
                log_fn(f"[refill] Dropped `{slug}` (`spec-check.py` exit {sc.returncode}: {err[0][:160]})")
                continue

            kept_new.append(it)
            done_or_existing.add(slug)
            valid_after_slugs.add(slug)
    finally:
        try:
            os.remove(check_q_path)
        except FileNotFoundError:
            pass

    # Also drop unknown depends_on created by filtering
    cleaned_new: list[dict[str, Any]] = []
    for it in kept_new:
        deps = [d for d in (it.get("depends_on") or []) if d in valid_after_slugs and d != it["slug"]]
        it["depends_on"] = deps
        it.setdefault("kind", "wave")
        it.setdefault("priority", 2)
        cleaned_new.append(it)

    return cleaned_new, [it["slug"] for it in cleaned_new]


def _validate_webatrice_new_items(
    base_items: list[dict[str, Any]],
    candidate_items: list[dict[str, Any]],
    cfg: dict[str, Any],
    slices_st: dict[str, Any],
    log_fn: Callable[[str], None],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Filter staged Webatrice slices for schema completeness & valid repo paths."""
    ref = f"{cfg.get('upstream_remote', 'origin')}/{cfg.get('base_branch', 'main')}"
    ls_res = _run_sync(["git", "-C", WEBATRICE_REPO, "ls-tree", "-r", "--name-only", ref], timeout=30)
    tracked_dirs: set[str] = set()
    if ls_res.returncode == 0:
        for p in ls_res.stdout.splitlines():
            tracked_dirs.add(os.path.dirname(p.strip()).replace("\\", "/"))

    base_slugs = {it["slug"] for it in base_items if it.get("slug")}
    seen_slugs = set(base_slugs)
    kept_new: list[dict[str, Any]] = []

    for it in candidate_items:
        if not isinstance(it, dict):
            continue
        slug = str(it.get("slug") or "").strip()
        if slug in base_slugs:
            continue
        if not slug or slug in seen_slugs or not _slug_ok(slug):
            log_fn(f"[refill] Dropped invalid/duplicate Webatrice slug: `{slug}`")
            continue
        if slices_st.get(slug, {}).get("status") in ("done", "running", "pr_open", "quarantined"):
            log_fn(f"[refill] Dropped already-active/done/quarantined Webatrice slug: `{slug}`")
            continue
        spec = str(it.get("spec") or "").strip()
        files = it.get("files") or []
        if not spec or not isinstance(files, list) or not files:
            log_fn(f"[refill] Dropped Webatrice `{slug}` (missing spec or files)")
            continue
        bad_paths = [
            f for f in files
            if not str(f).startswith(("packages/", ".")) or (
                tracked_dirs and not any(
                    str(f).replace("\\", "/").startswith(d)
                    for d in ("packages/webatrice/src/", "packages/sockatrice/src/", "packages/datatrice/src/", "vendor/")
                )
            )
        ]
        if bad_paths:
            log_fn(f"[refill] Dropped Webatrice `{slug}` (invalid paths: {bad_paths[:3]})")
            continue

        it.setdefault("kind", "web-ui")
        it.setdefault("priority", 2)
        it.setdefault("depends_on", [])
        it.setdefault("sockatrice_touched", any("packages/sockatrice/" in str(f) for f in files))
        it.setdefault("datatrice_touched", any("packages/datatrice/" in str(f) for f in files))
        it.setdefault("i18n_touched", any(str(f).endswith(".i18n.json") for f in files))
        kept_new.append(it)
        seen_slugs.add(slug)

    for it in kept_new:
        it["depends_on"] = [d for d in (it.get("depends_on") or []) if d in seen_slugs and d != it["slug"]]

    return kept_new, [it["slug"] for it in kept_new]


def _parse_staging_candidates(staging_path: str) -> list[dict[str, Any]]:
    if not os.path.isfile(staging_path):
        return []
    try:
        with open(staging_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return []
    if isinstance(data, list):
        return [x for x in data if isinstance(x, dict)]
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return [x for x in data["items"] if isinstance(x, dict)]
    return []


def _build_cockatrice_refill_prompt(
    queue_path: str,
    staging_path: str,
    need: int,
    live_ctx: str,
    existing_slugs: list[str],
) -> str:
    return (
        f"You are staging up to {need} new Cockatrice slice definitions into `{_norm_path(staging_path)}` (working directory `{PLANS_DIR}`) so SubQ Agent autonomous workers never run out of valid Cockatrice slices.\n"
        f"Read `{_norm_path(queue_path)}` if you want schema examples, but NEVER modify `{_norm_path(queue_path)}` directly — write your candidate list ONLY to `{_norm_path(staging_path)}`.\n\n"
        f"{live_ctx}\n\n"
        "Where to pull slices from (STRICT priority order):\n"
        "1. **Actionable open `" + _cfg.REPO_MAIN + "` GitHub issues** (`player-report`, `bug`, `unautomated`, `slice-ready` — run `gh issue view <N> -R " + _cfg.REPO_MAIN + "`; skip `#556` and auth rollout epics `#771-#779`).\n"
        "2. **Webatrice Train U server protocol prerequisites** (if U5-S or U6-S is NEEDED above and not yet implemented in `libcockatrice_protocol` / `server_rules_support`): add concise server slices `train-u5s-cardsupport-zone-key` / `train-u6s-validtargets-minmax`.\n"
        "3. **`" + _cfg.WIKI_DIR + "/Current-Priorities.md` + `Remaining-Slices.md` + `deck-audit.md` + `" + _cfg.PLANS_DIR + "/coverage-blockers.md` + `Still-Manual.md` + `refill-candidates.md`:**\n"
        "   - Work strictly in tier order (P0 -> P1 -> P2 -> P3 -> verified P4 ONLY; NEVER queue P5 shelved mechanics like Planechase, Alchemy/Perpetual/Conjure/Seek/Specialize, Archenemy, Un-sets/Stickers/Attractions, Ante/Subgame).\n"
        "   - Grep instead of reading giant files whole.\n"
        "   - Before proposing ANY item, verify in `" + _cfg.COCKATRICE_REPO + "` (`commander/develop`) that the bug/gap actually still exists in the current code.\n"
        f"   - Never duplicate any already-existing queue slug ({len(existing_slugs)} total, e.g. last 30: "
        + ", ".join(existing_slugs[-30:])
        + ") or any open PR branch.\n\n"
        "Schema & Verification Rules (MANDATORY):\n"
        "- Each candidate item must match existing `overnight-queue.json` entries: `slug` (kebab-case `train-...` or `fix-...`, <= 48 chars), `priority` (1 or 2), `kind` (`wave` or `fix`), `title`, `depends_on` (list), `files` (accurate repo-relative paths checked against `" + _cfg.COCKATRICE_REPO + "`), `test_target` (`forge_coverage_test` or exact cmake target), `grep` (if `forge_coverage_test` / card gap), and `spec` with `IN SCOPE:` / `OUT OF SCOPE:` plus real card counts/names via `python " + _cfg.PLANS_DIR + "/count-cards.py REGEX`.\n"
        "- Never include `claude_model` forcing Claude/Opus; omit model override so Agent runs it.\n"
        "- Never say \"edit only the listed files\" in `spec`.\n"
        f"- Write candidates to `{_norm_path(staging_path)}` as `{{\"items\": [...]}}` (or JSON array `[...]`) using UTF-8 LF, then check `bash {_cfg.PLANS_DIR}/owned.sh --blocking <files>` and `python {_cfg.PLANS_DIR}/spec-check.py --queue {_norm_path(staging_path)} <slug>` for EVERY candidate slice before finishing. Chain candidates sharing non-hub files using `depends_on`.\n"
        f"- NEVER edit `{_norm_path(queue_path)}`, `overnight-state.json`, or `overnight-runner-state.json`. Do NOT commit or push anything.\n"
        "- Return JSON matching REFILL_SCHEMA (`added_count`, `added_slugs`, `exhausted`, `notes`)."
    )


def _build_webatrice_refill_prompt(
    queue_path: str,
    staging_path: str,
    need: int,
    live_ctx: str,
    existing_slugs: list[str],
) -> str:
    text = (
        f"You are staging up to {need} high-value, well-scoped Webatrice slices into `{_norm_path(staging_path)}` (working directory `{PLANS_DIR}`) against `{_cfg.REPO_WEB}` (`origin/main`) so Webatrice Agent workers never run out of ready slices.\n"
        f"Read `{_norm_path(queue_path)}` if you want schema examples, but NEVER modify `{_norm_path(queue_path)}` directly — write your candidate list ONLY to `{_norm_path(staging_path)}`.\n\n"
        f"{live_ctx}\n\n"
        "Where to pull slices from (in priority order):\n"
        "1. **Actionable open `" + _cfg.REPO_WEB + "` GitHub issues** (inspect with `gh issue view <N> -R " + _cfg.REPO_WEB + "`; verify files in `" + _cfg.WEBATRICE_REPO + "` on `origin/main` first; skip open-ended/design epics like `#399` or auth items blocked on undeployed server commands, and skip issues already covered by open PRs).\n"
        "2. **`" + _cfg.WIKI_DIR + "/Remaining-Slices.md` §5 (`Train U`: `U1`, `U3`–`U9`) + `" + _cfg.PLANS_DIR + "/plan-webatrice-ux-polish.md` + `plan-mana-costs.md` + `Still-Manual.md` client gaps (like filter-land per-mana picks):**\n"
        "   - IMPORTANT: `U5` (`web-ability-list`), `U6` (`web-target-mode`), `U7` (`web-gesture-split`), and `U8` (`web-permanent-action-bar`) depend on `vendor/cockatrice` having `Response_CardSupport.Ability.{zone,ability_key}` and `Response_ValidTargets.{min_targets,max_targets}`. Only queue `U5`/`U6`/`U7`/`U8` if those fields already exist on `vendor/cockatrice` in `origin/main` (or add a clean `chore-bump-vendor-cockatrice` slice with `vendor_touched: true` ONLY if the fields ALREADY merged into `" + _cfg.REPO_MAIN + "` `commander/develop`!).\n"
        "3. Never duplicate any existing `webatrice-queue.json` slug ("
        + ", ".join(existing_slugs)
        + ") or open PR branch.\n\n"
        "Schema & Safety Rules (MANDATORY):\n"
        f"- Write candidates to `{_norm_path(staging_path)}` as a JSON array `[...]` (or `{{\"items\": [...]}}`) using UTF-8 LF.\n"
        "- Each candidate item must include: `slug` (`web-...`, <= 40 chars), `priority` (1 or 2), `kind` (`web-ui`), `title`, `depends_on` (chain any slices editing the same `.tsx`/`.ts` files), `sockatrice_touched` (bool), `datatrice_touched` (bool), `i18n_touched` (bool), `files` (real repo-relative paths verified on `" + _cfg.WEBATRICE_REPO + "` `origin/main`), `vitest_specs` (relative to package root), and detailed `spec` (`IN SCOPE:` / `OUT OF SCOPE:`, exact test cases, reminder for `board-motion` class if transitions added and `npm run -w @autotrice/web translate` if `.i18n.json` changed).\n"
        f"- NEVER edit `{_norm_path(queue_path)}`, `webatrice-state.json`, or `webatrice-runner-state.json`. Do NOT commit or push anything.\n"
        "- Return JSON matching REFILL_SCHEMA."
    )
    base = (_load_json(queue_path, {}).get("config") or {}).get("base_branch", "main")
    return text.replace("origin/main", f"origin/{base}")


async def refill_queue_once(
    repo_kind: str,
    queue_path: str,
    state_path: str,
    *,
    need: int = 6,
    gateway: ModelGateway | None = None,
    state: dict[str, Any] | None = None,
    timeout_sec: int = 2400,
    log_fn: Callable[[str], None] = print,
) -> dict[str, Any]:
    """Invoke SubQ Agent once to stage & append validated slices into `queue_path`."""
    queue = _load_json(queue_path, {})
    if not queue or "items" not in queue:
        raise RuntimeError(f"Invalid queue file: {queue_path}")

    st = state if state is not None else _load_json(state_path, {"slices": {}, "prs": {}, "telemetry": {}})
    before_items = json.loads(json.dumps(queue.get("items") or []))
    before_slugs = {str(it.get("slug") or "") for it in before_items if it.get("slug")}
    existing_slugs = [str(it.get("slug") or "") for it in before_items if it.get("slug")]

    cfg = queue.get("config") or {}
    gw = gateway or ModelGateway(
        requested_backend="opencode",
        cfg=cfg,
        state=st,
        ag_agent_fn=None,
        log_fn=log_fn,
    )
    if gw.in_quota_cooldown():
        return {"added_count": 0, "added_slugs": [], "exhausted": False, "notes": "quota cooldown active"}

    os.makedirs(f"{PLANS_DIR}/scratch", exist_ok=True)
    staging_path = f"{PLANS_DIR}/scratch/refill-{repo_kind}-{os.getpid()}-{int(time.time() * 1000)}.json"
    try:
        os.remove(staging_path)
    except FileNotFoundError:
        pass

    refill_model = gw.resolve_role("refill" if "refill" in gw.opencode_cfg else "worker")["model"]
    if repo_kind == "webatrice":
        live_ctx = await _collect_webatrice_context(queue)
        prompt = _build_webatrice_refill_prompt(queue_path, staging_path, need, live_ctx, existing_slugs)
        sys_prompt = "You are a careful Webatrice planning architect. Inspect `origin/main` and GitHub issues first, write validated candidate slices to the staging JSON file, and return REFILL_SCHEMA JSON."
    else:
        live_ctx = await _collect_cockatrice_context(queue)
        prompt = _build_cockatrice_refill_prompt(queue_path, staging_path, need, live_ctx, existing_slugs)
        sys_prompt = "You are a careful Cockatrice C++ slice planner. Inspect commander/develop, wiki priorities, coverage blockers, and GitHub issues, validate with spec-check.py --queue and owned.sh, write candidates to the staging JSON file, and return REFILL_SCHEMA JSON."

    log_fn(f"[refill:{repo_kind}] Running Agent queue refiller ({refill_model}) asking for ~{need} slices...")
    sess = gw.create_session(
        "worker",
        system_prompt=sys_prompt,
        role_label=f"Refill {repo_kind}",
        schema=REFILL_SCHEMA,
        cwd=PLANS_DIR,
        model_override=refill_model,
    )

    try:
        try:
            res = await sess(prompt, timeout_sec=timeout_sec, stall_timeout_sec=480, wt=PLANS_DIR, slug=f"refill-{repo_kind}")
        except QuotaExhaustedError:
            raise
        except Exception as exc:
            log_fn(f"[refill:{repo_kind}] Refill session error: {exc}")
            res = {"added_count": 0, "added_slugs": [], "exhausted": False, "notes": str(exc)[:200]}

        staged_candidates = _parse_staging_candidates(staging_path)

        # Reload latest queue & state on disk so concurrent runner updates/launches are never clobbered
        try:
            current_queue = _load_json(queue_path, {})
            if not current_queue or "items" not in current_queue:
                raise ValueError("missing items")
        except Exception as exc:
            log_fn(f"[refill:{repo_kind}] Queue JSON unreadable after refill ({exc}); restoring pre-refill items")
            queue["items"] = before_items
            _save_json_atomic(queue_path, queue)
            return {"added_count": 0, "added_slugs": [], "exhausted": False, "notes": f"JSON restore: {exc}"}

        disk_slices = (_load_json(state_path, {"slices": {}}).get("slices") or {}) if state_path else {}
        slices_st = {**disk_slices, **(st.get("slices") or {})}
        current_items = list(current_queue.get("items") or [])

        if staged_candidates:
            base_items = current_items
            candidate_items = staged_candidates
        else:
            # The model bypassed the staging file. Keep the queue exactly as it is:
            # items added by other tools during this session are not ours to validate,
            # and the old fallback dropped them (43 t5 slices were lost this way).
            base_items = current_items
            candidate_items = []

        if repo_kind == "webatrice":
            kept_new, kept_slugs = _validate_webatrice_new_items(base_items, candidate_items, current_queue.get("config") or cfg, slices_st, log_fn)
        else:
            kept_new, kept_slugs = _validate_cockatrice_new_items(base_items, candidate_items, slices_st, log_fn)

        merged_items = base_items + kept_new
        if kept_new or len(merged_items) != len(current_items):
            final_queue = {
                **current_queue,
                "config": current_queue.get("config") or cfg,
                "items": merged_items,
            }
            _save_json_atomic(queue_path, final_queue)

        log_fn(f"[refill:{repo_kind}] Completed: validated_added={len(kept_slugs)} {kept_slugs} | exhausted={bool(res.get('exhausted'))}")
        return {
            "added_count": len(kept_slugs),
            "added_slugs": kept_slugs,
            "exhausted": bool(res.get("exhausted", False)) and len(kept_slugs) == 0,
            "notes": str(res.get("notes") or "")[:300],
        }
    finally:
        try:
            os.remove(staging_path)
        except FileNotFoundError:
            pass


class RefillController:
    """Rate-limited in-process refill coordinator for a live orchestrator loop."""

    def __init__(
        self,
        *,
        repo_kind: str,
        queue_path: str,
        state_path: str,
        success_cooldown_sec: int = 900,
        empty_cooldown_sec: int = 3600,
        max_consecutive_empty: int = 2,
    ) -> None:
        self.repo_kind = repo_kind
        self.queue_path = queue_path
        self.state_path = state_path
        self.success_cooldown_sec = success_cooldown_sec
        self.empty_cooldown_sec = empty_cooldown_sec
        self.max_consecutive_empty = max_consecutive_empty
        self.lock = asyncio.Lock()
        self.task: asyncio.Task[dict[str, Any]] | None = None
        self.last_attempt_mono: float = 0.0
        self.next_allowed_mono: float = 0.0
        self.consecutive_empty: int = 0
        self.marked_exhausted: bool = False

    def poll_task(self, log_fn: Callable[[str], None] = print) -> dict[str, Any] | None:
        if self.task is None or not self.task.done():
            return None
        try:
            res = self.task.result()
        except QuotaExhaustedError as qexc:
            log_fn(f"[refill:{self.repo_kind}] Quota limit during refill: {qexc}")
            self.next_allowed_mono = time.monotonic() + self.empty_cooldown_sec
            res = {"added_count": 0, "added_slugs": [], "exhausted": False, "notes": "quota"}
        except Exception as exc:
            log_fn(f"[refill:{self.repo_kind}] Background refill failed: {exc}")
            self.next_allowed_mono = time.monotonic() + self.empty_cooldown_sec
            res = {"added_count": 0, "added_slugs": [], "exhausted": False, "notes": str(exc)[:180]}
        finally:
            self.task = None
        return res

    def can_trigger(
        self,
        *,
        ready_launchable: int,
        free_slots: int,
        pending_total: int,
        draining_empty: bool = False,
    ) -> bool:
        if self.task is not None or self.marked_exhausted:
            return False
        now = time.monotonic()
        # Allow an immediate final check when completely drained unless we literally just ran
        min_gap = 120.0 if draining_empty else 0.0
        if now < self.next_allowed_mono and not (draining_empty and now - self.last_attempt_mono >= min_gap and self.consecutive_empty == 0):
            return False
        if draining_empty:
            return True
        if free_slots > 0 and (ready_launchable == 0 or (ready_launchable < free_slots and pending_total <= 4)):
            return True
        return False

    def start(
        self,
        *,
        need: int,
        gateway: ModelGateway,
        state: dict[str, Any],
        log_fn: Callable[[str], None] = print,
    ) -> asyncio.Task[dict[str, Any]]:
        self.last_attempt_mono = time.monotonic()

        async def _runner() -> dict[str, Any]:
            async with self.lock:
                res = await refill_queue_once(
                    self.repo_kind,
                    self.queue_path,
                    self.state_path,
                    need=need,
                    gateway=gateway,
                    state=state,
                    log_fn=log_fn,
                )
            added = int(res.get("added_count") or 0)
            now = time.monotonic()
            if added > 0:
                self.consecutive_empty = 0
                self.marked_exhausted = False
                self.next_allowed_mono = now + self.success_cooldown_sec
            else:
                self.consecutive_empty += 1
                self.next_allowed_mono = now + self.empty_cooldown_sec
                if bool(res.get("exhausted")) or self.consecutive_empty >= self.max_consecutive_empty:
                    self.marked_exhausted = True
            return res

        self.task = asyncio.create_task(_runner())
        return self.task


def _count_ready_cockatrice(queue_path: str, state_path: str) -> tuple[int, int, int]:
    q = _load_json(queue_path, {})
    st = _load_json(state_path, {"slices": {}}).get("slices", {})
    status = lambda s: st.get(s, {}).get("status", "pending")
    items = q.get("items") or []
    running = sum(1 for it in items if status(it["slug"]) == "running")
    ready = 0
    for it in items:
        s = it["slug"]
        if status(s) != "pending":
            continue
        if any(status(d) != "done" for d in it.get("depends_on", [])):
            continue
        r = _run_sync([BASH_BIN, f"{PLANS_DIR}/owned.sh", "--blocking", *it.get("files", [])], cwd=PLANS_DIR, timeout=30)
        if not r.stdout.strip():
            ready += 1
    max_w = int((q.get("config") or {}).get("max_concurrent_workers", 4))
    return ready, max(0, max_w - running), len(items)


def _count_ready_webatrice(queue_path: str, state_path: str) -> tuple[int, int, int]:
    q = _load_json(queue_path, {})
    st = _load_json(state_path, {"slices": {}}).get("slices", {})
    status = lambda s: st.get(s, {}).get("status", "pending")
    items = q.get("items") or []
    running = sum(1 for it in items if status(it["slug"]) == "running")
    ready = 0
    for it in items:
        s = it["slug"]
        if status(s) != "pending":
            continue
        if any(status(d) != "done" for d in it.get("depends_on", [])):
            continue
        ready += 1
    max_w = int((q.get("config") or {}).get("max_concurrent_workers", 3))
    return ready, max(0, max_w - running), len(items)


def _runner_alive(script_name: str) -> bool:
    r = _run_sync(
        [
            "powershell",
            "-NoProfile",
            "-Command",
            f"@(Get-CimInstance Win32_Process -Filter \"Name='python.exe' OR Name='pythonw.exe'\" | ?{{$_.CommandLine -like '*{script_name}*'}}).Count",
        ],
        timeout=20,
    )
    return r.stdout.strip() != "0"


def _spawn_runner(script_args: list[str], console_log: str) -> None:
    os.makedirs(f"{PLANS_DIR}/logs", exist_ok=True)
    py_dir = os.path.dirname(sys.executable)
    pyw = os.path.join(py_dir, "pythonw.exe")
    exe = pyw if os.path.isfile(pyw) else sys.executable
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        [exe, f"{_cfg.script('launch.py')}", "--append", console_log, *script_args],
        cwd=PLANS_DIR,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )


async def _watch_loop(
    *,
    repos: list[str],
    poll_sec: int,
    max_hours: float,
    restart_drained: bool,
) -> None:
    end_mono = time.monotonic() + max_hours * 3600.0
    next_attempt: dict[str, float] = {r: 0.0 for r in repos}
    print(f"[{_utc_now()}] refill --watch started for repos={repos}", flush=True)

    while time.monotonic() < end_mono:
        if os.path.isfile(f"{PLANS_DIR}/refill-stop"):
            print(f"[{_utc_now()}] refill-stop present; exiting.", flush=True)
            break
        all_stopped = True
        for rk in repos:
            stop_name = "webatrice-runner-stop" if rk == "webatrice" else "overnight-runner-stop"
            if os.path.isfile(f"{PLANS_DIR}/{stop_name}"):
                continue
            all_stopped = False
            qpath = f"{PLANS_DIR}/{'webatrice-queue.json' if rk == 'webatrice' else 'overnight-queue.json'}"
            spath = f"{PLANS_DIR}/{'webatrice-runner-state.json' if rk == 'webatrice' else 'overnight-runner-state.json'}"
            ready, free, _total = (
                _count_ready_webatrice(qpath, spath) if rk == "webatrice" else _count_ready_cockatrice(qpath, spath)
            )
            now = time.monotonic()
            if ready <= 1 and free > 0 and now >= next_attempt[rk]:
                try:
                    res = await refill_queue_once(
                        rk,
                        qpath,
                        spath,
                        need=max(free - ready, 6),
                        log_fn=lambda m: print(f"[{_utc_now()}] {m}", flush=True),
                    )
                    next_attempt[rk] = time.monotonic() + (900 if res["added_count"] > 0 else 3600)
                    if res["added_count"] > 0:
                        ready += res["added_count"]
                except QuotaExhaustedError as exc:
                    print(f"[{_utc_now()}] [watch:{rk}] Quota exhausted during refill; sleeping 300s ({exc})", flush=True)
                    next_attempt[rk] = time.monotonic() + 300
                except Exception as exc:
                    print(f"[{_utc_now()}] [watch:{rk}] Refill error; backing off 900s ({exc})", flush=True)
                    next_attempt[rk] = time.monotonic() + 900
            if restart_drained and ready > 0:
                script_args = (
                    ["web-runner.py", "--max-workers", "2"]
                    if rk == "webatrice"
                    else ["desktop-runner.py", "--max-workers", "4"]
                )
                key = "web-runner.py" if rk == "webatrice" else "desktop-runner.py"
                log_rel = "logs/webatrice-runner-console.log" if rk == "webatrice" else "logs/overnight-runner-console.log"
                if not _runner_alive(key):
                    print(f"[{_utc_now()}] [watch:{rk}] {ready} ready slices and runner stopped; starting `{key}`", flush=True)
                    _spawn_runner(script_args, log_rel)

        if all_stopped:
            print(f"[{_utc_now()}] All repo stop files present; exiting.", flush=True)
            break

        await asyncio.sleep(poll_sec)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SubQ Agent queue refiller (Cockatrice + Webatrice)")
    parser.add_argument("--repo", choices=["cockatrice", "webatrice", "both"], default="both")
    parser.add_argument("--once", action="store_true", help="Run a single refill pass and exit")
    parser.add_argument("--watch", action="store_true", help="Poll queues and auto-top-up / revive drained Agent runners")
    parser.add_argument("--need", type=int, default=6)
    parser.add_argument("--poll-sec", type=int, default=180)
    parser.add_argument("--max-hours", type=float, default=14.0)
    parser.add_argument("--no-restart", action="store_true", help="Do not restart stopped Agent runners in --watch mode")
    parser.add_argument("--model", default=DEFAULT_AGENT_MODEL)
    args = parser.parse_args(argv)

    targets = ["cockatrice", "webatrice"] if args.repo == "both" else [args.repo]
    if args.watch and not args.once:
        asyncio.run(
            _watch_loop(
                repos=targets,
                poll_sec=max(30, args.poll_sec),
                max_hours=max(0.1, args.max_hours),
                restart_drained=not args.no_restart,
            )
        )
        return 0

    async def _run_once() -> None:
        for rk in targets:
            qpath = f"{PLANS_DIR}/{'webatrice-queue.json' if rk == 'webatrice' else 'overnight-queue.json'}"
            spath = f"{PLANS_DIR}/{'webatrice-runner-state.json' if rk == 'webatrice' else 'overnight-runner-state.json'}"
            q = _load_json(qpath, {})
            cfg = dict(q.get("config") or {})
            cfg["backend"] = "opencode"
            gw = ModelGateway(
                requested_backend="opencode",
                cfg=cfg,
                state=_load_json(spath, {"slices": {}, "prs": {}, "telemetry": {}}),
                log_fn=print,
                opencode_model_override=args.model,
            )
            res = await refill_queue_once(rk, qpath, spath, need=args.need, gateway=gw, log_fn=print)
            print(json.dumps({rk: res}, indent=2))

    asyncio.run(_run_once())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
