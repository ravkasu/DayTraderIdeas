#!/usr/bin/env python3
"""Groww bridge for the Day Trader pack: Indian (NSE) trade setups from your Groww account's
market data. Standard library only. It reads candles. It never places an order.

    python3 groww.py auth                                  # check your keys, get today's access token
    python3 groww.py setups                                # NIFTY 50: daily setups + opening-range breakouts
    python3 groww.py setups --universe fno                 # every NSE stock with futures (~200)
    python3 groww.py setups --symbols RELIANCE,TCS,INFY    # or --watchlist FILE (one symbol a line)
    python3 groww.py setups --capital 100000 --max-loss 1000 --write
    python3 groww.py setups --now "2026-12-17 10:15"       # replay a time (India time, IST)
    python3 groww.py setups --offline DIR                  # read saved Groww responses instead

Keys, in environment variables only (never in a file in this repo, never in the chat):
    GROWW_ACCESS_TOKEN                     a token you already have (valid for the day), or
    GROWW_API_KEY + GROWW_TOTP_SECRET      the TOTP flow: this tool makes the 6-digit code itself, or
    GROWW_API_KEY + GROWW_API_SECRET       the approval flow (approve the key in Groww each day first)
Make them on Groww Cloud's API Keys page. The Trading API is a paid Groww subscription.

Data: GET https://api.groww.in/v1/historical/candles (exchange NSE, segment CASH,
groww_symbol NSE-<SYMBOL>). 5-minute candles for today, 1-day candles for about 6 months.

Session: NSE cash, 9:15 AM to 3:30 PM IST, Monday to Friday. Exchange holidays are
not listed here: on a holiday Groww simply has no candles for the day and the tool says so.

Setups:
  daily  the scanner's close-only rules on Groww daily candles: breakout_20d, bull_flag,
         reclaim_ma20, oversold, oversold_bounce (see trader-scanner)
  orb    opening-range breakout on 5-minute candles. The range is the first --or-minutes (15)
         from 9:15. Triggered = the first COMPLETED bar after the range that closed above the
         range high. Waiting = not yet, with the distance. Long side only.

For every ORB trigger it writes a plan, the same one trader-exit would: entry = the trigger
close, stop = the range midpoint (--stop or-mid) or the range low (--stop or-low), target =
--target-r times the risk, and a size: floor(max loss / risk a share), capped by capital.
Flat by --flat-by (15:10, before Groww's intraday auto square-off).

A setup is a chart that matched a rule, not a reason to buy. Not financial advice.
Exit code 0 when it found a setup, 1 when it did not or could not run.
"""

import argparse
import base64
import csv
import io
import datetime
import hashlib
import hmac
import importlib.util
import json
import math
import os
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
API = "https://api.groww.in"
IST = datetime.timedelta(hours=5, minutes=30)
OPEN = datetime.time(9, 15)
CLOSE = datetime.time(15, 30)
BAR_MIN = 5
DAILY_DAYS = 175          # Groww allows 180 days of 1-day candles a request
MIN_DAILY_BARS = 30
UA = "day-trader-skill/2.0 trader-groww"
INSTRUMENTS_URL = "https://growwapi-assets.groww.in/instruments/instrument.csv"

# NIFTY 50 constituents (check NSE for the current list; pass --symbols or --watchlist to change it)
NIFTY50 = ["ADANIENT", "ADANIPORTS", "APOLLOHOSP", "ASIANPAINT", "AXISBANK", "BAJAJ-AUTO",
           "BAJFINANCE", "BAJAJFINSV", "BEL", "BHARTIARTL", "CIPLA", "COALINDIA", "DRREDDY",
           "EICHERMOT", "ETERNAL", "GRASIM", "HCLTECH", "HDFCBANK", "HDFCLIFE", "HINDALCO",
           "HINDUNILVR", "ICICIBANK", "INDIGO", "INFY", "ITC", "JIOFIN", "JSWSTEEL", "KOTAKBANK",
           "LT", "M&M", "MARUTI", "MAXHEALTH", "NESTLEIND", "NTPC", "ONGC", "POWERGRID", "RELIANCE",
           "SBILIFE", "SBIN", "SHRIRAMFIN", "SUNPHARMA", "TATACONSUM", "TMPV", "TATASTEEL", "TCS",
           "TECHM", "TITAN", "TRENT", "ULTRACEMCO", "WIPRO"]


class GrowwError(Exception):
    def __init__(self, msg, status=None):
        Exception.__init__(self, msg)
        self.status = status


