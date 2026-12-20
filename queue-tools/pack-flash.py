#!/usr/bin/env python3
"""Zero-LLM rich context pack compiler tailored for Flash / low-cost slice workers.

Builds a self-contained `.flash-pack.md` (default <= 32 KB) so Flash workers spend
zero turns hunting through 100-340 KB source files:
  - Plan row, matching blockers, seam-map anchors
  - Numbered verbatim C++ hunks around matching tokens + 1 working sibling precedent
  - Pre-computed `git grep` test hits across `tests/` (catches stale assertions)
  - Exact alphabetical insertion hints for test CMake/list files
  - Forge card script samples and copy-pasteable build/test/gate commands
"""

from __future__ import annotations

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import argparse
import importlib.util
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PACK_SLICE_PATH = os.path.join(HERE, "pack-slice.py")
DEFAULT_CARDSFOLDERS = [
    _cfg.REPLACEMENTS_DIR + "/cardsfolder",
    _cfg.FORGE_CARDSFOLDER,
]
MAX_BYTES_DEFAULT = 56000


def load_pack_slice():
    spec = importlib.util.spec_from_file_location("pack_slice", PACK_SLICE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_git(repo_or_wt: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", repo_or_wt, *args],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def find_cardsfolder() -> str:
    env_dir = os.environ.get("FORGE_CARDSFOLDER", "").strip()
    if env_dir and os.path.isdir(env_dir):
        return env_dir
    for cand in DEFAULT_CARDSFOLDERS:
        if os.path.isdir(cand):
            return cand
    return ""


def find_wave_plan_for_row(row: str) -> str:
    m = re.match(r"^W(\d+)-", row.strip(), re.I)
    if m:
        p = os.path.join(HERE, f"wave{m.group(1)}-plan.md")
        if os.path.isfile(p):
            return p
    return os.path.join(HERE, "wave20-plan.md")


def extract_hunks(
    content: str,
    tokens: list[str],
    *,
    before: int = 12,
    after: int = 24,
    max_lines: int = 120,
) -> list[tuple[int, int, list[str]]]:
    """Return merged 1-based line hunks around token hits (plus fallback head)."""
    lines = content.splitlines()
    n = len(lines)
    if n == 0:
        return []
    if n <= max_lines:
        return [(1, n, [f"{i + 1:4d}: {lines[i]}" for i in range(n)])]

    low_tokens = [t.lower() for t in tokens if len(t) >= 3]
    ranges: list[tuple[int, int]] = []
    if low_tokens:
        for idx, raw in enumerate(lines, 1):
            low = raw.lower()
            if any(t in low for t in low_tokens):
                ranges.append((max(1, idx - before), min(n, idx + after)))
                if len(ranges) >= 8:
                    break

    if not ranges:
        # Include top of file (imports/helpers) + tail if no token hit
        end = min(n, max_lines)
        return [(1, end, [f"{i + 1:4d}: {lines[i]}" for i in range(end)])]

    # Merge overlapping ranges
    ranges.sort()
    merged: list[list[int]] = []
    for s, e in ranges:
        if merged and s <= merged[-1][1] + 4:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])

    out: list[tuple[int, int, list[str]]] = []
    used = 0
    for s, e in merged:
        if used >= max_lines:
            break
        take_e = min(e, s + (max_lines - used) - 1)
        snippet = [f"{i:4d}: {lines[i - 1]}" for i in range(s, take_e + 1)]
        out.append((s, take_e, snippet))
        used += len(snippet)
    return out


def grep_existing_tests(
    repo_or_wt: str,
    ref: str,
    wt: str | None,
    tokens: list[str],
    max_hits: int = 35,
) -> list[str]:
    clean = [t for t in tokens if len(t) >= 4 and re.match(r"^[A-Za-z0-9_.:$!/-]+$", t)]
    if not clean:
        return []
    pattern = "|".join(re.escape(t) for t in clean[:8])
    target = wt if (wt and os.path.isdir(wt)) else repo_or_wt
    args = ["grep", "-n", "-E", pattern]
    if not (wt and os.path.isdir(wt)):
        args.append(ref)
    args.extend(["--", "tests/rules", "tests/movecard_tests"])
    res = run_git(target, args)
    if res.returncode not in (0, 1) or not res.stdout.strip():
        return []
    hits: list[str] = []
    prefix = f"{ref}:"
    for raw in res.stdout.splitlines():
        ln = raw[len(prefix) :] if raw.startswith(prefix) else raw
        hits.append(ln[:160])
        if len(hits) >= max_hits:
            break
    return hits


