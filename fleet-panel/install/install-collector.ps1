#Requires -Version 5.1
<#
.SYNOPSIS
  Install the fleet-panel collector on Windows (PowerShell 5.1+).
.EXAMPLE
  .\install-collector.ps1 -HubUrl http://100.92.199.41:8765 -NodeId laptop -Token TOKEN `
    -Roots "$env:USERPROFILE\Documents;$env:USERPROFILE\Projects" `
    -Logs "$env:USERPROFILE\Documents\*.log" -Units "" -Scope user
#>
param(
  [Parameter(Mandatory=$true)][string]$HubUrl,
  [Parameter(Mandatory=$true)][string]$NodeId,
  [Parameter(Mandatory=$true)][string]$Token,
  [string]$Role = "agent",
  [string]$Tags = "",
  [string]$Roots = "$env:USERPROFILE\Documents;$env:USERPROFILE\Projects",
  [string]$Logs = "$env:USERPROFILE\Documents\*.log",
  [string]$Units = "",
  [string]$BlotterDb = "",
  [string]$HermesJobs = "",
  [ValidateSet("system","user")][string]$Scope = "user",
  [int]$PollSeconds = 15
)

$ErrorActionPreference = "Stop"
$InstallDir = Join-Path $env:LOCALAPPDATA "fleet-collector"
New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
$Collector = Join-Path $InstallDir "collector.py"
$CmdFile = Join-Path $InstallDir "run-collector.cmd"

Write-Host "==> downloading collector"
Invoke-WebRequest -Uri "$($HubUrl.TrimEnd('/'))/static/collector.py" -OutFile $Collector -UseBasicParsing

if ([string]::IsNullOrWhiteSpace($BlotterDb)) { $BlotterDb = "C:\fleet-panel\blotter.db" }
if ([string]::IsNullOrWhiteSpace($HermesJobs)) { $HermesJobs = "C:\fleet-panel\jobs.json" }

$cmdLines = @(
  '@echo off',
  'set "FLEET_HUB_URL=' + $HubUrl.TrimEnd('/') + '"',
  'set "FLEET_NODE_ID=' + $NodeId + '"',
  'set "FLEET_TOKEN=' + $Token + '"',
  'set "FLEET_SCOPE=' + $Scope + '"',
  'set "FLEET_FILE_ROOTS=' + $Roots + '"',
  'set "FLEET_LOG_FILES=' + $Logs + '"',
  'set "FLEET_ALLOWED_UNITS=' + $Units + '"',
  'set "FLEET_BLOTTER_DB=' + $BlotterDb + '"',
  'set "FLEET_HERMES_JOBS=' + $HermesJobs + '"',
  'set "FLEET_POLL_SECONDS=' + $PollSeconds + '"',
  'python "' + $Collector + '" %*'
)
Set-Content -Path $CmdFile -Value $cmdLines -Encoding ASCII

Write-Host "==> onboarding test"
$env:FLEET_HUB_URL = $HubUrl.TrimEnd('/')
$env:FLEET_NODE_ID = $NodeId
$env:FLEET_TOKEN = $Token
$env:FLEET_SCOPE = $Scope
$env:FLEET_FILE_ROOTS = $Roots
$env:FLEET_LOG_FILES = $Logs
$env:FLEET_ALLOWED_UNITS = $Units
$env:FLEET_BLOTTER_DB = $BlotterDb
$env:FLEET_HERMES_JOBS = $HermesJobs
$env:FLEET_POLL_SECONDS = $PollSeconds
python $Collector --once
if ($LASTEXITCODE -ne 0) {
  Write-Host "error: onboarding test failed. Check the hub URL/token and Tailscale." -ForegroundColor Red
  exit 1
}

$action = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$CmdFile`""
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "FleetCollector-$NodeId" -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "==> installed"
Write-Host "install dir: $InstallDir"
Write-Host "scheduled task: FleetCollector-$NodeId"
Write-Host "Next: refresh the hub and confirm the node shows online."
Write-Host "Note: the task runs when you log on. If the laptop sleeps, the hub will show the node offline until it wakes."