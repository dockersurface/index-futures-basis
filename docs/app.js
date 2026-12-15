(() => {
  "use strict";

  const STATE = {
    payload: null,
    activeTab: "intraday", // 'intraday' | 'daily'
    activeSpot: "000300", // 默认聚焦沪深300（若不存在取第一个）
    quadMode: false, // false = 单指数聚焦, true = 四图同屏
    dailyMode: "table", // 'table' | 'bar' | 'line'
    rolling: 1,
    resample: 1,
    scope: "all", // 'all' | 'latest'
    showZero: true,
    theme: "light",
    selected: {}, // { spot_code: Set<string> }
    focusChart: null,
    quadCharts: {},
    dailyCharts: {},
  };

  function getPalette() {
    const cs = getComputedStyle(document.documentElement);
    return {
      curves: [
        cs.getPropertyValue("--c-near").trim() || "#2563eb",
        cs.getPropertyValue("--c-next").trim() || "#d97706",
        cs.getPropertyValue("--c-quarter").trim() || "#0d9488",
      ],
      ink: cs.getPropertyValue("--ink").trim(),
      ink2: cs.getPropertyValue("--ink-2").trim(),
      ink3: cs.getPropertyValue("--ink-3").trim(),
      border: cs.getPropertyValue("--border").trim(),
      surface: cs.getPropertyValue("--surface").trim(),
      pos: cs.getPropertyValue("--pos").trim(),
      neg: cs.getPropertyValue("--neg").trim(),
    };
  }

  function fmtSigned(v) {
    if (v === null || v === undefined || Number.isNaN(v)) return "—";
    const n = Number(v);
    return `${n >= 0 ? "+" : ""}${n.toFixed(2)}`;
  }

  function valCls(v) {
    if (v === null || v === undefined || Number.isNaN(v)) return "";
    return Number(v) >= 0 ? "pos" : "neg";
  }

  function getActiveGroup() {
    const groups = STATE.payload?.groups || [];
    return groups.find((g) => g.spot_code === STATE.activeSpot) || groups[0] || null;
  }

  function processPoints(points, rolling, resample, allowed) {
    if (!Array.isArray(points) || points.length === 0) return [];
    const filtered = allowed ? points.filter((p) => allowed.has(p[0].slice(0, 10))) : points;
    if (filtered.length === 0) return [];

    const smoothed = [];
    let sum = 0;
    const w = Math.max(1, rolling);
    for (let i = 0; i < filtered.length; i++) {
      const [ts, spot, fut, rawBasis] = filtered[i];
      sum += rawBasis;
      if (i >= w) sum -= filtered[i - w][3];
      if (i >= w - 1) {
        smoothed.push({ ts, spot, fut, basis: Number((sum / w).toFixed(2)) });
      }
    }
    if (resample <= 1) return smoothed;

    const buckets = new Map();
    for (const r of smoothed) {
      const datePart = r.ts.slice(0, 10);
      const hh = r.ts.slice(11, 13);
      const mm = Math.floor(parseInt(r.ts.slice(14, 16), 10) / resample) * resample;
      const key = `${datePart} ${hh}:${String(mm).padStart(2, "0")}`;
      if (!buckets.has(key)) buckets.set(key, { ...r, bucketKey: key });
    }
    return Array.from(buckets.values());
  }

  function getAllowedDates() {
    const dates = STATE.payload?.trading_dates || [];
    if (!dates.length) return null;
    return STATE.scope === "latest" ? new Set([dates[dates.length - 1]]) : new Set(dates);
  }

  function renderHeader() {
    const p = STATE.payload;
    const timeEl = document.getElementById("meta-time");
    const sampleEl = document.getElementById("sample-tag");
    const footerDates = document.getElementById("footer-dates");

    timeEl.textContent = p.updated_at ? `更新 ${p.updated_at.slice(5, 16)}` : "";
    sampleEl.classList.toggle("hidden", !p.is_sample);
    footerDates.textContent = `最近 ${(p.trading_dates || []).length} 个交易日日线 ${(p.trading_dates || []).join(" / ")} · 基准月 ${p.input_month || "-"}`;
  }

  function renderIndexTabs() {
    const container = document.getElementById("index-tabs");
    const groups = STATE.payload?.groups || [];

    container.innerHTML = groups
      .map((g) => {
        const near = g.contracts[0];
        const basis = g.series?.[near]?.latest_basis;
        const active = !STATE.quadMode && g.spot_code === STATE.activeSpot;
        return `
          <button type="button" role="tab" aria-selected="${active}" data-spot="${g.spot_code}" class="index-tab ${active ? "active" : ""}">
            <span class="index-tab-left">
              <span class="index-tab-name">${g.name} <span class="mono muted">${g.prefix}</span></span>
            <span class="index-tab-spot mono" title="日线收盘 / Fuyao 最新快照">${g.latest_spot != null ? Number(g.latest_spot).toFixed(2) : "—"} / ${g.latest_spot_snapshot != null ? Number(g.latest_spot_snapshot).toFixed(2) : "—"}</span>
            </span>
            <span class="index-tab-basis mono ${valCls(basis)}">${fmtSigned(basis)}</span>
          </button>
        `;
      })
      .join("");

    container.querySelectorAll(".index-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        STATE.activeSpot = btn.dataset.spot;
        if (STATE.quadMode) {
          STATE.quadMode = false;
          syncQuadModeUI();
        }
        renderIndexTabs();
        renderFocusStage();
      });
    });
  }

  function buildIntradayOption(grp, compact = false) {
    const palette = getPalette();
    const allowed = getAllowedDates();
    const sel = STATE.selected[grp.spot_code] || new Set(grp.contracts);

    const perContract = new Map();
    const tSet = new Set();
    for (const c of grp.contracts) {
      if (!sel.has(c)) continue;
      const rows = processPoints(grp.series?.[c]?.points || [], STATE.rolling, STATE.resample, allowed);
      const byT = new Map();
      for (const r of rows) {
        const k = r.bucketKey || r.ts;
        byT.set(k, r);
        tSet.add(k);
      }
      perContract.set(c, { rows, byT });
    }

    const timeline = Array.from(tSet).sort();
    const dayBreaks = [];
    for (let i = 1; i < timeline.length; i++) {
      if (timeline[i].slice(0, 10) !== timeline[i - 1].slice(0, 10)) {
        dayBreaks.push({ xAxis: i, label: timeline[i].slice(5, 10) });
      }
    }

    const series = [];
    let first = true;
    grp.contracts.forEach((c, idx) => {
      if (!sel.has(c)) return;
      const color = palette.curves[idx % 3];
      const role = grp.contract_labels?.[c] || "";
      const info = perContract.get(c);
      const data = timeline.map((t) => info?.byT.get(t)?.basis ?? null);

      const markLines = [];
      if (first && STATE.showZero) {
        markLines.push({
          yAxis: 0,
          lineStyle: { color: palette.ink3, type: "dashed", width: 1.1 },
          label: { show: false },
        });
      }
      if (first && dayBreaks.length) {
        for (const brk of dayBreaks) {
          markLines.push({
            xAxis: brk.xAxis,
            lineStyle: { color: palette.border, type: "dashed", width: 1 },
            label: {
              show: true,
              formatter: brk.label,
              position: "insideStartTop",
              color: palette.ink3,
              fontSize: 11,
              fontFamily: "JetBrains Mono, monospace",
            },
          });
        }
      }

      series.push({
        name: `${c} ${role}`,
        type: "line",
        data,
        connectNulls: true,
        showSymbol: false,
        symbol: "circle",
        symbolSize: 5,
        lineStyle: { width: 2, color },
        itemStyle: { color },
        emphasis: { focus: "series" },
        markLine: markLines.length
          ? { silent: true, symbol: ["none", "none"], animation: false, data: markLines }
          : undefined,
      });
      first = false;
    });

    return {
      animation: false,
      grid: {
        top: 14,
        right: 16,
        bottom: 28,
        left: compact ? 44 : 50,
      },
      tooltip: {
        trigger: "axis",
        backgroundColor: palette.surface,
        borderColor: palette.border,
        borderWidth: 1,
        textStyle: {
          color: palette.ink,
          fontSize: 12,
          fontFamily: "JetBrains Mono, Noto Sans SC, monospace",
        },
        axisPointer: {
          type: "line",
          lineStyle: { color: palette.ink3, width: 1, type: "dashed" },
        },
        formatter(params) {
          if (!Array.isArray(params) || !params.length) return "";
          const tKey = timeline[params[0].dataIndex] || "";
          let spotVal = null;
          const rows = params.map((p) => {
            const c = p.seriesName.split(" ")[0];
            const item = perContract.get(c)?.byT.get(tKey);
            if (item && spotVal === null) spotVal = item.spot;
            const col = p.value >= 0 ? palette.pos : palette.neg;
            return `
              <div style="display:flex;justify-content:space-between;gap:16px;margin-top:3px;">
                <span>${p.marker}${p.seriesName}</span>
                <strong style="color:${col}">${fmtSigned(p.value)}</strong>
              </div>
            `;
          });
          const sp = spotVal !== null ? `<span style="opacity:.65;margin-left:10px;">现货 ${spotVal.toFixed(2)}</span>` : "";
          return `
            <div style="min-width:190px;">
              <div style="font-weight:600;padding-bottom:4px;margin-bottom:4px;border-bottom:1px solid ${palette.border};">
                ${tKey.slice(5)}${sp}
              </div>
              ${rows.join("")}
            </div>
          `;
        },
      },
      xAxis: {
        type: "category",
        data: timeline.map((t) => t.slice(5)),
        boundaryGap: false,
        axisLine: { lineStyle: { color: palette.border } },
        axisTick: { show: false },
        axisLabel: {
          color: palette.ink3,
          fontSize: 11,
          fontFamily: "JetBrains Mono, monospace",
          hideOverlap: true,
        },
      },
      yAxis: {
        type: "value",
        scale: true,
        axisLine: { show: false },
        axisTick: { show: false },
        splitLine: { lineStyle: { color: palette.border, type: "dashed" } },
        axisLabel: {
          color: palette.ink3,
          fontSize: 11,
          fontFamily: "JetBrains Mono, monospace",
          formatter: (v) => (v > 0 ? `+${v}` : `${v}`),
        },
      },
      dataZoom: [{ type: "inside", xAxisIndex: 0, filterMode: "none" }],
      series,
    };
  }

  function renderContractPills(container, grp, onToggle) {
    const palette = getPalette();
    const sel = STATE.selected[grp.spot_code];
    container.innerHTML = grp.contracts
      .map((c, idx) => {
        const active = sel.has(c);
        const color = palette.curves[idx % 3];
        const role = grp.contract_labels?.[c] || "";
        const val = grp.series?.[c]?.latest_basis;
        return `
          <button type="button" data-contract="${c}" class="contract-pill ${active ? "" : "inactive"}" aria-pressed="${active}">
            <span class="dot" style="background:${color}"></span>
            <span>${c}</span>
            <span class="role">${role}</span>
            <span class="val ${valCls(val)}">${fmtSigned(val)}</span>
          </button>
        `;
      })
      .join("");

    container.querySelectorAll(".contract-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const c = btn.dataset.contract;
        if (sel.has(c)) {
          if (sel.size <= 1) return;
          sel.delete(c);
        } else {
          sel.add(c);
        }
        onToggle();
      });
    });
  }

  function renderFocusStage() {
    const grp = getActiveGroup();
    if (!grp) return;

    document.getElementById("focus-title").textContent = `${grp.name}（${grp.prefix}）`;
    document.getElementById("focus-spot").textContent =
      `${grp.spot_code} · 现货 ${grp.latest_spot != null ? Number(grp.latest_spot).toFixed(2) : "—"}`;

    renderContractPills(document.getElementById("focus-chips"), grp, () => {
      renderFocusStage();
    });

    const chartEl = document.getElementById("focus-chart");
    if (!STATE.focusChart) {
      STATE.focusChart = echarts.init(chartEl, null, { renderer: "canvas" });
      STATE.focusChart.getZr().on("dblclick", () => {
        STATE.focusChart.dispatchAction({ type: "dataZoom", start: 0, end: 100 });
      });
    }
    STATE.focusChart.setOption(buildIntradayOption(grp, false), true);
    STATE.focusChart.resize();

    // 渲染该指数的近 5 日 15:00 速览表
    renderSingleGroupDailyTable(grp);
  }

  function renderSingleGroupDailyTable(grp) {
    const card = document.getElementById("focus-mini-daily");
    const table = document.getElementById("focus-daily-table");
    const d1500 = grp.daily_1500;
    const dates = d1500?.dates || [];
    if (!dates.length) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");

    const headCols = dates.map((d) => `<th class="mono">${d.slice(5)}</th>`).join("");
    const rows = grp.contracts
      .map((c) => {
        const entries = d1500.contracts?.[c] || [];
        const byDate = new Map(entries.map((e) => [e.date, e]));
        const role = grp.contract_labels?.[c] || "";
        const cells = dates
          .map((d) => {
            const item = byDate.get(d);
            return item
              ? `<td class="table-val ${valCls(item.basis)}">${fmtSigned(item.basis)}</td>`
              : `<td class="mono muted">—</td>`;
          })
          .join("");
        const d5 = entries.length >= 2 ? entries[entries.length - 1].basis - entries[0].basis : null;
        return `
          <tr>
            <td class="mono">${c} <span class="muted" style="font-family:var(--font-sans);font-size:12px;">${role}</span></td>
            ${cells}
            <td class="table-val ${valCls(d5)}">${fmtSigned(d5)}</td>
          </tr>
        `;
      })
      .join("");

    table.innerHTML = `
      <thead>
        <tr>
          <th>合约</th>
          ${headCols}
          <th>5 日变动</th>
        </tr>
      </thead>
      <tbody>${rows}</tbody>
    `;
  }

  function renderQuadStage() {
    const container = document.getElementById("quad-stage");
    const groups = STATE.payload?.groups || [];
    Object.values(STATE.quadCharts).forEach((ch) => ch.dispose());
    STATE.quadCharts = {};
    container.innerHTML = "";

    for (const grp of groups) {
      const card = document.createElement("article");
      card.className = "quad-card";
      card.innerHTML = `
        <div class="quad-head">
          <h3>${grp.name} <span class="mono muted">${grp.prefix} · ${grp.latest_spot != null ? Number(grp.latest_spot).toFixed(2) : "—"}</span></h3>
          <div class="contract-pills" id="quad-pills-${grp.spot_code}"></div>
        </div>
        <div class="quad-chart" id="quad-chart-${grp.spot_code}"></div>
      `;
      container.appendChild(card);

      const ch = echarts.init(document.getElementById(`quad-chart-${grp.spot_code}`), null, { renderer: "canvas" });
      ch.getZr().on("dblclick", () => ch.dispatchAction({ type: "dataZoom", start: 0, end: 100 }));
      STATE.quadCharts[grp.spot_code] = ch;

      const refreshOne = () => {
        renderContractPills(document.getElementById(`quad-pills-${grp.spot_code}`), grp, refreshOne);
        ch.setOption(buildIntradayOption(grp, true), true);
      };
      refreshOne();
    }
  }

  function syncQuadModeUI() {
    const btn = document.getElementById("btn-grid-mode");
    const focusEl = document.getElementById("focus-stage");
    const quadEl = document.getElementById("quad-stage");
    btn.classList.toggle("active", STATE.quadMode);
    btn.textContent = STATE.quadMode ? "单图聚焦" : "四图同屏";
    focusEl.classList.toggle("hidden", STATE.quadMode);
    quadEl.classList.toggle("hidden", !STATE.quadMode);
  }

  function renderDailyView() {
    const groups = STATE.payload?.groups || [];
    const dates = groups[0]?.daily_1500?.dates || [];
    const rangeEl = document.getElementById("daily-range");
    if (rangeEl) {
      rangeEl.textContent = dates.length ? `${dates[0]} ~ ${dates[dates.length - 1]}` : "";
    }

    const tablePanel = document.getElementById("daily-table-panel");
    const chartsPanel = document.getElementById("daily-charts-panel");
    const isTable = STATE.dailyMode === "table";
    tablePanel.classList.toggle("hidden", !isTable);
    chartsPanel.classList.toggle("hidden", isTable);

    if (isTable) {
      renderDailyFullTable();
    } else {
      renderDailyCharts(STATE.dailyMode);
    }
  }

  function renderDailyFullTable() {
    const table = document.getElementById("daily-full-table");
    const groups = STATE.payload?.groups || [];
    const dateSet = new Set();
    for (const g of groups) {
      for (const d of g.daily_1500?.dates || []) dateSet.add(d);
    }
    const dates = Array.from(dateSet).sort();
    if (!dates.length) {
      table.innerHTML = "";
      return;
    }

    const headCols = dates.map((d) => `<th class="mono">${d.slice(5)} 15:00</th>`).join("");
    let body = "";

    groups.forEach((grp, gIdx) => {
      grp.contracts.forEach((c, cIdx) => {
        const entries = grp.daily_1500?.contracts?.[c] || [];
        const byDate = new Map(entries.map((e) => [e.date, e]));
        const role = grp.contract_labels?.[c] || "";
        const cells = dates
          .map((d) => {
            const item = byDate.get(d);
            return item
              ? `<td class="table-val ${valCls(item.basis)}">${fmtSigned(item.basis)}</td>`
              : `<td class="mono muted">—</td>`;
          })
          .join("");
        const d5 = entries.length >= 2 ? entries[entries.length - 1].basis - entries[0].basis : null;
        body += `
          <tr class="${cIdx === 0 && gIdx > 0 ? "group-sep" : ""}">
            <td>${cIdx === 0 ? `<strong>${grp.name}</strong> <span class="mono muted">${grp.prefix}</span>` : ""}</td>
            <td class="mono">${c} <span class="muted" style="font-family:var(--font-sans);font-size:12px;">${role}</span></td>
            ${cells}
            <td class="table-val ${valCls(d5)}">${fmtSigned(d5)}</td>
          </tr>
        `;
      });
    });

    table.innerHTML = `
      <thead>
        <tr>
          <th>指数</th>
          <th>合约</th>
          ${headCols}
          <th>5 日变动</th>
        </tr>
      </thead>
      <tbody>${body}</tbody>
    `;
  }

  function renderDailyCharts(type) {
    const container = document.getElementById("daily-charts-panel");
    const groups = STATE.payload?.groups || [];
    const palette = getPalette();

    Object.values(STATE.dailyCharts).forEach((ch) => ch.dispose());
    STATE.dailyCharts = {};
    container.innerHTML = "";

    for (const grp of groups) {
      const d1500 = grp.daily_1500;
      if (!d1500 || !(d1500.dates || []).length) continue;

      const card = document.createElement("article");
      card.className = "quad-card";
      card.innerHTML = `
        <div class="quad-head">
          <h3>${grp.name} <span class="mono muted">${grp.prefix} · 15:00 收盘</span></h3>
        </div>
        <div class="quad-chart" id="daily-ch-${grp.spot_code}"></div>
      `;
      container.appendChild(card);

      const ch = echarts.init(document.getElementById(`daily-ch-${grp.spot_code}`), null, { renderer: "canvas" });
      STATE.dailyCharts[grp.spot_code] = ch;

      const dates = d1500.dates;
      const series = grp.contracts.map((c, idx) => {
        const color = palette.curves[idx % 3];
        const role = grp.contract_labels?.[c] || "";
        const byDate = new Map((d1500.contracts?.[c] || []).map((e) => [e.date, e]));
        const s = {
          name: `${c} ${role}`,
          type,
          data: dates.map((d) => byDate.get(d)?.basis ?? null),
          itemStyle: { color, borderRadius: type === "bar" ? [3, 3, 0, 0] : 0 },
        };
        if (type === "bar") {
          s.barMaxWidth = 18;
          s.barGap = "18%";
        } else {
          s.lineStyle = { width: 2.2, color };
          s.symbol = "circle";
          s.symbolSize = 6;
        }
        if (idx === 0) {
          s.markLine = {
            silent: true,
            symbol: ["none", "none"],
            animation: false,
            data: [{ yAxis: 0, lineStyle: { color: palette.ink3, type: "dashed", width: 1.1 }, label: { show: false } }],
          };
        }
        return s;
      });

      ch.setOption({
        animation: false,
        legend: {
          top: 0,
          right: 0,
          itemWidth: 10,
          itemHeight: 8,
          textStyle: { color: palette.ink2, fontSize: 11, fontFamily: "JetBrains Mono, Noto Sans SC, monospace" },
        },
        grid: { top: 28, right: 14, bottom: 26, left: 46 },
        tooltip: {
          trigger: "axis",
          axisPointer: { type: type === "bar" ? "shadow" : "line" },
          backgroundColor: palette.surface,
          borderColor: palette.border,
          borderWidth: 1,
          textStyle: { color: palette.ink, fontSize: 12, fontFamily: "JetBrains Mono, Noto Sans SC, monospace" },
          formatter(params) {
            if (!Array.isArray(params) || !params.length) return "";
            const dStr = dates[params[0].dataIndex];
            const sp = d1500.spot?.[dStr];
            const rows = params.map((p) => {
              const col = p.value >= 0 ? palette.pos : palette.neg;
              return `
                <div style="display:flex;justify-content:space-between;gap:14px;margin-top:3px;">
                  <span>${p.marker}${p.seriesName}</span>
                  <strong style="color:${col}">${fmtSigned(p.value)}</strong>
                </div>
              `;
            });
            return `
              <div style="min-width:190px;">
                <div style="font-weight:600;padding-bottom:4px;margin-bottom:4px;border-bottom:1px solid ${palette.border};">
                  ${dStr} 15:00 ${sp != null ? `<span style="opacity:.65;margin-left:8px;">现货 ${Number(sp).toFixed(2)}</span>` : ""}
                </div>
                ${rows.join("")}
              </div>
            `;
          },
        },
        xAxis: {
          type: "category",
          data: dates.map((d) => d.slice(5)),
          axisLine: { lineStyle: { color: palette.border } },
          axisTick: { show: false },
          axisLabel: { color: palette.ink3, fontSize: 11, fontFamily: "JetBrains Mono, monospace" },
        },
        yAxis: {
          type: "value",
          scale: type === "line",
          axisLine: { show: false },
          axisTick: { show: false },
          splitLine: { lineStyle: { color: palette.border, type: "dashed" } },
          axisLabel: {
            color: palette.ink3,
            fontSize: 11,
            fontFamily: "JetBrains Mono, monospace",
            formatter: (v) => (v > 0 ? `+${v}` : `${v}`),
          },
        },
        series,
      });
    }
  }

  function switchTab(tab) {
    STATE.activeTab = tab;
    document.querySelectorAll("#main-tabs button").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tab);
    });
    document.getElementById("view-intraday").classList.toggle("hidden", tab !== "intraday");
    document.getElementById("view-daily").classList.toggle("hidden", tab !== "daily");

    if (!STATE.payload) return;
    if (tab === "intraday") {
      if (STATE.quadMode) renderQuadStage();
      else renderFocusStage();
    } else {
      renderDailyView();
    }
  }

  function renderCurrentView() {
    if (!STATE.payload) return;
    renderHeader();
    renderIndexTabs();
    syncQuadModeUI();
    if (STATE.activeTab === "intraday") {
      if (STATE.quadMode) renderQuadStage();
      else renderFocusStage();
    } else {
      renderDailyView();
    }
  }

  function applyTheme(theme) {
    STATE.theme = theme;
    document.documentElement.setAttribute("data-theme", theme);
    const btn = document.getElementById("btn-theme");
    if (btn) btn.textContent = theme === "dark" ? "浅色" : "深色";
    try {
      localStorage.setItem("basis_theme", theme);
    } catch (_) {}
    if (STATE.payload) renderCurrentView();
  }

  function bindEvents() {
    document.querySelectorAll("#main-tabs button").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    document.getElementById("btn-jump-daily")?.addEventListener("click", () => switchTab("daily"));

    document.getElementById("btn-grid-mode")?.addEventListener("click", () => {
      STATE.quadMode = !STATE.quadMode;
      syncQuadModeUI();
      renderIndexTabs();
      if (STATE.quadMode) renderQuadStage();
      else renderFocusStage();
    });

    document.getElementById("sel-scope")?.addEventListener("change", (e) => {
      STATE.scope = e.target.value;
      renderCurrentView();
    });
    document.getElementById("sel-rolling")?.addEventListener("change", (e) => {
      STATE.rolling = parseInt(e.target.value, 10);
      renderCurrentView();
    });
    document.getElementById("sel-resample")?.addEventListener("change", (e) => {
      STATE.resample = parseInt(e.target.value, 10);
      renderCurrentView();
    });
    document.getElementById("chk-zero")?.addEventListener("change", (e) => {
      STATE.showZero = e.target.checked;
      renderCurrentView();
    });

    document.getElementById("btn-reset-zoom")?.addEventListener("click", () => {
      if (STATE.focusChart) STATE.focusChart.dispatchAction({ type: "dataZoom", start: 0, end: 100 });
      Object.values(STATE.quadCharts).forEach((ch) => ch.dispatchAction({ type: "dataZoom", start: 0, end: 100 }));
    });

    document.querySelectorAll("#daily-mode-tabs button").forEach((btn) => {
      btn.addEventListener("click", () => {
        STATE.dailyMode = btn.dataset.mode;
        document.querySelectorAll("#daily-mode-tabs button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        renderDailyView();
      });
    });

    document.getElementById("btn-theme")?.addEventListener("click", () => {
      applyTheme(STATE.theme === "dark" ? "light" : "dark");
    });

    document.getElementById("btn-refresh")?.addEventListener("click", () => loadData(true));

    window.addEventListener("resize", () => {
      if (STATE.focusChart) STATE.focusChart.resize();
      Object.values(STATE.quadCharts).forEach((ch) => ch.resize());
      Object.values(STATE.dailyCharts).forEach((ch) => ch.resize());
    });
  }

  async function loadData(forceFetch = false) {
    const errEl = document.getElementById("error-banner");
    const refreshBtn = document.getElementById("btn-refresh");
    errEl.classList.add("hidden");
    if (refreshBtn) {
      refreshBtn.disabled = true;
      refreshBtn.textContent = "加载中…";
    }

    try {
      let data;
      if (!forceFetch && window.__INLINE_BASIS_DATA__) {
        data = window.__INLINE_BASIS_DATA__;
      } else {
        const res = await fetch(`data/basis.json?t=${Date.now()}`, { cache: "no-store" });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        data = await res.json();
      }

      STATE.payload = data;
      for (const g of data.groups || []) {
        if (!STATE.selected[g.spot_code]) {
          STATE.selected[g.spot_code] = new Set(g.contracts);
        }
      }
      if (!data.groups?.some((g) => g.spot_code === STATE.activeSpot) && data.groups?.length) {
        STATE.activeSpot = data.groups[0].spot_code;
      }
      renderCurrentView();
    } catch (err) {
      errEl.textContent = `无法加载 data/basis.json（${err.message}）。本地查看请使用 HTTP 服务或部署到 GitHub Pages。`;
      errEl.classList.remove("hidden");
    } finally {
      if (refreshBtn) {
        refreshBtn.disabled = false;
        refreshBtn.textContent = "刷新";
      }
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    try {
      const saved = localStorage.getItem("basis_theme");
      if (saved === "dark" || saved === "light") {
        STATE.theme = saved;
        document.documentElement.setAttribute("data-theme", saved);
        const btn = document.getElementById("btn-theme");
        if (btn) btn.textContent = saved === "dark" ? "浅色" : "深色";
      }
    } catch (_) {}

    bindEvents();
    loadData(false);
  });
})();
