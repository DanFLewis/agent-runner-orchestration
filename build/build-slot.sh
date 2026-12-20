#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Shared C++ build throttle for Cockatrice slices (20 cores / 32 GB RAM).
# Modeled as 4 half-slots (1 unit = 2 compile jobs; max 8 C++ jobs total) + a commit-charge guard:
# a build is admitted only if free Windows commit >= jobs*PER_JOB_GB + MIN_FREE_COMMIT_GB + recent admissions.
# Usage: bash <repo>/build/build-slot.sh [--light|--heavy|--elastic|-j N|-w W] <command...>
#   --light   / -j 2 : reserve 1 slot  (2 jobs, up to 4 concurrent warm partial builds)
#   --heavy   / -j 4 : reserve 2 slots (4 jobs, up to 2 concurrent cold/proto/server builds; default)
#   --elastic        : scale jobs dynamically up to ELASTIC_MAX_JOBS (8) when slots & commit RAM are free
# Every cmake configure, cmake --build, ninja or ctest run that compiles must go through this.

SLOTS=${BUILD_SLOTS:-6}   # 6 since FLOW-REVIEW 2026-12-07; the commit guard stops C1060
ELASTIC_MAX_JOBS=${ELASTIC_MAX_JOBS:-4}
DIR=$AGENT_RUNNER_PLANS_DIR/build-slots
OTHER_DIR=$AGENT_RUNNER_PLANS_DIR/web-slots
LOCK="$DIR/.alloc.lock"
MIN_FREE_COMMIT_GB=${MIN_FREE_COMMIT_GB:-4}
PER_JOB_GB=${PER_JOB_GB:-2}   # commit budget per cl.exe job (big TUs peak ~2-3 GB)
RAMP_SECS=${RAMP_SECS:-90}     # how long a newly admitted build counts as not yet grown
MIN_FREE_RAM_GB=${MIN_FREE_RAM_GB:-2}
CRIT_FREE_COMMIT_GB=${CRIT_FREE_COMMIT_GB:-3}

weight=""
jobs=""
cli_set=""
elastic=0

while [ $# -gt 0 ]; do
  case "$1" in
    --light)
      weight=1; jobs=2; cli_set=1; shift ;;
    --heavy)
      weight=2; jobs=4; cli_set=1; shift ;;
    --elastic)
      elastic=1; weight=1; jobs=2; cli_set=1; shift ;;
    --jobs)
      [ $# -ge 2 ] || { echo "build-slot: --jobs requires an argument" >&2; exit 2; }
      jobs="$2"; weight=$(( (jobs + 1) / 2 )); cli_set=1; shift 2 ;;
    --jobs=*)
      jobs="${1#--jobs=}"; weight=$(( (jobs + 1) / 2 )); cli_set=1; shift ;;
    -j)
      [ $# -ge 2 ] || { echo "build-slot: -j requires an argument" >&2; exit 2; }
      jobs="$2"; weight=$(( (jobs + 1) / 2 )); cli_set=1; shift 2 ;;
    -j[0-9]*)
      jobs="${1#-j}"; weight=$(( (jobs + 1) / 2 )); cli_set=1; shift ;;
    --weight)
      [ $# -ge 2 ] || { echo "build-slot: --weight requires an argument" >&2; exit 2; }
      weight="$2"; jobs=$(( weight * 2 )); cli_set=1; shift 2 ;;
    --weight=*)
      weight="${1#--weight=}"; jobs=$(( weight * 2 )); cli_set=1; shift ;;
    -w)
      [ $# -ge 2 ] || { echo "build-slot: -w requires an argument" >&2; exit 2; }
      weight="$2"; jobs=$(( weight * 2 )); cli_set=1; shift 2 ;;
    -w[0-9]*)
      weight="${1#-w}"; jobs=$(( weight * 2 )); cli_set=1; shift ;;
    --)
      shift; break ;;
    *)
      break ;;
  esac
done

