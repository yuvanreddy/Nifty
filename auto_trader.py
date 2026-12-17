"""
auto_trader.py -- turns the December rules into orders, on Kite.

    python auto_trader.py            # LOG mode (default): decides and logs every
                                     # order it WOULD place; sends nothing to Kite
    python auto_trader.py --live     # LIVE mode: real orders -- only works when
                                     # volume_config.py also has AUTO_MODE = "LIVE"
    python auto_trader.py --strategy ALL
                                     # TEST strategy: paper-trades EVERY bot alert
                                     # (all 3 slots, no trend filter) with the same
                                     # exits; LOG mode only. Its files end in _all.

Run it from cron at 09:58 on weekdays. It waits for today's 10:00 trend check
(trend_log.csv), then follows the rules below, then exits by itself.

THE RULES (all in volume_config.py, defaults shown in CONFIG below)
  1. Trade only if trend_log.csv says UP or DOWN for today. NO TREND -> no trade.
  2. Take the first bot alert (trade log) from 10:00 to 10:45 in that direction
     (UP -> CE, DOWN -> PE), premium >= Rs 80, and not already up 10%+ since
     the alert. One trade a day, never more.
  3. Size: 2 lots. Expiry day (the alert's contract expires today): 0 lots = skip.
  4. Right after the buy, a stop-loss order (-20%) is placed AT THE EXCHANGE for
     each lot, so you stay protected even if this server dies.
  5. Lot 1 is sold at +20% (T1).
     Lot 2 trails: once it is +50%, its exchange stop moves up to
     max(entry, 60% of the best price) and keeps following the best price.
  6. Exit everything if the index closes a 5-min candle back inside the
     09:15-09:30 opening range.
  7. 11:00 checkpoint: a lot in profit gets its stop moved up to the entry price;
     a lot in loss is closed.
  8. 15:15: anything still open is closed.
  9. Daily loss limit: once CLOSED losses reach Rs 6,000, no new trades that day
     (open trades keep their own stops; only an open loss of 2x the limit closes them).
 10. Kill switch: create a file named STOP_TRADING in this folder and the bot
     closes its positions and stops (touch STOP_TRADING).
     AUTO_SKIP_DATES skips whole days (RBI policy, Budget...).

Everything it does goes to auto_trades.csv and is emailed to you.
State is saved to auto_state.json, so a restart carries on where it left off.
"""

import csv
import json
import math
import sys
import time as _time
from datetime import date, datetime, time, timedelta
from pathlib import Path

FOLDER = Path(__file__).parent
sys.path.insert(0, str(FOLDER))

import volume_config as cfg          # noqa: E402
import trend_backtest as tb          # noqa: E402  (Kite login + index token)

try:
    import alerts                    # noqa: E402
except Exception:                    # email is optional
    alerts = None


# ---------------------------------------------------------------
# CONFIG -- override any of these in volume_config.py
# ---------------------------------------------------------------
def C(name, default):
    return getattr(cfg, name, default)


AUTO_MODE            = C("AUTO_MODE", "LOG")        # "LOG" or "LIVE"
LOTS                 = C("AUTO_LOTS", 2)
LOTS_ON_EXPIRY_DAY   = C("AUTO_LOTS_EXPIRY_DAY", 0)  # 0 = skip expiry days
MIN_PREMIUM          = C("AUTO_MIN_PREMIUM", 80.0)
ENTRY_FROM           = C("AUTO_ENTRY_FROM", "10:00")
ENTRY_UNTIL          = C("AUTO_ENTRY_UNTIL", "10:45")
MAX_CHASE_PCT        = C("AUTO_MAX_CHASE_PCT", 10.0)  # skip if already up this much
MAX_ALERT_AGE_MIN    = C("AUTO_MAX_ALERT_AGE_MIN", 5)  # ignore alerts older than this (restarts)
SL_PCT               = C("AUTO_SL_PCT", 20.0)
T1_PCT               = C("AUTO_T1_PCT", 20.0)
TRAIL_START_PCT      = C("AUTO_TRAIL_START_PCT", 50.0)
TRAIL_PCT            = C("AUTO_TRAIL_PCT", 40.0)
TRAIL_STEP_PCT       = C("AUTO_TRAIL_STEP_PCT", 2.0)  # min move before modifying the stop
CHECKPOINT           = C("AUTO_CHECKPOINT", "11:00")
SQUARE_OFF           = C("AUTO_SQUARE_OFF", "15:15")
DAILY_LOSS_LIMIT     = C("AUTO_DAILY_LOSS_LIMIT", 6000.0)
OR_EXIT              = C("AUTO_OR_EXIT", True)
SKIP_DATES           = set(C("AUTO_SKIP_DATES", []))  # e.g. ["2027-02-05"]
POLL_SECONDS         = C("AUTO_POLL_SECONDS", 3)
TREND_WAIT_UNTIL     = C("AUTO_TREND_WAIT_UNTIL", "10:20")
TAG                  = C("AUTO_TAG", "autotrader")
EXCHANGE             = C("EXCHANGE", "NFO")
INDEX_NAME           = C("INDEX_NAME", "NIFTY")
TRADE_LOG            = FOLDER / C("TRADE_LOG_FILE", f"{INDEX_NAME.lower()}_trade_log.csv")

