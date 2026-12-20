#!/usr/bin/env python3
"""Stop the Agent runners at the next per-worker breakpoint and restart them cleanly.

Set the stop switches first (the runner stops launching new slices but keeps
draining PRs). This script watches every mutating agent under the runners (slice/web
worker, PR fixer, refiller) and kills each one on its own breakpoint: a stretch of
checks with no tool process (bash, git, build, test) under it. When none are left it
writes the unquarantine control files, stops the runners, relaunches them and removes
the stop switches. Reviews are left alone until the final stop; they re-run after the
restart.

  python idle-restart.py [--force-after-hours 3] [--worker-break-checks 2]

Logs to logs/idle-restart.log.
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import argparse
import datetime
import json
import os
import re
import subprocess
import time

PLANS = _cfg.win(_cfg.PLANS_DIR)
LOG = os.path.join(PLANS, "logs", "idle-restart.log")
PYTHONW = _cfg.win(_cfg.PYTHONW)
TARGETS = [
    {"prefix": "overnight", "script": "desktop-runner.py", "log": "logs/overnight-runner-console.log"},
    {"prefix": "webatrice", "script": "web-runner.py", "log": "logs/webatrice-runner-console.log"},
]

# Agents that change code or state. Reviews are read-only and re-run after the restart.
MUTATING_TITLES = ("Slice ", "Web ", "Fix ", "Refill ", "Unstick ")
# Children that mean an agent is inside a tool call rather than at a breakpoint.
TOOL_NAMES = {
    "bash.exe", "sh.exe", "cmd.exe", "powershell.exe", "pwsh.exe", "git.exe", "cmake.exe",
    "ninja.exe", "make.exe", "msbuild.exe", "cl.exe", "clang.exe", "cc1plus.exe",
    "node.exe", "python.exe",
}
TITLE_RE = re.compile(r'--title\s+"([^"]+)"')


def log(msg: str) -> None:
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")


def ps(cmd: str) -> str:
    r = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", cmd],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180,
    )
    return r.stdout or ""


def runner_pids(script: str) -> list[int]:
    out = ps(
        "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe'\" | "
        f"Where-Object {{ $_.CommandLine -like '*{script}*' }} | "
        "Select-Object -ExpandProperty ProcessId"
    )
    return [int(x) for x in out.split() if x.strip().isdigit()]


def all_processes() -> list[dict]:
    out = ps(
        "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,CommandLine | "
        "ConvertTo-Json -Compress"
    )
    data = json.loads(out) if out.strip() else []
    return [data] if isinstance(data, dict) else data


def descendants(pids: list[int], procs: list[dict]) -> list[dict]:
    children: dict[int, list[dict]] = {}
    for p in procs:
        children.setdefault(int(p.get("ParentProcessId") or 0), []).append(p)
    out, stack = [], list(pids)
    while stack:
        for c in children.get(stack.pop(), []):
            out.append(c)
            stack.append(int(c["ProcessId"]))
    return out


def title_of(proc: dict) -> str:
    m = TITLE_RE.search(str(proc.get("CommandLine") or ""))
    return m[1] if m else ""


def is_mutating(proc: dict) -> bool:
    return (
        str(proc.get("Name") or "").lower() == "opencode.exe"
        and title_of(proc).startswith(MUTATING_TITLES)
    )


def is_tool(proc: dict) -> bool:
    return str(proc.get("Name") or "").lower() in TOOL_NAMES


def tool_descendants(pid: int, procs: list[dict]) -> list[dict]:
    return [p for p in descendants([pid], procs) if is_tool(p)]


def kill_tree(pid: int) -> None:
    ps(f"taskkill /PID {pid} /T /F | Out-Null")


def write_control(prefix: str) -> None:
    """Unquarantine every slice, and the PRs whose quarantine was a transient timeout."""
    path = os.path.join(PLANS, f"{prefix}-agent-state.json")
    try:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError) as exc:
        log(f"{prefix}: could not read state for control file: {exc}")
        return
    prs = []
    for num, rec in st.get("prs", {}).items():
        reason = ((rec.get("reason") or "") + " " + (rec.get("note") or "")).lower()
        if rec.get("status") == "quarantined" and ("timeout" in reason or "timed out" in reason):
            prs.append(num)
    payload = {"unquarantine_all_slices": True}
    if prs:
        payload["unquarantine_prs"] = prs
    ctl = os.path.join(PLANS, f"{prefix}-agent-control.json")
    with open(ctl, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    log(f"{prefix}: wrote {os.path.basename(ctl)} ({payload})")


def relaunch(target: dict) -> None:
    cmd = (
        f'"{PYTHONW}" "{_cfg.script("launch.py")}" --append '
        f'{target["log"]} {target["script"]}'
    )
    ps(
        "Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ "
        f"CommandLine = '{cmd}'; CurrentDirectory = '{PLANS}' }} | Out-Null"
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force-after-hours", type=float, default=3.0)
    ap.add_argument("--worker-break-checks", type=int, default=2)
    args = ap.parse_args()

    log("watcher started; stopping each worker at its next breakpoint")
    deadline = time.time() + args.force_after_hours * 3600
    idle: dict[int, int] = {}
    clear = 0
    while True:
        pids = [pid for t in TARGETS for pid in runner_pids(t["script"])]
        if not pids:
            log("no runner processes found; applying control files for the next start")
            for t in TARGETS:
                write_control(t["prefix"])
            log("done (no restart needed)")
            return
        procs = all_processes()
        desc = descendants(pids, procs)
        mutating = [p for p in desc if is_mutating(p)]
        forced = time.time() >= deadline

        if mutating and forced:
            log(f"force-after {args.force_after_hours}h reached; killing {len(mutating)} agent(s)")
            for p in mutating:
                kill_tree(int(p["ProcessId"]))
            time.sleep(5)
            continue

        if mutating:
            clear = 0
            for p in mutating:
                pid = int(p["ProcessId"])
                if tool_descendants(pid, procs):
                    idle[pid] = 0
                else:
                    idle[pid] = idle.get(pid, 0) + 1
                    if idle[pid] >= args.worker_break_checks:
                        log(f"breakpoint: killing {title_of(p)} (PID {pid})")
                        kill_tree(pid)
                        idle.pop(pid, None)
            time.sleep(30)
            continue

        heavy = [p for p in desc if is_tool(p)]
        if heavy:
            clear = 0
            names = sorted({str(p.get("Name")) for p in heavy})
            log(f"waiting on tool processes: {', '.join(names)}")
            time.sleep(10)
            continue

        clear += 1
        if clear < 2:  # confirm the gap once more before pulling the runners down
            time.sleep(15)
            continue
        break

    for t in TARGETS:
        write_control(t["prefix"])
    for t in TARGETS:
        for pid in runner_pids(t["script"]):
            log(f"{t['prefix']}: stopping runner PID {pid}")
            kill_tree(pid)
    time.sleep(3)
    for t in TARGETS:
        relaunch(t)
        log(f"{t['prefix']}: relaunched {t['script']}")
    time.sleep(5)
    for t in TARGETS:
        stop = os.path.join(PLANS, f"{t['prefix']}-agent-stop")
        if os.path.isfile(stop):
            os.remove(stop)
            log(f"{t['prefix']}: removed stop switch")
    log("done")


if __name__ == "__main__":
    main()
