#!/usr/bin/env python3
"""Start a fresh Agent runner while the running one finishes the slices it already has.

Writes {"handoff": true} to the runner's control file. The old runner then stops launching,
draining PRs, reconciling and writing the status page; it finishes its in-flight slices and
exits. Once its log confirms the handoff, this starts a new runner (new code, new config), which
leaves the old runner's slices alone, launches fresh ones and drains every PR. Both share the
state file: each save folds in the other runner's changes.

The worker cap still counts the old runner's active worktrees, so new slices fill in as old
ones finish rather than doubling the load.

  python handoff.py [--prefix overnight] [--wait-min 15]

Only works when the running runner already has handoff support. An older runner logs
"Applied 0 request(s)" and carries on unchanged; this script then stops without launching.
Logs to logs/handoff.log.
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import argparse
import datetime
import json
import os
import subprocess
import time

import psutil

PLANS = _cfg.win(_cfg.PLANS_DIR)
LOG = os.path.join(PLANS, "logs", "handoff.log")
PYTHONW = _cfg.win(_cfg.PYTHONW)
TARGETS = {
    "overnight": {"script": "desktop-runner.py", "log": "logs/overnight-runner-console.log"},
}


def log(msg: str) -> None:
    line = f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def runner_pids(script: str) -> list[int]:
    pids = []
    for p in psutil.process_iter(["name", "cmdline"]):
        try:
            if (p.info["name"] or "").lower() == "pythonw.exe" and any(script in a for a in p.info["cmdline"] or []):
                pids.append(p.pid)
        except (psutil.Error, TypeError):
            pass
    return pids


def relaunch(target: dict) -> None:
    cmd = f'"{PYTHONW}" "{_cfg.script("launch.py")}" --append {target["log"]} {target["script"]}'
    subprocess.run(
        [
            "powershell", "-NoProfile", "-NonInteractive", "-Command",
            "Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ "
            f"CommandLine = '{cmd}'; CurrentDirectory = '{PLANS}' }} | Out-Null",
        ],
        check=True, timeout=120,
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", default="overnight", choices=sorted(TARGETS))
    ap.add_argument("--wait-min", type=float, default=15.0)
    args = ap.parse_args()
    target = TARGETS[args.prefix]
    console = os.path.join(PLANS, target["log"])
    ctl = os.path.join(PLANS, f"{args.prefix}-agent-control.json")

    old = runner_pids(target["script"])
    if not old:
        log(f"{args.prefix}: no runner is running; starting one")
        relaunch(target)
        return
    log(f"{args.prefix}: runner pid(s) {old}; requesting handoff")

    start_at = os.path.getsize(console) if os.path.isfile(console) else 0
    payload = {}
    if os.path.isfile(ctl):  # keep requests already waiting for the old runner
        with open(ctl, encoding="utf-8") as f:
            payload = json.load(f)
    payload["handoff"] = True
    with open(ctl + ".tmp", "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(ctl + ".tmp", ctl)  # the runner never sees a half-written file

    deadline = time.monotonic() + args.wait_min * 60
    while time.monotonic() < deadline:
        time.sleep(10)
        with open(console, "r", encoding="utf-8", errors="replace") as f:
            f.seek(start_at)
            tail = f.read()
        if "[control] Handoff requested" in tail:
            break
        if "[control] Applied" in tail and not os.path.isfile(ctl):
            log(f"{args.prefix}: the running runner predates handoff support and ignored it; nothing launched. "
                "Use idle-restart.py this once.")
            return
    else:
        log(f"{args.prefix}: no handoff confirmation in {args.wait_min} min; nothing launched")
        return

    log(f"{args.prefix}: old runner confirmed handoff; starting the new runner")
    relaunch(target)
    for _ in range(12):
        time.sleep(5)
        new = [p for p in runner_pids(target["script"]) if p not in old]
        if new:
            log(f"{args.prefix}: new runner pid(s) {new}; old pid(s) {old} exit once their slices finish")
            return
    log(f"{args.prefix}: new runner did not appear within 60s; check {target['log']}")


if __name__ == "__main__":
    main()
