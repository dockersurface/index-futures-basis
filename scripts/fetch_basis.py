#!/usr/bin/env python3
"""抓取 A 股四大股指期货（IH/IF/IC/IM）与对应现货指数 1 分钟数据及近 5 日 15:00 收盘期差。

数据接口（自动兼容 AKShare 1.20.45+ 新接口名与旧版接口名）：
- 期货 1 分钟行情：ak.futures_zh_min_sina（旧名 futures_zh_minute_sina）
- 期货日线行情：ak.futures_zh_daily_sina
- 现货 1 分钟行情：ak.index_zh_hist_min_em（旧名 index_zh_a_hist_min_em），超时回退 ak.stock_zh_a_hist_min_sina
- 现货日线行情：ak.index_zh_hist_em（旧名 index_zh_a_hist），超时回退 ak.index_zh_daily_sina

输出文件：
- docs/data/basis.json            供静态网页与 Streamlit 读取的结构化数据
- docs/data/basis_latest.csv      最近两日 1 分钟对齐期差 CSV
- docs/data/basis_daily_1500.csv  近 5 个交易日 15:00 收盘期差对比 CSV
"""

from __future__ import annotations

import argparse
import calendar
import datetime as dt
import json
import logging
import random
import sys
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import akshare as ak
import pandas as pd

CN_TZ = ZoneInfo("Asia/Shanghai")

FUTURES_NAME_MAP: dict[str, str] = {
    "000016": "IH",
    "000300": "IF",
    "000905": "IC",
    "000852": "IM",
}

INDEX_NAME_MAP: dict[str, str] = {
    "000016": "上证50",
    "000300": "沪深300",
    "000905": "中证500",
    "000852": "中证1000",
}

SINA_SPOT_SYMBOL_MAP: dict[str, str] = {
    "000016": "sh000016",
    "000300": "sh000300",
    "000905": "sh000905",
    "000852": "sh000852",
}

CONTRACT_ROLES = ("当月", "次月", "季月")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("fetch_basis")


def third_friday(year: int, month: int) -> dt.date:
    """返回指定年月的第三个星期五（中金所股指期货常规交割日）。"""
    cal = calendar.monthcalendar(year, month)
    fridays = [week[calendar.FRIDAY] for week in cal if week[calendar.FRIDAY] != 0]
    return dt.date(year, month, fridays[2])


def resolve_input_month(now_cn: dt.datetime, auto_roll: bool = True) -> int:
    """根据北京时间推算 YYMM；若已过当月第三个周五，自动顺延至下月。"""
    year = now_cn.year
    month = now_cn.month
    if auto_roll and now_cn.date() > third_friday(year, month):
        month += 1
        if month > 12:
            month = 1
            year += 1
        logger.info("当前日期已过本月交割日（第三个周五），基准合约自动换月为 %02d%02d", year % 100, month)
    return (year % 100) * 100 + month


