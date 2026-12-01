<#
.SYNOPSIS
  Control the background AgentLoom worker:  start | stop | restart | status | logs
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File "$env:USERPROFILE\.agentloom-worker\worker-ctl.ps1" status
#>
param([ValidateSet("start", "stop", "restart", "status", "logs")][string]$Action = "status")

$ErrorActionPreference = "Stop"
$AlHome = Join-Path $env:USERPROFILE ".agentloom-worker"
$PidFile = Join-Path $AlHome "worker.pid"
$StopFlag = Join-Path $AlHome "stop.flag"
$LogFile = Join-Path $AlHome "logs\worker.log"

function Get-WorkerProcess {
    if (-not (Test-Path $PidFile)) { return $null }
    $wpid = 0
    if (-not [int]::TryParse((Get-Content $PidFile -Raw).Trim(), [ref]$wpid)) { return $null }
    $p = Get-Process -Id $wpid -ErrorAction SilentlyContinue
    if ($p -and $p.ProcessName -like "python*") { return $p }
    return $null
}

function Get-LauncherProcesses {
    Get-CimInstance Win32_Process -Filter "Name='cmd.exe'" |
        Where-Object { $_.CommandLine -like "*\.agentloom-worker\run-worker.cmd*" }
}

function Start-Worker {
    if (Get-WorkerProcess) { Write-Host "Already running (pid $((Get-WorkerProcess).Id))."; return }
    if (Test-Path $StopFlag) { Remove-Item -Force $StopFlag }
    Start-Process -FilePath "$env:WINDIR\System32\wscript.exe" -ArgumentList ('"' + (Join-Path $AlHome "start-worker.vbs") + '"')
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 500
        $p = Get-WorkerProcess
        if ($p) { Write-Host "Started (pid $($p.Id)). Log: $LogFile"; return }
    }
    Write-Warning "Worker did not report a PID within 10s; check $LogFile and logs\launcher.log"
}

function Stop-Worker {
    New-Item -ItemType File -Force -Path $StopFlag | Out-Null   # tells the launcher loop not to restart
    $p = Get-WorkerProcess
    if ($p) {
        # /T also kills CLI children (claude/node) spawned by the worker
        & taskkill /F /T /PID $p.Id | Out-Null
        Write-Host "Stopped worker pid $($p.Id)."
    } else {
        Write-Host "Worker not running."
    }
    Start-Sleep -Seconds 1
    foreach ($l in Get-LauncherProcesses) { Stop-Process -Id $l.ProcessId -Force -ErrorAction SilentlyContinue }
    if (Test-Path $PidFile) { Remove-Item -Force $PidFile -ErrorAction SilentlyContinue }
}

switch ($Action) {
    "start" { Start-Worker }
    "stop" { Stop-Worker }
    "restart" { Stop-Worker; Start-Sleep -Seconds 1; Start-Worker }
    "status" {
        $p = Get-WorkerProcess
        if ($p) { Write-Host "RUNNING pid=$($p.Id) since $($p.StartTime)" } else { Write-Host "STOPPED" }
        if (Test-Path $LogFile) { Write-Host "--- last log lines ---"; Get-Content $LogFile -Tail 8 -Encoding UTF8 }
    }
    "logs" { if (Test-Path $LogFile) { Get-Content $LogFile -Tail 50 -Wait -Encoding UTF8 } else { Write-Host "No log yet: $LogFile" } }
}
