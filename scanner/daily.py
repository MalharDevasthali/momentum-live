"""Momentum 20 demo: keep the demo book priced like the live page, on GitHub only.

Runs in GitHub Actions (.github/workflows/daily.yml).

  holdings       the live book, from the private momentum-holdings repo (the bot's server writes it there at 15:45
                 and 19:15 IST; the workflow clones it into .cache/feed with a read-only deploy key). A newer file
                 replaces the demo book: every rupee amount and share count times PUBLIC_SCALE (a GitHub secret),
                 prices, returns, NAV and ranks as they are. Without the feed the demo keeps its holdings.

  market hours   Yahoo Finance's NSE quotes (every 5 minutes): prices, values, P&L, today's move against the
                 last NSE close, CAGR, XIRR, and today's live NAV point (the page adds it from state.json's AUM)
  evening        NSE's official close (bhavcopy, from 18:00 IST): the day's NAV point and index close are saved
                 from it, and each stock's NSE close is checked against Yahoo's last price for the day

No Kite and no server: only GitHub, Yahoo and NSE's public files.

    python scanner/daily.py           # does nothing outside market hours when there's no new NSE close
Standard library only.
"""
import csv
import io
import json
import os
import sys
import zipfile
from datetime import date, datetime, timedelta

from scan import BHAV_URL, IST, ROOT, SERIES, fetch, yahoo_prices

DATA = ROOT / "data"
FEED = ROOT / ".cache" / "feed" / "holdings"  # clone of the private momentum-holdings repo (by the workflow)
# Rupee amounts and share counts, by field name (as the bot's tools/publish_public.py scaled them). Prices, %s,
# NAV and ranks aren't here, so they stay as they are.
MONEY = {"amount", "aum", "aum_post", "aum_pre", "booked", "booked_cost", "buy_total", "cash", "charges",
         "entry_charges", "exit_charges", "flow", "funds_added", "holdings", "invested", "kite_cash_to_use",
         "kite_free", "leftover", "left", "market_value", "new_money", "proceeds", "sell_total", "shortfall",
         "today", "today_flow", "today_withdrawn", "total", "units", "unrealized", "value", "withdrawal", "withdrawn"}
SHARES = {"qty", "filled"}
INDEX_URL = "https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv"
INDEX_YAHOO = {"Nifty MidSmallcap 400": "NIFTYMIDSML400"}  # Yahoo's NSE symbol, without .NS
BHAV_OUT_AFTER = "18:00"  # IST: before this, today's NSE file isn't tried
MARKET = ("09:15", "15:45")  # IST: Yahoo pricing window (a few minutes past the close for the last trades)
CHECK_TOLERANCE = 0.005  # NSE close vs Yahoo's last price: a bigger gap is reported


def load(name):
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def save(name, value):
    (DATA / name).write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def closes_on(day):
    """{symbol: NSE close} from NSE's bhavcopy for day, or None if there is none."""
    data = fetch(BHAV_URL.format(d=day))
    if data is None:
        return None
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        text = z.read(z.namelist()[0]).decode("utf-8", "ignore")
    out, rank = {}, {}
    for r in csv.DictReader(io.StringIO(text)):
        series = r["SctySrs"]
        if series not in SERIES:
            continue
        symbol = r["TckrSymb"]
        if symbol in rank and rank[symbol] <= SERIES.index(series):
            continue
        rank[symbol] = SERIES.index(series)
        out[symbol] = float(r["ClsPric"])
    return out or None


def index_close(name, day):
    data = fetch(INDEX_URL.format(d=day))
    for row in csv.DictReader(io.StringIO((data or b"").decode("utf-8", "ignore"))):
        if (row.get("Index Name") or "").strip().lower() == name.lower():
            try:
                return float(row["Closing Index Value"])
            except (KeyError, ValueError):
                return None
    return None


def scaled(o, k):
    """o with every MONEY field times k and every SHARES field times k (whole shares), at any depth."""
    if isinstance(o, list):
        return [scaled(v, k) for v in o]
    if not isinstance(o, dict):
        return o
    out = {}
    for key, v in o.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            v = scaled(v, k)
        elif key in MONEY:
            v = round(v * k, 2)
        elif key in SHARES:
            v = max(1, round(v * k)) if v else v
        out[key] = v
    return out