STRATEGY             = C("AUTO_STRATEGY", "TREND")   # "TREND" or "ALL" (test)
ALL_MAX_TRADES       = C("AUTO_ALL_MAX_TRADES", 3)
ALL_ENTRY_FROM       = C("AUTO_ALL_ENTRY_FROM", "09:15")
ALL_ENTRY_UNTIL      = C("AUTO_ALL_ENTRY_UNTIL", "15:00")
ALL_DAILY_LOSS_LIMIT = C("AUTO_ALL_DAILY_LOSS_LIMIT", 18000.0)  # 3 trades x 2 lots: let each run its own exits

TREND_LOG = FOLDER / "trend_log.csv"
EVENT_LOG = FOLDER / "auto_trades.csv"       # renamed per strategy in main()
STATE     = FOLDER / "auto_state.json"
KILL_FILE = FOLDER / "STOP_TRADING"
TICK = 0.05


def hm(s):
    return datetime.strptime(s, "%H:%M").time()


def now():
    return datetime.now()


def tick_down(x):
    return round(math.floor(x / TICK + 1e-9) * TICK, 2)


def tick_up(x):
    return round(math.ceil(x / TICK - 1e-9) * TICK, 2)


# ---------------------------------------------------------------
# Logging + email
# ---------------------------------------------------------------
EVENT_FIELDS = ["date", "time", "mode", "strategy", "event", "symbol", "lot", "qty", "price", "pnl_rs", "detail"]
MODE_TXT = "LOG"


def log(event, symbol="", lot="", qty="", price="", pnl="", detail=""):
    row = {"date": date.today().isoformat(), "time": now().strftime("%H:%M:%S"),
           "mode": MODE_TXT, "strategy": STRATEGY, "event": event, "symbol": symbol, "lot": lot, "qty": qty,
           "price": price if price == "" else round(float(price), 2),
           "pnl_rs": pnl if pnl == "" else round(float(pnl)), "detail": detail}
    new = not EVENT_LOG.exists()
    with EVENT_LOG.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=EVENT_FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)
    print(f"[{row['time']}] {MODE_TXT} {event} {symbol} {lot} {qty} {price} {detail}".rstrip(),
          flush=True)


def mail(subject, body):
    try:
        if alerts and hasattr(alerts, "send_report"):
            alerts.send_report(f"[AUTO {MODE_TXT}{'' if STRATEGY == 'TREND' else ' ' + STRATEGY}] {subject}", body)
    except Exception as e:
        print(f"[warn] email failed: {e}")


# ---------------------------------------------------------------
# State (survives restarts)
# ---------------------------------------------------------------
def load_state():
    try:
        s = json.loads(STATE.read_text())
        if s.get("date") == date.today().isoformat():
            return s
    except Exception:
        pass
    return {"date": date.today().isoformat(), "phase": "START", "side": None,
            "positions": [], "realised": 0.0, "seen": [], "or_checked": ""}


def save_state(s):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=2))
    tmp.replace(STATE)


