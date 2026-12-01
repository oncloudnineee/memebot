# memebot: Solana meme-coin bot (paper mode first)

memebot watches X (Twitter) for posts sharing Solana contract addresses, throws out anything
that looks like a rug, buys only when buzz *and* on-chain activity are both strong on two scans
in a row, and exits on strict rules. It starts in **paper mode**: every trade is simulated with
real Jupiter quotes, so you see how it would have done without risking anything.

> **Read this first.** No bot can catch every rug or time every exit. Meme coins routinely go
> to zero in minutes, insiders see the same signals you do (and earlier), and filters only
> lower the odds of a bad trade; they can't eliminate them. Run paper mode for at least a
> week or two, and if you go live, use a fresh wallet holding only money you can afford to lose
> entirely. Nothing here is financial advice.

---

## How it works

```
every 3 min   X search ─► extract mints ─► rank by distinct accounts (30-min window)
                 + DexScreener boosts
                        │ top 25
                        ▼
              DexScreener market filters + score (free, batched)
                        │ pass
                        ▼
              RugCheck report + Jupiter honeypot round-trip (free)
                        │ pass
                        ▼ top 4 (pending confirmations first)
              X lookup: contract address + $CASHTAG ─► social score (paid, capped)
                        │ social ≥ 60, market ≥ 55, combined ≥ 68
                        ▼
              confirmed on 2 consecutive scans ≤ 10 min apart?
                        │ yes
                        ▼
              risk limits ─► size by conviction ─► BUY (paper or live)

every 20 s    full-position Jupiter sell quote ─► exit rules ─► SELL (retries x3)
every 10 min  safety re-check of every held coin
```

