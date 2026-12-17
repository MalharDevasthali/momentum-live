"""Momentum 20 public scan: rank the Nifty MidSmallcap 400 from NSE data, on GitHub only.

Runs in GitHub Actions (.github/workflows/scan.yml, started by hand) and writes scan/latest.json. The page's Run scan button
(scan/scan.js) reads that file and does the ranking in the visitor's browser. Nothing here talks to the
private bot or its server.

Data:
  universe        NSE index constituents CSV (niftyindices.com)
  history         NSE daily bhavcopies (nsearchives.nseindia.com): close, volume and ISIN per stock. A stock
                  that was renamed is followed back through its ISIN. A split or bonus shows as an overnight
                  drop of 15% or more; for each such drop the exact ratio comes from Yahoo's split record
                  (none there means a real fall, left alone). Closes before it are adjusted by that ratio
  current price   NSE's official close once today's bhavcopy is out; during market hours, Yahoo Finance's
                  NSE quote (NSE's own live API refuses GitHub's machines)

Rules (same as the live bot): return = price / last close of the month 12 months back - 1; pass if price
>= 10 and average daily traded value over the last 6 months >= 2 crore; rank by return.

    python scanner/scan.py            # writes scan/latest.json
Standard library only.
"""
import csv
import io
import json
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".cache" / "bhav"
OUT = ROOT / "scan" / "latest.json"
IST = timezone(timedelta(hours=5, minutes=30))

INDEX = "Nifty MidSmallcap 400"
UNIVERSE_URL = "https://www.niftyindices.com/IndexConstituent/ind_niftymidsmallcap400list.csv"
BHAV_URL = "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"
SPLITS_URL = ("https://query1.finance.yahoo.com/v8/finance/chart/{s}.NS?period1={a}&period2={b}"
              "&interval=1mo&events=split")
SPARK_URL = "https://query1.finance.yahoo.com/v8/finance/spark?symbols={s}&range=1d&interval=1d"
RULES = {"lookback_months": 12, "liquidity_months": 6, "min_price": 10.0, "min_avg_traded_value_cr": 2.0,
         "num_stocks": 20, "exit_rank": 30}
SERIES = ("EQ", "BE", "BZ")  # a stock can move from EQ to BE (trade-for-trade) and back
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Chrome/131.0 Safari/537.36", "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}


def fetch(url, tries=3):
    """Bytes at url, or None on 404. Retries other errors."""
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=30) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if attempt == tries - 1:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == tries - 1:
                raise
        time.sleep(2 * (attempt + 1))


def add_months(d, months):
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(d.day, monthrange(y, m)[1]))


def universe():
    text = fetch(UNIVERSE_URL).decode("utf-8-sig")
    rows = [r for r in csv.DictReader(io.StringIO(text)) if r.get("Symbol")]
    if len(rows) < 300:
        sys.exit(f"Universe list looks wrong: {len(rows)} rows.")
    return {r["Symbol"].strip(): {"name": r["Company Name"].strip(), "industry": r["Industry"].strip()} for r in rows}


def bhavcopy(day, today):
    """{symbol: (close, volume, isin)} for day, from cache or NSE. None if NSE has no file (holiday,
    weekend, or today's not out yet). Only days safely in the past are cached as holidays."""
    hit, none = CACHE / f"{day:%Y%m%d}.json", CACHE / f"{day:%Y%m%d}.none"
    if hit.exists():
        return json.loads(hit.read_text())
    if none.exists():
        return None
    data = fetch(BHAV_URL.format(d=day))
    if data is None:
        if day < today - timedelta(days=4):
            none.write_text("")
        return None
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        text = z.read(z.namelist()[0]).decode("utf-8", "ignore")
    out = {}
    for r in csv.DictReader(io.StringIO(text)):
        series = r["SctySrs"]
        if series not in SERIES:
            continue
        symbol = r["TckrSymb"]
        if symbol in out and SERIES.index(out[symbol][3]) <= SERIES.index(series):
            continue
        out[symbol] = (float(r["ClsPric"]), float(r["TtlTradgVol"] or 0), r["ISIN"], series)
    out = {s: v[:3] for s, v in out.items()}
    hit.write_text(json.dumps(out, separators=(",", ":")))
    return out


