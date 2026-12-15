# Session Scribe launcher: starts whatever isn't running yet, in order.
#   1. Docker Desktop (and waits for its engine)
#   2. Craig (docker compose up -d in CRAIG_DIR)
#   3. The Session Scribe script (start-scribe.bat), unless it's already running
# Safe to run any time; things that are already running are left alone.
# -AtLogin: used by the startup shortcut. Closes on its own when done, without pausing.
param([switch]$AtLogin)

$ErrorActionPreference = 'Continue'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$Host.UI.RawUI.WindowTitle = 'Session Scribe launcher'

function Say($msg, $color = 'Gray') { Write-Host $msg -ForegroundColor $color }
function Done-Ok($msg) {
    Say $msg Green
    if (-not $AtLogin) { Start-Sleep -Seconds 4 }
    exit 0
}
function Fail($msg) {
    Say ''
    Say $msg Red
    Say ''
    Read-Host 'Press Enter to close' | Out-Null
    exit 1
}

# ---- settings (.env next to this file; made from .env.example if missing) ----
$envFile = Join-Path $here '.env'
if (-not (Test-Path $envFile)) {
    Copy-Item (Join-Path $here '.env.example') $envFile
    Say 'Made .env from .env.example.'
}
$cfg = @{}
foreach ($line in Get-Content $envFile) {
    if ($line -match '^\s*([A-Z_]+)\s*=\s*(.*?)\s*$') { $cfg[$matches[1]] = $matches[2].Trim([char[]]@('"', "'")) }
}
$craigDir = if ($cfg['CRAIG_DIR']) { $cfg['CRAIG_DIR'] } else { Join-Path $HOME 'craig' }
$workDir = if ($cfg['WORK_DIR']) { $cfg['WORK_DIR'] } else { Join-Path $HOME 'session-scribe-work' }

# ---- 1. Docker ----
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Fail "Docker isn't installed. Install Docker Desktop (setup guide, Step 4), then try again."
}
function Docker-Ready { & docker info *> $null; return ($LASTEXITCODE -eq 0) }

if (Docker-Ready) {
    Say 'Docker is running.' DarkGray
} else {
    Say 'Starting Docker Desktop...'
    $exe = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
    if (Test-Path $exe) { Start-Process $exe } else { Say "Couldn't find Docker Desktop at $exe. Open it yourself; this will keep waiting." Yellow }
    $waited = 0
    while (-not (Docker-Ready)) {
        if ($waited -ge 300) { Fail "Docker didn't finish starting after 5 minutes. Open Docker Desktop and check for an error, or restart the laptop." }
        Start-Sleep -Seconds 5
        $waited += 5
    }
    Say 'Docker is running.' DarkGray
}

# ---- 2. Craig ----
if (-not (Test-Path (Join-Path $craigDir 'docker-compose.yml'))) {
    Fail "Couldn't find Craig in $craigDir. Check CRAIG_DIR in $envFile."
}
Say 'Starting Craig...'
Push-Location $craigDir
& docker compose up -d
$code = $LASTEXITCODE
Pop-Location
if ($code -ne 0) { Fail "Craig didn't start (see the messages above)." }
Say 'Craig is running.' DarkGray

# ---- 3. The Session Scribe script ----
$lock = Join-Path $workDir 'scribe.lock'
function Scribe-Running {
    if (-not (Test-Path $lock)) { return $false }
    try {
        # The running script keeps this file open, so opening it exclusively fails while it runs.
        $f = [System.IO.File]::Open($lock, 'Open', 'ReadWrite', 'None')
        $f.Close()
        return $false
    } catch { return $true }
}

if (Scribe-Running) { Done-Ok 'Everything is running. The script was already on.' }

$firstRun = -not (Test-Path (Join-Path $here '.venv'))
if ($firstRun) { Say 'Starting the script. The first time, it sets up Python, which takes a few minutes...' }
else { Say 'Starting the script...' }
Start-Process -FilePath (Join-Path $here 'start-scribe.bat') -WorkingDirectory $here -WindowStyle Minimized

$limit = if ($firstRun) { 600 } else { 45 }
$waited = 0
while (-not (Scribe-Running)) {
    if ($waited -ge $limit) {
        Fail "The script didn't start. Open the minimized Session Scribe window on the taskbar to see why, or check $workDir\scribe.log."
    }
    Start-Sleep -Seconds 3
    $waited += 3
}
Done-Ok 'Everything is running. You can close this window.'