if [ $# -eq 0 ]; then
  echo "usage: build-slot.sh [--light|--heavy|-j N|-w W] <build command...>" >&2
  exit 2
fi

if [ -z "$cli_set" ]; then
  if [ -n "${SLOT_WEIGHT:-}" ]; then
    weight="$SLOT_WEIGHT"
    jobs="${BUILD_JOBS:-$(( weight * 2 ))}"
  elif [ -n "${BUILD_JOBS:-}" ]; then
    jobs="$BUILD_JOBS"
    weight=$(( (jobs + 1) / 2 ))
  else
    prev_j=""
    for arg in "$@"; do
      if [ "$prev_j" = "1" ]; then
        case "$arg" in
          1|2) weight=1; jobs="$arg"; break ;;
          3|4) weight=2; jobs=4; break ;;
        esac
        prev_j=""
        continue
      fi
      case "$arg" in
        -j) prev_j=1 ;;
        -j1|-j2) weight=1; jobs="${arg#-j}"; break ;;
        -j3|-j4) weight=2; jobs=4; break ;;
      esac
    done
  fi
fi

: "${weight:=2}"
: "${jobs:=4}"
[ "$weight" -lt 1 ] && weight=1
[ "$weight" -gt "$SLOTS" ] && weight="$SLOTS"
export BUILD_JOBS="$jobs"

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

# Windows commit charge is the real limit for MSVC (C1060 "out of heap space").
# /proc/meminfo under Git Bash reports MemFree+SwapFree, which overstates free
# commit by ~25 GB, so query the OS directly.
win_mem_mb() {
  powershell -NoProfile -Command '$o=Get-CimInstance Win32_OperatingSystem; "{0} {1}" -f [int]($o.FreeVirtualMemory/1024),[int]($o.FreePhysicalMemory/1024)' 2>/dev/null | tr -d '\r\n'
}

# Commit already promised to builds admitted in the last RAMP_SECS that may not
# have grown to full size yet (sum of their jobs x PER_JOB_GB).
recent_reserved_mb() {
  local now total=0 s since j
  now=$(date +%s)
  for s in "$DIR"/slot*; do
    [ -d "$s" ] || continue
    since=$(cat "$s/since" 2>/dev/null || echo 0)
    j=$(cat "$s/jobs" 2>/dev/null || echo 0)
    w=$(cat "$s/weight" 2>/dev/null || echo 1)
    [ "$w" -gt 0 ] || w=1
    if [ $((now - since)) -lt "$RAMP_SECS" ]; then
      # jobs is recorded on every held slot dir; count it once per build
      total=$((total + j * PER_JOB_GB * 1024 / w))
    fi
  done
  echo "$total"
}

mem_ok() {
  local active_total="$1" commit ram need reserved
  read -r commit ram <<<"$(win_mem_mb)"
  if [ -z "$commit" ]; then
    # Fallback: no PowerShell; trust MemFree only (never SwapFree)
    ram=$(awk '/^MemFree:/{print int($2/1024)}' /proc/meminfo 2>/dev/null)
    commit=$ram
  fi
  [ -n "$commit" ] || return 0
  reserved=$(recent_reserved_mb)
  need=$(( jobs * PER_JOB_GB * 1024 + MIN_FREE_COMMIT_GB * 1024 + reserved ))
  last_mem="commit_free=$((commit/1024))G need=$((need/1024))G ram_free=$((ram/1024))G"
  if [ "$commit" -lt $((CRIT_FREE_COMMIT_GB * 1024)) ]; then return 1; fi
  if [ "$commit" -lt "$need" ]; then return 1; fi
  if [ "$active_total" -gt 0 ] && [ "${ram:-99999}" -lt $((MIN_FREE_RAM_GB * 1024)) ]; then return 1; fi
  return 0
}

