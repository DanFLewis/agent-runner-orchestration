#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# wait-slot.sh [max_active=5]: exits when at most N claimed worktrees still have .slice-active (checks every 2 min, 4 h max).
cd "$(dirname "$0")"; max=${1:-5}
for _ in $(seq 120); do
  out=$(python - <<'P'
import json,glob,os,time
for f in glob.glob('claims/*.json'):
    if time.time()-os.path.getmtime(f)>36000: continue
    d=json.load(open(f)); w=d.get('worktree') if isinstance(d,dict) else None
    if w and os.path.exists(os.path.join(w,'.slice-active')): print(os.path.basename(f)[:-5])
P
); n=$(printf '%s' "$out" | grep -c .)
  [ "$n" -le "$max" ] && { echo "SLOT: $n active: $out"; exit 0; }; sleep 120
done; echo "STILL FULL: $n"; exit 1