def apply_feed(state, now):
    """The newest live-book file from the feed, as the demo book, if it's newer than the one shown.
    Returns (state, nav, analytics) or None."""
    files = sorted(FEED.glob("*.json")) if FEED.is_dir() else []
    if not files:
        print("No holdings feed (no .cache/feed); the demo keeps its holdings.")
        return None
    book = json.loads(files[-1].read_text(encoding="utf-8"))
    if book["exported_at"] <= state.get("feed_at", ""):
        return None
    try:
        k = float(os.environ["PUBLIC_SCALE"])
    except (KeyError, ValueError):
        sys.exit("Set the PUBLIC_SCALE secret (the demo account's size against the real book).")
    live = book["state"]
    new = {**scaled({x: v for x, v in live.items() if x != "config"}, k), "config": live["config"],
           "fields": state.get("fields"), "scan": state.get("scan", []), "scan_asof": state.get("scan_asof")}
    nav = scaled(book["nav"], k)
    # The base for the next prices: the last NSE close before the book's day, and the book's own prices.
    last = nav["points"][-1]["date"] if nav["points"] else None
    closes = closes_on(date.fromisoformat(last)) if last else None
    held = [r["symbol"] for r in new["portfolio"]["rows"]]
    new["nse_closes"] = {"date": last, "closes": {s: (closes or {}).get(s) for s in held if (closes or {}).get(s)}}
    new["prices_day"] = book["exported_at"][:10]
    new["prices_source"] = "feed"
    new["feed_at"] = book["exported_at"]
    new["published_at"] = now.isoformat()
    print(f"Holdings feed {files[-1].name} ({book['exported_at'][:16]}): {len(held)} stocks, demo AUM "
          f"{new['portfolio']['aum']:,.0f}")
    return new, nav, book["analytics"]


def xirr(flows):
    """Yearly rate r with sum(amount / (1+r)^(days/365)) = 0; money in negative. None if unsolvable."""
    if not any(a < 0 for _, a in flows) or not any(a > 0 for _, a in flows):
        return None
    start = min(d for d, _ in flows)

    def npv(rate):
        return sum(a / (1 + rate) ** ((d - start).days / 365) for d, a in flows)

    low, high = -0.9999, 1000.0
    if npv(low) * npv(high) > 0:
        return None
    for _ in range(200):
        mid = (low + high) / 2
        if npv(low) * npv(mid) <= 0:
            high = mid
        else:
            low = mid
    return (low + high) / 2


def reprice(state, prices, prev, day, now):
    """Move state.json to prices on day: the live page's portfolio, P&L, today's move and ledger cards.
    prev: {symbol: last NSE close before day}, the base for today's move (like Kite's day P&L).
    Returns (today's move, holdings value)."""
    portfolio = state["portfolio"]
    old_aum = portfolio["aum"]
    old_day = date.fromisoformat(state["prices_day"])
    value = 0.0
    for r in portfolio["rows"]:
        r["ltp"] = prices[r["symbol"]]
        r["value"] = round(r["qty"] * r["ltp"], 2)
        r["pnl_pct"] = (r["ltp"] / r["avg_price"] - 1) * 100
        value += r["value"]
    aum = value + portfolio["leftover"]
    portfolio.update(value=round(value, 2), aum=round(aum, 2))

    totals = state["pnl"]["totals"]
    move = unrealized = 0.0
    for t in state["pnl"]["rows"]:
        if t["exit_date"]:
            continue
        ltp = prices[t["symbol"]]
        base = t["entry_price"] if t["entry_date"] == day.isoformat() else prev.get(t["symbol"])
        if base is not None:
            move += (ltp - base) * t["qty"]
        t["ltp"] = ltp
        t["unrealized"] = round((ltp - t["entry_price"]) * t["qty"], 2)
        t["total"] = round(t["booked"] + t["unrealized"] - t["charges"], 2)
        unrealized += t["unrealized"]
    totals.update(unrealized=round(unrealized, 2), today=round(move, 2),
                  total=round(totals["booked"] + unrealized - totals["charges"], 2))

    # CAGR is time-weighted since the first live run (the live app's ledger.snapshots()): with no money in or out
    # since the last update, its growth moves by the AUM's growth.
    if portfolio.get("cagr") is not None:
        first = min(date.fromisoformat(r["asof"]) for r in state["runs"]
                    if r["mode"] not in ("paper", "exit", "topup") and r["status"] in ("done", "partial")
                    and r["aum_post"] is not None)
        growth = (1 + portfolio["cagr"]) ** ((old_day - first).days / 365) * aum / old_aum
        portfolio["cagr"] = growth ** (365 / (day - first).days) - 1
    flows = [(date.fromisoformat(j["date"]), -j["amount"]) for j in state["ledger"]["journal"]
             if j["kind"] in ("deposit", "withdrawal")]
    portfolio["xirr"] = xirr(flows + [(day, aum)])

    state["ledger"]["cards"].update(market_value=portfolio["value"], aum=portfolio["aum"],
                                    unrealized=totals["unrealized"], today=totals["today"],
                                    total=totals["total"], cagr=portfolio["cagr"])
    state["prices_day"] = day.isoformat()
    state["day_base"] = {s: c for s, c in prev.items() if s in prices}  # scan/scan.js: today's move after demo orders
    state["published_at"] = now.isoformat()
    return move, value


