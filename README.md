# NIFTY 50 Volume/Movement Alert Bot

Twin of `sensex_volume_bot`, pointed at NSE instead of BSE. Same logic,
same rulebook gating, different index. Runs fully independently — its own
folder, own `token.json`, own trade log.

## What changed vs the Sensex bot

| | Sensex | Nifty |
|---|---|---|
| Exchange | `BFO` | `NFO` |
| Spot quote key | `BSE:SENSEX` | `NSE:NIFTY 50` |
| Instrument name | `SENSEX` | `NIFTY` |
| Strike step | 100 | 50 |
| Lot size | read live from instrument dump | read live from instrument dump |
| Scan range | 800 pts | 300 pts |
| Min volume | (your tuned value) | 300,000 (starting guess) |
| Expiry | auto-resolved (or pinned via `EXPIRY`) | auto-resolved (or pinned via `EXPIRY`) |

Everything else — `STOPLOSS_PCT`, `MAX_TRADES_PER_DAY`, `ACTIVE_WINDOWS`,
the direction-aware opposite-side redirect — is your playbook, not the
index, so it carries over unchanged.

## Files copied unchanged from sensex_volume_bot

- `kite_session.py`
- `alerts.py`
- `requirements.txt`
- `.env` / `.env.example`

## Files that changed

- `volume_config.py` — replaced (see table above)
- `start_volume_bot.bat` — Nifty labels + single-instance lock
- `levels_config.py` — **must be regenerated**, see below
- `volume_watcher.py` — fully config-driven: exchange, spot symbol, index
  name, strike step and expiry all come from `volume_config.py`, so the
  **same file works in both folders**. Copy it into `sensex_volume_bot` too.
- `rsi_filter.py` — RSI(14) + EMA(20) momentum verdict added to every alert
- `alerts.py` — email-only alerts (HTML + plain text), with an SMTP timeout
- `requirements.txt` — adds `pandas` (needed by the RSI filter)

## Setup

```
xcopy /E /I sensex_volume_bot nifty_volume_bot
cd nifty_volume_bot
rmdir /S /Q venv __pycache__
del token.json
del .nifty_volume_bot.lock 2>nul
```

Drop in the new `volume_config.py` and `start_volume_bot.bat`, then run
`start_volume_bot.bat`. It will build the venv on first run.

## levels_config.py

Do **not** copy the Sensex one. It contains hardcoded Sensex strikes
(77500, 78000, etc.) which are meaningless on a Nifty chain. Two options:

1. Run `level_scanner.py` against the Nifty chain before market open and
   let it write fresh levels — the same approve-then-write flow you use
   for Sensex.
2. Delete the file entirely if this bot genuinely doesn't read it. The
   volume bot was originally designed as a pure "what's hot right now"
   scanner with no level dependency.

If you do use the scanner, it needs the same treatment as the config:
strike step 50 instead of 100, and a narrower spot scan band (±250–300
rather than ±500).

## Single-instance lock

The batch file now holds an exclusive handle on `.nifty_volume_bot.lock`
for as long as the bot runs. Starting a second copy fails immediately with
a clear message instead of silently producing duplicate, conflicting
alerts. If the bot crashes hard, the lock releases when the window closes;
if a stale file ever blocks startup, just delete it.

## Running both bots

Two terminal windows, two folders. You will do the Kite login twice each
morning — once per folder, since each caches its own `token.json` against
the same Zerodha account. Alerts are distinguishable by the `[NIFTY]`
subject prefix.

`MAX_TRADES_PER_DAY` caps **ENTER NOW alerts** per day, counted from
`TRADE_LOG_FILE`, so restarting the bot does not reset it. The bot cannot see
your actual Kite orders, so this is an alert cap, not a true trade count.
It is enforced per bot: two bots running means two independent caps, and you
could get six alerts without either bot objecting.

## Mail alerts

`alerts.py` sends two kinds of email (no Telegram):

- **Trade alerts** -- formatted, high-priority HTML mail with entry, stoploss,
  lot cost, why it fired, and the RSI verdict colour-coded
  (green CONFIRMED, amber STRETCHED/CAUTION, red AGAINST).
- **Status mails** -- bot started, daily cap reached, bot failing
  (after `ERROR_ALERT_AFTER` failed scans, e.g. expired Kite token),
  bot recovered, bot stopped. Turn off with `STATUS_EMAILS = False`.

Setup in `.env` (Gmail): `SMTP_HOST=smtp.gmail.com`, `SMTP_PORT=587`,
`SMTP_USER` = your Gmail, `SMTP_PASSWORD` = a Gmail **App Password**,
`ALERT_EMAIL_TO` = one address or several separated by commas.

Test before market open:

```
python test_alert.py            # sends a sample alert + status mail
python test_alert.py --preview  # writes alert_preview.html, sends nothing
```

## Scheduled decision calls

At `SCHEDULED_CALL_TIMES` (default **09:16, 10:00, 11:30**) the bot emails one
briefing that combines six inputs and ends in BUY CE, BUY PE, or STAND ASIDE:

| Input | Module | Reads as |
|---|---|---|
| Open interest | `chain_analytics.py` | PCR, OI walls, OI added since open |
| Volume / momentum | `volume_watcher.py` | which side the volume is buying |
| RSI | `rsi_filter.py` | index momentum + EMA20 |
| Crude oil | `market_context.py` | Brent/WTI move; crude up = headwind |
| News tone | `market_context.py` | RSS headlines, keyword scored |
| Time decay / IV | `greeks.py` | Black-Scholes IV and theta per day |

Each input scores -1/0/+1 (OI can reach ±2). The scores are summed; below
`CALL_MIN_SCORE` the briefing says STAND ASIDE rather than forcing a trade.

These briefings are separate from the momentum alerts and are **not** limited
by `MAX_TRADES_PER_DAY` -- you get one per scheduled time, every trading day.

```
python test_alert.py --call   # sample briefing + call_preview.html
```

Known limits: news scoring is keyword matching, not comprehension; the
crude-to-Nifty link is weak intraday; IV is computed off spot rather than
futures, so treat it as indicative.

## Security

Never share or commit `.env` or `token.json`. `.env` holds your Kite API
secret and SMTP app password.
