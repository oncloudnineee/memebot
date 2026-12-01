#!/usr/bin/env bash
# Switch memebot between PAPER and LIVE (real money) trading. Run it yourself on the server:
#
#   ssh -t memebot "cd memebot && bash deploy/live.sh wallet"   # once: create the bot's wallet, show its address
#   ssh -t memebot "cd memebot && bash deploy/live.sh on"       # go live (you type the confirmation phrase)
#   ssh -t memebot "cd memebot && bash deploy/live.sh off"      # back to paper
#   ssh memebot "cd memebot && bash deploy/live.sh status"      # mode, wallet balance, live report
#
# The private key goes straight into .env and is never printed. Going live needs a person to
# type the confirmation phrase; if the bot does not come up in live mode, it is put back in paper.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."

PHRASE="I_UNDERSTAND_THIS_CAN_LOSE_MONEY"
CFG="data/config.yaml"
PAPER_CFG="data/config.paper.yaml"
LIVE_TMP="data/config.live.yaml"
NEW_KEY="data/.new_wallet"

# Live limits in SOL, sized for a wallet of about 0.4 SOL (~$30). They replace the paper limits in
# data/config.yaml when you go live; edit them here before running `on`, or in that file afterwards.
LIVE_LIMITS=(
  "max_trade_sol 0.06"          # largest single buy
  "min_trade_sol 0.02"
  "max_daily_spend_sol 0.3"
  "max_open_positions 3"
  "max_total_exposure_sol 0.18" # most SOL in coins at once
  "daily_loss_limit_sol 0.1"    # stop buying for the rest of the UTC day
  "max_total_loss_sol 0.3"      # kill switch: no more buys until you reset it
  "min_sol_reserve 0.03"        # always kept for exit fees
)
MIN_START_SOL="0.1"             # refuse to go live with less than this in the wallet

trap 'rm -f "$LIVE_TMP" "$NEW_KEY"' EXIT

