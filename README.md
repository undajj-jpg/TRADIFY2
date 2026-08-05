# TRADIFY2 — BTC micro-scalping bot (MEXC spot)

High-frequency mean-reversion scalper for **BTC/USDT on MEXC spot**, built
around one economic fact: **MEXC spot charges 0% maker fees**. Every entry
and every take-profit is a post-only maker order; the only paid leg is the
taker stop-loss (0.05%). Target: $0.50–$1.00 **net** per trade, at high trade
counts.

There is no commission-free margin for error. Spread, slippage and the taker
fee on stops are accounted for in every number the bot reports — all
analytics are **net** PnL.

> ⚠️ This is trading software. Even in the best case the edge is tiny and
> fragile. Run paper mode for a long time (1,000+ trades) and let the
> analytics answer the only question that matters before ever considering
> live mode.

## How it works

- **Fair value** = rolling 45s VWAP of public trades.
- **Entry**: two-sided post-only quoting (`strategy.direction: both`, the
  default): a limit buy `entry_offset_ticks` (default 2) below fair value AND
  a limit sell the same distance above it. The first fill wins and the
  sibling quote is cancelled instantly — still max one position. Set
  `direction: long` or `short` to quote one side only. Cancel/replace when
  fair value drifts > 1 tick.
- **On fill**: immediately place the post-only TP at
  `entry ± target_usd / qty` (sell above for longs, buy below for shorts)
  and arm a stop at `1.5 × target distance` on the adverse side.
- **Live shorts are spot inventory sells** — no margin, no futures (the MEXC
  futures fee schedule and API restrictions kill this strategy). The engine
  checks the free BTC balance at startup: with less than one position's
  worth, it logs a warning and runs long-only. Paper mode simulates both
  sides freely, and the analytics report expectancy per direction so the
  data decides which side earns its keep.
- **Breakeven amend**: at ≥ 50% of target unrealized, the stop moves to
  breakeven (entry price). Note that a breakeven scratch is *not* free: the
  exit is a taker order, so it costs `0.05% × notional` (~$1.25 at $2,500)
  plus slippage. `breakeven_covers_fees: true` would place the stop far
  enough above entry to cover that fee, but at default sizing the fee
  (~5.5 bps of price) exceeds the target distance (~3 bps), so the
  fee-covering price would sit above the TP — the bot detects this and falls
  back to the literal entry price. The scratch rate is tracked separately in
  the analytics precisely because these exits are cheap but not free.
- **Filters**: quoting pauses when the spread exceeds `max_spread_ticks`, and
  the bot cancels + flattens when 1-minute realized volatility leaves the
  configured `[min_bps, max_bps]` band.
- **Stop-loss**: bot-managed. MEXC spot has no reliable native stop-market
  via API, so the bot watches the book and fires a market exit (sell for
  longs, buy-back for shorts) when the exit-side quote trades at/through the
  stop. That is the strategy's **only taker order**.

### State machine (one trade at a time)

```
IDLE → ORDER_PLACED → FILLED → MANAGING → CLOSED → (IDLE)
```

### Hard risk controls (not tunable at runtime)

Implemented in `tradify/risk.py`; config values are **clamped** against
hard-coded ceilings — nothing in `config.yaml` can widen them:

| Control | Behaviour |
|---|---|
| Max 1 open position | structural (single trade cycle) + asserted |
| Daily loss limit | full shutdown; writes `.HALT_DAILY_LOSS`; restart requires **manually deleting that file** |
| 3 consecutive stop-outs | 15-minute quoting pause |
| Martingale | does not exist; position size is a constant, never a function of PnL history |
| Websocket disconnect | kill switch: cancel all orders, flatten, halt |
| Persistent API errors | cancel all orders, log, halt |

On startup the bot fetches the account's **actual** fee rates and **aborts
if maker fee > 0** — without free maker legs this strategy has no edge.

