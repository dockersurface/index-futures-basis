#!/usr/bin/env python3
"""收盘复盘数据采集模块（核心指数 K 线/均线、沪深京三市成交额、涨跌比与短线情绪、港股与南向 15:00 快照）。

所有子模块均独立容错，任意接口偶发限流/超时仅返回 None，不影响主流程的期差数据更新。
"""

from __future__ import annotations

import datetime as dt
import logging
import random
import time
from typing import Any

import akshare as ak
import pandas as pd

logger = logging.getLogger("fetch_market_review")

CORE_INDICES: list[tuple[str, str, str]] = [
    # (显示名称, 东财6位代码, 新浪带前缀代码)
    ("上证指数", "000001", "sh000001"),
    ("深证成指", "399001", "sz399001"),
    ("创业板指", "399006", "sz399006"),
    ("科创50", "000688", "sh000688"),
    ("沪深300", "000300", "sh000300"),
    ("中证1000", "000852", "sh000852"),
]

# 全市场成交额组成：上证综指(沪市) + 深证综指(深市全A+B) + 北证50(北交所)
TURNOVER_INDICES: list[tuple[str, str]] = [
    ("沪市", "000001"),
    ("深市", "399106"),
    ("北交", "899050"),
]


def _resolve_ak(*names: str):
    """按优先级解析 AKShare 函数名，自动兼容 1.20.45+ 改名表。"""
    for name in names:
        fn = getattr(ak, name, None)
        if callable(fn):
            return fn
    renamed_info = getattr(ak, "renamed_info", None)
    if callable(renamed_info):
        for name in names:
            info = renamed_info(name)
            if isinstance(info, dict):
                new_name = info.get("new_name") or info.get("current") or info.get("target")
                if new_name:
                    fn = getattr(ak, new_name, None)
                    if callable(fn):
                        return fn
    return None


def _sleep(min_delay: float, max_delay: float) -> None:
    low = max(0.0, min_delay)
    high = max(low, max_delay)
    if high > 0:
        time.sleep(random.uniform(low, high))


def _retry(fn, desc: str, retries: int = 2, base_delay: float = 2.0):
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return fn()
        except AttributeError:
            raise
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < retries:
                delay = base_delay * attempt + random.uniform(0.5, 1.5)
                logger.warning("%s 失败（第 %d/%d 次）：%s，%.1fs 后重试", desc, attempt, retries, exc, delay)
                time.sleep(delay)
            else:
                logger.warning("%s 最终失败：%s", desc, exc)
    assert last_exc is not None
    raise last_exc