SDK_HEADERS = {"x-client-id": "growwapi", "x-client-platform": "growwapi-python-client",
               "x-client-platform-version": "1.5.0", "x-api-version": "1.0"}


def _scanner():
    """The scanner's daily rules (find_setups, rsi), so both markets share one definition."""
    path = os.path.join(os.path.dirname(HERE), "trader-scanner", "scan.py")
    spec = importlib.util.spec_from_file_location("trader_scan_for_groww", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- time (IST, no DST)

def now_ist(text=None):
    if not text:
        return (datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + IST).replace(microsecond=0)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise GrowwError('--now wants a time like "2026-12-17 10:15" (India time) or ...Z (UTC)')
    if dt.tzinfo is not None:
        dt = (dt - dt.utcoffset()).replace(tzinfo=None) + IST
    return dt


def candle_time(ts):
    """Groww candle timestamp -> naive IST. Epoch seconds (or ms), or an IST date-time string."""
    if isinstance(ts, (int, float)):
        sec = ts / 1000.0 if ts > 1e11 else ts
        return datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=int(sec)) + IST
    s = str(ts).strip()
    if s.isdigit():
        return candle_time(int(s))
    s = s.replace("Z", "+00:00")
    dt = datetime.datetime.fromisoformat(s.replace(" ", "T") if "T" not in s and len(s) > 10 else s)
    if dt.tzinfo is not None:
        dt = (dt - dt.utcoffset()).replace(tzinfo=None) + IST
    return dt


def clock(t):
    h = t.hour % 12 or 12
    return "%d:%02d %s" % (h, t.minute, "AM" if t.hour < 12 else "PM")


def parse_hhmm(text):
    h, m = text.split(":")
    return datetime.time(int(h), int(m))


# ---------------------------------------------------------------- auth

