#!/usr/bin/env python3
"""Groww swing bot: buy a few of today's gainers for DELIVERY, sell each one only at a fixed
rupee profit, no stop-loss, with a cap and a drop alert. Standard library only.

    python3 swing.py init        # write trader/groww-swing.json (PAPER mode)
    python3 swing.py run         # once a day, about 3:00 PM: re-place sells, alert drops, buy new picks
    python3 swing.py status      # what it holds, the targets, how far each is from them

Each run:
  1. For every stock it holds: if it has been sold, record the profit. Otherwise place today's
     SELL LIMIT at  buy price + target_profit / qty  (a DAY order, so it is placed again each run).
     If the price is down alert_drop_pct (5 %) or more from the buy price, print an ALERT: there is
     no stop, so the decision is yours (sell it in the Groww app, or keep waiting).
  2. If it holds fewer than max_open (1) stocks and it is on or after buy_after (14:45), pick
     gainers: F&O stocks up between min_gain_pct (1.5 %) and max_gain_pct (5 %) today on the daily
     candle, closing above their 20-day high or their 20-day average, most traded first. It buys
     floor(capital_per_stock / price) shares, delivery (CNC), at market.

PAPER by default: buys and sells are simulated (a sell fills on a day whose high reaches the
target). Real orders only after you set "live": true in trader/groww-swing.json yourself.

No stop-loss means a stock that falls is simply held. Your money can be stuck in it for a
long time, and the loss can be large. Not financial advice.
"""

import argparse
import datetime
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import groww as G  # noqa: E402
import autotrade as A  # noqa: E402
import charges as C  # noqa: E402

CONFIG = os.path.join("trader", "groww-swing.json")
STATE = os.path.join("trader", "state", "groww-swing.json")

DEFAULTS = {
    "live": False,
    "universe": "fno",
    "symbols": [],
    "capital_per_stock": 25000,
    "target_profit": 500,
    "max_open": 1,
    "alert_drop_pct": 5.0,
    "min_gain_pct": 1.5,
    "max_gain_pct": 5.0,
    "buy_after": "14:45",
    "pause": 0.2,
}


def log(msg, now=None):
    A.log("[swing] " + msg, now)


class LiveSwing(A.LiveBroker):
    def order(self, sym, side, qty, price=None):
        body = {"trading_symbol": sym, "quantity": int(qty), "validity": "DAY", "exchange": "NSE",
                "segment": "CASH", "product": "CNC", "order_type": "LIMIT" if price else "MARKET",
                "transaction_type": side, "order_reference_id": A.ref_id()}
        if price:
            body["price"] = round(price, 2)
        p = self._post("/v1/order/create", body)
        return p.get("groww_order_id"), p.get("order_status")

    def cash(self):
        """Rupees available for delivery buys (cnc_balance_available)."""
        p = self._get("/v1/margins/detail/user")
        v = (p.get("equity_margin_details") or {}).get("cnc_balance_available")
        return float(v) if v is not None else None

    def held(self, sym):
        """Shares of sym held now: delivery holdings plus today's CNC position."""
        qty = 0
        try:
            h = self._get("/v1/holdings/user")
            for r in (h.get("holdings", []) if isinstance(h, dict) else h) or []:
                if r.get("trading_symbol") == sym:
                    qty += int(float(r.get("quantity") or 0))
        except G.GrowwError:
            pass
        p = self._get("/v1/positions/trading-symbol?trading_symbol=%s&segment=CASH" % G.urllib.parse.quote(sym))
        rows = p.get("positions", []) if isinstance(p, dict) else p
        for r in rows or []:
            if r.get("trading_symbol", sym) == sym and str(r.get("product", "CNC")).upper() == "CNC":
                qty += int(r.get("quantity") or 0)
        return qty

    def fill_price(self, sym):
        _, avg, _ = self.position(sym)
        return avg


class PaperSwing(object):
    live = False

    def __init__(self, state, src):
        self.book = state.setdefault("paper_book", {})
        self.src = src

    def order(self, sym, side, qty, price=None, last=None):
        if side == "BUY":
            self.book[sym] = {"qty": qty, "avg": last}
        else:
            self.book.setdefault(sym, {})["sell_at"] = price
        return "paper-" + A.ref_id(), "OPEN" if price else "EXECUTED"

    def held(self, sym, day_high=None):
        b = self.book.get(sym)
        if not b:
            return 0
        if b.get("sell_at") and day_high is not None and day_high >= b["sell_at"]:
            b["qty"] = 0
        return b.get("qty", 0)

    def ltp(self, sym):
        return None

    def cash(self):
        return None

    def fill_price(self, sym):
        return (self.book.get(sym) or {}).get("avg")


