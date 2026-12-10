# 股指期货期差监控（IH / IF / IC / IM）

基于 `akshare` + GitHub Actions 定时采集 A 股四大股指期货（上证50 `IH`、沪深300 `IF`、中证500 `IC`、中证1000 `IM`）当月、次月、季月合约与对应现货指数的 1 分钟行情，计算实时升贴水期差（`期货价格 - 现货指数`），并提供：

1. **免费静态交互网页**（`docs/`）：托管在 GitHub Pages，支持 ECharts 交互缩放、合约多选切换、滚动平滑窗口（1/3/5/10 分钟）、抽样频率（1/5/15 分钟）、交易日筛选、升贴水 0 轴参考线、**近 5 个交易日 15:00 收盘期差对比（分组柱图/趋势线 + 对比表）**、浅色/深色主题与 CSV 导出。
2. **Streamlit 应用**（`streamlit_app.py`）：默认读取定时生成的 `docs/data/basis.json`（秒开），同样包含两日分钟期差与近 5 日 15:00 收盘对比，也支持在侧边栏一键切换为实时调用 `akshare` 拉取。

---

## 快速上线步骤（公开仓库免费部署）

1. **推送代码到 GitHub 公开仓库**（例如 `dockersurface/index-futures-basis`）。
2. **开启 GitHub Pages**：
   - 打开仓库 `Settings → Pages`
   - 在 **Build and deployment → Source** 中选择 **`GitHub Actions`**
3. **检查 Actions 写入权限**：
   - 打开 `Settings → Actions → General → Workflow permissions`
   - 确保选中 **Read and write permissions**（工作流已声明 `contents: write`，保持默认允许即可）
4. **手动触发首次采集与发布**：
   - 打开仓库的 `Actions` 标签页 → 选择 **`Fetch Basis Data & Deploy Pages`**
   - 点击 **`Run workflow`**
   - 运行完成后即可访问：`https://dockersurface.github.io/index-futures-basis/`

---

## 原始数据链接接口（支持跨域 `GET` 直调）

每次 GitHub Actions 抓取完成后，以下静态数据接口会同步更新（GitHub Pages 原生支持 `CORS`，可直接被前端页面、Python、Excel / PowerQuery 或任意客户端拉取）：

| 数据类型 | GitHub Pages 接口（推荐，支持 CORS） | GitHub Raw 直链 |
| --- | --- | --- |
| **极简近 5 日 15:00 JSON（< 1 KB，防截断）** | `https://dockersurface.github.io/index-futures-basis/data/latest.json` | `https://raw.githubusercontent.com/dockersurface/index-futures-basis/main/docs/data/latest.json` |
| **极简纯文本摘要（< 1 KB，适合 AI / 定时读取）** | `https://dockersurface.github.io/index-futures-basis/data/summary.txt` | `https://raw.githubusercontent.com/dockersurface/index-futures-basis/main/docs/data/summary.txt` |
| **完整绘图原始 JSON**（两日 1 分钟 + 近 5 日 15:00） | `https://dockersurface.github.io/index-futures-basis/data/basis.json` | `https://raw.githubusercontent.com/dockersurface/index-futures-basis/main/docs/data/basis.json` |
| **两日 1 分钟原始对齐 CSV** | `https://dockersurface.github.io/index-futures-basis/data/basis_latest.csv` | `https://raw.githubusercontent.com/dockersurface/index-futures-basis/main/docs/data/basis_latest.csv` |
| **近 5 日 15:00 收盘期差 CSV** | `https://dockersurface.github.io/index-futures-basis/data/basis_daily_1500.csv` | `https://raw.githubusercontent.com/dockersurface/index-futures-basis/main/docs/data/basis_daily_1500.csv` |

### `basis.json` 核心字段说明

- `updated_at`：最新抓取时间（北京时间 `Asia/Shanghai`）
- `trading_dates`：盘中两日交易日期列表
- `groups[]`：四大指数（`000016` 上证50、`000300` 沪深300、`000905` 中证500、`000852` 中证1000）
  - `series[合约代码].points`：`[[时间, 现货收盘价, 期货收盘价, 原始期差], ...]`（1 分钟级对齐数组）
  - `daily_1500`：近 5 个交易日 `15:00` 收盘价、期差及较前日变动

---

## 定时采集计划

工作流 [`.github/workflows/update-and-deploy.yml`](.github/workflows/update-and-deploy.yml) 默认按**北京时间（UTC+8）周一至周五**错峰每 10 分钟自动执行（偏移 `+2` 分钟，避开整点/整十分全网抓取高峰）：

- **上午盘**：`09:32–11:32` 每 10 分钟一次（`09:32, 09:42, 09:52, ..., 11:32`）
- **下午盘**：`13:02–15:12` 每 10 分钟一次（`13:02, 13:12, 13:22, ..., 15:12`）
- **收盘兜底**：`15:32`

> 每次抓取成功后，工作流会自动将最新 `docs/data/basis.json` 和 `docs/data/basis_latest.csv` 提交回 `main` 分支，并紧接着部署最新的 GitHub Pages 页面。

---

## 数据抓取细节说明

脚本 [`scripts/fetch_basis.py`](scripts/fetch_basis.py) 在原脚本基础上做了以下工程加固：

- **北京时间与自动换月**：强制使用 `Asia/Shanghai` 时区；若当前日期已过当月第三个周五（中金所股指期货交割日），自动顺延至下月基准合约（也可通过 `--month 2612` 手动指定）。
- **防风控请求节奏与重试**：每个期货合约仅请求一次 `ak.futures_zh_minute_sina`，各次接口请求之间加入 `1.2–2.5s` 随机间隔（可通过 `--min-delay` / `--max-delay` 调整），重试采用带随机抖动的指数退避。
- **现货接口自动回退**：优先使用 `ak.index_zh_a_hist_min_em`（东财）；若海外 GitHub Runner IP 访问东财偶发超时，自动回退至新浪分钟接口 `ak.stock_zh_a_minute`。
- **原子写入保护**：仅在成功对齐有效期差数据后才覆盖 `docs/data/basis.json`，休市或上游偶发故障不会清空已有页面数据。

---

## 本地运行

### 1. 手动抓取数据

```bash
pip install -r requirements.txt
python scripts/fetch_basis.py
```

### 2. 本地预览静态网页

```bash
python -m http.server 8000 --directory docs
# 浏览器打开 http://localhost:8000
```

### 3. 本地运行或部署 Streamlit 版本

```bash
pip install -r requirements-streamlit.txt
streamlit run streamlit_app.py
```

如需部署到 [Streamlit Community Cloud](https://share.streamlit.io/)，新建应用时选择本仓库、主文件填 `streamlit_app.py` 即可（依赖文件可指定 `requirements-streamlit.txt`）。
