#!/usr/bin/env python3
"""Serve the local stock dashboard and its read-only data API."""

import datetime
import json
import math
import mimetypes
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTPUT = Path(__file__).resolve().parent
DEFAULT_BUDGET = 5000.0
DEFAULT_MAX_LOSS = 50.0
PERIODS = {"1mo", "3mo", "6mo", "1y", "5y"}
POPULAR_STOCKS = {
    "usa": (
        ("NVDA", "NVIDIA"),
        ("SPY", "SPDR S&P 500 ETF"),
        ("AMD", "Advanced Micro Devices"),
        ("MU", "Micron Technology"),
        ("AAPL", "Apple"),
    ),
    "india": (
        ("RELIANCE", "Reliance Industries"),
        ("TCS", "Tata Consultancy Services"),
        ("HDFCBANK", "HDFC Bank"),
        ("INFY", "Infosys"),
        ("ICICIBANK", "ICICI Bank"),
    ),
}
SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,8}(?:[.-][A-Z0-9]{1,3})?$")
GROWW_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9&._-]{0,29}$")
UA = ("Mozilla/5.0 (compatible; day-trader-skill/2.0; "
      "+https://github.com/Jakeschincariol/day-trader-skill)")

_entry = None
_exit = None
_size = None
_module_lock = threading.Lock()


class GrowwConfigurationError(Exception):
    pass


def valid_symbol(value):
    symbol = str(value or "").strip().upper()
    if not SYMBOL_RE.fullmatch(symbol):
        raise ValueError("Enter a valid ticker using letters/numbers, such as TSLA, 3M, or BRK.B.")
    return symbol


def valid_groww_symbol(value):
    symbol = str(value or "").strip().upper()
    if not GROWW_SYMBOL_RE.fullmatch(symbol):
        raise ValueError("Enter a valid Groww trading symbol, such as NIFTY or RELIANCE.")
    return symbol


def valid_groww_exchange(value):
    exchange = str(value or "").strip().upper()
    if exchange not in ("NSE", "BSE"):
        raise ValueError("Choose NSE or BSE for the Groww option chain.")
    return exchange


def valid_groww_expiry(value):
    expiry = str(value or "").strip()
    try:
        parsed = datetime.date.fromisoformat(expiry)
    except ValueError:
        raise ValueError("Enter an expiry date in YYYY-MM-DD format.")
    if parsed.isoformat() != expiry:
        raise ValueError("Enter an expiry date in YYYY-MM-DD format.")
    return expiry


def positive_number(value, name, maximum):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be a number." % name)
    if not math.isfinite(number) or number <= 0 or number > maximum:
        raise ValueError("%s must be greater than 0 and no more than %s." % (name, maximum))
    return number