# Common split/bonus price ratios, used only if Yahoo can't be reached: 1:1 bonus or 1:2 split = 1/2,
# 1:5 split = 1/5, 1:10 split = 1/10, 2:1 bonus = 1/3...
COMMON = (1 / 2, 1 / 3, 1 / 4, 1 / 5, 1 / 6, 1 / 10)
_splits = {}


def yahoo_splits(symbol, first, last):
    """[(date, price factor)] of the stock's splits and bonuses per Yahoo, or None if Yahoo didn't answer."""
    if symbol not in _splits:
        a = int(datetime.combine(first, datetime.min.time(), IST).timestamp())
        b = int(datetime.combine(last + timedelta(1), datetime.min.time(), IST).timestamp())
        try:
            result = json.loads(fetch(SPLITS_URL.format(s=urllib.parse.quote(symbol, safe=""), a=a, b=b)))
            events = (result["chart"]["result"][0].get("events") or {}).get("splits") or {}
            _splits[symbol] = [(datetime.fromtimestamp(e["date"], IST).date(), e["denominator"] / e["numerator"])
                               for e in events.values() if e.get("numerator") and e.get("denominator")]
        except Exception as e:
            print(f"Yahoo split record for {symbol} failed: {e!r}")
            _splits[symbol] = None
    return _splits[symbol]


def corporate_factor(symbol, ratio, ex_date, first, last):
    """The split/bonus price factor behind an overnight close ratio on ex_date, or None for an ordinary move."""
    if ratio >= 0.85 or ratio <= 0:  # a 1:3 bonus is only a 25% drop; Yahoo tells a real fall apart
        return None
    splits = yahoo_splits(symbol, first, last)
    if splits is None:  # Yahoo down: fall back to the nearest common ratio, if the drop is close to one
        best = min(COMMON, key=lambda c: abs(ratio / c - 1))
        return best if ratio < 0.7 and 0.85 < ratio / best < 1.2 else None
    near = [f for d, f in splits if abs((d - ex_date).days) <= 4]
    return near[0] if near else None


def yahoo_prices(symbols):
    """{symbol: (price, unix time)} from Yahoo's NSE quotes, 20 symbols a call."""
    prices = {}
    for i in range(0, len(symbols), 20):
        chunk = symbols[i:i + 20]
        query = ",".join(urllib.parse.quote(f"{s}.NS", safe="") for s in chunk)
        try:
            payload = json.loads(fetch(SPARK_URL.format(s=query)) or b"{}")
        except Exception as e:
            print(f"Yahoo quote failed for {chunk[0]}..: {e!r}")
            continue
        for s in chunk:
            q = payload.get(f"{s}.NS") or {}
            closes, stamps = q.get("close") or [], q.get("timestamp") or []
            if closes and closes[-1] is not None and stamps:
                prices[s] = (float(closes[-1]), int(stamps[-1]))
        time.sleep(0.3)
    return prices


