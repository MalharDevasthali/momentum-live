"""Momentum 20 demo: reprice the demo holdings at NSE's official close, once a trading day, on GitHub only.

Runs in GitHub Actions (.github/workflows/daily.yml, every weekday evening after NSE publishes its bhavcopy).
The holdings themselves (stocks, share quantities, leftover cash) are the ones in data/state.json and change
only when that file is replaced after a rebalance. Each day this adds, for every trading day since the last
NAV point:
  data/nav.json        that day's NAV point (holdings at NSE's close + leftover cash, same units: no flows)
  data/analytics.json  that day's Nifty MidSmallcap 400 close (NSE's daily index file)
and moves data/state.json to the latest day: last prices, values, unrealized P&L, today's move (close against
NSE's previous close, like the live page), CAGR and XIRR. No Kite, no server, no private repo.

    python scanner/daily.py           # does nothing when there is no new trading day
Standard library only.
"""
import csv
import io
import json
import sys
import zipfile
from datetime import date, datetime, timedelta

from scan import BHAV_URL, IST, ROOT, SERIES, fetch

DATA = ROOT / "data"
INDEX_URL = "https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv"
BHAV_OUT_AFTER = "18:00"  # IST: before this, today's file isn't tried (NSE posts it in the evening)


def load(name):
    return json.loads((DATA / name).read_text(encoding="utf-8"))


def save(name, value):
    (DATA / name).write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def closes_on(day):
    """{symbol: (close, previous close)} from NSE's bhavcopy for day, or None if there is none."""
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
        out[symbol] = (float(r["ClsPric"]), float(r["PrvsClsgPric"]))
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


def main():
    now = datetime.now(IST)
    today = now.date()
    state, nav, analytics = load("state.json"), load("nav.json"), load("analytics.json")
    portfolio = state["portfolio"]
    qty = {r["symbol"]: r["qty"] for r in portfolio["rows"]}
    leftover = portfolio["leftover"]
    points = nav["points"]
    last_point = points[-1]
    bench = analytics["benchmark"]

    day = date.fromisoformat(last_point["date"]) + timedelta(days=1)
    latest = None  # (day, book) of the newest trading day found
    while day <= today:
        if day.weekday() < 5 and (day < today or now.strftime("%H:%M") >= BHAV_OUT_AFTER):
            book = closes_on(day)
            if book:
                missing = [s for s in qty if s not in book]
                if missing:
                    sys.exit(f"{day}: no NSE close for {', '.join(missing)}; check for a rename or suspension.")
                holdings = sum(q * book[s][0] for s, q in qty.items())
                aum = holdings + leftover
                units = last_point["units"]
                last_point = {"date": day.isoformat(), "aum": round(aum, 2), "cash": round(leftover, 2),
                              "holdings": round(holdings, 2), "nav": round(aum / units, 4), "units": units,
                              "invested": last_point["invested"], "flow": 0.0}
                points.append(last_point)
                level = index_close(bench["name"], day)
                if level is not None:
                    bench["closes"][day.isoformat()] = level
                latest = (day, book)
                print(f"{day}: NAV {last_point['nav']:.2f}, AUM {aum:,.0f}")
            else:
                print(f"{day}: no NSE bhavcopy (holiday, or not out yet).")
        day += timedelta(days=1)
    if not latest:
        print("No new trading day.")
        return

    day, book = latest
    old_aum = portfolio["aum"]
    old_day = datetime.fromisoformat(state["published_at"]).date()

    value = 0.0
    for r in portfolio["rows"]:
        r["ltp"] = book[r["symbol"]][0]
        r["value"] = round(r["qty"] * r["ltp"], 2)
        r["pnl_pct"] = (r["ltp"] / r["avg_price"] - 1) * 100
        value += r["value"]
    aum = value + leftover
    portfolio.update(value=round(value, 2), aum=round(aum, 2))

    # Today's move like Kite's day P&L: from yesterday's close (bought today: from the buy price).
    move = 0.0
    totals = state["pnl"]["totals"]
    unrealized = 0.0
    for t in state["pnl"]["rows"]:
        if t["exit_date"]:
            continue
        ltp = book[t["symbol"]][0]
        base = t["entry_price"] if t["entry_date"] == day.isoformat() else book[t["symbol"]][1]
        move += (ltp - base) * t["qty"]
        t["ltp"] = ltp
        t["unrealized"] = round((ltp - t["entry_price"]) * t["qty"], 2)
        t["total"] = round(t["booked"] + t["unrealized"] - t["charges"], 2)
        unrealized += t["unrealized"]
    totals.update(unrealized=round(unrealized, 2), today=round(move, 2),
                  total=round(totals["booked"] + unrealized - totals["charges"], 2))

    # CAGR is time-weighted since the first live run: with no money in or out since the last update,
    # its growth moves by the AUM's growth.
    if portfolio.get("cagr") is not None:
        first = min(date.fromisoformat(r["asof"]) for r in state["runs"]  # the live app's ledger.snapshots()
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
    state["published_at"] = now.isoformat()
    state["prices_asof"] = day.isoformat()  # the page labels the day's move with this date until today's close

    nav.update(today=day.isoformat(), today_flow=0.0, today_trading=False)
    bench["last"] = None
    save("state.json", state)
    save("nav.json", nav)
    save("analytics.json", analytics)
    print(f"Updated to {day}: today {move:+,.0f} ({move / (value - move) * 100:+.2f}%).")


if __name__ == "__main__":
    main()
