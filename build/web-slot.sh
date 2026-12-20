#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Shared build/test throttle for Webatrice (20 cores / 32 GB RAM).
# Modeled as 2 slots + Windows commit-charge/disk guard; caps Vitest workers to prevent 15-worker spikes.
# Usage: bash <repo>/build/web-slot.sh [--exclusive] [--workers N] <command...>
#   --exclusive / -x : reserve all slots (use for Playwright / E2E runs)
#   --workers N      : set WEB_MAX_WORKERS / VITEST_MAX_WORKERS (default 3)

SLOTS=${WEB_SLOTS:-2}
DIR=$AGENT_RUNNER_PLANS_DIR/web-slots
OTHER_DIR=$AGENT_RUNNER_PLANS_DIR/build-slots
LOCK="$DIR/.alloc.lock"
MIN_FREE_COMMIT_GB=${MIN_FREE_COMMIT_GB:-6}
PER_JOB_GB=${PER_JOB_GB:-2}
RAMP_SECS=${RAMP_SECS:-90}
MIN_FREE_RAM_GB=${MIN_FREE_RAM_GB:-3}
CRIT_FREE_COMMIT_GB=${CRIT_FREE_COMMIT_GB:-3}
MIN_FREE_DISK_GB=${MIN_FREE_DISK_GB:-40}
WEB_MAX_WORKERS=${WEB_MAX_WORKERS:-3}

weight=1

while [ $# -gt 0 ]; do
  case "$1" in
    --exclusive|-x)
      weight="$SLOTS"; shift ;;
    --workers)
      [ $# -ge 2 ] || { echo "web-slot: --workers requires an argument" >&2; exit 2; }
      WEB_MAX_WORKERS="$2"; shift 2 ;;
    --workers=*)
      WEB_MAX_WORKERS="${1#--workers=}"; shift ;;
    --weight)
      [ $# -ge 2 ] || { echo "web-slot: --weight requires an argument" >&2; exit 2; }
      weight="$2"; shift 2 ;;
    --weight=*)
      weight="${1#--weight=}"; shift ;;
    -w)
      [ $# -ge 2 ] || { echo "web-slot: -w requires an argument" >&2; exit 2; }
      weight="$2"; shift 2 ;;
    -w[0-9]*)
      weight="${1#-w}"; shift ;;
    --)
      shift; break ;;
    *)
      break ;;
  esac
done

if [ $# -eq 0 ]; then
  echo "usage: web-slot.sh [--exclusive] [--workers N] [-w W] <command...>" >&2
  exit 2
fi

[ "$weight" -lt 1 ] && weight=1
[ "$weight" -gt "$SLOTS" ] && weight="$SLOTS"

export WEB_MAX_WORKERS
export VITEST_MAX_WORKERS="${VITEST_MAX_WORKERS:-$WEB_MAX_WORKERS}"
case " ${NODE_OPTIONS:-} " in
  *"--max-old-space-size"*) ;;
  *) export NODE_OPTIONS="${NODE_OPTIONS:+$NODE_OPTIONS }--max-old-space-size=2048" ;;
esac

cmd_base=$(basename "$1")
if [ "$cmd_base" = "vitest" ] || { [ "$cmd_base" = "npx" ] && [ "${2:-}" = "vitest" ]; }; then
  has_workers=""
  for arg in "$@"; do
    case "$arg" in
      --maxWorkers|--maxWorkers=*|--max-workers|--max-workers=*)
        has_workers=1; break ;;
    esac
  done
  if [ -z "$has_workers" ]; then
    set -- "$@" "--maxWorkers=$WEB_MAX_WORKERS"
  fi
fi

mkdir -p "$DIR"
held=()

cleanup() {
  for s in "${held[@]}"; do
    rm -rf "$s" 2>/dev/null
  done
  if [ -d "$LOCK" ] && [ "$(cat "$LOCK/pid" 2>/dev/null)" = "$$" ]; then
    rm -rf "$LOCK" 2>/dev/null
  fi
}
trap cleanup EXIT INT TERM

acquire_alloc_lock() {
  while ! mkdir "$LOCK" 2>/dev/null; do
    if [ -n "$(find "$LOCK" -maxdepth 0 -mmin +1 2>/dev/null)" ]; then
      rm -rf "$LOCK" 2>/dev/null
    fi
    sleep 1
  done
  echo $$ > "$LOCK/pid" 2>/dev/null || true
}

win_mem_mb() {
  powershell -NoProfile -Command '$o=Get-CimInstance Win32_OperatingSystem; "{0} {1}" -f [int]($o.FreeVirtualMemory/1024),[int]($o.FreePhysicalMemory/1024)' 2>/dev/null | tr -d '\r\n'
}

