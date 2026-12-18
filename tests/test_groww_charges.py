import unittest

from _load import load

C = load("trader-groww", "charges")


class Charges(unittest.TestCase):
    def test_matches_groww_intraday_screen(self):
        c = C.charges("intraday", 50, 1000, 1500)
        self.assertEqual((c["stt"], c["exchange"], c["gst"], c["stamp"], c["total"], c["net"]),
                         (19.0, 3.84, 7.91, 1.5, 72.38, 24927.62))

    def test_matches_groww_fno_screen(self):
        c = C.charges("option", 50, 1000, 1500)
        self.assertEqual((c["stt"], c["exchange"], c["gst"], c["total"], c["net"]),
                         (113.0, 43.79, 15.11, 213.53, 24786.47))


if __name__ == "__main__":
    unittest.main()
