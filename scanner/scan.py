"""Momentum 20 public scan: rank the Nifty MidSmallcap 400 from NSE data, on GitHub only.

Runs in GitHub Actions (.github/workflows/scan.yml, started by hand) and writes scan/latest.json. The page's Run scan button
(scan/scan.js) reads that file and does the ranking in the visitor's browser. Nothing here talks to the
private bot or its server.

Data:
  universe        NSE index constituents CSV (niftyindices.com)
  history         NSE daily bhavcopies (nsearchives.nseindia.com): close, volume and ISIN per stock. A stock
                  that was renamed is followed back through its ISIN
  corporate       NSE's own corporate-action records (the daily PR bundle's bc file): splits and bonuses at
  actions         their exact ratio, a demerger at the ex-date's NSE pre-open price over the previous close
                  (pd file). Closes before the ex-date are put on today's terms. Dividends aren't adjusted
  current price   NSE's official close once today's bhavcopy is out; during market hours, Yahoo Finance's
                  NSE quote (NSE's own live API refuses GitHub's machines)

Rules (same as the live bot): return = price / last close of the month 12 months back - 1; pass if price
>= 10 and average daily traded value over the last 6 months >= 2 crore; rank by return.

    python scanner/scan.py            # writes scan/latest.json
Standard library only.
"""
import bisect
import csv
import io
import itertools
import json
import math
import re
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
PR_URL = "https://nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR{d:%d%m%y}.zip"  # bc + pd files
GAP_KEPT = 0.95  # pre-open gaps below this are kept from the pd file, for demerger ratios
RESET_GAP = 0.78  # a pre-open gap below this is an ex-date's new base price, never a normal day's fall
RELEVANT = re.compile(r"BON|SPL|FV|CONSOL|DEMERG|ARRANG|RIGHT")  # bc records kept (raw) from each PR bundle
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


def _nse_date(text):
    text = (text or "").strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%b-%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def pr_bundle(day, today=None):
    """{"actions": [[ex date, symbol, purpose]], "gaps": {symbol: [prev close, open]}} from NSE's PR bundle for
    day, or None when there is none. actions are the equity corporate actions the bundle lists (it lists them
    ahead of their ex-date too); gaps are the stocks that opened at least 5% below the previous close, from
    the pd file (a demerger's ratio is its ex-date open over the previous close). Saved under data/bhav."""
    hit, none = CACHE / f"{day:%Y%m%d}.corp.json", CACHE / f"{day:%Y%m%d}.corp.none"
    if hit.exists():
        return json.loads(hit.read_text())
    if none.exists() or day > today:
        return None
    data = fetch(PR_URL.format(d=day))
    if data is None:
        if day < today - timedelta(days=4):
            none.write_text("")
        return None
    out = {"actions": [], "gaps": {}}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = {Path(n).name.lower()[:2]: n for n in archive.namelist() if n.lower().endswith(".csv")}
        def rows(prefix):
            if prefix not in files:
                return []
            text = archive.read(files[prefix]).decode("utf-8", "ignore")
            return [{k.strip(): (v or "").strip() for k, v in r.items() if k}
                    for r in csv.DictReader(io.StringIO(text))]
        for r in rows("bc"):
            ex = _nse_date(r.get("EX_DT"))
            if r.get("SERIES") in SERIES and ex and RELEVANT.search(r.get("PURPOSE", "").upper().replace(" ", "")):
                out["actions"].append([ex.isoformat(), r["SYMBOL"], r["PURPOSE"]])
        for r in rows("pd"):
            if r.get("SERIES") not in SERIES:
                continue
            try:
                prev, opened = float(r["PREV_CL_PR"]), float(r["OPEN_PRICE"])
            except (KeyError, ValueError):
                continue
            if prev > 0 and 0 < opened < prev * GAP_KEPT:
                out["gaps"][r["SYMBOL"]] = [prev, opened]
    temporary = hit.with_name(hit.name + ".tmp")
    temporary.write_text(json.dumps(out, separators=(",", ":")))
    temporary.replace(hit)
    return out