def _fetch_index_daily_df(em_code: str, sina_code: str, now_cn: dt.datetime) -> pd.DataFrame | None:
    """获取单个指数近 65 个自然日日线（含 OHLC、成交额、涨跌幅）。"""
    start_ymd = (now_cn.date() - dt.timedelta(days=65)).strftime("%Y%m%d")
    end_ymd = now_cn.date().strftime("%Y%m%d")

    em_fn = _resolve_ak("index_zh_hist_em", "index_zh_a_hist")
    if em_fn is not None:
        try:
            df = _retry(
                lambda: em_fn(symbol=em_code, period="daily", start_date=start_ymd, end_date=end_ymd),
                desc=f"指数日线(东财) {em_code}",
            )
            if df is not None and not df.empty:
                out = pd.DataFrame()
                out["date"] = pd.to_datetime(df["日期"], errors="coerce").dt.date
                out["open"] = pd.to_numeric(df["开盘"], errors="coerce")
                out["close"] = pd.to_numeric(df["收盘"], errors="coerce")
                out["high"] = pd.to_numeric(df["最高"], errors="coerce")
                out["low"] = pd.to_numeric(df["最低"], errors="coerce")
                if "成交额" in df.columns:
                    out["amount"] = pd.to_numeric(df["成交额"], errors="coerce")
                if "涨跌幅" in df.columns:
                    out["pct_chg"] = pd.to_numeric(df["涨跌幅"], errors="coerce")
                out = out.dropna(subset=["date", "close"]).sort_values("date").drop_duplicates("date", keep="last")
                if not out.empty:
                    if "pct_chg" not in out.columns or out["pct_chg"].isna().all():
                        out["pct_chg"] = out["close"].pct_change() * 100.0
                    return out.reset_index(drop=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("东财指数日线 %s 失败，尝试新浪回退：%s", em_code, exc)

    sina_fn = _resolve_ak("index_zh_daily_sina", "stock_zh_index_daily")
    if sina_fn is not None and sina_code:
        try:
            df_fb = _retry(lambda: sina_fn(symbol=sina_code), desc=f"指数日线(新浪) {sina_code}")
            if df_fb is not None and not df_fb.empty:
                sub = df_fb.tail(45).copy()
                out = pd.DataFrame()
                out["date"] = pd.to_datetime(sub["date"], errors="coerce").dt.date
                out["open"] = pd.to_numeric(sub["open"], errors="coerce")
                out["close"] = pd.to_numeric(sub["close"], errors="coerce")
                out["high"] = pd.to_numeric(sub["high"], errors="coerce")
                out["low"] = pd.to_numeric(sub["low"], errors="coerce")
                out = out.dropna(subset=["date", "close"]).sort_values("date").drop_duplicates("date", keep="last")
                if not out.empty:
                    out["pct_chg"] = out["close"].pct_change() * 100.0
                    return out.reset_index(drop=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("新浪指数日线 %s 也失败：%s", sina_code, exc)

    return None


def fetch_core_indices_and_turnover(
    now_cn: dt.datetime,
    min_delay: float,
    max_delay: float,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dt.date | None]:
    """抓取 6 大核心指数 K 线/均线 + 沪深京三市成交额与 5 日均量。"""
    index_rows: list[dict[str, Any]] = []
    cached_dfs: dict[str, pd.DataFrame] = {}
    latest_date: dt.date | None = None

    for name, em_code, sina_code in CORE_INDICES:
        df = _fetch_index_daily_df(em_code, sina_code, now_cn)
        _sleep(min_delay, max_delay)
        if df is None or df.empty:
            continue

        cached_dfs[em_code] = df
        df["ma5"] = df["close"].rolling(5).mean()
        df["ma10"] = df["close"].rolling(10).mean()
        df["ma20"] = df["close"].rolling(20).mean()

        last = df.iloc[-1]
        d_val: dt.date = last["date"]
        if latest_date is None or d_val > latest_date:
            latest_date = d_val

        def _r(val) -> float | None:
            return round(float(val), 2) if pd.notna(val) else None

        index_rows.append(
            {
                "name": name,
                "code": em_code,
                "date": d_val.isoformat(),
                "close": _r(last["close"]),
                "pct_chg": _r(last["pct_chg"]),
                "open": _r(last["open"]),
                "high": _r(last["high"]),
                "low": _r(last["low"]),
                "ma5": _r(last["ma5"]),
                "ma10": _r(last["ma10"]),
                "ma20": _r(last["ma20"]),
            }
        )

    # 全市场成交额（沪深京三市，单位：亿元）
    turnover_info: dict[str, Any] | None = None
    amt_series_list: list[pd.Series] = []
    breakdown_latest: dict[str, float] = {}

    for label, code in TURNOVER_INDICES:
        df = cached_dfs.get(code)
        if df is None:
            sina_code = f"sz{code}" if code.startswith("399") else (f"sh{code}" if code.startswith("000") else "")
            df = _fetch_index_daily_df(code, sina_code, now_cn)
            _sleep(min_delay, max_delay)
        if df is not None and "amount" in df.columns and not df["amount"].isna().all():
            s = pd.Series(df["amount"].values, index=df["date"], name=label).dropna()
            if not s.empty:
                amt_series_list.append(s)
                breakdown_latest[label] = round(float(s.iloc[-1]) / 1e8, 2)

    if len(amt_series_list) >= 2:
        amt_df = pd.concat(amt_series_list, axis=1).sort_index()
        # 沪市与深市必须同时存在，北交所缺失时填 0 避免整日被丢弃
        req_cols = [c for c in ("沪市", "深市") if c in amt_df.columns]
        amt_df = amt_df.dropna(subset=req_cols).fillna(0.0)
        if len(amt_df) >= 2:
            total_yi = amt_df.sum(axis=1) / 1e8
            today_amt = float(total_yi.iloc[-1])
            prev_amt = float(total_yi.iloc[-2])
            diff_prev = today_amt - prev_amt
            pct_prev = (diff_prev / prev_amt * 100.0) if prev_amt > 0 else None

            ma5_amt = float(total_yi.tail(5).mean())
            diff_ma5 = today_amt - ma5_amt
            pct_ma5 = (diff_ma5 / ma5_amt * 100.0) if ma5_amt > 0 else None

            turnover_info = {
                "date": total_yi.index[-1].isoformat(),
                "unit": "亿元",
                "today": round(today_amt, 0),
                "prev": round(prev_amt, 0),
                "diff_prev": round(diff_prev, 0),
                "pct_prev": round(pct_prev, 2) if pct_prev is not None else None,
                "ma5": round(ma5_amt, 0),
                "diff_ma5": round(diff_ma5, 0),
                "pct_ma5": round(pct_ma5, 2) if pct_ma5 is not None else None,
                "breakdown": breakdown_latest,
            }
            logger.info("全市场成交额采集成功：今日 %.0f 亿（分项：%s）", today_amt, breakdown_latest)

    return index_rows, turnover_info, latest_date


def _parse_float_any(val: Any) -> float | None:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    s = str(val).strip().replace("%", "").replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def fetch_sentiment(trade_date: dt.date, min_delay: float, max_delay: float) -> dict[str, Any]:
    """抓取涨跌比与短线情绪（乐咕乐股赚钱效应 + 东财涨停/跌停/炸板/昨涨停股池）。"""
    result: dict[str, Any] = {"date": trade_date.isoformat()}
    date_ymd = trade_date.strftime("%Y%m%d")

    # 1. 乐咕乐股赚钱效应（上涨 / 下跌 / 平盘 / 真实涨停 / 真实跌停）
    legu_fn = _resolve_ak("stock_market_activity_legu")
    if legu_fn is not None:
        try:
            df_legu = _retry(lambda: legu_fn(), desc="赚钱效应(乐咕乐股)")
            if df_legu is not None and not df_legu.empty and len(df_legu.columns) >= 2:
                kv = dict(zip(df_legu.iloc[:, 0].astype(str).str.strip(), df_legu.iloc[:, 1]))
                up = _parse_float_any(kv.get("上涨"))
                down = _parse_float_any(kv.get("下跌"))
                flat = _parse_float_any(kv.get("平盘"))
                if up is not None and down is not None:
                    result["up"] = int(round(up))
                    result["down"] = int(round(down))
                    result["flat"] = int(round(flat)) if flat is not None else 0
                    total = result["up"] + result["down"] + result["flat"]
                    if total > 0:
                        result["up_ratio"] = round(result["up"] / total * 100.0, 2)
                real_zt = _parse_float_any(kv.get("真实涨停"))
                real_dt = _parse_float_any(kv.get("真实跌停"))
                if real_zt is not None:
                    result["legu_real_zt"] = int(round(real_zt))
                if real_dt is not None:
                    result["legu_real_dt"] = int(round(real_dt))
                logger.info("乐咕乐股赚钱效应获取成功：涨%s 跌%s 平%s", result.get("up"), result.get("down"), result.get("flat"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("乐咕乐股赚钱效应获取失败：%s", exc)
        _sleep(min_delay, max_delay)

    # 2. 东财涨停股池（涨停非ST + 最高连板）
    zt_fn = _resolve_ak("stock_zt_pool_em")
    if zt_fn is not None:
        try:
            df_zt = _retry(lambda: zt_fn(date=date_ymd), desc=f"涨停股池 {date_ymd}")
            if df_zt is not None:
                if not df_zt.empty and "名称" in df_zt.columns:
                    df_zt = df_zt[~df_zt["名称"].astype(str).str.upper().str.contains("ST")]
                result["zt_non_st"] = int(len(df_zt))
                lb_col = next((c for c in ("连板数", "连续涨停天数") if c in df_zt.columns), None)
                if lb_col and not df_zt.empty:
                    lb_max = pd.to_numeric(df_zt[lb_col], errors="coerce").max()
                    if pd.notna(lb_max):
                        result["max_consecutive"] = int(lb_max)
                logger.info("涨停股池获取成功：%d 只，最高连板 %s", result["zt_non_st"], result.get("max_consecutive"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("涨停股池获取失败：%s", exc)
        _sleep(min_delay, max_delay)

    # 3. 东财跌停股池（跌停非ST）
    dt_fn = _resolve_ak("stock_zt_pool_dtgc_em")
    if dt_fn is not None:
        try:
            df_dt = _retry(lambda: dt_fn(date=date_ymd), desc=f"跌停股池 {date_ymd}")
            if df_dt is not None:
                if not df_dt.empty and "名称" in df_dt.columns:
                    df_dt = df_dt[~df_dt["名称"].astype(str).str.upper().str.contains("ST")]
                result["dt_non_st"] = int(len(df_dt))
                logger.info("跌停股池获取成功：%d 只", result["dt_non_st"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("跌停股池获取失败：%s", exc)
        _sleep(min_delay, max_delay)

    # 4. 东财炸板股池（炸板数 + 封板率）
    zb_fn = _resolve_ak("stock_zt_pool_zbgc_em")
    if zb_fn is not None:
        try:
            df_zb = _retry(lambda: zb_fn(date=date_ymd), desc=f"炸板股池 {date_ymd}")
            if df_zb is not None:
                if not df_zb.empty and "名称" in df_zb.columns:
                    df_zb = df_zb[~df_zb["名称"].astype(str).str.upper().str.contains("ST")]
                result["zb_count"] = int(len(df_zb))
                logger.info("炸板股池获取成功：%d 只", result["zb_count"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("炸板股池获取失败：%s", exc)
        _sleep(min_delay, max_delay)

    # 5. 东财昨日涨停股池（昨日涨停今日平均表现）
    prev_zt_fn = _resolve_ak("stock_zt_pool_previous_em")
    if prev_zt_fn is not None:
        try:
            df_prev = _retry(lambda: prev_zt_fn(date=date_ymd), desc=f"昨日涨停股池 {date_ymd}")
            if df_prev is not None and not df_prev.empty:
                chg_col = next((c for c in ("涨跌幅", "今日涨跌幅") if c in df_prev.columns), None)
                if chg_col:
                    avg_chg = pd.to_numeric(df_prev[chg_col], errors="coerce").mean()
                    if pd.notna(avg_chg):
                        result["prev_zt_perf"] = round(float(avg_chg), 2)
                        logger.info("昨日涨停今日表现：%+.2f%%", result["prev_zt_perf"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("昨日涨停股池获取失败：%s", exc)

    # 兜底：若东财涨跌停池失败，使用乐咕乐股真实涨跌停数
    if "zt_non_st" not in result and "legu_real_zt" in result:
        result["zt_non_st"] = result["legu_real_zt"]
    if "dt_non_st" not in result and "legu_real_dt" in result:
        result["dt_non_st"] = result["legu_real_dt"]

    zt_n = result.get("zt_non_st")
    zb_n = result.get("zb_count")
    if isinstance(zt_n, int) and isinstance(zb_n, int) and (zt_n + zb_n) > 0:
        result["seal_rate"] = round(zt_n / (zt_n + zb_n) * 100.0, 2)

    return result


def fetch_hk_and_southbound(min_delay: float, max_delay: float) -> dict[str, Any]:
    """抓取港股主要指数（恒生指数、恒生科技）与南向资金 15:00 净流入。"""
    hk_info: dict[str, Any] = {}

    # 1. 恒生指数 & 恒生科技（优先实时行情，回退新浪日线）
    spot_fn = _resolve_ak("index_hk_spot_sina", "stock_hk_index_spot_sina", "index_hk_spot_em", "stock_hk_index_spot_em")
    if spot_fn is not None:
        try:
            df_hk = _retry(lambda: spot_fn(), desc="港股指数实时行情")
            if df_hk is not None and not df_hk.empty:
                code_col = next((c for c in ("代码", "symbol") if c in df_hk.columns), None)
                name_col = next((c for c in ("名称", "name") if c in df_hk.columns), None)
                pct_col = next((c for c in ("涨跌幅", "changepercent", "pct_chg") if c in df_hk.columns), None)
                if pct_col and (code_col or name_col):
                    for key, code_kw, name_kw in (("hsi_pct", "HSI", "恒生指数"), ("hstech_pct", "HSTECH", "恒生科技")):
                        mask = pd.Series(False, index=df_hk.index)
                        if code_col:
                            mask |= df_hk[code_col].astype(str).str.upper() == code_kw
                        if name_col:
                            mask |= df_hk[name_col].astype(str).str.contains(name_kw, na=False)
                        matched = df_hk[mask]
                        if not matched.empty:
                            val = _parse_float_any(matched.iloc[0][pct_col])
                            if val is not None:
                                hk_info[key] = round(val, 2)
        except Exception as exc:  # noqa: BLE001
            logger.warning("港股指数实时行情获取失败：%s", exc)
        _sleep(min_delay, max_delay)

    # 若实时行情未命中恒指或恒科，回退新浪港股指数日线
    daily_hk_fn = _resolve_ak("index_hk_daily_sina", "stock_hk_index_daily_sina")
    if daily_hk_fn is not None:
        for key, sym in (("hsi_pct", "HSI"), ("hstech_pct", "HSTECH")):
            if key in hk_info:
                continue
            try:
                df_d = _retry(lambda s=sym: daily_hk_fn(symbol=s), desc=f"港股日线(新浪) {sym}")
                if df_d is not None and len(df_d) >= 2 and "close" in df_d.columns:
                    closes = pd.to_numeric(df_d["close"], errors="coerce").dropna()
                    if len(closes) >= 2 and closes.iloc[-2] > 0:
                        hk_info[key] = round((closes.iloc[-1] / closes.iloc[-2] - 1.0) * 100.0, 2)
            except Exception as exc:  # noqa: BLE001
                logger.warning("港股日线 %s 失败：%s", sym, exc)
            _sleep(min_delay, max_delay)

    # 2. 南向资金 15:00 净流入（优先分钟流向取 <=15:00，回退汇总接口）
    min_hsgt_fn = _resolve_ak("stock_hsgt_fund_min_em")
    if min_hsgt_fn is not None:
        try:
            df_sb = _retry(lambda: min_hsgt_fn(symbol="南向资金"), desc="南向资金分钟流向")
            if df_sb is not None and not df_sb.empty:
                time_col = next((c for c in ("时间", "time") if c in df_sb.columns), None)
                val_col = next((c for c in ("南向资金", "港股通") if c in df_sb.columns), None)
                if val_col is None:
                    # 兜底取最后一列数值列
                    val_col = df_sb.columns[-1]
                sub = df_sb.copy()
                if time_col:
                    t_str = sub[time_col].astype(str)
                    before_1500 = sub[t_str <= "15:00"]
                    if not before_1500.empty:
                        sub = before_1500
                vals = pd.to_numeric(sub[val_col], errors="coerce").dropna()
                if not vals.empty:
                    raw_val = float(vals.iloc[-1])
                    # 东财分钟流向单位通常为万元，绝对值较大时换算为亿元
                    hk_info["southbound_net_inflow"] = round(raw_val / 10000.0 if abs(raw_val) > 500 else raw_val, 2)
                    hk_info["southbound_unit"] = "亿港元"
                    logger.info("南向 15:00 净流入获取成功：%.2f 亿港元", hk_info["southbound_net_inflow"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("南向分钟流向获取失败：%s", exc)
        _sleep(min_delay, max_delay)

    if "southbound_net_inflow" not in hk_info:
        sum_hsgt_fn = _resolve_ak("stock_hsgt_fund_flow_summary_em")
        if sum_hsgt_fn is not None:
            try:
                df_sum = _retry(lambda: sum_hsgt_fn(), desc="沪深港通资金汇总")
                if df_sum is not None and not df_sum.empty:
                    dir_col = next((c for c in ("资金方向", "类型", "板块") if c in df_sum.columns), None)
                    amt_col = next((c for c in ("成交净买额", "资金净流入") if c in df_sum.columns), None)
                    if dir_col and amt_col:
                        sb_rows = df_sum[df_sum[dir_col].astype(str).str.contains("南向|港股通", na=False)]
                        if not sb_rows.empty:
                            total_sb = pd.to_numeric(sb_rows[amt_col], errors="coerce").dropna().sum()
                            hk_info["southbound_net_inflow"] = round(float(total_sb), 2)
                            hk_info["southbound_unit"] = "亿港元"
            except Exception as exc:  # noqa: BLE001
                logger.warning("沪深港通资金汇总获取失败：%s", exc)

    return hk_info


def fetch_market_review(
    now_cn: dt.datetime,
    min_delay: float = 1.2,
    max_delay: float = 2.5,
) -> dict[str, Any]:
    """汇总抓取 4 大复盘模块，任意子模块失败不影响其余模块返回。"""
    logger.info("开始采集收盘复盘数据（核心指数/三市成交额/短线情绪/港股南向）...")
    indices, turnover, latest_date = fetch_core_indices_and_turnover(now_cn, min_delay, max_delay)
    trade_date = latest_date or now_cn.date()

    sentiment = fetch_sentiment(trade_date, min_delay, max_delay)
    hk_snapshot = fetch_hk_and_southbound(min_delay, max_delay)

    return {
        "captured_at": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
        "trade_date": trade_date.isoformat(),
        "core_indices": indices,
        "market_turnover": turnover,
        "sentiment": sentiment,
        "hk_snapshot": hk_snapshot,
    }