choose_elastic_plan() {
  local active_total="$1" free_slots="$2" commit ram reserved avail_mb max_jobs cand_jobs cand_weight need_mb
  jobs=2
  weight=1
  read -r commit ram <<<"$(win_mem_mb)"
  if [ -z "$commit" ]; then
    ram=$(awk '/^MemFree:/{print int($2/1024)}' /proc/meminfo 2>/dev/null)
    commit=$ram
  fi
  [ -n "$commit" ] || return 0
  if [ "$commit" -lt $((CRIT_FREE_COMMIT_GB * 1024)) ]; then return 0; fi
  if [ "$active_total" -gt 0 ] && [ "${ram:-99999}" -lt $((MIN_FREE_RAM_GB * 1024)) ]; then return 0; fi

  reserved=$(recent_reserved_mb)
  avail_mb=$(( commit - reserved - MIN_FREE_COMMIT_GB * 1024 ))
  [ "$avail_mb" -gt 0 ] || return 0
  max_jobs=$(( avail_mb / (PER_JOB_GB * 1024) ))
  [ "$max_jobs" -gt "$ELASTIC_MAX_JOBS" ] && max_jobs="$ELASTIC_MAX_JOBS"

  cand_jobs=2
  cand_weight=1
  if [ "$active_total" -eq 0 ] && [ "$free_slots" -ge 2 ] && [ "$max_jobs" -ge 4 ]; then
    cand_jobs="$max_jobs"
    [ "$cand_jobs" -gt 8 ] && cand_jobs=8
    cand_weight=2
  elif [ "$active_total" -le 2 ] && [ "$free_slots" -ge 2 ] && [ "$max_jobs" -ge 4 ]; then
    cand_jobs=4
    cand_weight=2
  elif [ "$active_total" -le 2 ] && [ "$free_slots" -eq 1 ] && [ "$max_jobs" -ge 4 ]; then
    cand_jobs=4
    cand_weight=1
  fi

  if [ "$cand_jobs" -ge 4 ]; then
    need_mb=$(( cand_jobs * PER_JOB_GB * 1024 + MIN_FREE_COMMIT_GB * 1024 + reserved ))
    if [ "$commit" -ge "$need_mb" ]; then
      jobs="$cand_jobs"
      weight="$cand_weight"
      [ "$weight" -gt "$SLOTS" ] && weight="$SLOTS"
    fi
  fi
}

# Disk guard (builds were filling C:). A build needs MIN_FREE_DISK_GB free on C:.
MIN_FREE_DISK_GB=${MIN_FREE_DISK_GB:-40}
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
  if [ "$elastic" -eq 1 ]; then
    choose_elastic_plan "$active_total" "${#free[@]}"
  fi
  dfree=$(disk_free_gb)
  # Disk sweep : keep 150G free; free-builds.py throttles itself.
  if [ -n "$dfree" ] && [ "$dfree" -lt 150 ]; then
    rm -rf "$LOCK" 2>/dev/null
    python "$AGENT_RUNNER_ROOT/worktrees/free-builds.py" >&2 || true
    acquire_alloc_lock
    dfree=$(disk_free_gb)
  fi
  if [ -n "$dfree" ] && [ "$dfree" -lt "$MIN_FREE_DISK_GB" ]; then
    reason="disk guard (C: free ${dfree}G < ${MIN_FREE_DISK_GB}G; see logs/free-builds.log)"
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
        echo "$jobs" > "$s/jobs"
        echo "$weight" > "$s/weight"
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
    echo "build-slot: waiting ($reason)" >&2
    last_reason="$reason"
  fi
  sleep 10
done

names=()
for s in "${held[@]}"; do
  names+=("$(basename "$s")")
done
held_list=$(IFS=,; echo "${names[*]}")
export BUILD_JOBS="$jobs"
echo "build-slot: holding $held_list (jobs=$jobs, weight=$weight/$SLOTS)"

# Shared ccache wiring . CMakeLists.txt uses USE_CCACHE=ON + find_program(ccache)
# via RULE_LAUNCH_COMPILE and sets only 2 sloppiness flags; exporting CCACHE_* overrides that so
# generated moc/uic/protobuf headers and cross-worktree builds hit the shared cache.
# SLICE_NO_CCACHE=1 disables ccache for both configure and build steps.
ccache_bin=""
ccache_win=""
if [ "${SLICE_NO_CCACHE:-0}" = "1" ]; then
  export CCACHE_DISABLE=1
