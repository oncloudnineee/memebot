# Installs the memebot dashboard on this PC: copies it to %USERPROFILE%\memebot-dashboard and adds a
# "Memebot Dashboard" shortcut to the desktop. Run again after updating the dashboard files.
$ErrorActionPreference = "Stop"
$src = Split-Path -Parent $MyInvocation.MyCommand.Path
$dst = Join-Path $env:USERPROFILE "memebot-dashboard"
New-Item -ItemType Directory -Force -Path $dst | Out-Null
foreach ($f in @("template.html", "memebot-dashboard.ps1", "Memebot Dashboard.cmd")) {
    Copy-Item -LiteralPath (Join-Path $src $f) -Destination $dst -Force
}
$desktop = [Environment]::GetFolderPath("Desktop")
$shell = New-Object -ComObject WScript.Shell
$lnk = $shell.CreateShortcut((Join-Path $desktop "Memebot Dashboard.lnk"))
$lnk.TargetPath = Join-Path $dst "Memebot Dashboard.cmd"
$lnk.WorkingDirectory = $dst
$lnk.Description = "Fetch fresh numbers from the memebot server and open the dashboard"
$lnk.Save()
Write-Host "Installed to $dst"
Write-Host "Desktop shortcut: $(Join-Path $desktop 'Memebot Dashboard.lnk')"
