# Session Scribe tray icon: runs the script with no window and puts the Session Scribe icon in
# the notification area (the tray, by the clock). launch.ps1 starts this hidden; you don't need
# to run it yourself.
#
# Right-click the icon for: Show log, Open web page, Update, Restart script, Quit.
# Double-click it to show the log. If the script stops on its own, the icon says so and
# restarts it a minute later.

param([switch]$Updated)

$ErrorActionPreference = 'Continue'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

# Only one tray icon at a time.
$created = $false
$script:mutexReleased = $false
$script:mutex = $null
# Right after an update the old icon may still be closing; give it a few seconds.
for ($i = 0; $i -lt 10; $i++) {
    $script:mutex = New-Object System.Threading.Mutex($true, 'Local\SessionScribeTray', [ref]$created)
    if ($created -or -not $Updated) { break }
    $script:mutex.Dispose()
    Start-Sleep -Seconds 1
}
if (-not $created) { exit 0 }

# ---- settings (same .env the launcher reads) ----
$cfg = @{}
$envFile = Join-Path $here '.env'
if (Test-Path $envFile) {
    foreach ($line in Get-Content $envFile) {
        if ($line -match '^\s*([A-Z_]+)\s*=\s*(.*?)\s*$') { $cfg[$matches[1]] = $matches[2].Trim([char[]]@('"', "'")) }
    }
}
$workDir = if ($cfg['WORK_DIR']) { $cfg['WORK_DIR'] } else { Join-Path $HOME 'session-scribe-work' }
$dataDir = if ($cfg['DATA_REPO_DIR']) { $cfg['DATA_REPO_DIR'] } else { Join-Path $HOME 'session-scribe-data' }
$logFile = Join-Path $workDir 'scribe.log'
$python = Join-Path $here '.venv\Scripts\python.exe'
$psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'

# ---- the script itself ----
$script:proc = $null
$script:quitting = $false
$script:stoppedAt = $null
$script:restarts = 0

function Start-Scribe {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $python
    $psi.Arguments = 'run.py'
    $psi.WorkingDirectory = $here
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true   # it still gets a console, just an invisible one
    $script:proc = [System.Diagnostics.Process]::Start($psi)
    $script:stoppedAt = $null
}

function Stop-Scribe {
    if ($script:proc -and -not $script:proc.HasExited) {
        & taskkill.exe /PID $script:proc.Id /T /F *> $null
        $script:proc.WaitForExit(10000) | Out-Null
    }
}

# ---- the icon ----
$tray = New-Object System.Windows.Forms.NotifyIcon
$tray.Icon = New-Object System.Drawing.Icon (Join-Path $here 'session-scribe.ico')
$tray.Text = 'Session Scribe: running'
$tray.Visible = $true

$menu = New-Object System.Windows.Forms.ContextMenuStrip
$status = $menu.Items.Add('Session Scribe is running')
$status.Enabled = $false
$menu.Items.Add('-') | Out-Null

function Show-Log {
    if (-not (Test-Path $logFile)) {
        [System.Windows.Forms.MessageBox]::Show("There's no log yet at $logFile.", 'Session Scribe') | Out-Null
        return
    }
    $cmd = "`$Host.UI.RawUI.WindowTitle = 'Session Scribe log'; " +
           "Write-Host 'Live log. Closing this window does not stop Session Scribe.' -ForegroundColor Cyan; " +
           "Get-Content -LiteralPath '$($logFile -replace "'", "''")' -Tail 40 -Wait"
    Start-Process $psExe -ArgumentList '-NoProfile', '-NoExit', '-Command', $cmd
}

$menu.Items.Add('Show log', $null, { Show-Log }) | Out-Null

$menu.Items.Add('Open web page', $null, {
    $url = 'https://sleepyspoonie.github.io/session-scribe/'
    try {
        $s = Get-Content (Join-Path $dataDir 'settings.json') -Raw | ConvertFrom-Json
        if ($s.uiUrl) { $url = $s.uiUrl }
    } catch { }
    Start-Process $url
}) | Out-Null

