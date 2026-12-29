// Momentum 20 demo: the bot's Run scan -> plan -> Place orders flow, run in the visitor's browser.
// Lives only in this repo (momentum-live). Reads scan/latest.json (NSE data, rebuilt by .github/workflows/scan.yml
// when started by hand) and the demo book in data/state.json. Where the private page calls the bot's server
// (/api/scan, /api/confirm, /api/cancel), this does the same work here with the bot's rules
// (strategy.make_plan), and no order ever goes to a broker.
(() => {
  "use strict";
  if (!document.body.classList.contains("public") || typeof window.api !== "function") return;

  const realApi = window.api;
  // View-only: anyone can Run scan, see the trades and open the Place orders pop-up, but its button only shows a
  // "demo only" toast; nothing is recorded (orders a visitor placed before are ignored). true brings them back.
  const ORDERS = false;
  let scan = null;              // {data, rows} from the last scan/latest.json load
  let run = { stage: "idle" };  // what the bot's /api/state "run" would say

  // ---- the bot's rules, as in strategy.py ----

  function rank(data, held) {
    const r = data.rules;
    const rows = data.rows.map((s) => {
      const ret = s.price && s.base_close ? s.price / s.base_close - 1 : null;
      const price_ok = s.price != null && s.price >= r.min_price;
      const liquidity_ok = s.adtv_cr != null && s.adtv_cr >= r.min_avg_traded_value_cr;
      const note = [...(s.adjustments || []), s.note].filter(Boolean).join("; ");
      return { symbol: s.symbol, price: s.price, base_close: s.base_close, ret, adtv_cr: s.adtv_cr, price_ok, liquidity_ok,
        passed: price_ok && liquidity_ok && ret != null, rank: null, note, held: held.has(s.symbol), graduate_note: null };
    });
    rows.filter((x) => x.passed).sort((a, b) => b.ret - a.ret).forEach((x, i) => { x.rank = i + 1; });
    rows.sort((a, b) => (a.rank == null) - (b.rank == null) || (a.rank ?? 0) - (b.rank ?? 0) || (b.ret ?? -9) - (a.ret ?? -9));
    return rows;
  }

  function failureReason(row, r) {
    if (!row) return "left the Nifty MidSmallcap 400";
    if (!row.price_ok) return row.price != null ? `price below ₹${r.min_price}` : row.note || "no price";
    if (!row.liquidity_ok) return `traded value below ₹${r.min_avg_traded_value_cr} cr/day`;
    if (row.ret == null) return row.note || "no return";
    return null;
  }

  // Zerodha equity delivery: no brokerage; STT 0.1% each side; NSE 0.00297%; SEBI 0.0001%; stamp 0.015% on buys;
  // 18% GST on exchange + SEBI; DP charge on each sell. The live bot reads exact charges from Kite instead.
  function charges(side, amount) {
    const exch = amount * 0.0000297, sebi = amount * 0.000001;
    const c = amount * 0.001 + exch + sebi + (exch + sebi) * 0.18 + (side === "BUY" ? amount * 0.00015 : 15.34);
    return Math.round(c * 100) / 100;
  }

  function makePlan(rows, book, r) {
    const by = Object.fromEntries(rows.map((x) => [x.symbol, x]));
    const positions = Object.fromEntries(book.rows.map((p) => [p.symbol, p]));
    const price = (s) => by[s]?.price ?? positions[s].ltp ?? positions[s].avg_price;
    const fresh = book.cash || 0, leftover = book.leftover || 0, cash = fresh + leftover;
    const holdings_value = Object.values(positions).reduce((t, p) => t + p.qty * price(p.symbol), 0);
    const aum = holdings_value + cash, target = aum / r.num_stocks;

    const sells = [], kept = [];
    for (const s of Object.keys(positions).sort()) {
      const row = by[s];
      let reason = failureReason(row, r);
      if (!reason && row.rank > r.exit_rank) reason = `rank ${row.rank} > ${r.exit_rank}`;
      if (!reason) { kept.push(s); continue; }
      const p = positions[s], px = price(s), amount = p.qty * px, c = charges("SELL", amount);
      sells.push({ symbol: s, qty: p.qty, price: px, amount, reason, rank: row?.rank ?? null, charges: c,
        pnl: Math.round(((px - p.avg_price) * p.qty - c) * 100) / 100 });
    }
    const slots = Math.max(0, r.num_stocks - kept.length);
    const buys = [];
    for (const row of rows) {
      if (buys.length >= slots) break;
      if (!row.passed || positions[row.symbol]) continue;
      const qty = Math.floor(target / row.price);
      if (qty > 0) buys.push({ symbol: row.symbol, qty, price: row.price, amount: qty * row.price, rank: row.rank, reason: `rank ${row.rank}` });
    }
    const plan = { aum, holdings_value, cash, target, sells, trims: [], buys, withdrawal: 0, kept, graduates: [],
      new_money: fresh, leftover, kite_cash: fresh + Math.min(leftover, Math.max(0, book.kite_free || 0)), first_run: false, ret12: null };
    totals(plan);
    plan.sell_pnl = Math.round(plan.sells.reduce((t, o) => t + o.pnl, 0) * 100) / 100;
    return plan;
  }

  function totals(plan) {
    for (const o of plan.buys) { o.amount = o.qty * o.price; o.charges = charges("BUY", o.amount); }
    plan.proceeds = plan.sells.reduce((t, o) => t + o.amount, 0);
    plan.buy_total = plan.buys.reduce((t, o) => t + o.amount, 0);
    plan.charges = [...plan.sells, ...plan.buys].reduce((t, o) => t + o.charges, 0);
  }

  // The three ways to buy when the money at hand doesn't cover full-size buys: strategy.buy_options, line for line.
  const roundUp = (v, step) => Math.ceil(Math.round(v / step * 1e6) / 1e6) * step;
  function buyOptions(plan, n) {
    const full = plan.buys, count = full.length, fresh = plan.new_money, leftover = plan.leftover;
    const sellCharges = plan.sells.reduce((t, o) => t + o.charges, 0);
    const rate = Math.max(0, ...full.map((b) => b.charges / b.amount));
    const saleMoney = plan.proceeds - plan.withdrawal - sellCharges;
    const cost = (each) => full.reduce((t, b) => t + Math.floor(each / b.price) * b.price, 0) * (1 + rate);
    function option(key, money, more = 0) {
      const aum = plan.aum + more;
      let each = count ? aum / n : 0;
      if (count && cost(each) > money) each = Math.max(0, money / (count * (1 + rate)));
      const buys = full.map((b) => {
        const qty = Math.floor(each / b.price), amount = qty * b.price;
        return { ...b, qty, amount, charges: r2(amount * b.charges / b.amount) };
      }).filter((b) => b.qty > 0);
      const buy_total = buys.reduce((t, b) => t + b.amount, 0), fees = sellCharges + buys.reduce((t, b) => t + b.charges, 0);
      const need = r2(buy_total + fees - sellCharges - saleMoney);
      let add = Math.max(0, need - plan.kite_cash);
      if (add) {
        const least = roundUp(add, 100);
        add = roundUp(add + buy_total * 0.01, 500);
        if (!more) add = Math.max(least, Math.min(add, roundUp(fresh + leftover - plan.kite_cash, 100)));
      }
      return { key, each: r2(each), add, after: r2(leftover + fresh + more - need), new_money: fresh + more, charges: r2(fees), need,
        plan: { ...plan, aum, target: each, buys, buy_total, new_money: fresh + more, cash: fresh + leftover + more, charges: fees } };
    }
    const money = saleMoney + fresh + leftover, extra = plan.buy_total * (1 + rate) - money;
    let more = 0;
    if (extra > 0 && count < n) {
      more = roundUp(extra / (1 - count / n), 500);
      let tries = 0;
      while (tries < 100 && cost((plan.aum + more) / n) > money + more) { more += 500; tries += 1; }
      const share = count * (1 + rate) / n;
      if (tries === 100 && share < 1) more = roundUp((plan.aum * share - money) / (1 - share), 500);
    } else if (extra > 0) more = roundUp(extra, 500);
    return [option("leftover", money), option("smaller", saleMoney + fresh + Math.min(0, leftover)), option("aum", money + more, more)];
  }

  function summary(plan, n) {   // strategy.deployment_summary
    const deployed = plan.buy_total;
    const fresh = Math.max(0, deployed + plan.withdrawal - plan.proceeds - plan.cash);
    return {
      min_new_money: Math.max(0, deployed + plan.withdrawal - plan.proceeds - plan.leftover),
      stocks_bought: plan.buys.length, per_stock: plan.aum / n, deployed,
      deployed_pct: plan.aum ? deployed / plan.aum * 100 : 0, proceeds_used: Math.min(plan.proceeds, deployed),
      fresh_cash_needed: fresh,
      idle_after: plan.cash + plan.proceeds + fresh - deployed - plan.withdrawal - (plan.charges || 0),
    };
  }


  // ---- paper book: demo orders saved in this browser, replayed over the demo book in data/state.json ----

  const STORE = "m20-demo-orders-v1";
  const loadOrders = () => { if (!ORDERS) return []; try { return JSON.parse(localStorage.getItem(STORE)) || []; } catch { return []; } };
  const saveOrders = (orders) => { try { localStorage.setItem(STORE, JSON.stringify(orders)); } catch {} };
  const r2 = (v) => Math.round(v * 100) / 100;
  const stamp = (d = new Date()) => {
    const ist = new Date(d.getTime() + (330 + d.getTimezoneOffset()) * 60000);
    const p = (n) => String(n).padStart(2, "0");
    return `${ist.getFullYear()}-${p(ist.getMonth() + 1)}-${p(ist.getDate())} ${p(ist.getHours())}:${p(ist.getMinutes())}`;
  };

  // Every order in time order: sells reduce the lot and book P&L at the average price, buys add shares at the
  // fill price (the average moves the way Kite's does), and charges come out of the leftover cash.
  function applyPaper(s) {
    const orders = loadOrders();
    const p = s.portfolio, c = s.ledger.cards;
    const pos = Object.fromEntries(p.rows.map((r) => [r.symbol, { ...r }]));
    let leftover = p.leftover, booked = c.booked, bookedCost = c.booked_cost, charges = c.charges;
    const journal = [], history = [], runs = {};
    for (const o of orders) {
      const date = o.placed.slice(0, 10), amount = o.qty * o.price;
      if (o.side === "SELL") {
        const h = pos[o.symbol];
        if (!h) { o.skipped = true; continue; }
        const qty = Math.min(o.qty, h.qty), cost = qty * h.avg_price;
        booked += qty * o.price - cost; bookedCost += cost;
        leftover += qty * o.price - o.charges;
        h.qty -= qty;
        if (!h.qty) delete pos[o.symbol];
        journal.push({ date, kind: "sell", symbol: o.symbol, qty, price: o.price, amount: qty * o.price, note: `Demo order: ${o.reason}` });
      } else {
        const h = pos[o.symbol];
        if (h) { h.avg_price = (h.avg_price * h.qty + amount) / (h.qty + o.qty); h.qty += o.qty; }
        else pos[o.symbol] = { symbol: o.symbol, qty: o.qty, avg_price: o.price, ltp: o.price, entry_date: date, rank: o.rank,
          kite_ok: null, kite_note: "demo", graduate_note: null };
        leftover -= amount + o.charges;
        journal.push({ date, kind: "buy", symbol: o.symbol, qty: o.qty, price: o.price, amount: -amount, note: `Demo order: ${o.reason}` });
      }
      charges += o.charges;
      journal.push({ date, kind: "charges", symbol: o.symbol, qty: o.qty, price: o.price, amount: -o.charges, note: `${o.side === "BUY" ? "Buy" : "Sell"} charges (estimated)` });
      history.push({ side: o.side, symbol: o.symbol, qty: o.qty, reason: o.reason, status: "COMPLETE", filled: o.qty, fill_price: o.price,
        message: "Demo order: no broker", placed: o.placed, order_id: "", recorded: true, charges: o.charges, run_id: o.run, source: "demo" });
      const run = runs[o.run] ||= { id: o.run, month: date.slice(0, 7), asof: date, ts: o.placed, mode: "demo", status: "done",
        aum_pre: o.aum_pre, aum_post: null, withdrawal: 0, sells: [], buys: [], graduates: [], fills: [] };
      if (o.side === "SELL") run.sells.push({ symbol: o.symbol, qty: o.qty, reason: o.reason });
      else run.buys.push({ symbol: o.symbol, qty: o.qty, price: o.price, rank: o.rank });
    }

    // Prices: the book's own (data/state.json, kept live by .github/workflows/daily.yml: Yahoo in market hours,
    // NSE's close after) unless the scan's are newer; ranks from the scan.
    const by = scan ? Object.fromEntries(scan.rows.map((x) => [x.symbol, x])) : {};
    const raw = scan ? Object.fromEntries(scan.data.rows.map((x) => [x.symbol, x])) : {};
    const book = Object.fromEntries(s.portfolio.rows.map((r) => [r.symbol, r.ltp]));
    const useScan = !!scan && new Date(scan.data.price_time) > new Date(s.published_at || 0);
    const asof = useScan ? scan.data.asof : s.prices_day;
    const base = s.day_base || {};
    let value = 0, invested = 0, unrealized = 0, today = orders.length || useScan ? 0 : c.today;
    p.rows = Object.values(pos).map((h) => {
      const row = by[h.symbol];
      const ltp = (useScan ? row?.price ?? book[h.symbol] : book[h.symbol] ?? row?.price) ?? h.ltp ?? h.avg_price;
      if (row) h.rank = row.rank;
      h.ltp = ltp; h.value = r2(h.qty * ltp); h.pnl_pct = (ltp / h.avg_price - 1) * 100;
      value += h.qty * ltp; invested += h.qty * h.avg_price; unrealized += h.qty * (ltp - h.avg_price);
      if (orders.length || useScan) {
        const before = h.entry_date === asof ? h.avg_price : (useScan ? raw[h.symbol]?.prev_close : base[h.symbol]) ?? ltp;
        today += h.qty * (ltp - before);
      }
      return h;
    });
    p.value = r2(value); p.leftover = r2(leftover); p.aum = r2(value + leftover);
    p.kite_checked = false;
    Object.assign(c, { market_value: p.value, leftover: p.leftover, aum: p.aum, invested: r2(invested), unrealized: r2(unrealized),
      booked: r2(booked), booked_cost: r2(bookedCost), charges: r2(charges), today: r2(today), total: r2(booked + unrealized - charges) });
    if (s.pnl?.totals) Object.assign(s.pnl.totals, { booked: c.booked, unrealized: c.unrealized, charges: c.charges, booked_cost: c.booked_cost, total: c.total, today: c.today });
    s.ledger.journal = [...journal.reverse(), ...s.ledger.journal];
    s.order_history = [...history.reverse(), ...s.order_history];
    for (const run of Object.values(runs)) run.aum_post = p.aum;
    s.runs = [...Object.values(runs).reverse(), ...s.runs];
    return s;
  }

  // ---- stand-ins for the bot's server calls ----

  async function loadScan() {
    const response = await fetch(`scan/latest.json?t=${Date.now()}`);
    if (!response.ok) throw new Error(`Scan data not available right now (${response.status}). Try again in a minute.`);
    const data = await response.json();
    scan = { data, rows: rank(data, new Set()) };
  }

  // Under the Run scan button: when the NSE data the scan uses was taken. The button ranks that data; a fresh
  // download happens only when the GitHub Scan workflow is run.
  const dataTime = document.createElement("p");
  dataTime.id = "scan-data-time";
  dataTime.className = "small";
  dataTime.style.margin = "8px 0 0";
  document.getElementById("mode-note")?.before(dataTime);
  function showDataTime() {
    if (!scan) { dataTime.textContent = ""; return; }
    const d = scan.data, at = new Date(d.price_time);
    const when = at.toLocaleString("en-IN", { weekday: "short", day: "numeric", month: "short", hour: "numeric", minute: "2-digit", timeZone: "Asia/Kolkata" });
    const days = Math.floor((Date.now() - at.getTime()) / 86400000);
    const age = days >= 1 ? ` (${days} day${days === 1 ? "" : "s"} old)` : "";
    const source = d.price_source.startsWith("NSE") ? "NSE closing prices" : "NSE prices via Yahoo";
    dataTime.innerHTML = `Scan data: <strong>${esc(when)}</strong>${age}, ${source}.`;
    dataTime.title = `Scanned on GitHub at ${new Date(d.generated_at).toLocaleString("en-IN", { timeZone: "Asia/Kolkata" })} IST. Run scan ranks this data; a new download happens when the Scan workflow is run on GitHub.`;
  }

  function overlay(s) {           // the demo's run, ranking and paper orders, laid over the snapshot in data/state.json
    applyPaper(s);
    if (scan) {
      const held = new Set(s.portfolio.rows.map((r) => r.symbol));
      scan.rows.forEach((x) => { x.held = held.has(x.symbol); });
      s.scan = scan.rows;
      s.scan_asof = `${scan.data.asof}. ${scan.data.count} Nifty MidSmallcap 400 stocks on NSE data; prices: ${scan.data.price_source}, ${new Date(scan.data.price_time).toLocaleString("en-IN", { day: "numeric", month: "short", hour: "numeric", minute: "2-digit", timeZone: "Asia/Kolkata" })}`;
    }
    s.run = run;
    showDataTime();
    return s;
  }

  async function demoScan() {
    run = { stage: "scanning" };
    refresh();
    await loadScan();
    const book = (await window.api("/api/state")).portfolio;
    const plan = makePlan(scan.rows, book, scan.data.rules);
    const n = scan.data.rules.num_stocks;
    // As the bot does: when the account's broker cash can't pay for full-size buys, offer the three ways to buy.
    const short = plan.buy_total + plan.charges - plan.proceeds - plan.kite_cash > 0;
    run = { stage: short ? "shortfall" : "awaiting_confirm", asof: scan.data.asof, plan, summary: summary(plan, n), orders: [],
      options: short ? buyOptions(plan, n) : null };
    document.querySelector('#tabs [data-tab="scan"]')?.click();
    return {};
  }

  function demoFunds(action) {    // the Add money to Kite pop-up: there's no broker here, so nothing to check
    const picked = (run.options || []).find((o) => o.key === action);
    run = picked ? { ...run, stage: "awaiting_confirm", plan: picked.plan, options: null, summary: summary(picked.plan, scan.data.rules.num_stocks) }
      : { stage: "idle" };
    return {};
  }

  async function demoConfirm() {        // fake fills at the scan prices, sells first, then buys
    const p = run.plan, id = Date.now(), placed = stamp();
    const orders = loadOrders();
    for (const o of p.sells) orders.push({ id: `${id}-s-${o.symbol}`, run: id, placed, side: "SELL", symbol: o.symbol, qty: o.qty,
      price: o.price, charges: o.charges, reason: o.reason, rank: o.rank, aum_pre: p.aum });
    for (const o of p.buys) orders.push({ id: `${id}-b-${o.symbol}`, run: id, placed, side: "BUY", symbol: o.symbol, qty: o.qty,
      price: o.price, charges: o.charges, reason: o.reason, rank: o.rank, aum_pre: p.aum });
    saveOrders(orders);
    run = { ...run, stage: "done", after: run.summary };
    return {};
  }

  // Top up / Reinvest preview, as the bot's /api/topup: new money + leftover cash split equally across every stock
  // held, whole shares at the book's latest prices, Zerodha's buy charges estimated.
  async function demoTopup(body) {
    const p = (await window.api("/api/state")).portfolio;
    const fresh = body?.reinvest ? 0 : Math.max(0, Number(body?.amount) || 0);
    const leftover = Math.max(0, p.leftover || 0), amount = fresh + leftover;
    const rows = p.rows.filter((r) => r.ltp), missing = p.rows.filter((r) => !r.ltp).map((r) => r.symbol);
    const slice = rows.length ? amount / rows.length : 0;
    const buys = [], skipped = [];
    for (const r of rows) {
      const qty = Math.floor(slice / r.ltp);
      if (qty < 1) { skipped.push(r.symbol); continue; }
      buys.push({ symbol: r.symbol, qty, price: r.ltp, amount: r2(qty * r.ltp) });
    }
    if (!buys.length) throw new Error("Not enough money for one share of any stock held.");
    const buy_total = r2(buys.reduce((t, o) => t + o.amount, 0));
    const fees = r2(buys.reduce((t, o) => t + charges("BUY", o.amount), 0));
    return { new_money: fresh, leftover_used: leftover, amount, buys, buy_total, charges: fees, left: r2(amount - buy_total - fees),
      missing, skipped, paper: false, blocked: null };
  }

  window.api = async (path, body) => {
    if (body === undefined) {
      const data = await realApi(path);
      return path === "/api/state" ? overlay(data) : data;
    }
    if (path === "/api/scan") return demoScan();
    if (path === "/api/confirm") {
      if (!ORDERS) throw new Error("This demo is view-only: orders can't be placed here.");
      return demoConfirm();
    }
    if (path === "/api/cancel") { run = { stage: "idle" }; return {}; }
    if (path === "/api/funds") return demoFunds(body.action);
    if (path === "/api/topup") return demoTopup(body);
    if (path === "/api/topup/cancel") return {};
    throw new Error("This is a demo account: that action is only on the live bot.");
  };

  // ---- the page's own panels, with demo wording where real orders or Kite would be ----

  const realRenderRun = window.renderRun;
  window.renderRun = function (r) {
    realRenderRun.call(this, r);
    const note = document.getElementById("mode-note");
    if (!ORDERS) {
      if (note) note.textContent = r.stage === "awaiting_confirm"
        ? "Review the trades on the Scan tab; Place orders shows them in full. Demo only: no orders are placed."
        : "Run scan ranks the Nifty MidSmallcap 400 on NSE data and prepares this month's trades. Demo only: no orders are placed.";
      return;
    }
    if (note) note.textContent = r.stage === "awaiting_confirm"
      ? "Review the trades on the Scan tab, then press Place orders. Demo account: orders are recorded here at the scan prices, never sent to a broker."
      : r.stage === "done"
        ? "Demo orders recorded at the scan prices. Holdings and P&L are updated; undo them from the Orders tab."
        : "Run scan ranks the Nifty MidSmallcap 400 on NSE data and prepares this month's orders. Demo account: orders are never sent to a broker.";
  };
  const realRenderPortfolio = window.renderPortfolio;
  window.renderPortfolio = function (...args) {
    realRenderPortfolio.apply(this, args);
    const check = document.getElementById("kite-check");
    if (check) { check.textContent = "Demo account: priced from Yahoo in market hours and NSE's close after; not linked to any broker."; check.className = "small muted book-note"; }
  };
  try { STAGES.done = "Demo orders recorded"; SOURCES.demo = "demo order"; } catch {}  // page constants
  // The pop-up stays; its Place button only says this is a demo (no tick box needed, nothing is placed).
  function toast(text) {
    let box = document.getElementById("demo-toast");
    if (!box) {
      box = document.createElement("div");
      box.id = "demo-toast";
      box.setAttribute("role", "status");
      box.style.cssText = "position:fixed;left:50%;bottom:28px;transform:translateX(-50%);z-index:1000;padding:12px 18px;"
        + "border-radius:10px;background:var(--surface,#1b1f27);color:var(--text,#e8eaed);border:1px solid var(--rule,#333);"
        + "box-shadow:0 6px 24px rgba(0,0,0,.35);font-size:14px;transition:opacity .3s;max-width:90vw;text-align:center";
      document.body.append(box);
    }
    box.textContent = text;
    box.style.opacity = "1";
    clearTimeout(toast.timer);
    toast.timer = setTimeout(() => { box.style.opacity = "0"; }, 3500);
  }
  if (!ORDERS) {
    // New money: the form works (chips, amounts) and Top up / Reinvest open their pop-up; Set for rebalance,
    // Reset and the pop-ups' Place buttons only toast.
    const noMoney = (event) => {
      event.preventDefault();
      event.stopImmediatePropagation();
      toast("Demo only: money isn't added and nothing is bought here.");
    };
    document.getElementById("cash-form")?.addEventListener("submit", noMoney, true);
    document.getElementById("cash-reset")?.addEventListener("click", noMoney, true);
    document.getElementById("topup-go")?.addEventListener("click", (event) => {
      event.stopImmediatePropagation();
      document.getElementById("topup-dialog")?.close();
      toast("Demo only: money isn't added and nothing is bought here.");
    }, true);
    // Each pop-up opens without the "real orders on Kite" tick box, its Place button ready.
    for (const [dialog, tick, go] of [["place-dialog", "place-understand", "place-go"], ["topup-dialog", "topup-understand", "topup-go"]]) {
      const box = document.getElementById(dialog);
      if (!box) continue;
      new MutationObserver(() => {
        if (!box.open) return;
        document.getElementById(tick)?.parentElement.classList.add("hidden");
        document.getElementById(go).disabled = false;
      }).observe(box, { attributes: true, attributeFilter: ["open"] });
    }
    const topupTitle = document.getElementById("topup-go");
    if (topupTitle) topupTitle.textContent = "Place demo buys";
    document.getElementById("place-go")?.addEventListener("click", (event) => {
      event.stopImmediatePropagation();
      document.getElementById("place-dialog")?.close();
      toast("Demo only: orders aren't placed here.");
    }, true);
  }

  const dialog = document.getElementById("place-dialog");
  if (dialog) {
    dialog.querySelector("h2").textContent = "Place orders? (demo account)";
    const label = document.getElementById("place-understand")?.parentElement;
    if (label) label.lastChild.textContent = " I understand these are demo orders: recorded here, never sent to a broker";
    document.getElementById("place-go").textContent = "Place demo orders";
  }

  // Orders tab: the demo orders, each with Undo (the only place undo lives). Shown in place of the "Today in Kite" card.
  const kiteCard = document.getElementById("kite-orders")?.closest(".card");
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = `<div class="head-row"><h2>Demo orders</h2><span class="spacer"></span><button type="button" class="quiet" id="demo-undo-all">Undo all</button></div>
    <p class="small muted">Orders placed on this demo account, filled at the scan price. They're saved in this browser only. Undo takes an order out and the book is worked out again without it.</p>
    <div class="table-wrap" id="demo-orders"></div>`;
  if (kiteCard) { kiteCard.classList.add("hidden"); kiteCard.before(card); } else document.getElementById("tab-orders")?.prepend(card);
  if (!ORDERS) card.classList.add("hidden");

  function renderDemoOrders() {
    const orders = loadOrders();
    const box = document.getElementById("demo-orders");
    document.getElementById("demo-undo-all").classList.toggle("hidden", !orders.length);
    if (!orders.length) { box.innerHTML = `<p class="empty">No demo orders yet. Press Run scan, then Place orders.</p>`; return; }
    const runs = [...new Set(orders.map((o) => o.run))].reverse();
    box.innerHTML = `<table><thead><tr><th class="left">Date &amp; time</th><th class="left">Side</th><th class="left">Symbol</th><th>Qty</th><th>Price</th><th>Value</th><th>Charges</th><th class="left">Reason</th><th></th></tr></thead><tbody>`
      + runs.map((id) => {
        const batch = orders.filter((o) => o.run === id);
        return batch.map((o, i) => `<tr><td class="left">${esc(o.placed)}</td><td class="left">${o.side === "BUY" ? "Buy" : "Sell"}</td>
          <td class="left sym">${esc(o.symbol)}</td><td>${o.qty}</td><td>${num(o.price)}</td><td>${inr(o.qty * o.price)}</td><td>${inr(o.charges)}</td>
          <td class="left">${esc(o.reason)}${o.skipped ? ' <span class="neg small">(not held, skipped)</span>' : ""}</td>
          <td><button type="button" class="danger" data-undo="${esc(o.id)}">Undo</button>${i === 0 && batch.length > 1 ? ` <button type="button" class="danger" data-undo-run="${id}">Undo this rebalance</button>` : ""}</td></tr>`).join("");
      }).join("") + `</tbody></table>`;
  }

  card.addEventListener("click", (event) => {
    const one = event.target.closest("[data-undo]")?.dataset.undo;
    const batch = event.target.closest("[data-undo-run]")?.dataset.undoRun;
    const all = event.target.id === "demo-undo-all";
    if (!one && !batch && !all) return;
    const orders = loadOrders();
    const keep = all ? [] : batch ? orders.filter((o) => String(o.run) !== batch) : orders.filter((o) => o.id !== one);
    const gone = orders.length - keep.length;
    if (!confirm(`Undo ${gone} demo order${gone === 1 ? "" : "s"}? The holdings, cash and P&L go back to how they were without ${gone === 1 ? "it" : "them"}.`)) return;
    saveOrders(keep);
    if (run.stage === "done") run = { stage: "idle" };
    refresh();
  });

  const realRenderOrders = window.renderOrders;
  window.renderOrders = function (...args) { realRenderOrders.apply(this, args); renderDemoOrders(); };

  // Latest prices and ranking straight away.
  loadScan().then(() => refresh()).catch(() => {});
})();
