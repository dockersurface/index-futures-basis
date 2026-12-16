# 股指期货期差监控（IH / IF / IC / IM）

基于 Fuyao `fuyao-futures` 和 `fuyao-a-share-index` MCP，结合 GitHub Actions 定时采集 A 股四大股指期货（上证50 `IH`、沪深300 `IF`、中证500 `IC`、中证1000 `IM`）当月、次月、季月合约与对应现货指数的日线行情，计算收盘期差（`期货收盘价 - 指数收盘价`），并提供：

1. **免费静态交互网页**（`docs/`）：托管在 GitHub Pages，支持 ECharts 交互缩放、合约多选切换、1/3/5 日滚动平滑、交易日筛选、升贴水 0 轴参考线、近 5 个交易日收盘期差对比、浅色/深色主题与 CSV 导出。
2. **Streamlit 应用**（`streamlit_app.py`）：默认读取定时生成的 `docs/data/basis.json`，提供日线期差和近 5 日收盘对比，也支持在侧边栏切换到 Fuyao MCP 实时抓取。

---

## 快速上线步骤（公开仓库免费部署）

1. **推送代码到 GitHub 公开仓库**（例如 `dockersurface/index-futures-basis`）。
2. **开启 GitHub Pages**：
   - 打开仓库 `Settings → Pages`
   - 在 **Build and deployment → Source** 中选择 **`GitHub Actions`**
3. **检查 Actions 写入权限**：
   - 打开 `Settings → Actions → General → Workflow permissions`
   - 确保选中 **Read and write permissions**（工作流已声明 `contents: write`，保持默认允许即可）
4. **配置 Fuyao API Key**：
   - 在仓库 `Settings → Secrets and variables → Actions` 中新增 Repository secret，名称设为 `FUYAO_API_KEY`
   - API Key 通过 `X-api-key` 请求头发送，工作流不会把密钥写入仓库文件或日志
5. **手动触发首次采集与发布**：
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
| **完整绘图原始 JSON**（最近 10 个交易日 + 近 5 日） | `https://dockersurface.github.io/index-futures-basis/data/basis.json` | `https://raw.githubusercontent.com/dockersurface/index-futures-basis/main/docs/data/basis.json` |
| **最近 10 个交易日日线对齐 CSV** | `https://dockersurface.github.io/index-futures-basis/data/basis_latest.csv` | `https://raw.githubusercontent.com/dockersurface/index-futures-basis/main/docs/data/basis_latest.csv` |
| **近 5 个交易日收盘期差 CSV** | `https://dockersurface.github.io/index-futures-basis/data/basis_daily_1500.csv` | `https://raw.githubusercontent.com/dockersurface/index-futures-basis/main/docs/data/basis_daily_1500.csv` |

### `basis.json` 核心字段说明

- `updated_at`：最新抓取时间（北京时间 `Asia/Shanghai`）
- `trading_dates`：最近 10 个交易日期列表
- `groups[]`：四大指数（`000016` 上证50、`000300` 沪深300、`000905` 中证500、`000852` 中证1000）
  - `series[合约代码].points`：`[[日期, 现货收盘价, 期货收盘价, 收盘期差], ...]`（日线对齐数组）
  - `latest_spot_snapshot`：Fuyao 指数行情快照的最新价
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

脚本 [`scripts/fetch_basis.py`](scripts/fetch_basis.py) 使用 Fuyao MCP 构建期货与现货指数的日线期差：

- **期现数据均来自 Fuyao**：期货使用 `get_futures_prices_daily`，现货指数使用 `get_a_share_index_prices_snapshot` 与 `get_a_share_index_prices_historical`。通过同一交易日的期货、指数收盘价计算期差。
- **MCP 密钥管理**：本地运行前设置 `FUYAO_API_KEY` 环境变量；GitHub Actions 从仓库 Secret `FUYAO_API_KEY` 读取。
- **日线粒度说明**：目前授权的指数 MCP 未开放分钟级指数行情。为了让期现时间点一致，页面按日线展示，不将单一实时快照复制成分钟序列。
- **北京时间与自动换月**：强制使用 `Asia/Shanghai` 时区；若当前日期已过当月第三个周五（中金所股指期货交割日），自动顺延至下月基准合约（也可通过 `--month 2612` 手动指定）。
- **防风控请求节奏与重试**：MCP 请求失败时采用带随机抖动的指数退避；接口间隔可通过 `--min-delay` / `--max-delay` 调整。
- **原子写入保护**：仅在成功对齐有效期差数据后才覆盖 `docs/data/basis.json`，休市或上游偶发故障不会清空已有页面数据。

---

## 本地运行

### 1. 手动抓取数据

```bash
export FUYAO_API_KEY="<your-api-key>"
pip install -r requirements.txt
python scripts/fetch_basis.py
```

Windows PowerShell 可先运行 `$env:FUYAO_API_KEY = "<your-api-key>"` 再执行抓取脚本。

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
在 Streamlit Cloud 的应用设置中也需要配置 `FUYAO_API_KEY` Secret 才能启用实时抓取。期差与复盘中的指数 K 线由 Fuyao 指数历史日线获取。市场涨跌分布、全市场成交额和预测继续走原同花顺接口，沪深成交额拆分沿用新浪指数快照，涨停、跌停和炸板股池直接请求原东方财富 HTTP 接口。盘中实时涨跌家数与成交额预测也使用同花顺轻量接口。

收盘复盘暂不生成港股指数、南向资金以及“昨日涨停今日表现”字段。
