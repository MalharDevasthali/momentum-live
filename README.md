# Demo Momentum 20

A public, read-only demo of **Momentum 20**, a rules-based stock portfolio: once a month it ranks the
Nifty MidSmallcap 400 by 12-month return, holds the strongest 20 stocks and sells any that drop below rank 30.

**Live page:** https://malhardevasthali.github.io/momentum-live/

> **Demo account.** The money shown is not real. Not investment advice: backtests and replays don't predict
> future returns, and small-cap momentum can fall hard.

## What's on the page

| Tab | What it shows |
|---|---|
| Portfolio | The demo holdings, NAV and returns, at live prices in market hours and NSE's close after. |
| Scan | This month's ranking. **Run scan** ranks the stocks in your browser from `scan/latest.json`. |
| Analytics | **Since live**: the demo's record. **When to top up**: dips of the index and the NAV. **Backtesting**: the NAV since 2017, withdrawals at every 20% gain, the 9 models year by year, and the worst falls. |

## Five-year replay

Not shown on the page any more (the Backtesting view covers withdrawals since 2017); the script and its result stay here.

What the demo account's money would have done if it had gone in five years ago: ₹70 lakh on 30 Nov 2021,
run on the same rules every month to today, day by day on NSE's closing prices, after charges.

It also tests a withdrawal rule. The NAV starts at 100 and the marks are 120, 144, 172.8 and so on, each 20%
above the last. The first close at or above the next mark takes out 5% of the capital at the last mark
(₹5,000 when ₹1 lakh has grown to ₹1.2 lakh), so 5 of every 20 points of gain come out and 15 stay in.
A rebound from a low that doesn't reach the next mark doesn't count, and withdrawals don't move the NAV.

| | |
|---|---|
| NAV | 100 → 308.2, 25.0% a year |
| Deepest fall | −35% (Oct 2024 to Mar 2025) |
| Withdrawals | 6, ₹30.7 lakh in all |
| Account today | ₹1.67 crore (₹2.16 crore if nothing had come out) |

How it's built (`sim/replay.py`, standard library only):

- **Prices:** NSE daily bhavcopies (old format before 8 Jul 2024, the new one after). A renamed stock is followed
  through its ISIN. Splits, bonuses and demergers come from NSE's own corporate-action records (exact
  split/bonus ratios; a demerger at the ex-date's pre-open price over the previous close), and older prices are
  put on today's terms. Dividends aren't adjusted; any other fall is a real fall.
- **Universe:** the index list as it was each month (`sim/membership.csv`, rebuilt from NSE's index change
  notices), so stocks that later left the index or stopped trading are included.
- **Rules:** price ≥ ₹10 and average daily traded value over 6 months ≥ ₹2 crore; buy the top 20 at
  (account value ÷ 20) each in whole shares; sell below rank 30, on failing a filter, or on leaving the index
  (a stock that moved up into the Nifty 100 is kept, never bought fresh).
- **Costs:** Zerodha delivery charges (STT, exchange, SEBI, GST, stamp duty, ₹15.34 DP per stock sold).

To rebuild it (the first run downloads about 1,500 NSE files into `.cache/`, which Git ignores):

```
python sim/replay.py      # writes data/replay.json
```

## The scan

`scanner/scan.py` ranks the index from NSE data and writes `scan/latest.json`. It runs only when started by
hand on GitHub: **Actions → Scan → Run workflow**.

## Daily update

`scanner/daily.py` (GitHub Actions, `.github/workflows/daily.yml`) keeps the demo book priced like the live page:
during market hours every 5 minutes from Yahoo Finance's NSE quotes, and each evening from NSE's official close,
which saves the day's NAV point and index close and is checked against Yahoo's last prices. It updates prices,
P&L, today's move, CAGR and XIRR. The holdings come from a private feed repo that the bot's server writes to
twice a day (15:45 and 19:15 IST), scaled to the demo account; the site itself never talks to Kite or the server.

## Files

```
index.html            the page
data/*.json           the demo book (repriced daily) and data/replay.json
scan/                 the scan result and the in-browser ranking
scanner/scan.py       the scan (GitHub Actions)
scanner/daily.py      live prices (Yahoo) and the day's NSE close (GitHub Actions)
sim/replay.py         the five-year replay
sim/membership.csv    the index list month by month, 2016 onwards
```
