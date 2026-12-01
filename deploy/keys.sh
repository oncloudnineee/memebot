#!/usr/bin/env bash
# Add or replace the paid API keys in ~/memebot/.env without ever showing them on screen.
# Run it yourself from your PC (-t lets it ask you):
#   ssh -t memebot "cd memebot && bash deploy/keys.sh"
# It only edits these two lines of .env and then checks each key works (printing only "works" / "rejected").
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
[ -f .env ] || { echo ".env not found in $(pwd)"; exit 1; }

env_put() {  # env_put NAME VALUE: replace or append that one line, keep everything else
  local name=$1 value=$2 tmp
  tmp=$(mktemp .env.XXXXXX)
  grep -v "^${name}=" .env > "$tmp" || true
  printf '%s=%s\n' "$name" "$value" >> "$tmp"
  chmod 600 "$tmp"
  mv "$tmp" .env
}

ask() {  # ask NAME "label" required-prefix
  local name=$1 label=$2 prefix=$3 value
  echo
  if grep -q "^${name}=." .env; then
    echo "$label: already saved. Press Enter to keep it, or paste a new one."
  else
    echo "$label:"
  fi
  read -rsp "  paste it here (it stays hidden), then press Enter: " value
  echo
  value=$(printf '%s' "$value" | tr -d '[:space:]')
  if [ -z "$value" ]; then
    echo "  kept as it was."
    return
  fi
  if [ -n "$prefix" ] && [[ "$value" != "$prefix"* ]]; then
    echo "  that doesn't look like a $label (it should start with $prefix). Not saved."
    return
  fi
  env_put "$name" "$value"
  echo "  saved."
}

echo "This saves your API keys on the server only. Nothing you paste is shown or sent anywhere else."
ask HELIUS_API_KEY "Helius API key" ""
ask ANTHROPIC_API_KEY "Anthropic (Claude) API key" "sk-ant-"

# ---- check they work (only HTTP status codes are printed, never the keys)
HELIUS_API_KEY=$(grep -E '^HELIUS_API_KEY=' .env | tail -1 | cut -d= -f2- || true)
ANTHROPIC_API_KEY=$(grep -E '^ANTHROPIC_API_KEY=' .env | tail -1 | cut -d= -f2- || true)
echo
echo "Checking the keys..."
if [ -n "$HELIUS_API_KEY" ]; then
  rpc=$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -H 'Content-Type: application/json' \
        -d '{"jsonrpc":"2.0","id":1,"method":"getHealth"}' "https://mainnet.helius-rpc.com/?api-key=${HELIUS_API_KEY}" || echo 000)
  # The funding lookup is a paid-plan feature: 200 or 404 means the plan allows it.
  wallet=11111111111111111111111111111111
  fb=$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 -H "X-Api-Key: ${HELIUS_API_KEY}" \
       "https://api.helius.xyz/v1/wallet/${wallet}/funded-by" || echo 000)
  if [ "$rpc" = 200 ]; then echo "  Helius key: works"; else echo "  Helius key: rejected (HTTP $rpc)"; fi
  case "$fb" in
    200|404) echo "  Helius paid features (wallet funding lookups): available" ;;
    401|403) echo "  Helius paid features: NOT available on this key's plan (HTTP $fb) - check the plan is Developer or higher" ;;
    *) echo "  Helius paid features: couldn't check (HTTP $fb) - try again in a minute" ;;
  esac
else
  echo "  Helius key: not set"
fi
if [ -n "$ANTHROPIC_API_KEY" ]; then
  ant=$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 https://api.anthropic.com/v1/models \
        -H "x-api-key: ${ANTHROPIC_API_KEY}" -H 'anthropic-version: 2023-06-01' || echo 000)
  if [ "$ant" = 200 ]; then echo "  Claude key: works"; else echo "  Claude key: rejected (HTTP $ant)"; fi
else
  echo "  Claude key: not set"
fi
echo
echo "Done. Tell Claude the result; the bot starts using the keys after the next deploy."