def update_futures_contracts(input_month: int) -> dict[str, list[str]]:
    """根据 YYMM 生成四大股指期货的当月、次月、季月合约代码。"""
    futures_dict: dict[str, list[str]] = {}
    year = input_month // 100
    month = input_month % 100

    current = f"{year % 100:02d}{month:02d}"
    next_month = (month % 12) + 1
    next_month_year = year + (month // 12)
    nxt = f"{next_month_year % 100:02d}{next_month:02d}"

    if month == 1:
        quarter = f"{year % 100:02d}03"
    elif month in (11, 12):
        quarter = f"{(year + 1) % 100:02d}03"
    elif month in (2, 3, 4):
        quarter = f"{year % 100:02d}06"
    elif month in (5, 6, 7):
        quarter = f"{year % 100:02d}09"
    else:
        quarter = f"{year % 100:02d}12"

    for code, prefix in FUTURES_NAME_MAP.items():
        futures_dict[code] = [f"{prefix}{current}", f"{prefix}{nxt}", f"{prefix}{quarter}"]
    return futures_dict


def get_last_two_dates(timestamps: list[pd.DatetimeIndex]) -> list[dt.date]:
    """从多个时间索引中提取最近两个交易日。"""
    unique_dates: set[dt.date] = set()
    for idx in timestamps:
        if len(idx) > 0:
            unique_dates.update(idx.date)
    sorted_dates = sorted(unique_dates)
    return sorted_dates[-2:] if len(sorted_dates) >= 2 else sorted_dates


DEFAULT_MIN_DELAY = 1.2
DEFAULT_MAX_DELAY = 2.5


def polite_sleep(min_delay: float = DEFAULT_MIN_DELAY, max_delay: float = DEFAULT_MAX_DELAY) -> None:
    """在请求之间进行随机化休眠，降低连续请求触发风控的概率。"""
    low = max(0.0, min_delay)
    high = max(low, max_delay)
    if high > 0:
        time.sleep(random.uniform(low, high))


def resolve_ak_func(*names: str):
    """优先使用 AKShare 1.20.45+ 新接口名，同时兼容旧版接口名。"""
    for name in names:
        fn = getattr(ak, name, None)
        if callable(fn):
            return fn
    raise AttributeError(f"akshare 中未找到以下任一接口：{', '.join(names)}")


def retry_call(fn, desc: str, retries: int = 3, base_delay: float = 2.0):
    """带随机抖动的指数退避重试（接口名缺失等 AttributeError 直接抛出不重试）。"""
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
                logger.error("%s 在 %d 次尝试后仍失败：%s", desc, retries, exc)
    assert last_exc is not None
    raise last_exc


def fetch_futures_minute(contract: str) -> pd.Series | None:
    """获取单个期货合约 1 分钟收盘价序列（兼容 AKShare 1.20.45+ futures_zh_min_sina）。"""
    fn = resolve_ak_func("futures_zh_min_sina", "futures_zh_minute_sina")
    try:
        df = retry_call(
            lambda: fn(symbol=contract, period="1"),
            desc=f"期货 {contract}",
        )
    except Exception:  # noqa: BLE001
        return None

    if df is None or df.empty:
        logger.warning("期货 %s 返回数据为空", contract)
        return None

    ts_col = next((c for c in ("datetime", "时间", "day") if c in df.columns), None)
    close_col = next((c for c in ("close", "收盘") if c in df.columns), None)
    if not ts_col or not close_col:
        logger.warning("期货 %s 缺少必要列，实际列为：%s", contract, list(df.columns))
        return None

    series = pd.Series(
        pd.to_numeric(df[close_col], errors="coerce").values,
        index=pd.to_datetime(df[ts_col]),
        name=contract,
    ).dropna()
    series = series[~series.index.duplicated(keep="last")].sort_index()
    return series


_EM_PUSH2_BLOCKED = False


def _mark_push2_if_blocked(exc: Exception) -> None:
    global _EM_PUSH2_BLOCKED
    msg = str(exc)
    if any(k in msg for k in ("push2", "限流", "RemoteDisconnected", "Connection aborted", "ConnectionResetError")):
        if not _EM_PUSH2_BLOCKED:
            logger.warning("检测到东财 push2 限流/断连，本次运行启用熔断，后续现货直接走新浪接口")
        _EM_PUSH2_BLOCKED = True


def fetch_spot_minute(spot_code: str, last_two_dates: list[dt.date]) -> pd.Series | None:
    """获取现货指数 1 分钟收盘价（优先东财 index_zh_hist_min_em，限流立即熔断回退新浪 stock_zh_a_hist_min_sina）。"""
    start_dt = last_two_dates[0].strftime("%Y-%m-%d 00:00:00")
    end_dt = last_two_dates[-1].strftime("%Y-%m-%d 23:59:59")

    # 1. 主接口：东方财富（1.20.45+ 更名为 index_zh_hist_min_em；单次失败若触发 push2 限流立即熔断）
    if not _EM_PUSH2_BLOCKED:
        try:
            em_fn = resolve_ak_func("index_zh_hist_min_em", "index_zh_a_hist_min_em")
            df_spot = retry_call(
                lambda: em_fn(
                    symbol=spot_code, period="1", start_date=start_dt, end_date=end_dt
                ),
                desc=f"现货(东财) {spot_code}",
                retries=1,
                base_delay=2.0,
            )
            if df_spot is not None and not df_spot.empty:
                ts_col = next((c for c in ("时间", "datetime", "day") if c in df_spot.columns), None)
                close_col = next((c for c in ("收盘", "close") if c in df_spot.columns), None)
                if ts_col and close_col:
                    series = pd.Series(
                        pd.to_numeric(df_spot[close_col], errors="coerce").values,
                        index=pd.to_datetime(df_spot[ts_col]),
                        name=spot_code,
                    ).dropna()
                    series = series[~series.index.duplicated(keep="last")].sort_index()
                    if not series.empty:
                        return series
        except Exception as exc:  # noqa: BLE001
            _mark_push2_if_blocked(exc)
            logger.warning("现货(东财) %s 获取失败，切换新浪回退接口：%s", spot_code, exc)

    # 2. 回退接口：新浪分钟数据（1.20.45+ 更名为 stock_zh_a_hist_min_sina）
    sina_symbol = SINA_SPOT_SYMBOL_MAP.get(spot_code)
    if not sina_symbol:
        return None

    try:
        sina_fn = resolve_ak_func("stock_zh_a_hist_min_sina", "stock_zh_a_minute")
        df_fb = retry_call(
            lambda: sina_fn(symbol=sina_symbol, period="1"),
            desc=f"现货(新浪回退) {sina_symbol}",
            retries=2,
            base_delay=2.0,
        )
        if df_fb is not None and not df_fb.empty:
            ts_col = next((c for c in ("day", "datetime", "时间") if c in df_fb.columns), None)
            close_col = next((c for c in ("close", "收盘") if c in df_fb.columns), None)
            if ts_col and close_col:
                series = pd.Series(
                    pd.to_numeric(df_fb[close_col], errors="coerce").values,
                    index=pd.to_datetime(df_fb[ts_col]),
                    name=spot_code,
                ).dropna()
                series = series[~series.index.duplicated(keep="last")].sort_index()
                date_set = set(last_two_dates)
                series = series[[d in date_set for d in series.index.date]]
                if not series.empty:
                    logger.info("现货(新浪回退) %s 获取成功，共 %d 条", sina_symbol, len(series))
                    return series
    except Exception as exc:  # noqa: BLE001
        logger.error("现货(新浪回退) %s 也失败：%s", sina_symbol, exc)

    return None


DAILY_COMPARE_DAYS = 5


def extract_minute_1500(series: pd.Series | None) -> dict[dt.date, float]:
    """从 1 分钟序列中提取每个交易日 15:00（14:55~15:00 最后一根）收盘价。"""
    if series is None or series.empty:
        return {}
    result: dict[dt.date, float] = {}
    for trade_date, group in series.groupby(series.index.date):
        near_close = group[
            (group.index.time >= dt.time(14, 55)) & (group.index.time <= dt.time(15, 0))
        ]
        if not near_close.empty:
            result[trade_date] = round(float(near_close.iloc[-1]), 2)
    return result


def fetch_futures_daily_close(contract: str) -> dict[dt.date, float]:
    """当 1 分钟行情不足 5 个交易日时，拉取新浪期货日线收盘价（中金所股指期货 15:00 收盘）。"""
    try:
        fn = resolve_ak_func("futures_zh_daily_sina")
        df = retry_call(
            lambda: fn(symbol=contract),
            desc=f"期货日线 {contract}",
            retries=2,
            base_delay=2.0,
        )
    except Exception:  # noqa: BLE001
        return {}

    if df is None or df.empty:
        return {}

    date_col = next((c for c in ("date", "日期") if c in df.columns), None)
    close_col = next((c for c in ("close", "收盘") if c in df.columns), None)
    if not date_col or not close_col:
        return {}

    sub = df.tail(15)
    dates = pd.to_datetime(sub[date_col], errors="coerce")
    closes = pd.to_numeric(sub[close_col], errors="coerce")
    result: dict[dt.date, float] = {}
    for d, c in zip(dates, closes):
        if pd.notna(d) and pd.notna(c):
            result[d.date()] = round(float(c), 2)
    return result


def fetch_spot_daily_close(spot_code: str, now_cn: dt.datetime) -> dict[dt.date, float]:
    """拉取现货指数近 25 个自然日的日线收盘价（15:00 收盘），优先东财、限流立即熔断回退新浪。"""
    start_ymd = (now_cn.date() - dt.timedelta(days=25)).strftime("%Y%m%d")
    end_ymd = now_cn.date().strftime("%Y%m%d")

    # 1. 主接口：东方财富日线（1.20.45+ 更名为 index_zh_hist_em）
    if not _EM_PUSH2_BLOCKED:
        try:
            em_fn = resolve_ak_func("index_zh_hist_em", "index_zh_a_hist")
            df = retry_call(
                lambda: em_fn(
                    symbol=spot_code, period="daily", start_date=start_ymd, end_date=end_ymd
                ),
                desc=f"现货日线(东财) {spot_code}",
                retries=1,
                base_delay=2.0,
            )
            if df is not None and not df.empty:
                date_col = next((c for c in ("日期", "date") if c in df.columns), None)
                close_col = next((c for c in ("收盘", "close") if c in df.columns), None)
                if date_col and close_col:
                    dates = pd.to_datetime(df[date_col], errors="coerce")
                    closes = pd.to_numeric(df[close_col], errors="coerce")
                    result = {
                        d.date(): round(float(c), 2)
                        for d, c in zip(dates, closes)
                        if pd.notna(d) and pd.notna(c)
                    }
                    if result:
                        return result
        except Exception as exc:  # noqa: BLE001
            _mark_push2_if_blocked(exc)
            logger.warning("现货日线(东财) %s 获取失败，切换新浪日线回退：%s", spot_code, exc)

    # 2. 回退接口：新浪指数日线（1.20.45+ 更名为 index_zh_daily_sina）
    sina_symbol = SINA_SPOT_SYMBOL_MAP.get(spot_code)
    if not sina_symbol:
        return {}

    try:
        sina_fn = resolve_ak_func("index_zh_daily_sina", "stock_zh_index_daily")
        df_fb = retry_call(
            lambda: sina_fn(symbol=sina_symbol),
            desc=f"现货日线(新浪回退) {sina_symbol}",
            retries=2,
            base_delay=2.0,
        )
        if df_fb is not None and not df_fb.empty:
            date_col = next((c for c in ("date", "日期") if c in df_fb.columns), None)
            close_col = next((c for c in ("close", "收盘") if c in df_fb.columns), None)
            if date_col and close_col:
                sub = df_fb.tail(15)
                dates = pd.to_datetime(sub[date_col], errors="coerce")
                closes = pd.to_numeric(sub[close_col], errors="coerce")
                return {
                    d.date(): round(float(c), 2)
                    for d, c in zip(dates, closes)
                    if pd.notna(d) and pd.notna(c)
                }
    except Exception as exc:  # noqa: BLE001
        logger.error("现货日线(新浪回退) %s 也失败：%s", sina_symbol, exc)

    return {}


def build_payload(
    input_month: int,
    now_cn: dt.datetime,
    min_delay: float = DEFAULT_MIN_DELAY,
    max_delay: float = DEFAULT_MAX_DELAY,
) -> tuple[dict[str, Any], pd.DataFrame, pd.DataFrame]:
    """执行完整抓取流程，返回 JSON payload 与扁平 CSV DataFrame。"""
    futures_dict = update_futures_contracts(input_month)
    logger.info(
        "基准月份=%d，请求随机间隔=%.1f~%.1fs，目标合约：%s",
        input_month,
        min_delay,
        max_delay,
        futures_dict,
    )

    # 1. 一次性拉取全部期货合约（避免原脚本重复拉取两遍）
    raw_futures: dict[str, pd.Series] = {}
    all_contracts = [c for contracts in futures_dict.values() for c in contracts]
    for i, contract in enumerate(all_contracts):
        s = fetch_futures_minute(contract)
        if s is not None and not s.empty:
            raw_futures[contract] = s
            logger.info("期货 %s 获取成功：%d 条（%s ~ %s）", contract, len(s), s.index[0], s.index[-1])
        if i < len(all_contracts) - 1:
            polite_sleep(min_delay, max_delay)

    if not raw_futures:
        raise RuntimeError("未能获取到任何期货合约数据，终止更新以保护已有数据。")

    last_two_dates = get_last_two_dates([s.index for s in raw_futures.values()])
    if not last_two_dates:
        raise RuntimeError("无法提取有效交易日期。")
    logger.info("提取最新交易日：%s", [d.isoformat() for d in last_two_dates])

    date_set = set(last_two_dates)

    # 2. 按最新两天过滤期货数据
    filtered_futures: dict[str, pd.Series] = {}
    for contract, s in raw_futures.items():
        mask = [d in date_set for d in s.index.date]
        sub = s.loc[mask]
        if not sub.empty:
            filtered_futures[contract] = sub

    # 3. 拉取现货 1 分钟数据（在期货与现货阶段之间先做一次随机间隔）
    polite_sleep(min_delay, max_delay)
    spot_data: dict[str, pd.Series] = {}
    spot_codes = list(futures_dict.keys())
    for i, spot_code in enumerate(spot_codes):
        s = fetch_spot_minute(spot_code, last_two_dates)
        if s is not None and not s.empty:
            spot_data[spot_code] = s
            logger.info("现货 %s (%s) 获取成功：%d 条", spot_code, INDEX_NAME_MAP[spot_code], len(s))
        if i < len(spot_codes) - 1:
            polite_sleep(min_delay, max_delay)

    if not spot_data:
        raise RuntimeError("未能获取到任何现货指数数据，终止更新以保护已有数据。")

    # 3.5 构建近 5 个交易日 15:00 收盘价（优先复用已抓取的 1 分钟 15:00 点，不足 5 天时补拉日线）
    is_after_close = now_cn.time() >= dt.time(15, 0)

    def filter_eligible_dates(price_map: dict[dt.date, float], minute_map: dict[dt.date, float]) -> dict[dt.date, float]:
        merged = {
            d: v
            for d, v in price_map.items()
            if d < now_cn.date() or (d == now_cn.date() and is_after_close)
        }
        # 1 分钟里真实存在的 15:00 收盘点优先级最高（例如刚过 15:00 日线尚未刷新时）
        merged.update(minute_map)
        return merged

    futures_1500_map: dict[str, dict[dt.date, float]] = {}
    for contract in all_contracts:
        min_1500 = extract_minute_1500(raw_futures.get(contract))
        daily_map: dict[dt.date, float] = {}
        # 若 1 分钟数据不足 5+1 个交易日（多留 1 天算第 1 天的较前日变化），补拉新浪期货日线
        if len(min_1500) < DAILY_COMPARE_DAYS + 1:
            polite_sleep(min_delay, max_delay)
            daily_map = fetch_futures_daily_close(contract)
        futures_1500_map[contract] = filter_eligible_dates(daily_map, min_1500)

    spot_1500_map: dict[str, dict[dt.date, float]] = {}
    for spot_code in spot_codes:
        min_1500 = extract_minute_1500(spot_data.get(spot_code))
        polite_sleep(min_delay, max_delay)
        daily_map = fetch_spot_daily_close(spot_code, now_cn)
        spot_1500_map[spot_code] = filter_eligible_dates(daily_map, min_1500)

    # 4. 对齐并计算每组期差（futures - spot）
    groups_payload: list[dict[str, Any]] = []
    csv_rows: list[dict[str, Any]] = []
    daily_csv_rows: list[dict[str, Any]] = []
    total_points = 0

    for spot_code, contracts in futures_dict.items():
        spot_series = spot_data.get(spot_code)
        series_map: dict[str, Any] = {}
        contract_labels = {
            c: CONTRACT_ROLES[i] if i < len(CONTRACT_ROLES) else f"合约{i + 1}"
            for i, c in enumerate(contracts)
        }

        latest_spot: float | None = None
        latest_time: str | None = None
        if spot_series is not None and not spot_series.empty:
            latest_spot = round(float(spot_series.iloc[-1]), 2)
            latest_time = spot_series.index[-1].strftime("%Y-%m-%d %H:%M")

        for contract in contracts:
            fut_series = filtered_futures.get(contract)
            if spot_series is None or fut_series is None:
                continue

            aligned = pd.concat(
                [spot_series.rename("spot"), fut_series.rename("fut")], axis=1
            ).dropna()
            if aligned.empty:
                continue

            aligned["basis"] = aligned["fut"] - aligned["spot"]
            points = [
                [
                    ts.strftime("%Y-%m-%d %H:%M"),
                    round(float(row.spot), 2),
                    round(float(row.fut), 2),
                    round(float(row.basis), 2),
                ]
                for ts, row in aligned.iterrows()
            ]
            total_points += len(points)

            basis_vals = aligned["basis"]
            series_map[contract] = {
                "role": contract_labels[contract],
                "latest_time": points[-1][0],
                "latest_spot": points[-1][1],
                "latest_futures": points[-1][2],
                "latest_basis": points[-1][3],
                "stats": {
                    "max": round(float(basis_vals.max()), 2),
                    "min": round(float(basis_vals.min()), 2),
                    "mean": round(float(basis_vals.mean()), 2),
                    "count": len(points),
                },
                "points": points,
            }

            for ts_str, sp, ft, bs in points:
                csv_rows.append(
                    {
                        "timestamp": ts_str,
                        "spot_code": spot_code,
                        "index_name": INDEX_NAME_MAP[spot_code],
                        "contract": contract,
                        "role": contract_labels[contract],
                        "spot_close": sp,
                        "futures_close": ft,
                        "basis": bs,
                    }
                )

        # 构造该指数近 5 个交易日 15:00 收盘期差对比
        spot_daily = spot_1500_map.get(spot_code, {})
        common_dates_set: set[dt.date] = set()
        for contract in contracts:
            common_dates_set.update(spot_daily.keys() & futures_1500_map.get(contract, {}).keys())
        sorted_all_dates = sorted(common_dates_set)
        compare_dates = sorted_all_dates[-DAILY_COMPARE_DAYS:]
        prev_day_before_window = (
            sorted_all_dates[-DAILY_COMPARE_DAYS - 1]
            if len(sorted_all_dates) > DAILY_COMPARE_DAYS
            else None
        )

        daily_contracts_payload: dict[str, list[dict[str, Any]]] = {}
        for contract in contracts:
            fut_daily = futures_1500_map.get(contract, {})
            prev_basis: float | None = None
            if (
                prev_day_before_window is not None
                and prev_day_before_window in spot_daily
                and prev_day_before_window in fut_daily
            ):
                prev_basis = round(fut_daily[prev_day_before_window] - spot_daily[prev_day_before_window], 2)

            rows_1500: list[dict[str, Any]] = []
            for d in compare_dates:
                if d not in spot_daily or d not in fut_daily:
                    continue
                sp = spot_daily[d]
                ft = fut_daily[d]
                bs = round(ft - sp, 2)
                chg = round(bs - prev_basis, 2) if prev_basis is not None else None
                prev_basis = bs
                d_str = d.isoformat()
                rows_1500.append(
                    {
                        "date": d_str,
                        "spot": sp,
                        "futures": ft,
                        "basis": bs,
                        "change": chg,
                    }
                )
                daily_csv_rows.append(
                    {
                        "date": d_str,
                        "time": "15:00",
                        "spot_code": spot_code,
                        "index_name": INDEX_NAME_MAP[spot_code],
                        "contract": contract,
                        "role": contract_labels[contract],
                        "spot_close": sp,
                        "futures_close": ft,
                        "basis": bs,
                        "basis_change": chg,
                    }
                )
            daily_contracts_payload[contract] = rows_1500

        daily_1500 = {
            "dates": [d.isoformat() for d in compare_dates],
            "spot": {d.isoformat(): spot_daily[d] for d in compare_dates if d in spot_daily},
            "contracts": daily_contracts_payload,
        }

        groups_payload.append(
            {
                "spot_code": spot_code,
                "name": INDEX_NAME_MAP[spot_code],
                "prefix": FUTURES_NAME_MAP[spot_code],
                "contracts": contracts,
                "contract_labels": contract_labels,
                "latest_spot": latest_spot,
                "latest_time": latest_time,
                "series": series_map,
                "daily_1500": daily_1500,
            }
        )

    if total_points == 0:
        raise RuntimeError("现货与期货时间序列对齐后数据点为 0，终止写入。")

    payload: dict[str, Any] = {
        "schema_version": 2,
        "is_sample": False,
        "updated_at": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": "Asia/Shanghai",
        "input_month": input_month,
        "trading_dates": [d.isoformat() for d in last_two_dates],
        "daily_compare_days": DAILY_COMPARE_DAYS,
        "default_params": {
            "rolling_window": 3,
            "resample_minutes": 5,
        },
        "groups": groups_payload,
    }
    csv_df = pd.DataFrame(csv_rows)
    daily_csv_df = pd.DataFrame(daily_csv_rows)
    return payload, csv_df, daily_csv_df


def _pad_cjk(text: str, width: int) -> str:
    """按东亚宽字符对齐文本，确保纯文本表格列整齐。"""
    disp_len = sum(2 if ord(ch) > 127 else 1 for ch in text)
    return text + " " * max(1, width - disp_len)


def build_compact_outputs(
    payload: dict[str, Any],
    market_review: dict[str, Any] | None = None,
    intraday_pulse: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """根据完整 payload 与复盘数据生成极简 latest.json 与 summary.txt，防止网页读取工具截断。"""
    groups = payload.get("groups", [])
    order = ("IH", "IF", "IC", "IM")
    group_by_prefix = {g["prefix"]: g for g in groups}

    near_contracts: dict[str, str] = {}
    latest_spot: dict[str, float | None] = {}
    latest_basis: dict[str, float | None] = {}
    all_dates: set[str] = set()
    daily_near_map: dict[str, dict[str, float]] = {}

    for prefix in order:
        g = group_by_prefix.get(prefix)
        if not g:
            continue
        contracts = g.get("contracts") or []
        near_c = contracts[0] if contracts else ""
        if near_c:
            near_contracts[prefix] = near_c
            latest_basis[prefix] = g.get("series", {}).get(near_c, {}).get("latest_basis")
        latest_spot[prefix] = g.get("latest_spot")

        d1500 = g.get("daily_1500") or {}
        entries = d1500.get("contracts", {}).get(near_c, [])
        by_date = {item["date"]: item["basis"] for item in entries if "date" in item and "basis" in item}
        daily_near_map[prefix] = by_date
        all_dates.update(by_date.keys())

    # 按日期倒序（最新交易日在最前），与外部定时任务读取习惯一致
    sorted_dates_desc = sorted(all_dates, reverse=True)[:DAILY_COMPARE_DAYS]
    close_1500_basis_5d: list[dict[str, Any]] = []
    for d in sorted_dates_desc:
        row: dict[str, Any] = {"date": d}
        for prefix in order:
            if d in daily_near_map.get(prefix, {}):
                row[prefix] = daily_near_map[prefix][d]
        close_1500_basis_5d.append(row)

    latest_json: dict[str, Any] = {
        "updated_at": payload.get("updated_at"),
        "input_month": payload.get("input_month"),
        "near_contracts": near_contracts,
        "latest_spot": latest_spot,
        "latest_basis": latest_basis,
        "close_1500_basis_5d": close_1500_basis_5d,
    }
    if intraday_pulse:
        latest_json["intraday_pulse"] = intraday_pulse
    if market_review:
        latest_json["market_review"] = market_review

    def fmt_val(v: float | None, signed: bool = True, digits: int = 2) -> str:
        if not isinstance(v, (int, float)):
            return "-"
        return f"{v:+.{digits}f}" if signed else f"{v:.{digits}f}"

    def fmt_pct(v: float | None) -> str:
        return f"{v:+.2f}%" if isinstance(v, (int, float)) else "-"

    def fmt_int(v: float | int | None, signed: bool = False) -> str:
        if not isinstance(v, (int, float)):
            return "-"
        return f"{int(round(v)):+d}" if signed else f"{int(round(v))}"

    lines = [
        f"updated_at: {payload.get('updated_at')} ({payload.get('timezone', 'Asia/Shanghai')})",
        "near_contracts: " + " ".join(f"{k}={v}" for k, v in near_contracts.items()),
    ]

    # 1. 核心指数 K 线与均线
    core_indices = (market_review or {}).get("core_indices") or []
    if core_indices:
        lines.append("")
        lines.append("[核心指数 K线与均线（15:00收盘）]")
        lines.append(
            f"{_pad_cjk('指数', 10)}{'收盘':>9} {'涨跌幅':>8} {'开盘':>9} {'最高':>9} {'最低':>9} {'MA5':>9} {'MA10':>9} {'MA20':>9}"
        )
        for item in core_indices:
            lines.append(
                f"{_pad_cjk(item['name'], 10)}"
                f"{fmt_val(item.get('close'), signed=False):>9} "
                f"{fmt_pct(item.get('pct_chg')):>8} "
                f"{fmt_val(item.get('open'), signed=False):>9} "
                f"{fmt_val(item.get('high'), signed=False):>9} "
                f"{fmt_val(item.get('low'), signed=False):>9} "
                f"{fmt_val(item.get('ma5'), signed=False):>9} "
                f"{fmt_val(item.get('ma10'), signed=False):>9} "
                f"{fmt_val(item.get('ma20'), signed=False):>9}"
            )

    # 2. 全市场成交额
    turnover = (market_review or {}).get("market_turnover")
    if isinstance(turnover, dict) and turnover.get("today") is not None:
        lines.append("")
        lines.append("[全市场成交额（沪深京三市，单位：亿元）]")
        pred_v = turnover.get("predicted")
        today_v = turnover.get("today")
        pred_seg = (
            f" | 预测全天: {fmt_int(pred_v)}"
            if isinstance(pred_v, (int, float))
            and isinstance(today_v, (int, float))
            and abs(pred_v - today_v) >= 50
            else ""
        )
        lines.append(
            f"今日成交额: {fmt_int(today_v)}{pred_seg} | "
            f"昨日成交额: {fmt_int(turnover.get('prev'))} | "
            f"较昨日: {fmt_int(turnover.get('diff_prev'), signed=True)} ({fmt_pct(turnover.get('pct_prev'))})"
        )
        lines.append(
            f"5日均量: {fmt_int(turnover.get('ma5'))} | "
            f"较5日均量: {fmt_int(turnover.get('diff_ma5'), signed=True)} ({fmt_pct(turnover.get('pct_ma5'))})"
        )

    # 3. 涨跌比与短线情绪
    sent = (market_review or {}).get("sentiment")
    if isinstance(sent, dict) and any(
        k in sent for k in ("up", "zt_non_st", "dt_non_st", "zb_count", "max_consecutive", "prev_zt_perf")
    ):
        lines.append("")
        lines.append("[涨跌比与短线情绪（爆破点与接力）]")
        up_ratio_str = f"{sent['up_ratio']:.2f}%" if isinstance(sent.get("up_ratio"), (int, float)) else "-"
        seal_str = f"{sent['seal_rate']:.2f}%" if isinstance(sent.get("seal_rate"), (int, float)) else "-"
        max_lb_str = f"{sent['max_consecutive']}板" if isinstance(sent.get("max_consecutive"), int) else "-"
        lines.append(
            f"上涨: {fmt_int(sent.get('up'))} | 下跌: {fmt_int(sent.get('down'))} | "
            f"平盘: {fmt_int(sent.get('flat'))} | 上涨占比: {up_ratio_str}"
        )
        lines.append(
            f"涨停(非ST): {fmt_int(sent.get('zt_non_st'))} | 跌停(非ST): {fmt_int(sent.get('dt_non_st'))} | "
            f"炸板数: {fmt_int(sent.get('zb_count'))} | 封板率: {seal_str}"
        )
        lines.append(
            f"最高连板: {max_lb_str} | 昨日涨停今日表现: {fmt_pct(sent.get('prev_zt_perf'))}"
        )

    # 4. 近 5 日 15:00 收盘期差
    lines.append("")
    lines.append("[近5日 15:00 收盘期差（当月，期货-现货）]")
    lines.append("日期          IH       IF       IC       IM")
    for row in close_1500_basis_5d:
        lines.append(
            f"{row['date']}  "
            f"{fmt_val(row.get('IH')):>7}  "
            f"{fmt_val(row.get('IF')):>7}  "
            f"{fmt_val(row.get('IC')):>7}  "
            f"{fmt_val(row.get('IM')):>7}"
        )

    # 5. 最新各期限期差
    lines.append("")
    lines.append("[最新各期限期差（当月 / 次月 / 季月）]")
    for prefix in order:
        g = group_by_prefix.get(prefix)
        if not g:
            continue
        sp = g.get("latest_spot")
        sp_str = f"{sp:.2f}" if isinstance(sp, (int, float)) else "-"
        parts = []
        for c in g.get("contracts", []):
            b = g.get("series", {}).get(c, {}).get("latest_basis")
            parts.append(f"{c}:{fmt_val(b)}")
        lines.append(f"{prefix}({g['name']} 现货{sp_str}): " + " | ".join(parts))

    # 6. 15:00 港股与南向快照
    hk = (market_review or {}).get("hk_snapshot")
    if isinstance(hk, dict) and any(k in hk for k in ("hsi_pct", "hstech_pct", "southbound_net_inflow")):
        sb_val = hk.get("southbound_net_inflow")
        sb_unit = hk.get("southbound_unit", "亿港元")
        sb_str = f"{sb_val:+.2f}{sb_unit}" if isinstance(sb_val, (int, float)) else "-"
        lines.append("")
        lines.append("[15:00 港股与南向快照]")
        lines.append(
            f"恒生指数: {fmt_pct(hk.get('hsi_pct'))} | "
            f"恒生科技: {fmt_pct(hk.get('hstech_pct'))} | "
            f"南向15:00净流入: {sb_str}"
        )

    # 盘中交易时段附加：同花顺实时成交额预测与涨跌家数（不覆盖昨日收盘复盘）
    if isinstance(intraday_pulse, dict) and any(
        k in intraday_pulse for k in ("turnover_today", "up")
    ):
        lines.append("")
        lines.append(f"[盘中实时脉搏（同花顺 {intraday_pulse.get('captured_at', '')}）]")
        if intraday_pulse.get("turnover_today") is not None:
            lines.append(
                f"实时成交额: {fmt_int(intraday_pulse.get('turnover_today'))}亿 | "
                f"预测全天: {fmt_int(intraday_pulse.get('turnover_predicted'))}亿 | "
                f"昨日同刻/全天: {fmt_int(intraday_pulse.get('turnover_prev'))}亿 ({fmt_pct(intraday_pulse.get('turnover_change_pct'))})"
            )
        if intraday_pulse.get("up") is not None:
            p_ratio = (
                f"{intraday_pulse['up_ratio']:.2f}%"
                if isinstance(intraday_pulse.get("up_ratio"), (int, float))
                else "-"
            )
            lines.append(
                f"实时涨跌: 涨{fmt_int(intraday_pulse.get('up'))} / 跌{fmt_int(intraday_pulse.get('down'))} / "
                f"平{fmt_int(intraday_pulse.get('flat'))} (上涨占比 {p_ratio}) | "
                f"涨停:{fmt_int(intraday_pulse.get('limit_up'))} 跌停:{fmt_int(intraday_pulse.get('limit_down'))}"
            )

    summary_txt = "\n".join(lines) + "\n"
    return latest_json, summary_txt


def load_cached_market_review(latest_json_path: Path) -> dict[str, Any] | None:
    """盘中仅抓期差时，沿用上一次收盘保存的 market_review 快照。"""
    if not latest_json_path.exists():
        return None
    try:
        old = json.loads(latest_json_path.read_text(encoding="utf-8"))
        review = old.get("market_review")
        return review if isinstance(review, dict) else None
    except Exception:  # noqa: BLE001
        return None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="抓取股指期货期差数据并生成 JSON/CSV/复盘摘要")
    parser.add_argument(
        "--month",
        type=str,
        default="",
        help="可选：手动指定基准年月 YYMM（如 2612），留空则按北京时间自动推算",
    )
    parser.add_argument(
        "--no-auto-roll",
        action="store_true",
        help="禁用交割日后自动换月",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "docs" / "data",
        help="输出目录（默认 docs/data）",
    )
    parser.add_argument(
        "--min-delay",
        type=float,
        default=DEFAULT_MIN_DELAY,
        help=f"每次接口请求之间的最小随机间隔秒数（默认 {DEFAULT_MIN_DELAY}）",
    )
    parser.add_argument(
        "--max-delay",
        type=float,
        default=DEFAULT_MAX_DELAY,
        help=f"每次接口请求之间的最大随机间隔秒数（默认 {DEFAULT_MAX_DELAY}）",
    )
    parser.add_argument(
        "--review-mode",
        choices=("auto", "always", "never"),
        default="auto",
        help="收盘复盘数据采集模式：auto=北京时间 14:58 后自动采集（盘中沿用缓存+同花顺实时脉搏）；always=强制采集；never=跳过",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    now_cn = dt.datetime.now(CN_TZ)

    if args.month.strip():
        try:
            input_month = int(args.month.strip())
        except ValueError:
            logger.error("无效的 --month 参数：%s（应为 4 位数字 YYMM，例如 2612）", args.month)
            return 2
    else:
        input_month = resolve_input_month(now_cn, auto_roll=not args.no_auto_roll)

    try:
        payload, csv_df, daily_csv_df = build_payload(
            input_month=input_month,
            now_cn=now_cn,
            min_delay=args.min_delay,
            max_delay=args.max_delay,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("数据采集失败：%s", exc)
        return 1

    latest_json_path = args.output_dir / "latest.json"
    market_review: dict[str, Any] | None = None
    intraday_pulse: dict[str, Any] | None = None
    should_fetch_review = args.review_mode == "always" or (
        args.review_mode == "auto" and now_cn.time() >= dt.time(14, 58)
    )
    if should_fetch_review:
        try:
            import fetch_market_review as fmr

            if _EM_PUSH2_BLOCKED:
                fmr._EM_PUSH2_BLOCKED = True
            market_review = fmr.fetch_market_review(
                now_cn=now_cn,
                min_delay=args.min_delay,
                max_delay=args.max_delay,
                output_dir=args.output_dir,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("收盘复盘模块采集异常，回退沿用历史缓存：%s", exc)
            market_review = load_cached_market_review(latest_json_path)
    elif args.review_mode == "auto":
        market_review = load_cached_market_review(latest_json_path)
        if dt.time(9, 25) <= now_cn.time() < dt.time(14, 58):
            try:
                import fetch_market_review as fmr

                intraday_pulse = fmr.fetch_intraday_pulse(
                    now_cn=now_cn,
                    min_delay=args.min_delay,
                    max_delay=args.max_delay,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("盘中实时脉搏采集异常（已忽略）：%s", exc)

    latest_json_obj, summary_txt = build_compact_outputs(
        payload,
        market_review=market_review,
        intraday_pulse=intraday_pulse,
    )

    args.output_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.output_dir / "basis.json"
    csv_path = args.output_dir / "basis_latest.csv"
    daily_csv_path = args.output_dir / "basis_daily_1500.csv"
    summary_txt_path = args.output_dir / "summary.txt"

    # 原子写入，避免异常中断留下半截文件
    tmp_json = json_path.with_suffix(".json.tmp")
    tmp_json.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    tmp_json.replace(json_path)

    tmp_csv = csv_path.with_suffix(".csv.tmp")
    csv_df.to_csv(tmp_csv, index=False, encoding="utf-8-sig")
    tmp_csv.replace(csv_path)

    tmp_daily_csv = daily_csv_path.with_suffix(".csv.tmp")
    daily_csv_df.to_csv(tmp_daily_csv, index=False, encoding="utf-8-sig")
    tmp_daily_csv.replace(daily_csv_path)

    tmp_latest = latest_json_path.with_suffix(".json.tmp")
    tmp_latest.write_text(
        json.dumps(latest_json_obj, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_latest.replace(latest_json_path)

    tmp_summary = summary_txt_path.with_suffix(".txt.tmp")
    tmp_summary.write_text(summary_txt, encoding="utf-8")
    tmp_summary.replace(summary_txt_path)

    logger.info(
        "已写入 %s (%.1f KB)、%s (%d 行)、%s (%d 行)、%s (%d B) 和 %s (%d B)",
        json_path,
        json_path.stat().st_size / 1024,
        csv_path,
        len(csv_df),
        daily_csv_path,
        len(daily_csv_df),
        latest_json_path,
        latest_json_path.stat().st_size,
        summary_txt_path,
        summary_txt_path.stat().st_size,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
