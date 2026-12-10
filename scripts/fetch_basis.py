#!/usr/bin/env python3
"""抓取 A 股四大股指期货（IH/IF/IC/IM）与对应现货指数 1 分钟数据并计算期差。

数据接口：
- 期货 1 分钟行情：ak.futures_zh_minute_sina(symbol=..., period="1")
- 现货 1 分钟行情：ak.index_zh_a_hist_min_em(symbol=..., period="1", start_date=..., end_date=...)
  （若东财接口在海外 Runner IP 下偶发超时，自动回退至新浪指数分钟接口 ak.stock_zh_a_minute）

输出文件：
- docs/data/basis.json       供静态网页与 Streamlit 读取的结构化数据
- docs/data/basis_latest.csv 便于直接下载分析的扁平 CSV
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


def retry_call(fn, desc: str, retries: int = 3, base_delay: float = 2.0):
    """带随机抖动的指数退避重试。"""
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            return fn()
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
    """获取单个期货合约 1 分钟收盘价序列。"""
    try:
        df = retry_call(
            lambda: ak.futures_zh_minute_sina(symbol=contract, period="1"),
            desc=f"期货 {contract}",
        )
    except Exception:  # noqa: BLE001
        return None

    if df is None or df.empty or "datetime" not in df.columns or "close" not in df.columns:
        logger.warning("期货 %s 返回数据为空或缺少必要列", contract)
        return None

    series = pd.Series(
        pd.to_numeric(df["close"], errors="coerce").values,
        index=pd.to_datetime(df["datetime"]),
        name=contract,
    ).dropna()
    series = series[~series.index.duplicated(keep="last")].sort_index()
    return series


def fetch_spot_minute(spot_code: str, last_two_dates: list[dt.date]) -> pd.Series | None:
    """获取现货指数 1 分钟收盘价（优先东财接口，失败自动回退新浪接口）。"""
    start_dt = last_two_dates[0].strftime("%Y-%m-%d 00:00:00")
    end_dt = last_two_dates[-1].strftime("%Y-%m-%d 23:59:59")

    # 1. 主接口：东方财富（与用户原始脚本一致）
    try:
        df_spot = retry_call(
            lambda: ak.index_zh_a_hist_min_em(
                symbol=spot_code, period="1", start_date=start_dt, end_date=end_dt
            ),
            desc=f"现货(东财) {spot_code}",
            retries=3,
            base_delay=2.0,
        )
        if df_spot is not None and not df_spot.empty and "时间" in df_spot.columns and "收盘" in df_spot.columns:
            series = pd.Series(
                pd.to_numeric(df_spot["收盘"], errors="coerce").values,
                index=pd.to_datetime(df_spot["时间"]),
                name=spot_code,
            ).dropna()
            series = series[~series.index.duplicated(keep="last")].sort_index()
            if not series.empty:
                return series
    except Exception as exc:  # noqa: BLE001
        logger.warning("现货(东财) %s 获取失败，尝试新浪回退接口：%s", spot_code, exc)

    # 2. 回退接口：新浪分钟数据
    sina_symbol = SINA_SPOT_SYMBOL_MAP.get(spot_code)
    if not sina_symbol:
        return None

    try:
        df_fb = retry_call(
            lambda: ak.stock_zh_a_minute(symbol=sina_symbol, period="1"),
            desc=f"现货(新浪回退) {sina_symbol}",
            retries=2,
            base_delay=2.0,
        )
        if df_fb is not None and not df_fb.empty and "day" in df_fb.columns and "close" in df_fb.columns:
            series = pd.Series(
                pd.to_numeric(df_fb["close"], errors="coerce").values,
                index=pd.to_datetime(df_fb["day"]),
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


def build_payload(
    input_month: int,
    now_cn: dt.datetime,
    min_delay: float = DEFAULT_MIN_DELAY,
    max_delay: float = DEFAULT_MAX_DELAY,
) -> tuple[dict[str, Any], pd.DataFrame]:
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

    # 4. 对齐并计算每组期差（futures - spot）
    groups_payload: list[dict[str, Any]] = []
    csv_rows: list[dict[str, Any]] = []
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
            }
        )

    if total_points == 0:
        raise RuntimeError("现货与期货时间序列对齐后数据点为 0，终止写入。")

    payload: dict[str, Any] = {
        "schema_version": 1,
        "is_sample": False,
        "updated_at": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": "Asia/Shanghai",
        "input_month": input_month,
        "trading_dates": [d.isoformat() for d in last_two_dates],
        "default_params": {
            "rolling_window": 3,
            "resample_minutes": 5,
        },
        "groups": groups_payload,
    }
    csv_df = pd.DataFrame(csv_rows)
    return payload, csv_df


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="抓取股指期货期差数据并生成 JSON/CSV")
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
        payload, csv_df = build_payload(
            input_month=input_month,
            now_cn=now_cn,
            min_delay=args.min_delay,
            max_delay=args.max_delay,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("数据采集失败：%s", exc)
        return 1

    args.output_dir.mkdir(parents=True, exist_ok=True)
    json_path = args.output_dir / "basis.json"
    csv_path = args.output_dir / "basis_latest.csv"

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

    logger.info("已写入 %s (%.1f KB) 和 %s (%d 行)", json_path, json_path.stat().st_size / 1024, csv_path, len(csv_df))
    return 0


if __name__ == "__main__":
    sys.exit(main())