## Install

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt          # ccxt + PyYAML
pip install -r requirements-dev.txt      # + pytest, for the test suite
```

## 1. Preflight

Before anything else:

```bash
python -m tradify.preflight
```

Connects to MEXC, verifies API access to BTC/USDT spot, fetches the real fee
rates, measures the current spread and 1-minute realized volatility, and
prints whether **current conditions pass the strategy's filters**. Exit code
0 = all checks pass. API keys (`MEXC_API_KEY` / `MEXC_API_SECRET`) are
optional here — without them fee rates come from market defaults and are
flagged as unverified.

## 2. Paper mode (the default)

```bash
python -m tradify.run
```

Paper mode consumes the **live** MEXC order book and trade prints via
websocket (falls back to REST polling) and simulates maker fills
conservatively:

- a resting limit **buy** fills only when a public trade prints **strictly
  below** the limit price — the market must trade *through* your level, not
  merely touch it (touching proves nothing about queue position);
- fill size is capped by the printed trade size (partial fills accumulate);
- post-only orders that would cross the book are **rejected**, exactly as
  MEXC does;
- the taker stop pays the real taker fee plus `taker_slippage_ticks`.

If paper results are marginal, live results will be worse. Paper fills here
are still *optimistic* about queue priority in one way: trading through the
level fills you entirely, which real queues don't always do.

Stop with `Ctrl-C` — the engine cancels everything and flattens before
exiting.

## 3. Analytics

```bash
python -m tradify.report                  # latest day + expectancy verdict
python -m tradify.report --day 2026-08-02 --last-n 1000 --mode paper
```

Every order, fill and closed round-trip is logged to SQLite
(`data/tradify.db`). The daily summary reports: win rate, **net expectancy
per trade**, scratch rate (breakeven + flatten exits), stop-out rate, TP
rate, gross PnL, fees paid, net PnL, average spread at entry, average time
in trade, outcome distribution and a cumulative PnL sparkline.

The report ends with the one question that decides everything:

```
THE question — is net expectancy positive over the last 1000+ trades?
  Net expectancy over last 1000 trades: +0.0312 USD/trade (± 0.0198 SE)
  -> MAYBE — positive but within 2 standard errors of zero
```

Read it like this:

- **INSUFFICIENT SAMPLE** — keep paper trading; nothing else is meaningful.
- **NO** — the strategy is losing after fees. Do not go live. Look at the
  outcome distribution: a high stop-out rate means the vol band is too wide
  or the stop too tight; a high scratch rate with no TP hits means targets
  are too far for current volatility.
- **MAYBE** — positive but statistically indistinguishable from zero. More
  sample, or a bigger per-trade edge, is required.
- **YES** — positive and > 2 standard errors above zero over 1,000+ trades.
  This is the *minimum* bar for even discussing live mode.

`scratch rate` is tracked separately on purpose: breakeven exits are expected
and cheap, but if they dominate, the breakeven trigger (50% of target) is
too eager for the volatility you're trading in.

## 4. Live mode (deliberately hard to enable)

Live trading requires **both** an explicit flag **and** a confirmation
environment variable — there is no config option for it, and paper is the
default in every code path:

```bash
export MEXC_API_KEY=...
export MEXC_API_SECRET=...
export TRADIFY_LIVE_CONFIRM=YES
python -m tradify.run --live
```

`--live` without `TRADIFY_LIVE_CONFIRM=YES` refuses to start (exit code 2).

If a previous session hit the daily loss limit, a `.HALT_DAILY_LOSS`
sentinel file exists and the bot refuses to start (paper or live) until you
delete it by hand. That friction is intentional.

Additional startup protections (all automatic):

- **Daily limits survive restarts.** On startup the bot reloads today's
  realized PnL and stop-out streak from the trade DB, so a crash + restart
  cannot reset the daily loss counter or skip a cooldown.
- **Live reconciliation.** In live mode the bot cancels any stray open
  orders on the symbol and refuses to start if the free BTC balance looks
  like an orphaned position (override with `TRADIFY_IGNORE_BASE_BALANCE=YES`
  only if you intentionally hold BTC in the same account).
- **Exchange minimums.** Lot size, min amount and min notional from the
  live market metadata are enforced before every quote.

## Docker (recommended for soak runs)

The expectancy question needs 1,000+ trades, i.e. days of paper runtime.

```bash
docker compose up -d --build     # paper mode, restart unless-stopped
docker compose logs -f bot
docker compose exec bot python -m tradify.report
```

`data/`, `logs/` and `config.yaml` are mounted from the host, so the trade
DB outlives the container. Live mode is exactly as gated inside Docker as
outside it.

## Alerts (optional)

Set any of these env vars (host or `.env` next to `docker-compose.yml`):

```
TRADIFY_TELEGRAM_TOKEN + TRADIFY_TELEGRAM_CHAT_ID   # Telegram bot
TRADIFY_DISCORD_WEBHOOK                              # Discord webhook
```

You get a 🛑 message the moment the bot halts (kill switch, daily loss,
persistent API errors) and a 📊 summary at each UTC day rollover. Alerts are
fire-and-forget: an unreachable webhook can never stall the trading loop.

## Hosted dashboard (optional)

A JARVIS-style command deck is deployed at
**https://tradify-jarvis-deck.vercel.app** (source in `webapp/`). It always
shows a live BTC feed plus an in-browser paper sim; to make it show *this
bot's real results*, set:

```
SUPABASE_URL=https://<your-project>.supabase.co
SUPABASE_SERVICE_KEY=<service_role key>     # bot-side only, never in the page
```

The bot then mirrors every closed trade into the `tradify_trades` table
(local SQLite stays the source of truth), and the deck's SESSION ANALYTICS
panel switches from the sim to the real trade log automatically
(`?mode=paper|live|replay` picks the dataset). The page itself holds only
the public read-only key; row-level security blocks all writes.

## Record & replay (fast parameter iteration)

Instead of burning days of wall-clock per config change, record the feed
once and replay it against as many parameter sets as you like:

```bash
# record a tape (Ctrl-C or --duration to stop)
python -m tradify.record --out data/tape-$(date +%Y%m%d).jsonl.gz --duration 14400

