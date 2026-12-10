<#
.SYNOPSIS
  Start the telemetry forwarder automatically when this user logs on to Windows.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File tools\install_forwarder_task.ps1
  powershell -ExecutionPolicy Bypass -File tools\install_forwarder_task.ps1 -Uninstall

.NOTES
  Runs as the logged-on user (UFAMeasy's telemetry lives in that user's profile).
  Status:  Get-ScheduledTask -TaskName "UFAMeasy Forwarder" | Get-ScheduledTaskInfo
  Log:     %USERPROFILE%\.ufameasy\logs\forwarder.log
#>
param([switch]$Uninstall)

$ErrorActionPreference = "Stop"
$taskName = "UFAMeasy Forwarder"

if ($Uninstall) {
    Stop-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue
    Write-Host "Removed scheduled task '$taskName'."
    return
}

$runner = Join-Path $PSScriptRoot "run_forwarder.ps1"
$envFile = Join-Path $PSScriptRoot "forwarder.env"
if (-not (Test-Path -LiteralPath $envFile)) {
    throw "Create $envFile first (copy tools\forwarder.env.example and fill it in)."
}

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$runner`"" `
    -WorkingDirectory (Split-Path -Parent $PSScriptRoot)
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
    -Description "Sends UFAMeasy telemetry to the UFAMeasy Machine Server" -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Write-Host "Installed and started '$taskName'. Log: $env:USERPROFILE\.ufameasy\logs\forwarder.log"