def _load_skill(folder, filename):
    path = ROOT / folder / filename
    import importlib.util

    spec = importlib.util.spec_from_file_location("dashboard_" + filename[:-3], str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError("Could not load %s." % path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _skills():
    global _entry, _exit, _size
    if _entry is None:
        with _module_lock:
            if _entry is None:
                _entry = _load_skill("trader-entry", "entry.py")
                _exit = _load_skill("trader-exit", "exit.py")
                _size = _load_skill("trader-budget", "size.py")
    return _entry, _exit, _size


def build_trade_plan(symbol, result):
    if result.get("status") != "triggered":
        return None
    opening_range = result.get("opening_range") or {}
    trigger = result.get("trigger") or {}
    if not all(opening_range.get(key) is not None for key in ("high", "low")):
        return None
    if trigger.get("price") is None:
        return None

    _, exit_tool, _ = _skills()
    values = exit_tool.compute(
        trigger["price"], "or_mid", None, "r", exit_tool.D("1"),
        or_high=opening_range["high"], or_low=opening_range["low"])
    return {
        "created_by": "trader-exit",
        "symbol": symbol,
        "side": "buy",
        "date": result["date"],
        "setup": "orb",
        "entry": float(values["entry"]),
        "entry_time": trigger["time"],
        "entry_bar": trigger["bar_index"],
        "interval": result["interval"],
        "opening_range": {
            "high": opening_range["high"],
            "low": opening_range["low"],
            "minutes": result["or_minutes"],
        },
        "stop": float(values["stop"]),
        "stop_rule": "or_mid",
        "stop_label": values["stop_label"],
        "target": float(values["target"]),
        "target_r": 1.0,
        "target_label": values["target_label"],
        "risk_per_share": float(values["risk"]),
        "reward_risk": float(values["reward_risk"]),
        "flat_by": "15:55",
    }


def size_trade(plan, budget, max_loss):
    if plan is None:
        return None
    _, _, size_tool = _skills()
    with open(ROOT / "trader-budget" / "config.example.json", encoding="utf-8") as fh:
        config = json.load(fh)
    config["max_loss_per_trade_usd"] = max_loss
    sized = size_tool.size_trade(plan, config, budget=budget, today=plan["date"])
    return {
        "qty": sized["qty"],
        "cost": sized["cost"],
        "max_loss": sized["max_loss"],
        "risk_per_share": sized["risk_per_share"],
        "bound_by": sized["bound_by"],
        "refusal": sized["refusal"],
        "limits": sized["limits"],
        "budget": sized["budget"],
        "max_loss_per_trade_usd": sized["max_loss_per_trade_usd"],
    }


def derived_pe(price, fundamentals):
    """Return price / SEC-reported TTM diluted EPS where both inputs are usable."""
    try:
        eps = float(fundamentals["result"]["ttm"]["eps_diluted"])
        price = float(price)
    except (KeyError, TypeError, ValueError):
        return None
    if not math.isfinite(price) or not math.isfinite(eps) or price <= 0 or eps <= 0:
        return None
    return round(price / eps, 2)


def _run_cli(*args, timeout=75):
    completed = subprocess.run(
        [sys.executable, str(ROOT / args[0])] + list(args[1:]),
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    try:
        payload = json.loads(completed.stdout)
    except (TypeError, ValueError):
        message = completed.stderr.strip() or completed.stdout.strip() or "Tool returned no output."
        raise RuntimeError(message)
    return payload


def _get_chart(symbol, period):
    entry, _, _ = _skills()
    raw = entry.yahoo_get(entry.chart_path(symbol, period, "1d"))
    chart = entry.parse_chart(raw, symbol)
    meta = chart["meta"]
    bars = []
    for bar in chart["bars"]:
        values = (bar.get("o"), bar.get("h"), bar.get("l"), bar.get("c"))
        if not all(value is not None and math.isfinite(float(value)) for value in values):
            continue
        stamp = datetime.datetime.fromtimestamp(
            bar["t"], datetime.timezone.utc).isoformat()
        bars.append({
            "time": stamp,
            "open": float(bar["o"]),
            "high": float(bar["h"]),
            "low": float(bar["l"]),
            "close": float(bar["c"]),
            "volume": bar.get("v"),
        })
    if not bars:
        raise RuntimeError("Yahoo returned no daily price bars for %s." % symbol)
    price = meta.get("regularMarketPrice") or bars[-1]["close"]
    return {
        "symbol": symbol,
        "name": meta.get("longName") or meta.get("shortName") or symbol,
        "currency": meta.get("currency") or "USD",
        "price": float(price),
        "previous_close": None,
        "change_pct": None,
        "market_time": meta.get("regularMarketTime"),
        "exchange": meta.get("exchangeName") or meta.get("fullExchangeName"),
        "bars": bars,
        "source": "Yahoo Finance chart (unofficial; may be delayed)",
    }


def _get_quote(symbol):
    payload = _run_cli("trader-alerts/alerts.py", "quote", symbol, "--json")
    quote = (payload.get("quotes") or {}).get(symbol)
    if not quote:
        raise RuntimeError("; ".join(payload.get("errors") or ["No quote returned for %s." % symbol]))
    return quote


def _groww_get_json(url):
    token = os.environ.get("GROWW_ACCESS_TOKEN", "").strip()
    if not token:
        raise GrowwConfigurationError(
            "Set GROWW_ACCESS_TOKEN in the server's environment to enable Groww data.")
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "Authorization": "Bearer " + token,
            "X-API-VERSION": "1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError("Groww request failed with HTTP %s." % exc.code)
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("Could not reach Groww's API.") from exc

    try:
        result = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RuntimeError("Groww returned a non-JSON response.")
    if not isinstance(result, (dict, list)):
        raise RuntimeError("Groww returned an unexpected response.")
    if isinstance(result, dict) and result.get("status") == "FAILURE":
        raise RuntimeError("Groww returned a failure response.")
    return result


def _get_groww_quote(symbol):
    symbol = valid_groww_symbol(symbol)
    query = urllib.parse.urlencode({
        "exchange": "NSE",
        "segment": "CASH",
        "trading_symbol": symbol,
    })
    return _groww_get_json("https://api.groww.in/v1/live-data/quote?" + query)


def _quote_number(payload, aliases):
    if isinstance(payload, dict):
        for key, value in payload.items():
            normalized = re.sub(r"[^a-z]", "", str(key).lower())
            if normalized in aliases and value is not None:
                try:
                    number = float(str(value).strip().rstrip("%"))
                except ValueError:
                    continue
                if math.isfinite(number):
                    return number
        for value in payload.values():
            number = _quote_number(value, aliases)
            if number is not None:
                return number
    elif isinstance(payload, list):
        for value in payload:
            number = _quote_number(value, aliases)
            if number is not None:
                return number
    return None


def _popular_quote_item(market, symbol, name):
    try:
        quote = _get_quote(symbol) if market == "usa" else _get_groww_quote(symbol)
    except (GrowwConfigurationError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        return {"symbol": symbol, "name": name, "error": str(exc)}

    price = _quote_number(
        quote, {"price", "ltp", "lastprice", "lasttradedprice", "currentprice"})
    previous_close = _quote_number(
        quote, {"prevclose", "previousclose", "previousdayclose"})
    change = _quote_number(quote, {"change", "daychange", "netchange", "pricechange"})
    change_pct = _quote_number(
        quote, {"changepct", "changepercent", "daychangepercent", "daychangeperc"})
    if price is None:
        return {
            "symbol": symbol,
            "name": name,
            "error": "The provider response did not include a recognizable last price.",
        }
    if change is None and previous_close is not None:
        change = price - previous_close
    if change_pct is None and change is not None and previous_close:
        change_pct = change / previous_close * 100
    return {
        "symbol": symbol,
        "name": name,
        "price": price,
        "change": round(change, 2) if change is not None else None,
        "change_pct": round(change_pct, 2) if change_pct is not None else None,
        "currency": "USD" if market == "usa" else "INR",
    }


def get_popular_stocks(market):
    market = str(market or "").strip().lower()
    if market not in POPULAR_STOCKS:
        raise ValueError("Choose either the USA or India watchlist.")
    stocks = POPULAR_STOCKS[market]
    with ThreadPoolExecutor(max_workers=len(stocks)) as pool:
        items = list(pool.map(
            lambda stock: _popular_quote_item(market, stock[0], stock[1]), stocks))
    return {
        "market": market,
        "items": items,
        "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }


def _get_groww_option_chain(exchange, underlying, expiry_date):
    exchange = valid_groww_exchange(exchange)
    underlying = valid_groww_symbol(underlying)
    expiry_date = valid_groww_expiry(expiry_date)
    base = "https://api.groww.in/v1/option-chain/exchange/%s/underlying/%s" % (
        urllib.parse.quote(exchange, safe=""),
        urllib.parse.quote(underlying, safe=""),
    )
    query = urllib.parse.urlencode({"expiry_date": expiry_date})
    return _groww_get_json(base + "?" + query)


def _get_market_clock():
    return _run_cli("trader-alerts/alerts.py", "clock", "--json")


def _apply_quote(market, quote):
    market["price"] = float(quote["price"])
    market["previous_close"] = quote.get("prev_close")
    previous = quote.get("prev_close")
    market["change_pct"] = (
        round((market["price"] / float(previous) - 1) * 100, 2)
        if previous else None
    )
    market["currency"] = quote.get("currency") or market["currency"]
    market["quote_time"] = quote.get("time")
    market["source"] = "Yahoo Finance quote (unofficial; may be delayed)"


def _get_entry_and_plan(symbol, budget, max_loss):
    entry, _, _ = _skills()
    now_utc = entry.utc_now()
    chart = entry.get_chart(symbol, "5m", today=entry.to_eastern(now_utc).date())
    cfg = entry.read_config(str(ROOT / "trader" / "config.json"))
    raw_result = entry.evaluate(chart, now_utc, setup="orb", or_minutes=15, interval="5m", cfg=cfg)
    result = entry.public(raw_result)
    plan = build_trade_plan(symbol, result)
    sizing = size_trade(plan, budget, max_loss)
    return {
        "entry": result,
        "plan": plan,
        "sizing": sizing,
        "bars": [
            {"time": datetime.datetime.fromtimestamp(
                b["t"], datetime.timezone.utc).isoformat(),
             "open": b["o"], "high": b["h"], "low": b["l"], "close": b["c"], "volume": b["v"]}
            for b in chart["bars"]
        ],
    }


def _get_news(symbol):
    return _run_cli(
        "trader-news/news.py", "--tickers", symbol, "--hours", "72",
        "--dry-run", "--json")


def _get_fundamentals(symbol):
    return _run_cli(
        "trader-analyst/facts.py", symbol, "--quarters", "6", "--no-filings", "--json")


def analyze(symbol, period="3mo", budget=DEFAULT_BUDGET, max_loss=DEFAULT_MAX_LOSS):
    symbol = valid_symbol(symbol)
    if period not in PERIODS:
        raise ValueError("Choose a chart range from 1mo, 3mo, 6mo, 1y, or 5y.")
    budget = positive_number(budget, "Account budget", 1_000_000_000_000_000)
    max_loss = positive_number(max_loss, "Maximum loss per trade", 1_000_000_000_000_000)
    data = {"symbol": symbol, "period": period, "as_of": datetime.datetime.now(
        datetime.timezone.utc).isoformat(), "errors": {}}
    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = {
            "market": pool.submit(_get_chart, symbol, period),
            "quote": pool.submit(_get_quote, symbol),
            "market_clock": pool.submit(_get_market_clock),
            "trade": pool.submit(_get_entry_and_plan, symbol, budget, max_loss),
            "news": pool.submit(_get_news, symbol),
            "fundamentals": pool.submit(_get_fundamentals, symbol),
        }
        for key, future in jobs.items():
            try:
                data[key] = future.result()
            except Exception as exc:
                data["errors"][key] = str(exc)
    if "market" in data and "quote" in data:
        _apply_quote(data["market"], data.pop("quote"))
    if "market" in data and "fundamentals" in data:
        result = (data["fundamentals"][0].get("result")
                  if data["fundamentals"] else None)
        data["fundamentals"] = {
            "company": result,
            "pe_ttm": derived_pe(data["market"]["price"], {"result": result}) if result else None,
        }
    return data


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "DayTraderDashboard/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _json(self, status, payload):
        body = json.dumps(payload, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/api/health":
            self._json(200, {"ok": True})
            return
        if parsed.path == "/api/groww-quote":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                symbol = valid_groww_symbol(query.get("trading_symbol", [""])[0])
                quote = _get_groww_quote(symbol)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except GrowwConfigurationError as exc:
                self._json(503, {"error": str(exc)})
                return
            except RuntimeError as exc:
                self._json(502, {"error": str(exc)})
                return
            self._json(200, {
                "quote": quote,
                "trading_symbol": symbol,
                "exchange": "NSE",
                "segment": "CASH",
                "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            })
            return
        if parsed.path == "/api/groww-option-chain":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                exchange = valid_groww_exchange(query.get("exchange", [""])[0])
                underlying = valid_groww_symbol(query.get("underlying", [""])[0])
                expiry_date = valid_groww_expiry(query.get("expiry_date", [""])[0])
                option_chain = _get_groww_option_chain(exchange, underlying, expiry_date)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except GrowwConfigurationError as exc:
                self._json(503, {"error": str(exc)})
                return
            except RuntimeError as exc:
                self._json(502, {"error": str(exc)})
                return
            self._json(200, {
                "option_chain": option_chain,
                "exchange": exchange,
                "underlying": underlying,
                "expiry_date": expiry_date,
                "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            })
            return
        if parsed.path == "/api/popular-stocks":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                result = get_popular_stocks(query.get("market", [""])[0])
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            if not any(item.get("price") is not None for item in result["items"]):
                result["error"] = next(
                    (item["error"] for item in result["items"] if item.get("error")),
                    "No quotes were returned for this watchlist.",
                )
                self._json(503, result)
                return
            self._json(200, result)
            return
        if parsed.path == "/api/quote":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                symbol = valid_symbol(query.get("symbol", [""])[0])
                self._json(200, {
                    "quote": _get_quote(symbol),
                    "market_clock": _get_market_clock(),
                })
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
            except Exception as exc:
                self._json(502, {"error": str(exc)})
            return
        if parsed.path == "/api/analyze":
            query = urllib.parse.parse_qs(parsed.query)
            try:
                result = analyze(
                    query.get("symbol", [""])[0],
                    query.get("period", ["3mo"])[0],
                    query.get("budget", [DEFAULT_BUDGET])[0],
                    query.get("max_loss", [DEFAULT_MAX_LOSS])[0],
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(200, result)
            return
        market_page = {"/india.html": "india", "/usa.html": "usa"}.get(parsed.path)
        if parsed.path == "/" or market_page:
            relative = "dashboard.html"
        else:
            relative = urllib.parse.unquote(parsed.path.lstrip("/"))
        target = (OUTPUT / relative).resolve()
        if target != OUTPUT and OUTPUT not in target.parents:
            self._json(404, {"error": "Not found."})
            return
        if not target.is_file():
            self._json(404, {"error": "Not found."})
            return
        content = target.read_bytes()
        if market_page:
            marker = b'<body data-market="usa">'
            if marker not in content:
                self._json(500, {"error": "Market page template is missing its market marker."})
                return
            content = content.replace(
                marker, ('<body data-market="%s">' % market_page).encode("ascii"), 1)
        content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type + ("; charset=utf-8" if content_type.startswith("text/") else ""))
        self.send_header("Content-Length", str(len(content)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(content)

    def do_POST(self):
        self._json(405, {"error": "Only read-only GET requests are supported."})

    def do_PUT(self):
        self._json(405, {"error": "Only read-only GET requests are supported."})

    def do_DELETE(self):
        self._json(405, {"error": "Only read-only GET requests are supported."})


def main():
    host = "127.0.0.1"
    port = int(os.environ.get("PORT", "8765"))
    server = ThreadingHTTPServer((host, port), DashboardHandler)
    print("Day Trader dashboard: http://%s:%d" % (host, port), flush=True)
    print("Local-only and read-only; Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping dashboard.", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
