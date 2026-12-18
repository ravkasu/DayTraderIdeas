import datetime
import json
import os
import shutil
import tempfile
import unittest

from _load import FIX, load

G = load("trader-groww", "groww")
import sys
sys.path.insert(0, os.path.join(os.path.dirname(FIX), "..", "trader-groww"))
S = load("trader-groww", "swing")


def candles(closes, day, high_last=None):
    rows, d, i = [], day, len(closes) - 1
    out = []
    while i >= 0:
        if d.weekday() < 5:
            c = closes[i]
            h = high_last if (i == len(closes) - 1 and high_last) else c
            out.append([d.strftime("%Y-%m-%dT00:00:00"), c, h, c, c, 1000])
            i -= 1
        d -= datetime.timedelta(days=1)
    return {"payload": {"candles": list(reversed(out))}}


class Swing(unittest.TestCase):
    def setUp(self):
        self.old = os.getcwd()
        self.tmp = tempfile.mkdtemp()
        os.chdir(self.tmp)
        os.makedirs("data")
        day = datetime.date(2026, 12, 18)
        up = [100.0] * 30 + [103.0]          # +3 %, new 20-day high
        flat = [50.0] * 31                   # 0 %
        json.dump(candles(up, day), open("data/UP-1day.json", "w"))
        json.dump(candles(flat, day), open("data/FLAT-1day.json", "w"))

    def tearDown(self):
        os.chdir(self.old)
        shutil.rmtree(self.tmp)

    def test_buys_one_gainer_and_places_target_sell(self):
        cfg = dict(S.DEFAULTS, capital_per_stock=25000, max_open=1)
        state = {"holdings": {}}
        src = S.G.Offline("data")
        b = S.PaperSwing(state, src)
        got = S.run_once(cfg, state, src, b, ["UP", "FLAT"], datetime.datetime(2026, 12, 18, 14, 50))
        self.assertEqual(got, ["UP"])
        h = state["holdings"]["UP"]
        self.assertEqual(h["qty"], 242)  # 25000 // 103
        self.assertGreaterEqual((h["target"] - h["avg"]) * h["qty"], 500)
        self.assertTrue(h["sell_placed"])

    def test_cap_and_buy_window(self):
        cfg = dict(S.DEFAULTS, max_open=1)
        state = {"holdings": {"X": {"qty": 1, "avg": 1.0, "target": 2.0, "bought": "x", "sell_placed": True,
                                    "sell_date": "2026-12-18"}}}
        src = S.G.Offline("data")
        b = S.PaperSwing(state, src)
        b.book["X"] = {"qty": 1, "avg": 1.0}
        self.assertEqual(S.run_once(cfg, state, src, b, ["UP"], datetime.datetime(2026, 12, 18, 14, 50)), [])
        self.assertEqual(S.run_once(dict(S.DEFAULTS), {"holdings": {}}, src, S.PaperSwing({}, src), ["UP"],
                                    datetime.datetime(2026, 12, 18, 11, 0)), [])


if __name__ == "__main__":
    unittest.main()
