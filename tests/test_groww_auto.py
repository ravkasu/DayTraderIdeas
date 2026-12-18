import datetime
import os
import shutil
import tempfile
import unittest

from _load import FIX, load

load("trader-groww", "groww")
A = load("trader-groww", "autotrade")
G = A.G
DIR = os.path.join(FIX, "trader-groww")


class Auto(unittest.TestCase):
    def setUp(self):
        self.old = os.getcwd()
        self.tmp = tempfile.mkdtemp()
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self.old)
        shutil.rmtree(self.tmp)

    def day(self, **over):
        cfg = dict(A.DEFAULTS, max_loss_per_trade=1000, max_daily_loss=2000)
        cfg.update(over)
        state = {"days": {}}
        return A.Day(cfg, state, G.Offline(DIR), A.PaperBroker(state), datetime.date(2026, 12, 17))

    def test_paper_enters_fresh_breakout_with_oco(self):
        d = self.day(target_r=1.0)
        A.cycle(d, ["DEMO", "FLAT"], datetime.datetime(2026, 12, 17, 9, 40, 20))
        t = d.d["trades"][0]
        self.assertEqual((t["symbol"], t["qty"], t["status"], t["stop"], t["target"]),
                         ("DEMO", 285, "open", 100.5, 107.5))
        self.assertFalse(t["live"])
        self.assertIn("oco", A.PaperBroker(d.state).book["DEMO"])

    def test_stale_breakout_is_not_chased(self):
        d = self.day()
        A.cycle(d, ["DEMO"], datetime.datetime(2026, 12, 17, 9, 45, 20))  # fired on 9:35 bar, now 9:45 bar closed
        self.assertEqual(d.d["trades"], [])

    def test_limits_block_entries(self):
        d = self.day(max_trades_per_day=0)
        self.assertIn("max_trades", d.can_enter(datetime.datetime(2026, 12, 17, 10, 0)))
        d = self.day()
        d.d["realised"] = -2000
        self.assertIn("max_daily_loss", d.can_enter(datetime.datetime(2026, 12, 17, 10, 0)))
        self.assertIn("no_entries_after", self.day().can_enter(datetime.datetime(2026, 12, 17, 13, 31)))
        os.makedirs("trader")
        open(A.STOP_FILE, "w").close()
        self.assertIn("kill switch", self.day().can_enter(datetime.datetime(2026, 12, 17, 10, 0)))

    def test_paper_stop_fills_and_records_loss(self):
        d = self.day(target_r=1.0)
        A.cycle(d, ["DEMO"], datetime.datetime(2026, 12, 17, 9, 40, 20))
        b = {"t": datetime.datetime(2026, 12, 17, 9, 40), "o": 103.0, "h": 103.5, "l": 100.0, "c": 100.2}
        d.watch(datetime.datetime(2026, 12, 17, 9, 45, 20), {"DEMO": [b]})
        t = d.d["trades"][0]
        self.assertEqual(t["status"], "closed")
        self.assertAlmostEqual(t["pnl"], (100.5 - 104.0) * 285)
        self.assertAlmostEqual(d.d["realised"], -997.5)

    def test_flat_by_sells_whatever_is_held(self):
        d = self.day(target_r=1.0)
        A.cycle(d, ["DEMO"], datetime.datetime(2026, 12, 17, 9, 40, 20))
        d.flatten(datetime.datetime(2026, 12, 17, 15, 10, 20), "flat-by", {"DEMO": 105.0})
        t = d.d["trades"][0]
        self.assertEqual(t["status"], "closed")
        self.assertAlmostEqual(t["pnl"], 285.0)

    def test_runaway_price_is_skipped(self):
        d = self.day(target_r=1.0)
        d.broker.ltp = lambda sym: 100.0  # under the 100.5 stop
        A.cycle(d, ["DEMO"], datetime.datetime(2026, 12, 17, 9, 40, 20))
        self.assertEqual(d.d["trades"], [])

    def test_paper_is_the_default(self):
        self.assertIs(A.DEFAULTS["live"], False)


if __name__ == "__main__":
    unittest.main()
