"""Five-year replay of the Momentum 20 rules, day by day, with the 20%-mark withdrawal rule.

Run by hand on your own computer; nothing runs on a schedule:
    python sim/replay.py            # downloads what it needs into .cache/, writes data/replay.json

What it replays
  Start     START_CAPITAL in cash, NAV 100, on the last trading day of FIRST_MONTH.
  Monthly   on each month's last trading day, at the close: rank the Nifty MidSmallcap 400 members of that day
            (sim/membership.csv, rebuilt from NSE's index change notices) by return since the last close of the
            month 12 months back; pass if price >= 10 and average daily traded value over the last 6 months
            >= 2 crore. Sell a holding below rank 30, failing a filter, or out of the index (one that moved up
            into the Nifty 100 is kept and ranked alongside, never bought fresh). Buy the best-ranked stocks not
            held until there are 20, each at (account value / 20) in whole shares.
  Costs     Zerodha delivery charges: STT 0.1% both sides, exchange 0.00307%, SEBI Rs 10/crore, GST 18% on
            those, stamp duty 0.015% on buys, Rs 15.34 DP charge per stock sold.
  Withdrawals  marks at NAV 120, 144, 172.8 ... (each 20% above the last). The first close at or above the next
            mark takes out 5% of the capital at the last mark (today's units x last mark x 5%): Rs 5,000 when
            Rs 1 lakh has grown to Rs 1.2 lakh. Leftover cash pays first, then an equal slice of every holding is
            sold. A rebound that doesn't reach the next mark never counts. Withdrawals don't move the NAV.

Data: NSE daily bhavcopies (close, volume, ISIN). A renamed stock is followed through its ISIN. Splits, bonuses and
demergers come from NSE's own corporate-action records (scanner/scan.py's corporate_actions: exact split/bonus
ratios; a demerger at the ex-date's pre-open price over the previous close), and prices are put on today's
terms. Dividends aren't adjusted. A stock that stops trading is sold at its last close.

    python sim/replay.py --from 2017-01 --out .cache/replay_2017.json   # a longer run, e.g. for the top-up study
Standard library only.
"""
import csv
import io
import json
import sys
import zipfile
from bisect import bisect_right
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scanner"))
import scan  # noqa: E402  fetch(), corporate_actions(), add_months()

CACHE = ROOT / ".cache" / "bhav-history"
MEMBERSHIP = ROOT / "sim" / "membership.csv"
OUT = ROOT / "data" / "replay.json"
IST = timezone(timedelta(hours=5, minutes=30))

FIRST_MONTH = (2021, 11)  # start on its last trading day: five years of runs from Dec 2021
START_CAPITAL = 70_00_000  # the demo account's money
RULES = scan.RULES
WITHDRAW_EVERY, WITHDRAW_SHARE = 0.20, 0.05
STT, EXCHANGE, SEBI, GST, STAMP, DP = 0.001, 3.07e-05, 10 / 1e7, 0.18, 0.00015, 15.34
OLD_URL = "https://nsearchives.nseindia.com/content/historical/EQUITIES/{d:%Y}/{m}/cm{d:%d}{m}{d:%Y}bhav.csv.zip"
NEW_FROM = date(2024, 7, 8)  # NSE's new (UDiFF) bhavcopy format starts here
SERIES = scan.SERIES


def charges(amount, buy):
    fees = amount * (EXCHANGE + SEBI)
    return amount * STT + fees + GST * fees + (amount * STAMP if buy else DP)


def bhavcopy(day, today):
    """{symbol: [close, traded value, isin]} for day, or None when NSE has no file."""
    hit, none = CACHE / f"{day:%Y%m%d}.json", CACHE / f"{day:%Y%m%d}.none"
    if hit.exists():
        return json.loads(hit.read_text())
    if none.exists():
        return None
    if day >= NEW_FROM:
        data = scan.fetch(scan.BHAV_URL.format(d=day))
        cols = ("TckrSymb", "SctySrs", "ClsPric", "TtlTradgVol", "ISIN")
    else:
        data = scan.fetch(OLD_URL.format(d=day, m=day.strftime("%b").upper()))
        cols = ("SYMBOL", "SERIES", "CLOSE", "TOTTRDQTY", "ISIN")
    if data is None:
        if day < today - timedelta(days=4):
            none.write_text("")
        return None
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        text = z.read(z.namelist()[0]).decode("utf-8", "ignore")
    best = {}
    for r in csv.DictReader(io.StringIO(text)):
        r = {k.strip(): (v or "").strip() for k, v in r.items() if k}
        sym, series = r[cols[0]], r[cols[1]]
        if series not in SERIES or (sym in best and SERIES.index(best[sym][3]) <= SERIES.index(series)):
            continue
        close = float(r[cols[2]])
        best[sym] = (close, close * float(r[cols[3]] or 0), r[cols[4]], series)
    out = {s: list(v[:3]) for s, v in best.items()}
    hit.write_text(json.dumps(out, separators=(",", ":")))
    return out


def month_end(d):
    return d.replace(day=monthrange(d.year, d.month)[1])