else
  if command -v ccache >/dev/null 2>&1; then
    ccache_bin=$(command -v ccache)
  else
    for cand in \
      "$LOCALAPPDATA/Programs/ccache/ccache.exe" \
      "$AGENT_RUNNER_CCACHE_EXE" \
      "$LOCALAPPDATA/Microsoft/WinGet/Links/ccache.exe" \
      "$AGENT_RUNNER_HOME/AppData/Local/Microsoft/WinGet/Links/ccache.exe"; do
      if [ -x "$cand" ]; then
        ccache_bin="$cand"
        break
      fi
    done
    if [ -z "$ccache_bin" ] && [ -d "$AGENT_RUNNER_HOME/AppData/Local/Microsoft/WinGet/Packages" ]; then
      cand=$(find "$AGENT_RUNNER_HOME/AppData/Local/Microsoft/WinGet/Packages" -maxdepth 4 -iname ccache.exe -type f 2>/dev/null | head -1)
      [ -x "$cand" ] && ccache_bin="$cand"
    fi
  fi
  if [ -n "$ccache_bin" ]; then
    ccache_dir_posix=$(dirname "$(cygpath -u "$ccache_bin" 2>/dev/null || echo "$ccache_bin")")
    case ":$PATH:" in
      *":$ccache_dir_posix:"*) ;;
      *) export PATH="$ccache_dir_posix:$PATH" ;;
    esac
    ccache_win=$(cygpath -m "$ccache_bin" 2>/dev/null || echo "$ccache_bin")
    export CCACHE_DIR="${CCACHE_DIR:-$AGENT_RUNNER_CCACHE_DIR}"
    export CCACHE_MAXSIZE="${CCACHE_MAXSIZE:-40G}"
    export CCACHE_COMPRESS="${CCACHE_COMPRESS:-1}"
    # QT_TESTCASE_* carry the absolute worktree path on every test TU; they are unused (gtest).
    export CCACHE_IGNOREOPTIONS="${CCACHE_IGNOREOPTIONS:--DQT_TESTCASE_BUILDDIR=* -DQT_TESTCASE_SOURCEDIR=*}"
    export CCACHE_SLOPPINESS="${CCACHE_SLOPPINESS:-pch_defines,time_macros,include_file_mtime,include_file_ctime}"
    export CCACHE_DEPEND="${CCACHE_DEPEND:-1}"
    if [ -z "${CCACHE_BASEDIR:-}" ]; then
      probe_dir="$PWD"
      prev_opt=""
      for arg in "$@"; do
        case "$prev_opt" in
          -S|-B|--build) probe_dir="$arg"; prev_opt=""; break ;;
        esac
        case "$arg" in
          -S|-B|--build) prev_opt="$arg" ;;
          -S*) probe_dir="${arg#-S}"; break ;;
          -B*) probe_dir="${arg#-B}"; break ;;
        esac
      done
      [ -d "$probe_dir" ] || probe_dir=$(dirname "$probe_dir")
      repo_top=$(git -C "$probe_dir" rev-parse --show-toplevel 2>/dev/null || true)
      if [ -n "$repo_top" ]; then
        export CCACHE_BASEDIR="$(cygpath -m "$repo_top" 2>/dev/null || echo "$repo_top")"
        export CCACHE_NOHASHDIR="${CCACHE_NOHASHDIR:-1}"
      fi
    fi
  fi
fi

# Slice builds carry no debug info (builds were filling C:). A cmake configure
# (has -S or -B, not --build) gets -DCOCKATRICE_DEBUG_INFO_LEVEL=0 unless it sets the level itself.
# SLICE_DEBUG_INFO=1 keeps full /Z7 debug info for a slice that has to debug a crash.
case "$(basename "$1")" in cmake|cmake.exe)
  case " $* " in
    *" --build "*) ;;
    *" -S"*|*" -B"*)
      case " $* " in
        *COCKATRICE_DEBUG_INFO_LEVEL*) ;;
        *) [ "${SLICE_DEBUG_INFO:-0}" = "1" ] || set -- "$@" -DCOCKATRICE_DEBUG_INFO_LEVEL=0 ;;
      esac
      case " $* " in
        *COMPILER_LAUNCHER*|*USE_CCACHE*) ;;
        *)
          if [ "${SLICE_NO_CCACHE:-0}" = "1" ]; then
            set -- "$@" -DUSE_CCACHE=OFF
          elif [ -n "$ccache_win" ]; then
            set -- "$@" -DUSE_CCACHE=ON -DCCACHE_PROGRAM="$ccache_win"
          fi
          ;;
      esac
      ;;
  esac ;;
esac

"$@"
exit $?
