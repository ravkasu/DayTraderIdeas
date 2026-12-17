---
name: trader-groww
description: >-
  Groww Setups. Finds day-trade setups on India's NSE from your Groww
  account's market data (Groww Trading API): the scanner's daily rules
  (20-day breakout, bull flag, 20-day average reclaim, oversold, oversold
  bounce) on daily candles, and opening-range breakouts on today's 5-minute
  candles from 9:15 AM IST. For every breakout it writes the plan: entry,
  stop at the range midpoint or low, target in R, and a share count sized
  to your rupee max loss and capital. NIFTY 50 by default. Keys stay in
  environment variables. groww.py only reads; autotrade.py is an opt-in
  auto-trader, paper unless the user turns live on.
  Use when the user says "Groww", "grow", "NSE", "Nifty", "Indian stocks",
  "trade setups on Groww", "connect my Groww", or wants setups in rupees.
argument-hint: "[--symbols RELIANCE,TCS] [--capital 100000] [--max-loss 1000]"
---

# trader-groww

The Groww bridge does for NSE stocks what trader-scanner, trader-entry,
trader-exit and trader-budget do for US stocks, in one pass, on data from
the user's own Groww account. It uses India time (IST, no daylight saving)
and the NSE cash session, 9:15 AM to 3:30 PM. `groww.py` never places an order.
Day trading loses most people money. A clean setup does not change that.
Not financial advice.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/groww.py" auth                                # are the keys good?
python3 "${CLAUDE_SKILL_DIR}/groww.py" setups                              # NIFTY 50, now
python3 "${CLAUDE_SKILL_DIR}/groww.py" setups --universe fno                 # every NSE stock with futures (~200)
python3 "${CLAUDE_SKILL_DIR}/groww.py" setups --symbols RELIANCE,TCS,INFY
python3 "${CLAUDE_SKILL_DIR}/groww.py" setups --capital 50000 --max-loss 500 --stop or-low --target-r 2
python3 "${CLAUDE_SKILL_DIR}/groww.py" setups --watchlist my-list.txt --write   # -> trader/groww-setups.json
python3 "${CLAUDE_SKILL_DIR}/groww.py" setups --now "2026-12-17 10:15"     # replay a time today (IST)
```

Other flags: `--or-minutes N` (15), `--flat-by 15:10` (before Groww's
intraday auto square-off), `--no-entries-after 13:30` (later triggers are
flagged), `--instruments FILE` (a saved Groww instrument.csv for `--universe fno`), `--json`, `--pause 0.1` (seconds between requests), `--offline DIR`
(saved Groww responses named `<SYMBOL>-5minute.json` and `<SYMBOL>-1day.json`).

## Setup: the user's Groww keys

1. The user needs a Groww account with the **Trading API subscription**
   (a paid add-on, bought on Groww's trading API page).
2. On Groww Cloud's **API Keys** page they make a key. Two kinds work:
   - **TOTP** (recommended, does not need daily approval): copy the API key
     and the TOTP secret.
   - **API key + secret**: needs approval in Groww every day before use.
3. They put the values in environment variables on their own computer,
   never in the chat and never in a file in this repo:

```bash
export GROWW_API_KEY="..."        # both flows
export GROWW_TOTP_SECRET="..."    # TOTP flow, or
export GROWW_API_SECRET="..."     # approval flow
# or, with a token they already have for today:
export GROWW_ACCESS_TOKEN="..."
```

4. `groww.py auth` checks them. If the user pastes a key into the chat
   anyway, tell them to revoke it in Groww Cloud and make a new one.

## What it reads and writes

| source | what |
| --- | --- |
| `POST api.groww.in/v1/token/api/access` | turns the key into today's access token (TOTP code made locally, RFC 6238) |
| `GET api.groww.in/v1/historical/candles` | `NSE-<SYMBOL>`, segment CASH: `1day` candles for about 6 months, `5minute` candles for today |
| `trader/groww-setups.json` | with `--write`: every breakout with its plan, the closest waiting charts, the daily setups |

Rate limits (Groww's): 20 non-trading requests a second, 500 a minute. Two
requests a symbol, so NIFTY 50 is about 100 requests.

## The rules

- **Opening range**: the first `--or-minutes` (15) from 9:15. A breakout is
  the first COMPLETED 5-minute bar after the range that closes above the
  range high. A bar still forming never counts. Long only.
- **Plan**: entry = that close; stop = range midpoint (`or-mid`) or range
  low (`or-low`); target = entry + R x risk; shares = floor(max loss / risk
  a share), capped by capital / entry. Flat by 3:10 PM.
- **Daily**: the scanner's close-only rules on completed daily candles
  (today's candle counts only after 3:30 PM).
- Holidays: none are hard-coded. On an NSE holiday Groww has no candles and
  the scan finds nothing.

## How Claude reports it

Lead with the breakouts: symbol, trigger time, entry, stop, target, shares,
rupees lost at the stop. Then the closest waiting charts and the daily
setups. Say plainly that a setup is a matched rule, not a recommendation,
and suggest /trader-timemachine-style caution: check the odds before
risking money.

## Orders: groww.py never orders; autotrade.py can

`groww.py` only reads. `autotrade.py` is the user's own opt-in auto-trader:

```bash
python3 "${CLAUDE_SKILL_DIR}/autotrade.py" init      # trader/groww-auto.json: PAPER mode and limits
python3 "${CLAUDE_SKILL_DIR}/autotrade.py" run       # trades today until 3:10 PM, then stops
python3 "${CLAUDE_SKILL_DIR}/autotrade.py" status    # today's trades and P&L
touch trader/STOP                                    # kill switch: no new trades, sells what it holds
```

Each 5-minute bar it scans (F&O stocks by default) for an opening-range
breakout that fired on the bar that just closed, buys at market (MIS),
then puts an OCO on it at Groww (target LIMIT, stop SL_M), and sells
anything still held at the flat-by time. Limits in `trader/groww-auto.json`:
`max_loss_per_trade` (500), `max_daily_loss` (1000), `target_r` (2.5), `max_trades_per_day`
(2), `capital` (100000), `no_entries_after` (13:30), `flat_by` (15:10).

It is **paper by default**: fills are simulated. Real orders go to Groww
only when the user sets `"live": true` in that file themselves: that is
their yes for automatic orders within the limits. Claude never flips that
switch. A stop is not a guarantee: gaps and slippage can make a
loss bigger than planned. The log is `trader/state/groww-auto.log`; every
real order also shows in the Groww app under Orders and Positions.

Not financial advice.
