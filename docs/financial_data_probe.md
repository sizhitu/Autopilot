# 长期投资价值模块：数据探针与模型验证

> 当前免费日常冷备入口已改为 `scripts/archive/financial_cold_storage.py`：美股 SEC EDGAR + A 股 AKShare，写入独立 Parquet/JSON 冷备。本文保留的是早期手动探针说明；其中 TuShare A 股适配器仅作可选备用，不是日常任务依赖。详见 `docs/financial_cold_storage.md`。

本模块是独立财务分析层，当前不接入 `/api/quote`，不修改前端，也不会增加行情请求耗时。数据抓取只在手动运行探针时发生。

## 样本

- 美股：ETN、ISRG、ASTS（SEC EDGAR companyfacts）
- A 股：600519.SH 贵州茅台、300750.SZ 宁德时代、002415.SZ 海康威视（TuShare Pro）
- 默认抓取最近 10 个完整财年；核心预测窗口为最近 5 年。

## 运行

```bash
export SEC_USER_AGENT="Autopilot your-contact-email@example.com"
export TUSHARE_TOKEN="你的 TuShare Pro Token"
python scripts/financial_data_probe.py
```

- SEC 请求必须设置可识别的 User-Agent 和联系邮箱。
- A 股请求需要有效 TuShare Pro Token 和相应接口权限。
- 只跑美股可以不设置 TuShare Token；不设置 SEC_USER_AGENT 则跳过美股。
- Token、联系邮箱不要写入代码或提交 Git。
- 结果写入本地 `financial_probe_output/`，不会自动上传。

## 已实现的数据口径

### 美股
- CFO：优先读取 US-GAAP `NetCashProvidedByUsedInOperatingActivities`。
- CapEx：优先读取 `PaymentsToAcquirePropertyPlantAndEquipment`，缺失时回退 `PaymentsToAcquireProductiveAssets`。
- 稀释股数：`WeightedAverageNumberOfDilutedSharesOutstanding`。
- 收入：优先读取 `RevenueFromContractWithCustomerExcludingAssessedTax`，并以 `Revenues`、`SalesRevenueNet` 回填缺失财年。
- 仅接受 10-K/20-F/40-F 约 330–400 天年度事实；同一财年优先 filed 日期较新的披露。
- XBRL 自定义标签、不同币种单位、复杂 CapEx 组成仍需样本核验；没有匹配字段时保留 null，不猜值。

### A 股
- CFO：TuShare `cashflow.n_cashflow_act`。
- CapEx：TuShare `cashflow.c_pay_acq_const_fiolta`。
- 收入：TuShare `income.total_revenue`。
- 稀释股数当前以 `income.n_income_attr_p / income.diluted_eps` 推导，明确标注 `diluted_eps_derived_proxy`。它是股数代理值，不是正式披露的稀释加权平均股数；A 股结果必须显示代理口径，不得与美股已披露股数口径混淆。
- 只取 12 月 31 日年报，避免将前三季度累计现金流误作单季值；优先选择 TuShare 标记的最新修订记录，再比较公告日期。
- TuShare 报表金额通常以万元计，运行后仍需核对实际返回字段单位、合并口径和权限。

## 计算逻辑

1. `FCF = CFO - abs(CapEx)`。任何输入字段缺失时 FCF 为 null，不补零。
2. `FCF/share = FCF / diluted_shares`。股数缺失或非正数时不计算。
3. 历史五年 CAGR：比较相隔五个财年的每股 FCF；起点或终点非正时返回不适用，不把负转正包装成 CAGR。
4. 未来五年基准预测：
   - 最近五年收入 CAGR；
   - 最近五个有效年度 FCF/收入利润率中位数（至少三年有效）；
   - 最近五年稀释股数 CAGR；
   - 以收入增长、FCF 利润率和股数变化推算期末每股 FCF。
   - 这是透明的历史外推基准，不是公司指引或分析师一致预期。ASTS 等负 FCF 公司不强行外推。
5. 风险调整后年化回报：
   - 当前股价 / 当前每股 FCF 得到当前 P/FCF；
   - 期末估值倍数分别采用当前 P/FCF 的 0.75x、1.00x、1.25x；
   - 悲观/基准/乐观概率分别 25%/50%/25%；
   - 计算概率加权情景年化回报，再减去 0.5 倍下行偏差。
   - 默认不计未来股息；可传入五年每股累计股息。所有概率、倍数和惩罚系数均为显式启发式假设，不应误称客观预测或统计风险模型。

## 测试

本地运行：

```bash
python -m pip install pytest requests
python -m pytest -q tests/test_long_term_value.py
```

GitHub Actions 会在该功能分支 push 和相关 PR 变更时自动运行同一组测试。测试全部使用本地 fixture/mock，不访问 SEC 或 TuShare，不需要密钥。

## 上线前必须人工核验

- SEC XBRL 字段映射、财年期间、单位及重述记录；
- A 股合并报表、TuShare 更新标志、金额单位和股数代理口径；
- 真实样本中收入、CFO、CapEx、FCF 和股数是否齐全；
- 预测输出是否对周期性/一次性异常过度敏感。

银行、保险、券商不适用普通企业 FCF 模型。当前模块不接入线上行情接口，不自动部署，不构成完整的投资决策系统。
