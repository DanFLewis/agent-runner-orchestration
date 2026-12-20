#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# wait-free.sh <repo file>...: exits when no live claim or open PR owns any of the files (checks every 2 min, 3 h max).
cd "$(dirname "$0")"
for _ in $(seq 90); do
  out=$(bash owned.sh "$@" 2>&1); [ -z "$out" ] && { echo "FREE: $*"; exit 0; }; sleep 120
done
echo "STILL OWNED: $out"; exit 1
