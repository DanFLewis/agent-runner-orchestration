#!/usr/bin/env python3
"""Keep the server Agent runner close to its worker target.

Every interval it counts live mutating agents under the server runner. When the
count is below --target it clears stale bookkeeping that starves worker slots:
claim files older than --min-claim-minutes whose slice is not running, has no
.slice-active marker and has no live agent titled with its slug, plus
.slice-active markers of slices that are not running and have no live agent.
It never kills an agent and never edits the queue.

  python slot-watch.py [--target 6] [--interval 120]

Logs to logs/slot-watch.log and writes logs/slot-watch.status.
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import argparse
import datetime
import glob
import importlib.util
import json
import os
import time

PLANS = _cfg.win(_cfg.PLANS_DIR)
LOG = os.path.join(PLANS, "logs", "slot-watch.log")
STATUS = os.path.join(PLANS, "logs", "slot-watch.status")
STATE = os.path.join(PLANS, "overnight-runner-state.json")
CLAIMS = os.path.join(PLANS, "claims")
CLAIMS_ARCHIVE = os.path.join(PLANS, "claims-archive")
PROJECTS = _cfg.win(_cfg.PROJECTS_DIR)


def log(msg: str) -> None:
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")


def load_helpers():
    spec = importlib.util.spec_from_file_location("sir", _cfg.script("idle-restart.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def parse_ts(v):
    try:
        return datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def archive_claim(path: str) -> None:
    os.makedirs(CLAIMS_ARCHIVE, exist_ok=True)
    dst = os.path.join(CLAIMS_ARCHIVE, os.path.basename(path))
    if os.path.exists(dst):
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        dst = os.path.join(CLAIMS_ARCHIVE, f"{os.path.splitext(os.path.basename(path))[0]}-{stamp}.json")
    os.replace(path, dst)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", type=int, default=6)
    ap.add_argument("--interval", type=int, default=120)
    ap.add_argument("--min-claim-minutes", type=int, default=15)
    ap.add_argument("--heartbeat-minutes", type=int, default=10)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    helpers = load_helpers()
    target = next(t for t in helpers.TARGETS if t["prefix"] == "overnight")
    log(f"slot watcher started: target {args.target} server slices, every {args.interval}s")
    last_heartbeat = 0.0
    while True:
        try:
            pids = helpers.runner_pids(target["script"])
            procs = helpers.all_processes()
            agents = [p for p in helpers.descendants(pids, procs) if helpers.is_mutating(p)]
            titles = [helpers.title_of(p) for p in agents]
            running = len(agents)
            state = {}
            try:
                with open(STATE, encoding="utf-8") as f:
                    state = json.load(f)
            except (OSError, ValueError):
                pass
            cut = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=args.min_claim_minutes)
            freed = []
            if running < args.target:
                for path in glob.glob(os.path.join(CLAIMS, "*.json")):
                    try:
                        with open(path, encoding="utf-8") as f:
                            claim = json.load(f)
                    except (OSError, ValueError):
                        continue
                    slug = claim.get("slug") or os.path.splitext(os.path.basename(path))[0]
                    rec = state.get("slices", {}).get(slug, {})
                    if rec.get("status") == "running":
                        continue
                    started = parse_ts(claim.get("started_at"))
                    if started and started > cut:
                        continue
                    if any(slug in t for t in titles):
                        continue
                    wt = claim.get("worktree")
                    if wt and os.path.isfile(os.path.join(wt, ".slice-active")):
                        continue
                    archive_claim(path)
                    freed.append(f"claim:{slug}")
                for marker in glob.glob(f"{PROJECTS}/cockatrice*/.slice-active"):
                    wt = os.path.dirname(marker)
                    slug = next(
                        (s for s, r in state.get("slices", {}).items()
                         if r.get("worktree") and os.path.normcase(os.path.normpath(r["worktree"])) == os.path.normcase(os.path.normpath(wt))),
                        None,
                    )
                    if slug is None or state["slices"][slug].get("status") == "running":
                        continue
                    if any(slug in t for t in titles):
                        continue
                    os.remove(marker)
                    freed.append(f"marker:{slug}")
            line = f"server slices running: {running}/{args.target}"
            if freed:
                line += " | freed: " + ", ".join(freed[:10])
            now = time.time()
            if freed or now - last_heartbeat >= args.heartbeat_minutes * 60:
                log(line)
                last_heartbeat = now
            with open(STATUS, "w", encoding="utf-8") as f:
                f.write(f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
            if args.once:
                return
        except Exception as exc:  # keep watching
            log(f"error: {exc}")
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
