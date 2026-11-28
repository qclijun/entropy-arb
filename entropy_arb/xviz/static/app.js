// xviz variant-B terminal. Draws only: every number shown comes from the Python API.
(function () {
  "use strict";
  const S = { runs: [], run: null, rows: [], selected: null, detail: null, hl: null, plots: [], seq: 0,
              layers: { sellBuy: true, band: true, markers: true } };
  const $ = id => document.getElementById(id);
  const esc = s => String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmt = (v, d = 1) => v == null ? "—" : v.toFixed(d);
  const sgn = (v, d = 1) => v == null ? "—" : (v > 0 ? "+" : "") + v.toFixed(d);
  const utc = t => t == null ? "—" : new Date(t * 1000).toISOString().slice(0, 19).replace("T", " ");
  const cls = v => v > 0 ? "pos" : v < 0 ? "neg" : "";

  async function getJSON(url) {
    const r = await fetch(url);
    if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
    return r.json();
  }
  function status(msg) { $("d-status").textContent = msg; if (!S.detail) $("detail-empty").textContent = msg; }

  // ---- mode rail: only 研究台 is built so far
  const PLACEHOLDER = { forward: "前向检验：待后续工单实现。", health: "采集健康：待后续工单实现。", rerun: "重跑队列：待后续工单实现。" };
  document.querySelectorAll("[data-mode]").forEach(b => b.onclick = () => {
    document.querySelectorAll("[data-mode]").forEach(x => x.classList.toggle("active", x === b));
    const m = b.dataset.mode;
    $("mode-terminal").hidden = m !== "terminal";
    $("mode-placeholder").hidden = m === "terminal";
    $("placeholder-text").textContent = PLACEHOLDER[m] || "";
    if (m === "terminal") resizePlots();
  });

  // ---- runs and the ranked list
  async function loadRuns() {
    S.runs = await getJSON("/api/runs");
    if (!S.runs.length) {
      $("pair-list").innerHTML = `<div class="muted" style="padding:10px">没有回测结果。先运行：<br><code>tools/xbacktest.py --out logs/xviz/runs/&lt;id&gt;/result.json</code></div>`;
      return;
    }
    const sel = $("run-select");
    sel.innerHTML = S.runs.map(r => `<option value="${esc(r.id)}">${esc(r.id)} · ${esc(r.days[0])}..${esc(r.days[r.days.length - 1])}</option>`).join("");
    sel.onchange = () => loadRun(sel.value);
    await loadRun(S.runs[0].id);
  }

  async function loadRun(id) {
    S.run = await getJSON(`/api/runs/${encodeURIComponent(id)}`);
    S.rows = S.run.rows;
    $("primary-entry").textContent = `主入场档位 ≥${S.run.params.primary_entry}bp`;
    renderList();
    const rows = visibleRows();
    if (rows.length) select(rows[0].id);
  }

  function visibleRows() {
    const q = $("search").value.trim().toUpperCase(), hide = $("hide-small").checked;
    return S.rows.filter(r => (!hide || !r.small) && (!q || r.id.toUpperCase().includes(q) || r.symbol.toUpperCase().includes(q)));
  }

  function renderList() {
    const rows = visibleRows();
    $("list-count").textContent = `显示 ${rows.length} / 共 ${S.rows.length} 对 · 按主入场档位 $/天 排序`;
    $("pair-list").innerHTML = rows.map(r => `
      <div class="b-pair-item ${r.id === S.selected ? "active" : ""}" data-id="${esc(r.id)}">
        <div style="min-width:0">
          <div><b>${esc(r.symbol)}</b>${r.small ? ' <span class="badge badge-red">小样本</span>' : ""}${r.funding_warn ? ' <span class="badge badge-amber">资金费</span>' : ""}</div>
          <div class="mono muted ids">${esc(r.a)}~${esc(r.b)}</div>
        </div>
        <div class="num small"><div class="${cls(r.usd_day)}">${sgn(r.usd_day, 1)}$/d</div><div class="muted">${r.rounds}笔 · ${fmt(r.hours, 0)}h</div></div>
      </div>`).join("");
  }
  $("pair-list").onclick = e => { const el = e.target.closest("[data-id]"); if (el) select(el.dataset.id); };
  $("search").oninput = renderList;
  $("hide-small").onchange = renderList;

  document.addEventListener("keydown", e => {
    if ((e.key !== "ArrowUp" && e.key !== "ArrowDown") || $("mode-terminal").hidden || e.target.tagName === "SELECT") return;
    const rows = visibleRows();
    if (!rows.length) return;
    e.preventDefault();
    const i = rows.findIndex(r => r.id === S.selected);
    const j = i < 0 ? 0 : Math.max(0, Math.min(rows.length - 1, i + (e.key === "ArrowDown" ? 1 : -1)));
    select(rows[j].id);
  });

  let pending = null;
  function select(id) {
    S.selected = id;
    document.querySelectorAll(".b-pair-item").forEach(el => el.classList.toggle("active", el.dataset.id === id));
    const el = document.querySelector(".b-pair-item.active");
    if (el) el.scrollIntoView({ block: "nearest" });
    status(`计算 ${id} …`);
    clearTimeout(pending);
    pending = setTimeout(() => loadPair(id), 120);   // holding ↑/↓ should not queue a replay per row
  }

  async function loadPair(id) {
    const seq = ++S.seq;
    try {
      const det = await getJSON(`/api/pair?run=${encodeURIComponent(S.run.id)}&pair=${encodeURIComponent(id)}`);
      if (seq !== S.seq) return;
      S.detail = det;
      S.hl = null;
      renderDetail();
    } catch (err) {
      if (seq === S.seq) status(`加载失败：${err.message}`);
    }
  }

  // ---- detail: KPIs, rounds, three panes
  function renderDetail() {
    const d = S.detail, k = d.kpi;
    $("detail-empty").hidden = true;
    $("detail-body").hidden = false;
    $("d-id").textContent = `${d.id} · ≥${d.entry}bp · 往返费 ${fmt(d.fee_rt, 2)}bp`;
    $("d-small").hidden = !k.small;
    $("d-funding").hidden = !k.funding_warn;
    $("d-status").textContent = `${d.days[0]}..${d.days[d.days.length - 1]} · ${d.series.t.length} 点`;
    const exits = Object.entries(k.exits).map(([r, n]) => `${r} ${n}`).join(" / ") || "—";
    const kv = [
      ["$/天", sgn(k.usd_day, 2), cls(k.usd_day)], ["累计 $", sgn(k.usd, 2), cls(k.usd)],
      ["ex-best $", sgn(k.ex_best_usd, 2), cls(k.ex_best_usd)], ["ex-best $/天", sgn(k.ex_best_usd_day, 2), cls(k.ex_best_usd_day)],
      ["回合", String(k.rounds)], ["胜率", fmt(k.win_rate, 1) + "%"], ["最差 $", sgn(k.worst_usd, 2), cls(k.worst_usd)],
      ["均持仓 分", fmt(k.hold_min, 1), k.funding_warn ? "neg" : ""], ["有效时长 h", fmt(k.hours, 1)], ["出场", exits],
      ["价差水平 bp", fmt(d.stats.level, 2)], ["偏离 RMS bp", fmt(d.stats.dev_std, 2)], ["吃单成本 bp", fmt(d.stats.cross, 2)],
    ];
    $("d-kpi").innerHTML = kv.map(([l, v, c]) => `<div class="k"><span>${l}</span><span class="${c || ""}">${esc(v)}</span></div>`).join("");
    renderRounds();
    buildPlots();
  }

  function renderRounds() {
    const rs = S.detail.rounds;
    $("r-count").textContent = `${rs.length} 回合 · 点行聚焦前后 30 分钟`;
    if (!rs.length) { $("rounds").innerHTML = `<div class="muted" style="padding:12px">该参数下无回合。</div>`; return; }
    const badge = { revert: "badge-green", stop: "badge-red", time: "badge-amber", open: "badge-gray" };
    $("rounds").innerHTML = `<table class="data-table"><thead><tr>
      <th>#</th><th>入场 UTC</th><th>出场 UTC</th><th>方向</th><th>出场</th>
      <th class="num">入场偏离 bp</th><th class="num">净 bp</th><th class="num">净 $</th><th class="num">累计 $</th><th class="num">持仓 分</th>
      </tr></thead><tbody>${rs.map(r => `<tr class="clickable" data-round="${r.idx}">
        <td class="mono">${r.idx}</td><td class="mono">${utc(r.t_in)}</td><td class="mono">${utc(r.t_out)}</td>
        <td><span class="badge ${r.side < 0 ? "badge-purple" : "badge-blue"}">${r.side < 0 ? "▼ 卖A买B" : "▲ 买A卖B"}</span></td>
        <td><span class="badge ${badge[r.reason]}">${r.reason}</span></td>
        <td class="num">${sgn(r.dev_in, 1)}</td><td class="num ${cls(r.pnl_bps)}">${sgn(r.pnl_bps, 1)}</td>
        <td class="num ${cls(r.pnl_usd)}">${sgn(r.pnl_usd, 2)}</td><td class="num">${sgn(r.cum_usd, 2)}</td><td class="num">${fmt(r.hold_min, 1)}</td>
      </tr>`).join("")}</tbody></table>`;
  }

  $("rounds").onclick = e => {
    const tr = e.target.closest("[data-round]");
    if (!tr || !S.plots.length) return;
    const r = S.detail.rounds[Number(tr.dataset.round) - 1];
    S.hl = r.idx;
    document.querySelectorAll("#rounds tr[data-round]").forEach(x => x.classList.toggle("selected", x === tr));
    S.plots[0].setScale("x", { min: r.focus[0], max: r.focus[1] });
    S.plots.forEach(u => u.redraw(false));
  };

  $("reset-zoom").onclick = () => {
    if (!S.plots.length) return;
    const t = S.detail.series.t;
    S.plots[0].setScale("x", { min: t[0], max: t[t.length - 1] });
  };

  document.querySelectorAll("[data-layer]").forEach(cb => cb.onchange = () => {
    S.layers[cb.dataset.layer] = cb.checked;
    if (!S.plots.length) return;
    const [p1, p2] = S.plots, show = { show: cb.checked };
    if (cb.dataset.layer === "sellBuy") { p1.setSeries(3, show); p1.setSeries(4, show); p2.setSeries(4, show); p2.setSeries(5, show); }
    else if (cb.dataset.layer === "band") { p2.setSeries(1, show); p2.setSeries(2, show); }
    else p2.redraw(false);
  });

  // ---- uPlot panes
  const sync = uPlot.sync("xviz");
  let syncing = false;
  function propagateX(u, key) {      // drag-zoom / dblclick on any pane moves all three
    if (key !== "x" || syncing) return;
    syncing = true;
    const { min, max } = u.scales.x;
    for (const o of S.plots) if (o !== u && (o.scales.x.min !== min || o.scales.x.max !== max)) o.setScale("x", { min, max });
    syncing = false;
  }

  function readout(u) {
    const i = u.cursor.idx, s = S.detail && S.detail.series;
    if (i == null || !s) return;
    $("readout").textContent = `${utc(s.t[i])} UTC   mid ${fmt(s.mid[i], 2)}   中枢 ${fmt(s.center[i], 2)}   偏离 ${sgn(s.dev[i], 2)}   ` +
      `阈值带 ±${fmt(s.band_hi[i], 2)}   sell ${fmt(s.sell[i], 2)}   buy ${fmt(s.buy[i], 2)}   累计 $${sgn(s.cum_usd[i], 2)}` +
      (s.pnl_bar[i] != null ? `   本回合 $${sgn(s.pnl_bar[i], 2)}` : "");
  }

  function clip(u, ctx) { ctx.beginPath(); ctx.rect(u.bbox.left, u.bbox.top, u.bbox.width, u.bbox.height); ctx.clip(); }

  function zeroLine(u) {
    const ctx = u.ctx, y = Math.round(u.valToPos(0, "y", true));
    if (y < u.bbox.top || y > u.bbox.top + u.bbox.height) return;
    ctx.save();
    ctx.strokeStyle = "#94a3b8"; ctx.setLineDash([5 * devicePixelRatio, 4 * devicePixelRatio]); ctx.lineWidth = devicePixelRatio;
    ctx.beginPath(); ctx.moveTo(u.bbox.left, y); ctx.lineTo(u.bbox.left + u.bbox.width, y); ctx.stroke();
    ctx.restore();
  }

  const ENTRY = { "-1": ["▼", "#7c3aed"], "1": ["▲", "#2563eb"] };
  const EXIT = { revert: ["●", "#16a34a"], stop: ["✕", "#dc2626"], time: ["■", "#d97706"], open: ["○", "#64748b"] };

  function drawMarkers(u) {
    zeroLine(u);
    if (!S.layers.markers) return;
    const ctx = u.ctx, dpr = devicePixelRatio, { min, max } = u.scales.x;
    ctx.save(); clip(u, ctx);
    ctx.textAlign = "center"; ctx.textBaseline = "middle";
    for (const r of S.detail.rounds) {
      if (r.t_out < min || r.t_in > max) continue;
      const hl = r.idx === S.hl;
      const x0 = u.valToPos(r.t_in, "x", true), x1 = u.valToPos(r.t_out, "x", true);
      const y0 = r.dev_in == null ? null : u.valToPos(r.dev_in, "y", true);
      const y1 = r.dev_out == null ? null : u.valToPos(r.dev_out, "y", true);
      if (hl) { ctx.fillStyle = "rgba(37,99,235,.08)"; ctx.fillRect(x0, u.bbox.top, Math.max(x1 - x0, 2 * dpr), u.bbox.height); }
      if (y0 != null && y1 != null) {
        ctx.strokeStyle = hl ? "#1e40af" : "rgba(100,116,139,.55)";
        ctx.setLineDash(hl ? [] : [3 * dpr, 3 * dpr]); ctx.lineWidth = (hl ? 1.6 : 1) * dpr;
        ctx.beginPath(); ctx.moveTo(x0, y0); ctx.lineTo(x1, y1); ctx.stroke();
      }
      ctx.font = `${(hl ? 17 : 12) * dpr}px sans-serif`;
      if (y0 != null) { const [g, c] = ENTRY[r.side]; ctx.fillStyle = c; ctx.fillText(g, x0, y0); }
      if (y1 != null) { const [g, c] = EXIT[r.reason]; ctx.fillStyle = c; ctx.fillText(g, x1, y1); }
    }
    ctx.restore();
  }

  function drawBars(u) {
    zeroLine(u);
    const ctx = u.ctx, dpr = devicePixelRatio, y0 = u.valToPos(0, "y", true), { min, max } = u.scales.x;
    ctx.save(); clip(u, ctx);
    for (const r of S.detail.rounds) {
      if (r.t_out < min || r.t_out > max) continue;
      const x = u.valToPos(r.t_out, "x", true), y = u.valToPos(r.pnl_usd, "y", true), w = (r.idx === S.hl ? 7 : 4) * dpr;
      ctx.fillStyle = r.pnl_usd >= 0 ? "rgba(22,163,74,.75)" : "rgba(220,38,38,.75)";
      ctx.fillRect(x - w / 2, Math.min(y, y0), w, Math.max(Math.abs(y0 - y), dpr));
    }
    ctx.restore();
  }

  const line = (label, stroke, width, extra) => Object.assign({ label, stroke, width, points: { show: false } }, extra || {});
  const paneWidth = () => Math.max(320, $("detail").clientWidth - 30);

  function opts(height, series, draw, extra) {
    return Object.assign({
      width: paneWidth(), height,
      tzDate: ts => uPlot.tzDate(new Date(ts * 1e3), "Etc/UTC"),
      legend: { show: false },
      cursor: { sync: { key: sync.key, setSeries: false }, drag: { x: true, y: false } },
      scales: { x: { time: true } },
      axes: [{ values: (u, splits) => splits.map(t => utc(t).slice(5, 16)) }, { size: 60 }],
      series: [{}, ...series],
      hooks: { setScale: [propagateX], setCursor: [readout], draw: [draw] },
    }, extra || {});
  }

  function buildPlots() {
    S.plots.forEach(u => u.destroy());
    S.plots = [];
    const s = S.detail.series, L = S.layers;
    const add = (el, o, data) => { $(el).innerHTML = ""; S.plots.push(new uPlot(o, data, $(el))); };
    add("p1", opts(180, [
      line("mid", "#2563eb", 1.5),
      line("中枢", "#d97706", 1.4, { dash: [4, 4] }),
      line("sell", "#0891b2", 1, { show: L.sellBuy }),
      line("buy", "#e11d48", 1, { show: L.sellBuy }),
    ], () => {}), [s.t, s.mid, s.center, s.sell, s.buy]);
    add("p2", opts(230, [
      line("阈值带+", "rgba(217,119,6,.55)", 1, { show: L.band }),
      line("阈值带−", "rgba(217,119,6,.55)", 1, { show: L.band }),
      line("偏离", "#111827", 1.6),
      line("dev_sell", "#0891b2", 1, { show: L.sellBuy }),
      line("dev_buy", "#e11d48", 1, { show: L.sellBuy }),
    ], drawMarkers, { bands: [{ series: [1, 2], fill: "rgba(217,119,6,.08)" }] }),
    [s.t, s.band_hi, s.band_lo, s.dev, s.dev_sell, s.dev_buy]);
    add("p3", opts(130, [
      line("累计$", "#16a34a", 1.7, { paths: uPlot.paths.stepped({ align: 1 }) }),
      { label: "回合$", paths: () => null, points: { show: false } },   // keeps bar heights inside the y range
    ], drawBars), [s.t, s.cum_usd, s.pnl_bar]);
  }

  function resizePlots() { S.plots.forEach(u => u.setSize({ width: paneWidth(), height: u.height })); }
  window.addEventListener("resize", resizePlots);

  window.xviz = S;   // for the console and browser checks
  loadRuns().catch(err => status(`加载失败：${err.message}`));
})();
