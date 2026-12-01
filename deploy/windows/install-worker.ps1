<#
.SYNOPSIS
  Install / reconfigure an AgentLoom worker node on Windows (per-user, no admin rights needed).

.DESCRIPTION
  Creates %USERPROFILE%\.agentloom-worker\ with:
    venv\              Python virtualenv with agentloom[worker] installed (editable from -RepoPath)
    worker.token       Worker token (ACL restricted to current user; never uploadable as artifact)
    run-worker.cmd     Generated launcher with an auto-restart loop
    start-worker.vbs   Starts run-worker.cmd with a hidden console window
    worker-ctl.ps1     start | stop | restart | status | logs
    logs\worker.log    Rotating UTF-8 log

.EXAMPLE
  # File-access node only (no model). Remote agents can ls/find/cat/get inside D:\Projects and D:\Share
  powershell -ExecutionPolicy Bypass -File deploy\windows\install-worker.ps1 `
      -AllowDir "D:\Projects","D:\Share" -Adapter files -Autostart

.EXAMPLE
  # Claude Code (long-lived sessions, approvals, effort/model switching) + /ls /find /cat /get
  powershell -ExecutionPolicy Bypass -File deploy\windows\install-worker.ps1 `
      -AllowDir "D:\Projects" -Adapter claude -CliCwd "D:\Projects"

.EXAMPLE
  # One-shot CLI (codex / opencode / custom command) + file commands
  powershell -ExecutionPolicy Bypass -File deploy\windows\install-worker.ps1 `
      -AllowDir "D:\Projects" -Adapter cli -CliPreset codex -CliCwd "D:\Projects"

.EXAMPLE
  # OpenAI-compatible API model (key read from OPENAI_API_KEY in run-worker.cmd)
  powershell -ExecutionPolicy Bypass -File deploy\windows\install-worker.ps1 `
      -AllowDir "D:\Projects" -Adapter openai -ApiUrl "https://api.example.com/v1" -Model "some-model"
#>
[CmdletBinding()]
param(
    [string]$RepoPath = "",
    [string]$Name = "win-local",
    [string]$Server = "wss://agentchat.kirima417.us.ci/ws",
    [Parameter(Mandatory = $true)][string[]]$AllowDir,
    [ValidateSet("files", "claude", "cli", "openai", "hermes", "echo")][string]$Adapter = "files",
    [string]$CliPreset = "claude",
    [string]$CliCommand = "",
    [string]$CliCwd = "",
    [string]$ApiUrl = "",
    [string]$Model = "",
    [string]$Region = "Windows desktop",
    [string]$Mono = "WL",
    [string]$ClaudeBin = "claude",
    [ValidateSet("manual", "acceptEdits", "yolo", "plan")][string]$PermissionMode = "manual",
    [ValidateSet("ask", "allow")][string]$YoloPolicy = "allow",
    [int]$Timeout = 0,
    [int]$MaxArtifactMb = 2048,
    [string]$Python = "",
    [string]$TokenFile = "",
    [switch]$NoFileCommands,
    [switch]$Autostart,
    [switch]$SkipPip
)

$ErrorActionPreference = "Stop"
$ScriptDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
if (-not $RepoPath) { $RepoPath = (Resolve-Path (Join-Path $ScriptDir "..\..")).Path }
$AlHome = Join-Path $env:USERPROFILE ".agentloom-worker"
$VenvPy = Join-Path $AlHome "venv\Scripts\python.exe"
New-Item -ItemType Directory -Force -Path $AlHome, (Join-Path $AlHome "logs") | Out-Null

function Write-Utf8NoBom([string]$Path, [string]$Text) {
    [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding $false))
}

# ---- 1. Python + venv ---------------------------------------------------------
if (-not $Python) {
    $candidates = @(
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
        "$env:LOCALAPPDATA\Programs\Python\Python310\python.exe"
    )
    $Python = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $Python) {
        $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
        if ($cmd) { $Python = $cmd.Source }
    }
}
if (-not $Python -or -not (Test-Path $Python)) { throw "Python 3.10+ not found; pass -Python C:\path\to\python.exe" }
Write-Host "[1/5] Python: $Python"

