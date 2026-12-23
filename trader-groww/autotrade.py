#!/usr/bin/env python3
"""Groww auto-trader: opening-range breakouts on NSE F&O stocks, bought and sold by itself,
inside hard limits. Standard library only. Runs on your own computer with your own keys.

    python3 autotrade.py init                  # write trader/groww-auto.json (paper mode, limits)
    python3 autotrade.py run                   # trade today until the flat-by time, then stop
    python3 autotrade.py status                # today's trades and P&L
    touch trader/STOP                          # kill switch: no new trades, flatten what it holds

PAPER by default ("live": false): fills are simulated at the last candle's close. Real orders
go to Groww only when you set "live": true in trader/groww-auto.json yourself.

One cycle, each 5-minute bar (about 20 seconds after it closes):
  1. Kill switch, daily loss limit, trade count and the no-new-entries time are checked first.
  2. Scan the universe (fno by default) for an opening-range breakout that fired on the bar
     that just closed. Pick one: the earliest in the list that sizes to at least 1 share
     and is not already traded today.
  3. BUY at MARKET, intraday (MIS), the planned quantity.
  4. Once the position shows in Groww, place an OCO SELL: target LIMIT at the target, stop
     SL_M at the stop. If the fill is already past the stop or target, sell at MARKET.
  5. Watch the position. When it is flat, record the realised P&L.
  6. At the flat-by time (15:10): cancel the OCO and sell what is still held at MARKET.

Limits (trader/groww-auto.json): max_loss_per_trade, max_daily_loss, max_trades_per_day,
capital, no_entries_after, flat_by. A day stops trading once realised loss reaches
max_daily_loss. Slippage and gaps can make a loss bigger than planned: a stop is not a
guarantee. Day trading loses most people money. Not financial advice.
"""

import argparse
import datetime
import json
import math
import os
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import groww as G  # noqa: E402
import charges as C  # noqa: E402

CONFIG = os.path.join("trader", "groww-auto.json")
STATE = os.path.join("trader", "state", "groww-auto.json")
STOP_FILE = os.path.join("trader", "STOP")

DEFAULTS = {
    "live": False,
    "universe": "fno",
    "symbols": [],
    "capital": 100000,
    "max_loss_per_trade": 500,
    "max_daily_loss": 1000,
    "max_trades_per_day": 2,
    "or_minutes": 15,
    "stop": "or-mid",
    "target_r": 2.5,
    "no_entries_after": "13:30",
    "flat_by": "15:10",
    "pause": 0.2,
    "whole_rupee_prices": True,
}