def pick_sibling_test(
    ps,
    repo: str,
    ref: str,
    wt: str | None,
    resolved_files: list[str],
    repo_files: list[str],
) -> tuple[str, list[str]]:
    """Find 1 concise (<90 lines) existing test matching the subsystem."""
    stems = [
        os.path.splitext(os.path.basename(f))[0].replace("_handler", "")
        for f in resolved_files
    ]
    preferred = [
        "valid_selector_wascast_test.cpp",
        "changezone_computed_test.cpp",
        "guard_branch_spec_test.cpp",
        "triggered_blocker_players_test.cpp",
    ]
    candidates: list[str] = []
    for rf in repo_files:
        if not (rf.startswith("tests/rules/") or rf.startswith("tests/movecard_tests/")):
            continue
        if not rf.endswith("_test.cpp"):
            continue
        base = os.path.basename(rf)
        if base in ("card_effects_test.cpp", "card_script_test.cpp"):
            continue
        if any(st and st in base for st in stems):
            candidates.append(rf)
    for pref in preferred:
        for rf in repo_files:
            if rf.endswith("/" + pref):
                candidates.append(rf)

    for cand in candidates:
        txt = ps.read_repo_file(repo, ref, wt, cand)
        if not txt:
            continue
        lines = txt.splitlines()
        if 15 <= len(lines) <= 95:
            return cand, [f"{i + 1:4d}: {lines[i]}" for i in range(min(85, len(lines)))]
    for cand in candidates:
        txt = ps.read_repo_file(repo, ref, wt, cand)
        if txt:
            lines = txt.splitlines()
            return cand, [f"{i + 1:4d}: {lines[i]}" for i in range(min(70, len(lines)))]
    return "", []


def cmake_insert_hint(
    ps,
    repo: str,
    ref: str,
    wt: str | None,
    test_name: str,
) -> list[str]:
    hints: list[str] = []
    rules_cmake = ps.read_repo_file(repo, ref, wt, "tests/rules/CMakeLists.txt") or ""
    if rules_cmake:
        standalone_idx = rules_cmake.find("# Standalone rules tests")
        tail = rules_cmake[standalone_idx:] if standalone_idx >= 0 else rules_cmake
        names = re.findall(r"cockatrice_add_test\(\s*NAME\s+([A-Za-z0-9_]+)", tail)
        nxt = next((n for n in sorted(names) if n > test_name), "")
        if nxt:
            hints.append(
                f"`tests/rules/CMakeLists.txt`: insert alphabetically **before `{nxt}`** inside the Standalone block (never at EOF)."
            )
        elif names:
            hints.append(
                f"`tests/rules/CMakeLists.txt`: insert near alphabetically sorting standalone entries (`{names[-1]}`)."
            )

    mc_list = ps.read_repo_file(repo, ref, wt, "tests/movecard_tests/test-list.cmake") or ""
    if mc_list:
        entries = re.findall(r"^\s*([a-z0-9_]+_test)\s*$", mc_list, re.M)
        nxt = next((e for e in entries if e > test_name), "")
        if nxt:
            hints.append(
                f"`tests/movecard_tests/test-list.cmake`: insert **`{test_name}`** right before **`{nxt}`**."
            )
    return hints


ERR_LOG = os.path.join(HERE, "logs", "pack-flash-errors.log")
EXIT_TRANSIENT = 4  # the runner retries these with backoff instead of quarantining the slice


def log_pack_error(where: str, exc: BaseException) -> str:
    """Append the full traceback to logs/pack-flash-errors.log; return the formatted text."""
    import datetime
    import traceback

    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    try:
        os.makedirs(os.path.dirname(ERR_LOG), exist_ok=True)
        with open(ERR_LOG, "a", encoding="utf-8", errors="replace") as f:
            f.write(f"=== {datetime.datetime.now().isoformat(timespec='seconds')} pid={os.getpid()} argv={sys.argv[1:]}\n")
            f.write(f"where: {where}\n{tb}\n")
    except OSError:
        pass
    return tb


def list_repo_files_retry(ps, repo: str, ref: str, wt: str | None) -> list[str]:
    """ps.list_repo_files with retries (ref/index lock races with concurrent fetches) and ref fallbacks."""
    import time

    last: BaseException | None = None
    refs = [ref] + [r for r in ("origin/develop", "HEAD") if r != ref]
    for attempt in range(4):
        for r in refs if attempt >= 2 else refs[:1]:
            try:
                return ps.list_repo_files(repo, r, wt)
            except Exception as exc:  # noqa: BLE001
                last = exc
                log_pack_error(f"list_repo_files(repo={repo}, ref={r}) attempt {attempt + 1}", exc)
        time.sleep(1.5 * (attempt + 1))
    assert last is not None
    raise last