def main():
    now = datetime.now(IST)
    today = now.date()
    CACHE.mkdir(parents=True, exist_ok=True)
    names = universe()
    symbols = sorted(names)

    # Every day from the start of the base month (12 months back) to today. Weekends too: NSE sometimes
    # trades on one (the Union Budget session on Sunday 1 Feb 2026).
    first = add_months(today, -RULES["lookback_months"] - 1).replace(day=1)
    days = [first + timedelta(n) for n in range((today - first).days + 1)]
    for old in CACHE.iterdir():  # drop days that have left the window
        if old.stem < f"{first:%Y%m%d}":
            old.unlink()
    with ThreadPoolExecutor(4) as pool:
        books = dict(zip(days, pool.map(lambda d: bhavcopy(d, today), days)))
    trading = [d for d in days if books[d]]
    print(f"{len(trading)} NSE bhavcopies from {trading[0]} to {trading[-1]}.")
    last = trading[-1]

    # Current price: NSE's official close if today's bhavcopy is out, else Yahoo's live NSE quote on a weekday,
    # else the last NSE close.
    source, price_time, prices = "NSE official close", datetime.combine(last, datetime.min.time(), IST).replace(hour=15, minute=30), {}
    asof = last
    if last != today and today.weekday() < 5:
        live = yahoo_prices(symbols)
        fresh = {s: p for s, (p, t) in live.items() if datetime.fromtimestamp(t, IST).date() == today}
        if len(fresh) > len(symbols) * 0.8:
            prices, asof, source = fresh, today, "Yahoo Finance NSE quote (live, may lag a few minutes)"
            price_time = datetime.fromtimestamp(max(t for _, t in live.values()), IST)
    if not prices:
        prices = {s: books[last][s][0] for s in symbols if s in books[last]}
        asof = last
    by_isin = {d: {v[2]: k for k, v in books[d].items()} for d in trading}

    base_end = add_months(asof, -RULES["lookback_months"])
    base_end = base_end.replace(day=monthrange(base_end.year, base_end.month)[1])
    base_days = [d for d in trading if d.year == base_end.year and d.month == base_end.month]
    liq_start = add_months(asof, -RULES["liquidity_months"])

    rows = []
    for s in symbols:
        row = {"symbol": s, "name": names[s]["name"], "industry": names[s]["industry"], "price": prices.get(s),
               "prev_close": None, "base_close": None, "adtv_cr": None, "adjustments": [], "note": ""}
        # Walk back from today. Follow the stock by symbol, or by ISIN if it was renamed; multiply in each
        # split/bonus factor so older closes are on today's share count.
        factor, base, later_close, later_day, traded, sym, isin = 1.0, None, None, None, [], s, None
        for d in reversed(trading):
            bar = books[d].get(sym)
            if bar is None and isin and isin in by_isin[d]:
                sym = by_isin[d][isin]
                bar = books[d][sym]
                row["adjustments"].append(f"was {sym} before {d:%d %b %Y}")
            if bar is None:
                continue
            close, volume, isin = bar
            if later_close is not None and close > 0:
                f = corporate_factor(s, later_close / close, later_day, trading[0], trading[-1])
                if f:
                    factor *= f
                    row["adjustments"].append(f"split/bonus on {later_day:%d %b %Y}: older prices x{f:.3g}")
            later_close, later_day = close, d
            if row["prev_close"] is None and d < asof:  # the day before the price's day, for "today's move"
                row["prev_close"] = round(close * factor, 2)
            if liq_start < d < asof:
                traded.append(close * volume)
            if base is None and d in base_days:
                base = close * factor
        if traded:
            row["adtv_cr"] = round(sum(traded) / len(traded) / 1e7, 3)
        if base is None:
            row["note"] = f"no NSE close in {base_end:%b %Y} (new listing?)"
        else:
            row["base_close"] = round(base, 2)
        if row["price"] is None:
            row["note"] = row["note"] or "no price today"
        rows.append(row)

    result = {"index": INDEX, "generated_at": now.isoformat(timespec="seconds"), "asof": str(asof),
              "price_source": source, "price_time": price_time.isoformat(timespec="minutes"),
              "base_month": f"{base_end:%b %Y}", "base_date": str(base_days[-1]) if base_days else None,
              "rules": RULES, "count": len(rows), "rows": rows}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
    ok = sum(1 for r in rows if r["price"] and r["base_close"])
    print(f"Wrote {OUT.relative_to(ROOT)}: {len(rows)} stocks, {ok} with price and base close; prices: {source}.")


if __name__ == "__main__":
    main()
