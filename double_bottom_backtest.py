"""
double_bottom_backtest.py -- does "the second test of the low holds, then it rallies"
really work on Nifty?  (and the mirror image: double top -> fall)

    python double_bottom_backtest.py          # last 365 days
    python double_bottom_backtest.py 180      # last 180 days

THE PATTERN (5-minute Nifty candles, 09:30-14:45)
  DOUBLE BOTTOM -> buy a CALL
    1. First bottom  = the day's lowest low so far.
    2. A real bounce = Nifty rises at least BOUNCE_PCT above that low.
    3. Second bottom = at least GAP_BARS candles after the first, a candle's low comes
       back within TOL_PCT of the first low WITHOUT a candle closing below it.
    4. Entry         = the first 5-min CLOSE above the neckline (the highest high
       between the two bottoms). Not before -- the pattern has to confirm.
    5. Stop          = just below the lower of the two bottoms.
       Target        = the neckline height added above the neckline (measured move).
       Otherwise exit at 15:15.
  DOUBLE TOP -> buy a PUT: the same, upside down.
  One trade per pattern side per day (the first one).

WHAT IT REPORTS
  win rate, average index points, Rs per trade for 1 lot (points x 0.5 delta x 65),
  split by: entry time, the day's 10:00 trend check, whether the bottom/top was at a
  Fibonacci pivot level (S1/S2 or R1/R2, like your TradingView chart), and settings.
  Every trade goes to double_bottom_trades.csv.

Index points only -- option premiums add time decay and spread, so real results will
be somewhat lower. Read-only: it places no orders.
"""

import csv
import sys
from collections import defaultdict
from datetime import time
from pathlib import Path

FOLDER = Path(__file__).parent
sys.path.insert(0, str(FOLDER))
import trend_backtest as tb          # noqa: E402  (Kite login, 5-min data, 10:00 trend check)

START, LAST_ENTRY, EXIT_AT = time(9, 30), time(14, 45), time(15, 15)
DELTA, LOT = 0.5, 65
PIVOT_NEAR_PCT = 0.15                 # bottom within 0.15% of S1/S2 counts as "at a pivot"
STOP_BUFFER_PCT = 0.05

DEFAULT = dict(tol=0.10, gap=3, bounce=0.15)
GRID = [dict(tol=t, gap=g, bounce=b) for t in (0.05, 0.10, 0.15) for g in (3, 6) for b in (0.15, 0.25)]


def fib_pivots(prev_bars):
    h = max(b[2] for b in prev_bars)
    l = min(b[3] for b in prev_bars)
    c = prev_bars[-1][4]
    p = (h + l + c) / 3
    r = h - l
    return {"S1": p - 0.382 * r, "S2": p - 0.618 * r, "S3": p - r,
            "R1": p + 0.382 * r, "R2": p + 0.618 * r, "R3": p + r, "P": p}


def near_level(price, piv, names):
    for n in names:
        if abs(price - piv[n]) / price * 100 <= PIVOT_NEAR_PCT:
            return n
    return ""


def find(bars, side, tol, gap, bounce):
    """First confirmed double bottom (side=+1) or double top (side=-1) of the day.
    Returns dict(entry_i, entry, stop, target, first, second, neckline) or None."""
    s = side
    # flip the series for tops so the same code finds both
    lo = [b[3] if s > 0 else -b[2] for b in bars]
    hi = [b[2] if s > 0 else -b[3] for b in bars]
    cl = [b[4] if s > 0 else -b[4] for b in bars]
    n = len(bars)
    i1 = None
    for i in range(n):
        t = bars[i][0]
        if t > LAST_ENTRY:
            break
        tol_abs = abs(lo[i1]) * tol / 100 if i1 is not None else 0
        if i1 is None or lo[i] < lo[i1] - tol_abs or (lo[i] < lo[i1] and i - i1 < gap):
            i1 = i                                     # new first bottom (clearly lower)
            continue
        if i - i1 < gap or t < START or lo[i] > lo[i1] + tol_abs or cl[i] < lo[i1] - tol_abs:
            continue
        neck = max(hi[i1 + 1:i]) if i > i1 + 1 else None
        if neck is None or (neck - lo[i1]) < abs(lo[i1]) * bounce / 100:
            continue
        bottom = min(lo[i1], lo[i])
        for k in range(i + 1, n):                      # wait for a close above the neckline
            if bars[k][0] > LAST_ENTRY or cl[k] < bottom:
                break
            if cl[k] > neck:
                f = (lambda x: x) if s > 0 else (lambda x: -x)
                stop = bottom - abs(bottom) * STOP_BUFFER_PCT / 100
                return dict(entry_i=k, entry=f(cl[k]), stop=f(stop), target=f(neck + (neck - bottom)),
                            first=f(lo[i1]), second=f(lo[i]), neckline=f(neck),
                            t1=bars[i1][0], t2=bars[i][0], t_entry=bars[k][0])
        if lo[i] < lo[i1]:
            i1 = i
    return None


