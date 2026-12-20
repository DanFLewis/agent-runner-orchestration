"""One claim per PR while it is being reviewed, fixed, rebased or merged: claims/pr-review-<num>.json.

Usage: python pr_claims.py claim|release <num> <owner>     (claim exits 1 if someone else holds it)
Each PR gets one claim comment, edited in place, saying who has it and what they are doing.
A claim is stale once its runner process is gone, or after 2 hours.
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import ctypes
import json
import os
import subprocess
import sys
import time

CLAIMS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "claims")
STALE_SEC = 2 * 3600
REPO = _cfg.REPO_MAIN
MARK = "<!-- pr-claim -->"


def _path(num):
    return os.path.join(CLAIMS_DIR, f"pr-review-{int(num)}.json")


def _pid_alive(pid):
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, int(pid))
    if not h:
        return False
    code = ctypes.c_ulong()
    ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
    k32.CloseHandle(h)
    return bool(ok) and code.value == 259


def holder(num):
    """Owner of a live claim on the PR, or None."""
    try:
        age = time.time() - os.path.getmtime(_path(num))
        with open(_path(num), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return "unreadable claim" if age < 60 else None
    if age > STALE_SEC or (data.get("pid") and not _pid_alive(data["pid"])):
        return None
    return data.get("owner") or "unknown"


def claim(num, owner, pid=0):
    """None when claimed, else the owner already holding it."""
    os.makedirs(CLAIMS_DIR, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(_path(num), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            who = holder(num)
            if who:
                return who
            try:
                os.remove(_path(num))
            except FileNotFoundError:
                pass
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            json.dump({"slug": f"pr-review-{num}", "owner": owner, "pid": pid, "started_at": started, "files": []}, f)
        return None
    return holder(num) or "unknown"


def release(num, owner):
    if holder(num) == owner:
        os.remove(_path(num))


def _gh(*args, body=None):
    res = subprocess.run(
        ["gh", "api", *args],
        input=body,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if res.returncode:
        raise RuntimeError(res.stderr.strip()[:200] or "gh api failed")
    return res.stdout


def comment(num, text):
    """Write the PR's claim comment, reusing the existing one."""
    body = json.dumps({"body": f"{MARK}\n{text} ({time.strftime('%H:%M UTC', time.gmtime())})"})
    ids = _gh(
        "--paginate",
        f"repos/{REPO}/issues/{int(num)}/comments?per_page=100",
        "--jq",
        f'.[] | select(.body | startswith("{MARK}")) | .id',
    ).split()
    if ids:
        _gh("-X", "PATCH", f"repos/{REPO}/issues/comments/{ids[0]}", "--input", "-", body=body)
    else:
        _gh("-X", "POST", f"repos/{REPO}/issues/{int(num)}/comments", "--input", "-", body=body)


def claimed(prs, owner, pid, on_busy):
    """Yield each PR while holding its claim; PRs held by someone else are skipped."""
    for pr in prs:
        who = claim(pr["number"], owner, pid)
        if who:
            on_busy(pr["number"], who)
            continue
        try:
            yield pr
        finally:
            release(pr["number"], owner)


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] not in ("claim", "release"):
        sys.exit(__doc__)
    num, owner = sys.argv[2:]
    if sys.argv[1] == "release":
        mine = holder(num) == owner
        release(num, owner)
        text = f"Claim released by `{owner}`." if mine else ""
    else:
        held = claim(num, owner)
        if held:
            print(f"PR {num} is claimed by {held}")
            sys.exit(1)
        text = f"Claimed by `{owner}`."
    if text:
        try:
            comment(num, text)
        except Exception as exc:
            print(f"claim is recorded, but the PR comment failed: {exc}", file=sys.stderr)
