param(
  [string]$OutputRoot = "",
  [switch]$UpdateReadme,
  [switch]$EnsureAegis = $true
)

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
if (-not $OutputRoot) {
  $OutputRoot = Join-Path $HOME ".forgeclaw\nightly"
}

function Test-AegisHealth {
  param(
    [string]$BaseUrl = "http://127.0.0.1:5221",
    [int]$TimeoutSeconds = 5
  )
  try {
    $resp = Invoke-RestMethod -Uri ($BaseUrl.TrimEnd("/") + "/health") -TimeoutSec $TimeoutSeconds -Method Get
    return ($null -ne $resp -and [string]$resp.app -eq "aegis" -and [string]$resp.status -eq "ok")
  } catch {
    return $false
  }
}

function Ensure-AegisReady {
  param(
    [string]$RepoRoot
  )
  if (Test-AegisHealth) {
    return
  }
  $restartScript = Join-Path $RepoRoot "..\Aegis\tools\restart_aegis_secure.ps1"
  $restartScript = [System.IO.Path]::GetFullPath($restartScript)
  if (-not (Test-Path $restartScript)) {
    throw "aegis_restart_script_missing:$restartScript"
  }
  $pwsh = Join-Path $env:WINDIR "System32\WindowsPowerShell\v1.0\powershell.exe"
  if (-not (Test-Path $pwsh)) {
    $pwsh = "powershell.exe"
  }
  & $pwsh -NoProfile -ExecutionPolicy Bypass -File $restartScript
  if ($LASTEXITCODE -ne 0) {
    throw "aegis_restart_failed:$LASTEXITCODE"
  }
  $deadline = (Get-Date).AddMinutes(3)
  do {
    if (Test-AegisHealth -TimeoutSeconds 8) {
      Start-Sleep -Seconds 5
      return
    }
    Start-Sleep -Seconds 4
  } while ((Get-Date) -lt $deadline)
  throw "aegis_health_timeout_after_restart"
}

function Test-LocalPort([int]$Port) {
  try {
    $client = [Net.Sockets.TcpClient]::new()
    $pending = $client.ConnectAsync("127.0.0.1", $Port)
    if (-not $pending.Wait(1200)) { $client.Dispose(); return $false }
    $ok = $client.Connected
    $client.Dispose()
    return $ok
  } catch { return $false }
}

function Ensure-VMReady {
  param([string]$RepoRoot)
  if ((Test-LocalPort 5902) -and (Test-LocalPort 6080)) { return $true }
  $watchdog = [IO.Path]::GetFullPath((Join-Path $RepoRoot "..\Aegis\tools\aegis_vm_watchdog.ps1"))
  if (-not (Test-Path -LiteralPath $watchdog)) { return $false }
  $pwsh = Join-Path $env:WINDIR "System32\WindowsPowerShell\v1.0\powershell.exe"
  & $pwsh -NoProfile -ExecutionPolicy Bypass -File $watchdog -Once
  $deadline = (Get-Date).AddMinutes(3)
  do {
    if ((Test-LocalPort 5902) -and (Test-LocalPort 6080)) { return $true }
    Start-Sleep -Seconds 5
  } while ((Get-Date) -lt $deadline)
  return $false
}

$py = Get-Command py -ErrorAction SilentlyContinue
if ($py) {
  $cmd = @("py", "-3", "tools/forgeclaw_nightly_runner.py", "--output-root", $OutputRoot)
} else {
  $cmd = @("python", "tools/forgeclaw_nightly_runner.py", "--output-root", $OutputRoot)
}
if ($UpdateReadme) {
  $cmd += "--update-readme"
}

Push-Location $Root
try {
  $ocr97Src = [IO.Path]::GetFullPath((Join-Path $Root "..\ocr97\src"))
  $forgeClawSrc = Join-Path $Root "src"
  $env:PYTHONPATH = "$forgeClawSrc;$ocr97Src" + $(if ($env:PYTHONPATH) { ";$env:PYTHONPATH" } else { "" })
  if ($EnsureAegis) {
    Ensure-AegisReady -RepoRoot $Root
    $env:FORGECLAW_VM_BRINGUP_OK = if (Ensure-VMReady -RepoRoot $Root) { "1" } else { "0" }
  }
  & $cmd[0] $cmd[1..($cmd.Length - 1)]
  exit $LASTEXITCODE
} finally {
  Pop-Location
}