def log(msg, now=None):
    t = (now or G.now_ist()).strftime("%H:%M:%S")
    line = "%s %s" % (t, msg)
    print(line, flush=True)
    os.makedirs(os.path.join("trader", "state"), exist_ok=True)
    with open(os.path.join("trader", "state", "groww-auto.log"), "a", encoding="utf-8") as fh:
        fh.write("%s %s\n" % ((now or G.now_ist()).strftime("%Y-%m-%d"), line))


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save_json(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
    os.replace(tmp, path)


def ref_id():
    return "dts" + uuid.uuid4().hex[:15]


# ---------------------------------------------------------------- brokers

class LiveBroker(object):
    """Real Groww orders. Every call is logged."""
    live = True

    def __init__(self, token):
        self.hdr = {"Authorization": "Bearer " + token, "Accept": "application/json", "X-API-VERSION": "1.0",
                    "Content-Type": "application/json"}

    def _post(self, path, body):
        doc = G._request("POST", G.API + path, self.hdr, body)
        if doc.get("status") and doc["status"] != "SUCCESS":
            raise G.GrowwError("Groww refused %s: %s" % (path, json.dumps(doc)[:300]))
        return doc.get("payload", doc)

    def _get(self, path):
        doc = G._request("GET", G.API + path, self.hdr)
        return doc.get("payload", doc)

    def market(self, sym, side, qty, last=None):
        p = self._post("/v1/order/create", {
            "trading_symbol": sym, "quantity": int(qty), "validity": "DAY", "exchange": "NSE",
            "segment": "CASH", "product": "MIS", "order_type": "MARKET", "transaction_type": side,
            "order_reference_id": ref_id()})
        return p.get("groww_order_id"), p.get("order_status")

    def position(self, sym):
        """-> (net quantity, average price, realised pnl) for the intraday CASH position."""
        p = self._get("/v1/positions/trading-symbol?trading_symbol=%s&segment=CASH"
                      % G.urllib.parse.quote(sym))
        rows = p.get("positions", p) if isinstance(p, dict) else p
        if isinstance(rows, dict):
            rows = [rows]
        qty, avg, pnl = 0, None, 0.0
        for r in rows or []:
            if r.get("trading_symbol", sym) != sym:
                continue
            qty += int(r.get("quantity") or 0)
            avg = r.get("net_price") or r.get("net_carry_forward_price") or avg
            pnl += float(r.get("realised_pnl") or 0)
        return qty, (float(avg) if avg else None), pnl

    def ltp(self, sym):
        p = self._get("/v1/live-data/ltp?segment=CASH&exchange_symbols=NSE_%s" % G.urllib.parse.quote(sym))
        v = p.get("NSE_" + sym) if isinstance(p, dict) else None
        return float(v) if v is not None else None

    def oco(self, sym, qty, target, stop):
        p = self._post("/v1/order-advance/create", {
            "reference_id": ref_id(), "smart_order_type": "OCO", "segment": "CASH", "trading_symbol": sym,
            "quantity": int(qty), "net_position_quantity": int(qty), "transaction_type": "SELL",
            "target": {"trigger_price": "%.2f" % target, "order_type": "LIMIT", "price": "%.2f" % target},
            "stop_loss": {"trigger_price": "%.2f" % stop, "order_type": "SL_M"},
            "product_type": "MIS", "exchange": "NSE", "duration": "DAY"})
        return p.get("smart_order_id")

    def cancel_oco(self, oco_id):
        try:
            self._post("/v1/order-advance/cancel/CASH/OCO/%s" % oco_id, {})
        except G.GrowwError as e:
            return str(e)
        return None

    def rejected_sell(self, sym):
        """-> the reason if any of today's SELL orders for sym was rejected (e.g. an OCO leg), else None."""
        p = self._get("/v1/order/list?segment=CASH&page=0&page_size=100")
        rows = p.get("order_list", p) if isinstance(p, dict) else p
        for o in rows or []:
            if (o.get("trading_symbol") == sym and o.get("transaction_type") == "SELL"
                    and str(o.get("order_status", "")).upper() in ("REJECTED", "FAILED")):
                return o.get("remark") or o.get("order_status")
        return None


class PaperBroker(object):
    """Simulated fills at the last close; the OCO is checked against each new 5-minute bar."""
    live = False

    def __init__(self, state):
        self.book = state.setdefault("paper_book", {})

    def market(self, sym, side, qty, last=None):
        pos = self.book.setdefault(sym, {"qty": 0, "avg": None, "pnl": 0.0})
        if side == "BUY":
            pos["avg"], pos["qty"] = last, pos["qty"] + qty
        else:
            pos["pnl"] += (last - pos["avg"]) * qty
            pos["qty"] -= qty
        return "paper-" + ref_id(), "EXECUTED"

    def ltp(self, sym):
        return None  # paper fills at the plan price

    def position(self, sym):
        pos = self.book.get(sym) or {"qty": 0, "avg": None, "pnl": 0.0}
        return pos["qty"], pos["avg"], pos["pnl"]

    def oco(self, sym, qty, target, stop):
        self.book[sym]["oco"] = {"target": target, "stop": stop}
        return "paper-oco-" + sym

    def rejected_sell(self, sym):
        return None

    def cancel_oco(self, oco_id):
        for pos in self.book.values():
            pos.pop("oco", None)
        return None

    def on_bar(self, sym, bar):
        """Fill the paper OCO: the stop first if the bar touched both (the cautious reading)."""
        pos = self.book.get(sym)
        if not pos or not pos.get("oco") or pos["qty"] <= 0:
            return None
        o = pos["oco"]
        if bar["l"] <= o["stop"]:
            px = min(o["stop"], bar["o"])
        elif bar["h"] >= o["target"]:
            px = max(o["target"], bar["o"])
        else:
            return None
        self.market(sym, "SELL", pos["qty"], last=px)
        pos.pop("oco", None)
        return px


# ---------------------------------------------------------------- the day

class Day(object):
    def __init__(self, cfg, state, src, broker, today):
        self.cfg, self.src, self.broker, self.today = cfg, src, broker, today
        day = state.get("days", {}).setdefault(today.isoformat(), {"trades": [], "realised": 0.0})
        self.state, self.d = state, day
        self.skipped = set()
        self.ticks = {}

    # limits ------------------------------------------------------------
    def open_trades(self):
        return [t for t in self.d["trades"] if t["status"] in ("entering", "open")]

    def can_enter(self, now):
        c = self.cfg
        if os.path.exists(STOP_FILE):
            return "kill switch (trader/STOP) is on"
        if now.time() >= G.parse_hhmm(c["no_entries_after"]):
            return "past no_entries_after %s" % c["no_entries_after"]
        if len([t for t in self.d["trades"] if t["status"] != "failed"]) >= c["max_trades_per_day"]:
            return "max_trades_per_day (%d) reached" % c["max_trades_per_day"]
        if -self.d["realised"] >= c["max_daily_loss"]:
            return "max_daily_loss reached (%.2f)" % self.d["realised"]
        # the worst case of open trades counts against the daily limit too
        at_risk = sum(t["loss_at_stop"] for t in self.open_trades())
        if -self.d["realised"] + at_risk + c["max_loss_per_trade"] > c["max_daily_loss"]:
            return "another trade could breach max_daily_loss"
        if self.open_trades():
            return "a trade is already open"
        return None

    # scan & enter --------------------------------------------------------
    def args(self):
        c = self.cfg
        return G.argparse.Namespace(or_minutes=c["or_minutes"], stop=c["stop"], target_r=c["target_r"],
                                    capital=c["capital"], max_loss=c["max_loss_per_trade"],
                                    no_entries_after=G.parse_hhmm(c["no_entries_after"]),
                                    flat_by=G.parse_hhmm(c["flat_by"]))

    def pick(self, r):
        traded = {t["symbol"] for t in self.d["trades"] if t["status"] != "failed"}
        for h in r["orb"]:
            p = h["plan"]
            if (not h.get("fresh") or h.get("late") or "error" in p or p["qty"] < 1 or h["symbol"] in traded
                    or h["symbol"] in self.skipped):
                continue
            return h
        return None

    def price_ok(self, p, sym, now):
        """Skip a signal the price has already left: at or under the stop, or more than
        a quarter of the risk above the planned entry (chasing makes the loss bigger)."""
        try:
            px = self.broker.ltp(sym)
        except G.GrowwError as e:
            log("%s: no live price (%s); skipped" % (sym, e), now)
            return False
        if px is None:
            return True
        risk = p["entry"] - p["stop"]
        if px <= p["stop"] or px > p["entry"] + 0.25 * risk:
            log("%s: price %.2f has left the plan (entry %.2f, stop %.2f); skipped" % (sym, px, p["entry"],
                                                                                   p["stop"]), now)
            return False
        return True

    def whole_rupees(self, h, now):
        """Stop and target in whole rupees (the person's rule): stop rounded UP, target DOWN, so the
        risk never grows; qty is resized to the new risk. Skips the trade if rounding leaves the
        stop too close (under half the planned distance) or the target under half the planned gain."""
        p = dict(h["plan"])
        tick = self.ticks.get(h["symbol"])
        stop = G.to_tick(math.ceil(p["stop"] - 1e-9), tick, up=True)
        target = G.to_tick(math.floor(p["target"] + 1e-9), tick, up=False)
        risk = p["entry"] - stop
        if risk < 0.5 * p["risk_per_share"] or target - p["entry"] < 0.5 * (p["target"] - p["entry"]):
            log("%s: whole-rupee stop %.0f / target %.0f do not fit the plan (entry %.2f); skipped" % (
                h["symbol"], stop, target, p["entry"]), now)
            return None
        qty = min(int(self.cfg["max_loss_per_trade"] // risk), int(self.cfg["capital"] // p["entry"]))
        if qty < 1:
            return None
        p.update(stop=stop, target=target, risk_per_share=round(risk, 2), qty=qty,
                 loss_at_stop=round(qty * risk, 2))
        return p

    def enter(self, h, now):
        p = h["plan"]
        if self.cfg.get("whole_rupee_prices"):
            p = self.whole_rupees(h, now)
            if p is None:
                self.skipped.add(h["symbol"])
                return
        sym, qty = h["symbol"], p["qty"]
        if not self.price_ok(p, sym, now):
            self.skipped.add(sym)
            return
        t = {"symbol": sym, "qty": qty, "entry_plan": p["entry"], "stop": p["stop"], "target": p["target"],
             "loss_at_stop": p["loss_at_stop"], "status": "entering", "opened": now.strftime("%H:%M:%S"),
             "live": self.broker.live}
        self.d["trades"].append(t)
        save_json(STATE, self.state)
        log("%s BUY %d %s at market (plan %.2f, stop %.2f, target %.2f, max loss Rs %.2f)" % (
            "LIVE" if self.broker.live else "PAPER", qty, sym, p["entry"], p["stop"], p["target"],
            p["loss_at_stop"]), now)
        try:
            t["buy_order"], st = self.broker.market(sym, "BUY", qty, last=p["entry"])
        except G.GrowwError as e:
            t["status"], t["error"] = "failed", str(e)
            log("BUY failed: %s" % e, now)
            save_json(STATE, self.state)
            return
        log("BUY sent, order %s, %s" % (t["buy_order"], st), now)
        save_json(STATE, self.state)
        self.protect(t, now)

    def protect(self, t, now, tries=10):
        """Wait for the fill, then place the OCO (or exit at once if price is past a level)."""
        for _ in range(tries):
            qty, avg, _ = self.broker.position(t["symbol"])
            if qty > 0:
                break
            time.sleep(1 if self.broker.live else 0)
        else:
            log("%s: no position after the BUY yet; will retry protection next cycle" % t["symbol"], now)
            return
        t["fill"], t["held"] = avg, qty
        if avg is not None and (avg <= t["stop"] or avg >= t["target"]):
            log("%s filled at %.2f, already past the stop or target: selling at market" % (t["symbol"], avg), now)
            self.broker.market(t["symbol"], "SELL", qty, last=avg)
            t["status"] = "open"
            save_json(STATE, self.state)
            return
        tick = self.ticks.get(t["symbol"])
        t["stop"] = G.to_tick(t["stop"], tick, up=True)      # up: never risk more than planned
        t["target"] = G.to_tick(t["target"], tick, up=False)
        try:
            t["oco"] = self.broker.oco(t["symbol"], qty, t["target"], t["stop"])
            t["status"] = "open"
            log("%s filled %d at %s; OCO placed: target %.2f / stop %.2f (%s)" % (
                t["symbol"], qty, avg, t["target"], t["stop"], t["oco"]), now)
        except G.GrowwError as e:
            log("OCO failed (%s): selling %s at market to stay protected" % (e, t["symbol"]), now)
            self.broker.market(t["symbol"], "SELL", qty, last=avg)
            t["status"] = "open"
            save_json(STATE, self.state)
            return
        save_json(STATE, self.state)
        if self.broker.live:
            time.sleep(3)
        self.check_protection(t, now)

    def check_protection(self, t, now):
        """The exchange can reject an OCO leg after Groww accepts the OCO. Never sit unprotected:
        if a SELL for this stock was rejected, cancel the OCO and sell at market."""
        try:
            why = self.broker.rejected_sell(t["symbol"])
        except G.GrowwError as e:
            log("%s: could not check the stop order (%s)" % (t["symbol"], e), now)
            return
        if not why:
            return
        log("STOP/TARGET REJECTED for %s (%s): selling at market to stay protected" % (t["symbol"], why), now)
        if t.get("oco"):
            self.broker.cancel_oco(t["oco"])
        qty, _, _ = self.broker.position(t["symbol"])
        if qty > 0:
            try:
                self.broker.market(t["symbol"], "SELL", qty)
            except G.GrowwError as e:
                log("SELL FAILED for %s: %s. Close it in the Groww app NOW." % (t["symbol"], e), now)

    # watch & flatten -----------------------------------------------------
    def watch(self, now, bars=None):
        for t in self.open_trades():
            if isinstance(self.broker, PaperBroker) and bars and bars.get(t["symbol"]):
                for b in bars[t["symbol"]]:
                    if (b["t"] + datetime.timedelta(minutes=G.BAR_MIN)).strftime("%H:%M:%S") > t["opened"]:
                        px = self.broker.on_bar(t["symbol"], b)
                        if px:
                            log("PAPER %s OCO filled at %.2f" % (t["symbol"], px), now)
                            break
            if t["status"] == "entering" and not t.get("oco"):
                self.protect(t, now, tries=1)
                continue
            qty, avg, pnl = self.broker.position(t["symbol"])
            if qty > 0 and t["status"] == "open" and t.get("oco"):
                self.check_protection(t, now)
                qty, avg, pnl = self.broker.position(t["symbol"])
            if qty <= 0 and t["status"] == "open":
                t["status"], t["pnl"], t["closed"] = "closed", round(pnl, 2), now.strftime("%H:%M:%S")
                self.d["realised"] = round(sum(x.get("pnl", 0) for x in self.d["trades"]), 2)
                buy = t.get("fill") or t["entry_plan"]
                c = C.charges("intraday", t["qty"], buy, buy + pnl / float(t["qty"]))
                t["charges"], t["net"] = c["total"], c["net"]
                log("%s closed: %s; today gross Rs %.2f" % (t["symbol"], C.line(c), self.d["realised"]), now)
        save_json(STATE, self.state)

    def flatten(self, now, why, last=None):
        for t in self.open_trades():
            if t.get("oco"):
                err = self.broker.cancel_oco(t["oco"])
                if err:
                    log("cancel OCO %s: %s" % (t["oco"], err), now)
            qty, _, _ = self.broker.position(t["symbol"])
            if qty > 0:
                px = (last or {}).get(t["symbol"])
                log("%s: SELL %d %s at market" % (why, qty, t["symbol"]), now)
                try:
                    self.broker.market(t["symbol"], "SELL", qty, last=px)
                except G.GrowwError as e:
                    log("FLATTEN FAILED for %s: %s. Close it in the Groww app NOW." % (t["symbol"], e), now)
        self.watch(now)


# ---------------------------------------------------------------- loop

def build(cfg, offline=None):
    state = load_json(STATE, {"days": {}})
    if offline:
        src = G.Offline(offline)
    else:
        src = G.Live(G.access_token()[0], cfg["pause"])
    if cfg["live"]:
        if offline:
            raise G.GrowwError("live trading cannot run on offline data")
        broker = LiveBroker(G.access_token()[0])
    else:
        broker = PaperBroker(state)
    return state, src, broker


def symbols(cfg, instruments=None):
    if cfg.get("symbols"):
        return [s.upper() for s in cfg["symbols"]], {}
    if cfg["universe"] == "fno":
        lots = G.fno_stocks(G.load_instruments(instruments))
        return sorted(lots), lots
    return list(G.NIFTY50), {}


def cycle(day, syms, now):
    """One 5-minute cycle. Returns the scan result (for tests and the log)."""
    a = day.args()
    held = [t["symbol"] for t in day.open_trades()]
    r = G.run_setups(day.src, syms, now, a, G._scanner(), daily=False)
    last = {}
    bars = {}
    open_dt = datetime.datetime.combine(now.date(), G.OPEN)
    for sym in held:
        try:
            bs = G.session_bars(day.src.candles(sym, open_dt, now, "5minute"), now.date(), now)
            bars[sym] = bs
            if bs:
                last[sym] = bs[-1]["c"]
        except G.GrowwError:
            pass
    day.watch(now, bars)
    if now.time() >= G.parse_hhmm(day.cfg["flat_by"]):
        day.flatten(now, "flat-by %s" % day.cfg["flat_by"], last)
        return r
    if os.path.exists(STOP_FILE):
        day.flatten(now, "kill switch", last)
        return r
    why = day.can_enter(now)
    if why:
        log("no new entry: %s" % why, now)
        return r
    h = day.pick(r)
    while h:
        day.enter(h, now)
        if h["symbol"] not in day.skipped:
            break
        h = day.pick(r)  # that one had run away: try the next fresh breakout
    if not h:
        log("no fresh breakout this bar (%d triggered today, %d scanned)" % (len(r["orb"]), len(syms)), now)
    return r


def cmd_run(cfg, a):
    if cfg["live"]:
        log("LIVE MODE: real orders on your Groww account. Limits: Rs %s a trade, Rs %s a day, %d trades." % (
            cfg["max_loss_per_trade"], cfg["max_daily_loss"], cfg["max_trades_per_day"]))
    else:
        log("PAPER MODE: no real orders. Set \"live\": true in %s to trade for real." % CONFIG)
    state, src, broker = build(cfg, a.offline)
    syms, _ = symbols(cfg, a.instruments)
    try:
        ticks = G.cash_ticks(G.load_instruments(a.instruments))
    except G.GrowwError as e:
        log("tick sizes unavailable (%s); using NSE price bands" % e)
        ticks = {}
    log("%d symbols (%s)" % (len(syms), cfg["universe"] if not cfg.get("symbols") else "symbols"))
    while True:
        now = G.now_ist()
        if now.weekday() >= 5:
            log("weekend: no session")
            return 0
        day = Day(cfg, state, src, broker, now.date())
        day.ticks = ticks
        first = datetime.datetime.combine(now.date(), G.OPEN) + datetime.timedelta(
            minutes=cfg["or_minutes"] + G.BAR_MIN, seconds=20)
        end = datetime.datetime.combine(now.date(), G.parse_hhmm(cfg["flat_by"])) + datetime.timedelta(minutes=5)
        if now >= end and not day.open_trades():
            log("session over. Today: %d trades, realised Rs %.2f" % (len(day.d["trades"]), day.d["realised"]))
            return 0
        if now < first:
            wait = (first - now).total_seconds()
            log("waiting %d min for the opening range to finish" % (wait // 60))
            time.sleep(min(wait, 600))
            continue
        try:
            cycle(day, syms, now)
        except G.GrowwError as e:
            log("cycle error: %s" % e)
        # next 5-minute boundary + 20 s
        nxt = now.replace(second=0, microsecond=0) + datetime.timedelta(minutes=G.BAR_MIN - now.minute % G.BAR_MIN)
        time.sleep(max(5, (nxt - G.now_ist()).total_seconds() + 20))


def cmd_status(state):
    today = G.now_ist().date().isoformat()
    d = state.get("days", {}).get(today)
    if not d:
        print("No trades today.")
        return 0
    for t in d["trades"]:
        print("%s %s %d @ %s stop %.2f target %.2f  %s  P&L %s" % (
            "LIVE " if t.get("live") else "PAPER", t["symbol"], t["qty"], t.get("fill") or t["entry_plan"],
            t["stop"], t["target"], t["status"], t.get("pnl", "-")))
    net = sum(t.get("net", 0) for t in d["trades"])
    chg = sum(t.get("charges", 0) for t in d["trades"])
    print("Today: gross Rs %.2f - charges Rs %.2f = net Rs %.2f" % (d["realised"], chg, net))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Groww auto-trader (paper unless live: true).")
    ap.add_argument("cmd", choices=["init", "run", "status"])
    ap.add_argument("--offline")
    ap.add_argument("--instruments")
    a = ap.parse_args(argv)
    if a.cmd == "init":
        if os.path.exists(CONFIG):
            print("%s already exists." % CONFIG)
            return 1
        save_json(CONFIG, DEFAULTS)
        print("Wrote %s (paper mode). Edit the limits; set \"live\": true only when you mean it." % CONFIG)
        return 0
    cfg = dict(DEFAULTS, **load_json(CONFIG, {}))
    if a.cmd == "status":
        return cmd_status(load_json(STATE, {"days": {}}))
    try:
        return cmd_run(cfg, a)
    except G.GrowwError as e:
        log("stopped: %s" % e)
        return 1
    except KeyboardInterrupt:
        log("stopped by you (Ctrl-C). Open positions are NOT closed: check the Groww app.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