SPLIT_TO = (5, 2, 1, 0.5, 0.25, 0.2, 0.1)  # usual new face values, when NSE's record is cut off before the new one
COMMON_BONUS = (1 / 2, 2 / 3, 3 / 4, 4 / 5, 1 / 3, 1 / 4, 1 / 5)  # 1:1, 1:2, 1:3, 1:4, 2:1, 3:1, 4:1


def action_parts(purpose, prev_close=None, open_price=None):
    """{what: factor} for an NSE corporate-action purpose; empty if it doesn't change the share count or split
    the company. A factor is a number, a list of candidates (the record is cut off: NSE keeps 25 characters, so
    'FV SPLT FRM RS 10/- TO RS' has lost its new face value; the price move picks one), or None (priced by the
    market: the ex-date open over the previous close when that gap was saved, else the ex-date close ratio).
      BONUS a:b                 a new shares for every b held -> b/(a+b)
      face-value split/consol   from Rs x to Rs y -> y/x
      DEMERGER, SCHEME OF ARRANGEMENT, RIGHTS   -> the ex-date open over the previous close"""
    p = purpose.upper().replace(" ", "")
    if any(word in p for word in ("NCRPS", "PREF", "DEBENTURE", "NCD", "AMALGAM", "WARRANT")):
        return {}
    parts = {}
    bonuses = re.findall(r"BON(?:US)?-?(\d+):(\d+)", p)
    for a, b in bonuses:
        if int(a) > 0 and int(b) > 0:
            parts[f"bonus {int(a)}:{int(b)}"] = int(b) / (int(a) + int(b))
    if "BON" in p and not bonuses:
        parts["bonus"] = list(COMMON_BONUS)
    p = p.replace("SPLDIV", "").replace("SPECIALDIV", "")  # a special dividend isn't a split
    at = max(p.find("SPLT"), p.find("SPLIT"), p.find("SUBDIV"), p.find("SUB-DIV"), p.find("CONSOL"), p.find("FV"))
    if at >= 0:
        pairs = re.findall(r"R[SE]\.?(\d+(?:\.\d+)?)\D*?TOR[SE]\.?(\d+(?:\.\d+)?)", p[at:])
        for x, y in pairs:
            if float(x) > 0 and float(y) > 0 and float(x) != float(y):
                parts[f"face value Rs {float(x):g} to Rs {float(y):g}"] = float(y) / float(x)
        old = re.search(r"R[SE]\.?(\d+(?:\.\d+)?)", p[at:])
        if not pairs and old and float(old.group(1)) > 0 and "CONSOL" not in p:
            x = float(old.group(1))
            parts[f"face value split from Rs {x:g}"] = [y / x for y in SPLIT_TO if y < x]
    if "DEMERG" in p or "ARRANG" in p:
        parts["demerger" if "DEMERG" in p else "scheme of arrangement"] = (
            ("open", open_price / prev_close) if prev_close and open_price else None)
    rights = re.search(r"RIGHTS?-?(\d+):(\d+)", p)
    if rights or "RIGHT" in p:
        parts[f"rights {rights.group(1)}:{rights.group(2)}" if rights else "rights"] = (
            ("open", open_price / prev_close) if prev_close and open_price else None)
    return parts


