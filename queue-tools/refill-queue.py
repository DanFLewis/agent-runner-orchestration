"""Top up overnight-queue.json when launchable pending slices < free worker slots; restart a drained runner.
Stops after 12h or when overnight-stop exists. Log: logs/refill.log."""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import json, os, subprocess, time
from pathlib import Path

D = Path(__file__).resolve().parent
BASH = r"C:\Program Files\Git\bin\bash.exe"
REPO = _cfg.COCKATRICE_REPO
TOOLS = ",".join(["Read", "Grep", "Glob", "Edit", "Write", "Bash(python:*)", "Bash(bash owned.sh:*)",
                  f"Bash(git -C {REPO} log:*)", f"Bash(git -C {REPO} grep:*)", f"Bash(git -C {REPO} show:*)",
                  "Bash(gh pr list:*)", "Bash(grep:*)"])


def log(msg):
    with open(D / "logs" / "refill.log", "a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%F %T')} {msg}\n")


def load(name):
    return json.loads((D / name).read_text(encoding="utf-8"))


def counts():
    q, st = load("overnight-queue.json"), load("overnight-state.json")["slices"]
    status = lambda s: st.get(s, {}).get("status", "pending")
    running = sum(status(i["slug"]) == "running" for i in q["items"])
    ready = 0
    for i in q["items"]:
        if status(i["slug"]) != "pending" or any(status(d) == "quarantined" for d in i.get("depends_on", [])):
            continue
        r = subprocess.run([BASH, "owned.sh", "--blocking", *i.get("files", [])], cwd=D, capture_output=True, text=True)
        ready += not r.stdout.strip()
    return ready, q["config"]["max_concurrent_workers"] - running, len(q["items"])


def runner_alive():
    r = subprocess.run(["powershell", "-NoProfile", "-Command",
                        "@(Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | ?{$_.CommandLine -match 'overnight-runner.py'}).Count"],
                       capture_output=True, text=True)
    return r.stdout.strip() != "0"  # on a failed query, assume alive


def start_runner():
    with open(D / "logs" / "overnight-runner-console.log", "a") as out:
        subprocess.Popen(["python", "-u", str(D / "overnight-runner.py"), "--backend", "claude", "--shared-state"],
                         cwd=D, stdout=out, stderr=subprocess.STDOUT,
                         creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW)


def main():
    end, next_refill = time.time() + 12 * 3600, 0
    log("started")
    while time.time() < end and not (D / "overnight-stop").exists():
        try:
            ready, free, total = counts()
            if ready < free and time.time() >= next_refill:
                need = max(free - ready, 8)
                log(f"refill: ready={ready} free={free}, asking for {need}")
                prompt = (D / "refill-brief.md").read_text(encoding="utf-8").replace("{need}", str(need))
                r = subprocess.run(["claude", "-p", "--model", "sonnet", "--max-turns", "120", "--permission-mode",
                                    "acceptEdits", "--permission-prompts", "none", "--allowedTools", TOOLS],
                                   input=prompt, cwd=D, capture_output=True, text=True, encoding="utf-8",
                                   errors="replace", timeout=2400)
                added = len(load("overnight-queue.json")["items"]) - total
                log(f"refill: exit={r.returncode} added={added} :: {(r.stdout or r.stderr).strip()[-400:]}")
                next_refill = time.time() + (900 if added > 0 else 3600)
                ready += max(added, 0)
            if ready and not runner_alive():
                log("runner not running; starting it")
                start_runner()
        except Exception as e:
            log(f"error: {e!r}")
        time.sleep(300)
    log("stopped")


main()
