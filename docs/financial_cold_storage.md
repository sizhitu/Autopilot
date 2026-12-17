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