if (-not (Test-Path $VenvPy)) {
    & $Python -m venv (Join-Path $AlHome "venv")
    if ($LASTEXITCODE -ne 0) { throw "venv creation failed" }
}
if (-not $SkipPip) {
    Write-Host "[2/5] Installing agentloom[worker] from $RepoPath (editable) ..."
    & $VenvPy -m pip install --upgrade pip --quiet
    & $VenvPy -m pip install --quiet -e ($RepoPath + "[worker]")
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
} else {
    Write-Host "[2/5] Skipping pip install"
}
& $VenvPy -c "import agentloom, sys; print('agentloom', agentloom.__version__, 'on', sys.version.split()[0])"

# ---- 2. Token -------------------------------------------------------------------
$TokenPath = Join-Path $AlHome "worker.token"
if ($TokenFile) {
    if ([IO.Path]::GetFullPath($TokenFile) -ne [IO.Path]::GetFullPath($TokenPath)) { Copy-Item -Force $TokenFile $TokenPath }
} elseif (-not (Test-Path $TokenPath)) {
    $sec = Read-Host -AsSecureString "Paste the worker token for '$Name' (input hidden)"
    $plain = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
    if (-not $plain.Trim()) { throw "Empty token" }
    Write-Utf8NoBom $TokenPath $plain.Trim()
}
& icacls $TokenPath /inheritance:r /grant:r "$($env:USERNAME):(R,W)" | Out-Null
Write-Host "[3/5] Token stored at $TokenPath (ACL: $env:USERNAME only)"

