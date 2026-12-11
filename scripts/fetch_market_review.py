#!/usr/bin/env python3
"""收盘复盘数据采集模块（核心指数 K 线/均线、沪深京三市成交额、涨跌比与短线情绪、港股与南向 15:00 快照）。

特性：
- 优先接入同花顺实时接口：全市场涨跌家数（up_down_distribution）与沪深京三市成交额分时含预测（turnover_minute）。
- 东财 push2 限流熔断：一旦检测到 push2 断连/限流，立刻跳过后续 push2 重试并直切新浪/交易所官方接口，大幅缩短耗时。
- 所有子模块均独立容错与多源兜底（同花顺 -> 乐咕乐股 / 新浪 / 沪深交易所），任意接口偶发限流/超时不影响主流程的期差数据更新。
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import logging
import random
import re
import time
import urllib.request
from pathlib import Path
from typing import Any

import akshare as ak
import pandas as pd

try:
    import requests as _requests
except ImportError:  # pragma: no cover
    _requests = None

logger = logging.getLogger("fetch_market_review")

# 单次运行内的东财 push2 熔断标记（避免对已被临时限流的 IP 反复重试耗尽时间）
_EM_PUSH2_BLOCKED = False

# 同花顺公开行情接口（最近交易日涨跌家数 & 沪深京三市成交额分时含预测）
THS_UP_DOWN_URL = "https://dq.10jqka.com.cn/fuyao/up_down_distribution/distribution/v2/realtime"
THS_TURNOVER_MINUTE_URL = (
    "https://dq.10jqka.com.cn/fuyao/market_analysis_api/chart/v1/get_chart_data?chart_key=turnover_minute"
)
THS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Referer": "https://q.10jqka.com.cn/",
    "Origin": "https://q.10jqka.com.cn",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

CORE_INDICES: list[tuple[str, str, str]] = [
    # (显示名称, 东财6位代码, 新浪带前缀代码)
    ("上证指数", "000001", "sh000001"),
    ("深证成指", "399001", "sz399001"),
    ("创业板指", "399006", "sz399006"),
    ("科创50", "000688", "sh000688"),
    ("沪深300", "000300", "sh000300"),
    ("中证1000", "000852", "sh000852"),
]

# 全市场成交额组成兜底：上证综指(沪市) + 深证综指(深市全市场) + 北证50(北交所)
TURNOVER_INDICES: list[tuple[str, str, str]] = [
    ("沪市", "000001", "sh000001"),
    ("深市", "399106", "sz399106"),
    ("北交", "899050", "bj899050"),
]


def is_push2_blocked() -> bool:
    return _EM_PUSH2_BLOCKED


def mark_push2_blocked(exc: Exception) -> None:
    global _EM_PUSH2_BLOCKED
    msg = str(exc)
    if any(k in msg for k in ("push2", "限流", "RemoteDisconnected", "Connection aborted", "ConnectionResetError")):
        if not _EM_PUSH2_BLOCKED:
            logger.warning("检测到东方财富 push2 限流/断连，本次运行启用熔断，后续指数行情直切新浪/官方接口")
        _EM_PUSH2_BLOCKED = True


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


def _parse_float_any(val: Any) -> float | None:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    s = str(val).strip().replace("%", "").replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def _parse_amount_yi(val: Any, unit_hint: str = "") -> float | None:
    """将金额字段统一换算为「亿元」，自动兼容字符串单位（万亿/亿/万）与纯数值量级（元/万元/亿元）。"""
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    raw_str = str(val).strip().replace(",", "")
    if not raw_str or raw_str in ("-", "--", "None", "null"):
        return None
    m = re.search(r"[+-]?\d+(?:\.\d+)?", raw_str)
    if not m:
        return None
    num = float(m.group(0))
    hint = f"{raw_str} {unit_hint or ''}".strip()

    if "万亿" in hint:
        return round(num * 10000.0, 2)
    if "亿" in hint:
        return round(num, 2)
    if "万" in hint:
        return round(num / 10000.0, 2)
    if "元" in hint:
        return round(num / 1e8, 2)

    # 无显式单位时按 A 股全市场成交额量级推断
    if abs(num) >= 1e10:  # >= 100 亿元（单位：元）
        return round(num / 1e8, 2)
    if abs(num) >= 1e6:  # >= 100 万万元 = 100 亿元（单位：万元）
        return round(num / 1e4, 2)
    return round(num, 2)


def _fetch_ths_json(url: str, desc: str, timeout: int = 12) -> dict[str, Any] | None:
    """请求同花顺公开 JSON 接口（带常规浏览器 Referer/UA 与重试）。"""

    def _do_req() -> dict[str, Any]:
        if _requests is not None:
            resp = _requests.get(url, headers=THS_HEADERS, timeout=timeout)
            resp.raise_for_status()
            data = resp.json()
        else:
            req = urllib.request.Request(url, headers=THS_HEADERS, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                raw_bytes = resp.read()
                if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                    raw_bytes = gzip.decompress(raw_bytes)
                data = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{desc} 返回非 JSON 对象")
        status_code = data.get("status_code", data.get("code"))
        if status_code not in (None, 0, "0", 200, "200"):
            raise RuntimeError(f"{desc} 状态码异常：{status_code} ({data.get('status_msg') or data.get('msg')})")
        return data

    try:
        return _retry(_do_req, desc=desc, retries=2, base_delay=1.5)
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s 请求失败：%s", desc, exc)
        return None


def _pick_first_int(mapping: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            v = _parse_float_any(mapping[key])
            if v is not None:
                return int(round(v))
    return None


def fetch_ths_up_down() -> dict[str, Any] | None:
    """从同花顺实时涨跌分布接口提取全市场上涨/下跌/平盘/涨停/跌停家数。"""
    payload = _fetch_ths_json(THS_UP_DOWN_URL, desc="同花顺涨跌家数(realtime)")
    if not payload:
        return None

    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return None

    logger.info("同花顺涨跌分布返回字段：%s", list(data.keys())[:20])

    candidates = [data]
    for sub_key in ("summary", "stat", "distribution", "overview", "realtime"):
        sub = data.get(sub_key)
        if isinstance(sub, dict):
            candidates.append(sub)

    up = down = flat = limit_up = limit_down = None
    for src in candidates:
        if up is None:
            up = _pick_first_int(src, ("up", "rise_num", "up_num", "rise", "upCount", "riseCount", "up_count"))
        if down is None:
            down = _pick_first_int(src, ("down", "fall_num", "down_num", "fall", "downCount", "fallCount", "down_count"))
        if flat is None:
            flat = _pick_first_int(src, ("flat", "flat_num", "equal_num", "unchanged", "flatCount", "flat_count"))
        if limit_up is None:
            limit_up = _pick_first_int(
                src, ("limit_up", "rise_limit_num", "up_limit", "limitUp", "zt_num", "limit_up_count")
            )
        if limit_down is None:
            limit_down = _pick_first_int(
                src, ("limit_down", "fall_limit_num", "down_limit", "limitDown", "dt_num", "limit_down_count")
            )

    if up is None or down is None:
        logger.warning("同花顺涨跌分布未解析到 up/down 字段，将回退到乐咕乐股")
        return None

    flat_val = flat if flat is not None else 0
    total = up + down + flat_val
    out: dict[str, Any] = {
        "up": up,
        "down": down,
        "flat": flat_val,
        "source": "10jqka",
    }
    if total > 0:
        out["up_ratio"] = round(up / total * 100.0, 2)
    if limit_up is not None:
        out["limit_up"] = limit_up
    if limit_down is not None:
        out["limit_down"] = limit_down
    upd = data.get("last_update_time") or data.get("update_time") or data.get("time")
    if upd:
        out["update_time"] = str(upd)

    logger.info(
        "同花顺涨跌家数获取成功：涨%d 跌%d 平%d（涨停%s 跌停%s）",
        up,
        down,
        flat_val,
        limit_up,
        limit_down,
    )
    return out


def fetch_ths_turnover() -> dict[str, Any] | None:
    """从同花顺成交额分时接口提取沪深京三市当日成交额、昨日成交额与盘中预测全天成交额（亿元）。"""
    payload = _fetch_ths_json(THS_TURNOVER_MINUTE_URL, desc="同花顺成交额分时(turnover_minute)")
    if not payload:
        return None

    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(data, dict):
        return None

    # 收集 charts.header（兼容 charts 为 dict 或 list）
    header_items: list[dict[str, Any]] = []
    header_kv: dict[str, tuple[Any, str]] = {}

    def _collect_header(obj: Any) -> None:
        if isinstance(obj, list):
            for item in obj:
                if isinstance(item, dict):
                    header_items.append(item)
                    k = str(
                        item.get("key")
                        or item.get("code")
                        or item.get("field")
                        or item.get("name")
                        or item.get("title")
                        or ""
                    ).strip()
                    v = item.get("val", item.get("value", item.get("num", item.get("data"))))
                    u = str(item.get("unit") or item.get("suffix") or item.get("title") or item.get("name") or "")
                    if k:
                        header_kv[k.lower()] = (v, u)
        elif isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(v, dict):
                    val = v.get("val", v.get("value", v.get("num")))
                    u = str(v.get("unit") or v.get("title") or "")
                    header_kv[str(k).lower()] = (val, u)
                else:
                    header_kv[str(k).lower()] = (v, "")

    charts = data.get("charts")
    if isinstance(charts, dict):
        _collect_header(charts.get("header"))
    elif isinstance(charts, list):
        for ch in charts:
            if isinstance(ch, dict):
                _collect_header(ch.get("header"))
    if "header" in data:
        _collect_header(data.get("header"))

    # 也扫描 data 顶层常见键
    for top_k in ("turnover", "turnover_pre", "turnover_change", "predict_turnover", "predict"):
        if top_k in data and top_k not in header_kv:
            header_kv[top_k] = (data[top_k], "")

    logger.info(
        "同花顺成交额返回结构：data_keys=%s, header=%s",
        list(data.keys())[:12],
        [(it.get("key") or it.get("title") or it.get("name"), it.get("val", it.get("value")), it.get("unit")) for it in header_items[:8]]
        or list(header_kv.items())[:8],
    )

    def _find_amount(exact_keys: tuple[str, ...], title_includes: tuple[str, ...], title_excludes: tuple[str, ...] = ()) -> float | None:
        for k in exact_keys:
            if k in header_kv:
                val, unit = header_kv[k]
                parsed = _parse_amount_yi(val, unit)
                if parsed is not None:
                    return parsed
        for it in header_items:
            label = f"{it.get('key', '')} {it.get('name', '')} {it.get('title', '')}".lower()
            if any(inc in label for inc in title_includes) and not any(exc in label for exc in title_excludes):
                v = it.get("val", it.get("value", it.get("num")))
                u = str(it.get("unit") or it.get("suffix") or label)
                parsed = _parse_amount_yi(v, u)
                if parsed is not None:
                    return parsed
        return None

    today_yi = _find_amount(
        ("turnover", "today_turnover", "total_turnover", "now_turnover", "amount"),
        ("今日", "成交额", "两市成交", "三市成交"),
        ("昨", "上日", "预测", "较", "同比", "变化", "增减", "差"),
    )
    prev_yi = _find_amount(
        ("turnover_pre", "pre_turnover", "yesterday_turnover", "last_turnover", "pre_amount"),
        ("昨日", "上日", "前日"),
        ("预测", "较", "同比", "变化", "增减"),
    )
    predicted_yi = _find_amount(
        ("predict_turnover", "predicted_turnover", "forecast_turnover", "est_turnover", "predict"),
        ("预测", "预估", "预计"),
    )

    change_diff_yi = _find_amount(
        ("turnover_change", "turnover_diff", "diff_turnover", "change_amount"),
        ("较昨日", "增减", "变化额"),
        ("率", "幅", "ratio", "rate"),
    )

    change_pct: float | None = None
    for k in ("predict_turnover_change_rate", "turnover_change_rate", "change_rate", "turnover_ratio", "diff_ratio"):
        if k in header_kv:
            parsed_pct = _parse_float_any(header_kv[k][0])
            if parsed_pct is not None and abs(parsed_pct) < 1000:
                change_pct = parsed_pct
                break
    if change_pct is None and prev_yi and prev_yi > 0:
        base_yi = predicted_yi if (predicted_yi and predicted_yi > 0) else today_yi
        if base_yi:
            change_pct = (base_yi - prev_yi) / prev_yi * 100.0

    if today_yi is None or today_yi <= 0:
        logger.warning("同花顺成交额分时未解析到有效当日成交额，将回退到新浪/交易所方案")
        return None

    out: dict[str, Any] = {
        "today": round(today_yi, 2),
        "source": "10jqka",
    }
    if prev_yi is not None and prev_yi > 0:
        out["prev"] = round(prev_yi, 2)
    if predicted_yi is not None and predicted_yi > 0:
        out["predicted"] = round(predicted_yi, 2)
    if change_diff_yi is not None:
        out["change_diff"] = round(change_diff_yi, 2)
    if change_pct is not None:
        out["change_pct"] = round(change_pct, 2)
    upd = data.get("last_update_time") or data.get("update_time") or data.get("date")
    if upd:
        out["update_time"] = str(upd)

    logger.info(
        "同花顺成交额获取成功：今日 %.0f 亿，昨日 %s 亿，预测全天 %s 亿（%s）",
        today_yi,
        f"{prev_yi:.0f}" if prev_yi is not None else "-",
        f"{predicted_yi:.0f}" if predicted_yi is not None else "-",
        f"{change_pct:+.2f}%" if change_pct is not None else "-",
    )
    return out


def _fetch_index_daily_df(em_code: str, sina_code: str, now_cn: dt.datetime) -> pd.DataFrame | None:
    """获取单个指数近 65 个自然日日线（含 OHLC、涨跌幅；东财可用时含成交额，熔断后直切新浪）。"""
    start_ymd = (now_cn.date() - dt.timedelta(days=65)).strftime("%Y%m%d")
    end_ymd = now_cn.date().strftime("%Y%m%d")

    em_fn = _resolve_ak("index_zh_hist_em", "index_zh_a_hist")
    if em_fn is not None and not _EM_PUSH2_BLOCKED:
        try:
            df = _retry(
                lambda: em_fn(symbol=em_code, period="daily", start_date=start_ymd, end_date=end_ymd),
                desc=f"指数日线(东财) {em_code}",
                retries=1,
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
            mark_push2_blocked(exc)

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


def _fetch_sse_day_turnover_yi(date_ymd: str) -> float | None:
    """从上交所官方日成交概况提取沪市股票总成交额（亿元）。"""
    fn = _resolve_ak("stock_deal_daily_sse", "stock_sse_deal_daily")
    if fn is None:
        return None
    try:
        df = _retry(lambda: fn(date=date_ymd), desc=f"上交所日成交 {date_ymd}", retries=1)
        if df is None or df.empty:
            return None
        key_col = df.columns[0]
        row_mask = df[key_col].astype(str).str.contains("成交金额", na=False)
        matched = df[row_mask]
        if matched.empty:
            return None
        row = matched.iloc[0]
        # 优先取“股票”汇总列（含主板A+B+科创板）
        for col in ("股票", "主板A", "合计"):
            if col in df.columns:
                val = _parse_float_any(row[col])
                if val is not None and val > 100:
                    if col == "主板A" and "科创板" in df.columns:
                        kcb = _parse_float_any(row["科创板"]) or 0.0
                        return round(val + kcb, 2)
                    return round(val, 2)
    except Exception as exc:  # noqa: BLE001
        logger.warning("上交所日成交 %s 获取失败：%s", date_ymd, exc)
    return None


def _fetch_szse_day_turnover_yi(date_ymd: str) -> float | None:
    """从深交所官方日市场概况提取深市股票总成交额（亿元）。"""
    fn = _resolve_ak("stock_summary_szse", "stock_szse_summary")
    if fn is None:
        return None
    try:
        df = _retry(lambda: fn(date=date_ymd), desc=f"深交所日概况 {date_ymd}", retries=1)
        if df is None or df.empty:
            return None
        cat_col = next((c for c in ("证券类别", "类别") if c in df.columns), df.columns[0])
        amt_col = next((c for c in ("成交金额", "总成交金额") if c in df.columns), None)
        if not amt_col:
            return None
        # 深交所“股票”行即为全深市股票总成交额（单位：元 -> 除以 1e8 得亿元）
        stock_row = df[df[cat_col].astype(str).str.strip() == "股票"]
        if not stock_row.empty:
            val = _parse_float_any(stock_row.iloc[0][amt_col])
            if val is not None and val > 0:
                return round(val / 1e8 if val > 1e6 else val, 2)
        # 兜底：主板A股 + 创业板
        sub = df[df[cat_col].astype(str).str.contains("主板A股|创业板", na=False)]
        if not sub.empty:
            vals = [_parse_float_any(v) for v in sub[amt_col]]
            total = sum(v for v in vals if v is not None)
            if total > 0:
                return round(total / 1e8 if total > 1e6 else total, 2)
    except Exception as exc:  # noqa: BLE001
        logger.warning("深交所日概况 %s 获取失败：%s", date_ymd, exc)
    return None


def _fetch_sina_spot_snapshot() -> tuple[dict[str, dict[str, float]], dict[str, float]]:
    """一次性从新浪实时指数行情获取 6 大核心指数当日实时 OHLC 及沪深京成交额（亿元）。"""
    fn = _resolve_ak("index_zh_spot_sina", "stock_zh_index_spot_sina")
    if fn is None:
        return {}, {}
    try:
        df = _retry(lambda: fn(), desc="新浪指数实时行情(OHLC+成交额)", retries=2)
        if df is None or df.empty:
            return {}, {}
        code_col = next((c for c in ("代码", "symbol") if c in df.columns), None)
        if not code_col:
            return {}, {}

        codes_lower = df[code_col].astype(str).str.lower().str.strip()
        spot_map: dict[str, dict[str, float]] = {}

        close_col = next((c for c in ("最新价", "trade", "close") if c in df.columns), None)
        pct_col = next((c for c in ("涨跌幅", "changepercent", "pct_chg") if c in df.columns), None)
        open_col = next((c for c in ("今开", "open") if c in df.columns), None)
        high_col = next((c for c in ("最高", "high") if c in df.columns), None)
        low_col = next((c for c in ("最低", "low") if c in df.columns), None)
        pre_col = next((c for c in ("昨收", "settlement", "pre_close") if c in df.columns), None)
        amt_col = next((c for c in ("成交额", "amount") if c in df.columns), None)

        if close_col:
            for _, _, sina_code in CORE_INDICES:
                matched = df[codes_lower == sina_code.lower()]
                if matched.empty:
                    continue
                row = matched.iloc[0]
                c_val = _parse_float_any(row[close_col])
                if c_val is None or c_val <= 0:
                    continue
                entry: dict[str, float] = {"close": c_val}
                for key, col in (
                    ("pct_chg", pct_col),
                    ("open", open_col),
                    ("high", high_col),
                    ("low", low_col),
                    ("prev_close", pre_col),
                ):
                    if col:
                        v = _parse_float_any(row[col])
                        if v is not None:
                            entry[key] = v
                spot_map[sina_code.lower()] = entry

        turnover_map: dict[str, float] = {}
        if amt_col:
            for label, _, sina_code in TURNOVER_INDICES:
                matched = df[codes_lower == sina_code.lower()]
                if not matched.empty:
                    val = _parse_float_any(matched.iloc[0][amt_col])
                    if val is not None and val > 0:
                        turnover_map[label] = round(val / 1e8 if val > 1e6 else val, 2)

        return spot_map, turnover_map
    except Exception as exc:  # noqa: BLE001
        logger.warning("新浪指数实时行情获取失败：%s", exc)
        return {}, {}


def _load_turnover_cache(cache_path: Path | None) -> dict[str, dict[str, float]]:
    if cache_path is None or not cache_path.exists():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_turnover_cache(cache_path: Path | None, history: dict[str, dict[str, float]]) -> None:
    if cache_path is None or not history:
        return
    # 仅保留最近 30 个交易日，防止文件膨胀
    trimmed = dict(sorted(history.items())[-30:])
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(trimmed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(cache_path)


def fetch_core_indices_and_turnover(
    now_cn: dt.datetime,
    min_delay: float,
    max_delay: float,
    output_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dt.date | None]:
    """抓取 6 大核心指数 K 线/均线 + 沪深京三市成交额与 5 日均量。"""
    index_rows: list[dict[str, Any]] = []
    cached_dfs: dict[str, pd.DataFrame] = {}
    recent_trade_dates: list[dt.date] = []
    latest_date: dt.date | None = None

    # 先一次性拉取新浪实时快照：15:02 即可补全当日收盘 OHLC，避免新浪日线 17:00 才入库导致收盘复盘滞后 1 天
    sina_spot_map, sina_today = _fetch_sina_spot_snapshot()
    _sleep(min_delay, max_delay)
    can_append_today_close = (now_cn.weekday() < 5) and (now_cn.time() >= dt.time(14, 58))

    for name, em_code, sina_code in CORE_INDICES:
        df = _fetch_index_daily_df(em_code, sina_code, now_cn)
        _sleep(min_delay, max_delay)
        if df is None or df.empty:
            continue

        # 若已收盘且历史日线滞后于今天，用新浪实时 15:00 OHLC 补齐当日 K 线（通过 昨收==前日收盘 校验，节假日不会误补）
        spot_bar = sina_spot_map.get(sina_code.lower())
        if can_append_today_close and spot_bar and df["date"].iloc[-1] < now_cn.date():
            last_close = float(df["close"].iloc[-1])
            prev_close = spot_bar.get("prev_close")
            is_new_trade_day = (
                prev_close is not None
                and abs(prev_close - last_close) <= max(0.5, last_close * 0.002)
                and (
                    abs(spot_bar["close"] - last_close) > 1e-4
                    or (spot_bar.get("open") is not None and abs(spot_bar["open"] - float(df["open"].iloc[-1])) > 1e-4)
                )
            )
            if is_new_trade_day:
                new_row = {
                    "date": now_cn.date(),
                    "open": spot_bar.get("open", spot_bar["close"]),
                    "close": spot_bar["close"],
                    "high": spot_bar.get("high", spot_bar["close"]),
                    "low": spot_bar.get("low", spot_bar["close"]),
                    "pct_chg": spot_bar.get(
                        "pct_chg",
                        ((spot_bar["close"] / prev_close - 1.0) * 100.0) if prev_close else None,
                    ),
                }
                df = pd.concat([df, pd.DataFrame([new_row])], ignore_index=True)

        cached_dfs[em_code] = df
        df["ma5"] = df["close"].rolling(5).mean()
        df["ma10"] = df["close"].rolling(10).mean()
        df["ma20"] = df["close"].rolling(20).mean()

        if em_code == "000001":
            recent_trade_dates = list(df["date"].tail(8))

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
    cache_path = (output_dir / "turnover_history.json") if output_dir is not None else None
    turnover_history = _load_turnover_cache(cache_path)

    # 优先 1：同花顺成交额分时接口（精确包含沪深京三市 + 昨日成交额 + 盘中预测全天成交额）
    ths_turnover = fetch_ths_turnover()
    _sleep(min_delay, max_delay)

    # 优先 2：如果东财 push2 未熔断，补齐近 8 日沪/深/北历史成交额
    if not _EM_PUSH2_BLOCKED:
        em_series: dict[str, pd.Series] = {}
        for label, code, sina_code in TURNOVER_INDICES:
            df = cached_dfs.get(code)
            if df is None:
                df = _fetch_index_daily_df(code, sina_code, now_cn)
                _sleep(min_delay, max_delay)
            if df is not None and "amount" in df.columns and not df["amount"].isna().all():
                em_series[label] = pd.Series(df["amount"].values / 1e8, index=df["date"]).dropna()
        if "沪市" in em_series and "深市" in em_series:
            for d in em_series["沪市"].index.intersection(em_series["深市"].index):
                sse_v = round(float(em_series["沪市"].loc[d]), 2)
                szse_v = round(float(em_series["深市"].loc[d]), 2)
                bse_v = round(float(em_series["北交"].loc[d]), 2) if ("北交" in em_series and d in em_series["北交"].index) else 0.0
                turnover_history[d.isoformat()] = {
                    "沪市": sse_v,
                    "深市": szse_v,
                    "北交": bse_v,
                    "total": round(sse_v + szse_v + bse_v, 2),
                }

    # 优先 3（抗 push2 限流主力）：结合同花顺精确三市总量 + 新浪实时沪深拆分 + 沪深交易所官方历史日成交补齐近 6 天
    target_dates = recent_trade_dates[-6:] if recent_trade_dates else ([latest_date] if latest_date else [])
    is_intraday_session = (now_cn.weekday() < 5) and (dt.time(9, 15) <= now_cn.time() < dt.time(14, 58))
    is_post_close = not is_intraday_session
    turnover_source = "sina_exchange"

    if target_dates or ths_turnover:
        if now_cn.weekday() < 5 and now_cn.time() >= dt.time(14, 58):
            today_d = now_cn.date()
        else:
            today_d = target_dates[-1] if target_dates else now_cn.date()
        today_k = today_d.isoformat()

        if ths_turnover and ths_turnover.get("today", 0) > 0:
            turnover_source = "10jqka"
            ths_total = float(ths_turnover["today"])
            today_entry: dict[str, Any] = {"total": round(ths_total, 2), "source": "10jqka"}
            if "沪市" in sina_today and "深市" in sina_today:
                sse_v = sina_today["沪市"]
                szse_v = sina_today["深市"]
                bse_v = (
                    round(max(0.0, ths_total - sse_v - szse_v), 2)
                    if (sse_v + szse_v) <= ths_total * 1.02
                    else sina_today.get("北交", 0.0)
                )
                today_entry.update({"沪市": sse_v, "深市": szse_v, "北交": bse_v})
            # 仅在收盘后（非盘中交易时段）才写入持久化历史缓存，绝不用盘中半天数据覆盖昨日收盘
            if is_post_close and ths_total > 1000:
                turnover_history[today_k] = today_entry
                prev_candidates = [d for d in target_dates if d < today_d]
                if prev_candidates and ths_turnover.get("prev", 0) > 1000:
                    prev_k = prev_candidates[-1].isoformat()
                    prev_old = turnover_history.get(prev_k, {})
                    if prev_old.get("source") != "10jqka":
                        prev_total = round(float(ths_turnover["prev"]), 2)
                        updated_prev = dict(prev_old)
                        if "沪市" in updated_prev and "深市" in updated_prev:
                            hs_sum = float(updated_prev["沪市"]) + float(updated_prev["深市"])
                            if hs_sum <= prev_total * 1.02:
                                updated_prev["北交"] = round(max(0.0, prev_total - hs_sum), 2)
                        updated_prev["total"] = prev_total
                        updated_prev["source"] = "10jqka"
                        turnover_history[prev_k] = updated_prev
        elif "沪市" in sina_today and "深市" in sina_today:
            sse_v = sina_today["沪市"]
            szse_v = sina_today["深市"]
            bse_v = sina_today.get("北交", 0.0)
            if is_post_close and (sse_v + szse_v + bse_v) > 1000:
                turnover_history[today_k] = {
                    "沪市": sse_v,
                    "深市": szse_v,
                    "北交": bse_v,
                    "total": round(sse_v + szse_v + bse_v, 2),
                }
            logger.info("新浪实时三市成交额（%s）：%.0f 亿（%s）", today_d, sse_v + szse_v + bse_v, sina_today)
        _sleep(min_delay, max_delay)

        # 仅对本地缓存中缺失的已收盘历史交易日查询上交所 + 深交所官方日概况
        for d in target_dates:
            d_str = d.isoformat()
            if is_intraday_session and d >= now_cn.date():
                continue
            if d_str in turnover_history and turnover_history[d_str].get("total", 0) > 1000:
                continue
            ymd = d.strftime("%Y%m%d")
            sse_v = _fetch_sse_day_turnover_yi(ymd)
            _sleep(0.5, 1.0)
            szse_v = _fetch_szse_day_turnover_yi(ymd)
            _sleep(0.5, 1.0)
            if sse_v is not None and szse_v is not None:
                # 交易所日概况不含北交所时，北交所留 0 并保留真实沪深总和
                turnover_history[d_str] = {
                    "沪市": sse_v,
                    "深市": szse_v,
                    "北交": 0.0,
                    "total": round(sse_v + szse_v, 2),
                }
                logger.info("官方交易所成交额（%s）：沪 %.0f + 深 %.0f = %.0f 亿", d_str, sse_v, szse_v, sse_v + szse_v)

    _save_turnover_cache(cache_path, turnover_history)

    turnover_info: dict[str, Any] | None = None
    valid_dates = sorted(k for k, v in turnover_history.items() if v.get("total", 0) > 1000)

    # 盘中强制采集（--review-mode always 且在 09:15-14:58）时，以预测全天对比昨日全天和 5 日均量
    if is_intraday_session and ths_turnover and ths_turnover.get("today", 0) > 0:
        today_amt = float(ths_turnover["today"])
        pred_amt = float(ths_turnover["predicted"]) if ths_turnover.get("predicted") else None
        prev_amt = ths_turnover.get("prev")
        if prev_amt is None and valid_dates:
            prev_amt = float(turnover_history[valid_dates[-1]]["total"])
        cmp_amt = pred_amt if pred_amt is not None else today_amt
        diff_prev = (cmp_amt - float(prev_amt)) if prev_amt else None
        pct_prev = (
            ths_turnover.get("change_pct")
            if ths_turnover.get("change_pct") is not None
            else ((diff_prev / float(prev_amt) * 100.0) if (diff_prev is not None and prev_amt) else None)
        )
        ma5_amt = (
            sum(float(turnover_history[k]["total"]) for k in valid_dates[-5:]) / min(len(valid_dates), 5)
            if valid_dates
            else None
        )
        diff_ma5 = (cmp_amt - ma5_amt) if ma5_amt else None
        pct_ma5 = (diff_ma5 / ma5_amt * 100.0) if (diff_ma5 is not None and ma5_amt) else None
        turnover_info = {
            "date": now_cn.date().isoformat(),
            "unit": "亿元",
            "source": "10jqka",
            "today": round(today_amt, 0),
            "predicted": round(pred_amt, 0) if pred_amt is not None else None,
            "prev": round(float(prev_amt), 0) if prev_amt else None,
            "diff_prev": round(diff_prev, 0) if diff_prev is not None else None,
            "pct_prev": round(pct_prev, 2) if pct_prev is not None else None,
            "ma5": round(ma5_amt, 0) if ma5_amt is not None else None,
            "diff_ma5": round(diff_ma5, 0) if diff_ma5 is not None else None,
            "pct_ma5": round(pct_ma5, 2) if pct_ma5 is not None else None,
        }
    elif len(valid_dates) >= 2:
        latest_k = valid_dates[-1]
        prev_k = valid_dates[-2]
        today_amt = float(turnover_history[latest_k]["total"])
        prev_amt = float(turnover_history[prev_k]["total"])
        diff_prev = today_amt - prev_amt
        pct_prev = (diff_prev / prev_amt * 100.0) if prev_amt > 0 else None

        last5_vals = [float(turnover_history[k]["total"]) for k in valid_dates[-5:]]
        ma5_amt = sum(last5_vals) / len(last5_vals)
        diff_ma5 = today_amt - ma5_amt
        pct_ma5 = (diff_ma5 / ma5_amt * 100.0) if ma5_amt > 0 else None

        turnover_info = {
            "date": latest_k,
            "unit": "亿元",
            "source": turnover_source,
            "today": round(today_amt, 0),
            "prev": round(prev_amt, 0),
            "diff_prev": round(diff_prev, 0),
            "pct_prev": round(pct_prev, 2) if pct_prev is not None else None,
            "ma5": round(ma5_amt, 0),
            "diff_ma5": round(diff_ma5, 0),
            "pct_ma5": round(pct_ma5, 2) if pct_ma5 is not None else None,
            "breakdown": {
                k: v for k, v in turnover_history[latest_k].items() if k in ("沪市", "深市", "北交")
            },
        }
        if ths_turnover and ths_turnover.get("predicted"):
            turnover_info["predicted"] = round(float(ths_turnover["predicted"]), 0)
        logger.info("全市场成交额汇总完成（%s）：今日 %.0f 亿，昨日 %.0f 亿，5日均量 %.0f 亿", turnover_source, today_amt, prev_amt, ma5_amt)
    elif len(valid_dates) == 1:
        latest_k = valid_dates[-1]
        today_amt = float(turnover_history[latest_k]["total"])
        turnover_info = {
            "date": latest_k,
            "unit": "亿元",
            "source": turnover_source,
            "today": round(today_amt, 0),
            "prev": None,
            "diff_prev": None,
            "pct_prev": None,
            "ma5": None,
            "diff_ma5": None,
            "pct_ma5": None,
            "breakdown": {
                k: v for k, v in turnover_history[latest_k].items() if k in ("沪市", "深市", "北交")
            },
        }
        if ths_turnover and ths_turnover.get("predicted"):
            turnover_info["predicted"] = round(float(ths_turnover["predicted"]), 0)

    return index_rows, turnover_info, latest_date


def fetch_sentiment(trade_date: dt.date, min_delay: float, max_delay: float) -> dict[str, Any]:
    """抓取涨跌比与短线情绪（同花顺实时涨跌分布优先 -> 乐咕乐股兜底 + 东财涨停/跌停/炸板/昨涨停股池）。"""
    result: dict[str, Any] = {"date": trade_date.isoformat()}
    date_ymd = trade_date.strftime("%Y%m%d")

    # 优先 1：同花顺实时涨跌分布接口
    ths_ud = fetch_ths_up_down()
    if ths_ud:
        result["up"] = ths_ud["up"]
        result["down"] = ths_ud["down"]
        result["flat"] = ths_ud["flat"]
        if "up_ratio" in ths_ud:
            result["up_ratio"] = ths_ud["up_ratio"]
        if "limit_up" in ths_ud:
            result["ths_limit_up"] = ths_ud["limit_up"]
        if "limit_down" in ths_ud:
            result["ths_limit_down"] = ths_ud["limit_down"]
        result["breadth_source"] = "10jqka"
    _sleep(min_delay, max_delay)

    # 优先 2（兜底）：若同花顺未返回涨跌家数，则回退到乐咕乐股赚钱效应
    if "up" not in result:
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
                        result["breadth_source"] = "legulegu"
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

    if "zt_non_st" not in result:
        if "legu_real_zt" in result:
            result["zt_non_st"] = result["legu_real_zt"]
        elif "ths_limit_up" in result:
            result["zt_non_st"] = result["ths_limit_up"]
    if "dt_non_st" not in result:
        if "legu_real_dt" in result:
            result["dt_non_st"] = result["legu_real_dt"]
        elif "ths_limit_down" in result:
            result["dt_non_st"] = result["ths_limit_down"]

    zt_n = result.get("zt_non_st")
    zb_n = result.get("zb_count")
    if isinstance(zt_n, int) and isinstance(zb_n, int) and (zt_n + zb_n) > 0:
        result["seal_rate"] = round(zt_n / (zt_n + zb_n) * 100.0, 2)

    return result


def fetch_hk_and_southbound(min_delay: float, max_delay: float) -> dict[str, Any]:
    """抓取港股主要指数（恒生指数、恒生科技）与南向资金 15:00 净流入。"""
    hk_info: dict[str, Any] = {}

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

    min_hsgt_fn = _resolve_ak("stock_hsgt_fund_min_em")
    if min_hsgt_fn is not None:
        try:
            df_sb = _retry(lambda: min_hsgt_fn(symbol="南向资金"), desc="南向资金分钟流向")
            if df_sb is not None and not df_sb.empty:
                time_col = next((c for c in ("时间", "time") if c in df_sb.columns), None)
                val_col = next((c for c in ("南向资金", "港股通") if c in df_sb.columns), df_sb.columns[-1])
                sub = df_sb.copy()
                if time_col:
                    t_str = sub[time_col].astype(str)
                    before_1500 = sub[t_str <= "15:00"]
                    if not before_1500.empty:
                        sub = before_1500
                vals = pd.to_numeric(sub[val_col], errors="coerce").dropna()
                if not vals.empty:
                    raw_val = float(vals.iloc[-1])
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


def fetch_intraday_pulse(
    now_cn: dt.datetime,
    min_delay: float = 1.0,
    max_delay: float = 2.0,
) -> dict[str, Any] | None:
    """盘中轻量脉搏（仅 2 次同花顺请求）：实时涨跌家数 + 沪深京成交额含预测全天。"""
    pulse: dict[str, Any] = {
        "captured_at": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
        "source": "10jqka",
    }
    turnover = fetch_ths_turnover()
    _sleep(min_delay, max_delay)
    up_down = fetch_ths_up_down()

    if turnover:
        pulse["turnover_today"] = round(float(turnover["today"]), 0)
        if turnover.get("predicted") is not None:
            pulse["turnover_predicted"] = round(float(turnover["predicted"]), 0)
        if turnover.get("prev") is not None:
            pulse["turnover_prev"] = round(float(turnover["prev"]), 0)
        if turnover.get("change_diff") is not None:
            pulse["turnover_diff"] = round(float(turnover["change_diff"]), 0)
        if turnover.get("change_pct") is not None:
            pulse["turnover_change_pct"] = turnover["change_pct"]
    if up_down:
        pulse["up"] = up_down["up"]
        pulse["down"] = up_down["down"]
        pulse["flat"] = up_down["flat"]
        if "up_ratio" in up_down:
            pulse["up_ratio"] = up_down["up_ratio"]
        if "limit_up" in up_down:
            pulse["limit_up"] = up_down["limit_up"]
        if "limit_down" in up_down:
            pulse["limit_down"] = up_down["limit_down"]

    return pulse if (turnover or up_down) else None


def fetch_market_review(
    now_cn: dt.datetime,
    min_delay: float = 1.2,
    max_delay: float = 2.5,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    """汇总抓取 4 大复盘模块，任意子模块失败不影响其余模块返回。"""
    logger.info("开始采集收盘复盘数据（核心指数/三市成交额/短线情绪/港股南向）...")
    indices, turnover, latest_date = fetch_core_indices_and_turnover(
        now_cn, min_delay, max_delay, output_dir=output_dir
    )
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
