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


class InTmp(unittest.TestCase):
    def setUp(self):
        self.old = os.getcwd()
        self.tmp = tempfile.mkdtemp()
        os.chdir(self.tmp)

    def tearDown(self):
        os.chdir(self.old)
        shutil.rmtree(self.tmp)


class Auto(InTmp):
    def day(self, **over):
        cfg = dict(A.DEFAULTS, max_loss_per_trade=1000, max_daily_loss=2000, whole_rupee_prices=False)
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


class WholeRupees(InTmp):
    day = Auto.day

    def test_stop_and_target_are_whole_rupees_and_risk_does_not_grow(self):
        d = self.day(target_r=1.0, whole_rupee_prices=True)
        A.cycle(d, ["DEMO", "FLAT"], datetime.datetime(2026, 12, 17, 9, 40, 20))
        t = d.d["trades"][0]
        self.assertEqual((t["stop"], t["target"]), (101, 107))
        self.assertLessEqual(t["loss_at_stop"], 1000)


class Ticks(unittest.TestCase):
    def test_band_ticks(self):
        self.assertEqual(G.band_tick(200), 0.01)
        self.assertEqual(G.band_tick(800), 0.05)
        self.assertEqual(G.band_tick(1073.7), 0.10)
        self.assertEqual(G.band_tick(6000), 0.50)

    def test_bajfinance_stop_is_on_a_valid_tick(self):
        # 2026-12-23: NSE rejected a stop at 1061.05 ("multiples of the tick size")
        self.assertEqual(G.to_tick(1061.05, 0.05, up=True), 1061.10)
        self.assertEqual(G.to_tick(1101.21, 0.05), 1101.20)
        self.assertEqual(G.to_tick(212.347, 0.01), 212.34)
        self.assertEqual(G.to_tick(6012.3, None, up=True), 6012.5)

    def test_cash_ticks_from_instruments(self):
        with open(os.path.join(DIR, "instrument.csv"), encoding="utf-8") as fh:
            self.assertEqual(G.cash_ticks(fh.read()).get("DEMO"), 0.05)


class RejectedStop(InTmp):
    def test_a_rejected_stop_is_closed_at_market(self):
        state = {"days": {}}
        broker = A.PaperBroker(state)
        broker.market("DEMO", "BUY", 10, last=100.0)
        broker.rejected_sell = lambda sym: "Choose price in multiples of the tick size"
        day = A.Day(dict(A.DEFAULTS), state, G.Offline(DIR), broker, datetime.date(2026, 12, 17))
        t = {"symbol": "DEMO", "qty": 10, "status": "open", "oco": "paper-oco-DEMO"}
        broker.book["DEMO"]["avg"] = 100.0
        orig = broker.market
        broker.market = lambda sym, side, qty, last=None: orig(sym, side, qty, last=99.0)
        day.check_protection(t, datetime.datetime(2026, 12, 17, 11, 0))
        self.assertEqual(broker.position("DEMO")[0], 0)