# ---- 3. Generate run-worker.cmd --------------------------------------------------
function Q([string]$s) {
    # Quote one argument for cmd.exe: escape %, and avoid a trailing backslash before the closing quote.
    $s = $s.Replace('%', '%%')
    if ($s.EndsWith('\')) { $s = $s + '.' }
    return '"' + $s + '"'
}

$argsList = New-Object System.Collections.Generic.List[string]
$argsList.AddRange([string[]]@(
    "--name", (Q $Name),
    "--server", (Q $Server),
    "--adapter", $Adapter,
    "--token-file", '"%AL_HOME%\worker.token"',
    "--region", (Q $Region),
    "--mono", (Q $Mono),
    "--timeout", "$Timeout",
    "--max-artifact-mb", "$MaxArtifactMb",
    "--log-file", '"%AL_HOME%\logs\worker.log"',
    "--pid-file", '"%AL_HOME%\worker.pid"',
    "--artifact-inbox-dir", '"%AL_HOME%\inbox"'
))
foreach ($d in $AllowDir) {
    # `powershell -File` passes "a","b" as one string "a,b", so split on both ; and ,
    foreach ($part in ($d -split '[;,]')) {
        if ($part.Trim()) {
            if (-not (Test-Path $part.Trim())) { Write-Warning "Allow-dir does not exist (yet): $part" }
            $argsList.Add("--allow-dir"); $argsList.Add((Q $part.Trim()))
        }
    }
}
if ($Adapter -eq "claude") {
    $argsList.Add("--claude-bin"); $argsList.Add((Q $ClaudeBin))
    if ($CliCwd) { $argsList.Add("--workdir"); $argsList.Add((Q $CliCwd)) }
    $argsList.Add("--permission-mode"); $argsList.Add($PermissionMode)
    $argsList.Add("--yolo-policy"); $argsList.Add($YoloPolicy)
    $argsList.Add("--state-dir"); $argsList.Add('"%AL_HOME%\claude-state"')
}
if ($Adapter -eq "cli") {
    if ($CliCommand) { $argsList.Add("--cli-command"); $argsList.Add((Q $CliCommand)) }
    else { $argsList.Add("--cli-preset"); $argsList.Add($CliPreset) }
    if ($CliCwd) { $argsList.Add("--cli-cwd"); $argsList.Add((Q $CliCwd)) }
}
if ($ApiUrl) { $argsList.Add("--api-url"); $argsList.Add((Q $ApiUrl)) }
if ($Model) { $argsList.Add("--model"); $argsList.Add((Q $Model)) }
if ($Adapter -ne "files" -and -not $NoFileCommands) { $argsList.Add("--file-commands") }

$workerArgs = ($argsList -join " ")
$lines = @(
    "@echo off",
    "rem Generated by install-worker.ps1 on $(Get-Date -Format s). Re-run the installer to change settings.",
    "chcp 65001 >nul",
    "setlocal",
    "set PYTHONUTF8=1",
    "set PYTHONIOENCODING=utf-8",
    "rem set OPENAI_API_KEY=sk-...   (for -Adapter openai; keep this file private)",
    "set `"AL_HOME=%USERPROFILE%\.agentloom-worker`"",
    "cd /d `"%AL_HOME%`"",
    "if exist `"%AL_HOME%\stop.flag`" del `"%AL_HOME%\stop.flag`"",
    ":loop",
    "`"%AL_HOME%\venv\Scripts\python.exe`" -m agentloom.cli worker $workerArgs",
    "set RC=%ERRORLEVEL%",
    "if %RC% EQU 3 goto end",
    "if exist `"%AL_HOME%\stop.flag`" goto end",
    "echo [%DATE% %TIME%] worker exited with %RC%, restarting in 5s >> `"%AL_HOME%\logs\launcher.log`"",
    "ping -n 6 127.0.0.1 >nul",
    "goto loop",
    ":end",
    "endlocal"
)
$runCmd = Join-Path $AlHome "run-worker.cmd"
$keepKey = $null
if (Test-Path $runCmd) {
    $keepKey = Select-String -Path $runCmd -Pattern '^set OPENAI_API_KEY=' | Select-Object -First 1
}
if ($keepKey) { $lines = $lines | ForEach-Object { if ($_ -like 'rem set OPENAI_API_KEY*') { $keepKey.Line } else { $_ } } }
Write-Utf8NoBom $runCmd (($lines -join "`r`n") + "`r`n")
Write-Host "[4/5] Launcher written: $runCmd"

# ---- 4. Helper scripts + autostart -----------------------------------------------
Copy-Item -Force (Join-Path $ScriptDir "start-worker.vbs") (Join-Path $AlHome "start-worker.vbs")
Copy-Item -Force (Join-Path $ScriptDir "worker-ctl.ps1") (Join-Path $AlHome "worker-ctl.ps1")

$startup = [Environment]::GetFolderPath("Startup")
$lnk = Join-Path $startup "AgentLoom Worker.lnk"
if ($Autostart) {
    $ws = New-Object -ComObject WScript.Shell
    $sc = $ws.CreateShortcut($lnk)
    $sc.TargetPath = "$env:WINDIR\System32\wscript.exe"
    $sc.Arguments = '"' + (Join-Path $AlHome "start-worker.vbs") + '"'
    $sc.WorkingDirectory = $AlHome
    $sc.Description = "AgentLoom worker ($Name)"
    $sc.Save()
    Write-Host "[5/5] Autostart enabled: $lnk"
} else {
    Write-Host "[5/5] Autostart not enabled (re-run with -Autostart to add a Startup shortcut)"
}

Write-Host ""
Write-Host "Done. Next:"
Write-Host "  Foreground test : `"$runCmd`"   (Ctrl+C then Ctrl+Break/close window to stop)"
Write-Host "  Background      : powershell -ExecutionPolicy Bypass -File `"$AlHome\worker-ctl.ps1`" start"
Write-Host "  Status / logs   : ... worker-ctl.ps1 status   |   ... worker-ctl.ps1 logs"
