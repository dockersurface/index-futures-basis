(() => {
  "use strict";

  const STATE = {
    payload: null,
    rollingWindow: 3,
    resampleMinutes: 5,
    dateScope: "all", // 'all' | 'latest'
    showZeroLine: true,
    singleColumn: false,
    theme: "light",
    selectedContracts: {}, // { spot_code: Set<string> }
    charts: {}, // { spot_code: echarts.ECharts }
    dailyChartType: "bar", // 'bar' | 'line'
    dailyCharts: {}, // { spot_code: echarts.ECharts }
  };

  function getPalette() {
    const cs = getComputedStyle(document.documentElement);
    return {
      curves: [
        cs.getPropertyValue("--c-near").trim() || "#2563eb",
        cs.getPropertyValue("--c-next").trim() || "#d97706",
        cs.getPropertyValue("--c-quarter").trim() || "#0d9488",
      ],
      textPrimary: cs.getPropertyValue("--text-primary").trim(),
      textSecondary: cs.getPropertyValue("--text-secondary").trim(),
      textMuted: cs.getPropertyValue("--text-muted").trim(),
      border: cs.getPropertyValue("--border-hairline").trim(),
      surface: cs.getPropertyValue("--bg-surface").trim(),
      pos: cs.getPropertyValue("--pos-color").trim(),
      neg: cs.getPropertyValue("--neg-color").trim(),
    };
  }

  function formatSigned(val) {
    if (val === null || val === undefined || Number.isNaN(val)) return "-";
    const n = Number(val);
    return `${n >= 0 ? "+" : ""}${n.toFixed(2)}`;
  }

  function valueClass(val) {
    if (val === null || val === undefined || Number.isNaN(val)) return "";
    return Number(val) >= 0 ? "val-pos" : "val-neg";
  }

  function basisTag(val) {
    if (val === null || val === undefined || Number.isNaN(val)) return "";
    return Number(val) >= 0 ? "升水" : "贴水";
  }

  /**
   * 复刻原 Python 逻辑：
   * 1. 按日期范围过滤
   * 2. rolling(window=W).mean() 并 dropna()
   * 3. resample(`${R}min`).first().dropna()
   */
  function processContractPoints(points, rollingWindow, resampleMinutes, allowedDates) {
    if (!Array.isArray(points) || points.length === 0) return [];

    const filtered = allowedDates
      ? points.filter((p) => allowedDates.has(p[0].slice(0, 10)))
      : points;

    if (filtered.length === 0) return [];

    // 1) Rolling mean
    const smoothed = [];
    let runningSum = 0;
    const w = Math.max(1, Number(rollingWindow) || 1);

    for (let i = 0; i < filtered.length; i++) {
      const [ts, spot, fut, rawBasis] = filtered[i];
      runningSum += rawBasis;
      if (i >= w) {
        runningSum -= filtered[i - w][3];
      }
      if (i >= w - 1) {
        smoothed.push({
          ts,
          spot,
          fut,
          rawBasis,
          basis: Number((runningSum / w).toFixed(2)),
        });
      }
    }

    if (resampleMinutes <= 1) {
      return smoothed;
    }

    // 2) Floor-bucket resample .first() (与 pandas resample("5min").first() 桶边界一致)
    const buckets = new Map();
    for (const row of smoothed) {
      const datePart = row.ts.slice(0, 10);
      const hh = row.ts.slice(11, 13);
      const mm = parseInt(row.ts.slice(14, 16), 10);
      const flooredMin = Math.floor(mm / resampleMinutes) * resampleMinutes;
      const bucketKey = `${datePart} ${hh}:${String(flooredMin).padStart(2, "0")}`;
      if (!buckets.has(bucketKey)) {
        buckets.set(bucketKey, {
          bucketKey,
          ts: row.ts,
          spot: row.spot,
          fut: row.fut,
          rawBasis: row.rawBasis,
          basis: row.basis,
        });
      }
    }

    return Array.from(buckets.values());
  }

  function getAllowedDates() {
    const dates = STATE.payload?.trading_dates || [];
    if (dates.length === 0) return null;
    if (STATE.dateScope === "latest") {
      return new Set([dates[dates.length - 1]]);
    }
    return new Set(dates);
  }

  function renderHeader() {
    const p = STATE.payload;
    const summaryEl = document.getElementById("meta-summary");
    const sampleBanner = document.getElementById("sample-banner");
    const footerMeta = document.getElementById("footer-meta");

    const datesStr = (p.trading_dates || []).join(" / ") || "-";
    summaryEl.textContent = `更新时间：${p.updated_at || "-"} (北京时间) · 交易日：${datesStr} · 基准月：${p.input_month || "-"}`;
    footerMeta.textContent = `schema v${p.schema_version || 1} · updated ${p.updated_at || "-"}`;

    if (p.is_sample) {
      sampleBanner.classList.remove("hidden");
    } else {
      sampleBanner.classList.add("hidden");
    }
  }

  function renderOverview() {
    const container = document.getElementById("overview-strip");
    const groups = STATE.payload.groups || [];
    container.innerHTML = "";

    for (const grp of groups) {
      const card = document.createElement("article");
      card.className = "kpi-card";
      card.setAttribute("role", "button");
      card.setAttribute("tabindex", "0");
      card.addEventListener("click", () => focusPanel(grp.spot_code));
      card.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          focusPanel(grp.spot_code);
        }
      });

      const contractHtml = grp.contracts
        .map((c) => {
          const s = grp.series?.[c];
          const val = s ? s.latest_basis : null;
          const role = grp.contract_labels?.[c] || "";
          return `
            <div class="kpi-c-item">
              <span class="kpi-c-name">${c} ${role}</span>
              <span class="kpi-c-val ${valueClass(val)}">${formatSigned(val)}</span>
            </div>
          `;
        })
        .join("");

      card.innerHTML = `
        <div class="kpi-head">
          <span class="kpi-title">${grp.name} · ${grp.prefix}</span>
          <span class="kpi-code">${grp.spot_code}</span>
        </div>
        <div class="kpi-spot">
          <span class="kpi-spot-price">${grp.latest_spot != null ? Number(grp.latest_spot).toFixed(2) : "-"}</span>
          <span class="kpi-spot-label">最新现货 (${grp.latest_time ? grp.latest_time.slice(5) : "-"})</span>
        </div>
        <div class="kpi-contracts">${contractHtml}</div>
      `;
      container.appendChild(card);
    }
  }

  function focusPanel(spotCode) {
    const el = document.getElementById(`panel-${spotCode}`);
    if (!el) return;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.classList.add("flash");
    setTimeout(() => el.classList.remove("flash"), 900);
  }

  function ensurePanelsBuilt() {
    const grid = document.getElementById("charts-grid");
    const groups = STATE.payload.groups || [];
    const palette = getPalette();

    grid.innerHTML = "";
    Object.values(STATE.charts).forEach((ch) => ch.dispose());
    STATE.charts = {};

    for (const grp of groups) {
      if (!STATE.selectedContracts[grp.spot_code]) {
        STATE.selectedContracts[grp.spot_code] = new Set(grp.contracts);
      }

      const panel = document.createElement("section");
      panel.className = "chart-panel";
      panel.id = `panel-${grp.spot_code}`;

      const chipsHtml = grp.contracts
        .map((contract, idx) => {
          const active = STATE.selectedContracts[grp.spot_code].has(contract);
          const color = palette.curves[idx % palette.curves.length];
          const role = grp.contract_labels?.[contract] || "";
          return `
            <button
              type="button"
              class="contract-chip ${active ? "active" : ""}"
              data-spot="${grp.spot_code}"
              data-contract="${contract}"
              aria-pressed="${active}"
            >
              <span class="dot" style="background:${color}"></span>
              <span>${contract}</span>
              <span class="role-tag">${role}</span>
            </button>
          `;
        })
        .join("");

      panel.innerHTML = `
        <div class="panel-header">
          <div class="panel-title-wrap">
            <h2 class="panel-title">${grp.name}（${grp.prefix}）</h2>
            <span class="panel-spot-meta">${grp.spot_code} · 现货 ${grp.latest_spot != null ? Number(grp.latest_spot).toFixed(2) : "-"}</span>
          </div>
          <div class="contract-chips">${chipsHtml}</div>
        </div>
        <div class="chart-canvas" id="chart-${grp.spot_code}"></div>
        <div class="panel-stats" id="stats-${grp.spot_code}"></div>
      `;

      grid.appendChild(panel);

      panel.querySelectorAll(".contract-chip").forEach((btn) => {
        btn.addEventListener("click", () => {
          const c = btn.dataset.contract;
          const set = STATE.selectedContracts[grp.spot_code];
          if (set.has(c)) {
            if (set.size > 1) {
              set.delete(c);
            } else {
              return; // 至少保留一个选中合约
            }
          } else {
            set.add(c);
          }
          const isNowActive = set.has(c);
          btn.classList.toggle("active", isNowActive);
          btn.setAttribute("aria-pressed", String(isNowActive));
          renderGroupChart(grp);
        });
      });

      const chartEl = document.getElementById(`chart-${grp.spot_code}`);
      const instance = echarts.init(chartEl, null, { renderer: "canvas" });
      instance.getZr().on("dblclick", () => {
        instance.dispatchAction({ type: "dataZoom", start: 0, end: 100 });
      });
      STATE.charts[grp.spot_code] = instance;
    }
  }

  function renderGroupChart(grp) {
    const chart = STATE.charts[grp.spot_code];
    if (!chart) return;

    const palette = getPalette();
    const allowedDates = getAllowedDates();
    const selectedSet = STATE.selectedContracts[grp.spot_code] || new Set(grp.contracts);

    // 对所有选中合约计算平滑+抽样结果，并构造统一的连续交易时间轴
    const perContract = new Map();
    const timeUnionSet = new Set();

    for (const contract of grp.contracts) {
      if (!selectedSet.has(contract)) continue;
      const rawPoints = grp.series?.[contract]?.points || [];
      const rows = processContractPoints(
        rawPoints,
        STATE.rollingWindow,
        STATE.resampleMinutes,
        allowedDates
      );
      const mapByTime = new Map();
      for (const r of rows) {
        const key = r.bucketKey || r.ts;
        mapByTime.set(key, r);
        timeUnionSet.add(key);
      }
      perContract.set(contract, { rows, mapByTime });
    }

    const timeline = Array.from(timeUnionSet).sort();

    // 查找交易日分界点（连续两日之间添加竖向参考线）
    const dayBreaks = [];
    for (let i = 1; i < timeline.length; i++) {
      const prevDate = timeline[i - 1].slice(0, 10);
      const currDate = timeline[i].slice(0, 10);
      if (currDate !== prevDate) {
        dayBreaks.push({ xAxis: i, label: currDate.slice(5) });
      }
    }

    const seriesList = [];
    let firstSeries = true;

    grp.contracts.forEach((contract, idx) => {
      if (!selectedSet.has(contract)) return;
      const info = perContract.get(contract);
      const color = palette.curves[idx % palette.curves.length];
      const role = grp.contract_labels?.[contract] || "";

      const data = timeline.map((t) => {
        const item = info?.mapByTime.get(t);
        return item ? item.basis : null;
      });

      const markLines = [];
      if (firstSeries && STATE.showZeroLine) {
        markLines.push({
          yAxis: 0,
          lineStyle: { color: palette.textMuted, type: "dashed", width: 1.2 },
          label: {
            show: true,
            formatter: "0 (平水)",
            position: "insideEndTop",
            color: palette.textMuted,
            fontSize: 11,
            fontFamily: "JetBrains Mono, monospace",
          },
        });
      }
      if (firstSeries && dayBreaks.length > 0) {
        for (const brk of dayBreaks) {
          markLines.push({
            xAxis: brk.xAxis,
            lineStyle: { color: palette.border, type: "dashed", width: 1 },
            label: {
              show: true,
              formatter: brk.label,
              position: "insideStartTop",
              color: palette.textMuted,
              fontSize: 11,
              fontFamily: "JetBrains Mono, monospace",
            },
          });
        }
      }

      seriesList.push({
        name: `${contract} (${role})`,
        type: "line",
        data,
        connectNulls: true,
        showSymbol: false,
        symbol: "circle",
        symbolSize: 5,
        smooth: false,
        lineStyle: { width: 2, color },
        itemStyle: { color },
        emphasis: { focus: "series" },
        markLine: markLines.length > 0
          ? { silent: true, symbol: ["none", "none"], animation: false, data: markLines }
          : undefined,
      });
      firstSeries = false;
    });

    // 刷新该面板底部的统计条
    renderPanelStats(grp, perContract, selectedSet, palette);

    const option = {
      animation: false,
      grid: {
        top: 16,
        right: 18,
        bottom: 34,
        left: 48,
      },
      tooltip: {
        trigger: "axis",
        backgroundColor: palette.surface,
        borderColor: palette.border,
        borderWidth: 1,
        textStyle: {
          color: palette.textPrimary,
          fontSize: 12,
          fontFamily: "JetBrains Mono, Noto Sans SC, monospace",
        },
        axisPointer: {
          type: "cross",
          lineStyle: { color: palette.textMuted, width: 1, type: "dashed" },
          crossStyle: { color: palette.textMuted, width: 1 },
          label: {
            backgroundColor: palette.textSecondary,
            fontSize: 11,
          },
        },
        formatter(params) {
          if (!Array.isArray(params) || params.length === 0) return "";
          const idx = params[0].dataIndex;
          const tKey = timeline[idx] || "";
          let spotVal = null;

          const lines = params.map((p) => {
            const contract = p.seriesName.split(" ")[0];
            const item = perContract.get(contract)?.mapByTime.get(tKey);
            if (item && spotVal === null) spotVal = item.spot;
            const bVal = p.value;
            const colorCls = bVal >= 0 ? palette.pos : palette.neg;
            const futStr = item ? `期货 ${item.fut.toFixed(2)}` : "";
            return `
              <div style="display:flex;align-items:center;justify-content:space-between;gap:14px;margin-top:3px;">
                <span>${p.marker}${p.seriesName}</span>
                <span>
                  <strong style="color:${colorCls}">${formatSigned(bVal)}</strong>
                  <span style="opacity:0.7;margin-left:4px;font-size:11px;">${basisTag(bVal)} · ${futStr}</span>
                </span>
              </div>
            `;
          });

          const spotHeader =
            spotVal !== null
              ? `<span style="opacity:0.75;margin-left:10px;">现货 ${spotVal.toFixed(2)}</span>`
              : "";

          return `
            <div style="min-width:220px;">
              <div style="font-weight:600;padding-bottom:4px;margin-bottom:4px;border-bottom:1px solid ${palette.border};">
                ${tKey.slice(5)}${spotHeader}
              </div>
              ${lines.join("")}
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
          color: palette.textMuted,
          fontSize: 11,
          fontFamily: "JetBrains Mono, monospace",
          interval: "auto",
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
          color: palette.textMuted,
          fontSize: 11,
          fontFamily: "JetBrains Mono, monospace",
          formatter: (v) => (v > 0 ? `+${v}` : `${v}`),
        },
      },
      dataZoom: [
        {
          type: "inside",
          xAxisIndex: 0,
          filterMode: "none",
        },
      ],
      series: seriesList,
    };

    chart.setOption(option, true);
  }

  function renderPanelStats(grp, perContract, selectedSet, palette) {
    const statsEl = document.getElementById(`stats-${grp.spot_code}`);
    if (!statsEl) return;

    const blocks = [];
    grp.contracts.forEach((contract, idx) => {
      if (!selectedSet.has(contract)) return;
      const color = palette.curves[idx % palette.curves.length];
      const rows = perContract.get(contract)?.rows || [];
      if (rows.length === 0) return;

      const values = rows.map((r) => r.basis);
      const latest = values[values.length - 1];
      const maxVal = Math.max(...values);
      const minVal = Math.min(...values);
      const meanVal = values.reduce((a, b) => a + b, 0) / values.length;

      blocks.push(`
        <div class="stat-row">
          <div class="stat-row-top">
            <span class="stat-contract">
              <span class="dot" style="background:${color}"></span>
              ${contract}
            </span>
            <span class="stat-latest ${valueClass(latest)}">${formatSigned(latest)} ${basisTag(latest)}</span>
          </div>
          <div class="stat-row-bottom">
            <span>高 ${formatSigned(maxVal)}</span>
            <span>低 ${formatSigned(minVal)}</span>
            <span>均 ${formatSigned(meanVal)}</span>
          </div>
        </div>
      `);
    });

    statsEl.innerHTML = blocks.join("");
  }

  function ensureDailyBuilt() {
    const grid = document.getElementById("daily-charts-grid");
    const section = document.getElementById("daily-section");
    if (!grid || !section) return;

    const groups = STATE.payload?.groups || [];
    const hasDaily = groups.some((g) => (g.daily_1500?.dates || []).length > 0);
    if (!hasDaily) {
      section.classList.add("hidden");
      return;
    }
    section.classList.remove("hidden");

    const allDates = groups[0]?.daily_1500?.dates || [];
    const subtitle = document.getElementById("daily-subtitle");
    if (subtitle && allDates.length > 0) {
      subtitle.textContent = `对比近 ${allDates.length} 个交易日（${allDates[0]} ~ ${allDates[allDates.length - 1]}）每日 15:00 收盘期差（期货 − 现货）`;
    }

    grid.innerHTML = "";
    Object.values(STATE.dailyCharts).forEach((ch) => ch.dispose());
    STATE.dailyCharts = {};

    for (const grp of groups) {
      const card = document.createElement("article");
      card.className = "daily-chart-card";
      card.innerHTML = `
        <div class="daily-chart-head">
          <h3>${grp.name}（${grp.prefix}）15:00 期差</h3>
          <span class="panel-spot-meta">${grp.spot_code}</span>
        </div>
        <div class="daily-chart-canvas" id="daily-chart-${grp.spot_code}"></div>
      `;
      grid.appendChild(card);

      const el = document.getElementById(`daily-chart-${grp.spot_code}`);
      STATE.dailyCharts[grp.spot_code] = echarts.init(el, null, { renderer: "canvas" });
    }
  }

  function renderDailyGroupChart(grp) {
    const chart = STATE.dailyCharts[grp.spot_code];
    const d1500 = grp.daily_1500;
    if (!chart || !d1500 || !(d1500.dates || []).length) return;

    const palette = getPalette();
    const dates = d1500.dates;
    const chartType = STATE.dailyChartType; // 'bar' | 'line'

    const seriesList = grp.contracts.map((contract, idx) => {
      const color = palette.curves[idx % palette.curves.length];
      const role = grp.contract_labels?.[contract] || "";
      const entries = d1500.contracts?.[contract] || [];
      const byDate = new Map(entries.map((e) => [e.date, e]));

      const data = dates.map((d) => {
        const item = byDate.get(d);
        return item ? item.basis : null;
      });

      const baseSeries = {
        name: `${contract} (${role})`,
        type: chartType,
        data,
        itemStyle: { color, borderRadius: chartType === "bar" ? [3, 3, 0, 0] : 0 },
      };

      if (chartType === "bar") {
        baseSeries.barMaxWidth = 18;
        baseSeries.barGap = "18%";
      } else {
        baseSeries.lineStyle = { width: 2.2, color };
        baseSeries.symbol = "circle";
        baseSeries.symbolSize = 6;
      }

      if (idx === 0 && STATE.showZeroLine) {
        baseSeries.markLine = {
          silent: true,
          symbol: ["none", "none"],
          animation: false,
          data: [
            {
              yAxis: 0,
              lineStyle: { color: palette.textMuted, type: "dashed", width: 1.2 },
              label: { show: false },
            },
          ],
        };
      }
      return baseSeries;
    });

    const option = {
      animation: false,
      legend: {
        top: 0,
        right: 0,
        itemWidth: 10,
        itemHeight: 8,
        textStyle: {
          color: palette.textSecondary,
          fontSize: 11,
          fontFamily: "JetBrains Mono, Noto Sans SC, monospace",
        },
      },
      grid: {
        top: 28,
        right: 12,
        bottom: 26,
        left: 46,
      },
      tooltip: {
        trigger: "axis",
        axisPointer: { type: chartType === "bar" ? "shadow" : "line" },
        backgroundColor: palette.surface,
        borderColor: palette.border,
        borderWidth: 1,
        textStyle: {
          color: palette.textPrimary,
          fontSize: 12,
          fontFamily: "JetBrains Mono, Noto Sans SC, monospace",
        },
        formatter(params) {
          if (!Array.isArray(params) || params.length === 0) return "";
          const dStr = dates[params[0].dataIndex];
          const spotClose = d1500.spot?.[dStr];
          const rows = params.map((p) => {
            const contract = p.seriesName.split(" ")[0];
            const entry = (d1500.contracts?.[contract] || []).find((e) => e.date === dStr);
            const bVal = p.value;
            const cColor = bVal >= 0 ? palette.pos : palette.neg;
            const chgText =
              entry && entry.change !== null && entry.change !== undefined
                ? ` (较前日 ${formatSigned(entry.change)})`
                : "";
            return `
              <div style="display:flex;justify-content:space-between;gap:12px;margin-top:3px;">
                <span>${p.marker}${p.seriesName}</span>
                <span><strong style="color:${cColor}">${formatSigned(bVal)}</strong><span style="opacity:0.75;font-size:11px;">${chgText}</span></span>
              </div>
            `;
          });
          const spotMeta =
            spotClose != null
              ? `<span style="opacity:0.75;margin-left:10px;">现货 ${Number(spotClose).toFixed(2)}</span>`
              : "";
          return `
            <div style="min-width:225px;">
              <div style="font-weight:600;padding-bottom:4px;margin-bottom:4px;border-bottom:1px solid ${palette.border};">
                ${dStr} 15:00${spotMeta}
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
        axisLabel: {
          color: palette.textMuted,
          fontSize: 11,
          fontFamily: "JetBrains Mono, monospace",
        },
      },
      yAxis: {
        type: "value",
        scale: chartType === "line",
        axisLine: { show: false },
        axisTick: { show: false },
        splitLine: { lineStyle: { color: palette.border, type: "dashed" } },
        axisLabel: {
          color: palette.textMuted,
          fontSize: 11,
          fontFamily: "JetBrains Mono, monospace",
          formatter: (v) => (v > 0 ? `+${v}` : `${v}`),
        },
      },
      series: seriesList,
    };

    chart.setOption(option, true);
  }

  function renderDailyTable() {
    const table = document.getElementById("daily-table");
    if (!table) return;

    const groups = STATE.payload?.groups || [];
    const dateSet = new Set();
    for (const g of groups) {
      for (const d of g.daily_1500?.dates || []) dateSet.add(d);
    }
    const dates = Array.from(dateSet).sort();
    if (dates.length === 0) {
      table.innerHTML = "";
      return;
    }

    const headCols = dates.map((d) => `<th class="mono">${d.slice(5)} 15:00</th>`).join("");
    let bodyHtml = "";

    for (const grp of groups) {
      const d1500 = grp.daily_1500 || {};
      grp.contracts.forEach((contract, idx) => {
        const entries = d1500.contracts?.[contract] || [];
        const byDate = new Map(entries.map((e) => [e.date, e]));
        const role = grp.contract_labels?.[contract] || "";

        const cells = dates
          .map((d) => {
            const item = byDate.get(d);
            if (!item) return `<td class="mono">-</td>`;
            const chgStr =
              item.change !== null && item.change !== undefined
                ? `<span class="cell-sub">${formatSigned(item.change)}</span>`
                : `<span class="cell-sub">—</span>`;
            return `
              <td>
                <span class="cell-main ${valueClass(item.basis)}">${formatSigned(item.basis)}</span>
                ${chgStr}
              </td>
            `;
          })
          .join("");

        let fiveDayDeltaHtml = `<td class="mono">-</td>`;
        if (entries.length >= 2) {
          const d5 = entries[entries.length - 1].basis - entries[0].basis;
          fiveDayDeltaHtml = `<td class="cell-main ${valueClass(d5)}">${formatSigned(d5)}</td>`;
        }

        const indexCell =
          idx === 0
            ? `<strong>${grp.name}</strong> <span class="mono" style="color:var(--text-muted)">${grp.prefix}</span>`
            : "";

        bodyHtml += `
          <tr class="${idx === 0 ? "group-start" : ""}">
            <td>${indexCell}</td>
            <td class="mono">${contract} <span style="font-family:var(--font-sans);font-size:11px;color:var(--text-muted)">${role}</span></td>
            ${cells}
            ${fiveDayDeltaHtml}
          </tr>
        `;
      });
    }

    table.innerHTML = `
      <thead>
        <tr>
          <th>指数</th>
          <th>合约</th>
          ${headCols}
          <th>5 日变动</th>
        </tr>
      </thead>
      <tbody>${bodyHtml}</tbody>
    `;
  }

  function renderAllDailyCharts() {
    if (!STATE.payload) return;
    for (const grp of STATE.payload.groups || []) {
      renderDailyGroupChart(grp);
    }
    renderDailyTable();
  }

  function renderAllCharts() {
    if (!STATE.payload) return;
    for (const grp of STATE.payload.groups || []) {
      renderGroupChart(grp);
    }
    renderAllDailyCharts();
  }

  function updateChipDots() {
    const palette = getPalette();
    for (const grp of STATE.payload?.groups || []) {
      grp.contracts.forEach((contract, idx) => {
        const dot = document.querySelector(
          `.contract-chip[data-spot="${grp.spot_code}"][data-contract="${contract}"] .dot`
        );
        if (dot) dot.style.background = palette.curves[idx % palette.curves.length];
      });
    }
  }

  function bindSegmented(containerId, onChange) {
    const el = document.getElementById(containerId);
    if (!el) return;
    el.querySelectorAll("button").forEach((btn) => {
      btn.addEventListener("click", () => {
        el.querySelectorAll("button").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        onChange(btn.dataset.value);
      });
    });
  }

  function applyTheme(theme) {
    STATE.theme = theme;
    document.documentElement.setAttribute("data-theme", theme);
    const btn = document.getElementById("btn-theme");
    if (btn) btn.textContent = theme === "dark" ? "浅色模式" : "深色模式";
    try {
      localStorage.setItem("basis_theme", theme);
    } catch (_) {}
    if (STATE.payload) {
      updateChipDots();
      renderAllCharts();
    }
  }

  function bindControls() {
    bindSegmented("ctrl-rolling", (val) => {
      STATE.rollingWindow = parseInt(val, 10);
      renderAllCharts();
    });

    bindSegmented("ctrl-resample", (val) => {
      STATE.resampleMinutes = parseInt(val, 10);
      renderAllCharts();
    });

    bindSegmented("ctrl-scope", (val) => {
      STATE.dateScope = val;
      renderAllCharts();
    });

    bindSegmented("ctrl-daily-type", (val) => {
      STATE.dailyChartType = val;
      renderAllDailyCharts();
    });

    document.getElementById("ctrl-zero-line")?.addEventListener("change", (e) => {
      STATE.showZeroLine = e.target.checked;
      renderAllCharts();
    });

    document.getElementById("btn-reset-zoom")?.addEventListener("click", () => {
      Object.values(STATE.charts).forEach((ch) => {
        ch.dispatchAction({ type: "dataZoom", start: 0, end: 100 });
      });
    });

    document.getElementById("btn-layout")?.addEventListener("click", (e) => {
      STATE.singleColumn = !STATE.singleColumn;
      const grid = document.getElementById("charts-grid");
      grid.classList.toggle("single-col", STATE.singleColumn);
      e.currentTarget.textContent = STATE.singleColumn ? "双列视图" : "单列视图";
      setTimeout(() => {
        Object.values(STATE.charts).forEach((ch) => ch.resize());
        Object.values(STATE.dailyCharts).forEach((ch) => ch.resize());
      }, 60);
    });

    document.getElementById("btn-theme")?.addEventListener("click", () => {
      applyTheme(STATE.theme === "dark" ? "light" : "dark");
    });

    document.getElementById("btn-refresh")?.addEventListener("click", () => {
      loadData(true);
    });

    window.addEventListener("resize", () => {
      Object.values(STATE.charts).forEach((ch) => ch.resize());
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
        if (!res.ok) {
          throw new Error(`无法读取 data/basis.json (HTTP ${res.status})`);
        }
        data = await res.json();
      }

      STATE.payload = data;
      renderHeader();
      renderOverview();
      ensurePanelsBuilt();
      ensureDailyBuilt();
      renderAllCharts();
    } catch (err) {
      errEl.textContent = `数据加载失败：${err.message}。如果是本地直接双击打开 HTML，请通过本地 HTTP 服务或 GitHub Pages 访问。`;
      errEl.classList.remove("hidden");
    } finally {
      if (refreshBtn) {
        refreshBtn.disabled = false;
        refreshBtn.textContent = "刷新数据";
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
        if (btn) btn.textContent = saved === "dark" ? "浅色模式" : "深色模式";
      }
    } catch (_) {}

    bindControls();
    loadData(false);
  });
})();
