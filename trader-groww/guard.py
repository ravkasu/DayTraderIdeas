#!/usr/bin/env python3
"""Guard one open position: sell all of it at market when the price reaches the
target or the stop, whichever comes first. Works for CASH, FNO and COMMODITY.

    python3 trader-groww/guard.py CRUDEOILM15JAN277500CE --segment COMMODITY --stop 315 --target 340 --live

Without --live it only prints what it would do. Ctrl+C stops it.
"""
import argparse
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import groww as G  # noqa: E402

EXCH = {"CASH": "NSE", "FNO": "NSE", "COMMODITY": "MCX"}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("symbol")
    ap.add_argument("--segment", default="COMMODITY", choices=sorted(EXCH))
    ap.add_argument("--stop", type=float, required=True)
    ap.add_argument("--target", type=float, required=True)
    ap.add_argument("--every", type=float, default=3)
    ap.add_argument("--live", action="store_true")
    a = ap.parse_args(argv)
    hdr = {"Authorization": "Bearer " + G.access_token()[0], "Accept": "application/json",
           "X-API-VERSION": "1.0", "Content-Type": "application/json"}
    ex = EXCH[a.segment]

    def get(path):
        d = G._request("GET", G.API + path, hdr)
        return d.get("payload", d)

    def position():
        p = get("/v1/positions/user?segment=%s" % a.segment)
        rows = p.get("positions", []) if isinstance(p, dict) else p
        for r in rows or []:
            if r.get("trading_symbol") == a.symbol:
                return int(r.get("quantity") or 0), r.get("product") or "NRML"
        return 0, "NRML"

    def ltp():
        key = "%s_%s" % (ex, a.symbol)
        p = get("/v1/live-data/ltp?segment=%s&exchange_symbols=%s" % (a.segment, G.urllib.parse.quote(key)))
        v = p.get(key) if isinstance(p, dict) else None
        return float(v) if v is not None else None

    qty, product = position()
    print("%s: open %d (%s), sell all at %.2f or %.2f. %s" % (
        a.symbol, qty, product, a.target, a.stop, "LIVE" if a.live else "DRY RUN (add --live)"), flush=True)
    if qty <= 0:
        print("No open long position, nothing to guard.")
        return 0
    last_print = 0
    while True:
        try:
            p = ltp()
        except G.GrowwError as e:
            print("price error:", str(e)[:150], flush=True)
            time.sleep(10)
            continue
        if p is None:
            time.sleep(a.every)
            continue
        now = time.time()
        if now - last_print > 60:
            print(time.strftime("%H:%M:%S"), "price %.2f" % p, flush=True)
            last_print = now
        if p >= a.target or p <= a.stop:
            why = "TARGET" if p >= a.target else "STOP"
            qty, product = position()
            if qty <= 0:
                print("Position already closed.")
                return 0
            print("%s hit at %.2f: SELL %d at market" % (why, p, qty), flush=True)
            if not a.live:
                return 0
            body = {"trading_symbol": a.symbol, "quantity": qty, "validity": "DAY", "exchange": ex,
                    "segment": a.segment, "product": product, "order_type": "MARKET",
                    "transaction_type": "SELL", "order_reference_id": "grd" + uuid.uuid4().hex[:15]}
            try:
                d = G._request("POST", G.API + "/v1/order/create", hdr, body)
            except G.GrowwError as e:
                d = {"status": "FAILED", "error": str(e)}
            print("Groww:", d, flush=True)
            if d.get("status") not in (None, "SUCCESS"):
                print("\a!!! SELL FAILED - EXIT IT YOURSELF IN GROWW NOW !!!", flush=True)
                return 1
            return 0
        time.sleep(a.every)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("stopped")
    except G.GrowwError as e:
        print("Groww error:", e)
        sys.exit(1)
