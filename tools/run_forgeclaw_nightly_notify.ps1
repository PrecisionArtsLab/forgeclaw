param(
  [string]$OutputRoot = "",
  [string]$RunLabel = "forgeclaw_3090_manual",
  [string]$VisionModel = "qwen3-vl:32b",
  [string]$OllamaUrl = "http://127.0.0.1:11434",
  [string]$RuntimeProfile = "max_quality",
  [switch]$UpdateReadme = $true
)

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
$VisionConfigPath = Join-Path $Root "src\forgeclaw\vision\_vision_config.json"
$AegisEnvPath = Join-Path (Split-Path -Parent $Root) "Aegis\.env"
$LogDir = Join-Path $Root "logs\manual_runs"
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

if (-not $OutputRoot) {
  $OutputRoot = Join-Path $HOME ".forgeclaw\manual_3090_runs"
}

$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$stdoutPath = Join-Path $LogDir "${RunLabel}_${stamp}.stdout.log"
$stderrPath = Join-Path $LogDir "${RunLabel}_${stamp}.stderr.log"
$statePath = Join-Path $LogDir "${RunLabel}_${stamp}.state.json"

function Read-DotEnvValue {
  param(
    [string]$Path,
    [string]$Name
  )
  if (-not (Test-Path $Path)) {
    return ""
  }
  foreach ($line in Get-Content $Path) {
    if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$') {
      if ($matches[1] -eq $Name) {
        return [string]$matches[2]
      }
    }
  }
  return ""
}

function Send-Ntfy {
  param(
    [string]$Title,
    [string]$Body,
    [string]$Priority = "3",
    [string]$Tags = "robot_face"
  )
  $ntfyUrl = Read-DotEnvValue -Path $AegisEnvPath -Name "ARGUS_NTFY_URL"
  $ntfyTopic = Read-DotEnvValue -Path $AegisEnvPath -Name "ARGUS_NTFY_TOPIC"
  $ntfyToken = Read-DotEnvValue -Path $AegisEnvPath -Name "ARGUS_NTFY_TOKEN"
  if (-not $ntfyUrl) { $ntfyUrl = "https://ntfy.sh" }
  if (-not $ntfyTopic) {
    return @{ ok = $false; error = "ntfy_not_configured" }
  }
  $headers = @{
    "Title" = $Title
    "Priority" = $Priority
    "Tags" = $Tags
  }
  if ($ntfyToken) {
    $headers["Authorization"] = "Bearer $ntfyToken"
  }
  try {
    Invoke-RestMethod -Method Post -Uri ($ntfyUrl.TrimEnd("/") + "/" + $ntfyTopic) -Headers $headers -Body $Body -TimeoutSec 12 | Out-Null
    return @{ ok = $true; topic = $ntfyTopic }
  } catch {
    return @{ ok = $false; error = $_.Exception.Message }
  }
}

$originalConfigExists = Test-Path $VisionConfigPath
$originalConfigRaw = ""
if ($originalConfigExists) {
  $originalConfigRaw = Get-Content $VisionConfigPath -Raw
}
$originalNightlyVisionModel = [string](Get-Item -Path Env:FORGECLAW_NIGHTLY_VISION_MODEL -ErrorAction SilentlyContinue).Value
$originalNightlyOllamaUrl = [string](Get-Item -Path Env:FORGECLAW_NIGHTLY_OLLAMA_URL -ErrorAction SilentlyContinue).Value
$originalNightlyRuntimeProfile = [string](Get-Item -Path Env:FORGECLAW_NIGHTLY_RUNTIME_PROFILE -ErrorAction SilentlyContinue).Value

$pinnedConfig = @{
  primary = "qwen"
  fallback_enabled = $true
  hardware_profile = "manual_3090_pin"
  preferred_pipeline = "qwen"
  runtime_profile = $RuntimeProfile
  preflight_enabled = $true
  preflight_timeout_s = 3.5
  preflight_max_latency_ms = 7000
  preflight_context_floor = 16384
  auto_degrade_on_preflight_fail = $true
  force_ocr_only_on_degrade = $false
  force_ocr_only_mode = $false
  confidence_threshold = 0.50
  max_retries_before_fallback = 2
  min_actionable_elements = 1
  region_first = $false
  capture_scale = 1.0
  log_verbosity = "normal"
  qwen_model = $VisionModel
  qwen_timeout = 120
  qwen_ollama_url = $OllamaUrl
  qwen_model_chain = @()
  qwen_ollama_url_chain = @()
  minicpm_model = "minicpm-v:latest"
  minicpm_timeout = 90
  minicpm_ollama_url = $OllamaUrl
  minicpm_model_chain = @()
  minicpm_ollama_url_chain = @()
  paddle_gpu = $true
  paddle_lang = "en"
}

