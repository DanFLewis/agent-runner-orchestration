# Waits for the given runner PID to exit (overnight-stop set), then relaunches it detached.
param([int]$RunnerPid)
Wait-Process -Id $RunnerPid -ErrorAction SilentlyContinue
$cfgPy = Join-Path $PSScriptRoot '..\config.py'
function Get-AgentCfg([string]$k) { (& python $cfgPy --get $k | Out-String).Trim().Replace('/', '\') }
$d = Get-AgentCfg 'plans_dir'
$runner = (Join-Path $PSScriptRoot '..\runners\desktop-runner.py')
if (Test-Path "$d\overnight-stop") {
    Remove-Item "$d\overnight-stop"
    Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine = "cmd /c python -u $runner --backend claude --shared-state >> $d\logs\overnight-runner-console.log 2>&1"
        CurrentDirectory = $d
    } | Out-Null
    "$(Get-Date -Format s) relaunched" | Add-Content "$d\logs\relaunch.log"
}