# replay it through the strategy at full speed (event-time driven,
# deterministic, results land in data/replay.db under mode="replay")
python -m tradify.replay --tape data/tape-20260802.jsonl.gz
python -m tradify.replay --tape data/tape-20260802.jsonl.gz --config experiments/wider-stop.yaml
```

The replay prints the standard analytics report at the end, including the
**expectancy-by-conditions** table (spread and vol buckets at entry) — that
table is how you find out *which* market states are worth quoting, not just
whether the aggregate is positive.

## Configuration

All tunables live in [`config.yaml`](config.yaml) — offsets, target, stop
multiple, spread/volatility filters, notional, DB paths. Comments in the
file explain each knob. Risk limits in the file are inputs only and are
clamped by the hard-coded ceilings in `tradify/risk.py`.

Key economics to understand before touching knobs: with
`position_notional_usd: 2500` at a $110k BTC price you hold ~0.0227 BTC, so
`target_usd: 0.75` means the price must move `0.75 / 0.0227 ≈ $33` in your
favor. A stop-out at the default 1.5× multiple loses ~$1.13 of price **plus**
~$1.25 of taker fee (0.05% × $2,500). That is why `breakeven_covers_fees`
exists and why the expectancy report is net-only. Bigger notional = smaller
required price move for the same dollar target, but bigger taker fee on every
stop.

## Repo layout

```
tradify/
  config.py      # YAML loading + validation
  types.py       # Order/Fill/BookTop/enums
  marketdata.py  # rolling VWAP, 1-min realized vol, spread guard, filters
  risk.py        # HARD risk controls (clamped, sentinel halt, no martingale)
  broker.py      # Broker interface
  paper.py       # paper broker: trade-through fill simulation vs live book
  mexc.py        # live connector: fees, post-only, rate limits, backoff
  feed.py        # websocket/REST market data + disconnect watchdog
  strategy.py    # state machine + quoting/managing logic (sync, shared)
  engine.py      # async loop wiring feed/broker/strategy/storage
  storage.py     # SQLite: orders, fills, trades
  analytics.py   # daily summary, expectancy verdict, PnL curve
  run.py         # entrypoint (paper default, gated live)
  preflight.py   # environment/conditions check
  report.py      # analytics CLI
  record.py      # feed recorder -> JSONL tape
  replay.py      # deterministic tape replay through the strategy
  alerts.py      # Telegram/Discord halt + daily-summary alerts
  supasync.py    # optional Supabase mirror for the hosted dashboard
webapp/          # JARVIS-style command deck (deployed on Vercel)
voiceagent/      # AI voice sales agent (Twilio + Deepgram + Claude + ElevenLabs)
tests/           # pytest suite (fill simulation, state machine, risk, analytics)
```

## Voice sales agent

`voiceagent/` is a standalone module (unrelated to trading): an AI sales agent
that talks on real phone calls with a natural female Spanish voice, plus a web
portal to configure her persona, services, prices, objection handling and voice,
test her via chat, launch outbound calls and read transcripts. See
[voiceagent/README.md](voiceagent/README.md) for setup.

## Tests

```bash
pytest
```

The suite covers the paper fill model (touch ≠ fill, trade-through fills,
post-only rejection), the full TP/SL/breakeven/scratch trade lifecycles, the
hard risk clamps and daily-loss shutdown, and the analytics math.
