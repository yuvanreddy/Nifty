"""
points_study.py -- for every bot alert, what each POINT target would have made.

    python points_study.py            # today's alerts
    python points_study.py --all      # every alert whose contract has not expired yet

For each alert in the trade log it replays the option's 1-minute candles from the
alert time to 15:19 and records, per lot:
    P10 / P15 / P20 / P25 / P30  -- sell at entry + N points
    T20                          -- sell at entry + 20 %
all with the same -20 % stop (if a candle touches both, the stop counts first)
and an exit at 15:19 if neither was hit.

Results go to points_study.csv (one row per alert, updated in place), and a
summary of every alert recorded so far is printed. Read-only: it never touches
the trade log, so it is safe to run while the bots are running.
Cron (after the 16:02 trade update):
    6 16 * * 1-5  cd $N && $N/venv/bin/python points_study.py >> $N/cron_points.log 2>&1
"""

import csv
import sys
import time as _time
from datetime import date, datetime, time, timedelta
from pathlib import Path

FOLDER = Path(__file__).parent
sys.path.insert(0, str(FOLDER))

import volume_config as cfg          # noqa: E402
import trend_backtest as tb          # noqa: E402

POINTS = [10, 15, 20, 25, 30]
PCT_TARGET = 20.0
STOP_PCT = getattr(cfg, "STOPLOSS_PCT", 20.0)
EXCHANGE = getattr(cfg, "EXCHANGE", "NFO")
TRADE_LOG = FOLDER / getattr(cfg, "TRADE_LOG_FILE", "nifty_trade_log.csv")
OUT = FOLDER / "points_study.csv"
EXIT_AT = time(15, 19)

PLANS = [f"P{p}" for p in POINTS] + [f"T{PCT_TARGET:g}"]
FIELDS = ["date", "time", "tradingsymbol", "type", "entry", "lot_size"] + \
         [f"{p}_{x}" for p in PLANS for x in ("result", "pnl_rs")]


def replay(candles, entry, target):
    stop = entry * (1 - STOP_PCT / 100)
    for c in candles:
        t = c["date"].strftime("%H:%M")
        if c["low"] <= stop:                       # stop first when both in one candle
            return f"SL {t}", stop - entry
        if c["high"] >= target:
            return f"HIT {t}", target - entry
        if c["date"].time() >= EXIT_AT:
            return f"EOD {t}", c["close"] - entry
    if candles:
        return f"EOD {candles[-1]['date'].strftime('%H:%M')}", candles[-1]["close"] - entry
    return "NO DATA", 0.0


def load_out():
    if not OUT.exists():
        return {}
    with OUT.open(newline="", encoding="utf-8") as f:
        return {(r["date"], r["time"], r["tradingsymbol"]): r for r in csv.DictReader(f)}


def main():
    kite = tb.kite_from_todays_token()
    if not kite:
        print("No Kite login for today (token.json) -- nothing done.")
        return 1
    with TRADE_LOG.open(newline="", encoding="utf-8-sig") as f:
        alerts = list(csv.DictReader(f))
    today = date.today().isoformat()
    if "--all" not in sys.argv:
        alerts = [r for r in alerts if r.get("date") == today]
    done = load_out()
    now = datetime.now().time()

    for r in alerts:
        key = (r["date"], r["time"], r["tradingsymbol"])
        if key in done and done[key].get(f"{PLANS[0]}_result", "").split(" ")[0] in ("SL", "HIT", "EOD") \
                and r["date"] != today:
            continue
        if r["date"] == today and now < EXIT_AT:
            print(f"{key}: market still open -- run after 15:20")
            continue
        if (r.get("expiry") and r["expiry"] < today) or \
                r["date"] < (date.today() - timedelta(days=10)).isoformat():
            continue                                   # expired: Kite has no minute data
        try:
            entry = float(r["entry"])
            lot = int(float(r.get("lot_size") or 0))
            k = f"{EXCHANGE}:{r['tradingsymbol'].strip()}"
            q = kite.ltp([k])
            if k not in q:
                q = kite.quote([k])
            if k not in q:
                print(f"{key}: not listed at Kite any more (expired) -- skipped")
                continue
            token = q[k]["instrument_token"]
        except Exception as e:
            print(f"{key}: could not look up the contract ({e.__class__.__name__}: {e}) -- skipped")
            continue
        d = datetime.strptime(r["date"], "%Y-%m-%d").date()
        start = datetime.combine(d, datetime.strptime(r["time"][:8], "%H:%M:%S").time())
        _time.sleep(0.4)                               # stay under Kite's 3 requests/second
        candles = kite.historical_data(token, start, datetime.combine(d, EXIT_AT), "minute")
        candles = [c for c in candles if c["date"].replace(tzinfo=None) >= start.replace(second=0)]
        row = {f: r.get(f, "") for f in FIELDS[:6]}
        for p in POINTS:
            res, pts = replay(candles, entry, entry + p)
            row[f"P{p}_result"], row[f"P{p}_pnl_rs"] = res, round(pts * lot)
        res, pts = replay(candles, entry, entry * (1 + PCT_TARGET / 100))
        row[f"{PLANS[-1]}_result"], row[f"{PLANS[-1]}_pnl_rs"] = res, round(pts * lot)
        done[key] = row
        print(f"{r['date']} {r['time'][:5]} {r['tradingsymbol']}: " +
              "  ".join(f"{p} {row[p + '_pnl_rs']:+}" for p in PLANS))

    rows = sorted(done.values(), key=lambda x: (x["date"], x["time"]))
    with OUT.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)

    if rows:
        print(f"\nAll {len(rows)} alerts in points_study.csv (1 lot each, before charges):")
        for p in PLANS:
            vals = [float(x[f"{p}_pnl_rs"] or 0) for x in rows]
            hits = sum(1 for x in rows if x[f"{p}_result"].startswith("HIT"))
            print(f"  {p:>4}: hit {hits:>3}/{len(rows)}  total Rs {sum(vals):>9,.0f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
