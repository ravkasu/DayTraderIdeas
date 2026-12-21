#!/usr/bin/env python3
"""Read-only: today's Groww positions and orders, by segment. Places no orders.

    python3 trader-groww/book.py
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import groww as G  # noqa: E402
import charges as C  # noqa: E402


def get(hdr, path):
    try:
        doc = G._request("GET", G.API + path, hdr)
        return doc.get("payload", doc)
    except G.GrowwError as e:
        return {"error": str(e)[:200]}


def rows(p, key):
    if isinstance(p, dict):
        if "error" in p:
            print("   (%s)" % p["error"])
            return []
        p = p.get(key, p)
    return p if isinstance(p, list) else []


def f(x):
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def main():
    hdr = {"Authorization": "Bearer " + G.access_token()[0], "Accept": "application/json", "X-API-VERSION": "1.0"}
    for seg in ("CASH", "FNO", "COMMODITY"):
        print("\n=== %s ===" % {"CASH": "Stocks", "FNO": "F&O", "COMMODITY": "Commodities"}[seg])
        pos = rows(get(hdr, "/v1/positions/user?segment=%s" % seg), "positions")
        tot = 0.0
        for r in pos:
            sym = r.get("trading_symbol")
            qty = int(r.get("quantity") or 0)
            bq, sq = int(r.get("credit_quantity") or 0), int(r.get("debit_quantity") or 0)
            bp, sp = f(r.get("credit_price")), f(r.get("debit_price"))
            real = f(r.get("realised_pnl"))
            line = "  %-28s open %5d  avg %9.2f  realised %9.2f" % (sym, qty, f(r.get("net_price")), real)
            closed = min(bq, sq)
            if closed and bp and sp:
                kind = "option" if seg != "CASH" else "intraday"
                c = C.charges(kind, closed, bp, sp)
                line += "  | %d closed: gross %.2f - charges %.2f = net %.2f" % (closed, c["gross"], c["total"], c["net"])
                tot += c["net"]
            print(line)
        if pos:
            print("  closed net total: %.2f" % tot)
        print("  -- orders --")
        for o in rows(get(hdr, "/v1/order/list?segment=%s&page=0&page_size=100" % seg), "order_list"):
            print("  %s %-4s %-28s qty %5s filled %5s @ %-9s %s" % (
                str(o.get("created_at", ""))[11:19], o.get("transaction_type"), o.get("trading_symbol"),
                o.get("quantity"), o.get("filled_quantity"), o.get("average_fill_price") or o.get("price"),
                o.get("order_status")))
    print("\n=== Holdings ===")
    for h in rows(get(hdr, "/v1/holdings/user"), "holdings"):
        print("  %-20s %5s @ %s" % (h.get("trading_symbol"), h.get("quantity"), h.get("average_price")))


if __name__ == "__main__":
    try:
        main()
    except G.GrowwError as e:
        print("Groww error:", e)
        sys.exit(1)
