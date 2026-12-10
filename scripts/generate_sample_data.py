#!/usr/bin/env python3
"""生成逼真的两日分钟级股指期差示例数据（仅使用 Python 标准库），用于本地预览与首次部署占位。
当 GitHub Actions 成功运行 scripts/fetch_basis.py 后，docs/data/basis.json 会被真实行情覆盖。
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import math
import random
from pathlib import Path

INDEX_SPECS = [
    {
        "spot_code": "000016",
        "name": "上证50",
        "prefix": "IH",
        "base_spot": 2680.0,
        "spot_vol": 0.85,
        "contracts": [
            ("IH2612", "当月", 2.2, 1.4),
            ("IH2701", "次月", 5.8, 2.0),
            ("IH2703", "季月", 9.6, 2.6),
        ],
    },
    {
        "spot_code": "000300",
        "name": "沪深300",
        "prefix": "IF",
        "base_spot": 3945.0,
        "spot_vol": 1.35,
        "contracts": [
            ("IF2612", "当月", -3.5, 2.1),
            ("IF2701", "次月", -11.2, 3.0),
            ("IF2703", "季月", -24.5, 4.1),
        ],
    },
    {
        "spot_code": "000905",
        "name": "中证500",
        "prefix": "IC",
        "base_spot": 5820.0,
        "spot_vol": 2.4,
        "contracts": [
            ("IC2612", "当月", -14.8, 3.8),
            ("IC2701", "次月", -42.5, 5.2),
            ("IC2703", "季月", -96.0, 6.8),
        ],
    },
    {
        "spot_code": "000852",
        "name": "中证1000",
        "prefix": "IM",
        "base_spot": 6150.0,
        "spot_vol": 2.9,
        "contracts": [
            ("IM2612", "当月", -21.4, 4.5),
            ("IM2701", "次月", -58.6, 6.4),
            ("IM2703", "季月", -132.0, 8.2),
        ],
    },
]


def trading_minutes_for_day(day: dt.date) -> list[dt.datetime]:
    mins: list[dt.datetime] = []
    # 上午 09:31 - 11:30 (120 min)
    t = dt.datetime.combine(day, dt.time(9, 31))
    end_am = dt.datetime.combine(day, dt.time(11, 30))
    while t <= end_am:
        mins.append(t)
        t += dt.timedelta(minutes=1)
    # 下午 13:01 - 15:00 (120 min)
    t = dt.datetime.combine(day, dt.time(13, 1))
    end_pm = dt.datetime.combine(day, dt.time(15, 0))
    while t <= end_pm:
        mins.append(t)
        t += dt.timedelta(minutes=1)
    return mins


def generate(output_dir: Path) -> None:
    rng = random.Random(20261210)
    days = [dt.date(2026, 12, 9), dt.date(2026, 12, 10)]
    all_times = [t for d in days for t in trading_minutes_for_day(d)]

    groups = []
    csv_rows = []

    for g_idx, spec in enumerate(INDEX_SPECS):
        spot_price = spec["base_spot"]
        spot_path: list[float] = []
        for i in range(len(all_times)):
            wave = math.sin(i / 45.0 + g_idx) * spec["spot_vol"] * 0.35
            spot_price += rng.gauss(0.0, spec["spot_vol"]) + wave * 0.15
            spot_path.append(round(spot_price, 2))

        series_map = {}
        contract_names = [c[0] for c in spec["contracts"]]
        contract_labels = {c[0]: c[1] for c in spec["contracts"]}

        for c_idx, (contract, role, mean_basis, basis_vol) in enumerate(spec["contracts"]):
            basis = mean_basis + rng.gauss(0, basis_vol * 0.5)
            points = []
            basis_vals = []
            for i, ts in enumerate(all_times):
                # 均值回归 + 温和日内周期波动 + 随机扰动
                regime = math.sin(i / 65.0 + c_idx * 0.9 + g_idx * 0.5) * (basis_vol * 0.85)
                target = mean_basis + regime + (basis_vol * 0.45 if i >= 240 else -basis_vol * 0.25)
                basis += 0.08 * (target - basis) + rng.gauss(0.0, basis_vol * 0.22)
                b_val = round(basis, 2)
                sp = spot_path[i]
                ft = round(sp + b_val, 2)
                ts_str = ts.strftime("%Y-%m-%d %H:%M")
                points.append([ts_str, sp, ft, b_val])
                basis_vals.append(b_val)
                csv_rows.append(
                    {
                        "timestamp": ts_str,
                        "spot_code": spec["spot_code"],
                        "index_name": spec["name"],
                        "contract": contract,
                        "role": role,
                        "spot_close": sp,
                        "futures_close": ft,
                        "basis": b_val,
                    }
                )

            series_map[contract] = {
                "role": role,
                "latest_time": points[-1][0],
                "latest_spot": points[-1][1],
                "latest_futures": points[-1][2],
                "latest_basis": points[-1][3],
                "stats": {
                    "max": round(max(basis_vals), 2),
                    "min": round(min(basis_vals), 2),
                    "mean": round(sum(basis_vals) / len(basis_vals), 2),
                    "count": len(points),
                },
                "points": points,
            }

        groups.append(
            {
                "spot_code": spec["spot_code"],
                "name": spec["name"],
                "prefix": spec["prefix"],
                "contracts": contract_names,
                "contract_labels": contract_labels,
                "latest_spot": spot_path[-1],
                "latest_time": all_times[-1].strftime("%Y-%m-%d %H:%M"),
                "series": series_map,
            }
        )

    payload = {
        "schema_version": 1,
        "is_sample": True,
        "updated_at": "2026-12-10 15:15:00",
        "timezone": "Asia/Shanghai",
        "input_month": 2612,
        "trading_dates": [d.isoformat() for d in days],
        "default_params": {
            "rolling_window": 3,
            "resample_minutes": 5,
        },
        "groups": groups,
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "basis.json"
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )

    csv_path = output_dir / "basis_latest.csv"
    with csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "timestamp",
                "spot_code",
                "index_name",
                "contract",
                "role",
                "spot_close",
                "futures_close",
                "basis",
            ],
        )
        writer.writeheader()
        writer.writerows(csv_rows)

    print(f"Generated sample data: {json_path} ({json_path.stat().st_size / 1024:.1f} KB), {csv_path} ({len(csv_rows)} rows)")


if __name__ == "__main__":
    generate(Path(__file__).resolve().parent.parent / "docs" / "data")
