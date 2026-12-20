#!/usr/bin/env python3
"""Zero-LLM per-slice context pack builder (<= 10 KB).

Also exports code_map_sections() (token -> file:line map plus example files, ~4 KB) for pack-flash.py.
"""

from __future__ import annotations

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import argparse
import datetime
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys

DEFAULT_REPO = _cfg.COCKATRICE_REPO
DEFAULT_REF = "commander/develop"
DEFAULT_PLAN = _cfg.PLANS_DIR + "/wave15-plan.md"
DEFAULT_BLOCKERS_MD = _cfg.PLANS_DIR + "/remaining-blockers-full.md"
DEFAULT_SEAM_MAP = _cfg.PLANS_DIR + "/seam-map.md"
DEFAULT_CARDSFOLDER = _cfg.FORGE_CARDSFOLDER
PLANS_DIR = _cfg.PLANS_DIR
LOCAL_LLM_PS1 = _cfg.LOCAL_LLM_PS1
SCRIPT_SUPPORT_PATH = "libcockatrice_rules/libcockatrice/rules/script_support.cpp"
MAX_BYTES = 10240

FILE_EXT_RE = re.compile(r"\.(?:cpp|h|hpp|cmake|proto|ts|tsx)$", re.I)
BRACE_RE = re.compile(r"^(.*)\{([^}]+)\}(.*)$")
CPP_LANDMARK_RE = re.compile(
    r"^\s*(?:"
    r"(?:namespace|struct|class|enum(?:\s+class)?)\s+[A-Za-z_]\w*"
    r"|case\s+[A-Za-z0-9_:]+:"
    r"|(?:static\s+|inline\s+|virtual\s+|constexpr\s+|explicit\s+)*"
    r"[A-Za-z_~][A-Za-z0-9_:<>\s\*&]*\s+[A-Za-z_~][A-Za-z0-9_:]*\s*\([^;]*$"
    r")"
)
CONTROL_FLOW_RE = re.compile(r"^\s*(?:if|for|while|switch|catch|return|else)\b")


def norm_win_path(p: str) -> str:
    p = p.strip().replace("\\", "/")
    if re.match(r"^/[a-zA-Z]/", p):
        p = f"{p[1].upper()}:{p[2:]}"
    return p


