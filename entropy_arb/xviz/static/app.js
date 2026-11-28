// xviz variant-B terminal. Draws only: every number shown comes from the Python API.
(function () {
  "use strict";
  const S = { runs: [], run: null, rows: [], selected: null, detail: null, hl: null, plots: [], seq: 0, job: null, live: null, master: "ranking", tune: {},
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
  const PLACEHOLDER = {};
  function setMode(m) {
    document.querySelectorAll("[data-mode]").forEach(x => x.classList.toggle("active", x.dataset.mode === m));
    for (const v of ["terminal", "rerun", "forward", "health"]) $("mode-" + v).hidden = m !== v;
    $("mode-placeholder").hidden = !(m in PLACEHOLDER);
    $("placeholder-text").textContent = PLACEHOLDER[m] || "";
    if (m === "terminal") resizePlots();
    if (m === "rerun") refreshRuns();
    if (m === "health") { loadHealth(); loadOverview(); }
    if (m === "forward") loadFreezes().catch(err => { $("fz-active").textContent = `加载失败：${err.message}`; });
  }
  document.querySelectorAll("[data-mode]").forEach(b => b.onclick = () => setMode(b.dataset.mode));

  // ---- parameter inputs (tuning bar and rerun form share the field list)
  const FIELDS = [["entry", "入场 bp"], ["notional", "名义 $/腿"], ["window", "中枢窗口 s"], ["exit_bps", "出场 bp"],
                  ["stop_bps", "止损 bp"], ["max_hold", "最长持仓 s"], ["lag", "延迟 tick"], ["max_age_ms", "盘口时效 ms"]];
  function fieldsHtml(prefix, extra) {
    return FIELDS.concat(extra || []).map(([k, l]) =>
      `<label>${l}<input id="${prefix}-${k}" class="${k === "entry" && prefix === "rp" ? "wide" : ""}" inputmode="decimal"></label>`).join("");
  }
  $("tune-fields").innerHTML = fieldsHtml("tp");
  $("rerun-fields").innerHTML = fieldsHtml("rp", [["last", "最近 N 天(空=全部)"]]);
  function readFields(prefix, keys) {
    const out = {};
    for (const k of keys) { const v = $(`${prefix}-${k}`).value.trim(); if (v !== "") out[k] = v; }
    return out;
  }
  function fillFields(prefix, vals) { for (const k in vals) { const el = $(`${prefix}-${k}`); if (el) el.value = vals[k] == null ? "" : vals[k]; } }
  const runFormVals = p => ({ entry: p.entries.join(","), notional: p.notional, window: p.window, exit_bps: p.exit_bps,
                              stop_bps: p.stop_bps, max_hold: p.max_hold, lag: p.lag, max_age_ms: p.max_age_ms, last: "" });

  // ---- runs and the ranked list
  async function refreshRuns() {
    S.runs = await getJSON("/api/runs");
    const sel = $("run-select");
    sel.innerHTML = S.runs.map(r => `<option value="${esc(r.id)}">${esc(r.id)} · ${esc(r.days[0])}..${esc(r.days[r.days.length - 1])}</option>`).join("");
    if (S.run) sel.value = S.run.id;
    renderHistory();
  }

  function renderHistory() {
    $("run-history").innerHTML = !S.runs.length ? `<div class="muted" style="padding:10px">暂无。</div>` :
      `<table class="data-table"><thead><tr><th>Run</th><th>生成 UTC</th><th>天数</th><th>入场档位</th><th class="num">notional</th>
        <th class="num">window</th><th class="num">stop</th><th class="num">排行对数</th><th class="num">主档 $/天合计</th><th></th></tr></thead><tbody>
      ${S.runs.map(r => `<tr class="${S.run && S.run.id === r.id ? "selected" : ""}">
        <td class="mono">${esc(r.id)}</td><td class="mono">${esc(r.generated_at.slice(0, 19).replace("T", " "))}</td>
        <td class="mono">${esc(r.days[0])}..${esc(r.days[r.days.length - 1])} (${r.days.length})</td>
        <td class="mono">${esc(r.params.entries.join(","))}</td><td class="num">${r.params.notional}</td><td class="num">${r.params.window}</td>
        <td class="num">${r.params.stop_bps}</td><td class="num">${r.summary.pairs_ranked}</td>
        <td class="num ${cls(r.summary.total_usd_day)}">${sgn(r.summary.total_usd_day, 1)}</td>
        <td><button class="btn btn-sm" data-userun="${esc(r.id)}">设为排行数据源</button></td></tr>`).join("")}</tbody></table>`;
  }
  $("run-history").onclick = e => {
    const b = e.target.closest("[data-userun]");
    if (b) { setMode("terminal"); loadRun(b.dataset.userun); }
  };

  async function loadRuns() {
    await refreshRuns();
    if (!S.runs.length) {
      $("pair-list").innerHTML = `<div class="muted" style="padding:10px">没有回测结果。先运行：<br><code>tools/xbacktest.py --out logs/xviz/runs/&lt;id&gt;/result.json</code></div>`;
      return;
    }
    $("run-select").onchange = () => loadRun($("run-select").value);
    fillFields("rp", runFormVals(S.runs[0].params));
    await loadRun(S.runs[0].id);
  }

  async function loadRun(id) {
    S.run = await getJSON(`/api/runs/${encodeURIComponent(id)}`);
    S.rows = S.run.rows;
    $("run-select").value = id;
    renderHistory();
    $("primary-entry").textContent = `主入场档位 ≥${S.run.params.primary_entry}bp`;
    renderList();
    const rows = visibleRows();
    if (rows.length) select(rows[0].id);
  }

  function visibleRows() {
    const q = $("search").value.trim().toUpperCase(), hide = $("hide-small").checked;
    const match = r => !q || r.id.toUpperCase().includes(q) || r.symbol.toUpperCase().includes(q);
    if (S.master === "live") return S.live && S.live.pairs ? S.live.pairs.filter(match) : [];
    return S.rows.filter(r => (!hide || !r.small) && match(r));
  }

  const legDot = l => `<span class="dot st-${l.state}" title="${esc(l.id)}: ${l.state}${l.age_ms != null ? " · " + l.age_ms + " ms" : ""}"></span>`;
  function renderLiveList() {
    const rows = visibleRows();
    if (!S.live || S.live.status !== "ready") {
      $("list-count").textContent = "近实时热区预热中（warming_up）…";
      $("pair-list").innerHTML = "";
      return;
    }
    $("list-count").textContent = `${rows.length} 对 · 拍 ${utc(S.live.tick)} UTC · 按扣费净偏离排序 · 入场线 ≥${S.live.entry}bp · 无虚拟持仓`;
    $("pair-list").innerHTML = rows.map(r => `
      <div class="b-pair-item ${r.id === S.selected ? "active" : ""}" data-id="${esc(r.id)}">
        <div style="min-width:0">
          <div><b>${esc(r.symbol)}</b>${r.entry_ok ? ' <span class="badge badge-green">达入场</span>' : ""}</div>
          <div class="mono muted ids">${esc(r.a)}~${esc(r.b)}</div>
        </div>
        <div class="num small"><div>偏离 ${sgn(r.dev, 1)}</div><div class="${cls(r.net)}">净 ${sgn(r.net, 1)}bp</div><div>${r.legs.map(legDot).join("")}</div></div>
      </div>`).join("");
  }

  function renderList() {
    if (S.master === "live") return renderLiveList();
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
  document.querySelectorAll("[data-master]").forEach(b => b.onclick = () => {
    S.master = b.dataset.master;
    document.querySelectorAll("[data-master]").forEach(x => x.classList.toggle("active", x === b));
    renderList();
  });
  $("hide-small").onchange = renderList;

  document.addEventListener("keydown", e => {
    if ((e.key !== "ArrowUp" && e.key !== "ArrowDown") || $("mode-terminal").hidden || e.target.matches("select, input:not(#search)")) return;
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
    renderBooks();
    status(`计算 ${id} …`);
    clearTimeout(pending);
    pending = setTimeout(() => loadPair(id, {}), 120);   // holding ↑/↓ should not queue a replay per row
  }

  async function loadPair(id, tune, refresh) {
    const seq = ++S.seq;
    if (!refresh) $("tune-err").textContent = "";
    try {
      const q = new URLSearchParams(Object.assign({ run: S.run.id, pair: id }, tune));
      const det = await getJSON(`/api/pair?${q}`);
      if (seq !== S.seq) return;
      S.tune = tune;
      const prev = S.detail;
      S.detail = det;
      if (refresh && prev && prev.id === det.id && S.plots.length) return refreshDetail(prev);
      S.hl = null;
      renderDetail();
    } catch (err) {
      if (seq !== S.seq) return;
      status(`加载失败：${err.message}`);
      $("tune-err").textContent = err.message;
    }
  }

  $("tune").onsubmit = e => {
    e.preventDefault();
    if (S.selected) { status(`试算 ${S.selected} …`); loadPair(S.selected, readFields("tp", FIELDS.map(f => f[0]))); }
  };
  $("tune-reset").onclick = () => { if (S.selected) loadPair(S.selected, {}); };

  // ---- detail: KPIs, rounds, three panes
  function renderDetail() {
    const d = S.detail, k = d.kpi;
    $("detail-empty").hidden = true;
    $("detail-body").hidden = false;
    $("d-id").textContent = `${d.id} · ≥${d.entry}bp · 往返费 ${fmt(d.fee_rt, 2)}bp`;
    $("d-small").hidden = !k.small;
    $("d-funding").hidden = !k.funding_warn;
    $("d-status").textContent = `${d.days[0]}..${d.days[d.days.length - 1]} · ${d.series.t.length} 点`;
    if (!renderDetail.noPlots) fillFields("tp", d.params);   // a tick refresh must not clobber typing
    $("d-kpi").innerHTML = kpiTable(d.tuned ? [["当前试算", k], ["本 Run 参数（对照）", d.baseline.kpi]] : [["本 Run 参数", k]]) + `
      <div class="muted small">价差水平 ${fmt(d.stats.level, 2)} bp · 偏离 RMS ${fmt(d.stats.dev_std, 2)} bp · 吃单成本 ${fmt(d.stats.cross, 2)} bp${d.tuned ? " · 试算结果同为样本内，与对照行一起看，勿只挑高的一组" : ""}</div>`;
    renderRounds();
    renderBooks();
    if (!renderDetail.noPlots) buildPlots();
  }

  function kpiTable(rows) {   // rows: [[label, kpi]]; every value is from the API
    const exits = x => Object.entries(x.exits).map(([r, n]) => `${r} ${n}`).join(" / ") || "—";
    const cols = [
      ["$/天", x => sgn(x.usd_day, 2), x => cls(x.usd_day)], ["累计 $", x => sgn(x.usd, 2), x => cls(x.usd)],
      ["ex-best $", x => sgn(x.ex_best_usd, 2), x => cls(x.ex_best_usd)], ["ex-best $/天", x => sgn(x.ex_best_usd_day, 2), x => cls(x.ex_best_usd_day)],
      ["回合", x => String(x.rounds)], ["胜率", x => fmt(x.win_rate, 1) + "%"], ["最差 $", x => sgn(x.worst_usd, 2), x => cls(x.worst_usd)],
      ["均持仓 分", x => fmt(x.hold_min, 1), x => x.funding_warn ? "neg" : ""], ["有效时长 h", x => fmt(x.hours, 1)], ["出场", exits],
    ];
    const rowHtml = (label, x) => `<tr><td class="lbl">${label}</td>${cols.map(([, v, c]) => `<td class="num ${c ? c(x) : ""}">${esc(v(x))}</td>`).join("")}</tr>`;
    return `<table class="data-table cmp"><thead><tr><th></th>${cols.map(c => `<th class="num">${c[0]}</th>`).join("")}</tr></thead>
      <tbody>${rows.map(([l, x]) => rowHtml(l, x)).join("")}</tbody></table>`;
  }

  function refreshDetail(prev) {        // a new tick: same pair, keep zoom unless the whole range was shown
    const t0 = prev.series.t, x = S.plots[0].scales.x;
    const whole = x.min <= t0[0] && x.max >= t0[t0.length - 1];
    const keep = $("rounds").scrollTop;
    const hl = S.hl;
    renderDetail.noPlots = true;
    renderDetail();
    renderDetail.noPlots = false;
    S.hl = hl;
    $("rounds").scrollTop = keep;
    plotData(S.detail.series).forEach((d, i) => S.plots[i].setData(d, whole));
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

  // ---- uPlot panes: one chart view per page (研究台 uses S itself; 前向检验 has its own)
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
  const line = (label, stroke, width, extra) => Object.assign({ label, stroke, width, points: { show: false } }, extra || {});

  function plotData(s) {
    return [[s.t, s.mid, s.center, s.sell, s.buy], [s.t, s.band_hi, s.band_lo, s.dev, s.dev_sell, s.dev_buy], [s.t, s.cum_usd, s.pnl_bar]];
  }

  // V: { plots, hl, detail, ids: [pane1, pane2, pane3], readout, width, key, vline?: detail => ts }
  function chartView(V) {
    const sync = uPlot.sync(V.key);
    let syncing = false;
    function propagateX(u, key) {      // drag-zoom / dblclick on any pane moves all three
      if (key !== "x" || syncing) return;
      syncing = true;
      const { min, max } = u.scales.x;
      for (const o of V.plots) if (o !== u && (o.scales.x.min !== min || o.scales.x.max !== max)) o.setScale("x", { min, max });
      syncing = false;
    }

    function readout(u) {
      const i = u.cursor.idx, s = V.detail && V.detail.series;
      if (i == null || !s) return;
      $(V.readout).textContent = `${utc(s.t[i])} UTC   mid ${fmt(s.mid[i], 2)}   中枢 ${fmt(s.center[i], 2)}   偏离 ${sgn(s.dev[i], 2)}   ` +
        `阈值带 ±${fmt(s.band_hi[i], 2)}   sell ${fmt(s.sell[i], 2)}   buy ${fmt(s.buy[i], 2)}   累计 $${sgn(s.cum_usd[i], 2)}` +
        (s.pnl_bar[i] != null ? `   本回合 $${sgn(s.pnl_bar[i], 2)}` : "");
    }

    function vline(u) {
      const t = V.vline && V.detail ? V.vline(V.detail) : null;
      if (t == null || t < u.scales.x.min || t > u.scales.x.max) return;
      const ctx = u.ctx, x = Math.round(u.valToPos(t, "x", true));
      ctx.save();
      ctx.strokeStyle = "#0ea5e9"; ctx.lineWidth = 2 * devicePixelRatio;
      ctx.beginPath(); ctx.moveTo(x, u.bbox.top); ctx.lineTo(x, u.bbox.top + u.bbox.height); ctx.stroke();
      ctx.fillStyle = "#0369a1"; ctx.font = `${11 * devicePixelRatio}px sans-serif`;
      ctx.fillText("❄ freeze_ts", x + 4 * devicePixelRatio, u.bbox.top + 12 * devicePixelRatio);
      ctx.restore();
    }

    function drawMarkers(u) {
      zeroLine(u);
      vline(u);
      if (!S.layers.markers) return;
      const ctx = u.ctx, dpr = devicePixelRatio, { min, max } = u.scales.x;
      ctx.save(); clip(u, ctx);
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      for (const r of V.detail.rounds) {
        if (r.t_out < min || r.t_in > max) continue;
        const hl = r.idx === V.hl;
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
      vline(u);
      const ctx = u.ctx, dpr = devicePixelRatio, y0 = u.valToPos(0, "y", true), { min, max } = u.scales.x;
      ctx.save(); clip(u, ctx);
      for (const r of V.detail.rounds) {
        if (r.t_out < min || r.t_out > max) continue;
        const x = u.valToPos(r.t_out, "x", true), y = u.valToPos(r.pnl_usd, "y", true), w = (r.idx === V.hl ? 7 : 4) * dpr;
        ctx.fillStyle = r.pnl_usd >= 0 ? "rgba(22,163,74,.75)" : "rgba(220,38,38,.75)";
        ctx.fillRect(x - w / 2, Math.min(y, y0), w, Math.max(Math.abs(y0 - y), dpr));
      }
      ctx.restore();
    }

    const paneWidth = () => Math.max(320, $(V.width).clientWidth - 30);
    function opts(height, series, draw, extra) {
      return Object.assign({
        width: paneWidth(), height,
        tzDate: ts => uPlot.tzDate(new Date(ts * 1e3), "Etc/UTC"),
        legend: { show: false },
        cursor: { sync: { key: sync.key, setSeries: false }, drag: { x: true, y: false } },
        scales: { x: { time: true } },
        axes: [{ space: 110, values: (u, splits) => splits.map(t => utc(t).slice(5, 16)) }, { size: 60 }],
        series: [{}, ...series],
        hooks: { setScale: [propagateX], setCursor: [readout], draw: [draw] },
      }, extra || {});
    }

    function build() {
      V.plots.forEach(u => u.destroy());
      V.plots.length = 0;
      const L = S.layers, data = plotData(V.detail.series);
      const add = (el, o, d) => { $(el).innerHTML = ""; V.plots.push(new uPlot(o, d, $(el))); };
      add(V.ids[0], opts(180, [
        line("mid", "#2563eb", 1.5),
        line("中枢", "#d97706", 1.4, { dash: [4, 4] }),
        line("sell", "#0891b2", 1, { show: L.sellBuy }),
        line("buy", "#e11d48", 1, { show: L.sellBuy }),
      ], vline), data[0]);
      add(V.ids[1], opts(230, [
        line("阈值带+", "rgba(217,119,6,.55)", 1, { show: L.band }),
        line("阈值带−", "rgba(217,119,6,.55)", 1, { show: L.band }),
        line("偏离", "#111827", 1.6),
        line("dev_sell", "#0891b2", 1, { show: L.sellBuy }),
        line("dev_buy", "#e11d48", 1, { show: L.sellBuy }),
      ], drawMarkers, { bands: [{ series: [1, 2], fill: "rgba(217,119,6,.08)" }] }), data[1]);
      add(V.ids[2], opts(130, [
        line("累计$", "#16a34a", 1.7, { paths: uPlot.paths.stepped({ align: 1 }) }),
        { label: "回合$", paths: () => null, points: { show: false } },   // keeps bar heights inside the y range
      ], drawBars), data[2]);
    }

    function resize() { V.plots.forEach(u => u.setSize({ width: paneWidth(), height: u.height })); }
    return { build, resize };
  }

  const TV = chartView(Object.assign(S, { ids: ["p1", "p2", "p3"], readout: "readout", width: "detail", key: "xviz" }));
  function buildPlots() { TV.build(); }
  function resizePlots() { TV.resize(); }
  window.addEventListener("resize", resizePlots);

  // ---- bottom tabs
  document.querySelectorAll("[data-btab]").forEach(b => b.onclick = () => {
    document.querySelectorAll("[data-btab]").forEach(x => x.classList.toggle("active", x === b));
    $("rounds").hidden = b.dataset.btab !== "rounds";
    $("logs-pane").hidden = b.dataset.btab !== "logs";
    $("books-pane").hidden = b.dataset.btab !== "books";
  });

  // ---- full reruns: one job at a time, progress over SSE
  const JOB_BADGE = { running: "badge-blue", done: "badge-green", failed: "badge-red", cancelled: "badge-gray" };
  function renderJob() {
    const j = S.job;
    $("btab-job").innerHTML = j ? `<span class="badge ${JOB_BADGE[j.status]}">${j.status}</span>` : "";
    const html = !j ? `<div class="muted">暂无重跑任务。</div>` : `
      <div class="row"><b class="mono">${esc(j.id)}</b><span class="badge ${JOB_BADGE[j.status]}">${j.status}</span>
        <span class="muted small mono">${j.done}/${j.total || "?"} symbols · ${fmt(j.pct, 0)}%</span>
        ${j.status === "running" ? `<button class="btn btn-sm btn-danger" data-cancel="${esc(j.id)}">取消</button>` : ""}
        ${j.status === "done" ? `<button class="btn btn-sm btn-primary" data-userun="${esc(j.id)}">设为排行数据源</button>` : ""}</div>
      <div class="progress-track"><div class="progress-fill" style="width:${j.pct}%"></div></div>
      <div class="log-box">${j.lines.map(esc).join("\n")}</div>`;
    document.querySelectorAll(".job-view").forEach(v => {
      v.innerHTML = html;
      const box = v.querySelector(".log-box");
      if (box) box.scrollTop = box.scrollHeight;
    });
  }
  document.addEventListener("click", e => {
    const c = e.target.closest("[data-cancel]");
    if (c) fetch(`/api/runs/${encodeURIComponent(c.dataset.cancel)}`, { method: "DELETE" });
    const u = e.target.closest(".job-view [data-userun]");
    if (u) { setMode("terminal"); refreshRuns().then(() => loadRun(u.dataset.userun)); }
  });

  async function startRerun(body, errEl) {
    errEl.textContent = "";
    const r = await fetch("/api/runs", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!r.ok) { errEl.textContent = `${r.status} ${await r.text()}`; return false; }
    S.job = await r.json();
    renderJob();
    return true;
  }
  $("rerun-form").onsubmit = e => {
    e.preventDefault();
    startRerun(readFields("rp", FIELDS.map(f => f[0]).concat(["last"])), $("rerun-err"));
  };
  $("rerun-cancel").onclick = () => { if (S.job && S.job.status === "running") fetch(`/api/runs/${encodeURIComponent(S.job.id)}`, { method: "DELETE" }); };
  $("quick-rerun").onclick = async () => {
    if (!S.run) return;
    const v = runFormVals(S.run.params);
    delete v.last;
    if (await startRerun(v, $("tune-err"))) document.querySelector('[data-btab="logs"]').click();
  };

  function renderBooks() {
    const r = S.live && S.live.pairs && S.live.pairs.find(x => x.id === S.selected);
    if (!S.live || S.live.status !== "ready") { $("books-pane").innerHTML = `<div class="muted">近实时热区预热中（warming_up）…</div>`; return; }
    if (!r) { $("books-pane").innerHTML = `<div class="muted">${esc(S.selected || "")} 今日未在采集清单中。</div>`; return; }
    const leg = (l, name) => `<div><div class="muted">${name} · ${esc(l.id)} ${legDot(l)}${esc(l.state)}</div><div class="mono">
      <div>bid ${l.bid ?? "—"} / ask ${l.ask ?? "—"}</div><div>age ${l.age_ms ?? "—"} ms · ${utc(l.t)}</div></div></div>`;
    $("books-pane").innerHTML = `<div class="legs">${leg(r.legs[0], "A 腿")}${leg(r.legs[1], "B 腿")}
      <div><div class="muted">瞬时（${utc(r.t)} UTC）</div><div class="mono">
        <div>mid ${fmt(r.mid, 2)} · 中枢 ${fmt(r.center, 2)} · 偏离 ${sgn(r.dev, 2)} bp</div>
        <div>吃单成本 ${fmt(r.cross, 2)} · 往返费 ${fmt(r.fee_rt, 2)} bp</div>
        <div>扣费净偏离 <span class="${cls(r.net)}">${sgn(r.net, 2)}</span> bp ${r.entry_ok ? `<span class="badge badge-green">达 ≥${S.live.entry}bp 入场线（${r.side < 0 ? "卖A买B" : "买A卖B"}）</span>` : ""}</div>
      </div></div></div>`;
  }

  let refreshing = false;
  async function onLive(snap) {
    S.live = snap;
    const ready = snap.status === "ready";
    $("live-state").textContent = ready ? "" : "(预热中)";
    $("stall-bar").hidden = !(ready && snap.stalled);
    if (S.master === "live") renderList();
    renderBooks();
    if (ready && !$("mode-health").hidden && (!H.day || H.day === snap.day)) loadHealth();
    if (ready && S.detail && S.detail.days.includes(snap.day) && !refreshing) {
      refreshing = true;   // shortcut: refetches the whole pair each tick (~0.3 s, ~650 KB gz); send deltas if that ever matters
      try { await loadPair(S.selected, S.tune, true); } finally { refreshing = false; }
    }
  }

  function connectEvents() {
    const es = new EventSource("/api/events");
    es.onopen = () => { $("sse-dot").className = "dot ok"; $("sse-text").textContent = "SSE 已连接"; };
    es.onerror = () => { $("sse-dot").className = "dot bad"; $("sse-text").textContent = "SSE 断开，重连中"; };
    es.addEventListener("rerun", e => {
      const prev = S.job;
      S.job = JSON.parse(e.data);
      renderJob();
      if (S.job.status !== "running" && prev && prev.status === "running") refreshRuns();
    });
    es.addEventListener("live", e => onLive(JSON.parse(e.data)));
    es.addEventListener("rerun_line", e => {
      const d = JSON.parse(e.data);
      if (!S.job || S.job.id !== d.id) return;
      Object.assign(S.job, { status: d.status, done: d.done, total: d.total, pct: d.pct });
      S.job.lines.push(d.line);
      renderJob();
    });
  }
  connectEvents();
  renderJob();

  // ---- freeze → forward test
  $("freeze-btn").onclick = async () => {
    const d = S.detail;
    if (!d || !S.run) return;
    const keys = ["entry", "notional", "window", "exit_bps", "stop_bps", "max_hold", "lag", "max_age_ms"];
    const shown = keys.map(k => `${k}=${d.params[k]}`).join("  ");
    if (!confirm(`冻结 ${d.id} 的当前图上参数？\n\n${shown}\n\nfreeze_ts 由服务端取该配对最新已落盘 tick；冻结单不可编辑、不可删除，重冻会作废旧单。`)) return;
    const body = Object.assign({ run: S.run.id, pair: d.id }, Object.fromEntries(keys.map(k => [k, d.params[k]])));
    const r = await fetch("/api/freezes", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    if (!r.ok) { $("tune-err").textContent = `冻结失败：${r.status} ${await r.text()}`; return; }
    const f = await r.json();
    setMode("forward");
    openFreeze(f.id);
  };

  const FV = { plots: [], hl: null, detail: null, ids: ["f1", "f2", "f3"], readout: "f-readout", width: "fwd-detail",
               key: "xviz-fwd", vline: d => d.freeze_ts };
  const FVC = chartView(FV);
  window.addEventListener("resize", () => FVC.resize());

  async function loadFreezes() {
    const d = await getJSON("/api/freezes");
    const act = d.freezes.filter(f => f.status === "active"), sup = d.freezes.filter(f => f.status === "superseded");
    $("fz-count").textContent = `${act.length} 张 · 累计作废 ${d.superseded_total} 次`;
    $("fz-sup-count").textContent = `${sup.length} 张（默认折叠）`;
    $("fz-active").innerHTML = !act.length ? `<div class="muted" style="padding:10px">还没有冻结单：在研究台选中配对后点「❄ 冻结当前参数」。</div>` :
      `<table class="data-table"><thead><tr><th>回归配对</th><th>freeze_ts UTC</th><th>参数</th><th>前向进度（${d.target_hours}h 参考线）</th>
        <th class="num">前向 $/天</th><th class="num">前向回合</th><th class="num">前向 ex-best $/天</th><th class="num">冻结时样本内 $/天</th><th class="num">作废次数</th><th>提示</th></tr></thead><tbody>
      ${act.map(f => `<tr class="clickable" data-freeze="${esc(f.id)}">
        <td class="mono">${esc(f.pair)}</td><td class="mono">${utc(f.freeze_ts)}</td>
        <td class="mono small">≥${f.params.entry}bp · w${f.params.window} · stop${f.params.stop_bps}</td>
        <td style="min-width:180px"><div class="progress-track"><div class="progress-fill" style="width:${f.progress_pct}%"></div></div>
          <span class="small mono">${fmt(f.forward_hours, 1)} / ${d.target_hours}h（墙钟 ${fmt(f.elapsed_hours, 1)}h）</span></td>
        <td class="num ${cls(f.forward_kpi.usd_day)}">${sgn(f.forward_kpi.usd_day, 2)}</td><td class="num">${f.forward_kpi.rounds}</td>
        <td class="num ${cls(f.forward_kpi.ex_best_usd_day)}">${sgn(f.forward_kpi.ex_best_usd_day, 2)}</td>
        <td class="num ${cls(f.baseline.usd_day)}">${sgn(f.baseline.usd_day, 2)}</td><td class="num">${f.superseded_count}</td>
        <td>${f.fee_changed ? '<span class="badge badge-amber">费率已变，须作废重冻</span>' : ""}${f.forward_kpi.funding_warn ? ' <span class="badge badge-amber">资金费</span>' : ""}</td>
      </tr>`).join("")}</tbody></table>`;
    $("fz-sup").innerHTML = !sup.length ? `<div class="muted" style="padding:10px">无。</div>` :
      `<table class="data-table"><thead><tr><th>回归配对</th><th>freeze_ts UTC</th><th>参数</th><th class="num">冻结时样本内 $/天</th><th>作废于 UTC</th><th>被替代为</th></tr></thead><tbody>
      ${sup.map(f => `<tr class="clickable" data-freeze="${esc(f.id)}"><td class="mono">${esc(f.pair)}</td><td class="mono">${utc(f.freeze_ts)}</td>
        <td class="mono small">≥${f.params.entry}bp · w${f.params.window} · stop${f.params.stop_bps}</td>
        <td class="num">${sgn(f.baseline.usd_day, 2)}</td><td class="mono">${utc(f.superseded.at)}</td><td class="mono small">${esc(f.superseded.by)}</td></tr>`).join("")}</tbody></table>`;
  }
  $("mode-forward").addEventListener("click", e => { const tr = e.target.closest("[data-freeze]"); if (tr) openFreeze(tr.dataset.freeze); });

  async function openFreeze(id) {
    const f = await getJSON(`/api/freezes/${encodeURIComponent(id)}`);
    await loadFreezes();
    const fw = f.forward;
    $("fwd-detail").hidden = false;
    $("fd-title").textContent = `${f.pair} · ❄ ${utc(f.freeze_ts)} UTC · ${f.status} · 样本外前向（已累计 ${fmt(fw.forward_hours, 1)}h / ${f.target_hours}h）`;
    $("fd-fee").hidden = !f.fee_changed;
    $("fd-fee").textContent = f.fee_changed ? `费率已变，须作废重冻（冻结 ${fmt(f.fee_rt, 2)}bp → 现 ${fmt(f.fee_rt_now, 2)}bp）` : "";
    $("fd-funding").hidden = !fw.kpi.funding_warn;
    $("fd-kpi").innerHTML = kpiTable([["样本外前向", fw.kpi], ["冻结时样本内基线", f.baseline]]);
    FV.detail = fw;
    FV.hl = null;
    FVC.build();
    $("fwd-detail").scrollIntoView({ block: "start" });
  }

  // ---- collector health
  const H = { win: "all", day: null };
  const lv = l => l ? `<span class="lv lv-${l}" title="${l}"></span>` : "";
  const pct = (v, d = 2) => v == null ? "—" : v.toFixed(d) + "%";
  const HCOLS = [["行", r => r.rows], ["新鲜盘口率", r => lv(r.fresh_level) + pct(r.fresh_pct)], ["无盘口(-1)", r => r.neg1],
                 ["超龄 >5s", r => r.stale], ["单边空", r => r.one_sided], ["深度不足 $2000", r => `${r.shallow} (${pct(r.shallow_pct)})`],
                 ["p50", r => r.p50 ?? "—"], ["p95", r => lv(r.p95_level) + (r.p95 ?? "—")], ["p99", r => r.p99 ?? "—"], ["max", r => r.max ?? "—"],
                 ["断流次数", r => r.outages], ["最长断流 s", r => r.longest_outage_s]];
  const htable = (rows, first) => !rows.length ? `<div class="muted" style="padding:10px">无。</div>` :
    `<table class="data-table"><thead><tr>${first.map(f => `<th>${f[0]}</th>`).join("")}${HCOLS.map(c => `<th class="num">${c[0]}</th>`).join("")}</tr></thead>
     <tbody>${rows.map(r => `<tr>${first.map(f => `<td class="mono">${esc(f[1](r))}</td>`).join("")}${HCOLS.map(c => `<td class="num">${c[1](r)}</td>`).join("")}</tr>`).join("")}</tbody></table>`;

  async function loadHealth() {
    const q = new URLSearchParams({ window: H.win });
    if (H.day) q.set("day", H.day);
    let d;
    try { d = await getJSON(`/api/health?${q}`); } catch (err) { $("h-src").textContent = `加载失败：${err.message}`; return; }
    const sel = $("h-day");
    sel.innerHTML = d.days.slice().reverse().map(x => `<option value="${esc(x)}">${esc(x)}${x === d.today ? "（今日）" : ""}</option>`).join("");
    sel.value = H.day || d.today;
    const today = !H.day || H.day === d.today;
    document.querySelectorAll("[data-hwin]").forEach(b => { b.disabled = !today; b.classList.toggle("active", b.dataset.hwin === (today ? H.win : "all")); });
    const s = d.summary;
    if (s.status === "warming_up") { $("h-src").textContent = "今日热区预热中（warming_up）…"; return; }
    $("h-src").textContent = `${s.day} · ${s.window === "1h" ? "最近 1 小时" : "全日"} · 来源 ${s.source}`;
    $("h-collector").innerHTML = `<span>${lv(s.uptime_level)}采集在线率 <b class="mono">${pct(s.uptime_pct)}</b>
      <span class="muted mono">（${s.ticks} / ${s.expected} 拍）</span></span>
      <span>${lv(s.gap_level)}采集器断档 <b class="mono">${s.gaps.length}</b> 次</span><span class="muted">市场 ${s.markets}</span>`;
    const T = s.thresholds;
    $("h-legend").innerHTML = `阈值（后端常量）：采集在线率 ${lv("green")}≥${T.uptime_pct.green}% ${lv("yellow")}${T.uptime_pct.red}–${T.uptime_pct.green}% ${lv("red")}&lt;${T.uptime_pct.red}% ·
      新鲜盘口率 ${lv("green")}≥${T.fresh_pct.green}% ${lv("yellow")}${T.fresh_pct.red}–${T.fresh_pct.green}% ${lv("red")}&lt;${T.fresh_pct.red}% ·
      断档 ${lv("green")}&lt;${T.gap_s.green / 60} 分 ${lv("yellow")}${T.gap_s.green / 60}–${T.gap_s.red / 60} 分 ${lv("red")}≥${T.gap_s.red / 60} 分 ·
      age p95 ${lv("green")}&lt;${T.age_p95_ms.green} ms ${lv("yellow")}${T.age_p95_ms.green}–${T.age_p95_ms.red} ms ${lv("red")}≥${T.age_p95_ms.red} ms ·
      分位数只算 age_ms ≥ 0，-1 单列`;
    $("h-venues").innerHTML = htable(s.venues, [["场所", r => r.venue], ["市场数", r => r.markets]]);
    $("h-anom-count").textContent = `${s.anomalies.length} 个（新鲜率或 p95 非绿、有断流或深度不足）`;
    $("h-anoms").innerHTML = htable(s.anomalies, [["市场", r => r.id]]);
    $("h-gaps").innerHTML = !s.gaps.length ? `<div class="muted" style="padding:10px">无。</div>` :
      `<table class="data-table"><thead><tr><th>起 UTC</th><th>止 UTC</th><th class="num">时长 s</th><th></th></tr></thead><tbody>
      ${s.gaps.map(g => `<tr><td class="mono">${utc(g.start)}</td><td class="mono">${utc(g.end)}</td><td class="num">${g.dur_s}</td><td>${lv(g.level)}</td></tr>`).join("")}</tbody></table>`;
    $("h-notes").textContent = s.notes.join(" ");
  }

  async function loadOverview() {
    $("h-overview").innerHTML = `<span class="muted">计算中…</span>`;
    const days = await getJSON("/api/health/overview");
    $("h-overview").innerHTML = days.map(o => `<div class="ov-day ov-${o.uptime_level} ${o.day === H.day ? "sel" : ""}" data-hday="${esc(o.day)}">
      <div class="mono"><b>${esc(o.day.slice(5))}</b></div><div class="mono">${pct(o.uptime_pct, 1)}</div><div class="muted">${o.markets} 市 · 断档 ${o.gaps}</div></div>`).join("");
  }
  document.querySelectorAll("[data-hwin]").forEach(b => b.onclick = () => { H.win = b.dataset.hwin; loadHealth(); });
  $("h-day").onchange = () => { H.day = $("h-day").value; H.win = "all"; loadHealth(); };
  $("h-overview").onclick = e => { const el = e.target.closest("[data-hday]"); if (el) { H.day = el.dataset.hday; H.win = "all"; loadHealth(); loadOverview(); } };

  window.xviz = S;
  S.FV = FV;   // for the console and browser checks
  loadRuns().catch(err => status(`加载失败：${err.message}`));
})();