$summary = $null
$state = @{
  ok = $false
  started_at = (Get-Date).ToUniversalTime().ToString("o")
  run_label = $RunLabel
  vision_model = $VisionModel
  ollama_url = $OllamaUrl
  output_root = $OutputRoot
  stdout_path = $stdoutPath
  stderr_path = $stderrPath
  state_path = $statePath
  readme_updated = $false
  ntfy = @{ ok = $false; skipped = $true }
}

try {
  $env:FORGECLAW_NIGHTLY_VISION_MODEL = $VisionModel
  $env:FORGECLAW_NIGHTLY_OLLAMA_URL = $OllamaUrl
  $env:FORGECLAW_NIGHTLY_RUNTIME_PROFILE = $RuntimeProfile
  $pinnedConfig | ConvertTo-Json -Depth 8 | Set-Content -Path $VisionConfigPath -Encoding UTF8
  Push-Location $Root
  try {
    $cmd = @(
      "powershell",
      "-NoProfile",
      "-ExecutionPolicy", "Bypass",
      "-File", (Join-Path $Root "tools\run_forgeclaw_nightly.ps1"),
      "-OutputRoot", $OutputRoot,
      "-EnsureAegis"
    )
    if ($UpdateReadme) {
      $cmd += "-UpdateReadme"
    }
    $output = & $cmd[0] $cmd[1..($cmd.Length - 1)] 2> $stderrPath
    $exitCode = $LASTEXITCODE
    ($output -join [Environment]::NewLine) | Set-Content -Path $stdoutPath -Encoding UTF8
    $jsonText = ($output -join [Environment]::NewLine).Trim()
    if ($jsonText) {
      try {
        $summary = $jsonText | ConvertFrom-Json -Depth 20
      } catch {
        $summary = $null
      }
    }
    $state.ok = ($exitCode -eq 0)
    $state.exit_code = $exitCode
    if ($summary) {
      $state.run_id = [string]$summary.run_id
      $state.overall_status = [string]$summary.overall_status
      $state.report_dir = Join-Path $OutputRoot ([string]$summary.run_id)
      $state.readme_updated = $true
    }
  } finally {
    Pop-Location
  }
} catch {
  $_ | Out-String | Set-Content -Path $stderrPath -Encoding UTF8
  $state.ok = $false
  $state.error = $_.Exception.Message
} finally {
  if ($null -ne $originalNightlyVisionModel -and $originalNightlyVisionModel -ne "") {
    $env:FORGECLAW_NIGHTLY_VISION_MODEL = $originalNightlyVisionModel
  } else {
    Remove-Item Env:FORGECLAW_NIGHTLY_VISION_MODEL -ErrorAction SilentlyContinue
  }
  if ($null -ne $originalNightlyOllamaUrl -and $originalNightlyOllamaUrl -ne "") {
    $env:FORGECLAW_NIGHTLY_OLLAMA_URL = $originalNightlyOllamaUrl
  } else {
    Remove-Item Env:FORGECLAW_NIGHTLY_OLLAMA_URL -ErrorAction SilentlyContinue
  }
  if ($null -ne $originalNightlyRuntimeProfile -and $originalNightlyRuntimeProfile -ne "") {
    $env:FORGECLAW_NIGHTLY_RUNTIME_PROFILE = $originalNightlyRuntimeProfile
  } else {
    Remove-Item Env:FORGECLAW_NIGHTLY_RUNTIME_PROFILE -ErrorAction SilentlyContinue
  }
  if ($originalConfigExists) {
    $originalConfigRaw | Set-Content -Path $VisionConfigPath -Encoding UTF8
  } else {
    Remove-Item $VisionConfigPath -ErrorAction SilentlyContinue
  }
  $state.finished_at = (Get-Date).ToUniversalTime().ToString("o")
  $title = if ($state.ok) { "ForgeClaw 3090 run finished" } else { "ForgeClaw 3090 run failed" }
  $body = @(
    "Run: $($state.run_label)"
    "Model: $VisionModel"
    "Run ID: $($state.run_id)"
    "Status: $($state.overall_status)"
    "Exit: $($state.exit_code)"
    "Report: $($state.report_dir)"
    "Stdout: $stdoutPath"
    "Stderr: $stderrPath"
  ) -join "`n"
  $state.ntfy = Send-Ntfy -Title $title -Body $body -Priority ($(if ($state.ok) { "3" } else { "4" })) -Tags ($(if ($state.ok) { "white_check_mark" } else { "warning" }))
  $state | ConvertTo-Json -Depth 8 | Set-Content -Path $statePath -Encoding UTF8
}
