<#
.SYNOPSIS
  Run tools/forwarder.py with settings from tools/forwarder.env, restarting it if it stops.

.DESCRIPTION
  Used by install_forwarder_task.ps1 (starts at Windows logon), or run by hand:
      powershell -ExecutionPolicy Bypass -File tools\run_forwarder.ps1
  Output goes to %USERPROFILE%\.ufameasy\logs\forwarder.log
#>
param([string]$EnvFile = (Join-Path $PSScriptRoot "forwarder.env"))

$ErrorActionPreference = "Stop"
if (-not (Test-Path -LiteralPath $EnvFile)) {
    throw "Settings file not found: $EnvFile (copy tools\forwarder.env.example to tools\forwarder.env)"
}

# Load KEY=VALUE lines into this process's environment.
foreach ($line in Get-Content -LiteralPath $EnvFile) {
    $text = $line.Trim()
    if (-not $text -or $text.StartsWith("#") -or -not $text.Contains("=")) { continue }
    $name, $value = $text.Split("=", 2)
    $value = $value.Trim()
    if ($value.StartsWith("~")) { $value = Join-Path $env:USERPROFILE $value.Substring(1).TrimStart("/", "\") }
    Set-Item -Path "Env:$($name.Trim())" -Value $value
}
foreach ($required in "CLOUD_URL", "API_KEY", "DEVICE_ID") {
    if (-not (Get-Item -Path "Env:$required" -ErrorAction SilentlyContinue).Value) {
        throw "$required is empty in $EnvFile"
    }
}
$python = if ($env:PYTHON) { $env:PYTHON } else { "python" }
$forwarder = Join-Path $PSScriptRoot "forwarder.py"
$logDir = Join-Path $env:USERPROFILE ".ufameasy\logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$log = Join-Path $logDir "forwarder.log"

while ($true) {
    # Keep the log bounded (~5 MB).
    if ((Test-Path $log) -and (Get-Item $log).Length -gt 5MB) { Move-Item -Force $log "$log.old" }
    Add-Content -Path $log -Value "$(Get-Date -Format s) starting forwarder for $env:DEVICE_ID -> $env:CLOUD_URL"
    & $python $forwarder *>> $log
    Add-Content -Path $log -Value "$(Get-Date -Format s) forwarder exited (code $LASTEXITCODE); restarting in 10 s"
    Start-Sleep -Seconds 10
}
