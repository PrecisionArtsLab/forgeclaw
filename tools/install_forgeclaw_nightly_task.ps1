param(
  [string]$TaskName = "ForgeClawNightlyEdgeCases",
  [string]$StartTime = "03:45",
  [string]$OutputRoot = ""
)

$ErrorActionPreference = "Stop"

$ScriptPath = $PSCommandPath
$Root = Split-Path -Parent (Split-Path -Parent $ScriptPath)
$RunnerScript = Join-Path $Root "tools\run_forgeclaw_nightly.ps1"
if (-not (Test-Path $RunnerScript)) {
  throw "runner_script_missing:$RunnerScript"
}
if (-not $OutputRoot) {
  $OutputRoot = Join-Path $HOME ".forgeclaw\nightly"
}

$reportDir = Split-Path -Parent $OutputRoot
if ($reportDir -and -not (Test-Path $reportDir)) {
  New-Item -ItemType Directory -Force -Path $reportDir | Out-Null
}

$timeParts = $StartTime.Split(":")
if ($timeParts.Count -ne 2) {
  throw "invalid_start_time:$StartTime"
}
$hour = [int]$timeParts[0]
$minute = [int]$timeParts[1]
$triggerAt = Get-Date -Hour $hour -Minute $minute -Second 0

$powerShellExe = Join-Path $env:WINDIR "System32\WindowsPowerShell\v1.0\powershell.exe"
if (-not (Test-Path $powerShellExe)) {
  $powerShellExe = "powershell.exe"
}
$argument = "-NoProfile -ExecutionPolicy Bypass -File `"$RunnerScript`" -OutputRoot `"$OutputRoot`" -UpdateReadme -EnsureAegis"
$action = New-ScheduledTaskAction -Execute $powerShellExe -Argument $argument -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -Daily -At $triggerAt
$currentUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $currentUser -LogonType S4U -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -StartWhenAvailable -WakeToRun -ExecutionTimeLimit (New-TimeSpan -Hours 6) -MultipleInstances IgnoreNew -RestartCount 2 -RestartInterval (New-TimeSpan -Minutes 15)
$task = New-ScheduledTask -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description "ForgeClaw nightly benchmark, VM acceptance lane, Aegis auto-bringup, and README status refresh."

Register-ScheduledTask -TaskName $TaskName -InputObject $task -Force | Out-Null

[pscustomobject]@{
  ok = $true
  task_name = $TaskName
  start_time = $StartTime
  output_root = $OutputRoot
  run_as = $currentUser
  logon_type = "S4U"
  run_level = "Highest"
  runner_script = $RunnerScript
} | ConvertTo-Json -Depth 6