def corporate_actions(first, last, today, log=print):
    """{(ex date, symbol): {what: factor}} for every split, bonus and demerger NSE recorded with an ex-date from
    first to last. The same action listed in several bundles or wordings counts once; different actions on
    one day are all kept (Bajaj Finance, 16 Jun 2025: a split and a bonus). A demerger's factor is
    ("open", ex-date open / previous close), or None when that gap wasn't saved (under 5%).

    NSE's file misses a few actions (Shriram Finance's 2025 split, 360 ONE's 2023 bonus and split). On a
    normal day the pre-open price can't go below the price band (a crash opens at most 10-20% down: YES Bank,
    6 Mar 2020, opened x0.90); only an ex-date's new base price can. So a pre-open gap of more than 22% with no
    NSE record within 10 days is taken as an unrecorded corporate action, valued at that open."""
    days = [first + timedelta(n) for n in range((last - first).days + 1)]
    new = [d for d in days if d <= today and d.weekday() < 5 and not (CACHE / f"{d:%Y%m%d}.corp.json").exists()
           and not (CACHE / f"{d:%Y%m%d}.corp.none").exists()]
    if len(new) > 5:
        log(f"Downloading {len(new)} days of NSE corporate-action records ({new[0]} to {new[-1]}).")
    with ThreadPoolExecutor(4) as pool:
        bundles = dict(zip(days, pool.map(lambda d: pr_bundle(d, today) if d.weekday() < 5 else None, days)))
    gaps = {d: b["gaps"] for d, b in bundles.items() if b}
    out = {}
    for bundle in bundles.values():
        for ex, symbol, purpose in (bundle or {}).get("actions", []):
            ex = date.fromisoformat(ex)
            if first <= ex <= last:
                prev, opened = (gaps.get(ex) or {}).get(symbol, (None, None))
                for what, factor in action_parts(purpose, prev, opened).items():
                    parts = out.setdefault((ex, symbol), {})
                    if parts.get(what) is None:
                        parts[what] = factor
    recorded = {}
    for ex, symbol in out:
        recorded.setdefault(symbol, []).append(ex)
    for day, day_gaps in gaps.items():
        for symbol, (prev, opened) in day_gaps.items():
            if first <= day <= last and opened < prev * RESET_GAP and not any(
                    abs((day - ex).days) <= 10 for ex in recorded.get(symbol, ())):
                out[(day, symbol)] = {"price reset by NSE, no record": ("open", opened / prev)}
    return out


def actions_by_symbol(actions):
    """{symbol: [(ex date, {what: factor})]} by date. A record repeated within 20 days with the same actions
    (NSE moved the ex-date and listed both) is kept once: match_actions finds the move from either date."""
    out = {}
    for (ex, symbol), parts in sorted(actions.items()):
        dated = out.setdefault(symbol, [])
        if not any(set(p) == set(parts) and (ex - e).days <= 20 for e, p in dated):
            dated.append((ex, parts))
    return out


MATCH_BEFORE, MATCH_AFTER = 7, 10  # calendar days around NSE's ex-date in which the price move is looked for
MATCH_FIT = math.log(1.3)  # the day's move must be within 30% of the action's factor


