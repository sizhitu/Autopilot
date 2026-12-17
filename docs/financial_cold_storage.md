# 财务数据冷备（免费数据源）

本功能独立于 /api/quote 和前端。每日 GitHub Actions 采集，写入私有仓库 sizhitu/Autopilot-data 的 data/financial/。

## 数据源

- 美股：SEC EDGAR companyfacts 官方免费 XBRL API，无需 API Key；必须通过 SEC_USER_AGENT 提供可识别应用名称和联系邮箱。官方说明：https://www.sec.gov/search-filings/edgar-application-programming-interfaces
- A 股：AKShare stock_financial_report_sina，采集新浪公开三大报表，无需 Token。上游字段/网页接口可能变化，必须检查数据质量。文档：https://akshare-hh.readthedocs.io/en/latest/data/stock/stock.html

## 首批样本

美股 ETN、ISRG、ASTS；A 股 600519.SH、300750.SZ、002415.SZ。首次运行回填最近 10 个完整财年，之后每日更新。财报重述产生新版本时保留旧版本；完全相同的数据不重复追加。

## 冷备目录

    data/financial/
      annual/ETN.parquet
      annual/ISRG.parquet
      annual/ASTS.parquet
      annual/600519_SH.parquet
      annual/300750_SZ.parquet
      annual/002415_SZ.parquet
      latest/<ticker>.json
      runs/YYYY-MM-DD.json
      quarantine/YYYY-MM-DD_<ticker>.json (仅在发现拒绝记录时)

annual/*.parquet 保存按年度的版本历史；latest/*.json 保存每个财年的最新记录及计算状态；runs/*.json 记录每次任务的成功/失败结果。

## GitHub Secrets

在 Autopilot → Settings → Secrets and variables → Actions 配置：

- DATA_REPO_TOKEN：可写入私有仓 sizhitu/Autopilot-data 的 PAT（与现有行情归档共用）。
- SEC_USER_AGENT：例如 Autopilot your-real-contact-email@example.com，替换成真实可联系邮箱。

AKShare 不需要 Token。不要把密钥提交到 Git。

## 手动运行

GitHub → Actions → Daily financial cold storage → Run workflow。可选 all / us / cn。

本地：

    pip install pandas pyarrow requests akshare
    export SEC_USER_AGENT="Autopilot your-real-contact-email@example.com"
    PYTHONPATH=trading_tool python scripts/archive/financial_cold_storage.py --out /tmp/financial --years 10

## 计算口径与限制

- FCF = CFO - abs(CapEx)，缺失字段不补零。
- SEC 记录保留财报标签、披露日期、单位和来源；不同公司的 XBRL 标签可能不同，缺失时保留 null。
- AKShare 报表默认按元读取；若单位字段标记万元/亿元则转换为元。
- A 股稀释股数目前由归母净利润/稀释 EPS 推导，标记 diluted_eps_derived_proxy，不是正式披露的稀释加权平均股数。不能标记为已验证，也不应直接展示为确定性每股 FCF 结论。
- 本任务只采集、归档和做基础标准化，不调用实时股价，不计算风险调整后回报，不接入前端。
- 空响应、请求失败或字段缺失不得覆盖上次有效快照。
- 银行、保险、券商不适用普通企业 FCF 口径。


## 入库质量闸门（2026-12）

每条标准化年度记录在写入 annual Parquet / latest JSON 前先执行质量闸门：

- **拒绝（不入正式冷备）**：股票代码不匹配、财年超出本次抓取窗口、币种/金额单位不一致、股数非正数、没有任何可用财务事实等结构性错误。拒绝记录及原因单独写入 `quarantine/YYYY-MM-DD_<ticker>.json`，不覆盖旧快照。
- **警告（有限使用）**：缺少 CFO/CapEx、收入或股数，或股数来自归母净利润/稀释 EPS 推算。记录保留质量等级和警告原因；预测层继续执行更严格的完整性检查。
- **通过**：字段口径完整且股数来源明确，正常进入正式冷备。

负 CFO、负 FCF、收入下降等可能是真实经营结果，不因数值为负或增长变差而拒绝。新记录若缺失旧版本已有的任一关键事实，或完整字段数量更少，不得成为最新版本。若本次全部记录被拒绝，任务失败并保留原有 latest 快照。

质量闸门只处理已经抓取的数据，不增加上游请求，也不触碰行情 API。


## 临时标准化暂存区

每次采集的标准化年度记录和逐条质量判定先写入 GitHub Actions Runner 临时目录，不进入正式冷备仓库；任务结束后作为 Actions Artifact 保留 7 天，便于检查上游字段变化。拒绝记录的摘要与原因另存于冷备仓库的 quarantine 目录，方便追踪；正式 annual/latest 只接收通过质量闸门的记录及带明确警告的可用记录。


## 历史冷备清理

每次刷新股票时，也会重新校验该股票已有 Parquet 年度记录。结构性无效的旧记录会迁入 quarantine，并从正式 annual/latest 结果中排除；可用的历史记录（包括负 CFO / 负 FCF）继续保留。若本次新抓取全部被拒绝，但仍有合格旧记录，则继续使用旧记录，不因一次上游异常清空历史数据。
