#!/usr/bin/env bash
. "$(dirname "${BASH_SOURCE[0]}")/../config.sh"  # Agent share config
# Single-call MSVC + build-slot.sh + CMake configure/build wrapper with compact output.
# Full build output is saved to <worktree>/build/.last-build.log.

set -u

usage() {
  cat <<'EOF'
Usage: bash <repo>/build/quiet-build.sh [--light|--heavy|--elastic] [--configure] <worktree> [target...]

Options:
  --light       Reserve 1 build-slot (-j 2).
  --heavy       Reserve 2 build-slots (-j 4).
  --elastic     Scale jobs dynamically with free slots & commit RAM (default).
  --configure   Force CMake configure even if build/build.ninja already exists.
  -h, --help    Show this help message and exit.
EOF
}

slot_override=""
force_configure=0

while [ $# -gt 0 ]; do
  case "$1" in
    --light) slot_override="--light"; shift ;;
    --heavy) slot_override="--heavy"; shift ;;
    --elastic) slot_override="--elastic"; shift ;;
    --configure) force_configure=1; shift ;;
    -h|--help) usage; exit 0 ;;
    --) shift; break ;;
    -*) echo "quiet-build: unknown option: $1" >&2; usage >&2; exit 2 ;;
    *) break ;;
  esac
done

