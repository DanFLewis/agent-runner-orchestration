"""Agent share config loader. Reads $AGENT_RUNNER_CONFIG (path to config.json), else config.example.json.

Python:  import config as _cfg ; _cfg.PLANS_DIR, _cfg.get("qt_prefix"), _cfg.script("quiet-build.sh")
Shell:   eval "$(python config.py --shell)"   (see config.sh)
Single:  python config.py --get plans_dir
"""
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.abspath(__file__)).replace("\\", "/")
_SUBDIRS = ("runners", "gateway", "lifecycle", "queue-tools", "build", "worktrees", "pr-flow")
for _d in ("gateway", "lifecycle", "queue-tools"):  # importable helper modules live here
    _p = os.path.join(ROOT, _d)
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _load():
    with open(os.path.join(ROOT, "config.example.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    path = os.environ.get("AGENT_RUNNER_CONFIG")
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8-sig") as f:
            cfg.update(json.load(f))
    return cfg


_RAW = _load()


def _norm(v):
    return v.replace("\\", "/") if isinstance(v, str) else v


def _resolve(v, depth=0):
    if isinstance(v, str):
        v = os.path.expanduser(v) if v.startswith("~") else v
        for _ in range(8):
            nv = re.sub(r"\$\{(\w+)\}", lambda m: str(_RAW.get(m.group(1), "")), v)
            if nv == v:
                break
            v = nv
        return _norm(os.path.expanduser(v) if v.startswith("~") else v)
    if isinstance(v, list):
        return [_resolve(x) for x in v]
    if isinstance(v, dict):
        return {k: _resolve(x) for k, x in v.items()}
    return v


# "home" may itself be "~": resolve it first, then everything else
_RAW["root"] = ROOT
_RAW["home"] = _norm(os.path.expanduser(_RAW.get("home", "~")))
CFG = {k: _resolve(v) for k, v in _RAW.items() if k not in ("_comment",)}


def get(key, default=None):
    return CFG.get(key, default)


def win(path):
    """Forward-slash path -> backslash path."""
    return str(path).replace("/", "\\")


def script(name):
    """Absolute path of a shipped script by file name, wherever it sits in the subfolders."""
    for d in _SUBDIRS:
        p = f"{ROOT}/{d}/{name}"
        if os.path.exists(p):
            return p
    return f"{ROOT}/{name}"


HOME = CFG["home"]
PROJECTS_DIR = CFG["projects_dir"]
PLANS_DIR = CFG["plans_dir"]
LOGS_DIR = CFG["logs_dir"]
BACKUPS_DIR = CFG["backups_dir"]
WORKTREE_ROOT = CFG["worktree_root"]
COCKATRICE_REPO = CFG["cockatrice_repo"]
WEBATRICE_REPO = CFG["webatrice_repo"]
WIKI_DIR = CFG["wiki_dir"]
FORGE_CARDSFOLDER = CFG["forge_cardsfolder"]
REPLACEMENTS_DIR = CFG["replacements_dir"]
QT_PREFIX = CFG["qt_prefix"]
CCACHE_EXE = CFG["ccache_exe"]
CCACHE_DIR = CFG.get("ccache_dir", "")
PYTHONW = CFG["pythonw_exe"]
OPENCODE_WORKER_CONFIG = CFG["opencode_worker_config"]
WORKER_PROMPT_RULES = CFG["worker_prompt_rules"]
BRAIN_DIR = CFG["brain_dir"]
CLAUDE_PROJECTS_DIR = CFG["claude_projects_dir"]
LOCAL_LLM_PS1 = CFG["local_llm_ps1"]
REPO_MAIN = CFG["repo_main"]
REPO_WEB = CFG["repo_web"]
MODELS = CFG.get("models", {})
AGENT_RUNNER_MODEL = MODELS.get("agent", "opencode-go/example-model")
BACKENDS = CFG.get("backends", [])


def backend(name):
    """Config entry of the backend called `name` ({} if absent)."""
    return next((b for b in BACKENDS if b.get("name") == name), {})


def quota_regex():
    """Union of every backend's quota/rate-limit patterns, as one regex source string."""
    pats = [p for b in BACKENDS for p in b.get("quota_patterns", [])]
    return "(?:" + "|".join(dict.fromkeys(pats)) + ")" if pats else r"(?!x)x"


def _shell_exports():
    out = ["export AGENT_RUNNER_ROOT='%s'" % ROOT]
    for k, v in CFG.items():
        if isinstance(v, str):
            out.append("export AGENT_RUNNER_%s='%s'" % (k.upper(), v.replace("'", "'\\''")))
    out.append("export AGENT_RUNNER_QT_PREFIX_WIN='%s'" % win(QT_PREFIX))
    out.append("export AGENT_RUNNER_CLANG_FORMAT_CANDIDATES='%s'" % "|".join(CFG.get("clang_format_candidates", [])))
    if CCACHE_DIR:
        out.append("export CCACHE_DIR='%s'" % CCACHE_DIR)
    return "\n".join(out)


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["--shell"]:
        print(_shell_exports())
    elif a[:1] == ["--get"] and len(a) > 1:
        print(CFG.get(a[1], ""))
    else:
        print(json.dumps(CFG, indent=2))
