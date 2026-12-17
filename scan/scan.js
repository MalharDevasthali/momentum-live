// Momentum 20 demo: the bot's Run scan -> plan -> Place orders flow, run in the visitor's browser.
// Lives only in this repo (momentum-live). Reads scan/latest.json (NSE data, rebuilt by .github/workflows/scan.yml
// when started by hand) and the demo book in data/state.json. Where the private page calls the bot's server
// (/api/scan, /api/confirm, /api/cancel), this does the same work here with the bot's rules
// (strategy.make_plan), and no order ever goes to a broker.
(() => {
  "use strict";
  if (!document.body.classList.contains("public") || typeof window.api !== "function") return;

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const realApi = window.api;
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
      new_money: fresh, leftover, first_run: false, ret12: null };
    totals(plan);
    // Not enough money for every buy: the bot asks; the demo takes its "Buy smaller" answer.
    const short = plan.buy_total - plan.proceeds - cash;
    if (short > 0 && plan.buy_total > 0) {
      const factor = (plan.proceeds + cash) / plan.buy_total;
      plan.buys.forEach((b) => { b.qty = Math.floor(target * factor / b.price); });
      plan.buys = plan.buys.filter((b) => b.qty > 0);
      totals(plan);
    }
    plan.sell_pnl = Math.round(plan.sells.reduce((t, o) => t + o.pnl, 0) * 100) / 100;
    return plan;
  }

  function totals(plan) {
    for (const o of plan.buys) { o.amount = o.qty * o.price; o.charges = charges("BUY", o.amount); }
    plan.proceeds = plan.sells.reduce((t, o) => t + o.amount, 0);
    plan.buy_total = plan.buys.reduce((t, o) => t + o.amount, 0);
    plan.charges = [...plan.sells, ...plan.buys].reduce((t, o) => t + o.charges, 0);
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

  // ---- stand-ins for the bot's server calls ----

  async function loadScan(held) {
    const response = await fetch(`scan/latest.json?t=${Date.now()}`);
    if (!response.ok) throw new Error(`Scan data not available right now (${response.status}). Try again in a minute.`);
    const data = await response.json();
    scan = { data, rows: rank(data, held) };
  }

  function overlay(s) {           // the demo's run and latest ranking, laid over the snapshot in data/state.json
    if (scan) {
      s.scan = scan.rows;
      s.scan_asof = `${scan.data.asof}. ${scan.data.count} Nifty MidSmallcap 400 stocks on NSE data; prices: ${scan.data.price_source}, ${new Date(scan.data.price_time).toLocaleString("en-IN", { day: "numeric", month: "short", hour: "numeric", minute: "2-digit", timeZone: "Asia/Kolkata" })}`;
      const ranks = Object.fromEntries(scan.rows.map((x) => [x.symbol, x.rank]));
      for (const p of s.portfolio?.rows || []) if (p.symbol in ranks) p.rank = ranks[p.symbol];
    }
    s.run = run;
    return s;
  }

  async function demoScan() {
    const book = (await realApi("/api/state")).portfolio;
    run = { stage: "scanning" };
    refresh();
    await loadScan(new Set(book.rows.map((p) => p.symbol)));
    await sleep(900);
    const plan = makePlan(scan.rows, book, scan.data.rules);
    run = { stage: "awaiting_confirm", asof: scan.data.asof, plan, summary: summary(plan, scan.data.rules.num_stocks), orders: [] };
    document.querySelector('#tabs [data-tab="scan"]')?.click();
    return {};
  }

  async function demoConfirm() {
    const p = run.plan;
    run = { ...run, stage: "paper_done" };
    alert(`Demo account: no orders were sent.\n\nOn the live bot this would now place ${p.sells.length} sell${p.sells.length === 1 ? "" : "s"}`
      + ` and ${p.buys.length} buy${p.buys.length === 1 ? "" : "s"} on Kite: sells first, then buys, as delivery market orders.`);
    return {};
  }

  window.api = async (path, body) => {
    if (body === undefined) {
      const data = await realApi(path);
      return path === "/api/state" ? overlay(data) : data;
    }
    if (path === "/api/scan") return demoScan();
    if (path === "/api/confirm") return demoConfirm();
    if (path === "/api/cancel") { run = { stage: "idle" }; return {}; }
    throw new Error("This is a demo account: that action is only on the live bot.");
  };

  // The page's own run panel, with demo wording where real orders would happen.
  const realRenderRun = window.renderRun;
  window.renderRun = function (r) {
    realRenderRun.call(this, r);
    const note = document.getElementById("mode-note");
    if (!note) return;
    note.textContent = r.stage === "awaiting_confirm"
      ? "Review the trades on the Scan tab, then press Place orders. Demo account: nothing is ever sent to a broker."
      : r.stage === "paper_done"
        ? "Demo run done: these are the trades the live bot would place. No orders were sent."
        : "Run scan ranks the Nifty MidSmallcap 400 on NSE data and prepares this month's orders. Demo account: orders are never sent to a broker.";
  };
  try {
    STAGES.paper_done = "Demo run complete, no orders sent";   // eslint-disable-line no-undef
  } catch {}
  const set = (id, text) => { const el = document.getElementById(id); if (el) el.textContent = text; };
  const dialog = document.getElementById("place-dialog");
  if (dialog) {
    dialog.querySelector("h2").textContent = "Place orders? (demo account)";
    const label = document.getElementById("place-understand")?.parentElement;
    if (label) label.lastChild.textContent = " I understand this is a demo: no orders go to any broker";
    set("place-go", "Place orders (demo)");
  }

  // Show the latest ranking straight away.
  realApi("/api/state")
    .then((s) => loadScan(new Set((s.portfolio?.rows || []).map((p) => p.symbol))))
    .then(() => refresh())
    .catch(() => {});
})();
