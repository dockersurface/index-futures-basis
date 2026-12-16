#!/usr/bin/env python3
"""收盘复盘采集器，指数使用 Fuyao，市场情绪与量能沿用同花顺和东方财富接口。"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import logging
import math
import os
import random
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

try:
    import requests as _requests
except ImportError:  # pragma: no cover
    _requests = None

try:  # `python scripts/fetch_basis.py`
    from fetch_basis import (
        DEFAULT_INDEX_MCP_URL,
        FuyaoMCPClient,
        polite_sleep as _sleep,
        retry_call as _retry,
    )
except ImportError:  # `import scripts.fetch_market_review`
    from scripts.fetch_basis import (
        DEFAULT_INDEX_MCP_URL,
        FuyaoMCPClient,
        polite_sleep as _sleep,
        retry_call as _retry,
    )

logger = logging.getLogger("fetch_market_review")
CN_TZ = ZoneInfo("Asia/Shanghai")
INDEX_MCP_URL = os.getenv("FUYAO_INDEX_MCP_URL", DEFAULT_INDEX_MCP_URL)

# 展示名称、Fuyao 同花顺代码、静态页面使用的六位代码。
CORE_INDICES = [
    ("上证指数", "000001.SH", "000001"),
    ("深证成指", "399001.SZ", "399001"),
    ("创业板指", "399006.SZ", "399006"),
    ("科创50", "000688.SH", "000688"),
    ("沪深300", "000300.SH", "000300"),
    ("中证1000", "000852.SH", "000852"),
]
INDEX_THSCODES = [row[1] for row in CORE_INDICES]

# 同花顺公开接口仅承担盘中实时脉搏和成交额预测。
THS_UP_DOWN_URL = "https://dq.10jqka.com.cn/fuyao/up_down_distribution/distribution/v2/realtime"
THS_TURNOVER_MINUTE_URL = (
    "https://dq.10jqka.com.cn/fuyao/market_analysis_api/chart/v1/get_chart_data?chart_key=turnover_minute"
)
THS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Referer": "https://q.10jqka.com.cn/",
    "Origin": "https://q.10jqka.com.cn",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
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



def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(str(value).replace(",", "").replace("%", "").strip())
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _first_number(item: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        if key in item:
            value = _number(item.get(key))
            if value is not None:
                return value
    return None


def _rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("item", "items", "list", "rows", "records"):
        value = data.get(key)
        if isinstance(value, list):
            return [row for row in value if isinstance(row, dict)]
    nested = data.get("data")
    if isinstance(nested, dict):
        return _rows(nested)
    return []


def _pagination_total(data: dict[str, Any]) -> int | None:
    pagination = data.get("pagination") if isinstance(data.get("pagination"), dict) else {}
    value = data.get("total", pagination.get("total", pagination.get("total_count")))
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _as_cn_date(value: Any) -> dt.date | None:
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)) or str(value).strip().isdigit():
            number = float(value)
            unit = "ms" if abs(number) > 10_000_000_000 else "s"
            stamp = pd.to_datetime(number, unit=unit, utc=True)
        else:
            stamp = pd.to_datetime(value, utc=True)
        return stamp.tz_convert(CN_TZ).date()
    except (TypeError, ValueError, OverflowError):
        return None


def _item_date(item: dict[str, Any]) -> dt.date | None:
    for key in ("date_ms", "timestamp", "trade_date", "date", "datetime"):
        value = item.get(key)
        parsed = _as_cn_date(value)
        if parsed:
            return parsed
    return None


def _fetch_index_daily(
    mcp: FuyaoMCPClient, thscode: str, now_cn: dt.datetime
) -> list[dict[str, Any]]:
    start = dt.datetime.combine(now_cn.date() - dt.timedelta(days=65), dt.time.min, CN_TZ)
    data = _retry(
        lambda: mcp.call_tool(
            "get_a_share_index_prices_historical",
            {
                "thscode": thscode,
                "interval": "1d",
                "start": int(start.timestamp() * 1000),
                "end": int(now_cn.timestamp() * 1000),
            },
        ),
        desc=f"指数日线 {thscode}",
        retries=3,
        base_delay=1.5,
    )
    parsed: list[dict[str, Any]] = []
    for item in _rows(data):
        day = _item_date(item)
        close = _first_number(item, ("close_price", "close", "last_price", "收盘"))
        if day is None or close is None:
            continue
        parsed.append(
            {
                "date": day,
                "close": close,
                "open": _first_number(item, ("open_price", "open", "开盘")),
                "high": _first_number(item, ("high_price", "high", "最高")),
                "low": _first_number(item, ("low_price", "low", "最低")),
                "pct_chg": _first_number(
                    item,
                    ("price_change_ratio_pct", "change_pct", "pct_chg", "change_percent", "涨跌幅"),
                ),
            }
        )
    return sorted(parsed, key=lambda row: row["date"])


def _index_snapshot_map(mcp: FuyaoMCPClient) -> tuple[dict[str, dict[str, Any]], dt.date | None]:
    try:
        data = _retry(
            lambda: mcp.call_tool(
                "get_a_share_index_prices_snapshot",
                {"thscodes": ",".join(INDEX_THSCODES)},
            ),
            desc="核心指数行情快照",
            retries=3,
            base_delay=1.5,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Fuyao 指数快照获取失败，将使用历史日线：%s", exc)
        return {}, None
    snapshots = {
        str(item.get("thscode") or item.get("code") or "").upper(): item
        for item in _rows(data)
        if item.get("thscode") or item.get("code")
    }
    snap_date = _as_cn_date(data.get("timestamp") or data.get("date_ms") or data.get("date"))
    if snap_date is None and snapshots:
        snap_date = max((day for row in snapshots.values() if (day := _item_date(row))), default=None)
    return snapshots, snap_date


def _build_index_rows(
    histories: dict[str, list[dict[str, Any]]],
    snapshots: dict[str, dict[str, Any]],
    snapshot_date: dt.date | None,
) -> tuple[list[dict[str, Any]], dt.date | None]:
    output: list[dict[str, Any]] = []
    latest_date: dt.date | None = None
    for name, thscode, code in CORE_INDICES:
        history = histories.get(thscode, [])
        history_by_date = {row["date"]: dict(row) for row in history}
        snapshot = snapshots.get(thscode.upper(), {})
        current_date = _item_date(snapshot) or snapshot_date
        if current_date and (current_date in history_by_date or current_date == snapshot_date):
            current = history_by_date.get(current_date, {"date": current_date})
            current["close"] = _first_number(snapshot, ("last_price", "close_price", "price", "最新价")) or current.get("close")
            current["open"] = _first_number(snapshot, ("open_price", "open", "开盘")) or current.get("open")
            current["high"] = _first_number(snapshot, ("high_price", "high", "最高")) or current.get("high")
            current["low"] = _first_number(snapshot, ("low_price", "low", "最低")) or current.get("low")
            current["pct_chg"] = _first_number(
                snapshot,
                ("price_change_ratio_pct", "change_pct", "pct_chg", "change_percent", "涨跌幅"),
            )
            if current.get("close") is not None:
                history_by_date[current_date] = current
        ordered = sorted(history_by_date.values(), key=lambda row: row["date"])
        if not ordered:
            continue
        last = ordered[-1]
        previous = ordered[-2] if len(ordered) > 1 else None
        pct = last.get("pct_chg")
        if pct is None and previous and previous.get("close"):
            pct = (last["close"] / previous["close"] - 1.0) * 100.0
        closes = [row["close"] for row in ordered if row.get("close") is not None]
        entry = {
            "name": name,
            "code": code,
            "date": last["date"].isoformat(),
            "close": round(last["close"], 2),
            "pct_chg": round(pct, 2) if pct is not None else None,
            "open": round(last["open"], 2) if last.get("open") is not None else None,
            "high": round(last["high"], 2) if last.get("high") is not None else None,
            "low": round(last["low"], 2) if last.get("low") is not None else None,
        }
        for period in (5, 10, 20):
            recent = closes[-period:]
            entry[f"ma{period}"] = round(sum(recent) / len(recent), 2) if recent else None
        output.append(entry)
        latest_date = max(latest_date, last["date"]) if latest_date else last["date"]
    return output, latest_date


def _load_turnover_cache(cache_path: Path | None) -> dict[str, dict[str, Any]]:
    if cache_path is None or not cache_path.exists():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_turnover_cache(cache_path: Path | None, history: dict[str, dict[str, Any]]) -> None:
    if cache_path is None:
        return
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    trimmed = dict(sorted(history.items())[-30:])
    temporary = cache_path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(trimmed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(cache_path)


def _build_market_turnover(
    trade_date: dt.date,
    output_dir: Path | None,
    ths_turnover: dict[str, Any] | None,
    exchange_amounts: dict[str, float] | None = None,
    persist_history: bool = True,
    compare_predicted: bool = False,
) -> dict[str, Any] | None:
    """按原同花顺成交额接口构建量能指标，并沿用逐日历史缓存。"""
    if not ths_turnover or _number(ths_turnover.get("today")) is None or float(ths_turnover["today"]) <= 0:
        logger.warning("同花顺成交额接口没有返回有效成交额")
        return None
    today_key = trade_date.isoformat()
    today_total = float(ths_turnover["today"])
    exchange_amounts = exchange_amounts or {}
    breakdown: dict[str, float] = {}
    if "沪市" in exchange_amounts and "深市" in exchange_amounts:
        sh_value = exchange_amounts["沪市"]
        sz_value = exchange_amounts["深市"]
        if sh_value + sz_value <= today_total * 1.02:
            bj_value = round(max(0.0, today_total - sh_value - sz_value), 2)
        else:
            bj_value = exchange_amounts.get("北交", 0.0)
        breakdown = {"沪市": sh_value, "深市": sz_value, "北交": bj_value}
    cache_path = output_dir / "turnover_history.json" if output_dir is not None else None
    history = _load_turnover_cache(cache_path)
    if persist_history:
        history[today_key] = {**breakdown, "total": round(today_total, 2), "source": "10jqka"}
        _save_turnover_cache(cache_path, history)
    dates = sorted(
        key for key, value in history.items()
        if _number(value.get("total")) is not None and float(value["total"]) > 1000
    )
    prior_dates = [key for key in dates if key < today_key]
    previous_total = _number(ths_turnover.get("prev"))
    if previous_total is None and prior_dates:
        previous_total = float(history[prior_dates[-1]]["total"])
    recent = [float(history[key]["total"]) for key in dates[-5:]]
    ma5 = sum(recent) / len(recent) if recent else None
    compare_total = _number(ths_turnover.get("predicted")) if compare_predicted else None
    compare_total = compare_total if compare_total is not None and compare_total > 0 else today_total
    output: dict[str, Any] = {
        "date": today_key,
        "unit": "亿元",
        "source": "10jqka",
        "today": round(today_total, 2),
    }
    if breakdown:
        output["breakdown"] = breakdown
    if previous_total is not None and previous_total > 0:
        output["prev"] = round(previous_total, 2)
        output["diff_prev"] = round(compare_total - previous_total, 2)
        output["pct_prev"] = round((compare_total / previous_total - 1) * 100.0, 2)
    if ma5 is not None:
        output["ma5"] = round(ma5, 2)
        output["diff_ma5"] = round(compare_total - ma5, 2)
        output["pct_ma5"] = round((compare_total / ma5 - 1) * 100.0, 2) if ma5 else None
    for key in ("predicted",):
        value = _number(ths_turnover.get(key))
        if value is not None and value > 0:
            output[key] = round(value, 2)
    if ths_turnover.get("update_time"):
        output["update_time"] = ths_turnover["update_time"]
    return output


def fetch_core_indices_and_turnover(
    now_cn: dt.datetime,
    min_delay: float,
    max_delay: float,
    output_dir: Path | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, dt.date | None, dict[str, Any]]:
    """抓取 Fuyao 指数日线，并沿用同花顺接口获取成交额。"""
    index_mcp = FuyaoMCPClient(endpoint=INDEX_MCP_URL)
    histories: dict[str, list[dict[str, Any]]] = {}
    for index, (_, thscode, _) in enumerate(CORE_INDICES):
        try:
            histories[thscode] = _fetch_index_daily(index_mcp, thscode, now_cn)
        except Exception as exc:  # noqa: BLE001
            logger.warning("指数日线 %s 获取失败：%s", thscode, exc)
        if index < len(CORE_INDICES) - 1:
            _sleep(min_delay, max_delay)
    snapshots, snapshot_date = _index_snapshot_map(index_mcp)
    index_rows, latest_date = _build_index_rows(histories, snapshots, snapshot_date)
    trade_date = latest_date or snapshot_date or now_cn.date()
    turnover = _build_market_turnover(
        trade_date,
        output_dir,
        ths_turnover=fetch_ths_turnover(),
        exchange_amounts=_fetch_sina_turnover_breakdown(),
        persist_history=not (
            now_cn.weekday() < 5 and dt.time(9, 15) <= now_cn.time() < dt.time(14, 58)
        ),
        compare_predicted=(
            now_cn.weekday() < 5 and dt.time(9, 15) <= now_cn.time() < dt.time(14, 58)
        ),
    )
    breadth = fetch_ths_up_down() or {}
    if breadth:
        breadth = {key: value for key, value in breadth.items() if key != "source"}
        breadth["breadth_source"] = "10jqka"
        if "limit_up" in breadth:
            breadth["ths_limit_up"] = breadth.pop("limit_up")
        if "limit_down" in breadth:
            breadth["ths_limit_down"] = breadth.pop("limit_down")
    return index_rows, turnover, trade_date, breadth


EASTMONEY_POOL_CONFIG = {
    "zt_non_st": ("getTopicZTPool", "fbt:asc"),
    "dt_non_st": ("getTopicDTPool", "fund:asc"),
    "zb_count": ("getTopicZBPool", "fbt:asc"),
}
EASTMONEY_POOL_URL = "https://push2ex.eastmoney.com/{}"
EASTMONEY_POOL_HEADERS = {
    "User-Agent": THS_HEADERS["User-Agent"],
    "Referer": "https://quote.eastmoney.com/ztb/detail",
    "Accept": "application/json, text/plain, */*",
}
SINA_INDEX_SPOT_URL = (
    "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "Market_Center.getHQNodeDataSimple"
)


def _fetch_sina_turnover_breakdown() -> dict[str, float]:
    """沿用原新浪指数快照拆分沪深成交额，北交成交额用同花顺总额补足。"""
    params = {
        "page": "1",
        "num": "1000",
        "sort": "symbol",
        "asc": "1",
        "node": "hs_s",
        "_s_r_a": "page",
    }

    def request_snapshot() -> list[dict[str, Any]]:
        url = f"{SINA_INDEX_SPOT_URL}?{urllib.parse.urlencode(params)}"
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": THS_HEADERS["User-Agent"],
                "Referer": "https://vip.stock.finance.sina.com.cn/mkt/#hs_s",
                "Accept": "application/json, text/plain, */*",
            },
            method="GET",
        )
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8"))
        if not isinstance(data, list):
            raise ValueError("新浪指数快照返回无效数据")
        return [row for row in data if isinstance(row, dict)]

    try:
        rows = _retry(request_snapshot, desc="新浪指数成交额快照", retries=2, base_delay=1.5)
    except Exception as exc:  # noqa: BLE001
        logger.warning("新浪指数成交额快照获取失败：%s", exc)
        return {}
    code_to_exchange = {"sh000001": "沪市", "sz399106": "深市", "bj899050": "北交"}
    result: dict[str, float] = {}
    for row in rows:
        exchange = code_to_exchange.get(str(row.get("symbol") or "").lower())
        amount = _number(row.get("amount"))
        if exchange and amount is not None and amount > 0:
            result[exchange] = round(amount / 100_000_000.0 if amount > 1_000_000 else amount, 2)
    return result


def _fetch_special_pool(pool_name: str, date_ymd: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """直接请求原东方财富涨停、跌停和炸板股池接口，不通过数据包封装。"""
    if pool_name not in EASTMONEY_POOL_CONFIG:
        raise ValueError(f"未知的东方财富股池类型：{pool_name}")
    endpoint, sort = EASTMONEY_POOL_CONFIG[pool_name]
    params = {
        "ut": "7eea3edcaed734bea9cbfc24409ed989",
        "dpt": "wz.ztzt",
        "Pageindex": "0",
        "pagesize": "10000",
        "sort": sort,
        "date": date_ymd,
    }

    def request_pool() -> dict[str, Any]:
        url = f"{EASTMONEY_POOL_URL.format(endpoint)}?{urllib.parse.urlencode(params)}"
        request = urllib.request.Request(url, headers=EASTMONEY_POOL_HEADERS, method="GET")
        with urllib.request.urlopen(request, timeout=15) as response:
            data = json.loads(response.read().decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"东方财富股池 {endpoint} 返回无效数据")
        if data.get("rc") not in (None, 0):
            raise RuntimeError(f"东方财富股池 {endpoint} 状态异常：{data.get('rc')}")
        return data

    envelope = _retry(request_pool, desc=f"东方财富股池 {endpoint} {date_ymd}", retries=3, base_delay=1.5)
    pool_data = envelope.get("data")
    if not isinstance(pool_data, dict):
        return [], {"total": 0}
    rows = pool_data.get("pool") or []
    return [row for row in rows if isinstance(row, dict)], {"total": len(rows)}


def _non_st_count(rows: list[dict[str, Any]], data: dict[str, Any]) -> int | None:
    total = _pagination_total(data)
    if total is not None and len(rows) >= total:
        return sum(1 for row in rows if not _is_st_row(row))
    if rows:
        return sum(1 for row in rows if not _is_st_row(row))
    if total is not None:
        return total
    return None


def _is_st_row(row: dict[str, Any]) -> bool:
    if isinstance(row.get("is_st"), bool):
        return row["is_st"]
    name = str(
        row.get("name") or row.get("stock_name") or row.get("ths_name") or row.get("名称") or row.get("n") or ""
    )
    return "ST" in name.upper()


def _pool_max_streak(rows: list[dict[str, Any]], data: dict[str, Any]) -> int | None:
    values: list[int] = []
    for key in ("continue_day_cnt", "max_consecutive", "max_streak"):
        value = data.get(key)
        try:
            if value is not None:
                values.append(int(float(value)))
        except (TypeError, ValueError):
            pass
    keys = ("continue_day_cnt", "consecutive_days", "streak", "连板数", "连续涨停天数", "lbc")
    for row in rows:
        value = _first_number(row, keys)
        if value is not None:
            values.append(int(value))
    return max(values) if values else None


def fetch_sentiment(
    trade_date: dt.date,
    min_delay: float,
    max_delay: float,
    breadth: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """用同花顺市场广度和东方财富涨跌停股池生成短线情绪指标。"""
    result: dict[str, Any] = {"date": trade_date.isoformat()}
    if breadth:
        result.update(breadth)
    else:
        ths_up_down = fetch_ths_up_down()
        if ths_up_down:
            result.update({key: value for key, value in ths_up_down.items() if key != "source"})
            result["breadth_source"] = "10jqka_fallback"
            if "limit_up" in result:
                result["ths_limit_up"] = result.pop("limit_up")
            if "limit_down" in result:
                result["ths_limit_down"] = result.pop("limit_down")

    date_ymd = trade_date.strftime("%Y%m%d")
    pool_specs = ("zt_non_st", "dt_non_st", "zb_count")
    for pool_index, field in enumerate(pool_specs):
        try:
            rows, data = _fetch_special_pool(field, date_ymd)
            value = _non_st_count(rows, data) if field in ("zt_non_st", "dt_non_st") else len(rows)
            result[field] = value
            if field == "zt_non_st":
                max_streak = _pool_max_streak(rows, data)
                if max_streak is not None:
                    result["max_consecutive"] = max_streak
        except Exception as exc:  # noqa: BLE001
            logger.warning("东方财富股池 %s 获取失败：%s", field, exc)
        if pool_index < len(pool_specs) - 1:
            _sleep(min_delay, max_delay)
    zt = result.get("zt_non_st")
    broken = result.get("zb_count")
    if isinstance(zt, int) and isinstance(broken, int) and zt + broken > 0:
        result["seal_rate"] = round(zt / (zt + broken) * 100.0, 2)
    return result


def fetch_intraday_pulse(
    now_cn: dt.datetime,
    min_delay: float = 1.0,
    max_delay: float = 2.0,
) -> dict[str, Any] | None:
    """盘中仅调用两次同花顺轻量接口，不扫描全市场快照。"""
    pulse: dict[str, Any] = {
        "captured_at": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
        "source": "10jqka",
    }
    turnover = fetch_ths_turnover()
    _sleep(min_delay, max_delay)
    up_down = fetch_ths_up_down()
    if turnover:
        pulse["turnover_today"] = round(float(turnover["today"]))
        if turnover.get("predicted") is not None:
            pulse["turnover_predicted"] = round(float(turnover["predicted"]))
        if turnover.get("prev") is not None:
            pulse["turnover_prev"] = round(float(turnover["prev"]))
        if turnover.get("change_diff") is not None:
            pulse["turnover_diff"] = round(float(turnover["change_diff"]))
        if turnover.get("change_pct") is not None:
            pulse["turnover_change_pct"] = turnover["change_pct"]
    if up_down:
        for key in ("up", "down", "flat", "up_ratio", "limit_up", "limit_down"):
            if key in up_down:
                pulse[key] = up_down[key]
    return pulse if (turnover or up_down) else None


def fetch_market_review(
    now_cn: dt.datetime,
    min_delay: float = 1.2,
    max_delay: float = 2.5,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    """汇总 Fuyao 指数、A股行情与涨跌停股池。"""
    logger.info("开始采集收盘复盘数据（Fuyao 指数与 A 股行情）")
    indices, turnover, latest_date, breadth = fetch_core_indices_and_turnover(
        now_cn, min_delay, max_delay, output_dir=output_dir
    )
    trade_date = latest_date or now_cn.date()
    sentiment = fetch_sentiment(trade_date, min_delay, max_delay, breadth=breadth)
    return {
        "captured_at": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
        "trade_date": trade_date.isoformat(),
        "core_indices": indices,
        "market_turnover": turnover,
        "sentiment": sentiment,
        "hk_snapshot": {},
    }
