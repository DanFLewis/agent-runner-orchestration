# Source from shell scripts:  . "<path>/config.sh"   Exports AGENT_RUNNER_ROOT and AGENT_RUNNER_<KEY> for every config.json key
# (AGENT_RUNNER_PLANS_DIR, AGENT_RUNNER_COCKATRICE_REPO, AGENT_RUNNER_QT_PREFIX, AGENT_RUNNER_REPO_MAIN, ...). Honors $AGENT_RUNNER_CONFIG.
_ar_here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
_ar_py=python; command -v python >/dev/null 2>&1 || _ar_py=python3
eval "$("$_ar_py" "$_ar_here/config.py" --shell | tr -d '\r')"
unset _ar_here _ar_py
