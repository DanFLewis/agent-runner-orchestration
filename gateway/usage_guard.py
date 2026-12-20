"""Pace the overnight runner by the Claude 5-hour limit.

Every 2 minutes a tiny Haiku call reports the usage. From NO_NEW_AT: no new slices. From STOP_AT: also every open PR
is claimed, so no review or fix starts. Work already running finishes. Below NO_NEW_AT (the window reset): normal.
Run: python usage_guard.py        One reading only: python usage_guard.py --once
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import json
import os
import subprocess
import sys
import time

import pr_claims

NO_NEW_AT, STOP_AT = 90, 99
# No cutoff for now; new slices stop at 90% of the 5-hour limit.
CUTOFF = float("inf")
RUNNER_CMD = ("cmd /c cd /d " + _cfg.win(_cfg.PLANS_DIR) + " && python -u " + _cfg.win(_cfg.script("desktop-runner.py")) + " --backend claude"
              r" --shared-state >> logs\overnight-runner-console.log 2>&1")
WORKERS = {"normal": 6, "no-new-slices": 0, "stop": 0}
QUEUE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "overnight-queue.json")
OWNER = "usage-guard"


def log(msg):
    print(time.strftime("[%m-%d %H:%M:%S] ") + msg, flush=True)


def read_usage():
    cmd = ["claude", "-p", "ok", "--model", "haiku", "--tools", "", "--strict-mcp-config", "--setting-sources", "",
           "--system-prompt", "Reply ok", "--no-session-persistence", "--max-turns", "1",
           "--output-format", "stream-json", "--verbose"]
    out = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8",
                         timeout=90, cwd=os.environ["TEMP"]).stdout
    for line in out.splitlines():
        if '"rate_limit_event"' in line:
            info = json.loads(line)["rate_limit_info"]
            five = (info.get("unifiedWindows") or {}).get("five_hour") or {}
            if "utilization" in five:
                return five["utilization"] * 100
            if info.get("status") == "rejected" and info.get("rateLimitType") == "five_hour":
                return 100.0
    raise RuntimeError("no 5-hour figure in the reply")


def runner_alive():
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Select-Object -ExpandProperty CommandLine"],
                         capture_output=True, text=True, timeout=60).stdout
    return "overnight-runner.py" in out


def keep_runner_alive():
    stop_file = os.path.join(os.path.dirname(QUEUE), "overnight-stop")
    if time.time() < CUTOFF and not os.path.exists(stop_file) and not runner_alive():
        subprocess.Popen(RUNNER_CMD, creationflags=subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS)
        log("runner was not running: restarted it")


def mode_for(pct):
    if time.time() >= CUTOFF:
        return "no-new-slices"
    return "stop" if pct >= STOP_AT else "no-new-slices" if pct >= NO_NEW_AT else "normal"


def set_workers(n):
    with open(QUEUE, encoding="utf-8") as f:
        q = json.load(f)
    if q["config"].get("max_concurrent_workers") == n:
        return
    q["config"]["max_concurrent_workers"] = n
    with open(QUEUE + ".guard.tmp", "w", encoding="utf-8", newline="\n") as f:
        json.dump(q, f, indent=2, ensure_ascii=False)
    os.replace(QUEUE + ".guard.tmp", QUEUE)


def hold_open_prs(held):
    out = subprocess.run(["gh", "pr", "list", "-R", pr_claims.REPO, "--limit", "60", "--json", "number", "--jq",
                          ".[].number"], capture_output=True, text=True, timeout=30)
    for num in held:
        os.utime(pr_claims._path(num))  # keep our claims from going stale on a long stop
    for num in out.stdout.split():
        if num not in held and pr_claims.claim(num, OWNER, os.getpid()) is None:
            held.add(num)
            log(f"holding PR #{num}")


def main():
    mode, held, fails, next_read = "", set(), 0, 0.0
    while True:
        try:
            if time.time() >= next_read:
                next_read = time.time() + 120
                new = mode
                try:
                    pct = read_usage()
                    fails, new = 0, mode_for(pct)
                    why = f"5-hour usage {pct:.0f}%"
                except Exception as exc:
                    fails += 1
                    why = f"cannot read usage ({fails} in a row): {exc}"
                    log(why)
                keep_runner_alive()
                if new and new != mode:
                    log(f"{new.upper()}: {WORKERS[new]} workers ({why})")
                    mode = new
            if mode:
                set_workers(WORKERS[mode])
            if mode == "stop":
                hold_open_prs(held)
            else:
                for num in held:
                    pr_claims.release(num, OWNER)
                held.clear()
        except Exception as exc:
            log(f"error, retrying: {exc}")
        time.sleep(15)


if __name__ == "__main__":
    if "--once" in sys.argv:
        print(f"{read_usage():.0f}%")
    else:
        main()
