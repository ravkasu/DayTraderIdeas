import datetime
import io
import json
import os
import unittest
from contextlib import redirect_stdout

from _load import FIX, load

g = load("trader-groww", "groww")
DIR = os.path.join(FIX, "trader-groww")


def run(*args):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = g.main(list(args))
    return code, buf.getvalue()


class Groww(unittest.TestCase):
    def test_totp_matches_rfc6238(self):
        # RFC 6238 test vector: secret "12345678901234567890", T=59 -> 94287082 (8 digits)
        import base64
        secret = base64.b32encode(b"12345678901234567890").decode()
        self.assertEqual(g.totp(secret, at=59, digits=8), "94287082")

    def test_approval_checksum_is_sha256_of_secret_and_timestamp(self):
        import hashlib
        self.assertEqual(g.approval_checksum("s", 1700000000),
                         hashlib.sha256(b"s1700000000").hexdigest())

    def test_candle_time_epoch_and_string_are_ist(self):
        self.assertEqual(g.candle_time(1765943100), datetime.datetime(2025, 12, 17, 9, 15))
        self.assertEqual(g.candle_time("2026-12-17T09:15:00"), datetime.datetime(2026, 12, 17, 9, 15))

    def test_orb_triggers_with_a_sized_plan(self):
        code, out = run("setups", "--offline", DIR, "--symbols", "DEMO,FLAT", "--now", "2026-12-17 09:47",
                        "--json")
        self.assertEqual(code, 0)
        r = json.loads(out)
        hit = r["orb"][0]
        self.assertEqual((hit["symbol"], hit["at"]), ("DEMO", "9:40 AM"))
        p = hit["plan"]
        self.assertEqual((p["entry"], p["stop"], p["target"], p["qty"]), (104.0, 100.5, 107.5, 285))
        self.assertLessEqual(p["loss_at_stop"], 1000)
        self.assertEqual(r["waiting"][0]["symbol"], "FLAT")

    def test_bar_still_forming_does_not_trigger(self):
        _, out = run("setups", "--offline", DIR, "--symbols", "DEMO", "--now", "2026-12-17 09:39", "--json")
        self.assertEqual(json.loads(out)["orb"], [])

    def test_before_the_range_is_done_only_daily(self):
        _, out = run("setups", "--offline", DIR, "--symbols", "DEMO", "--now", "2026-12-17 09:20", "--json")
        r = json.loads(out)
        self.assertFalse(r["intraday"])
        self.assertEqual(r["daily"][0]["setups"], ["breakout_20d"])

    def test_fno_universe_is_stock_futures_without_indices(self):
        with open(os.path.join(DIR, "instrument.csv"), encoding="utf-8") as fh:
            self.assertEqual(g.fno_stocks(fh.read()), {"DEMO": 250, "FLAT": 500})
        code, out = run("setups", "--offline", DIR, "--universe", "fno", "--instruments",
                        os.path.join(DIR, "instrument.csv"), "--now", "2026-12-17 09:47", "--json")
        r = json.loads(out)
        self.assertEqual((r["universe"], r["scanned"], r["orb"][0]["fno_lot"]), ("fno", 2, 250))

    def test_no_keys_is_a_plain_error(self):
        with self.assertRaises(g.GrowwError):
            g.access_token({})


if __name__ == "__main__":
    unittest.main()
