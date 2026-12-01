# Deploy (or update) memebot on your server from this Windows PC.
#   .\deploy\deploy.ps1 -Server 1.2.3.4
# Copies the code, copies .env only the first time (use -UpdateEnv to overwrite it),
# creates data/config.yaml from config.example.yaml only if it doesn't exist yet,
# then rebuilds and restarts the container. Your database in data/ is never touched.
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [string]$User = "bot",
    [string]$Key = "$HOME\.ssh\memebot_vps",
    [switch]$UpdateEnv
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$archive = Join-Path $env:TEMP "memebot-deploy.tar.gz"
$sshOpts = @("-i", $Key, "-o", "StrictHostKeyChecking=accept-new")
$target = "$User@$Server"

Write-Host "==> Packing code (no .venv, data, .env or local config)"
Push-Location $root
try {
    tar -czf $archive --exclude=.venv --exclude=data --exclude=.env --exclude=config.yaml `
        --exclude=__pycache__ --exclude=.pytest_cache --exclude=.git .
    if ($LASTEXITCODE -ne 0) { throw "tar failed" }
} finally { Pop-Location }

Write-Host "==> Uploading to $target"
scp @sshOpts $archive "${target}:/tmp/memebot-deploy.tar.gz"
if ($LASTEXITCODE -ne 0) { throw "upload failed" }
scp @sshOpts (Join-Path $root ".env") "${target}:/tmp/memebot.env"
if ($LASTEXITCODE -ne 0) { throw ".env upload failed" }

# -UpdateEnv replaces the API keys but always keeps the server's wallet key and live unlock
# (they never live in the local .env; losing the key would strand the wallet's funds).
$keep = "^(SOLANA_PRIVATE_KEY|LIVE_TRADING_CONFIRM)="
$envStep = if ($UpdateEnv) {
    "umask 077; if [ -f .env ]; then { grep -vE '$keep' /tmp/memebot.env || true; grep -E '$keep.' .env || true; } > .env.new; " +
    "mv .env.new .env; rm /tmp/memebot.env; else mv /tmp/memebot.env .env; fi"
} else { "if [ -f .env ]; then rm /tmp/memebot.env; else mv /tmp/memebot.env .env; fi" }
$remote = "set -e; mkdir -p ~/memebot/data; cd ~/memebot; tar -xzf /tmp/memebot-deploy.tar.gz; rm /tmp/memebot-deploy.tar.gz; " +
          "$envStep; chmod 600 .env; [ -f data/config.yaml ] || cp config.example.yaml data/config.yaml; " +
          "docker compose up -d --build; docker compose ps"

Write-Host "==> Building and starting on the server (first build takes a few minutes)"
ssh @sshOpts $target $remote
if ($LASTEXITCODE -ne 0) { throw "remote deploy failed" }
Remove-Item $archive -ErrorAction SilentlyContinue
Write-Host "`nDeployed. Follow the logs with:  ssh -i $Key $target 'cd memebot && docker compose logs -f --tail 50'"
