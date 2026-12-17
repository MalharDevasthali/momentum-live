// Momentum 20 public scan: the Run scan button and the Ranking table on the public site.
// Lives only in this repo (momentum-live). Reads scan/latest.json, which .github/workflows/scan.yml
// rebuilds from NSE data every 15 minutes in market hours, and ranks the stocks here in the browser
// with the bot's rules. Needs nothing from the private bot or its server.
(() => {
  "use strict";
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const num = (v, d = 2) => v == null ? "—" : Number(v).toLocaleString("en-IN", { minimumFractionDigits: d, maximumFractionDigits: d });
  const pct = (v) => v == null ? "—" : `<span class="${v >= 0 ? "pos" : "neg"}">${v >= 0 ? "+" : ""}${v.toFixed(1)}%</span>`;
  const when = (iso) => new Date(iso).toLocaleString("en-IN", { day: "numeric", month: "short", hour: "numeric", minute: "2-digit", timeZone: "Asia/Kolkata" });
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  let ours = null; // last ranking we drew; the page's own refresh must not draw over it

  function rank(data, held) {
    const r = data.rules;
    const rows = data.rows.map((s) => {
      const ret = s.price && s.base_close ? s.price / s.base_close - 1 : null;
      const price_ok = s.price != null && s.price >= r.min_price;
      const liquidity_ok = s.adtv_cr != null && s.adtv_cr >= r.min_avg_traded_value_cr;
      return { ...s, ret, price_ok, liquidity_ok, passed: price_ok && liquidity_ok && ret != null, held: held.has(s.symbol), rank: null };
    });
    rows.filter((x) => x.passed).sort((a, b) => b.ret - a.ret).forEach((x, i) => { x.rank = i + 1; });
    rows.sort((a, b) => (a.rank == null) - (b.rank == null) || (a.rank ?? 0) - (b.rank ?? 0) || (b.ret ?? -9) - (a.ret ?? -9));
    return rows;
  }

  function verdict(x, r) {
    if (x.held) return x.rank && x.rank <= r.exit_rank ? "Hold" : `<span class="neg">Sell (rank below ${r.exit_rank})</span>`;
    return x.rank && x.rank <= r.num_stocks ? `<span class="pos">Buy (top ${r.num_stocks})</span>` : "";
  }

  function draw(data, rows) {
    const r = data.rules;
    const cols = [
      ["Rank", (x) => x.rank ?? "—"],
      ["Symbol", (x) => esc(x.symbol) + (x.held ? ' <span class="muted small">held</span>' : ""), "left sym"],
      ["Company", (x) => `<span class="small">${esc(x.name)}</span>`, "left"],
      ["Price", (x) => num(x.price)],
      [`Close ${esc(data.base_month)}`, (x) => num(x.base_close)],
      [`${r.lookback_months}M return`, (x) => x.ret == null ? "—" : pct(x.ret * 100)],
      ["Avg traded ₹ cr", (x) => num(x.adtv_cr, 1)],
      [`Price ≥ ₹${r.min_price}`, (x) => x.price_ok ? "✓" : "✗"],
      [`Liquidity ≥ ₹${r.min_avg_traded_value_cr} cr`, (x) => x.liquidity_ok ? "✓" : "✗"],
      ["Signal", (x) => verdict(x, r), "left"],
      ["Note", (x) => `<span class="small muted">${esc([...(x.adjustments || []), x.note].filter(Boolean).join("; "))}</span>`, "left"],
    ];
    const head = cols.map(([l, , c]) => `<th class="${c || ""}">${l}</th>`).join("");
    const body = rows.map((x) => `<tr class="${x.held ? "held" : x.passed ? "" : "fail"}">${cols.map(([, f, c]) => `<td class="${c || ""}">${f(x)}</td>`).join("")}</tr>`).join("");
    $("scan-table").innerHTML = `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
    const passed = rows.filter((x) => x.passed).length;
    $("scan-asof").textContent = `${data.count} stocks, ${passed} pass. Prices: ${data.price_source}, ${when(data.price_time)}. Scanned ${when(data.generated_at)}.`;
  }

  async function heldSymbols() {
    try {
      const s = await (await fetch(`data/state.json?t=${Date.now()}`)).json();
      return new Set((s.portfolio?.rows || []).map((r) => r.symbol));
    } catch { return new Set(); }
  }

  async function run(button, status, show) {
    button.disabled = true;
    try {
      status.textContent = "Loading NSE data for the Nifty MidSmallcap 400…";
      const [data, held] = await Promise.all([fetch(`scan/latest.json?t=${Date.now()}`).then((r) => {
        if (!r.ok) throw new Error(`scan data ${r.status}`);
        return r.json();
      }), heldSymbols()]);
      if (show) { status.textContent = `Ranking ${data.count} stocks on ${data.rules.lookback_months}-month return…`; await sleep(500); }
      const rows = rank(data, held);
      ours = { data, rows };
      draw(data, rows);
      const top = rows.filter((x) => x.rank && x.rank <= data.rules.num_stocks).map((x) => x.symbol);
      status.innerHTML = `Ranked ${data.count} stocks. Top 3: <b>${top.slice(0, 3).map(esc).join(", ")}</b>. Prices ${when(data.price_time)}.`;
      if (show) document.querySelector('#tabs [data-tab="scan"]')?.click();
    } catch (e) {
      status.textContent = `Scan data not available right now (${e.message}). Try again in a minute.`;
    } finally {
      button.disabled = false;
    }
  }

  function start() {
    if (!document.body.classList.contains("public") || !$("scan-table")) return;
    // Keep the page's own 5-minute refresh from drawing its older ranking over ours.
    const original = window.renderScan;
    if (typeof original === "function") {
      window.renderScan = function (...args) { return ours ? draw(ours.data, ours.rows) : original.apply(this, args); };
    }
    const box = document.createElement("div");
    box.className = "public-scan";
    box.innerHTML = `<button type="button" id="public-scan-btn" title="Ranks the Nifty MidSmallcap 400 on NSE data with the bot's rules">Run scan</button>
      <p class="small muted" id="public-scan-status" style="margin:8px 0 0">Ranks all 400 stocks on NSE data, refreshed every 15 minutes in market hours.</p>`;
    box.style.marginTop = "12px";
    const anchor = $("next-run");
    if (anchor) anchor.after(box); else document.querySelector(".side")?.prepend(box);
    const button = $("public-scan-btn"), status = $("public-scan-status");
    button.addEventListener("click", () => run(button, status, true));
    run(button, status, false); // fill the Ranking table on load too
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start); else start();
})();
