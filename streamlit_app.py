"""股指期货期差监控 - Streamlit 版本

默认直接读取 GitHub Actions 定时更新的 docs/data/basis.json（秒开，无需等待 akshare）；
也可在左侧边栏切换为“实时抓取（akshare）”模式即时拉取最新行情。
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import altair as alt
import pandas as pd
import streamlit as st

DATA_PATH = Path(__file__).resolve().parent / "docs" / "data" / "basis.json"
CN_TZ = ZoneInfo("Asia/Shanghai")

st.set_page_config(
    page_title="股指期货期差监控",
    page_icon="📈",
    layout="wide",
)


@st.cache_data(ttl=120)
def load_cached_json(path_str: str, mtime: float) -> dict[str, Any]:
    del mtime  # 仅用于触发缓存失效
    return json.loads(Path(path_str).read_text(encoding="utf-8"))


@st.cache_data(ttl=300)
def fetch_live_payload(month_override: str) -> dict[str, Any]:
    from scripts.fetch_basis import build_payload, resolve_input_month

    now_cn = dt.datetime.now(CN_TZ)
    input_month = int(month_override) if month_override.strip() else resolve_input_month(now_cn)
    payload, _ = build_payload(input_month=input_month, now_cn=now_cn)
    return payload


def build_resampled_series(
    points: list[list[Any]],
    rolling_window: int,
    resample_minutes: int,
    allowed_dates: set[str],
) -> pd.DataFrame:
    if not points:
        return pd.DataFrame(columns=["时间", "期差", "现货", "期货"])

    df = pd.DataFrame(points, columns=["时间", "现货", "期货", "原始期差"])
    df["日期"] = df["时间"].str.slice(0, 10)
    if allowed_dates:
        df = df[df["日期"].isin(allowed_dates)]
    if df.empty:
        return pd.DataFrame(columns=["时间", "期差", "现货", "期货"])

    df["时间"] = pd.to_datetime(df["时间"])
    df = df.set_index("时间").sort_index()
    df["期差"] = df["原始期差"].rolling(window=rolling_window, min_periods=rolling_window).mean()
    df = df.dropna(subset=["期差"])
    if df.empty:
        return pd.DataFrame(columns=["时间", "期差", "现货", "期货"])

    rule = f"{resample_minutes}min"
    sampled = df[["期差", "现货", "期货"]].resample(rule).first().dropna().reset_index()
    sampled["期差"] = sampled["期差"].round(2)
    return sampled


def main() -> None:
    st.title("股指期货期差监控（IH / IF / IC / IM）")

    with st.sidebar:
        st.header("数据源与参数")
        mode = st.radio("数据模式", ["读取定时缓存（推荐）", "实时抓取（akshare）"], index=0)
        month_override = ""
        if mode == "实时抓取（akshare）":
            month_override = st.text_input("可选基准年月（如 2612，留空自动）", value="")

        rolling_window = st.select_slider("滚动平滑窗口（分钟）", options=[1, 3, 5, 10], value=3)
        resample_minutes = st.select_slider("抽样频率（分钟）", options=[1, 5, 15], value=5)
        date_scope = st.radio("日期范围", ["最近两个交易日", "仅最新交易日"], index=0)
        show_zero_line = st.checkbox("显示 0 轴（升贴水分界）", value=True)

    if mode == "实时抓取（akshare）":
        with st.spinner("正在调用 akshare 获取最新期货与现货分钟行情..."):
            payload = fetch_live_payload(month_override)
    else:
        if not DATA_PATH.exists():
            st.error(f"未找到缓存数据文件：{DATA_PATH}。请先运行 `python scripts/fetch_basis.py`。")
            st.stop()
        payload = load_cached_json(str(DATA_PATH), DATA_PATH.stat().st_mtime)

    trading_dates: list[str] = payload.get("trading_dates", [])
    allowed_dates = (
        {trading_dates[-1]}
        if date_scope == "仅最新交易日" and trading_dates
        else set(trading_dates)
    )

    sample_tag = "（示例数据，等待首次 Actions 抓取真实行情）" if payload.get("is_sample") else ""
    st.caption(
        f"更新时间：{payload.get('updated_at', '-')} ({payload.get('timezone', 'Asia/Shanghai')})  |  "
        f"交易日：{', '.join(trading_dates) or '-'}  |  基准月：{payload.get('input_month', '-')} {sample_tag}"
    )

    groups = payload.get("groups", [])
    cols = st.columns(len(groups) or 4)
    for col, grp in zip(cols, groups):
        contracts = grp.get("contracts", [])
        near_c = contracts[0] if contracts else ""
        near_series = grp.get("series", {}).get(near_c, {})
        latest_basis = near_series.get("latest_basis")
        basis_str = f"{latest_basis:+.2f}" if isinstance(latest_basis, (int, float)) else "-"
        col.metric(
            label=f"{grp['name']} ({grp['prefix']})",
            value=f"{grp.get('latest_spot', '-')}",
            delta=f"{near_c} 期差 {basis_str}",
            delta_color="normal",
        )

    st.divider()

    for grp in groups:
        spot_code = grp["spot_code"]
        contracts = grp["contracts"]
        st.subheader(f"期差折线图 - {grp['name']}（{spot_code}）")

        selected = st.multiselect(
            "选择合约",
            options=contracts,
            default=contracts,
            key=f"ms_{spot_code}",
        )

        frames = []
        for contract in selected:
            s_obj = grp.get("series", {}).get(contract)
            if not s_obj:
                continue
            df_tmp = build_resampled_series(
                points=s_obj.get("points", []),
                rolling_window=rolling_window,
                resample_minutes=resample_minutes,
                allowed_dates=allowed_dates,
            )
            if not df_tmp.empty:
                df_tmp["合约"] = f"{contract} ({s_obj.get('role', '')})"
                frames.append(df_tmp)

        if not frames:
            st.info("当前筛选条件下暂无可展示数据。")
            continue

        df_long = pd.concat(frames, ignore_index=True)
        # 与原始脚本保持一致：构造连续交易时段序号消除休市空档
        df_long["序号"] = df_long.groupby("合约").cumcount()

        base = (
            alt.Chart(df_long)
            .mark_line(strokeWidth=2)
            .encode(
                x=alt.X("序号:Q", title=None, axis=alt.Axis(labels=False, ticks=False)),
                y=alt.Y("期差:Q", title="期差（期货 - 现货）", scale=alt.Scale(zero=False)),
                color=alt.Color("合约:N", title="合约"),
                tooltip=[
                    alt.Tooltip("时间:T", title="时间", format="%m-%d %H:%M"),
                    alt.Tooltip("合约:N", title="合约"),
                    alt.Tooltip("期差:Q", title="期差", format="+.2f"),
                    alt.Tooltip("期货:Q", title="期货价", format=".2f"),
                    alt.Tooltip("现货:Q", title="现货价", format=".2f"),
                ],
            )
            .properties(height=310)
            .interactive()
        )

        if show_zero_line:
            zero_rule = alt.Chart(pd.DataFrame({"y": [0]})).mark_rule(
                color="#888888", strokeDash=[4, 4]
            ).encode(y="y:Q")
            chart = zero_rule + base
        else:
            chart = base

        st.altair_chart(chart, use_container_width=True)


if __name__ == "__main__":
    main()