die() { echo "ERROR: $*" >&2; exit 1; }
cli() { docker compose run --rm -T memebot "$@"; }   # one-off bot command with the same .env and data/
env_get() { sed -n "s/^$1=//p" .env | tail -n 1; }
env_put() {  # env_put KEY [value]: drop KEY from .env, then add KEY=value if a value is given (never echoed)
  local tmp
  tmp=$(mktemp .env.XXXXXX)
  grep -v "^$1=" .env > "$tmp" || true
  if [ $# -ge 2 ]; then printf '%s=%s\n' "$1" "$2" >> "$tmp"; fi
  chmod 600 "$tmp"
  mv "$tmp" .env
}
current_mode() { sed -n 's/^mode:[[:space:]]*\([a-z]*\).*/\1/p' "$CFG"; }
is_live() { [ "$(current_mode)" = "live" ] || [ "$(env_get LIVE_TRADING_CONFIRM)" = "$PHRASE" ]; }
has_wallet() { [ -n "$(env_get SOLANA_PRIVATE_KEY)" ]; }
show_wallet() { cli wallet | grep -v '^Paper wallet' || true; }
balance_sol() { cli wallet | sed -n 's/^On-chain balance: \([0-9.]*\) SOL.*/\1/p'; }
open_live_positions() { cli report --mode live | sed -n 's/^Open positions (\([0-9]*\)).*/\1/p'; }

restart_and_expect() {  # recreate the container (re-reads .env) and wait for its startup banner
  docker compose up -d --force-recreate >/dev/null 2>&1
  for _ in $(seq 1 20); do
    sleep 2
    if docker compose logs --no-log-prefix memebot 2>&1 | grep -q "$1"; then return 0; fi
  done
  return 1
}

to_paper() {
  if [ -f "$PAPER_CFG" ]; then
    cp "$PAPER_CFG" "$CFG"
  else
    sed -i 's/^mode:[[:space:]]*live/mode: paper/' "$CFG"
  fi
  env_put LIVE_TRADING_CONFIRM
  restart_and_expect "Paper mode"
}

# ----------------------------------------------------------------------------- commands

cmd_wallet() {
  if has_wallet; then
    echo "The bot already has a wallet; not creating another one."
  else
    rm -f "$NEW_KEY"
    # The key is written to a 0600 file on the data volume (not stdout, which docker would log),
    # moved into .env, and deleted. Only the public address is printed.
    docker compose run --rm -T --entrypoint python memebot -c '
import os
from solders.keypair import Keypair
k = Keypair()
fd = os.open("/data/.new_wallet", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
os.write(fd, str(k).encode())
os.close(fd)' >/dev/null
    [ -s "$NEW_KEY" ] || die "wallet generation failed"
    env_put SOLANA_PRIVATE_KEY "$(cat "$NEW_KEY")"
    rm -f "$NEW_KEY"
    has_wallet || die "could not save the key to .env"
    echo "Created a new wallet for the bot. Its private key is in ~/memebot/.env (not shown)."
  fi
  echo
  show_wallet
  echo
  echo "Next: send SOL to the address above (only money you can afford to lose),"
  echo "then run:  ssh -t memebot \"cd memebot && bash deploy/live.sh on\""
  echo "To see the key (to import into Phantom as a backup):  ssh memebot \"grep SOLANA_PRIVATE_KEY memebot/.env\""
}

cmd_on() {
  if [ "$(current_mode)" = "live" ] && [ "$(env_get LIVE_TRADING_CONFIRM)" = "$PHRASE" ]; then
    echo "Already in LIVE mode."
    return 0
  fi
  has_wallet || die "no wallet yet. First run:  bash deploy/live.sh wallet"
  [ -n "$(env_get JUPITER_API_KEY)" ] || die "JUPITER_API_KEY is missing from .env"

  local bal
  bal=$(balance_sol)
  [ -n "$bal" ] || die "could not read the wallet balance (Solana RPC busy?). Try again in a minute."
  awk -v b="$bal" -v m="$MIN_START_SOL" 'BEGIN { exit !(b >= m) }' \
    || die "the wallet holds $bal SOL. Send at least $MIN_START_SOL SOL to it first."

  # Build the live config from the current (paper) config: same strategy, live mode, smaller limits.
  [ "$(current_mode)" = "paper" ] && cp "$CFG" "$PAPER_CFG"
  cp "$CFG" "$LIVE_TMP"
  sed -i 's/^mode:[[:space:]]*[a-z]*/mode: live/' "$LIVE_TMP"
  grep -q '^mode: live' "$LIVE_TMP" || die "could not set mode: live"
  local kv key val
  for kv in "${LIVE_LIMITS[@]}"; do
    kv=${kv%%#*}; read -r key val <<< "$kv"
    sed -i "s/^\([[:space:]]*$key:\)[[:space:]]*[0-9.]*/\1 $val/" "$LIVE_TMP"
    grep -Eq "^[[:space:]]*$key: $val([[:space:]]|$)" "$LIVE_TMP" || die "could not set limits.$key"
  done
  cli --config "/$LIVE_TMP" report --mode live >/dev/null || die "the live config did not load"

  echo
  echo "Wallet balance: $bal SOL"
  echo "Live limits (SOL):"
  for kv in "${LIVE_LIMITS[@]}"; do echo "  ${kv}"; done
  echo
  echo "From now on the bot buys and sells meme coins with REAL money from this wallet, on its own,"
  echo "24/7. Meme coins can go to zero fast; you can lose everything in the wallet."
  echo "Stop any time with:  ssh -t memebot \"cd memebot && bash deploy/live.sh off\""
  echo
  local answer=""
  read -r -p "Type $PHRASE to go live (anything else cancels): " answer || true
  if [ "$answer" != "$PHRASE" ]; then
    echo "Not confirmed. Still in paper mode; nothing changed."
    return 1
  fi

  mv "$LIVE_TMP" "$CFG"
  env_put LIVE_TRADING_CONFIRM "$PHRASE"
  echo "Restarting the bot in live mode..."
  if restart_and_expect "LIVE MODE"; then
    echo
    echo "LIVE. The bot is trading real money from its wallet."
    echo "Check on it:  ssh memebot \"cd memebot && bash deploy/live.sh status\""
  else
    echo "The bot did not start in live mode. Its last log lines:" >&2
    docker compose logs --no-log-prefix --tail 15 memebot >&2 || true
    echo "Putting it back in paper mode." >&2
    to_paper || true
    exit 1
  fi
}

cmd_off() {
  if ! is_live; then
    echo "Already in paper mode."
    return 0
  fi
  local n
  n=$(open_live_positions)
  if [ -n "$n" ] && [ "$n" -gt 0 ] && [ "${1:-}" != "--force" ]; then
    die "$n live position(s) still open; paper mode would stop managing them.
Wait until the bot has sold them (check with: bash deploy/live.sh status), or run
  bash deploy/live.sh off --force
and sell the coins yourself (import the bot's key into Phantom)."
  fi
  echo "Switching back to paper mode..."
  if to_paper; then
    echo "PAPER mode. Nothing was sold or withdrawn; the wallet and its key stay in .env."
  else
    die "the bot did not restart cleanly. Check:  docker compose logs --tail 50"
  fi
}

cmd_status() {
  local unlock=no
  [ "$(env_get LIVE_TRADING_CONFIRM)" = "$PHRASE" ] && unlock=yes
  echo "Config mode: $(current_mode)    live unlock in .env: $unlock"
  docker compose ps --format '{{.Name}}: {{.Status}}' 2>/dev/null || true
  if has_wallet; then show_wallet; else echo "No bot wallet yet (create one with: bash deploy/live.sh wallet)"; fi
  echo
  cli report --mode all
}

case "${1:-}" in
  wallet) cmd_wallet ;;
  on) cmd_on ;;
  off) cmd_off "${2:-}" ;;
  status) cmd_status ;;
  *) echo "usage: bash deploy/live.sh wallet|on|off [--force]|status" >&2; exit 2 ;;
esac
