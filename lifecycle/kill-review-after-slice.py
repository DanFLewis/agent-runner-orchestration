"""Once the repl-mana slice agent is gone, kill Review PR #2002 if it is still running."""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import datetime
import subprocess
import time

LOG = _cfg.win(_cfg.LOGS_DIR) + r"\kill-review-after-slice.log"


def log(msg):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")


def pids(like):
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process -Filter \"Name='opencode.exe'\" | "
         f"Where-Object {{ $_.CommandLine -like '*{like}*' }} | Select-Object -ExpandProperty ProcessId"],
        capture_output=True, text=True,
    ).stdout
    return [int(x) for x in out.split() if x.strip().isdigit()]


log("watching: kill Review PR #2002 once Slice train-t5b-repl-mana exits")
gone = 0
for _ in range(270):  # 90 minutes
    if pids("Slice train-t5b-repl-mana"):
        gone = 0
    else:
        gone += 1
        if gone >= 2:
            review = pids("Review PR #2002")
            if not review:
                log("slice done; review already finished, nothing to kill")
            else:
                for pid in review:
                    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
                    log(f"slice done; killed Review PR #2002 tree (PID {pid})")
            raise SystemExit(0)
    time.sleep(20)
log("gave up after 90 minutes")
