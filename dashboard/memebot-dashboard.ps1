# Memebot dashboard: fetches fresh numbers from the bot server and opens them in your browser.
# Usually started from the "Memebot Dashboard" shortcut on the desktop. Read-only: it changes nothing.
param([string]$Server = "memebot", [switch]$NoOpen)

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$template = Join-Path $here "template.html"
$out = Join-Path $here "Memebot Dashboard.html"

Write-Host "Fetching the latest numbers from the bot server ($Server)..."
$raw = & ssh -o BatchMode=yes -o ConnectTimeout=20 $Server "cd memebot && python3 deploy/dashboard_data.py"
if ($LASTEXITCODE -ne 0 -or -not $raw) {
    Write-Host ""
    Write-Host "Could not get data from the server. Check your internet connection, then try again." -ForegroundColor Red
    Write-Host "(Test it with:  ssh $Server)" -ForegroundColor DarkGray
    exit 1
}
$line = @($raw) | Where-Object { $_.StartsWith("{") } | Select-Object -Last 1
if (-not $line -or -not $line.TrimEnd().EndsWith("}")) {
    Write-Host "The server's answer was not dashboard data:" -ForegroundColor Red
    @($raw) | Select-Object -Last 5 | ForEach-Object { Write-Host "  $_" }
    exit 1
}
$html = [IO.File]::ReadAllText($template, [Text.Encoding]::UTF8).Replace("/*__DATA__*/null", $line.Trim())
[IO.File]::WriteAllText($out, $html, (New-Object System.Text.UTF8Encoding($false)))
if ($NoOpen) { Write-Host "Saved $out"; exit 0 }
Write-Host "Opening the dashboard..."
Start-Process -FilePath $out