| Rule | Setting |
|---|---|
| Rug filters (any failure = reject; missing data = reject) | rugged flag, risk score > 35, mint/freeze authority live, LP locked < 90%, top-10 holders > 30% or any holder > 8% (pools/lockers excluded), insider networks, Token-2022 fee/hook/permanent-delegate/pausable, any "danger" risk, honeypot round-trip loss > 8%, no sell route, buy impact > 3% |
| Market filters | liquidity ≥ $30k, mcap $150k–$25M, pair age 30 min–7 days, 1h volume ≥ $40k, ≥ 150 txns, buy/sell 1.05–3 (more one-sided than 3:1 looks like a bot pump), 1h change 0 to +250%, 5m change ≤ +35%, volume/liquidity ≤ 8 (above it: wash trading or a thin pool that's easy to dump) |
| Social hard rejects | spam > 45%, one account > 30% of posts, < 8 distinct authors, < 2 quality authors |
| Exits | stop −25%; take profit +50% sell 40%, +120% sell 40%, +300% sell 50% (of what's left); break-even stop after first TP; trailing −22% from peak once up 30%; stale after 45 min if < +8%; always out after 24 h; stop and trailing sells that fail retry within seconds with rising slippage (5% → 15% → 30% → 40%), and a stop the price crashed straight through sells at 15% from the first try; emergency (15% slippage) on liquidity −35%, failed safety re-check, lost sell route, or 5m sells ≥ 3× buys while falling |
| Hard limits | 0.02–0.1 SOL per trade, 0.5 SOL/day, 3 positions, 0.3 SOL exposure, −0.2 SOL/day stops buying, −0.5 SOL total = permanent kill switch, 0.03 SOL reserve |

Everything is configurable in `config.yaml` (see the commented `config.example.yaml`).

---

## 1. Run it on your own computer first (optional, 5 minutes)

Needs Python 3.12+.

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
pytest -q                                               # all tests use mocked APIs
cp .env.example .env                                    # add TWITTERAPI_IO_KEY at least
cp config.example.yaml config.yaml
# in config.yaml set:  storage: { db_path: ./data/memebot.db }
python -m memebot check DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263 --no-social
python -m memebot run
```

---

## 2. Get the API keys

| Service | Needed for | How |
|---|---|---|
| **twitterapi.io** (default) | discovery + social score | Sign up at https://twitterapi.io, top up a few dollars (accounts that never topped up are limited to 1 request every 5 s), copy the API key into `TWITTERAPI_IO_KEY`. About $0.15 per 1,000 posts; every call costs at least $0.00015. |
| Official X API (optional) | same, ~30x pricier | https://console.x.com → create an app → Bearer token into `X_BEARER_TOKEN`, then set `x.provider: x_official`. Pay-per-use: $0.005 per post plus $0.010 per user returned. |
| **Jupiter** | quotes (paper) and swaps (live) | Free key at https://portal.jup.ag → `JUPITER_API_KEY`. Paper mode also works keyless, but slower (0.5 req/s). Required for live. |
| Solana RPC | balances, live trades | The public `https://api.mainnet-beta.solana.com` is fine for paper. For live, get a free endpoint from Helius, QuickNode or Triton and put it in `SOLANA_RPC_URL`. |
| DexScreener, RugCheck | market + safety data | Free, no key. |
| Telegram (optional) | alerts | Talk to [@BotFather](https://t.me/BotFather) → `/newbot` → token into `TELEGRAM_BOT_TOKEN`. Send your bot any message, open `https://api.telegram.org/bot<TOKEN>/getUpdates`, copy `message.chat.id` into `TELEGRAM_CHAT_ID`. Set `telegram.enabled: true`. |

**X budget:** the hard cap (`x.daily_cap_usd`, default $4) is checked *before* every request using
the worst-case page cost. When it's reached the bot stops reading X and stops opening trades until
00:00 UTC; open positions keep being managed. Spend is in the `report`.

---

## 3. Rent a server ($5–10/month)

Any small Ubuntu 24.04 box works: **Hetzner** CX22 (2 vCPU / 4 GB, about €4–5/month) or a
**DigitalOcean** Basic droplet ($6/month, 1 GB is enough).

### 3a. SSH key (on your computer)

```bash
ssh-keygen -t ed25519 -C "memebot-vps"     # press Enter for the default path; set a passphrase
cat ~/.ssh/id_ed25519.pub                  # paste this into Hetzner/DigitalOcean when creating the server
```

Create the server with that SSH key selected (Ubuntu 24.04), then note its IP address.

### 3b. First login: a non-root user, firewall, auto-updates

```bash
ssh root@YOUR_SERVER_IP
adduser bot                                # pick a password; this will be uid 1000
usermod -aG sudo bot
rsync --archive --chown=bot:bot ~/.ssh /home/bot
ufw allow OpenSSH && ufw --force enable    # only SSH is reachable; the bot needs no open ports
apt update && apt -y upgrade && apt -y install unattended-upgrades
exit
```

Optional hardening: in `/etc/ssh/sshd_config` set `PasswordAuthentication no` and
`PermitRootLogin no`, then `sudo systemctl restart ssh` (test a second `ssh bot@...` session first).

### 3c. Install Docker

```bash
ssh bot@YOUR_SERVER_IP
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker bot && exit        # log out and back in so the group applies
```

**Shortcut from Windows:** with the key at `~/.ssh/memebot_vps` added to the server, steps 3b–4 are
scripted: run `deploy/server-setup.sh` as root (`ssh root@IP 'bash -s' < deploy/server-setup.sh` from
Git Bash), check `ssh bot@IP` works, run `deploy/harden-ssh.sh` the same way, then
`powershell -ExecutionPolicy Bypass -File deploy\deploy.ps1 -Server IP`. Re-run `deploy.ps1` after
any code change; it keeps the server's `.env`, `data/config.yaml` and database.

### 3d. Copy the project and configure

From your computer (in the project folder):

```bash
rsync -av --exclude .venv --exclude data --exclude .env ./ bot@YOUR_SERVER_IP:~/memebot/
```

On the server:

```bash
cd ~/memebot
cp .env.example .env && nano .env              # add your keys (no private key for paper mode)
chmod 600 .env
mkdir -p data && cp config.example.yaml data/config.yaml
nano data/config.yaml                          # keep mode: paper; db_path stays /data/memebot.db
```

---

## 4. Run in paper mode

```bash
docker compose up -d --build
docker compose logs -f --tail 100              # Ctrl+C stops following, not the bot
```

You'll see JSON log lines such as `scan_done`, `signal` (with every score and reason), `buy`,
`exit_signal` and `sell`. The bot restarts automatically after crashes and reboots
(`restart: unless-stopped`), and resumes open positions from `data/memebot.db`.

Useful commands (they run inside the container against the same database):

```bash
docker compose run --rm memebot report               # win rate, PnL, best/worst, open positions
docker compose run --rm memebot report --mode all    # paper and live side by side
docker compose run --rm memebot check <MINT>         # full verdict on one coin, with reasons (costs ~$0.02 of X data)
docker compose run --rm memebot check <MINT> --no-social
docker compose run --rm memebot wallet               # paper balance; address + SOL balance if a key is set
docker compose down                                  # clean stop (never interrupts a trade in progress)
```

After editing `data/config.yaml` run `docker compose restart`. After updating code run
`docker compose up -d --build`.

### Reading the report

```
=== PAPER ===
Closed positions: 14   wins: 6   win rate: 42.9%
Average PnL per closed position: +0.0031 SOL
Best:  WOJAK +0.0612 SOL (+87.4%) - trailing stop (peak +142.0%, now +88.1%)
Worst: RUGZ -0.0251 SOL (-25.9%) - stop-loss (-26.3% <= -25%)
Realized PnL: total +0.0434 SOL   today (UTC) -0.0120 SOL
Open positions (1): ...
Paper wallet balance: 1.0434 SOL
```

- **Win rate alone means little.** This strategy expects many small losses and a few big wins.
  Look at total PnL, average PnL, and whether the best trades outweigh the worst.
- **Paper results are optimistic.** Fills use real quotes plus a 0.5% penalty and simulated fees,
  but real swaps can land later, slip more, or fail entirely in a fast dump.
- Want a sample size of at least 30–50 closed trades before drawing conclusions.
- To dig deeper, open the SQLite file: `sqlite3 data/memebot.db "select * from signals order by id desc limit 20"`
  (`signals` explains every rejection; `trades` and `positions` hold every fill in lamports and atomic token units).

---

## 5. Research: learning from every coin the bot looks at

The bot buys rarely, so its own trades are too few to tune the strategy on. Instead it records
every coin it evaluates (once per coin per stage every 6 hours: where it was stopped and why) and
every sell. After 24 hours it fetches that coin's 5-minute price candles from GeckoTerminal (free,
no key) and stores what happened: the peak, the low, the return after 1/6/24 h, and what the
bot's own exit rules would have made buying at that moment (a deliberately pessimistic replay).

```bash
docker compose run --rm memebot review --days 7            # the report
docker compose run --rm memebot research-backfill --hours 48 # one-off: seed from the existing signal log
```

The report shows, per stage and per rejection reason, how the coins did afterwards: for example
whether coins rejected only for "pair age < 30 min" tended to pump, or whether trailing-stop sells
kept rising. Groups under 20 coins are marked `*`: too few to change anything on. Research never
trades and never holds up trading; set `research.enabled: false` to turn it off.

### Logs that survive redeploys

Besides `docker compose logs`, the bot writes every log line to `data/logs/memebot.log` (rotated at
20 MB, 10 old files kept). Rebuilding or redeploying the container doesn't erase it. Read any time span:

```bash
python3 deploy/logs.py --hours 168 | grep '"event": "sell"'
```

### Strategy lab

Every evaluated coin is stored with all its numbers (liquidity, volume, holders, social counts) and,
a day later, its 24 h of price candles. Coins the market filters reject also get a free RugCheck, so
their safety is known too. `memebot lab` then tests thousands of random variations of the market and
safety filters and of the exit rules:

```bash
docker compose run --rm memebot lab --days 30 --ideas 3000
```

Each idea is replayed on the older 70% of days and compared with a **coin flip**: random coins from the
same list, with the same exits. The best ideas are trimmed down to the changes that actually matter,
then must beat both the coin flip and the current rules on the newest 30% of days, which they never
saw. Most ideas fail that, and that's the point. It needs about 1-2 weeks of recording first. Not
tested: the X/social checks and the honeypot test for market-rejected coins. Coins that stop trading
count as -100%.

### Paid upgrades: Claude shill check, Helius holder funding, live exits

Optional, both start in **shadow mode** (recorded and reported, never blocking a buy) until the review shows
they predict crashes:

- **Claude (`ai:`)** reads the ~40 X posts the bot already fetched for a coin and rates 0-100 how likely the
  buzz is one organised group pushing it (templates, fresh accounts, pure hype) rather than real people.
  Claude Opus 5.5 at low effort, ~2-3 cents a check, verdicts reused for 20 minutes, hard daily cap
  (`ai.daily_cap_usd`). If the model declines on a safety classifier, the API's server-side fallback retries.
- **Helius (`helius:`, Developer plan)** looks up who first funded each top holder. Many top wallets funded by
  the same wallet = one team ready to dump together; brand-new wallets holding a lot = same warning. Lookups
  are cached forever (a wallet's first funder never changes) and capped per day.
- **Live exits:** Helius streams every trade on coins the bot holds, and each one triggers the exit check
  within ~3 s instead of waiting for the 20-second check. Decisions still use a real Jupiter sell quote.

Add the keys on the server yourself (they're never shown): `ssh -t memebot "cd memebot && bash deploy/keys.sh"`,
then set `ai.enabled` / `helius.enabled` to true. `memebot check <MINT>` shows both verdicts for one coin;
`review` section 4b compares them with what coins did next; `report` shows the day's Claude cost and Helius credits.
When a group of 20+ coins shows the warning really predicts crashes, set that section's `mode: filter`.

### Wallet copier (paper only)

`copy:` (needs Helius) follows wallets that keep buying early into coins that then pump. Every 24 h it re-picks
them from the research data: for each recorded coin that later rose +100% (or crashed), Helius returns the trades
on its pool around the moment the bot saw it, and wallets that were early into 2+ different winners, mostly
winners, and not into everything (bots) are followed. Their buys arrive through one Helius stream; each one must
pass our own checks (RugCheck, honeypot, liquidity, volume/liquidity, buy/sell) before a **paper** copy at a real
Jupiter price, in its own book. Exits use the normal rules, plus a mirror exit when the source wallet sells half
or more. `memebot copy-mine` re-picks the wallets now; `memebot report --mode copy` shows the results per wallet.
It can never trade real money: only a paper executor is wired to it.

### Dashboard on your PC

`dashboard/` holds a page with charts: wallet value over time, profit per trade and per day, the
safety limits, open positions and recent trades, what the bot looked at and why it said no, X data
cost, health, and the research tables. Install it once (Windows):

```powershell
powershell -ExecutionPolicy Bypass -File dashboard\install.ps1
```

This copies it to `%USERPROFILE%\memebot-dashboard` and adds a **Memebot Dashboard** shortcut to
the desktop. Double-click it: it fetches fresh numbers over `ssh memebot` (via
`deploy/dashboard_data.py` on the server, read-only) and opens the page in your browser. Run
`install.ps1` again after changing anything in `dashboard/`.

## 6. Going live (only after paper mode convinces you)

### On the server: `deploy/live.sh` (recommended)

Run these yourself from your PC. `-t` lets the script ask you to type the confirmation phrase.

```bash
ssh -t memebot "cd memebot && bash deploy/live.sh wallet"   # once: creates the bot's wallet, prints its address
# send SOL to that address (only money you can afford to lose)
ssh -t memebot "cd memebot && bash deploy/live.sh on"       # shows balance + limits, you type the phrase
ssh memebot "cd memebot && bash deploy/live.sh status"      # mode, wallet balance, live report
ssh -t memebot "cd memebot && bash deploy/live.sh off"      # back to paper (refuses while live positions are open)
```

- `wallet` writes the private key straight into `.env` and never prints it. To back it up or to
  withdraw by hand, import it into Phantom: `ssh memebot "grep SOLANA_PRIVATE_KEY memebot/.env"`.
- `on` refuses below 0.1 SOL, saves your paper config as `data/config.paper.yaml`, and swaps in
  small live limits sized for ~0.4 SOL (about $30): max trade 0.06, max 3 open / 0.18 SOL held,
  daily loss 0.1, kill switch at 0.3 total loss, 0.03 SOL reserve. Edit `LIVE_LIMITS` at the top
  of the script before running it, or `data/config.yaml` afterwards. If the bot doesn't come up
  in live mode, the script puts it back in paper.
- `off` restores the saved paper config. Nothing is sold or withdrawn.
- `deploy.ps1 -UpdateEnv` keeps the server's `SOLANA_PRIVATE_KEY` and `LIVE_TRADING_CONFIRM`.

### By hand

1. **Create a fresh wallet just for the bot:** `docker compose run --rm memebot new-wallet`.
   Copy the secret into `.env` as `SOLANA_PRIVATE_KEY=...`, then `clear` your terminal.
   Never reuse a wallet that holds anything else.
2. **Fund it with only what you can afford to lose**, plus about 0.05 SOL for fees and rent
   (each new token account locks ~0.002 SOL, which the bot reclaims after a full exit).
3. Set a reliable `SOLANA_RPC_URL` and a `JUPITER_API_KEY`.
4. Consider lowering the limits for your first live week (e.g. `max_trade_sol: 0.03`,
   `max_daily_spend_sol: 0.1`, `max_total_loss_sol: 0.2`).
5. Unlock live mode. It needs **both** of these, or the bot refuses to start:
   - `mode: live` in `data/config.yaml`
   - `LIVE_TRADING_CONFIRM=I_UNDERSTAND_THIS_CAN_LOSE_MONEY` in `.env`
6. `docker compose up -d --build`, then check `docker compose run --rm memebot wallet` and watch the logs.

Paper and live are tracked separately (`report --mode all`); paper losses never trip the live
kill switch. To go back to paper, set `mode: paper` (and empty `LIVE_TRADING_CONFIRM`) and restart.

**Security:** the private key is read only from the environment, removed from the process
environment after loading, registered for log redaction, and never logged or printed (except
once by `new-wallet`, which you run yourself). Keep `.env` at `chmod 600`, never commit it,
and don't paste it anywhere.

---

## 7. Limits and the kill switch

Before **every** buy the bot checks: kill switch, daily loss, X cap, open positions, and then
clamps the size to max trade, remaining daily spend, remaining exposure, and wallet balance
minus the reserve, all including an estimated fee. If the result is below `min_trade_sol` it
doesn't buy.

- **Daily loss** = today's realized PnL + current losses on open positions. Hitting
  `daily_loss_limit_sol` stops buying until 00:00 UTC.
- **Total loss** = realized PnL since the last reset + open losses. Hitting
  `max_total_loss_sol` trips a **permanent kill switch** (stored in the database, survives
  restarts). Exits keep running. To resume buying after you've reviewed what happened:

  ```bash
  docker compose run --rm memebot reset-kill-switch --mode paper --yes   # or --mode live
  ```

---

## 8. Running the tests

```bash
pip install -r requirements-dev.txt
pytest -q
```

229 tests, every external API mocked: mint extraction, spam detection, social and market
scoring, each safety filter, every exit rule, every risk limit, signing of multi-signer
transactions, the HTTP client's retries, and end-to-end simulations (pump-then-dump with partial
take-profit and trailing stop, rugs and honeypots never bought, daily-loss/kill-switch/daily-spend/
X-cap blocking, restart recovery, sell retries).

---

## 9. Honest limitations

- **Rugs evolve faster than filters.** Fresh wallets, bundled buys and slow rugs can pass every
  check here. RugCheck data can lag or be wrong. The honeypot test uses quotes, not a simulated
  transaction, so some sell blocks only show up when you actually try to sell.
- **Exits are not guaranteed.** Liquidity can be pulled between two 20-second checks; a sell can
  fail or land at a much worse price than quoted, even with 15% emergency slippage.
- **X signals are noisy and gameable.** Paid shill campaigns with aged accounts look like real
  buzz. The spam rules catch the crude cases only.
- **Paper ≠ live.** Expect live results to be worse than paper.
- **APIs change.** All responses are parsed defensively and a missing safety field means
  "unsafe", so an API change usually makes the bot stop buying rather than buy blindly. Held
  coins can then get emergency-sold, and `check <mint>` shows exactly which field went missing.
  DexScreener's docs don't state rate limits or batch sizes; the defaults here are conservative.