def run_cmd(cmd: list[str], stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        input=stdin_text,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def find_plan_row(plan_path: str, row_query: str) -> str:
    if not row_query or not os.path.isfile(plan_path):
        return ""
    q_raw = row_query.strip()
    q = q_raw.lower()
    is_num = q_raw.isdigit()
    num_pat = re.compile(rf"^\|\s*\*\*{re.escape(q_raw)}\.\s+") if is_num else None
    fallback = ""
    with open(plan_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if num_pat:
                if num_pat.search(s):
                    return s
                continue
            if q in s.lower():
                if s.startswith("|"):
                    return s
                if not fallback:
                    fallback = s
    return fallback


def expand_brace_token(tok: str) -> list[str]:
    m = BRACE_RE.match(tok)
    if not m:
        return [tok]
    prefix, inner, suffix = m.groups()
    return [f"{prefix}{part.strip()}{suffix}" for part in inner.split(",") if part.strip()]


def dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def extract_tokens_from_text(text: str) -> tuple[list[str], list[str], list[str]]:
    files: list[str] = []
    blockers: list[str] = []
    card_names: list[str] = []

    for m in re.finditer(r"`([^`]+)`", text):
        raw = m.group(1).strip()
        for tok in expand_brace_token(raw):
            if FILE_EXT_RE.search(tok) or tok.endswith(".*") or tok.endswith("*"):
                files.append(tok)
            elif (":" in tok or "." in tok or "::" in tok) and " " not in tok:
                if not tok.startswith("#") and not tok.startswith("@"):
                    blockers.append(tok)

    for m in re.finditer(r"\*([A-Z][^*]{2,50})\*", text):
        cand = m.group(1).strip()
        if cand.lower() not in {"combined", "separate", "yes", "no"} and ":" not in cand:
            card_names.append(cand)

    return dedupe(files), dedupe(blockers), dedupe(card_names)


def list_repo_files(repo: str, ref: str, wt: str | None) -> list[str]:
    if wt and os.path.isdir(wt):
        res = run_cmd(["git", "-C", wt, "ls-files"])
        if res.returncode == 0 and res.stdout.strip():
            return sorted(res.stdout.splitlines())
    res = run_cmd(["git", "-C", repo, "ls-tree", "-r", "--name-only", ref])
    if res.returncode != 0:
        raise RuntimeError(f"git ls-tree failed: {res.stderr.strip()}")
    return sorted(res.stdout.splitlines())


def resolve_files(candidates: list[str], repo_files: list[str]) -> tuple[list[str], list[str]]:
    resolved: list[str] = []
    missing: list[str] = []
    by_base: dict[str, list[str]] = {}
    for rf in repo_files:
        by_base.setdefault(os.path.basename(rf), []).append(rf)

    for cand in candidates:
        c = cand.strip().lstrip("./")
        if not c:
            continue
        if "*" in c:
            matches = [
                rf
                for rf in repo_files
                if FILE_EXT_RE.search(rf)
                and (
                    fnmatch.fnmatch(rf, c)
                    or fnmatch.fnmatch(rf, f"*/{c}")
                    or fnmatch.fnmatch(os.path.basename(rf), c)
                )
            ]
            if matches:
                resolved.extend(matches[:4])
            else:
                missing.append(c)
            continue
        if c in repo_files:
            resolved.append(c)
            continue
        suffix = [rf for rf in repo_files if rf.endswith("/" + c)]
        if suffix:
            resolved.extend(suffix)
            continue
        base_hits = by_base.get(os.path.basename(c), [])
        if base_hits:
            resolved.extend(base_hits)
            continue
        missing.append(c)

    return dedupe(resolved), dedupe(missing)


def read_repo_file(repo: str, ref: str, wt: str | None, rel_path: str) -> str | None:
    if wt:
        disk_path = os.path.join(wt, rel_path)
        if os.path.isfile(disk_path):
            with open(disk_path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
    res = run_cmd(["git", "-C", repo, "show", f"{ref}:{rel_path}"])
    if res.returncode == 0:
        return res.stdout
    return None


def extract_landmarks(text: str, limit: int = 25, include_cases: bool = True) -> list[str]:
    lines = text.splitlines()
    hits: list[str] = []
    for idx, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*"):
            continue
        if CONTROL_FLOW_RE.match(stripped):
            continue
        if not include_cases and stripped.startswith("case "):
            continue
        if CPP_LANDMARK_RE.match(line):
            sig = re.sub(r"\s+", " ", stripped).rstrip("{").strip()
            if len(sig) > 96:
                sig = sig[:93] + "..."
            hits.append(f"L{idx}: {sig}")
            if len(hits) >= limit:
                break
    return hits


def stream_blocker_lines(blockers_md: str, tokens: list[str], max_lines: int = 25) -> list[str]:
    if not tokens or not os.path.isfile(blockers_md):
        return []
    low_tokens = [t.lower() for t in tokens if len(t) >= 3]
    if not low_tokens:
        return []
    matches: list[str] = []
    with open(blockers_md, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("|--"):
                continue
            sl = s.lower()
            if any(t in sl for t in low_tokens):
                matches.append(s)
                if len(matches) >= max_lines:
                    break
    return matches


def sanitize_card_stem(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def read_card_snippet(path: str, max_lines: int = 15) -> tuple[str, list[str]]:
    lines: list[str] = []
    card_name = os.path.basename(path)
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for raw in f:
            s = raw.rstrip("\r\n")
            if not s:
                continue
            if s.startswith("Name:"):
                card_name = s[5:].strip()
            lines.append(s)
            if len(lines) >= max_lines:
                break
    return card_name, lines


def find_forge_cards(
    cardsfolder: str,
    card_names: list[str],
    blockers: list[str],
    max_cards: int = 4,
    max_lines: int = 15,
) -> list[tuple[str, str, list[str]]]:
    if not os.path.isdir(cardsfolder):
        return []
    found: list[tuple[str, str, list[str]]] = []
    seen_paths: set[str] = set()

    for name in card_names:
        if len(found) >= max_cards:
            break
        stem = sanitize_card_stem(name)
        if not stem:
            continue
        sub = stem[0] if stem[0].isalpha() else ""
        search_dir = os.path.join(cardsfolder, sub) if sub else cardsfolder
        if not os.path.isdir(search_dir):
            search_dir = cardsfolder
        exact = os.path.join(search_dir, f"{stem}.txt")
        pick: str | None = exact if os.path.isfile(exact) else None
        if not pick:
            words = [w for w in stem.split("_") if len(w) >= 4]
            if words:
                for fn in sorted(os.listdir(search_dir)):
                    if fn.startswith(words[0]) and fn.endswith(".txt"):
                        cand_path = os.path.join(search_dir, fn)
                        if len(words) == 1 or any(w in fn for w in words[1:]):
                            pick = cand_path
                            break
        if pick and pick not in seen_paths:
            seen_paths.add(pick)
            cname, snippet = read_card_snippet(pick, max_lines)
            rel = os.path.relpath(pick, cardsfolder).replace("\\", "/")
            found.append((cname, rel, snippet))

    if len(found) < max_cards and blockers:
        terms: list[str] = []
        for b in blockers:
            for part in re.split(r"[:.]", b):
                if len(part) >= 4 and part.lower() not in {"param", "expr", "token", "static", "trigger", "zone", "defined"}:
                    terms.append(part)
        terms = dedupe(terms)[:4]
        if terms:
            expr_param = next((b.split(".")[-1] for b in blockers if b.startswith("expr:") and "." in b), "")
            for root, _, files in os.walk(cardsfolder):
                if len(found) >= max_cards:
                    break
                for fn in sorted(files):
                    if not fn.endswith(".txt"):
                        continue
                    full = os.path.join(root, fn)
                    if full in seen_paths:
                        continue
                    try:
                        with open(full, "r", encoding="utf-8", errors="replace") as f:
                            txt = f.read(4096)
                    except OSError:
                        continue
                    if expr_param and f"{expr_param}$" in txt:
                        if not re.search(rf"{re.escape(expr_param)}\$\s*(?:[A-Za-z_]*X|Count\$|SVar)", txt):
                            continue
                    if all(t in txt for t in terms[:2]):
                        seen_paths.add(full)
                        cname, snippet = read_card_snippet(full, max_lines)
                        rel = os.path.relpath(full, cardsfolder).replace("\\", "/")
                        found.append((cname, rel, snippet))
                        if len(found) >= max_cards:
                            break
    return found


def matching_seam_lines(seam_map_path: str, resolved_files: list[str]) -> list[str]:
    if not os.path.isfile(seam_map_path):
        return []
    stems = dedupe(
        [os.path.splitext(os.path.basename(f))[0] for f in resolved_files] + ["script_support"]
    )
    out: list[str] = []
    with open(seam_map_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            s = line.strip()
            if not s.startswith("- "):
                continue
            if any(st in s for st in stems):
                out.append(s)
    return out[:12]

MAP_PREFIXES = [
    ("libcockatrice_network/libcockatrice/network/server/remote/game/", "G/"),
    ("libcockatrice_rules/libcockatrice/rules/", "R/"),
]
MAP_STOP = {
    "param", "expr", "token", "static", "trigger", "zone", "defined", "valid", "Defined", "Valid", "Count",
    "Trigger", "Mode", "Cost", "Amount", "Number", "Player", "Card", "Self", "Remembered", "Imprinted",
    "Ability", "Effect", "Static", "Spell", "Origin", "Execute", "Cause",
}
DEF_LINE_RE = re.compile(r"\b(?:case|void|bool|static|struct|enum|class|TEST_F|TEST)\b|::|QStringLiteral\(\"")
CODE_MAP_BYTES = 2300
EXAMPLES_BYTES = 1700


def short_path(p: str) -> str:
    for full, short in MAP_PREFIXES:
        if p.startswith(full):
            return short + p[len(full):]
    return p


def derive_search_tokens(spec_text: str, blockers: list[str], grep_tokens: list[str], limit: int = 10) -> list[str]:
    toks: list[str] = list(grep_tokens)
    for m in re.finditer(r"\b(?:Mode|DB|SP|AB|ST)\$\s*(\w+)", spec_text):
        toks.append(m.group(1))
    for m in re.finditer(r"`([A-Z]\w{4,})\$?`", spec_text):
        toks.append(m.group(1))
    for m in re.finditer(r"\b([A-Z][A-Za-z]{4,})\$", spec_text):
        toks.append(m.group(1))
    for b in blockers:
        for part in re.split(r"[:.]", b):
            toks.append(part)
    out = [t for t in dedupe([t.strip() for t in toks]) if len(t) >= 5 and t not in MAP_STOP and re.fullmatch(r"\w+", t)]
    return out[:limit]


def grep_code(repo: str, ref: str, wt: str | None, tokens: list[str], max_lines: int = 600) -> list[tuple[str, int, str]]:
    if not tokens:
        return []
    args = ["-n", "-I", "-F", "--no-color"]
    for t in tokens:
        args += ["-e", t]
    paths = ["--", "libcockatrice_*", "tests"]
    if wt and os.path.isdir(wt):
        res = run_cmd(["git", "-C", wt, "grep", *args, *paths])
        prefix = ""
    else:
        res = run_cmd(["git", "-C", repo, "grep", *args, ref, *paths])
        prefix = ref + ":"
    hits: list[tuple[str, int, str]] = []
    for line in res.stdout.splitlines()[:max_lines]:
        if prefix and line.startswith(prefix):
            line = line[len(prefix):]
        m = re.match(r"^(.+?):(\d+):(.*)$", line)
        if m and not m.group(1).endswith((".proto", ".pb.h", ".pb.cc", ".md", ".txt")):
            hits.append((m.group(1), int(m.group(2)), m.group(3).strip()))
    return hits


def code_map_sections(
    repo: str,
    ref: str,
    wt: str | None,
    resolved_files: list[str],
    tokens: list[str],
    map_cap: int = CODE_MAP_BYTES,
    ex_cap: int = EXAMPLES_BYTES,
) -> str:
    """Compact code map (token -> file:line) plus 1-3 example files; <= ~4 KB. Zero LLM."""
    hits = grep_code(repo, ref, wt, tokens)
    if not hits:
        return ""
    by_tok: dict[str, list[tuple[int, str, int, str]]] = {}
    per_file: dict[str, dict] = {}
    rset = set(resolved_files)
    for path, ln, txt in hits:
        is_test = path.startswith("tests/")
        is_comment = txt.startswith(("//", "*", "/*", "///"))
        for t in tokens:
            if t not in txt:
                continue
            score = (3 if DEF_LINE_RE.search(txt) else 0) + (2 if path in rset else 0)
            score -= (3 if is_comment else 0) + (2 if is_test else 0)
            by_tok.setdefault(t, []).append((score, path, ln, txt))
            pf = per_file.setdefault(path, {"toks": set(), "lines": []})
            pf["toks"].add(t)
            pf["lines"].append((ln, txt, t))

    map_lines = ["## Code Map (token -> file:line; G/ = " + MAP_PREFIXES[0][0] + ", R/ = " + MAP_PREFIXES[1][0] + ")"]
    used = len(map_lines[0]) + 1
    for t in tokens:
        cands = sorted(by_tok.get(t, []), key=lambda c: (-c[0], c[2]))
        picked: list[tuple[int, str, int, str]] = []
        seen_files: set[str] = set()
        for c in cands:
            if c[1] in seen_files or c[1].startswith("tests/") and picked:
                continue
            seen_files.add(c[1])
            picked.append(c)
            if len(picked) >= 3:
                break
        for _, path, ln, txt in picked:
            txt = re.sub(r"\s+", " ", txt)
            if len(txt) > 70:
                txt = txt[:67] + "..."
            row = f"- `{t}` {short_path(path)}:{ln} `{txt}`"
            if used + len(row) + 1 > map_cap:
                break
            map_lines.append(row)
            used += len(row) + 1
    if len(map_lines) == 1:
        map_lines = []

    # Example files: the most token-diverse files outside the target set, tests first.
    ranked = sorted(
        (p for p in per_file if p not in rset and p != SCRIPT_SUPPORT_PATH),
        key=lambda p: (not p.startswith("tests/"), -len(per_file[p]["toks"]), -len(per_file[p]["lines"]), p),
    )
    ex_lines: list[str] = []
    used = 0
    n = 0
    for p in ranked:
        if n >= 3:
            break
        pf = per_file[p]
        body = []
        seen_t: set[str] = set()
        for ln, txt, t in sorted(pf["lines"], key=lambda x: (not DEF_LINE_RE.search(x[1]), x[0])):
            if t in seen_t and len(body) >= 2:
                continue
            if any(b[0] == ln for b in body):
                continue
            seen_t.add(t)
            body.append((ln, txt))
            if len(body) >= 4:
                break
        block = [f"- `{short_path(p)}` ({', '.join(sorted(pf['toks']))})"]
        for ln, txt in sorted(body):
            txt = re.sub(r"\s+", " ", txt)
            block.append(f"  - L{ln}: {txt[:100]}")
        size = sum(len(x) + 1 for x in block)
        if used + size > ex_cap:
            break
        ex_lines.extend(block)
        used += size
        n += 1
    out: list[str] = []
    if map_lines:
        out.extend(map_lines)
    if ex_lines:
        out.extend(["", "## Examples Already Implementing Similar Mechanics (copy the pattern)"])
        out.extend(ex_lines)
    return "\n".join(out)



def find_bash() -> str:
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    for cand in ("C:/Program Files/Git/bin/bash.exe", "C:/Program Files/Git/usr/bin/bash.exe"):
        if os.path.isfile(cand):
            return cand
    return found or "bash"


def prepare_worktree(slug: str, owned_candidates: list[str], resolved_files: list[str]) -> str:
    bash_bin = find_bash()
    check_args = resolved_files if resolved_files else owned_candidates
    if check_args:
        res = run_cmd([bash_bin, f"{PLANS_DIR}/owned.sh", "--blocking", *check_args])
        out_txt = (res.stdout or "").strip()
        if res.returncode != 0 or out_txt:
            print("BLOCKED_OWNERSHIP")
            if out_txt:
                print(out_txt)
            if res.stderr.strip():
                print(res.stderr.strip(), file=sys.stderr)
            sys.exit(3)

    rec = run_cmd([bash_bin, f"{_cfg.script('recycle-worktree.sh')}", slug])
    if rec.returncode != 0:
        raise RuntimeError(f"recycle-worktree.sh failed ({rec.returncode}): {rec.stderr.strip()}")
    lines = [ln.strip() for ln in rec.stdout.splitlines() if ln.strip()]
    if not lines:
        raise RuntimeError("recycle-worktree.sh returned no worktree path")
    wt = norm_win_path(lines[-1])

    claims_dir = os.path.join(PLANS_DIR, "claims")
    os.makedirs(claims_dir, exist_ok=True)
    claim_path = os.path.join(claims_dir, f"{slug}.json")
    claim = {
        "slug": slug,
        "worktree": wt,
        "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
        "files": resolved_files,
    }
    with open(claim_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(claim, f, indent=2)
        f.write("\n")
    return wt


def run_local_llm_hints(draft_text: str) -> str:
    if not os.path.isfile(LOCAL_LLM_PS1):
        return ""
    res = run_cmd(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            LOCAL_LLM_PS1,
            "summarize",
            "-Focus",
            "4 terse C++ implementation hint bullets for this Cockatrice rules slice",
        ],
        stdin_text=draft_text,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return ""
    bullets = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()][:4]
    return "\n".join(bullets)


def render_pack(
    slug: str,
    wt: str | None,
    ref: str,
    row_text: str,
    inline_spec: str,
    resolved_files: list[str],
    missing_files: list[str],
    blockers: list[str],
    blocker_lines: list[str],
    seam_lines: list[str],
    file_landmarks: list[tuple[str, int, list[str]]],
    cards: list[tuple[str, str, list[str]]],
    llm_hints: str,
    landmark_cap: int,
    card_count_cap: int,
    card_lines_cap: int,
    code_map: str = "",
) -> str:
    wt_disp = f"`{wt}`" if wt else f"(none — reading `{ref}`)"
    wt_arg = wt if wt else "<WT>"
    parts: list[str] = [
        f"# Slice Pack: `{slug}`",
        f"- **Worktree:** {wt_disp}",
        f"- **Build:** `bash {_cfg.script('quiet-build.sh')} {wt_arg} <targets>`",
        f"- **Test:** `bash {_cfg.script('quiet-test.sh')} {wt_arg} <test_targets>`",
        f"- **Finish:** `bash {_cfg.script('finish-slice.sh')} {wt_arg} <pr_num>`",
        "",
        "## Spec",
    ]
    if row_text:
        parts.append(row_text)
    if inline_spec:
        parts.append(f"- **Inline spec:** {inline_spec}")
    if resolved_files:
        parts.append("- **Target files:** " + ", ".join(f"`{p}`" for p in resolved_files))
    if missing_files:
        parts.append("- **Unresolved patterns:** " + ", ".join(f"`{m}`" for m in missing_files))
    if blockers:
        parts.append("- **Blocker keys:** " + ", ".join(f"`{b}`" for b in blockers))

    if blocker_lines:
        parts.extend(["", "## Matching Blockers (`remaining-blockers-full.md`)"])
        parts.extend(blocker_lines)

    if seam_lines:
        parts.extend(["", "## Seam Map Anchors"])
        parts.extend(seam_lines)

    if code_map:
        parts.extend(["", code_map])

    if file_landmarks:
        parts.extend(["", "## Target File Landmarks"])
        for path, size_bytes, lms in file_landmarks:
            parts.append(f"### `{path}` ({size_bytes / 1024:.1f} KB)")
            shown = lms[:landmark_cap]
            if shown:
                parts.extend(f"- {lm}" for lm in shown)
            else:
                parts.append("- (no top-level landmarks matched)")

    if cards and card_count_cap > 0:
        parts.extend(["", "## Forge Card Samples"])
        for cname, rel, snippet in cards[:card_count_cap]:
            parts.append(f"### {cname} (`{rel}`)")
            parts.append("```")
            parts.extend(snippet[:card_lines_cap])
            parts.append("```")

    if llm_hints:
        parts.extend(["", "## Local LLM Hints", llm_hints])

    parts.append("")
    return "\n".join(parts)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build <= 10 KB per-slice context pack.")
    parser.add_argument("--slug", required=True)
    parser.add_argument("--plan", default=DEFAULT_PLAN)
    parser.add_argument("--row", default="")
    parser.add_argument("--spec", default="")
    parser.add_argument("--blockers", default="")
    parser.add_argument("--files", default="")
    parser.add_argument("--prepare-worktree", action="store_true")
    parser.add_argument("--worktree", default="")
    parser.add_argument("--local-llm", action="store_true")
    parser.add_argument("--out", default="")
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--ref", default=DEFAULT_REF)
    parser.add_argument("--grep", default="", help="Comma-separated code tokens for the code map")
    parser.add_argument("--no-code-map", action="store_true", help="Skip the code map and examples sections")
    parser.add_argument("--dry-run", action="store_true", help="Print the pack to stdout; no worktree, claim or file writes")
    args = parser.parse_args()
    if args.dry_run:
        args.prepare_worktree = False
        args.out = ""
        args.local_llm = False

    wt = norm_win_path(args.worktree) if args.worktree else None
    row_text = find_plan_row(args.plan, args.row)
    combined_spec = "\n".join(x for x in (row_text, args.spec) if x)

    ext_files, ext_blockers, ext_cards = extract_tokens_from_text(combined_spec)
    cli_files = [x.strip() for x in args.files.split(",") if x.strip()]
    cli_blockers = [x.strip() for x in args.blockers.split(",") if x.strip()]
    candidate_files = dedupe(ext_files + cli_files)
    blockers = dedupe(ext_blockers + cli_blockers)

    repo_files = list_repo_files(args.repo, args.ref, wt)
    resolved_files, missing_files = resolve_files(candidate_files, repo_files)

    if args.prepare_worktree:
        wt = prepare_worktree(args.slug, candidate_files, resolved_files)

    blocker_lines = stream_blocker_lines(DEFAULT_BLOCKERS_MD, blockers, max_lines=25)
    _, extra_blockers, extra_cards = extract_tokens_from_text("\n".join(blocker_lines))
    all_cards = dedupe(ext_cards + extra_cards)
    cards = find_forge_cards(DEFAULT_CARDSFOLDER, all_cards, dedupe(blockers + extra_blockers), max_cards=4, max_lines=15)

    seam_lines = matching_seam_lines(DEFAULT_SEAM_MAP, resolved_files)

    landmark_targets = dedupe(resolved_files + ([SCRIPT_SUPPORT_PATH] if SCRIPT_SUPPORT_PATH in repo_files else []))
    file_landmarks: list[tuple[str, int, list[str]]] = []
    for rel in landmark_targets:
        content = read_repo_file(args.repo, args.ref, wt, rel)
        if content is None:
            continue
        file_landmarks.append(
            (rel, len(content.encode("utf-8")), extract_landmarks(content, limit=25, include_cases=(rel != SCRIPT_SUPPORT_PATH)))
        )

    code_map = ""
    if not args.no_code_map:
        grep_tokens = [x.strip() for x in args.grep.split(",") if x.strip()]
        code_map = code_map_sections(
            args.repo, args.ref, wt, resolved_files,
            derive_search_tokens(combined_spec, blockers, grep_tokens),
        )

    llm_hints = ""
    if args.local_llm:
        draft = render_pack(
            args.slug, wt, args.ref, row_text, args.spec, resolved_files, missing_files,
            blockers, blocker_lines, seam_lines, file_landmarks, cards, "", 15, 2, 10, code_map,
        )
        llm_hints = run_local_llm_hints(draft)

    pack = ""
    for lm_cap, c_cnt, c_lns in [
        (25, 4, 15),
        (16, 3, 12),
        (10, 2, 10),
        (6, 1, 8),
        (4, 0, 0),
    ]:
        pack = render_pack(
            args.slug, wt, args.ref, row_text, args.spec, resolved_files, missing_files,
            blockers, blocker_lines, seam_lines, file_landmarks, cards, llm_hints,
            lm_cap, c_cnt, c_lns, code_map,
        )
        if len(pack.encode("utf-8")) <= MAX_BYTES:
            break
    else:
        raw = pack.encode("utf-8")[: MAX_BYTES - 48]
        pack = raw.decode("utf-8", "ignore") + "\n\n[truncated to 10 KB cap]\n"

    out_path = norm_win_path(args.out) if args.out else ""
    if not out_path and wt and not args.dry_run:
        build_dir = os.path.join(wt, "build")
        out_path = os.path.join(build_dir if os.path.isdir(build_dir) else wt, ".slice-pack.md").replace("\\", "/")

    if out_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        data = pack.encode("utf-8")
        with open(out_path, "wb") as f:
            f.write(data)
        print(f"{out_path} ({len(data)} bytes)")
    else:
        sys.stdout.buffer.write(pack.encode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
