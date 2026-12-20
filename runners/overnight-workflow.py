"""Antigravity `run_workflow` entrypoint shim for the desktop runner."""

import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import importlib.util
import json
import sys

PLANS_DIR = _cfg.PLANS_DIR
if PLANS_DIR not in sys.path:
    sys.path.insert(0, PLANS_DIR)

spec = importlib.util.spec_from_file_location("overnight_runner", _cfg.script("desktop-runner.py"))
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
sys.modules["overnight_runner"] = mod
spec.loader.exec_module(mod)

result = await mod.main(dict(args), ag_agent=agent, ag_log=log, ag_phase=phase)
print(json.dumps(result, indent=2))
