import json
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from io import BytesIO
from unittest.mock import patch

from _load import load

dashboard = load("output", "server")


class DashboardHelpers(unittest.TestCase):
    def test_ticker_validation_normalizes_and_rejects_bad_input(self):
        self.assertEqual(dashboard.valid_symbol(" brk.b "), "BRK.B")
        self.assertEqual(dashboard.valid_symbol("3m"), "3M")
        for value in ("", "TSLA;rm", "../../AAPL", "TOOLONGGG"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                dashboard.valid_symbol(value)

    def test_groww_symbol_validation_and_server_side_authentication(self):
        self.assertEqual(dashboard.valid_groww_symbol(" nifty "), "NIFTY")
        for value in ("", "NIFTY/50", "NIFTY;bad", "A" * 31):
            with self.subTest(value=value), self.assertRaises(ValueError):
                dashboard.valid_groww_symbol(value)
        self.assertEqual(dashboard.valid_groww_exchange("nse"), "NSE")
        for value in ("", "NYSE", "NSE;bad"):
            with self.subTest(exchange=value), self.assertRaises(ValueError):
                dashboard.valid_groww_exchange(value)
        self.assertEqual(dashboard.valid_groww_expiry("2026-11-26"), "2026-11-26")
        for value in ("", "2026-02-30", "20261126"):
            with self.subTest(expiry=value), self.assertRaises(ValueError):
                dashboard.valid_groww_expiry(value)

        captured = {}

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            captured["headers"] = {
                name.lower(): value for name, value in request.header_items()
            }
            captured["timeout"] = timeout
            return BytesIO(b'{"ltp": 24500.5, "symbol": "NIFTY"}')

        with patch.dict(dashboard.os.environ, {"GROWW_ACCESS_TOKEN": "test-token"}):
            with patch.object(dashboard.urllib.request, "urlopen", side_effect=fake_urlopen):
                quote = dashboard._get_groww_quote("nifty")
        query = dashboard.urllib.parse.parse_qs(urllib.parse.urlsplit(captured["url"]).query)
        self.assertEqual(quote["ltp"], 24500.5)
        self.assertEqual(query, {
            "exchange": ["NSE"],
            "segment": ["CASH"],
            "trading_symbol": ["NIFTY"],
        })
        self.assertEqual(captured["headers"]["authorization"], "Bearer test-token")
        self.assertEqual(captured["headers"]["x-api-version"], "1.0")
        self.assertEqual(captured["timeout"], 15)

    def test_groww_option_chain_request_uses_validated_path_and_expiry(self):
        captured = {}

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            captured["headers"] = {
                name.lower(): value for name, value in request.header_items()
            }
            return BytesIO(b'{"status":"SUCCESS","payload":{"underlying_ltp":25000,"strikes":{}}}')

        with patch.dict(dashboard.os.environ, {"GROWW_ACCESS_TOKEN": "test-token"}):
            with patch.object(dashboard.urllib.request, "urlopen", side_effect=fake_urlopen):
                result = dashboard._get_groww_option_chain("nse", "nifty", "2026-11-26")
        parsed_url = urllib.parse.urlsplit(captured["url"])
        self.assertEqual(
            parsed_url.path,
            "/v1/option-chain/exchange/NSE/underlying/NIFTY",
        )
        self.assertEqual(
            urllib.parse.parse_qs(parsed_url.query),
            {"expiry_date": ["2026-11-26"]},
        )
        self.assertEqual(captured["headers"]["authorization"], "Bearer test-token")
        self.assertEqual(result["payload"]["underlying_ltp"], 25000)

    def test_groww_quote_requires_a_server_token(self):
        with patch.dict(dashboard.os.environ, {"GROWW_ACCESS_TOKEN": ""}):
            with self.assertRaises(dashboard.GrowwConfigurationError):
                dashboard._get_groww_quote("NIFTY")

    def test_trade_levels_only_exist_after_a_trigger(self):
        waiting = {"status": "waiting"}
        self.assertIsNone(dashboard.build_trade_plan("TSLA", waiting))

        triggered = {
            "status": "triggered",
            "date": "2026-10-19",
            "interval": "5m",
            "or_minutes": 15,
            "opening_range": {"high": 362.18, "low": 354.47},
            "trigger": {"price": 364.18, "time": "10:15 AM", "bar_index": 8},
        }
        plan = dashboard.build_trade_plan("TSLA", triggered)
        self.assertEqual((plan["entry"], plan["stop"], plan["target"]), (364.18, 358.32, 370.04))
        self.assertEqual(plan["risk_per_share"], 5.86)

    def test_sizing_uses_repo_position_sizer_and_supplied_limits(self):
        plan = {
            "symbol": "TSLA",
            "side": "buy",
            "date": "2026-10-19",
            "setup": "orb",
            "entry": 364.18,
            "entry_time": "10:15 AM",
            "stop": 358.32,
            "target": 370.04,
            "risk_per_share": 5.86,
            "stop_label": "opening-range midpoint",
            "target_label": "1R",
            "flat_by": "15:55",
        }
        sizing = dashboard.size_trade(plan, 5000, 50)
        self.assertEqual((sizing["qty"], sizing["cost"], sizing["max_loss"]), (8, 2913.44, 46.88))
        self.assertEqual(sizing["bound_by"], "max loss")

    def test_pe_is_derived_only_from_positive_ttm_eps(self):
        facts = {"result": {"ttm": {"eps_diluted": 10}}}
        self.assertEqual(dashboard.derived_pe(200, facts), 20.0)
        self.assertIsNone(dashboard.derived_pe(200, {"result": {"ttm": {"eps_diluted": -1}}}))
        self.assertIsNone(dashboard.derived_pe(200, {}))

    def test_quote_change_uses_dedicated_quote_previous_close(self):
        market = {"price": 100, "previous_close": None, "change_pct": None, "currency": "USD"}
        dashboard._apply_quote(market, {"price": 98, "prev_close": 100, "time": "2026-11-16T14:00:00Z"})
        self.assertEqual(market["change_pct"], -2.0)
        self.assertEqual(market["previous_close"], 100)
        self.assertEqual(market["quote_time"], "2026-11-16T14:00:00Z")

    def test_input_limits_reject_nonfinite_and_nonpositive_values(self):
        self.assertEqual(dashboard.positive_number("5000", "Budget", 10000), 5000.0)
        for value in ("0", "-1", "nan", "inf", "10001"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                dashboard.positive_number(value, "Budget", 10000)
        self.assertEqual(
            dashboard.positive_number("1e15", "Budget", 1e15), 1e15)

    def test_market_pages_render_distinct_views_from_shared_template(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.DashboardHandler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            for path, market in (("/india.html", "india"), ("/usa.html", "usa")):
                with self.subTest(path=path):
                    url = "http://127.0.0.1:%d%s" % (server.server_port, path)
                    with urllib.request.urlopen(url) as response:
                        html = response.read().decode("utf-8")
                    self.assertIn('<body data-market="%s">' % market, html)
                    self.assertIn('href="india.html"', html)
                    self.assertIn('href="usa.html"', html)
                    self.assertIn("body[data-market=\"usa\"] .india-only", html)
                    self.assertIn("body[data-market=\"india\"] .usa-only", html)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_popular_stock_watchlists_use_market_quotes(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.DashboardHandler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with patch.object(
                    dashboard, "_get_quote",
                    side_effect=lambda symbol: {"price": 102, "prev_close": 100}) as usa_quote:
                url = "http://127.0.0.1:%d/api/popular-stocks?market=usa" % server.server_port
                with urllib.request.urlopen(url) as response:
                    usa = json.loads(response.read())
                self.assertEqual(len(usa["items"]), 5)
                self.assertEqual(usa["items"][0]["symbol"], "NVDA")
                self.assertEqual(
                    (usa["items"][0]["price"], usa["items"][0]["change"],
                     usa["items"][0]["change_pct"], usa["items"][0]["currency"]),
                    (102, 2, 2, "USD"),
                )
                self.assertEqual(usa_quote.call_count, 5)

            with patch.object(
                    dashboard, "_get_groww_quote",
                    side_effect=lambda symbol: {
                        "payload": {"ltp": 1000, "prev_close": 950}}) as india_quote:
                url = "http://127.0.0.1:%d/api/popular-stocks?market=india" % server.server_port
                with urllib.request.urlopen(url) as response:
                    india = json.loads(response.read())
                self.assertEqual(len(india["items"]), 5)
                self.assertEqual(india["items"][0]["symbol"], "RELIANCE")
                self.assertEqual(india["items"][0]["currency"], "INR")
                self.assertEqual(india["items"][0]["change_pct"], 5.26)
                self.assertEqual(india_quote.call_count, 5)

            with patch.object(
                    dashboard, "_get_groww_quote",
                    side_effect=dashboard.GrowwConfigurationError(
                        "Set GROWW_ACCESS_TOKEN in the server's environment.")):
                url = "http://127.0.0.1:%d/api/popular-stocks?market=india" % server.server_port
                with self.assertRaises(urllib.error.HTTPError) as raised:
                    urllib.request.urlopen(url)
                self.assertEqual(raised.exception.code, 503)
                payload = json.loads(raised.exception.read())
                raised.exception.close()
                self.assertIn("GROWW_ACCESS_TOKEN", payload["error"])
                self.assertEqual(len(payload["items"]), 5)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_quote_endpoint_returns_quote_and_market_clock(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.DashboardHandler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with patch.object(dashboard, "_get_quote", return_value={"price": 123.45}) as quote, \
                    patch.object(dashboard, "_get_market_clock", return_value={"open": True}) as clock:
                url = "http://127.0.0.1:%d/api/quote?symbol=3M" % server.server_port
                with urllib.request.urlopen(url) as response:
                    payload = json.loads(response.read())
                self.assertEqual(payload, {
                    "quote": {"price": 123.45},
                    "market_clock": {"open": True},
                })
                quote.assert_called_once_with("3M")
                clock.assert_called_once_with()
            with patch.object(
                    dashboard, "_get_groww_quote",
                    return_value={"ltp": 24500.5, "symbol": "NIFTY"}):
                url = "http://127.0.0.1:%d/api/groww-quote?trading_symbol=NIFTY" % server.server_port
                with urllib.request.urlopen(url) as response:
                    payload = json.loads(response.read())
                self.assertEqual(payload["quote"], {"ltp": 24500.5, "symbol": "NIFTY"})
                self.assertEqual((payload["exchange"], payload["segment"]), ("NSE", "CASH"))
                self.assertEqual(payload["trading_symbol"], "NIFTY")
                self.assertTrue(payload["fetched_at"])
            with patch.object(
                    dashboard, "_get_groww_option_chain",
                    return_value={"status": "SUCCESS", "payload": {"strikes": {}}}):
                url = ("http://127.0.0.1:%d/api/groww-option-chain?"
                       "exchange=NSE&underlying=NIFTY&expiry_date=2026-11-26") % server.server_port
                with urllib.request.urlopen(url) as response:
                    payload = json.loads(response.read())
                self.assertEqual(payload["exchange"], "NSE")
                self.assertEqual(payload["underlying"], "NIFTY")
                self.assertEqual(payload["expiry_date"], "2026-11-26")
                self.assertEqual(payload["option_chain"]["status"], "SUCCESS")
        finally:
            server.shutdown()
            thread.join()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