recent_reserved_mb() {
  local now total=0 s since j w
  now=$(date +%s)
  if [ -d "$OTHER_DIR" ]; then
    for s in "$OTHER_DIR"/slot*; do
      [ -d "$s" ] || continue
      since=$(cat "$s/since" 2>/dev/null || echo 0)
      j=$(cat "$s/jobs" 2>/dev/null || echo 0)
      w=$(cat "$s/weight" 2>/dev/null || echo 1)
      [ "$w" -gt 0 ] || w=1
      if [ $((now - since)) -lt "$RAMP_SECS" ]; then
        total=$((total + j * PER_JOB_GB * 1024 / w))
      fi
    done
  fi
  echo "$total"
}

mem_ok() {
  local active_total="$1" commit ram need reserved
  read -r commit ram <<<"$(win_mem_mb)"
  if [ -z "$commit" ]; then
    ram=$(awk '/^MemFree:/{print int($2/1024)}' /proc/meminfo 2>/dev/null)
    commit=$ram
  fi
  [ -n "$commit" ] || return 0
  reserved=$(recent_reserved_mb)
  need=$(( weight * PER_JOB_GB * 1024 + MIN_FREE_COMMIT_GB * 1024 + reserved ))
  last_mem="commit_free=$((commit/1024))G need=$((need/1024))G ram_free=$((ram/1024))G"
  if [ "$commit" -lt $((CRIT_FREE_COMMIT_GB * 1024)) ]; then return 1; fi
  if [ "$commit" -lt "$need" ]; then return 1; fi
  if [ "$active_total" -gt 0 ] && [ "${ram:-99999}" -lt $((MIN_FREE_RAM_GB * 1024)) ]; then return 1; fi
  return 0
}

disk_free_gb() { df -BG --output=avail /c 2>/dev/null | tail -1 | tr -dc 0-9; }

last_reason=""
while [ ${#held[@]} -eq 0 ]; do
  acquire_alloc_lock

  active_total=0
  for s in "$DIR"/slot*; do
    [ -d "$s" ] || continue
    owner=$(cat "$s/pid" 2>/dev/null)
    if [ -n "$owner" ] && ! kill -0 "$owner" 2>/dev/null; then
      rm -rf "$s"
      continue
    fi
    active_total=$((active_total + 1))
  done

  if [ -d "$OTHER_DIR" ]; then
    for s in "$OTHER_DIR"/slot*; do
      [ -d "$s" ] || continue
      owner=$(cat "$s/pid" 2>/dev/null)
      if [ -n "$owner" ] && ! kill -0 "$owner" 2>/dev/null; then
        continue
      fi
      active_total=$((active_total + 1))
    done
  fi

  free=()
  for i in $(seq 1 "$SLOTS"); do
    s="$DIR/slot$i"
    if [ ! -d "$s" ]; then
      free+=("$s")
    fi
  done

  reason=""
  dfree=$(disk_free_gb)
  if [ -n "$dfree" ] && [ "$dfree" -lt "$MIN_FREE_DISK_GB" ]; then
    reason="disk guard (C: free ${dfree}G < ${MIN_FREE_DISK_GB}G)"
  elif ! mem_ok "$active_total"; then
    reason="memory guard ($last_mem, active_slots=$active_total)"
  elif [ ${#free[@]} -lt "$weight" ]; then
    reason="slots (need $weight, free ${#free[@]}/$SLOTS)"
  else
    now=$(date +%s)
    for k in $(seq 0 $((weight - 1))); do
      s="${free[$k]}"
      if mkdir "$s" 2>/dev/null; then
        echo $$ > "$s/pid"
        echo "$PWD" > "$s/cwd"
        echo "$now" > "$s/since"
        echo "$weight" > "$s/weight"
        echo "$WEB_MAX_WORKERS" > "$s/max_workers"
        held+=("$s")
      else
        for r in "${held[@]}"; do rm -rf "$r"; done
        held=()
        reason="slot contention"
        break
      fi
    done
  fi

  rm -rf "$LOCK" 2>/dev/null

  if [ ${#held[@]} -eq "$weight" ]; then
    break
  fi
  if [ "$reason" != "$last_reason" ]; then
    echo "web-slot: waiting ($reason)" >&2
    last_reason="$reason"
  fi
  sleep 10
done

names=()
for s in "${held[@]}"; do
  names+=("$(basename "$s")")
done
held_list=$(IFS=,; echo "${names[*]}")
echo "web-slot: holding $held_list (weight=$weight/$SLOTS, maxWorkers=$WEB_MAX_WORKERS)"

"$@"
exit $?
