#!/usr/bin/env python3
"""Groww charges for one round trip, split into gross P&L, charges and net P&L.

    python3 charges.py intraday 50 1000 1500        # qty, buy price, sell price
    python3 charges.py delivery 24 1030 1051
    python3 charges.py option 50 100 130             # F&O options (premium prices)

Rates match Groww's own calculator (checked 2026-12-18 against its intraday and F&O screens):
  brokerage   Rs 20 an order, or 0.1 % of the order if lower (min Rs 5); options: Rs 20 an order
  STT         intraday 0.025 % of the sell; delivery 0.1 % of buy and sell; options 0.15 % of the sell
  exchange    equity 0.00307 % of turnover; options 0.03503 % of premium turnover
  SEBI        Rs 10 a crore of turnover
  GST         18 % of brokerage + exchange + SEBI
  stamp duty  intraday and options 0.003 % of the buy; delivery 0.015 % of the buy
  DP charge   delivery sells only, about Rs 20 + GST (approximate, Groww may differ)
STT, exchange and stamp are rounded the way Groww shows them. Not financial advice.
"""

import sys
from decimal import Decimal, ROUND_HALF_UP


def r(x, places=2):
    """Round half up, the way Groww shows money (112.5 -> 113, 0.125 -> 0.13)."""
    q = Decimal(1).scaleb(-places)
    return float(Decimal(repr(x)).quantize(q, rounding=ROUND_HALF_UP))


def _brokerage(value, kind):
    if kind == "option":
        return 20.0
    return max(5.0, min(20.0, value * 0.001)) if value > 0 else 0.0


def charges(kind, qty, buy, sell):
    b, s = qty * buy, qty * sell
    turnover = b + s
    brokerage = _brokerage(b, kind) + _brokerage(s, kind)
    if kind == "intraday":
        stt = r(s * 0.00025, 0)
        exch = turnover * 0.0000307
        stamp = b * 0.00003
        dp = 0.0
    elif kind == "delivery":
        stt = r(b * 0.001, 0) + r(s * 0.001, 0)
        exch = turnover * 0.0000307
        stamp = b * 0.00015
        dp = 20.0
    elif kind == "option":
        stt = r(s * 0.0015, 0)
        exch = turnover * 0.0003503
        stamp = b * 0.00003
        dp = 0.0
    else:
        raise ValueError("kind is intraday, delivery or option")
    exch, sebi, stamp = r(exch), r(turnover * 0.000001), r(stamp)
    gst = r(0.18 * (brokerage + exch + sebi + dp))
    total = r(brokerage + stt + exch + sebi + gst + stamp + dp)
    gross = s - b
    return {"turnover": round(turnover, 2), "gross": round(gross, 2), "brokerage": round(brokerage, 2),
            "stt": round(stt, 2), "exchange": round(exch, 2), "sebi": round(sebi, 2), "gst": round(gst, 2),
            "stamp": round(stamp, 2), "dp": round(dp, 2), "total": round(total, 2),
            "net": round(gross - total, 2)}


def line(c):
    return "gross Rs %.2f - charges Rs %.2f = net Rs %.2f" % (c["gross"], c["total"], c["net"])


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 4:
        print(__doc__)
        return 1
    kind, qty, buy, sell = argv[0], int(argv[1]), float(argv[2]), float(argv[3])
    c = charges(kind, qty, buy, sell)
    for k in ("turnover", "gross", "brokerage", "stt", "exchange", "sebi", "gst", "stamp", "dp", "total", "net"):
        if k == "dp" and not c[k]:
            continue
        print("%-10s Rs %12s" % (k, format(c[k], ",.2f")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