def play(bars, sig, side):
    """Index points (positive = profit) for 'target' and 'hold' exits, plus how it ended."""
    e, st, tg = sig["entry"], sig["stop"], sig["target"]
    res = {}
    after = [b for b in bars[sig["entry_i"] + 1:] if b[0] <= EXIT_AT]
    if not after:
        return None
    last = after[-1][4]
    # target plan: stop first if a candle touches both
    out, how = None, "EOD"
    for b in after:
        if (b[3] <= st) if side > 0 else (b[2] >= st):
            out, how = (st - e) * side, "STOP"
            break
        if (b[2] >= tg) if side > 0 else (b[3] <= tg):
            out, how = (tg - e) * side, "TARGET"
            break
    res["target"] = out if out is not None else (last - e) * side
    res["how"] = how
    # hold plan: stop or 15:15
    out = None
    for b in after:
        if (b[3] <= st) if side > 0 else (b[2] >= st):
            out = (st - e) * side
            break
    res["hold"] = out if out is not None else (last - e) * side
    res["risk"] = abs(e - st)
    return res


def run(nifty, bank, p):
    days = sorted(nifty)
    trades = []
    for di in range(1, len(days)):
        d = days[di]
        bars = nifty[d]
        if len(bars) < 30:
            continue
        piv = fib_pivots(nifty[days[di - 1]])
        trend, _ = tb.signal(bars, bank.get(d), time(10, 0), 0.3, True)
        for side in (1, -1):
            sig = find(bars, side, p["tol"], p["gap"], p["bounce"])
            if not sig:
                continue
            r = play(bars, sig, side)
            if not r:
                continue
            day_trend = "NO TREND" if not trend else ("WITH" if (trend == "UP") == (side > 0) else "AGAINST")
            lvl = near_level(min(sig["first"], sig["second"]) if side > 0 else max(sig["first"], sig["second"]),
                             piv, ("S1", "S2", "S3") if side > 0 else ("R1", "R2", "R3"))
            trades.append(dict(date=d.isoformat(), pattern="DOUBLE BOTTOM -> CE" if side > 0 else "DOUBLE TOP -> PE",
                               first_time=sig["t1"].strftime("%H:%M"), second_time=sig["t2"].strftime("%H:%M"),
                               entry_time=sig["t_entry"].strftime("%H:%M"), entry=round(sig["entry"], 2),
                               stop=round(sig["stop"], 2), target=round(sig["target"], 2),
                               risk_pts=round(r["risk"], 1), result=r["how"],
                               target_pts=round(r["target"], 1), hold_pts=round(r["hold"], 1),
                               trend_1000=day_trend, pivot=lvl or "-"))
    return trades


def stats(rows, key="target_pts"):
    if not rows:
        return "   no trades"
    v = [r[key] for r in rows]
    wins = sum(1 for x in v if x > 0)
    avg = sum(v) / len(v)
    return (f"{len(v):>4} trades  win {wins / len(v) * 100:>3.0f}%  avg {avg:+6.1f} pts  "
            f"total {sum(v):+8.0f} pts  ~Rs {avg * DELTA * LOT:+6.0f}/trade (1 lot)")


def report(trades, title):
    print("=" * 100)
    print(title)
    print("=" * 100)
    for pat in ("DOUBLE BOTTOM -> CE", "DOUBLE TOP -> PE"):
        rows = [t for t in trades if t["pattern"] == pat]
        print(f"\n{pat}")
        print(f"  target exit   {stats(rows, 'target_pts')}")
        print(f"  hold to 15:15 {stats(rows, 'hold_pts')}")
        print("  -- by entry time (target exit)")
        for lab, a, b in (("before 10:00", "00:00", "09:59"), ("10:00-11:59", "10:00", "11:59"),
                          ("12:00-14:45", "12:00", "23:59")):
            print(f"     {lab:<13}{stats([t for t in rows if a <= t['entry_time'] <= b])}")
        print("  -- by the day's 10:00 trend check")
        for lab in ("NO TREND", "WITH", "AGAINST"):
            print(f"     {lab:<13}{stats([t for t in rows if t['trend_1000'] == lab])}")
        print("  -- bottom/top at a Fibonacci pivot level?")
        print(f"     {'at a level':<13}{stats([t for t in rows if t['pivot'] != '-'])}")
        print(f"     {'not at one':<13}{stats([t for t in rows if t['pivot'] == '-'])}")
        how = defaultdict(int)
        for t in rows:
            how[t["result"]] += 1
        print(f"  -- how they ended: {dict(how)}")


def main():
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 365
    kite = tb.kite_from_todays_token()
    if not kite:
        print("No Kite login for today (token.json). Start the bot once, then run this again.")
        return 1
    print(f"Fetching {days} days of 5-min Nifty and Bank Nifty from Kite ...")
    nifty = tb.fetch(kite, tb.NIFTY_TOKEN, days)
    bank = tb.fetch(kite, tb.BANK_TOKEN, days)
    print(f"{len(nifty)} sessions, {min(nifty)} to {max(nifty)}\n")

    trades = run(nifty, bank, DEFAULT)
    report(trades, f"DEFAULT SETTINGS: second bottom within {DEFAULT['tol']}% of the first, "
                   f"{DEFAULT['gap'] * 5}+ min apart, bounce {DEFAULT['bounce']}%+")

    print("\n" + "=" * 100)
    print("SETTINGS GRID (target exit, both patterns together)")
    print("=" * 100)
    for p in GRID:
        t = run(nifty, bank, p)
        print(f"  tol {p['tol']:.2f}%  gap {p['gap'] * 5:>2} min  bounce {p['bounce']:.2f}%   {stats(t)}")

    out = FOLDER / "double_bottom_trades.csv"
    if trades:
        with out.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=list(trades[0]))
            w.writeheader()
            w.writerows(trades)
        print(f"\nEvery trade (default settings) saved to {out.name}")
    print("Index points only: option time decay and spreads will reduce real results.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
