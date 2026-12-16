#!/usr/bin/env python3
"""抓取 A 股四大股指期货（IH/IF/IC/IM）与对应现货指数日线及近 5 日收盘期差。

数据接口：
- 期货日线行情：Fuyao fuyao-futures MCP 的 get_futures_prices_daily
- 现货最新快照与日线：Fuyao fuyao-a-share-index MCP 的指数行情工具

输出文件：
- docs/data/basis.json            供静态网页与 Streamlit 读取的结构化数据
- docs/data/basis_latest.csv      最近 10 个交易日日线对齐期差 CSV
- docs/data/basis_daily_1500.csv  近 5 个交易日 15:00 收盘期差对比 CSV
"""

from __future__ import annotations

import argparse
import calendar
import datetime as dt
import json
import logging
import os
import random
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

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

INDEX_THSCODE_MAP: dict[str, str] = {
    "000016": "000016.SH",
    "000300": "000300.SH",
    "000905": "000905.SH",
    "000852": "000852.SH",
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


DEFAULT_MIN_DELAY = 1.2
DEFAULT_MAX_DELAY = 2.5
DEFAULT_FUTURES_MCP_URL = "https://fuyao.aicubes.cn/mcp/futures"
DEFAULT_INDEX_MCP_URL = "https://fuyao.aicubes.cn/mcp/a-share-index"


def polite_sleep(min_delay: float = DEFAULT_MIN_DELAY, max_delay: float = DEFAULT_MAX_DELAY) -> None:
    """在请求之间进行随机化休眠，降低连续请求触发风控的概率。"""
    low = max(0.0, min_delay)
    high = max(low, max_delay)
    if high > 0:
        time.sleep(random.uniform(low, high))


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


class FuyaoMCPClient:
    """调用托管的 Fuyao MCP 服务并解包工具响应。"""

    def __init__(self, api_key: str | None = None, endpoint: str | None = None) -> None:
        self.api_key = (api_key or os.getenv("FUYAO_API_KEY") or os.getenv("FUYAO_PROJECT_MCP_API_KEY") or "").strip()
        if not self.api_key:
            raise RuntimeError(
                "缺少 Fuyao API Key。请设置环境变量 FUYAO_API_KEY，"
                "GitHub Actions 请添加同名 Repository secret。"
            )
        self.endpoint = endpoint or os.getenv("FUYAO_FUTURES_MCP_URL", DEFAULT_FUTURES_MCP_URL)
        self.timeout = float(os.getenv("FUYAO_MCP_TIMEOUT", "30"))
        self.session_id: str | None = None
        self._initialized = False
        self._next_request_id = 1

    def _post(self, payload: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "X-api-key": self.api_key,
        }
        if payload.get("method") != "initialize":
            headers["MCP-Protocol-Version"] = "2024-11-05"
            if self.session_id:
                headers["Mcp-Session-Id"] = self.session_id

        request = urllib.request.Request(
            self.endpoint,
            data=body,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                response_body = response.read().decode("utf-8")
                session_id = response.headers.get("Mcp-Session-Id")
        except urllib.error.HTTPError as exc:
            details = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(f"Fuyao MCP HTTP {exc.code}: {details}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise RuntimeError(f"Fuyao MCP 请求失败：{exc}") from exc

        try:
            parsed = json.loads(response_body) if response_body else {}
        except json.JSONDecodeError:
            data_lines = [
                line[5:].strip()
                for line in response_body.splitlines()
                if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]")
            ]
            if not data_lines:
                raise RuntimeError("Fuyao MCP 返回了无法解析的响应")
            parsed = json.loads(data_lines[-1])
        if not isinstance(parsed, dict):
            raise RuntimeError("Fuyao MCP 响应格式无效")
        return parsed, session_id

    def initialize(self) -> None:
        if self._initialized:
            return
        response, self.session_id = self._post(
            {
                "jsonrpc": "2.0",
                "id": self._next_request_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "index-futures-basis", "version": "1.0.0"},
                },
            }
        )
        self._next_request_id += 1
        if response.get("error"):
            raise RuntimeError(f"Fuyao MCP 初始化失败：{response['error']}")
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self._initialized = True

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.initialize()
        response, session_id = self._post(
            {
                "jsonrpc": "2.0",
                "id": self._next_request_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        self._next_request_id += 1
        if session_id:
            self.session_id = session_id
        if response.get("error"):
            raise RuntimeError(f"Fuyao MCP 工具 {name} 调用失败：{response['error']}")

        result = response.get("result") or {}
        if result.get("isError"):
            details = "; ".join(
                item.get("text", "") for item in result.get("content", []) if item.get("type") == "text"
            )
            raise RuntimeError(f"Fuyao MCP 工具 {name} 调用失败：{details or '未知错误'}")
        text_content = next(
            (item.get("text") for item in result.get("content", []) if item.get("type") == "text"),
            None,
        )
        if not isinstance(text_content, str):
            raise RuntimeError(f"Fuyao MCP 工具 {name} 没有返回文本数据")
        try:
            envelope = json.loads(text_content)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Fuyao MCP 工具 {name} 返回了无效 JSON") from exc
        if envelope.get("code") != 0:
            raise RuntimeError(
                f"Fuyao MCP 工具 {name} 业务错误 code={envelope.get('code')} "
                f"message={envelope.get('message')} request_id={envelope.get('request_id')}"
            )
        data = envelope.get("data")
        return data if isinstance(data, dict) else {}


def futures_thscode(contract: str) -> str:
    """为 IH/IF/IC/IM 合约补上中金所同花顺市场后缀。"""
    return contract if "." in contract else f"{contract}.CFE"


DAILY_COMPARE_DAYS = 5


def fetch_futures_daily_close(
    contract: str,
    mcp: FuyaoMCPClient,
) -> dict[dt.date, float]:
    """通过 Fuyao MCP 获取近期日 K 收盘价，用于 15:00 期差对比。"""
    try:
        data = retry_call(
            lambda: mcp.call_tool(
                "get_futures_prices_daily",
                {"thscode": futures_thscode(contract)},
            ),
            desc=f"期货日线 MCP {contract}",
            retries=3,
            base_delay=2.0,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("期货日线 MCP %s 获取失败：%s", contract, exc)
        return {}

    result: dict[dt.date, float] = {}
    for item in data.get("item") or []:
        timestamp = item.get("date_ms", item.get("timestamp"))
        close = pd.to_numeric(item.get("close_price"), errors="coerce")
        if timestamp is None or pd.isna(close):
            continue
        trade_date = pd.to_datetime(timestamp, unit="ms", utc=True).tz_convert(CN_TZ).date()
        result[trade_date] = round(float(close), 2)
    return result


def _daily_close_map(items: list[dict[str, Any]]) -> dict[dt.date, float]:
    result: dict[dt.date, float] = {}
    for item in items:
        timestamp = item.get("date_ms", item.get("timestamp"))
        close = pd.to_numeric(item.get("close_price"), errors="coerce")
        if timestamp is None or pd.isna(close):
            continue
        trade_date = pd.to_datetime(timestamp, unit="ms", utc=True).tz_convert(CN_TZ).date()
        result[trade_date] = round(float(close), 2)
    return result


def fetch_spot_daily_closes(
    spot_codes: list[str],
    mcp: FuyaoMCPClient,
    now_cn: dt.datetime,
    min_delay: float = DEFAULT_MIN_DELAY,
    max_delay: float = DEFAULT_MAX_DELAY,
) -> dict[str, dict[dt.date, float]]:
    """逐个调用当前已授权的指数历史日线 MCP 工具。"""
    start = dt.datetime.combine(now_cn.date() - dt.timedelta(days=25), dt.time.min, CN_TZ)
    end = now_cn
    result: dict[str, dict[dt.date, float]] = {}
    for index, spot_code in enumerate(spot_codes):
        data = retry_call(
            lambda code=spot_code: mcp.call_tool(
                "get_a_share_index_prices_historical",
                {
                    "thscode": INDEX_THSCODE_MAP[code],
                    "interval": "1d",
                    "start": int(start.timestamp() * 1000),
                    "end": int(end.timestamp() * 1000),
                },
            ),
            desc=f"指数历史日线 MCP {INDEX_NAME_MAP[spot_code]}",
            retries=3,
            base_delay=2.0,
        )
        result[spot_code] = _daily_close_map(data.get("item") or [])
        if index < len(spot_codes) - 1:
            polite_sleep(min_delay, max_delay)
    return result


def build_payload(
    input_month: int,
    now_cn: dt.datetime,
    min_delay: float = DEFAULT_MIN_DELAY,
    max_delay: float = DEFAULT_MAX_DELAY,
) -> tuple[dict[str, Any], pd.DataFrame, pd.DataFrame]:
    """使用 Fuyao MCP 日线行情构建四组指数期差和收盘对比数据。"""
    futures_dict = update_futures_contracts(input_month)
    futures_mcp = FuyaoMCPClient()
    index_mcp = FuyaoMCPClient(
        endpoint=os.getenv("FUYAO_INDEX_MCP_URL", DEFAULT_INDEX_MCP_URL)
    )
    spot_codes = list(futures_dict)

    snapshot_data = retry_call(
        lambda: index_mcp.call_tool(
            "get_a_share_index_prices_snapshot",
            {"thscodes": ",".join(INDEX_THSCODE_MAP[code] for code in spot_codes)},
        ),
        desc="指数行情快照 MCP",
        retries=3,
        base_delay=2.0,
    )
    spot_snapshots = {
        item.get("thscode"): item
        for item in snapshot_data.get("item") or []
        if item.get("thscode")
    }
    snapshot_timestamp = snapshot_data.get("timestamp")

    end = now_cn
    start = dt.datetime.combine(now_cn.date() - dt.timedelta(days=25), dt.time.min, CN_TZ)
    spot_daily_map: dict[str, dict[dt.date, float]] = {}
    for index, spot_code in enumerate(spot_codes):
        data = retry_call(
            lambda code=spot_code: index_mcp.call_tool(
                "get_a_share_index_prices_historical",
                {
                    "thscode": INDEX_THSCODE_MAP[code],
                    "interval": "1d",
                    "start": int(start.timestamp() * 1000),
                    "end": int(end.timestamp() * 1000),
                },
            ),
            desc=f"指数历史日线 MCP {INDEX_NAME_MAP[spot_code]}",
            retries=3,
            base_delay=2.0,
        )
        spot_daily_map[spot_code] = _daily_close_map(data.get("item") or [])
        if index < len(spot_codes) - 1:
            polite_sleep(min_delay, max_delay)

    all_contracts = [contract for contracts in futures_dict.values() for contract in contracts]
    futures_daily_map: dict[str, dict[dt.date, float]] = {}
    for index, contract in enumerate(all_contracts):
        futures_daily_map[contract] = fetch_futures_daily_close(contract, futures_mcp)
        if index < len(all_contracts) - 1:
            polite_sleep(min_delay, max_delay)

    if not any(futures_daily_map.values()):
        raise RuntimeError("Fuyao MCP 未返回可用的期货日线数据，终止更新以保护已有数据。")
    if not any(spot_daily_map.values()):
        raise RuntimeError("Fuyao MCP 未返回可用的指数历史日线数据，终止更新以保护已有数据。")

    is_after_close = now_cn.time() >= dt.time(15, 0)

    def eligible_prices(prices: dict[dt.date, float]) -> dict[dt.date, float]:
        return {
            trade_date: price
            for trade_date, price in prices.items()
            if trade_date < now_cn.date() or (trade_date == now_cn.date() and is_after_close)
        }

    futures_daily_map = {
        contract: eligible_prices(prices) for contract, prices in futures_daily_map.items()
    }
    spot_daily_map = {
        code: eligible_prices(prices) for code, prices in spot_daily_map.items()
    }

    shared_dates = sorted(
        {
            trade_date
            for spot_code, contracts in futures_dict.items()
            for contract in contracts
            for trade_date in (
                spot_daily_map.get(spot_code, {}).keys()
                & futures_daily_map.get(contract, {}).keys()
            )
        }
    )
    if not shared_dates:
        raise RuntimeError("Fuyao 指数与期货日线没有可对齐的共同交易日期。")

    trading_dates = shared_dates[-10:]
    compare_dates = shared_dates[-DAILY_COMPARE_DAYS:]
    groups_payload: list[dict[str, Any]] = []
    csv_rows: list[dict[str, Any]] = []
    daily_csv_rows: list[dict[str, Any]] = []
    total_points = 0

    for spot_code, contracts in futures_dict.items():
        spot_daily = spot_daily_map.get(spot_code, {})
        spot_snapshot = spot_snapshots.get(INDEX_THSCODE_MAP[spot_code], {})
        series_map: dict[str, Any] = {}
        contract_labels = {
            contract: CONTRACT_ROLES[index] if index < len(CONTRACT_ROLES) else f"合约{index + 1}"
            for index, contract in enumerate(contracts)
        }
        group_dates = sorted(
            set().union(*(spot_daily.keys() & futures_daily_map.get(contract, {}).keys() for contract in contracts))
        )[-10:]
        latest_spot: float | None = None
        latest_time: str | None = None

        for contract in contracts:
            futures_daily = futures_daily_map.get(contract, {})
            dates = sorted(spot_daily.keys() & futures_daily.keys())[-10:]
            points: list[list[Any]] = []
            for trade_date in dates:
                spot_close = spot_daily[trade_date]
                futures_close = futures_daily[trade_date]
                basis = round(futures_close - spot_close, 2)
                timestamp = f"{trade_date.isoformat()} 15:00"
                points.append([timestamp, spot_close, futures_close, basis])
                csv_rows.append(
                    {
                        "timestamp": timestamp,
                        "spot_code": spot_code,
                        "index_name": INDEX_NAME_MAP[spot_code],
                        "contract": contract,
                        "role": contract_labels[contract],
                        "spot_close": spot_close,
                        "futures_close": futures_close,
                        "basis": basis,
                    }
                )

            if points:
                last = points[-1]
                latest_spot = last[1]
                latest_time = last[0]
                basis_values = [point[3] for point in points]
                series_map[contract] = {
                    "role": contract_labels[contract],
                    "latest_time": last[0],
                    "latest_spot": last[1],
                    "latest_futures": last[2],
                    "latest_basis": last[3],
                    "stats": {
                        "max": round(max(basis_values), 2),
                        "min": round(min(basis_values), 2),
                        "mean": round(sum(basis_values) / len(basis_values), 2),
                        "count": len(points),
                    },
                    "points": points,
                }

        daily_contracts_payload: dict[str, list[dict[str, Any]]] = {}
        for contract in contracts:
            futures_daily = futures_daily_map.get(contract, {})
            rows: list[dict[str, Any]] = []
            previous_basis: float | None = None
            prior_dates = [
                trade_date
                for trade_date in shared_dates
                if trade_date in spot_daily and trade_date in futures_daily
            ]
            if len(prior_dates) > DAILY_COMPARE_DAYS:
                prior_date = prior_dates[-DAILY_COMPARE_DAYS - 1]
                previous_basis = round(futures_daily[prior_date] - spot_daily[prior_date], 2)
            for trade_date in compare_dates:
                if trade_date not in spot_daily or trade_date not in futures_daily:
                    continue
                spot_close = spot_daily[trade_date]
                futures_close = futures_daily[trade_date]
                basis = round(futures_close - spot_close, 2)
                change = round(basis - previous_basis, 2) if previous_basis is not None else None
                previous_basis = basis
                item = {
                    "date": trade_date.isoformat(),
                    "spot": spot_close,
                    "futures": futures_close,
                    "basis": basis,
                    "change": change,
                }
                rows.append(item)
                daily_csv_rows.append(
                    {
                        "date": trade_date.isoformat(),
                        "time": "15:00",
                        "spot_code": spot_code,
                        "index_name": INDEX_NAME_MAP[spot_code],
                        "contract": contract,
                        "role": contract_labels[contract],
                        "spot_close": spot_close,
                        "futures_close": futures_close,
                        "basis": basis,
                        "basis_change": change,
                    }
                )
            daily_contracts_payload[contract] = rows
            total_points += len(series_map.get(contract, {}).get("points", []))

        daily_1500 = {
            "dates": [trade_date.isoformat() for trade_date in compare_dates if trade_date in group_dates],
            "spot": {
                trade_date.isoformat(): spot_daily[trade_date]
                for trade_date in compare_dates
                if trade_date in spot_daily
            },
            "contracts": daily_contracts_payload,
        }
        live_spot_price = pd.to_numeric(spot_snapshot.get("last_price"), errors="coerce")
        groups_payload.append(
            {
                "spot_code": spot_code,
                "name": INDEX_NAME_MAP[spot_code],
                "prefix": FUTURES_NAME_MAP[spot_code],
                "contracts": contracts,
                "contract_labels": contract_labels,
                "latest_spot": latest_spot,
                "latest_spot_snapshot": round(float(live_spot_price), 2) if pd.notna(live_spot_price) else None,
                "latest_spot_snapshot_time": snapshot_timestamp,
                "latest_time": latest_time,
                "series": series_map,
                "daily_1500": daily_1500,
            }
        )

    if total_points == 0:
        raise RuntimeError("现货与期货日线对齐后数据点为 0，终止写入。")

    payload: dict[str, Any] = {
        "schema_version": 3,
        "is_sample": False,
        "data_granularity": "daily",
        "updated_at": now_cn.strftime("%Y-%m-%d %H:%M:%S"),
        "timezone": "Asia/Shanghai",
        "input_month": input_month,
        "trading_dates": [trade_date.isoformat() for trade_date in trading_dates],
        "daily_compare_days": DAILY_COMPARE_DAYS,
        "default_params": {"rolling_window": 1, "resample_minutes": 1},
        "groups": groups_payload,
    }
    return payload, pd.DataFrame(csv_rows), pd.DataFrame(daily_csv_rows)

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
        sentiment_line = f"最高连板: {max_lb_str}"
        if "prev_zt_perf" in sent:
            sentiment_line += f" | 昨日涨停今日表现: {fmt_pct(sent.get('prev_zt_perf'))}"
        lines.append(sentiment_line)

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
