# Makes the Session Scribe shortcuts, all with the Session Scribe icon:
#   Desktop and Start menu: click to start anything that isn't running.
#   Startup folder: runs the same launcher, minimized, every time you log in.
# Run it again any time; it replaces the old shortcuts.
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$launcher = Join-Path $here 'launch.ps1'
$icon = Join-Path $here 'session-scribe.ico'
$ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$shell = New-Object -ComObject WScript.Shell

function Make($folder, $extraArgs, $windowStyle) {
    $path = Join-Path $folder 'Session Scribe.lnk'
    $s = $shell.CreateShortcut($path)
    $s.TargetPath = $ps
    $s.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$launcher`" $extraArgs".Trim()
    $s.WorkingDirectory = $here
    $s.IconLocation = "$icon,0"
    $s.Description = 'Start Docker, Craig and the Session Scribe script'
    $s.WindowStyle = $windowStyle   # 1 = normal window, 7 = minimized
    $s.Save()
    Write-Host "Made $path"
}

Make ([Environment]::GetFolderPath('Desktop')) '' 1
Make ([Environment]::GetFolderPath('Programs')) '' 1
Make ([Environment]::GetFolderPath('Startup')) '-AtLogin' 7

Write-Host ''
Write-Host 'Done. Session Scribe is on your desktop and in the Start menu, and starts by itself when you log in.' -ForegroundColor Green
Write-Host 'To pin it to the taskbar: search Session Scribe in the Start menu, right-click it, Pin to taskbar.'
Write-Host ''
Read-Host 'Press Enter to close' | Out-Null