# ---------------------------------------------------------------
# Brokers: Paper (LOG mode) and Kite (LIVE mode) -- same interface
# ---------------------------------------------------------------
class PaperBroker:
    """Fills at the live price; stop orders 'trigger' when LTP touches them."""

    def __init__(self, kite):
        self.kite = kite
        self.orders = {}
        self.n = 0

    def ltp(self, sym):
        k = f"{EXCHANGE}:{sym}"
        return float(self.kite.ltp([k])[k]["last_price"])

    def buy(self, sym, qty):
        return qty, self.ltp(sym)

    def place_sl(self, sym, qty, trigger):
        self.n += 1
        oid = f"PAPER{self.n}"
        self.orders[oid] = {"sym": sym, "qty": qty, "trigger": trigger, "status": "OPEN", "avg": None}
        return oid

    def modify_sl(self, oid, trigger):
        self.orders[oid]["trigger"] = trigger

    def sl_status(self, oid, ltp=None):
        o = self.orders.get(oid)
        if not o:
            return "CANCELLED", None
        if o["status"] == "OPEN":
            p = ltp if ltp is not None else self.ltp(o["sym"])
            if p <= o["trigger"]:
                o["status"], o["avg"] = "FILLED", o["trigger"]
        return o["status"], o["avg"]

    def cancel(self, oid):
        st, _ = self.sl_status(oid)
        if st == "FILLED":
            return False
        self.orders[oid]["status"] = "CANCELLED"
        return True

    def sell(self, sym, qty):
        return self.ltp(sym)

    def funds(self):
        return float("inf")


class KiteBroker(PaperBroker):
    """Real orders. Exits are marketable limit orders that chase the price."""

    def __init__(self, kite):
        super().__init__(kite)
        self.v = kite.VARIETY_REGULAR

    def _place(self, **kw):
        return self.kite.place_order(variety=self.v, exchange=EXCHANGE, product=self.kite.PRODUCT_MIS,
                                     validity=self.kite.VALIDITY_DAY, tag=TAG, **kw)

    def _last(self, oid):
        h = self.kite.order_history(oid)
        return h[-1] if h else {}

    def _wait(self, oid, seconds):
        end = _time.time() + seconds
        o = {}
        while _time.time() < end:
            o = self._last(oid)
            if o.get("status") in ("COMPLETE", "CANCELLED", "REJECTED"):
                break
            _time.sleep(1)
        return o

    def buy(self, sym, qty):
        price = tick_up(self.ltp(sym) * 1.01)
        oid = self._place(tradingsymbol=sym, transaction_type=self.kite.TRANSACTION_TYPE_BUY,
                          quantity=qty, order_type=self.kite.ORDER_TYPE_LIMIT, price=price)
        o = self._wait(oid, 20)
        if o.get("status") not in ("COMPLETE", "CANCELLED", "REJECTED"):
            try:
                self.kite.cancel_order(self.v, oid)
            except Exception:
                pass
            o = self._wait(oid, 5)
        filled = int(o.get("filled_quantity") or 0)
        if o.get("status") == "REJECTED":
            raise RuntimeError(f"buy rejected: {o.get('status_message')}")
        return filled, float(o.get("average_price") or price)

    def place_sl(self, sym, qty, trigger):
        trigger = tick_down(trigger)
        return self._place(tradingsymbol=sym, transaction_type=self.kite.TRANSACTION_TYPE_SELL,
                           quantity=qty, order_type=self.kite.ORDER_TYPE_SL,
                           trigger_price=trigger, price=tick_down(trigger * 0.95))

    def modify_sl(self, oid, trigger):
        trigger = tick_down(trigger)
        self.kite.modify_order(self.v, oid, trigger_price=trigger, price=tick_down(trigger * 0.95))

    def sl_status(self, oid, ltp=None):
        o = self._last(oid)
        st = o.get("status", "")
        if st == "COMPLETE":
            return "FILLED", float(o.get("average_price") or 0)
        if st in ("CANCELLED", "REJECTED"):
            return "CANCELLED", None
        return "OPEN", None

    def cancel(self, oid):
        try:
            self.kite.cancel_order(self.v, oid)
        except Exception:
            pass
        o = self._wait(oid, 5)
        return o.get("status") != "COMPLETE"      # False = it had already filled

    def sell(self, sym, qty):
        p = tick_down(self.ltp(sym) * 0.99)
        oid = self._place(tradingsymbol=sym, transaction_type=self.kite.TRANSACTION_TYPE_SELL,
                          quantity=qty, order_type=self.kite.ORDER_TYPE_LIMIT, price=p)
        for cut in (0.97, 0.94, 0.90, 0.80):
            o = self._wait(oid, 5)
            if o.get("status") == "COMPLETE":
                return float(o.get("average_price") or p)
            if o.get("status") == "REJECTED":
                raise RuntimeError(f"exit rejected: {o.get('status_message')}")
            try:
                self.kite.modify_order(self.v, oid, price=tick_down(self.ltp(sym) * cut))
            except Exception:
                pass
        o = self._wait(oid, 10)
        if o.get("status") != "COMPLETE":
            raise RuntimeError("exit order not filled -- CHECK KITE NOW")
        return float(o.get("average_price") or p)

    def funds(self):
        m = self.kite.margins("equity")
        return float(m["available"].get("live_balance", m["available"].get("cash", 0)))


