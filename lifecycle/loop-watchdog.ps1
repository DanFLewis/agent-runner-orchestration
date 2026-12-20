param([switch]$Force)
# No-model watchdog for the Cockatrice slice loop. Alerts when all activity signals are older than 30 min,
# or when a build/web slot stays held 60+ min with no plan/PR progress (hung build or dead slot).
$ErrorActionPreference = 'Continue'
$cfgPy = Join-Path $PSScriptRoot '..\config.py'
function Get-AgentCfg([string]$k) { (& python $cfgPy --get $k | Out-String).Trim().Replace('/', '\') }
$base       = Get-AgentCfg 'plans_dir'
$wiki       = Get-AgentCfg 'wiki_dir'
$repoMain   = (& python $cfgPy --get repo_main | Out-String).Trim()
$repoWeb    = (& python $cfgPy --get repo_web | Out-String).Trim()
$log        = Join-Path $base 'watchdog.log'
$state      = Join-Path $base 'watchdog.state'
$pause      = Join-Path $base 'watchdog.pause'
$limit      = 30
$stuckLimit = 60
$now        = Get-Date
function Stamp { (Get-Date).ToString('yyyy-MM-dd HH:mm:ss') }
function Add-Log($m) {
  Add-Content -Path $log -Value ("{0} {1}" -f (Stamp), $m)
  $lines = Get-Content $log
  if ($lines.Count -gt 500) { $lines | Select-Object -Last 400 | Set-Content $log }
}
function Age($t) { if ($t) { [math]::Round(($now - $t).TotalMinutes) } else { 9999 } }

# 1. plan-log / Still-Manual activity: plan-log* files, plus wiki Plan.md and Still-Manual.md
$t1 = $null
$cands = @(Get-ChildItem $base -Filter 'plan-log*' -File -ErrorAction SilentlyContinue | Where-Object { $_.Name -ne 'plan-log.sh' -and $_.Name -ne 'plan-log.lock' })
foreach ($wf in @('Plan.md', 'Still-Manual.md')) {
  $p = Join-Path $wiki $wf
  if (Test-Path $p) { $cands += Get-Item $p }
}
foreach ($c in $cands) { if (-not $t1 -or $c.LastWriteTime -gt $t1) { $t1 = $c.LastWriteTime } }

# 2. build-slots & web-slots held (track newest and oldest held slot)
$t2Newest = $null
$t2Oldest = $null
foreach ($slotRoot in @('build-slots', 'web-slots')) {
  foreach ($d in @(Get-ChildItem (Join-Path $base $slotRoot) -Directory -Filter 'slot*' -ErrorAction SilentlyContinue)) {
    $f = Join-Path $d.FullName 'since'
    $t = if (Test-Path $f) { (Get-Item $f).LastWriteTime } else { $d.LastWriteTime }
    if (-not $t2Newest -or $t -gt $t2Newest) { $t2Newest = $t }
    if (-not $t2Oldest -or $t -lt $t2Oldest) { $t2Oldest = $t }
  }
}
$held = [bool]$t2Newest

# 3. newest PR (server or webatrice)
$t3 = $null
foreach ($repo in @($repoMain, $repoWeb)) {
  try {
    $j = & gh pr list -R $repo --state all --limit 1 --json createdAt 2>$null | ConvertFrom-Json
    if ($j) {
      $dt = ([datetime]$j[0].createdAt).ToLocalTime()
      if (-not $t3 -or $dt -gt $t3) { $t3 = $dt }
    }
  } catch {}
}

$a1 = Age $t1
$a2 = if ($held) { Age $t2Newest } else { 9999 }
$a2Oldest = if ($held) { Age $t2Oldest } else { 0 }
$a3 = Age $t3
$summary = "planlog=${a1}m slot=$(if($held){"${a2}m(max=${a2Oldest}m)"}else{'none'}) pr=${a3}m"
$idle = ($a1 -gt $limit) -and ($a2 -gt $limit) -and ($a3 -gt $limit) -and (-not $held)
$stuckSlot = $held -and ($a2Oldest -gt $stuckLimit) -and ($a1 -gt $limit) -and ($a3 -gt $limit)

if (($idle -or $stuckSlot -or $Force) -and -not (Test-Path $pause)) {
  $last = $null
  if (Test-Path $state) { try { $last = [datetime](Get-Content $state -Raw).Trim() } catch {} }
  if (-not $Force -and $last -and ($now - $last).TotalMinutes -lt 60) {
    Add-Log "idle (alert suppressed, last alert $($last.ToString('HH:mm'))) $summary"; return
  }
  $msg = if ($stuckSlot) {
    "Cockatrice slot held ${a2Oldest}+ min with no plan/PR progress: check for hung build or dead slot"
  } else {
    'Cockatrice loop idle 30+ min: check the rules session'
  }
  try {
    [void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
    [void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $xml.LoadXml("<toast><visual><binding template=""ToastText02""><text id=""1"">Cockatrice watchdog</text><text id=""2"">$msg</text></binding></visual></toast>")
    $appId = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show((New-Object Windows.UI.Notifications.ToastNotification $xml))
    $toast = 'toast sent'
  } catch { $toast = "toast failed: $($_.Exception.Message)" }
  Set-Content $state (Get-Date).ToString('o')
  Add-Log ("ALERT{0} {1}; {2}" -f $(if($Force){' (forced)'}elseif($stuckSlot){' (stuck slot)'}else{''}), $summary, $toast)
} elseif ($idle -or $stuckSlot) {
  Add-Log "idle/stuck but paused $summary"
} else {
  Add-Log "ok $summary"
}