def main():
    now = datetime.now(IST)
    today = now.date()
    clock = now.strftime("%H:%M")
    state, nav, analytics = load("state.json"), load("nav.json"), load("analytics.json")
    fed = apply_feed(state, now)
    if fed:
        state, nav, analytics = fed
    portfolio = state["portfolio"]
    qty = {r["symbol"]: r["qty"] for r in portfolio["rows"]}
    points = nav["points"]
    bench = analytics["benchmark"]
    # The day the book's prices are from, and the last NSE closes (the base for the next day's move).
    state.setdefault("prices_day", points[-1]["date"])
    nse = state.get("nse_closes") or {"date": points[-1]["date"],
                                      "closes": {r["symbol"]: r["ltp"] for r in portfolio["rows"]}}
    changed = bool(fed)

    # 1. NSE's official close for every trading day since the last NAV point (today's from the evening).
    day = date.fromisoformat(points[-1]["date"]) + timedelta(days=1)
    while day <= today:
        if day.weekday() < 5 and (day < today or clock >= BHAV_OUT_AFTER):
            book = closes_on(day)
            if not book:
                print(f"{day}: no NSE bhavcopy (holiday, or not out yet).")
            else:
                missing = [s for s in qty if s not in book]
                if missing:
                    sys.exit(f"{day}: no NSE close for {', '.join(missing)}; check for a rename or suspension.")
                closes = {s: book[s] for s in qty}
                if state["prices_day"] == day.isoformat() and state.get("prices_source") == "yahoo":
                    off = [f"{r['symbol']} NSE {closes[r['symbol']]} / Yahoo {r['ltp']}" for r in portfolio["rows"]
                           if abs(r["ltp"] / closes[r["symbol"]] - 1) > CHECK_TOLERANCE]
                    print(f"{day}: NSE close vs Yahoo's last price: "
                          + (", ".join(off) if off else f"all {len(closes)} within {CHECK_TOLERANCE:.1%}."))
                move, value = reprice(state, closes, nse["closes"], day, now)
                state["prices_source"] = "nse"
                nse = {"date": day.isoformat(), "closes": closes}
                last = points[-1]
                points.append({"date": day.isoformat(), "aum": portfolio["aum"],
                               "cash": round(portfolio["leftover"], 2), "holdings": portfolio["value"],
                               "nav": round(portfolio["aum"] / last["units"], 4), "units": last["units"],
                               "invested": last["invested"], "flow": 0.0})
                level = index_close(bench["name"], day)
                if level is not None:
                    bench["closes"][day.isoformat()] = level
                bench["last"] = None
                nav.update(today=day.isoformat(), today_flow=0.0, today_withdrawn=0.0, today_trading=False)
                changed = True
                print(f"{day}: NSE close, NAV {points[-1]['nav']:.2f}, "
                      f"day {move:+,.0f} ({move / (value - move) * 100:+.2f}%)")
        day += timedelta(days=1)

    # 2. Market hours: Yahoo's live quotes, until today's NSE close is in.
    if today.weekday() < 5 and MARKET[0] <= clock <= MARKET[1] and points[-1]["date"] < today.isoformat():
        index_symbol = INDEX_YAHOO.get(bench["name"])
        quotes = yahoo_prices(sorted(qty) + ([index_symbol] if index_symbol else []))
        fresh = {s: p for s, (p, ts) in quotes.items() if datetime.fromtimestamp(ts, IST).date() == today}
        missing = [s for s in qty if s not in fresh]
        if len(missing) == len(qty):
            print("Yahoo has no quotes from today (holiday?).")
        else:
            # A stock Yahoo has no quote for today keeps its last price and adds nothing to today's move.
            if missing:
                print(f"No Yahoo quote today for {', '.join(missing)}; kept the last price.")
            prices = {r["symbol"]: fresh.get(r["symbol"], r["ltp"]) for r in portfolio["rows"]}
            prev = {s: c for s, c in nse["closes"].items() if s in fresh}
            move, value = reprice(state, prices, prev, today, now)
            state["prices_source"] = "yahoo"
            bench["last"] = fresh.get(index_symbol)
            nav.update(today=today.isoformat(), today_flow=0.0, today_withdrawn=0.0, today_trading=True)
            changed = True
            print(f"{today} {clock}: Yahoo, AUM {portfolio['aum']:,.0f}, "
                  f"today {move:+,.0f} ({move / (value - move) * 100:+.2f}%)")

    if not changed:
        print("Nothing to update.")
        return
    state["nse_closes"] = nse
    save("state.json", state)
    save("nav.json", nav)
    save("analytics.json", analytics)


if __name__ == "__main__":
    main()