def match_actions(dates, closes, syms, by_symbol):
    """({k: (factor, what)}, [skipped]) for one stock's history (dates, closes, the symbol each day): each NSE
    action placed at the trading day k it took effect (closes before k get the factor).

    A demerger, scheme of arrangement or rights issue is valued by the market: NSE's pre-open price on the
    ex-date over the previous close (applied on that day as it is; what the stock does later that day is a
    real move). Without a saved pre-open gap (under 5%) it uses the ex-date close ratio if that fell 10% or
    more, else it changed too little to matter. The same goes for a pre-open gap NSE has no record for
    (Shriram Finance's 2025 split): see corporate_actions.

    A split or bonus uses its exact ratio, placed where the price moved to match. NSE's listed ex-date is
    sometimes a few days off (HAL's 2023 split traded ex the day before its record, Inox Wind's 2024 bonus a
    week after), so the move is looked for from a week before to ten days after it; when several actions are
    listed for one day the combination that matches is used. A move only matches if it's closer to the factor
    than to no change, and one whose move isn't found is skipped, so a wrong record can't distort the history."""
    found, skipped = {}, []
    for sym in dict.fromkeys(syms):
        for ex, parts in by_symbol.get(sym, ()):
            lo = bisect.bisect_left(dates, ex - timedelta(days=MATCH_BEFORE))
            hi = bisect.bisect_right(dates, ex + timedelta(days=MATCH_AFTER))
            ks = [k for k in range(max(lo, 1), hi) if syms[k] == sym and closes[k - 1] > 0]
            if not ks:
                continue
            gapped = [(w, f[1]) for w, f in parts.items() if isinstance(f, tuple)]
            priced = [w for w, f in parts.items() if f is None]
            fixed = [(w, f if isinstance(f, list) else [f]) for w, f in parts.items()
                     if f is not None and not isinstance(f, tuple)][:5]
            on_day = [k for k in ks if dates[k] == ex]
            if gapped and on_day:
                k = on_day[0]
                unrecorded = any("no record" in w for w, _ in gapped)
                if not unrecorded or (dates[k] - dates[k - 1]).days <= 5:  # not a reopening after a suspension
                    _add(found, k, math.prod(f for _, f in gapped), " + ".join(w for w, _ in gapped) + " (NSE pre-open)")
            best = None
            for size in range(len(fixed), 0, -1):
                for combo in itertools.combinations(fixed, size):
                    for choice in itertools.product(*(c for _, c in combo)):
                        factor = math.prod(choice)
                        for k in ks:
                            if k in found:
                                continue
                            ratio = closes[k] / closes[k - 1]
                            miss = abs(math.log(ratio / factor))
                            if miss < MATCH_FIT and miss < abs(math.log(ratio)):
                                score = miss + 0.01 * (len(fixed) - size) + 0.002 * abs((dates[k] - ex).days)
                                if best is None or score < best[0]:
                                    best = (score, k, factor, " + ".join(w for w, _ in combo))
            if best:
                _add(found, best[1], best[2], best[3])
            elif fixed:  # a split or bonus whose move wasn't found
                skipped.append(f"{' + '.join(w for w, _ in fixed)} listed for {ex:%d %b %Y}")
            after = [k for k in ks if dates[k] >= ex and k not in found]
            if priced and not gapped and after and closes[after[0]] / closes[after[0] - 1] < 0.9:
                k = after[0]
                _add(found, k, closes[k] / closes[k - 1], f"{' + '.join(priced)} (ex-date close)")
    return found, skipped


def _add(found, k, factor, what):
    if k in found:
        factor, what = found[k][0] * factor, f"{found[k][1]} + {what}"
    found[k] = (factor, what)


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
        if old.name[:8] < f"{first:%Y%m%d}" or ".ca." in old.name:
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
    actions = corporate_actions(trading[0], trading[-1], today, print)
    by_symbol = actions_by_symbol(actions)

    base_end = add_months(asof, -RULES["lookback_months"])
    base_end = base_end.replace(day=monthrange(base_end.year, base_end.month)[1])
    base_days = [d for d in trading if d.year == base_end.year and d.month == base_end.month]
    liq_start = add_months(asof, -RULES["liquidity_months"])

    rows = []
    for s in symbols:
        row = {"symbol": s, "name": names[s]["name"], "industry": names[s]["industry"], "price": prices.get(s),
               "prev_close": None, "base_close": None, "adtv_cr": None, "adjustments": [], "note": ""}
        # Walk back from today. Follow the stock by symbol, or by ISIN if it was renamed. NSE's corporate actions
        # (match_actions) put older closes on today's terms.
        series, sym, isin = [], s, None  # (day, close, volume, symbol that day), newest first
        for d in reversed(trading):
            bar = books[d].get(sym)
            if bar is None and isin and isin in by_isin[d]:
                sym = by_isin[d][isin]
                bar = books[d][sym]
                row["adjustments"].append(f"was {sym} before {d:%d %b %Y}")
            if bar is not None:
                close, volume, isin = bar
                series.append((d, close, volume, sym))
        series.reverse()
        found, _ = match_actions([x[0] for x in series], [x[1] for x in series], [x[3] for x in series], by_symbol)
        factor, base, traded = 1.0, None, []
        for k in range(len(series) - 1, -1, -1):
            d, close, volume, _ = series[k]
            if row["prev_close"] is None and d < asof:  # the day before the price's day, for "today's move"
                row["prev_close"] = round(close * factor, 2)
            if liq_start < d < asof:
                traded.append(close * volume)
            if base is None and d in base_days:
                base = close * factor
            if k in found:
                f, what = found[k]
                factor *= f
                row["adjustments"].append(f"{what} on {d:%d %b %Y}: older prices x{f:.3g}")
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