# ---------------------------------------------------------------
# Inputs: today's trend signal and the bot's alerts
# ---------------------------------------------------------------
def todays_trend():
    if not TREND_LOG.exists():
        return None
    with TREND_LOG.open(newline="", encoding="utf-8-sig") as f:
        rows = [r for r in csv.DictReader(f)
                if r.get("date") == date.today().isoformat() and r.get("check_time") == "10:00"]
    return rows[-1] if rows else None


def todays_alerts():
    if not TRADE_LOG.exists():
        return []
    try:
        with TRADE_LOG.open(newline="", encoding="utf-8-sig") as f:
            return [r for r in csv.DictReader(f) if r.get("date") == date.today().isoformat()]
    except Exception:
        return []


# ---------------------------------------------------------------
# The trader
# ---------------------------------------------------------------
class Trader:
    def __init__(self, kite, broker, state):
        self.kite, self.b, self.s = kite, broker, state
        # the index whose opening range trend_log.csv describes (Sensex folders:
        # set AUTO_INDEX_TOKEN = 265 in volume_config.py if trend_backtest is still Nifty's)
        self.index_token = C("AUTO_INDEX_TOKEN", getattr(tb, "NIFTY_TOKEN", None))
        if STRATEGY == "ALL":
            self.entry_from, self.entry_until, self.max_trades = ALL_ENTRY_FROM, ALL_ENTRY_UNTIL, ALL_MAX_TRADES
        else:
            self.entry_from, self.entry_until, self.max_trades = ENTRY_FROM, ENTRY_UNTIL, 1

    # ---- helpers ------------------------------------------------
    def save(self):
        save_state(self.s)

    @staticmethod
    def open_lots(pos):
        return [l for l in pos["lots"] if l["status"] == "OPEN"]

    def open_positions(self):
        return [p for p in self.s["positions"] if self.open_lots(p)]

    def unrealised(self, prices):
        return sum((prices[p["symbol"]] - p["entry"]) * l["qty"]
                   for p in self.open_positions() for l in self.open_lots(p))

    def close_lot(self, pos, lot, reason):
        """Cancel this lot's exchange stop, then sell -- never both."""
        sym = pos["symbol"]
        if self.b.cancel(lot["sl_id"]):
            px = self.b.sell(sym, lot["qty"])
            how = reason
        else:                                   # stop had already executed
            _, px = self.b.sl_status(lot["sl_id"])
            how = "stop-loss (filled at exchange)"
        pnl = (px - pos["entry"]) * lot["qty"]
        lot.update(status="CLOSED", exit=px, reason=how, pnl=pnl)
        self.s["realised"] += pnl
        log("EXIT", sym, lot["n"], lot["qty"], px, pnl, how)
        self.save()

    def close_all(self, reason, positions=None):
        for pos in positions or self.open_positions():
            for lot in self.open_lots(pos):
                try:
                    self.close_lot(pos, lot, reason)
                except Exception as e:
                    log("ERROR", pos["symbol"], lot["n"], detail=f"exit failed: {e}")
                    mail("EXIT FAILED -- check Kite now", f"{pos['symbol']} lot {lot['n']}: {e}")

    def loss_limit(self):
        return ALL_DAILY_LOSS_LIMIT if STRATEGY == "ALL" else DAILY_LOSS_LIMIT

    def limit_hit(self):
        if self.s["realised"] <= -self.loss_limit():
            if not self.s.get("limit_logged"):
                self.s["limit_logged"] = True
                log("LIMIT", detail=f"closed losses Rs {-self.s['realised']:.0f} reached the daily "
                                    f"limit -- no new trades today")
            return True
        return False

    # ---- the 10:00 trend signal (TREND strategy) -------------------
    def get_trend(self):
        while now().time() <= hm(TREND_WAIT_UNTIL):
            row = todays_trend()
            if row:
                return row
            _time.sleep(15)
        return None

    # ---- find alerts and buy ---------------------------------------
    def try_entry(self):
        want = None
        if STRATEGY == "TREND":
            want = "CE" if self.s["side"] == "UP" else "PE"
        for r in todays_alerts():
            if len(self.s["positions"]) >= self.max_trades:
                return
            key = f"{r.get('time', '')}|{r.get('tradingsymbol', '')}"
            if key in self.s["seen"]:
                continue
            sym = r.get("tradingsymbol", "")
            t = r.get("time", "")[:5]
            if not (self.entry_from <= t <= self.entry_until):
                continue
            self.s["seen"].append(key)
            self.save()
            try:
                at = datetime.combine(date.today(), datetime.strptime(r.get("time", "")[:8], "%H:%M:%S").time())
                age = (now() - at).total_seconds() / 60
            except ValueError:
                age = 0
            if age > MAX_ALERT_AGE_MIN:
                log("SKIP", sym, detail=f"alert {t}: {age:.0f} min old (bot was not running?)")
                continue
            entry_alert = float(r.get("entry") or 0)
            why = None
            if want and r.get("type") != want:
                why = f"{r.get('type')} is against today's trend"
            elif any(p["symbol"] == sym for p in self.open_positions()):
                why = "already holding this contract"
            elif entry_alert < MIN_PREMIUM:
                why = f"premium {entry_alert} below {MIN_PREMIUM}"
            lots = LOTS
            if not why and r.get("expiry") == date.today().isoformat():
                lots = LOTS_ON_EXPIRY_DAY
                if lots <= 0:
                    why = "expiry-day contract (AUTO_LOTS_EXPIRY_DAY = 0)"
            if not why:
                ltp = self.b.ltp(sym)
                if ltp > entry_alert * (1 + MAX_CHASE_PCT / 100):
                    why = f"already {ltp / entry_alert * 100 - 100:.0f}% above the alert price"
            if why:
                log("SKIP", sym, detail=f"alert {t}: {why}")
                continue
            self.enter(sym, int(r.get("lot_size") or 0), lots, t)

    def enter(self, sym, lot_size, lots, alert_time):
        qty = lot_size * lots
        if qty <= 0:
            log("SKIP", sym, detail="lot size unknown")
            return
        need = self.b.ltp(sym) * qty * 1.05
        if self.b.funds() < need:
            log("SKIP", sym, detail=f"not enough funds for Rs {need:.0f}")
            return
        filled, avg = self.b.buy(sym, qty)
        if filled <= 0:
            log("SKIP", sym, detail="buy not filled")
            return
        lots = filled // lot_size
        pos = {"symbol": sym, "entry": avg, "lot_size": lot_size, "alert": alert_time,
               "checkpoint_done": False, "lots": []}
        self.s["positions"].append(pos)
        log("ENTRY", sym, "", filled, avg, detail=f"alert {alert_time}; {lots} lot(s)")
        for n in range(1, lots + 1):
            plan = "TRAIL" if (lots > 1 and n > 1) else "T1"
            trig = avg * (1 - SL_PCT / 100)
            sl_id = self.b.place_sl(sym, lot_size, trig)
            pos["lots"].append({"n": n, "qty": lot_size, "plan": plan, "sl_id": sl_id,
                                "trigger": tick_down(trig), "peak": avg, "status": "OPEN"})
            log("STOP", sym, n, lot_size, tick_down(trig),
                detail=f"{'exchange stop placed' if MODE_TXT == 'LIVE' else 'stop (simulated)'} ({plan})")
        self.save()
        mail(f"ENTRY {sym} @ {avg:.2f}",
             f"Bought {filled} of {sym} at {avg:.2f} (alert {alert_time}).\n"
             f"Stop -{SL_PCT:.0f}% at {tick_down(avg * (1 - SL_PCT / 100))} on every lot.\n"
             f"Lot 1 target +{T1_PCT:.0f}% = {tick_up(avg * (1 + T1_PCT / 100))}; "
             f"other lots trail after +{TRAIL_START_PCT:.0f}%.")

    # ---- manage open positions -----------------------------------
    def index_back_inside(self, trend):
        """True if the last completed 5-min index candle closed back inside the opening range."""
        if not (OR_EXIT and trend and self.index_token and trend.get("or_low")):
            return False
        t = now()
        bar_end = t.replace(second=0, microsecond=0, minute=t.minute - t.minute % 5)
        key = bar_end.strftime("%H:%M")
        if key == self.s["or_checked"] or t.second < 5:
            return False
        self.s["or_checked"] = key
        start = datetime.combine(date.today(), time(9, 15))
        bars = [c for c in self.kite.historical_data(self.index_token, start, bar_end, "5minute")
                if c["date"].replace(tzinfo=None) < bar_end - timedelta(minutes=4)]
        if not bars:
            return False
        close = float(bars[-1]["close"])
        mid = (float(trend["or_low"]) + float(trend["or_high"])) / 2
        if abs(close - mid) / mid > 0.05:          # wrong index for this folder -- don't act on it
            if not self.s.get("or_warned"):
                self.s["or_warned"] = True
                log("WARN", detail=f"index token {self.index_token} ({close}) does not match the "
                                   f"opening range ({mid:.0f}) -- opening-range exit disabled")
            return False
        if self.s["side"] == "DOWN":
            return close > float(trend["or_low"])
        return close < float(trend["or_high"])

    def manage(self, trend):
        positions = self.open_positions()
        if not positions:
            return
        prices = {p["symbol"]: self.b.ltp(p["symbol"]) for p in positions}

        # stops that executed at the exchange
        for pos in positions:
            ltp = prices[pos["symbol"]]
            for lot in self.open_lots(pos):
                st, px = self.b.sl_status(lot["sl_id"], ltp)
                if st == "FILLED":
                    pnl = (px - pos["entry"]) * lot["qty"]
                    lot.update(status="CLOSED", exit=px, reason="stop-loss", pnl=pnl)
                    self.s["realised"] += pnl
                    log("EXIT", pos["symbol"], lot["n"], lot["qty"], px, pnl, "stop-loss / trail stop")
                elif st == "CANCELLED":
                    log("ERROR", pos["symbol"], lot["n"], detail="exchange stop was cancelled -- replacing it")
                    lot["sl_id"] = self.b.place_sl(pos["symbol"], lot["qty"], lot["trigger"])
        self.save()
        if not self.open_positions():
            return

        t = now().time()
        if KILL_FILE.exists():
            self.close_all("kill switch (STOP_TRADING file)")
            return
        if t >= hm(SQUARE_OFF):
            self.close_all(f"{SQUARE_OFF} square-off")
            return
        # Daily loss limit: closed (realised) losses stop NEW entries; open trades keep
        # their own stops. Only a crash-style drop of 2x the limit closes open trades.
        limit = self.loss_limit()
        if self.s["realised"] + self.unrealised(prices) <= -2 * limit:
            self.close_all(f"emergency: open loss beyond 2x the daily limit (Rs {2 * limit:.0f})")
            return
        if STRATEGY == "TREND":
            try:
                if self.index_back_inside(trend):
                    self.close_all("index closed back inside the opening range")
                    return
            except Exception as e:
                print(f"[warn] index check failed: {e}")

        for pos in self.open_positions():
            sym, entry, ltp = pos["symbol"], pos["entry"], prices[pos["symbol"]]
            for lot in self.open_lots(pos):
                lot["peak"] = max(lot["peak"], ltp)
                if lot["plan"] == "T1" and ltp >= entry * (1 + T1_PCT / 100):
                    self.close_lot(pos, lot, f"T1 +{T1_PCT:.0f}%")
                    continue
                if lot["plan"] == "TRAIL" and lot["peak"] >= entry * (1 + TRAIL_START_PCT / 100):
                    new = tick_down(max(entry, lot["peak"] * (1 - TRAIL_PCT / 100)))
                    if new >= lot["trigger"] + entry * TRAIL_STEP_PCT / 100 and new < ltp:
                        self.b.modify_sl(lot["sl_id"], new)
                        log("TRAIL", sym, lot["n"], lot["qty"], new,
                            detail=f"stop raised (best {lot['peak']:.2f})")
                        lot["trigger"] = new
            if not pos["checkpoint_done"] and t >= hm(CHECKPOINT):
                pos["checkpoint_done"] = True
                for lot in self.open_lots(pos):
                    if ltp > entry:
                        new = tick_down(entry)
                        if new > lot["trigger"] and new < ltp:
                            self.b.modify_sl(lot["sl_id"], new)
                            lot["trigger"] = new
                            log("CHECKPOINT", sym, lot["n"], lot["qty"], new,
                                detail="in profit: stop moved to entry")
                    else:
                        self.close_lot(pos, lot, f"{CHECKPOINT} checkpoint: not in profit")
        self.save()

    # ---- the day --------------------------------------------------
    def run(self):
        if date.today().isoformat() in SKIP_DATES:
            log("SKIP", detail="date is in AUTO_SKIP_DATES")
            return
        if self.s["phase"] == "DONE":
            print("Already done for today.")
            return
        trend = None
        if STRATEGY == "TREND":
            trend = self.get_trend()
            if not trend:
                log("SKIP", detail=f"no 10:00 trend check found by {TREND_WAIT_UNTIL}")
                return
            if trend["signal"] not in ("UP", "DOWN"):
                log("NO TRADE", detail=f"10:00 check: {trend['signal']}")
                self.s["phase"] = "DONE"
                self.save()
                return
            if self.s["phase"] == "START":
                self.s["side"] = trend["signal"]
                log("TREND", detail=f"{trend['signal']} -- waiting for a "
                                    f"{'CE' if trend['signal'] == 'UP' else 'PE'} alert until {ENTRY_UNTIL}")
        elif self.s["phase"] == "START":
            log("START", detail=f"test: every alert {ALL_ENTRY_FROM}-{ALL_ENTRY_UNTIL}; "
                                f"up to {ALL_MAX_TRADES} trades")
        self.s["phase"] = "RUNNING"
        self.save()

        while True:
            t = now().time()
            accepting = (t <= hm(self.entry_until) and t < hm(SQUARE_OFF)
                         and len(self.s["positions"]) < self.max_trades and not KILL_FILE.exists()
                         and not self.limit_hit())
            if accepting:
                try:
                    self.try_entry()
                except Exception as e:
                    log("ERROR", detail=f"entry failed: {e}")
                    mail("ENTRY ERROR", str(e))
            try:
                self.manage(trend)
            except Exception as e:
                print(f"[warn] manage: {e}", flush=True)
            if not accepting and not self.open_positions():
                break
            self.save()
            _time.sleep(POLL_SECONDS)
        self.s["phase"] = "DONE"
        self.save()
        self.summary()

    def summary(self):
        if not self.s["positions"]:
            log("NO TRADE", detail="no qualifying alert today")
            return
        lines = [f"{STRATEGY} strategy, {MODE_TXT} mode", ""]
        for p in self.s["positions"]:
            lines.append(f"{p['symbol']}  alert {p['alert']}  entry {p['entry']:.2f}")
            for l in p["lots"]:
                lines.append(f"   lot {l['n']} ({l['plan']}): exit {l.get('exit', 0):.2f}  "
                             f"Rs {l.get('pnl', 0):,.0f}  -- {l.get('reason', 'open')}")
        lines += ["", f"Day P&L before charges: Rs {self.s['realised']:,.0f}"]
        mail(f"DAY DONE  Rs {self.s['realised']:,.0f}", "\n".join(lines))
        print("\n".join(lines))


