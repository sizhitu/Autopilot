# 历史 FCF 数据源探针（第一阶段）

本探针只验证财报字段，不接入 `/api/quote`，不改前端、不触发部署，也不生成未来预测。

## 样本与期间

- 美股：ETN、ISRG、ASTS（SEC EDGAR companyfacts）
- A 股：600519.SH 贵州茅台、300750.SZ 宁德时代、002415.SZ 海康威视（TuShare Pro）
- 自动取最近 10 个完整财年；当前年度未结束，不纳入年度比较。
- 重点分析最近 5 个完整财年，前 5 年用于观察周期性和异常波动。

## 运行

项目依赖已包含 `requests`，无需新增运行依赖。

```bash
export SEC_USER_AGENT="Autopilot your-contact-email@example.com"
export TUSHARE_TOKEN="你的 TuShare Pro Token"
python scripts/financial_data_probe.py
```

SEC 要求请求带可识别的 User-Agent 和联系邮箱；不要把邮箱或 TuShare Token 提交到 Git。只跑美股时可以不设置 TuShare Token，但必须设置 SEC_USER_AGENT。

结果写入本地 `financial_probe_output/financial_probe.json` 和 `financial_probe_output/financial_probe.csv`，该目录不应提交到仓库。

## 当前口径与限制

### 美股
- CFO：优先读取 US-GAAP `NetCashProvidedByUsedInOperatingActivities`。
- CapEx：优先读取 `PaymentsToAcquirePropertyPlantAndEquipment`，缺失时尝试 `PaymentsToAcquireProductiveAssets`。
- 稀释股数：读取 `WeightedAverageNumberOfDilutedSharesOutstanding`。
- 只取 10-K/20-F/40-F 的约 330–400 天年度期间，按财年结束年份归档；同一财年优先取 filed 日期最新的事实。
- XBRL 自定义标签、公司特殊披露、CapEx 多标签组合尚未自动映射；缺失时保留空值，不推断补齐。

### A 股
- CFO：TuShare `cashflow.n_cashflow_act`。
- CapEx：TuShare `cashflow.c_pay_acq_const_fiolta`。
- 年报：仅取 12 月 31 日报告期；按公告日期选择较新记录。
- 当前探针通过 `income.n_income_attr_p / income.diluted_eps` 推导稀释股数代理值，明确标注为 proxy，**不能冒充原始披露的稀释加权平均股数**。正式产品上线前必须补充可靠的稀释股数口径或决定采用经验证的每股 FCF 数据源。
- A 股现金流字段为年初至报告期累计值；本探针只取年报，避免把前三季度累计值误当单季数据。
- TuShare 的报表修订记录、合并报表口径和单位需要结合返回样本人工核验；若接口返回多版本，当前脚本优先公告日期较新的记录，但尚未完成所有 report_type/update_flag 组合的审计。

## 验收标准

每只股票逐年检查：
1. CFO、CapEx、股数是否有值，是否为合并报表及正确币种/单位。
2. FCF = CFO - CapEx（CapEx 按现金流出绝对值处理）。
3. 每股 FCF 只有在分母为可靠稀释股数时才作为正式值；A 股 proxy 单独展示，不与美股直接比较。
4. 负 FCF、零值或接近零时，不计算 CAGR。
5. 同一报告期有重述时，保留公告日期/来源信息并人工确认最新版本。
6. ASTS 若字段缺失或 FCF 为负，应显示数据不足/不适用，不用估算值伪造 CAGR。

只有在六只样本通过字段完整性、单位、财报期间和重述核验后，才进入统一标准层与预测模型开发。银行等金融企业不在本轮样本内。