def is_transient_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return isinstance(exc, (OSError, subprocess.SubprocessError)) or any(
        k in msg
        for k in ("git ls-tree failed", "index.lock", "unable to", "timed out", "recycle-worktree.sh failed",
                  "could not", "permission denied", "being used by another process", "cannot lock ref")
    )


def run_guarded() -> int:
    """main() with full-traceback logging. A failure only ever affects this one slice invocation."""
    try:
        return main()
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001
        tb = log_pack_error("main", exc)
        # Root cause first so the runner's truncated stderr capture shows it, then the traceback.
        print(f"pack-flash error: {type(exc).__name__}: {str(exc)[:400]}", file=sys.stderr)
        print(tb, file=sys.stderr)
        return EXIT_TRANSIENT if is_transient_error(exc) else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Compile <= 32 KB Flash-ready slice pack.")
    parser.add_argument("--slug", required=True)
    parser.add_argument("--row", default="", help="Optional wave row (e.g. W20-7)")
    parser.add_argument("--outside-waves", default="", help="Reason when not a wave row")
    parser.add_argument("--plan", default="")
    parser.add_argument("--spec", default="")
    parser.add_argument("--files", default="", help="Comma-separated repo/base files")
    parser.add_argument("--blockers", default="", help="Comma-separated blocker tags")
    parser.add_argument("--grep", default="", help="Comma-separated code grep tokens")
    parser.add_argument("--test-grep", default="", help="Comma-separated specific tokens for tests/ grep (defaults to blockers)")
    parser.add_argument("--extra-hunk", action="append", default=[], help="Extra verbatim hunk path:start:end")
    parser.add_argument("--test-target", default="", help="Planned new test name for insert hints")
    parser.add_argument("--prepare-worktree", action="store_true")
    parser.add_argument("--worktree", default="")
    parser.add_argument("--out", default="")
    parser.add_argument("--repo", default=_cfg.COCKATRICE_REPO)
    parser.add_argument("--ref", default="commander/develop")
    parser.add_argument("--max-bytes", type=int, default=MAX_BYTES_DEFAULT)
    args = parser.parse_args()

    ps = load_pack_slice()
    plan_path = args.plan or (find_wave_plan_for_row(args.row) if args.row else ps.DEFAULT_PLAN)
    wt = ps.norm_win_path(args.worktree) if args.worktree else None

    source_line = ""
    if args.row:
        source_line = f"Source: wave row {args.row}. Name `{args.row}` in PR title."
    elif args.outside_waves:
        source_line = f"Source: outside waves — {args.outside_waves}"

    row_text = ps.find_plan_row(plan_path, args.row) if args.row else ""
    combined_spec = "\n".join(x for x in (source_line, row_text, args.spec) if x)

    ext_files, ext_blockers, ext_cards = ps.extract_tokens_from_text(combined_spec)
    cli_files = [x.strip() for x in args.files.split(",") if x.strip()]
    cli_blockers = [x.strip() for x in args.blockers.split(",") if x.strip()]
    cli_grep = [x.strip() for x in args.grep.split(",") if x.strip()]

    candidate_files = ps.dedupe(cli_files + ext_files)
    blockers = ps.dedupe(cli_blockers + ext_blockers)
    search_tokens = ps.dedupe(
        cli_grep
        + [b.split(":")[-1].split(".")[-1] for b in blockers]
        + [b for b in blockers]
    )

    repo_files = list_repo_files_retry(ps, args.repo, args.ref, wt)
    resolved_files, missing_files = ps.resolve_files(candidate_files, repo_files)

    if args.prepare_worktree:
        wt = ps.prepare_worktree(args.slug, candidate_files, resolved_files)

    blocker_lines = ps.stream_blocker_lines(ps.DEFAULT_BLOCKERS_MD, blockers + cli_grep, max_lines=20)
    _, extra_blockers, extra_cards = ps.extract_tokens_from_text("\n".join(blocker_lines))
    all_cards = ps.dedupe(ext_cards + extra_cards)
    cardsfolder = find_cardsfolder()
    cards = (
        ps.find_forge_cards(cardsfolder, all_cards, ps.dedupe(blockers + extra_blockers), max_cards=4, max_lines=16)
        if cardsfolder
        else []
    )
    seam_lines = ps.matching_seam_lines(ps.DEFAULT_SEAM_MAP, resolved_files)

    # Pull code hunks from target files (+ script_support.cpp if relevant)
    hunk_targets = list(resolved_files)
    if ps.SCRIPT_SUPPORT_PATH in repo_files and ps.SCRIPT_SUPPORT_PATH not in hunk_targets:
        hunk_targets.append(ps.SCRIPT_SUPPORT_PATH)

    hunks_by_file: list[tuple[str, int, list[tuple[int, int, list[str]]]]] = []
    for rel in hunk_targets[:6]:
        content = ps.read_repo_file(args.repo, args.ref, wt, rel)
        if content is None:
            continue
        is_ss = rel == ps.SCRIPT_SUPPORT_PATH
        hunks = extract_hunks(
            content,
            search_tokens,
            before=8 if is_ss else 12,
            after=18 if is_ss else 24,
            max_lines=70 if is_ss else 110,
        )
        hunks_by_file.append((rel, len(content.splitlines()), hunks))

    sibling_path, sibling_lines = pick_sibling_test(ps, args.repo, args.ref, wt, resolved_files, repo_files)
    test_grep_tokens = [x.strip() for x in args.test_grep.split(",") if x.strip()]
    if not test_grep_tokens:
        test_grep_tokens = ps.dedupe(
            [b.split(":")[-1].split(".")[-1] for b in blockers] + [g for g in cli_grep if len(g) >= 8]
        )
    test_hits = grep_existing_tests(args.repo, args.ref, wt, test_grep_tokens, max_hits=25)
    probe_name = args.test_target or f"{args.slug.replace('-', '_')}_test"
    insert_hints = cmake_insert_hint(ps, args.repo, args.ref, wt, probe_name)

    extra_hunks: list[tuple[str, int, int, list[str]]] = []
    for spec in args.extra_hunk:
        m = re.match(r"^(.+):(\d+):(\d+)$", spec.strip())
        if not m:
            continue
        erel, es, ee = m.group(1), int(m.group(2)), int(m.group(3))
        econtent = ps.read_repo_file(args.repo, args.ref, wt, erel)
        if not econtent:
            continue
        elines = econtent.splitlines()
        es = max(1, es)
        ee = min(len(elines), ee)
        extra_hunks.append((erel, es, ee, [f"{i:4d}: {elines[i - 1]}" for i in range(es, ee + 1)]))

    wt_disp = wt if wt else "<WT>"
    lines: list[str] = [
        f"# Flash Slice Pack: `{args.slug}`",
        f"- **Worktree:** `{wt_disp}` (`commander/develop`)",
        f"- **Listed Non-Test Files (expected set):** " + (", ".join(f"`{f}`" for f in resolved_files) or "(none resolved)"),
        f"- **Scaffold Test:** `python {HERE}/scaffold-slice.py --worktree {wt_disp} --slug {args.slug} --rules-test <name>_spec_test` (or `--movecard-test <name>_test`)",
        f"- **Build / Test (targeted ONLY — avoid full-repo compile-only):** `bash {HERE}/quiet-build.sh {wt_disp} <targets>` | `bash {HERE}/quiet-test.sh {wt_disp} <targets>`",
        f"- **Pre-PR Gate:** `python {HERE}/flash-gate.py --worktree {wt_disp}` then `bash {HERE}/pre-pr.sh {wt_disp} <targets> gap_guard_test`",
        "",
        "## Spec & Scope",
    ]
    if source_line:
        lines.append(f"- {source_line}")
    if row_text:
        lines.append(row_text)
    if args.spec:
        lines.append(f"- **Inline spec:** {args.spec}")
    if blockers:
        lines.append("- **Blocker tags:** " + ", ".join(f"`{b}`" for b in blockers))
    if cli_grep:
        lines.append("- **Search tokens:** " + ", ".join(f"`{g}`" for g in cli_grep))
    if missing_files:
        lines.append("- **Unresolved file patterns:** " + ", ".join(f"`{m}`" for m in missing_files))

    if blocker_lines:
        lines.extend(["", "## Matching Blockers"])
        lines.extend(blocker_lines[:15])

    if seam_lines:
        lines.extend(["", "## Seam Anchors"])
        lines.extend(seam_lines)

    # Code map (token -> file:line, plus example files). Best effort: a failure here must never
    # fail the pack or quarantine the slice, and it must leave room under the byte cap.
    try:
        used = len("\n".join(lines).encode("utf-8"))
        if used < args.max_bytes - 8000:
            cm = ps.code_map_sections(
                args.repo, args.ref, wt, resolved_files, ps.derive_search_tokens(combined_spec, blockers, cli_grep)
            )
            if cm and cm.strip() and used + len(cm.encode("utf-8")) < args.max_bytes - 6000:
                lines.append("")
                lines.extend(cm.rstrip("\n").split("\n"))
    except Exception as exc:  # noqa: BLE001
        log_pack_error("code_map_sections (ignored)", exc)

    if insert_hints:
        lines.extend(["", "## Test Registration Hints"])
        lines.extend(f"- {h}" for h in insert_hints)

    if test_hits:
        lines.extend(["", "## Existing Tests Referencing These Tokens (Check Before Final Run)"])
        lines.extend(f"- `{h}`" for h in test_hits)

    lines.extend(["", "## Verbatim Code Hunks"])
    for rel, total_lns, hunks in hunks_by_file:
        lines.append(f"### `{rel}` ({total_lns} lines)")
        for s, e, snippet in hunks:
            lines.append(f"```cpp // {rel} L{s}-L{e}")
            lines.extend(snippet)
            lines.append("```")

    if extra_hunks:
        lines.extend(["", "## Extra Reference Hunks"])
        for erel, es, ee, esnippet in extra_hunks:
            lines.append(f"### `{erel}` (L{es}-L{ee})")
            lines.append(f"```cpp // {erel} L{es}-L{ee}")
            lines.extend(esnippet)
            lines.append("```")

    if sibling_path and sibling_lines:
        lines.extend(["", f"## Sibling Test Example: `{sibling_path}`", "```cpp"])
        lines.extend(sibling_lines)
        lines.append("```")

    if cards:
        lines.extend(["", "## Forge Card Samples"])
        for cname, rel, snippet in cards:
            lines.append(f"### {cname} (`{rel}`)")
            lines.append("```")
            lines.extend(snippet)
            lines.append("```")

    lines.extend(
        [
            "",
            "## Flash Execution Checklist & Cheat-Sheet",
            "1. Read this pack + scaffolded test files once; add failing tests first (`quiet-build.sh` + `quiet-test.sh` confirm FAIL).",
            "2. Edit the listed files; an unlisted one only if `owned.sh --blocking` shows no owner, and name it under `## Extra files` in the PR body (no card-name branches; `script_support` <-> server parity).",
            "3. Fix any stale tests listed under *Existing Tests* above.",
            "4. Run `quiet-build.sh <wt> <targets> gap_guard_test` (NEVER build all / skip slow `compile-only.sh`) -> `python flash-gate.py --worktree <wt>` -> commit (LF only!) -> `pre-pr.sh <wt> <targets> gap_guard_test` -> push + open PR with a `## Still manual` section in the PR body (do NOT merge; no attribution lines).",
            "",
            "### Repo Idioms Cheat-Sheet (Save Read Turns)",
            "- **Bash on Windows:** `C:/Program Files/Git/bin/bash.exe <script>`",
            "- **Format:** `clang-format -i FILE` or `clang-format --style=file --lines=A:B FILE | diff --strip-trailing-cr FILE -` (NEVER run bare `clang-format-diff` without `git diff |`, it hangs forever reading stdin; strip `\\r` after `edit_file` if needed so `flash-gate.py` CR check passes).",
            "- **Manual refusal + gap log:** `#include \"../server_gap_recorder.h\"` -> call `gaplog::recordGap(ctx.game, QStringLiteral(\"refused:resolve\"), nameOf(ctx.spell), {}, link.api, reason, QStringLiteral(\"resolve\"));` within 25 lines before returning a non-empty refusal.",
            "- **Named rules sweep:** `card_script_test`, `expr_eval_test`, `valid_selector_test`, `gap_guard_test`.",
        ]
    )

    text = "\n".join(lines) + "\n"
    raw = text.encode("utf-8")
    if len(raw) > args.max_bytes:
        raw = raw[: args.max_bytes - 48]
        text = raw.decode("utf-8", "ignore") + "\n\n[truncated to max-bytes]\n"

    out_path = ps.norm_win_path(args.out) if args.out else ""
    if not out_path and wt:
        bdir = os.path.join(wt, "build")
        out_path = os.path.join(bdir if os.path.isdir(bdir) else wt, ".flash-pack.md").replace("\\", "/")

    if out_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, "wb") as f:
            f.write(text.encode("utf-8"))
        print(f"{out_path} ({len(text.encode('utf-8'))} bytes)")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(run_guarded())