def daily(src, sym, now, days=60):
    start = datetime.datetime.combine(now.date() - datetime.timedelta(days=days), datetime.time(0, 0))
    return src.candles(sym, start, now, "1day")


def pick(src, syms, now, cfg, held):
    """-> picks [{symbol, price, gain_pct, qty, why}] best first."""
    out = []
    for sym in syms:
        if sym in held:
            continue
        try:
            d = daily(src, sym, now)
        except G.GrowwError:
            continue
        if len(d) < 22 or d[-1]["t"].date() != now.date():
            continue
        closes = [b["c"] for b in d]
        last, prev = closes[-1], closes[-2]
        gain = (last / prev - 1) * 100
        if not (cfg["min_gain_pct"] <= gain <= cfg["max_gain_pct"]):
            continue
        hi20, ma20 = max(closes[-21:-1]), sum(closes[-20:]) / 20.0
        why = "20-day high" if last > hi20 else ("above 20-day average" if last > ma20 else None)
        if not why:
            continue
        qty = int(math.floor(cfg["capital_per_stock"] / last))
        if qty < 1:
            continue
        out.append({"symbol": sym, "price": round(last, 2), "gain_pct": round(gain, 2), "qty": qty, "why": why,
                    "_value": last * (d[-1]["v"] or 0)})
    out.sort(key=lambda x: -x["_value"])
    for x in out:
        del x["_value"]
    return out


def run_once(cfg, state, src, broker, syms, now):
    hold = state.setdefault("holdings", {})
    # 1. existing holdings
    for sym, h in list(hold.items()):
        day_high, last = None, None
        try:
            d = daily(src, sym, now, days=5)
            if d and d[-1]["t"].date() == now.date():
                day_high, last = d[-1]["h"], d[-1]["c"]
        except G.GrowwError:
            pass
        qty = broker.held(sym, day_high) if isinstance(broker, PaperSwing) else broker.held(sym)
        if qty <= 0 and h.get("sell_placed"):
            c = C.charges("delivery", h["qty"], h["avg"], h["target"])
            pnl = c["gross"]
            state.setdefault("closed", []).append(dict(h, symbol=sym, sold=now.strftime("%Y-%m-%d"), pnl=pnl,
                                                       charges=c["total"], net=c["net"]))
            del hold[sym]
            log("%s SOLD at target %.2f: %s" % (sym, h["target"], C.line(c)), now)
            continue
        if last is not None and h["avg"] and (last / h["avg"] - 1) * 100 <= -cfg["alert_drop_pct"]:
            log("ALERT %s is down %.1f%% (bought %.2f, now %.2f, %d shares = Rs %.0f). No stop is set: "
                "decide in the Groww app." % (sym, (last / h["avg"] - 1) * 100, h["avg"], last, h["qty"],
                                              (last - h["avg"]) * h["qty"]), now)
        if h.get("sell_date") != now.strftime("%Y-%m-%d"):
            try:
                oid, st = broker.order(sym, "SELL", h["qty"], price=h["target"])
                h["sell_date"], h["sell_placed"], h["sell_order"] = now.strftime("%Y-%m-%d"), True, oid
                log("%s: SELL %d at %.2f placed for today (%s)" % (sym, h["qty"], h["target"], st), now)
            except G.GrowwError as e:
                log("%s: could not place today's sell: %s" % (sym, e), now)
    A.save_json(STATE, state)
    # 2. new buys
    if now.time() < G.parse_hhmm(cfg["buy_after"]) or now.time() >= G.CLOSE:
        log("not buying now (buys between %s and 3:30 PM)" % cfg["buy_after"], now)
        return []
    room = cfg["max_open"] - len(hold)
    if room <= 0:
        log("holding %d stocks, the max_open cap: no new buys" % len(hold), now)
        return []
    budget = cfg["capital_per_stock"]
    try:
        cash = broker.cash()
    except G.GrowwError as e:
        cash = None
        log("could not read your balance (%s); using Rs %s" % (e, budget), now)
    if cash is not None and cash < budget:
        log("balance Rs %.2f is under Rs %s: using the balance (less 2%% for charges)" % (cash, budget), now)
        budget = cash * 0.98
    if budget < 1000:
        log("not enough balance to buy (Rs %.2f)" % budget, now)
        return []
    picks = pick(src, syms, now, dict(cfg, capital_per_stock=budget), set(hold))
    bought = []
    for p in picks[:room]:
        sym, qty = p["symbol"], p["qty"]
        log("%s BUY %d %s for delivery at market (~%.2f, up %.2f%% today, %s)" % (
            "LIVE" if broker.live else "PAPER", qty, sym, p["price"], p["gain_pct"], p["why"]), now)
        try:
            if isinstance(broker, PaperSwing):
                broker.order(sym, "BUY", qty, last=p["price"])
            else:
                broker.order(sym, "BUY", qty)
        except G.GrowwError as e:
            log("BUY %s failed: %s" % (sym, e), now)
            continue
        avg = broker.fill_price(sym) or p["price"]
        target = G.to_tick(avg + cfg["target_profit"] / float(qty), up=True)
        while C.charges("delivery", qty, avg, target)["net"] < cfg["target_profit"]:
            target = G.to_tick(target + G.band_tick(target), up=True)  # NET of charges, on a valid tick
        hold[sym] = {"qty": qty, "avg": avg, "target": target, "bought": now.strftime("%Y-%m-%d"),
                     "live": broker.live}
        bought.append(sym)
        A.save_json(STATE, state)
        # first sell goes in now, for the rest of today
        try:
            oid, st = broker.order(sym, "SELL", qty, price=target)
            hold[sym].update(sell_date=now.strftime("%Y-%m-%d"), sell_placed=True, sell_order=oid)
            log("%s: SELL %d at %.2f placed (+Rs %d target)" % (sym, qty, target, cfg["target_profit"]), now)
        except G.GrowwError as e:
            log("%s: sell not placed yet (%s); next run places it" % (sym, e), now)
        A.save_json(STATE, state)
    if not picks:
        log("no gainer matched the rules today", now)
    return bought


