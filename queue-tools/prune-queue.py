"""Drop finished slices from overnight-queue.json so the runner tracker only shows live work.

Keeps: items whose state status is not "done" (pending/running/pr_open/quarantined/unknown), and
any done item still named in a kept item's depends_on (or parent_in_flight), so the runner's
startup DAG validation keeps passing. Backs the queue up first.

  python prune-queue.py [--apply]
"""
import os as _os
import sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
import config as _cfg  # Agent share config (see AGENT_RUNNER_CONFIG)
import argparse
import json
import os
import shutil
import time

PLANS = _cfg.win(_cfg.PLANS_DIR)
QUEUE = os.path.join(PLANS, "overnight-queue.json")
STATE = os.path.join(PLANS, "overnight-runner-state.json")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    q = json.load(open(QUEUE, encoding="utf-8"))
    s = json.load(open(STATE, encoding="utf-8"))
    sl = s.get("slices", {})
    items = q.get("items", [])

    def status(it):
        return sl.get(it["slug"], {}).get("status", "pending")

    keep = {it["slug"] for it in items if status(it) != "done"}
    parents = {p["slug"] for p in q.get("parent_in_flight", [])}
    keep |= parents & {it["slug"] for it in items}
    # A done dependency imposes nothing, so drop those references instead of keeping
    # whole chains of finished slices just to satisfy the startup DAG validation.
    rewritten = 0
    for it in items:
        if it["slug"] not in keep:
            continue
        deps = it.get("depends_on", [])
        new = [d for d in deps if d in keep or sl.get(d, {}).get("status") != "done"]
        if new != deps:
            it["depends_on"] = new
            rewritten += 1
    drop = [it["slug"] for it in items if it["slug"] not in keep]
    print(f"queue items: {len(items)} | keep: {len(keep)} | drop: {len(drop)} | depends_on rewritten on {rewritten} items")
    print("kept:", sorted(keep)[:30], "..." if len(keep) > 30 else "")
    print("dropped (first 10):", drop[:10])
    if not args.apply:
        print("dry run; pass --apply to write")
        return
    bak = os.path.join(PLANS, f"overnight-queue.backup-{time.strftime('%Y%m%d-%H%M')}-prune.json")
    shutil.copy2(QUEUE, bak)
    q["items"] = [it for it in items if it["slug"] in keep]
    tmp = QUEUE + ".prune.tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(q, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, QUEUE)
    print(f"applied: queue now {len(q['items'])} items; backup {bak}")


if __name__ == "__main__":
    main()