def totp(secret_b32, at=None, step=30, digits=6):
    """RFC 6238 TOTP (SHA-1), the code an authenticator app shows."""
    raw = secret_b32.strip().strip('"').strip("'")
    if raw.lower().startswith("otpauth://"):  # a pasted QR-code link: take its secret=
        q = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
        raw = (q.get("secret") or [""])[0]
    raw = raw.replace(" ", "").replace("-", "").upper().rstrip("=")
    try:
        key = base64.b32decode(raw + "=" * (-len(raw) % 8))
    except (ValueError, TypeError):
        raise GrowwError("GROWW_TOTP_SECRET is not a TOTP secret (it should be letters A-Z and digits 2-7, "
                         "about 32 characters, from Groww Cloud's API Keys page, the TOTP 'secret'). "
                         "Check you did not swap it with the TOTP token, which goes in GROWW_API_KEY.")
    counter = int((at if at is not None else time.time()) // step)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def approval_checksum(secret, timestamp):
    return hashlib.sha256((secret + str(timestamp)).encode()).hexdigest()


def _request(method, url, headers, body=None, timeout=20, retries=4):
    """One Groww call; on HTTP 429 waits (2, 4, 8, 16 s) and tries again."""
    for i in range(retries + 1):
        try:
            return _request_once(method, url, headers, body, timeout)
        except GrowwError as e:
            if e.status != 429 or i == retries:
                raise
            time.sleep(2 ** (i + 1))


def _request_once(method, url, headers, body=None, timeout=20):
    data = json.dumps(body).encode() if body is not None else None
    hdr = dict(SDK_HEADERS, **headers)
    hdr["x-request-id"] = str(uuid.uuid4())
    hdr["User-Agent"] = UA
    req = urllib.request.Request(url, data=data, method=method, headers=hdr)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        if e.code in (401, 403):
            raise GrowwError("Groww refused the request (HTTP %d): check the key, that today's token is fresh "
                             "and that your Trading API subscription is active. %s" % (e.code, detail), e.code)
        if e.code == 429:
            raise GrowwError("Groww rate limit hit (HTTP 429). Slow down with --pause.", 429)
        raise GrowwError("Groww HTTP %d: %s" % (e.code, detail), e.code)
    except urllib.error.URLError as e:
        raise GrowwError("Could not reach api.groww.in: %s" % e.reason)


def _token_from(doc):
    for d in (doc, doc.get("payload") or {}):
        for k in ("token", "access_token", "accessToken"):
            if d.get(k):
                return d[k]
    raise GrowwError("Groww answered without a token: %s" % json.dumps(doc)[:200])


def access_token(env=None):
    env = os.environ if env is None else env
    if env.get("GROWW_ACCESS_TOKEN"):
        return env["GROWW_ACCESS_TOKEN"].strip(), "GROWW_ACCESS_TOKEN"
    key = (env.get("GROWW_API_KEY") or "").strip()
    if not key:
        raise GrowwError("No Groww keys. Set GROWW_ACCESS_TOKEN, or GROWW_API_KEY with GROWW_TOTP_SECRET "
                         "(or GROWW_API_SECRET) in your environment. Make them on Groww Cloud's API Keys page.")
    hdr = {"Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "application/json",
           "X-API-VERSION": "1.0", "x-request-id": str(uuid.uuid4())}
    if env.get("GROWW_TOTP_SECRET"):
        body = {"key_type": "totp", "totp": totp(env["GROWW_TOTP_SECRET"].strip())}
        how = "TOTP"
    elif env.get("GROWW_API_SECRET"):
        ts = int(time.time())
        body = {"key_type": "approval", "checksum": approval_checksum(env["GROWW_API_SECRET"].strip(), ts),
                "timestamp": ts}
        how = "API key + secret (approve it in Groww today first)"
    else:
        raise GrowwError("GROWW_API_KEY is set but neither GROWW_TOTP_SECRET nor GROWW_API_SECRET is.")
    try:
        doc = _request("POST", API + "/v1/token/api/access", hdr, body)
    except GrowwError as e:
        raise GrowwError("Getting today's access token failed (%s). %s" % (how, e))
    return _token_from(doc), how


class Live(object):
    def __init__(self, token, pause=0.1):
        self.hdr = {"Authorization": "Bearer " + token, "Accept": "application/json", "X-API-VERSION": "1.0"}
        self.pause = pause

    legacy = False  # True once /historical/candles is refused and /historical/candle/range works

    def candles(self, sym, start, end, interval):
        t0, t1 = start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")
        if not self.legacy:
            q = urllib.parse.urlencode({"exchange": "NSE", "segment": "CASH", "groww_symbol": "NSE-" + sym,
                                        "start_time": t0, "end_time": t1, "candle_interval": interval})
            try:
                doc = _request("GET", API + "/v1/historical/candles?" + q, self.hdr)
                time.sleep(self.pause)
                return parse_candles(doc)
            except GrowwError as e:
                if e.status != 403:
                    raise
                self.legacy = True  # the backtesting endpoint is not in this plan: use the older one
        minutes = {"1minute": 1, "5minute": 5, "15minute": 15, "1hour": 60, "1day": 1440}[interval]
        q = urllib.parse.urlencode({"exchange": "NSE", "segment": "CASH", "trading_symbol": sym,
                                    "start_time": t0, "end_time": t1, "interval_in_minutes": minutes})
        doc = _request("GET", API + "/v1/historical/candle/range?" + q, self.hdr)
        time.sleep(self.pause)
        return parse_candles(doc)

    def ltp(self, sym):
        q = urllib.parse.urlencode({"segment": "CASH", "exchange_symbols": "NSE_" + sym})
        return _request("GET", API + "/v1/live-data/ltp?" + q, self.hdr)


class Offline(object):
    """A folder of saved Groww responses: <SYM>-5minute.json and <SYM>-1day.json."""
    def __init__(self, folder):
        self.folder = folder

    def candles(self, sym, start, end, interval):
        path = os.path.join(self.folder, "%s-%s.json" % (sym, interval))
        if not os.path.exists(path):
            raise GrowwError("no offline file %s" % os.path.basename(path))
        with open(path, encoding="utf-8") as fh:
            bars = parse_candles(json.load(fh))
        return [b for b in bars if start <= b["t"] <= end]


def parse_candles(doc):
    """Groww response (wrapped in payload or not) -> [{t, o, h, l, c, v}] sorted, IST."""
    if doc.get("status") and doc.get("status") != "SUCCESS":
        raise GrowwError("Groww: %s" % json.dumps(doc.get("error") or doc)[:200])
    p = doc.get("payload", doc)
    out = {}
    for row in p.get("candles") or []:
        if not row or row[4] is None:
            continue
        t = candle_time(row[0])
        c = float(row[4])

        def num(x):
            return c if x is None else float(x)
        out[t] = {"t": t, "o": num(row[1]), "h": max(num(row[2]), c), "l": min(num(row[3]), c), "c": c,
                  "v": int(row[5] or 0) if len(row) > 5 else 0}
    return [out[k] for k in sorted(out)]


# ---------------------------------------------------------------- setups

def session_bars(bars, day, now):
    """Completed 5-minute bars of `day` inside 9:15 to 3:30, on the grid."""
    out = []
    for b in bars:
        t = b["t"]
        if t.date() != day or t.second or t.minute % BAR_MIN:
            continue
        if t.time() < OPEN or t.time() >= CLOSE:
            continue
        if t + datetime.timedelta(minutes=BAR_MIN) > now:
            continue
        out.append(b)
    return out


def orb(bars, n_range):
    """-> dict with the range and, if it fired, the trigger bar. None when the range is not done."""
    if len(bars) < n_range:
        return None
    rng = bars[:n_range]
    oh, ol = max(b["h"] for b in rng), min(b["l"] for b in rng)
    res = {"or_high": oh, "or_low": ol, "last": bars[-1]["c"], "bars": len(bars), "triggered": False,
           "last_start": bars[-1]["t"].strftime("%H:%M")}
    for b in bars[n_range:]:
        if b["c"] > oh:
            res.update(triggered=True, entry=b["c"],
                       at=clock(b["t"] + datetime.timedelta(minutes=BAR_MIN)), bar_start=b["t"].strftime("%H:%M"))
            break
    return res


def plan(o, stop_rule, target_r, capital, max_loss):
    entry = o["entry"]
    stop = (o["or_high"] + o["or_low"]) / 2.0 if stop_rule == "or-mid" else o["or_low"]
    risk = entry - stop
    if risk <= 0:
        return {"error": "the stop is not under the entry"}
    target = entry + target_r * risk
    qty = int(math.floor(max_loss / risk))
    qty = min(qty, int(capital // entry))
    return {"entry": round(entry, 2), "stop": round(stop, 2), "stop_rule": stop_rule,
            "target": round(target, 2), "target_r": target_r, "risk_per_share": round(risk, 2),
            "qty": qty, "cost": round(qty * entry, 2), "loss_at_stop": round(qty * risk, 2),
            "gain_at_target": round(qty * risk * target_r, 2)}


def run_setups(src, symbols, now, a, scan, daily=True):
    day = now.date()
    n_range = a.or_minutes // BAR_MIN
    range_done = datetime.datetime.combine(day, OPEN) + datetime.timedelta(minutes=a.or_minutes + BAR_MIN)
    intraday_ok = day.weekday() < 5 and now >= range_done
    daily_hits, orb_hits, waiting, failed = [], [], [], {}
    start_d = datetime.datetime.combine(day - datetime.timedelta(days=DAILY_DAYS), datetime.time(0, 0))
    open_dt = datetime.datetime.combine(day, OPEN)
    for sym in symbols:
        try:
            d = src.candles(sym, start_d, now, "1day") if daily else []
        except GrowwError as e:
            failed[sym] = str(e)
            continue
        # today's daily bar counts only after the close
        closes = [b["c"] for b in d if b["t"].date() < day or now.time() >= CLOSE]
        if len(closes) >= MIN_DAILY_BARS:
            tags, nums = scan.find_setups(closes)
            if tags:
                daily_hits.append({"symbol": sym, "setups": tags, "close": round(closes[-1], 2),
                                   "rsi": round(nums["rsi"], 1) if nums["rsi"] is not None else None,
                                   "high20": round(nums["high20"], 2), "ma20": round(nums["ma20"], 2)})
        if not intraday_ok:
            continue
        try:
            m5 = src.candles(sym, open_dt, now, "5minute")
        except GrowwError as e:
            failed[sym] = str(e)
            continue
        o = orb(session_bars(m5, day, now), n_range)
        if not o:
            continue
        row = {"symbol": sym, "or_high": round(o["or_high"], 2), "or_low": round(o["or_low"], 2),
               "last": round(o["last"], 2)}
        if o["triggered"]:
            row.update(at=o["at"], plan=plan(o, a.stop, a.target_r, a.capital, a.max_loss))
            row["late"] = parse_hhmm(o["bar_start"]) >= a.no_entries_after
            row["fresh"] = o["bar_start"] == o["last_start"]  # fired on the bar that just closed
            orb_hits.append(row)
        else:
            row["pct_to_trigger"] = round((o["or_high"] / o["last"] - 1) * 100, 2)
            waiting.append(row)
    waiting.sort(key=lambda r: r["pct_to_trigger"])
    return {"now_ist": now.strftime("%Y-%m-%d %H:%M"), "or_minutes": a.or_minutes, "intraday": intraday_ok,
            "orb": orb_hits, "waiting": waiting[:10], "daily": daily_hits, "failed": failed,
            "settings": {"capital_inr": a.capital, "max_loss_inr": a.max_loss, "stop": a.stop,
                         "target_r": a.target_r, "flat_by": a.flat_by.strftime("%H:%M")}}


def rs(x):
    return "Rs %s" % format(x, ",.2f")


def render(r):
    out = ["Groww setups, NSE, %s IST, %s symbols (%s). A setup is a chart that matched a rule, not advice."
           % (r["now_ist"], r.get("scanned", "?"), r.get("universe", "symbols"))]
    if not r["intraday"]:
        out.append("No opening-range scan: the %d-minute range (from 9:15 AM) and one bar after it are not done "
                   "yet, or it is not a weekday." % r["or_minutes"])
    elif r["orb"]:
        out.append("\nOpening-range breakouts (%d-minute range, long only):" % r["or_minutes"])
        for h in r["orb"]:
            p = h["plan"]
            if "error" in p:
                out.append("  %s: %s" % (h["symbol"], p["error"]))
                continue
            out.append("  %-11s triggered %s at %s (range %s to %s)%s%s" % (
                h["symbol"], h["at"], rs(p["entry"]), rs(h["or_low"]), rs(h["or_high"]),
                ", F&O lot %d" % h["fno_lot"] if h.get("fno_lot") else "",
                "  [after your no-new-entries time]" if h["late"] else ""))
            out.append("      stop %s (%s), target %s (%sR), %d shares = %s; loss at stop %s, gain at target %s; "
                       "flat by %s" % (rs(p["stop"]), p["stop_rule"], rs(p["target"]), p["target_r"], p["qty"],
                                      rs(p["cost"]), rs(p["loss_at_stop"]), rs(p["gain_at_target"]),
                                      r["settings"]["flat_by"]))
    else:
        out.append("\nNo opening-range breakout so far.")
    if r["intraday"] and r["waiting"]:
        out.append("\nClosest to breaking out (not triggered):")
        for w in r["waiting"][:5]:
            out.append("  %-11s last %s, range high %s, %.2f%% away" % (w["symbol"], rs(w["last"]),
                                                                        rs(w["or_high"]), w["pct_to_trigger"]))
    if r["daily"]:
        out.append("\nDaily setups (completed daily closes):")
        for h in r["daily"]:
            out.append("  %-11s %s  close %s, RSI %s" % (h["symbol"], ", ".join(h["setups"]), rs(h["close"]),
                                                       h["rsi"]))
    if r["failed"]:
        out.append("\nCould not read %d: %s" % (len(r["failed"]), "; ".join(
            "%s (%s)" % (k, v) for k, v in sorted(r["failed"].items())[:5])))
    out.append("\nNothing was ordered. Not financial advice.")
    return "\n".join(out)


def fno_stocks(text):
    """Groww's instrument.csv -> {SYMBOL: lot_size} for every NSE stock with futures (indices left out)."""
    rows = list(csv.DictReader(io.StringIO(text)))
    indices = {r["trading_symbol"] for r in rows if r.get("instrument_type") == "IDX"}
    indices |= {"NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY", "NIFTYNXT50", "SENSEX", "BANKEX"}
    out = {}
    for r in rows:
        if r.get("exchange") != "NSE" or r.get("segment") != "FNO" or r.get("instrument_type") != "FUT":
            continue
        u = (r.get("underlying_symbol") or "").strip().upper()
        if not u or u in indices:
            continue
        try:
            lot = int(float(r.get("lot_size") or 0))
        except ValueError:
            lot = 0
        out.setdefault(u, lot)
    return out


# NSE equity tick sizes by price band (NSE circular, 2025). An order price that is not a
# multiple of the tick is rejected by the exchange ("Choose price in multiples of the tick size").
TICK_BANDS = ((250, 0.01), (1000, 0.05), (5000, 0.10), (10000, 0.50), (20000, 1.00))


def band_tick(price):
    for upper, tick in TICK_BANDS:
        if price < upper:
            return tick
    return 5.00


def cash_ticks(text):
    """Groww's instrument.csv -> {SYMBOL: tick_size} for NSE cash stocks."""
    out = {}
    for r in csv.DictReader(io.StringIO(text)):
        if r.get("exchange") != "NSE" or r.get("segment") != "CASH":
            continue
        try:
            t = float(r.get("tick_size") or 0)
        except ValueError:
            continue
        if t > 0:
            out[(r.get("trading_symbol") or "").upper()] = t
    return out


def to_tick(price, tick=None, up=False):
    """Round a price to a valid tick: down by default, up when up=True. Uses the larger of the
    instrument's own tick and the NSE price-band tick (every band tick is a multiple of the ones
    below it, so the larger one is always valid)."""
    t = max(tick or 0, band_tick(price))
    n = price / t
    n = math.ceil(n - 1e-9) if up else math.floor(n + 1e-9)
    return round(n * t, 2)


def load_instruments(path=None):
    if path:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    req = urllib.request.Request(INSTRUMENTS_URL, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as e:
        raise GrowwError("Could not download Groww's instrument list: %s" % getattr(e, "reason", e))


def read_symbols(a):
    """-> (symbols, {symbol: F&O lot size})"""
    if a.symbols:
        return [s.strip().upper() for s in a.symbols.split(",") if s.strip()], {}
    if a.watchlist:
        with open(a.watchlist, encoding="utf-8") as fh:
            return [ln.strip().upper() for ln in fh if ln.strip() and not ln.startswith("#")], {}
    if a.universe == "fno":
        lots = fno_stocks(load_instruments(a.instruments))
        if not lots:
            raise GrowwError("the instrument list has no NSE stock futures")
        return sorted(lots), lots
    return list(NIFTY50), {}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Groww (NSE) trade setups. Reads candles, never orders.")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("auth", help="check the keys in your environment")
    s = sub.add_parser("setups", help="daily setups and opening-range breakouts")
    s.add_argument("--symbols")
    s.add_argument("--watchlist")
    s.add_argument("--universe", choices=["nifty50", "fno"], default="nifty50",
                   help="fno = every NSE stock that has futures (from Groww's instrument list)")
    s.add_argument("--instruments", help="a saved instrument.csv instead of downloading it")
    s.add_argument("--or-minutes", type=int, default=15)
    s.add_argument("--stop", choices=["or-mid", "or-low"], default="or-mid")
    s.add_argument("--target-r", type=float, default=1.0)
    s.add_argument("--capital", type=float, default=100000.0, help="rupees available for one trade")
    s.add_argument("--max-loss", type=float, default=1000.0, help="rupees you accept losing at the stop")
    s.add_argument("--flat-by", type=parse_hhmm, default=datetime.time(15, 10))
    s.add_argument("--no-entries-after", type=parse_hhmm, default=datetime.time(13, 30))
    s.add_argument("--now")
    s.add_argument("--offline")
    s.add_argument("--pause", type=float, default=0.2)
    s.add_argument("--json", action="store_true")
    s.add_argument("--write", action="store_true", help="save trader/groww-setups.json")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "auth":
            tok, how = access_token()
            print("Access token OK (%s)." % how)
            live = Live(tok)
            try:
                live.ltp("RELIANCE")
                print("Live prices: OK")
            except GrowwError as e:
                print("Live prices: FAILED (%s)" % e)
            try:
                live.candles("RELIANCE", now_ist() - datetime.timedelta(days=10), now_ist(), "1day")
            except GrowwError as e:
                raise GrowwError("Token works but candle data failed: %s" % e)
            print("Candles: OK%s. Groww keys work." % (" (older endpoint)" if live.legacy else ""))
            return 0
        if a.cmd != "setups":
            ap.print_help()
            return 1
        if a.or_minutes < BAR_MIN or a.or_minutes % BAR_MIN:
            raise GrowwError("--or-minutes wants a multiple of 5")
        src = Offline(a.offline) if a.offline else Live(access_token()[0], a.pause)
        symbols, lots = read_symbols(a)
        r = run_setups(src, symbols, now_ist(a.now), a, _scanner())
        r["universe"] = "symbols" if (a.symbols or a.watchlist) else a.universe
        r["scanned"] = len(symbols)
        for row in r["orb"] + r["waiting"] + r["daily"]:
            if row["symbol"] in lots:
                row["fno_lot"] = lots[row["symbol"]]
    except GrowwError as e:
        print("trader-groww: %s" % e, file=sys.stderr)
        return 1
    if a.write:
        os.makedirs("trader", exist_ok=True)
        with open(os.path.join("trader", "groww-setups.json"), "w", encoding="utf-8") as fh:
            json.dump(r, fh, indent=2)
    print(json.dumps(r, indent=2) if a.json else render(r))
    return 0 if (r["orb"] or r["daily"]) else 1


if __name__ == "__main__":
    sys.exit(main())