def main():
    global MODE_TXT, STRATEGY, EVENT_LOG, STATE
    if "--strategy" in sys.argv:
        i = sys.argv.index("--strategy")
        STRATEGY = sys.argv[i + 1].upper() if i + 1 < len(sys.argv) else STRATEGY
    if STRATEGY not in ("TREND", "ALL"):
        print(f"Unknown strategy {STRATEGY} -- use TREND or ALL")
        return 2
    if STRATEGY == "ALL":
        EVENT_LOG = FOLDER / "auto_trades_all.csv"
        STATE = FOLDER / "auto_state_all.json"
    live = "--live" in sys.argv
    if live and AUTO_MODE != "LIVE":
        print('--live given, but volume_config.py does not say AUTO_MODE = "LIVE". Staying in LOG mode.')
        live = False
    if live and STRATEGY == "ALL":
        print("The ALL strategy is a test -- it only runs in LOG mode.")
        live = False
    MODE_TXT = "LIVE" if live else "LOG"
    kite = None
    for _ in range(20):                         # the 08:50 login may still be finishing
        kite = tb.kite_from_todays_token()
        if kite:
            break
        _time.sleep(30)
    if not kite:
        log("ERROR", detail="no Kite login for today (token.json)")
        mail("NOT RUNNING", "No Kite login for today -- auto_trader did not start.")
        return 1
    broker = KiteBroker(kite) if live else PaperBroker(kite)
    print(f"auto_trader {STRATEGY} strategy, {MODE_TXT} mode, {INDEX_NAME} on {EXCHANGE}, "
          f"{LOTS} lot(s).", flush=True)
    Trader(kite, broker, load_state()).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
