#!/usr/bin/env python3
"""Detached GUI-subsystem (`pythonw.exe`) launcher for Agent orchestrators and daemons.

Redirects fd 1/2 and `sys.stdout`/`sys.stderr` to `<plans>/<log_rel>` cleanly before
running `<target_py>` with `__name__ == "__main__"`, so long-lived daemons run without
any Win32 console (`conhost.exe`) or `^C` interruption.

Usage:
  pythonw.exe launch.py <log_rel_or_abs> <script_path> [script args...]
"""

from __future__ import annotations

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import os
import runpy
import subprocess
import sys

PLANS_DIR = _cfg.PLANS_DIR


_LOG_FH = None


def main() -> None:
    global _LOG_FH
    args = sys.argv[1:]
    mode = "w"
    if args and args[0] == "--append":
        mode = "a"
        args = args[1:]
    if len(args) < 2:
        raise SystemExit("Usage: launch.py [--append] <log_path> <script_path> [args...]")
    raw_log = args[0]
    script = args[1]
    rest = args[2:]

    log_path = raw_log if os.path.isabs(raw_log) else os.path.join(PLANS_DIR, raw_log)
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    os.chdir(PLANS_DIR)

    _LOG_FH = open(log_path, mode, encoding="utf-8", buffering=1, errors="replace")
    os.dup2(_LOG_FH.fileno(), 1)
    os.dup2(_LOG_FH.fileno(), 2)
    sys.stdout = open(1, "w", encoding="utf-8", buffering=1, errors="replace", closefd=False)
    sys.stderr = sys.stdout
    os.environ.setdefault("PYTHONUTF8", "1")

    if os.name == "nt":
        if os.path.basename(sys.executable).lower() == "pythonw.exe":
            py_exe = os.path.join(os.path.dirname(sys.executable), "python.exe")
            if os.path.isfile(py_exe):
                sys.executable = py_exe
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            _orig_popen_init = subprocess.Popen.__init__
            _NO_WIN = subprocess.CREATE_NO_WINDOW
            _DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0)
            _NEW_CON = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)

            def _no_window_popen_init(self, *p_args, **p_kwargs):
                flags = int(p_kwargs.get("creationflags") or 0)
                if not (flags & (_DETACHED | _NEW_CON)):
                    p_kwargs["creationflags"] = flags | _NO_WIN
                return _orig_popen_init(self, *p_args, **p_kwargs)

            subprocess.Popen.__init__ = _no_window_popen_init

    script_abs = script if os.path.isabs(script) else _cfg.script(script)
    sys.argv = [script_abs, *rest]
    runpy.run_path(script_abs, run_name="__main__")


if __name__ == "__main__":
    main()