def cmd_status(state):
    hold = state.get("holdings", {})
    if not hold:
        print("Holding nothing.")
    for sym, h in hold.items():
        print("%s %-11s %d @ %.2f, sell at %.2f (+Rs %.0f), bought %s" % (
            "LIVE " if h.get("live") else "PAPER", sym, h["qty"], h["avg"], h["target"],
            (h["target"] - h["avg"]) * h["qty"], h["bought"]))
    closed = state.get("closed", [])
    if closed:
        print("Closed: %d trades, gross Rs %.2f - charges Rs %.2f = net Rs %.2f" % (
            len(closed), sum(c["pnl"] for c in closed), sum(c.get("charges", 0) for c in closed),
            sum(c.get("net", c["pnl"]) for c in closed)))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Groww delivery swing bot (paper unless live: true).")
    ap.add_argument("cmd", choices=["init", "run", "status"])
    ap.add_argument("--offline")
    ap.add_argument("--instruments")
    ap.add_argument("--now")
    a = ap.parse_args(argv)
    if a.cmd == "init":
        if os.path.exists(CONFIG):
            print("%s already exists." % CONFIG)
            return 1
        A.save_json(CONFIG, DEFAULTS)
        print("Wrote %s (paper mode). Set \"live\": true only when you mean it." % CONFIG)
        return 0
    state = A.load_json(STATE, {"holdings": {}})
    if a.cmd == "status":
        return cmd_status(state)
    cfg = dict(DEFAULTS, **A.load_json(CONFIG, {}))
    try:
        now = G.now_ist(a.now)
        src = G.Offline(a.offline) if a.offline else G.Live(G.access_token()[0], cfg["pause"])
        if cfg["live"]:
            broker = LiveSwing(G.access_token()[0])
            log("LIVE MODE: delivery orders on your Groww account. Rs %s a stock, max %d stocks, +Rs %s target, "
                "NO stop-loss." % (cfg["capital_per_stock"], cfg["max_open"], cfg["target_profit"]), now)
        else:
            broker = PaperSwing(state, src)
            log("PAPER MODE: no real orders.", now)
        syms, _ = A.symbols(cfg, a.instruments)
        run_once(cfg, state, src, broker, syms, now)
    except G.GrowwError as e:
        log("stopped: %s" % e)
        return 1
    cmd_status(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