if [ $# -lt 1 ]; then
  usage >&2
  exit 2
fi

wt_arg="$1"
shift
targets=("$@")

wt=$(cd "$wt_arg" 2>/dev/null && pwd)
if [ -z "$wt" ] || [ ! -f "$wt/CMakeLists.txt" ]; then
  echo "FAIL (exit 2, 0s): invalid worktree '$wt_arg' (missing CMakeLists.txt)" >&2
  exit 2
fi

ccache_bin="$AGENT_RUNNER_CCACHE_EXE"
if [ "${SLICE_NO_CCACHE:-0}" = "1" ] || [ ! -f "$ccache_bin" ]; then
  ccache_flags="-DUSE_CCACHE=OFF"
else
  ccache_flags="-DUSE_CCACHE=ON -DCCACHE_PROGRAM=$ccache_bin"
fi

group_flag=""
want_group=""
if [ -f "$wt/tests/CMakeLists.txt" ] && grep -q 'COCKATRICE_GROUP_TESTS' "$wt/tests/CMakeLists.txt" 2>/dev/null; then
  if [ "${SLICE_GROUP_TESTS:-0}" = "1" ]; then
    want_group="ON"
  else
    want_group="OFF"
  fi
  group_flag="-DCOCKATRICE_GROUP_TESTS=$want_group"
fi

# PCH off: ccache turns base_dir off for any MSVC compile that uses a PCH, so
# those objects never hit across worktrees. Without PCH a branch a few commits off develop hits
# on everything it didn't touch. Default comes from nopch-default (1/0); SLICE_NO_PCH=1 also
# reconfigures an existing PCH build, the default only applies to fresh configures.
nopch_default=$(cat $AGENT_RUNNER_PLANS_DIR/nopch-default 2>/dev/null || echo 0)
pch_flag=""
if [ "${SLICE_NO_PCH:-$nopch_default}" = "1" ]; then
  pch_flag="-DCMAKE_DISABLE_PRECOMPILE_HEADERS=ON"
fi

need_configure=0
if [ "$force_configure" -eq 1 ] || [ ! -f "$wt/build/build.ninja" ] || [ ! -f "$wt/build/CMakeCache.txt" ]; then
  need_configure=1
elif [ "${SLICE_DEBUG_INFO:-0}" != "1" ] && ! grep -q '^COCKATRICE_DEBUG_INFO_LEVEL:STRING=0$' "$wt/build/CMakeCache.txt" 2>/dev/null; then
  need_configure=1
elif [ "${SLICE_DEBUG_INFO:-0}" != "1" ] && ! grep -q '^CMAKE_EXE_LINKER_FLAGS_DEBUG:[A-Z]*=/INCREMENTAL:NO' "$wt/build/CMakeCache.txt" 2>/dev/null; then
  need_configure=1
elif [ "${SLICE_NO_CCACHE:-0}" != "1" ] && [ -f "$ccache_bin" ] && ! grep -q '^USE_CCACHE:BOOL=ON$' "$wt/build/CMakeCache.txt" 2>/dev/null; then
  need_configure=1
elif [ -n "$want_group" ] && ! grep -q "^COCKATRICE_GROUP_TESTS:BOOL=${want_group}$" "$wt/build/CMakeCache.txt" 2>/dev/null; then
  need_configure=1
elif [ "${SLICE_NO_PCH:-}" = "1" ] && ! grep -q '^CMAKE_DISABLE_PRECOMPILE_HEADERS:[A-Z]*=ON$' "$wt/build/CMakeCache.txt" 2>/dev/null; then
  need_configure=1
fi

if [ -n "$slot_override" ]; then
  slot_flag="$slot_override"
else
  slot_flag="--elastic"
fi

mkdir -p "$wt/build"
log="$wt/build/.last-build.log"
cmd_file="$wt/build/.quiet-build-$$.cmd"

cleanup() {
  rm -f "$cmd_file" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

lld_flag=""
lld_bin="C:/Program Files/LLVM/bin/lld-link.exe"
if [ "${SLICE_NO_LLD:-0}" != "1" ] && [ -f "$lld_bin" ]; then
  lld_flag="\"-DCMAKE_LINKER=$lld_bin\""
fi

debug_flag=""
if [ "${SLICE_DEBUG_INFO:-0}" != "1" ]; then
  # CMake's Debug default (/debug /INCREMENTAL) leaves a ~100 MB .ilk and a .pdb per test program.
  # That filled C: again and again. The objects carry no debug info here, so neither file is useful.
  debug_flag="-DCOCKATRICE_DEBUG_INFO_LEVEL=0 -DCMAKE_EXE_LINKER_FLAGS_DEBUG=/INCREMENTAL:NO"
fi

target_args=""
target_desc="default"
if [ ${#targets[@]} -gt 0 ]; then
  target_desc="${targets[*]}"
  target_args="--target"
  for t in "${targets[@]}"; do
    target_args="$target_args $t"
  done
fi

{
  echo "@echo off"
  echo "call \"C:\\Program Files (x86)\\Microsoft Visual Studio\\18\\BuildTools\\VC\\Auxiliary\\Build\\vcvars64.bat\" >nul || exit /b 1"
  echo "set \"PATH=${AGENT_RUNNER_QT_PREFIX_WIN}\\bin;C:\\Program Files\\CMake\\bin;%PATH%\""
  if [ "$need_configure" -eq 1 ]; then
    echo "cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Debug -DCMAKE_PREFIX_PATH=$AGENT_RUNNER_QT_PREFIX -DCMAKE_TOOLCHAIN_FILE=$AGENT_RUNNER_VCPKG_TOOLCHAIN -DVCPKG_INSTALLED_DIR=$AGENT_RUNNER_VCPKG_INSTALLED_DIR -DWITH_CLIENT=0 -DWITH_ORACLE=0 -DWITH_SERVER=1 -DTEST=1 $debug_flag $ccache_flags $lld_flag $group_flag $pch_flag || exit /b 1"
  fi
  echo "cmake --build build -j %BUILD_JOBS% $target_args || exit /b 1"
} > "$cmd_file"

cmd_win=$(cygpath -w "$cmd_file" 2>/dev/null || echo "$cmd_file")

cd "$wt" || exit 2
start_ts=$(date +%s)
bash $AGENT_RUNNER_ROOT/build/build-slot.sh "$slot_flag" cmd.exe //c "$cmd_win" > "$log" 2>&1
rc=$?
elapsed=$(( $(date +%s) - start_ts ))

if [ "$rc" -eq 0 ]; then
  echo "OK (${elapsed}s): ${target_desc}"
  exit 0
fi

echo "FAIL (exit ${rc}, ${elapsed}s): ${target_desc} [log: ${log}]"
# grep -a: MSVC logs carry non-ASCII bytes, and grep would print only "Binary file ... matches".
failed_lines=$(grep -aE '^FAILED:' "$log" 2>/dev/null | tr -d '\r' | sed -E 's/[[:space:]]+cmd\.exe.*//' | head -n 5)
err_lines=$(grep -aE 'error C|error LNK|error:|fatal error|CMake Error|ninja: error|corrupt COFF|undefined reference' "$log" 2>/dev/null | tr -d '\r')
[ -n "$failed_lines" ] && printf '%s\n' "$failed_lines"
if [ -n "$err_lines" ]; then
  # The first errors are usually the cause; the last show how the build ended.
  if [ "$(printf '%s\n' "$err_lines" | wc -l)" -gt 40 ]; then
    printf '%s\n' "$err_lines" | head -n 10
    echo "..."
    printf '%s\n' "$err_lines" | tail -n 30
  else
    printf '%s\n' "$err_lines"
  fi
else
  tail -n 40 "$log" 2>/dev/null | tr -d '\r'
fi
exit "$rc"