$menu.Items.Add('Update', $null, {
    # Download the latest Session Scribe from GitHub. If anything changed, restart the tray icon
    # and the script so the new version is the one running.
    $repoRoot = Split-Path -Parent $here
    $out = (& git -C $repoRoot pull --ff-only 2>&1 | Out-String).Trim()
    if ($LASTEXITCODE -ne 0) {
        [System.Windows.Forms.MessageBox]::Show("Couldn't download the update:`n`n$out", 'Session Scribe') | Out-Null
        return
    }
    if ($out -match 'Already up to date') {
        $tray.ShowBalloonTip(4000, 'Session Scribe', 'Already up to date.', 'Info')
        return
    }
    $tray.Text = 'Session Scribe: updating'
    & $python -m pip install --quiet -r (Join-Path $here 'requirements.txt') *> $null
    $script:quitting = $true
    Stop-Scribe
    $tray.Visible = $false
    $script:mutex.ReleaseMutex()
    $script:mutex.Dispose()
    $script:mutexReleased = $true
    Start-Process $psExe -WindowStyle Hidden -WorkingDirectory $here -ArgumentList '-NoProfile', '-STA',
        '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden', '-File', "`"$(Join-Path $here 'tray.ps1')`"", '-Updated'
    [System.Windows.Forms.Application]::Exit()
}) | Out-Null

$menu.Items.Add('Restart script', $null, {
    Stop-Scribe
    $script:restarts = 0
    Start-Scribe
    $tray.ShowBalloonTip(3000, 'Session Scribe', 'Restarted the script.', 'Info')
}) | Out-Null

$menu.Items.Add('-') | Out-Null
$menu.Items.Add('Quit Session Scribe', $null, {
    $answer = [System.Windows.Forms.MessageBox]::Show(
        "Quit Session Scribe?`n`nRecordings won't be uploaded until you start it again from the Session Scribe shortcut.",
        'Session Scribe', 'YesNo', 'Question')
    if ($answer -ne 'Yes') { return }
    $script:quitting = $true
    Stop-Scribe
    $tray.Visible = $false
    [System.Windows.Forms.Application]::Exit()
}) | Out-Null

$tray.ContextMenuStrip = $menu
$tray.add_DoubleClick({ Show-Log })

# ---- keep an eye on it ----
$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 5000
$timer.add_Tick({
    if ($script:quitting -or -not $script:proc) { return }
    if (-not $script:proc.HasExited) {
        # Running steadily for ten minutes counts as recovered.
        if ($script:restarts -and ((Get-Date) - $script:proc.StartTime).TotalMinutes -ge 10) { $script:restarts = 0 }
        $tray.Text = 'Session Scribe: running'
        $status.Text = 'Session Scribe is running'
        return
    }
    if (-not $script:stoppedAt) {
        $script:stoppedAt = Get-Date
        $tray.Text = 'Session Scribe: stopped, restarting soon'
        $status.Text = 'The script stopped; restarting soon'
        $tray.ShowBalloonTip(8000, 'Session Scribe stopped',
            'The script stopped unexpectedly. It will restart on its own shortly. Right-click the icon and choose Show log to see why.',
            'Warning')
        return
    }
    # A minute for the first few restarts, then every ten minutes so a lasting problem
    # (no internet, a bad setting) doesn't restart it over and over.
    $wait = if ($script:restarts -lt 5) { 60 } else { 600 }
    if (((Get-Date) - $script:stoppedAt).TotalSeconds -ge $wait) {
        $script:restarts++
        Start-Scribe
    }
})

Start-Scribe
$timer.Start()
if ($Updated) { $tray.ShowBalloonTip(4000, 'Session Scribe', 'Updated to the latest version and restarted.', 'Info') }
[System.Windows.Forms.Application]::Run()

$timer.Stop()
$tray.Dispose()
if (-not $script:mutexReleased) { $script:mutex.ReleaseMutex() }