def load_membership():
    members = {}
    with open(MEMBERSHIP, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            members.setdefault(r["index"], []).append(
                (r["symbol"], date.fromisoformat(r["from"]), date.fromisoformat(r["to"]) if r["to"] else date.max))
    return members


def main():
    global FIRST_MONTH, OUT
    args = sys.argv[1:]
    if "--from" in args:
        FIRST_MONTH = tuple(int(x) for x in args[args.index("--from") + 1].split("-"))
    if "--out" in args:
        OUT = Path(args[args.index("--out") + 1]).resolve()
    scan.CACHE = CACHE  # NSE's corporate-action files live with the long bhavcopy history
    today = datetime.now(IST).date()
    CACHE.mkdir(parents=True, exist_ok=True)
    start_day = date(*FIRST_MONTH, 1)
    first = scan.add_months(start_day, -RULES["lookback_months"] - 1)  # the base month of the first run, and more
    days = [first + timedelta(n) for n in range((today - first).days + 1)]
    print(f"Loading NSE bhavcopies {first} to {today} (first run downloads them; later runs read .cache/).")
    with ThreadPoolExecutor(4) as pool:
        books = dict(zip(days, pool.map(lambda d: bhavcopy(d, today), days)))
    trading = [d for d in days if books[d]]
    print(f"{len(trading)} trading days, {trading[0]} to {trading[-1]}.")

    # ---- Entities: one per company, named by its latest symbol, followed back through renames by ISIN ----
    # rename[(day, old symbol)] = new symbol, when old stops on day and its ISIN shows up under a new name.
    entity_of = {}  # (day index, symbol that day) -> entity
    alias = {}  # symbol -> symbol it was renamed to
    for i in range(1, len(trading)):
        prev, cur = books[trading[i - 1]], books[trading[i]]
        by_isin = {v[2]: s for s, v in cur.items()}
        for s, v in prev.items():
            if s not in cur and v[2] in by_isin and by_isin[v[2]] != s:
                alias[s] = by_isin[v[2]]

    def latest(s):
        seen = set()
        while s in alias and s not in seen:
            seen.add(s)
            s = alias[s]
        return s

    series = {}  # entity -> {"days": [day index], "close": [], "value": []}
    for i, d in enumerate(trading):
        for s, (close, value, _) in books[d].items():
            e = latest(s)
            entity_of[(i, s)] = e
            row = series.setdefault(e, {"days": [], "close": [], "value": [], "sym": []})
            if row["days"] and row["days"][-1] == i:
                continue
            row["days"].append(i)
            row["close"].append(close)
            row["value"].append(value)
            row["sym"].append(s)

    members = load_membership()

    def index_on(name, i):
        d = trading[i]
        out = set()
        for idx in (name if isinstance(name, tuple) else (name,)):
            for sym, a, b in members.get(idx, []):
                if a <= d <= b:
                    e = entity_of.get((i, sym)) or (latest(sym) if latest(sym) in series else None)
                    if e:
                        out.add(e)
        return out

    # ---- Split/bonus factors, only for the companies that ever matter: index members in the period ----
    first_run = max(i for i, d in enumerate(trading) if (d.year, d.month) == FIRST_MONTH)
    wanted = set()
    for i in range(first_run, len(trading)):
        if i == len(trading) - 1 or trading[i + 1].month != trading[i].month:
            wanted |= index_on(("MSC400", "N50", "NN50"), i)
    actions = scan.corporate_actions(trading[0], trading[-1], today, print)  # NSE's own records
    by_symbol = scan.actions_by_symbol(actions)
    adj = {}  # entity -> adjusted closes (today's share count)
    splits_found = 0
    for e in sorted(wanted):
        row = series[e]
        close = row["close"]
        factor, out = 1.0, [0.0] * len(close)
        found, _ = scan.match_actions([trading[i] for i in row["days"]], close, row["sym"], by_symbol)
        for k in range(len(close) - 1, -1, -1):
            out[k] = close[k] * factor
            if k in found:
                factor *= found[k][0]
                splits_found += 1
        adj[e] = out
    print(f"{len(wanted)} companies in the indices over the period; {splits_found} splits/bonuses/demergers adjusted (NSE records).")

    def bar(e, i):
        """(raw close, adjusted close) on day i, or None if it didn't trade."""
        row = series.get(e)
        if not row or e not in adj:
            return None
        k = bisect_right(row["days"], i) - 1
        if k < 0 or row["days"][k] != i:
            return None
        return row["close"][k], adj[e][k]

    def last_adj(e, i):
        row = series[e]
        k = bisect_right(row["days"], i) - 1
        return (adj[e][k], row["days"][k]) if k >= 0 else (None, None)

    def rank_day(i, graduates):
        d = trading[i]
        base_month = month_end(scan.add_months(d, -RULES["lookback_months"]))
        liq_start = scan.add_months(d, -RULES["liquidity_months"])
        rows = []
        for e in index_on("MSC400", i) | graduates:
            b = bar(e, i)
            if not b:
                continue
            row = series[e]
            base, traded = None, []
            for k, di in enumerate(row["days"]):
                td = trading[di]
                if td.year == base_month.year and td.month == base_month.month:
                    base = adj[e][k]
                if liq_start < td < d:
                    traded.append(row["value"][k])
            adtv = sum(traded) / len(traded) / 1e7 if traded else 0
            ok = base and b[0] >= RULES["min_price"] and adtv >= RULES["min_avg_traded_value_cr"]
            if ok:
                rows.append((b[1] / base - 1, e))
        rows.sort(reverse=True)
        return {e: r + 1 for r, (_, e) in enumerate(rows)}

    # ---- The replay ----
    cash, units, mark = float(START_CAPITAL), START_CAPITAL / 100.0, 100.0
    hold = {}  # entity -> shares (on today's share count)
    points, withdrawals, runs = [], [], []
    taken = total_charges = 0.0
    month_ends = {i for i in range(first_run, len(trading) - 1) if trading[i + 1].month != trading[i].month}

    def price(e, i):
        p, _ = last_adj(e, i)
        return p

    def value(i):
        return cash + sum(q * price(e, i) for e, q in hold.items())

    for i in range(first_run, len(trading)):
        d = trading[i]
        if i in month_ends:
            aum = value(i)
            msc = index_on("MSC400", i)
            n100 = index_on(("N50", "NN50"), i)
            graduates = {e for e in hold if e not in msc and e in n100}
            ranks = rank_day(i, graduates)
            sells = []
            for e in sorted(hold):
                r = ranks.get(e)
                traded = bar(e, i) is not None
                if not traded or r is None or r > RULES["exit_rank"]:
                    sells.append(e)
            for e in sells:
                amount = hold.pop(e) * price(e, i)
                c = charges(amount, False)
                cash += amount - c
                total_charges += c
            target = aum / RULES["num_stocks"]
            buys = []
            for e, r in sorted(ranks.items(), key=lambda x: x[1]):
                if len(hold) >= RULES["num_stocks"]:
                    break
                if e in hold or e in graduates:
                    continue
                p = bar(e, i)[1]
                qty = int(min(target, cash / (1 + STT + 0.0002)) // p)
                if qty <= 0:
                    continue
                amount = qty * p
                c = charges(amount, True)
                cash -= amount + c
                total_charges += c
                hold[e] = qty
                buys.append(e)
            runs.append({"date": str(d), "sold": sorted(sells), "bought": buys, "holdings": len(hold)})

        aum = value(i)
        nav = aum / units
        while nav >= mark * (1 + WITHDRAW_EVERY):
            amount = units * mark * WITHDRAW_SHARE
            mark *= 1 + WITHDRAW_EVERY
            need = amount - cash
            if need > 0 and hold:  # sell an equal slice of every holding
                share = min(1.0, need * 1.002 / (aum - cash))
                for e in list(hold):
                    q = min(hold[e], -(-hold[e] * share // 1))
                    proceeds = q * price(e, i)
                    c = charges(proceeds, False)
                    cash += proceeds - c
                    total_charges += c
                    hold[e] -= q
                    if not hold[e]:
                        del hold[e]
            nav_before = value(i) / units
            cash -= amount
            units -= amount / nav_before
            taken += amount
            withdrawals.append({"date": str(d), "mark": round(mark, 2), "amount": round(amount), "nav": round(nav, 2)})
            aum = value(i)
            nav = aum / units
        points.append({"date": str(d), "nav": round(nav, 3), "aum": round(aum), "taken": round(taken)})

    nav0, navN = points[0]["nav"], points[-1]["nav"]
    years = (trading[-1] - trading[first_run]).days / 365.25
    peak, maxdd = 0, 0
    for p in points:
        peak = max(peak, p["nav"])
        dd = p["nav"] / peak - 1
        if dd < maxdd:
            maxdd = dd
    result = {
        "built": str(today), "from": str(trading[first_run]), "to": str(trading[-1]), "start_capital": START_CAPITAL,
        "rules": RULES, "withdraw_every_pct": WITHDRAW_EVERY * 100, "withdraw_share_pct": WITHDRAW_SHARE * 100,
        "summary": {"nav": navN, "cagr": round(((navN / nav0) ** (1 / years) - 1) * 100, 1),
                    "max_drawdown": round(maxdd * 100, 1), "withdrawn": round(taken), "value": points[-1]["aum"],
                    "without_withdrawals": round(START_CAPITAL * navN / nav0), "withdrawals": len(withdrawals),
                    "charges": round(total_charges), "next_mark": round(mark * (1 + WITHDRAW_EVERY), 2),
                    "holdings": sorted(hold)},
        "withdrawals": withdrawals, "runs": runs, "points": points,
    }
    OUT.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")
    s = result["summary"]
    print(f"Wrote {OUT.relative_to(ROOT)}: NAV 100 -> {navN:.1f} ({s['cagr']}% a year), max fall {s['max_drawdown']}%, "
          f"{s['withdrawals']} withdrawals = Rs {s['withdrawn']:,}, account Rs {s['value']:,} "
          f"(Rs {s['without_withdrawals']:,} with none).")


if __name__ == "__main__":
    main()
