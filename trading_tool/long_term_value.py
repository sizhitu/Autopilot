"""Long-horizon FCF and scenario-return primitives.

This module is intentionally isolated from /api/quote. Provider access is opt-in;
all calculations are pure functions and can be tested without network access.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from math import isfinite
from statistics import median
import time
from typing import Any, Iterable, Mapping, Sequence

import requests


SEC_COMPANIES: dict[str, tuple[str, str]] = {
    "ETN": ("Eaton plc", "0001551182"),
    "ISRG": ("Intuitive Surgical, Inc.", "0001035267"),
    "ASTS": ("AST SpaceMobile, Inc.", "0001780312"),
}
CN_COMPANIES: dict[str, str] = {
    "600519.SH": "贵州茅台",
    "300750.SZ": "宁德时代",
    "002415.SZ": "海康威视",
}

SEC_COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
TUSHARE_URL = "https://api.tushare.pro"

CFO_TAGS = (
    "NetCashProvidedByUsedInOperatingActivities",
    "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
)
CAPEX_TAGS = (
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsToAcquireProductiveAssets",
)
DILUTED_SHARES_TAGS = ("WeightedAverageNumberOfDilutedSharesOutstanding",)
REVENUE_TAGS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
)


class FinancialDataError(RuntimeError):
    """Raised when a provider response is invalid or unavailable."""


@dataclass(frozen=True)
class AnnualFinancial:
    """One fiscal-year record; monetary amounts use major currency units and shares are absolute counts."""
    ticker: str
    fiscal_year: int
    cfo: float | None
    capex: float | None
    diluted_shares: float | None
    currency: str
    amount_unit: str
    share_count_basis: str
    source: str
    announcement_date: str | None = None
    cfo_tag: str | None = None
    capex_tag: str | None = None
    shares_tag: str | None = None
    revenue: float | None = None
    revenue_tag: str | None = None
    # All eligible SEC annual observations, including later comparative/restated filings.
    # Older cold-archive rows remain valid with this field unset.
    sec_fact_history: dict[str, list[dict[str, Any]]] | None = None

    @property
    def fcf(self) -> float | None:
        if self.cfo is None or self.capex is None:
            return None
        return self.cfo - abs(self.capex)

    @property
    def fcf_per_share(self) -> float | None:
        fcf = self.fcf
        if fcf is None or self.diluted_shares is None or self.diluted_shares <= 0:
            return None
        return fcf / self.diluted_shares

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["fcf"] = self.fcf
        result["fcf_per_share"] = self.fcf_per_share
        return result


def normalize_announcement_date(value: Any) -> str | None:
    """Normalize provider filing dates to ISO 8601 calendar dates."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    try:
        if len(raw) == 8 and raw.isdigit():
            parsed = date(int(raw[:4]), int(raw[4:6]), int(raw[6:8]))
        else:
            parsed = date.fromisoformat(raw[:10])
    except (TypeError, ValueError):
        return None
    return parsed.isoformat()


def _finite_number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if isfinite(number) else None


def compute_cagr(start_value: float | None, end_value: float | None,
                 years: int = 5) -> dict[str, Any]:
    """CAGR is undefined for non-positive endpoints; never disguise a turnaround."""
    start, end = _finite_number(start_value), _finite_number(end_value)
    if years <= 0:
        raise ValueError("years must be positive")
    if start is None or end is None:
        return {"value": None, "status": "missing_data", "reason": "起点或终点数据缺失"}
    if start <= 0 or end <= 0:
        return {"value": None, "status": "not_applicable",
                "reason": "FCF 每股起点和终点必须均为正数；负值转正不计算 CAGR"}
    return {"value": (end / start) ** (1.0 / years) - 1.0,
            "status": "ok", "reason": None}


def historical_fcf_per_share_cagr(records: Sequence[AnnualFinancial],
                                   years: int = 5) -> dict[str, Any]:
    """Compare the latest year with the year exactly N fiscal years earlier."""
    valid = {r.fiscal_year: r.fcf_per_share for r in records}
    if not valid:
        return {"value": None, "status": "missing_data", "reason": "没有可用年度数据"}
    latest_year = max(valid)
    start_year = latest_year - years
    if start_year not in valid or latest_year not in valid:
        return {"value": None, "status": "missing_data",
                "reason": f"缺少 {start_year} 或 {latest_year} 财年数据"}
    window_years = range(start_year, latest_year + 1)
    missing_years = [year for year in window_years if year not in valid or valid[year] is None]
    if missing_years:
        return {"value": None, "status": "missing_data",
                "reason": f"五年窗口内缺少每股 FCF 数据：{', '.join(map(str, missing_years))}"}
    non_positive_years = [year for year in window_years if valid[year] <= 0]
    if non_positive_years:
        return {"value": None, "status": "not_applicable",
                "reason": f"五年窗口内存在非正每股 FCF（{', '.join(map(str, non_positive_years))}），"
                          "期间跨越零点或处于负值，CAGR 不具备可比意义"}
    return compute_cagr(valid[start_year], valid[latest_year], years)


def classify_fcf_trend(records: Sequence[AnnualFinancial]) -> dict[str, Any]:
    """Classify the latest two consecutive annual FCF observations without CAGR."""
    by_year = {row.fiscal_year: row for row in records}
    if not by_year:
        return {"status": "missing_data", "label": "数据不足",
                "reason": "没有年度财务数据"}
    latest_year = max(by_year)
    latest = by_year[latest_year].fcf
    previous_row = by_year.get(latest_year - 1)
    if latest is None or previous_row is None or previous_row.fcf is None:
        return {"status": "missing_data", "label": "数据不足",
                "reason": f"缺少 {latest_year - 1} 或 {latest_year} 财年完整 FCF 数据"}
    previous = previous_row.fcf
    if previous < 0 <= latest:
        status, label = "turned_positive", "现金流转正"
    elif previous >= 0 > latest:
        status, label = "turned_negative", "现金流转负"
    elif latest < 0:
        if latest > previous:
            status, label = "negative_narrowing", "负现金流收窄"
        elif latest < previous:
            status, label = "negative_widening", "负现金流扩大"
        else:
            status, label = "negative_unchanged", "负现金流持平"
    elif latest > previous:
        status, label = "positive_improving", "正现金流改善"
    elif latest < previous:
        status, label = "positive_declining", "正现金流回落"
    else:
        status, label = "positive_unchanged", "正现金流持平"
    return {"status": status, "label": label, "latest_fcf": latest,
            "previous_fcf": previous, "change": latest - previous,
            "latest_fiscal_year": latest_year,
            "previous_fiscal_year": latest_year - 1,
            "reason": "按最近两个连续财年的年度 FCF 绝对额比较；不等同于盈利增长率"}


def forecast_fcf_per_share_cagr(base_fcf_per_share: float | None,
                                 annual_fcf_growth: float,
                                 annual_share_dilution: float = 0.0,
                                 years: int = 5) -> dict[str, Any]:
    """Transparent assumption-driven projection; not an opaque auto-forecast.

    Growth and dilution are annual compound rates expressed as decimals.
    The caller must supply an explicit, reviewed growth assumption.
    """
    base = _finite_number(base_fcf_per_share)
    growth = _finite_number(annual_fcf_growth)
    dilution = _finite_number(annual_share_dilution)
    if years <= 0:
        raise ValueError("years must be positive")
    if base is None or growth is None or dilution is None:
        return {"value": None, "terminal_fcf_per_share": None,
                "status": "missing_data", "reason": "缺少基础 FCF 或增长/稀释假设"}
    if base <= 0:
        return {"value": None, "terminal_fcf_per_share": None,
                "status": "not_applicable", "reason": "当前每股 FCF 非正，不适合用 CAGR 外推"}
    if growth <= -1 or dilution <= -1:
        raise ValueError("annual growth and dilution must be greater than -100%")
    terminal = base * ((1 + growth) / (1 + dilution)) ** years
    return {"value": (terminal / base) ** (1 / years) - 1,
            "terminal_fcf_per_share": terminal, "status": "assumption_based",
            "reason": "基于显式输入的 FCF 增长和股数稀释假设，不代表自动预测"}


def forecast_fcf_per_share_from_history(records: Sequence[AnnualFinancial],
                                             years: int = 5) -> dict[str, Any]:
    """Baseline projection from revenue CAGR, median FCF margin and diluted-share trend."""
    ordered = sorted(records, key=lambda row: row.fiscal_year)
    if years <= 0:
        raise ValueError("years must be positive")
    if not ordered:
        return {"value": None, "status": "missing_data", "reason": "没有历史财务数据"}
    latest = ordered[-1]
    start_year = latest.fiscal_year - years
    by_year = {row.fiscal_year: row for row in ordered}
    start = by_year.get(start_year)
    if start is None or start.revenue is None or latest.revenue is None:
        return {"value": None, "status": "missing_data",
                "reason": f"缺少 {start_year} 至 {latest.fiscal_year} 财年收入数据"}
    if start.revenue <= 0 or latest.revenue <= 0:
        return {"value": None, "status": "not_applicable", "reason": "收入必须为正数"}
    if latest.fcf_per_share is None or latest.fcf_per_share <= 0:
        return {"value": None, "status": "not_applicable",
                "reason": "最新年度每股 FCF 非正，不适合外推"}
    # A five-year endpoint CAGR must not silently bridge missing fiscal years
    # or incomplete annual statements. Require all six observations (t-5 ... t).
    required_years = list(range(start_year, latest.fiscal_year + 1))
    missing_years = [year for year in required_years if year not in by_year]
    if missing_years:
        return {"value": None, "status": "missing_data",
                "reason": "五年预测窗口缺少财年：" + ", ".join(map(str, missing_years))}
    required_fields = ("revenue", "cfo", "capex", "diluted_shares")
    incomplete = [
        (year, field) for year in required_years
        for field in required_fields if getattr(by_year[year], field) is None
    ]
    if incomplete:
        details = "；".join(f"{year} 年缺少 {field}" for year, field in incomplete)
        return {"value": None, "status": "missing_data",
                "reason": "五年预测窗口关键字段不完整：" + details}
    invalid_years = [
        year for year in required_years
        if by_year[year].revenue <= 0 or by_year[year].diluted_shares <= 0
    ]
    if invalid_years:
        return {"value": None, "status": "not_applicable",
                "reason": "以下年度收入或稀释股数非正：" + ", ".join(map(str, invalid_years))}
    share_bases = {by_year[year].share_count_basis for year in required_years}
    if None in share_bases or "" in share_bases or "unavailable" in share_bases:
        return {"value": None, "status": "missing_data",
                "reason": "五年预测窗口存在不可用的股数来源"}
    if len(share_bases) > 1:
        details = "、".join(sorted(str(item) for item in share_bases))
        return {"value": None, "status": "caution",
                "reason": f"五年预测窗口股数口径发生变化（{details}），无法确认年度可比性"}
    revenue_growth = (latest.revenue / start.revenue) ** (1 / years) - 1
    window = [by_year[year] for year in range(start_year + 1, latest.fiscal_year + 1)]
    margins = [row.fcf / row.revenue for row in window]
    if len(margins) != years:
        return {"value": None, "status": "missing_data",
                "reason": "五年窗口内 FCF/收入年度数据不完整"}
    fcf_margin = median(margins)
    if fcf_margin <= 0:
        return {"value": None, "status": "not_applicable",
                "reason": "过去五年 FCF/收入中位数非正，无法建立正向现金流基准"}
    margin_min, margin_max = min(margins), max(margins)
    recent_three_margin = median(margins[-3:])
    margin_warnings = []
    if margin_min <= 0:
        margin_warnings.append("五年窗口内存在非正 FCF 利润率")
    if margin_max - margin_min >= 0.20:
        margin_warnings.append("五年 FCF 利润率区间超过 20 个百分点")
    if abs(recent_three_margin - fcf_margin) >= 0.10:
        margin_warnings.append("最近三年 FCF 利润率中位数与五年中位数相差至少 10 个百分点")
    if (start.diluted_shares is None or latest.diluted_shares is None
            or start.diluted_shares <= 0 or latest.diluted_shares <= 0):
        return {"value": None, "status": "missing_data", "reason": "缺少稀释股数趋势"}
    # EPS-derived proxy share counts may use inconsistent split/restatement bases.
    # A >=20% one-year discontinuity is not safe to compound into a five-year forecast.
    proxy_rows = [row for row in ordered
                  if row.share_count_basis == "diluted_eps_derived_proxy"
                  and row.diluted_shares is not None and row.diluted_shares > 0]
    proxy_rows.sort(key=lambda row: row.fiscal_year)
    proxy_jumps = [
        (previous.fiscal_year, current.fiscal_year,
         current.diluted_shares / previous.diluted_shares - 1)
        for previous, current in zip(proxy_rows, proxy_rows[1:])
        if current.fiscal_year == previous.fiscal_year + 1
        and abs(current.diluted_shares / previous.diluted_shares - 1) >= 0.20
    ]
    if proxy_jumps:
        details = "；".join(
            f"{first}-{second} 年 {change:+.1%}" for first, second, change in proxy_jumps
        )
        return {
            "value": None, "status": "caution",
            "reason": f"估算股数存在年度大幅跳变（{details}），可能受送转股或 EPS 追溯调整影响；"
                      "在股数口径核实前不进行五年外推",
            "share_count_discontinuities": [
                {"from_year": first, "to_year": second, "change": change}
                for first, second, change in proxy_jumps
            ],
        }
    share_growth = (latest.diluted_shares / start.diluted_shares) ** (1 / years) - 1
    projected_revenue = latest.revenue * (1 + revenue_growth) ** years
    projected_shares = latest.diluted_shares * (1 + share_growth) ** years
    projected_fcf_per_share = projected_revenue * fcf_margin / projected_shares
    result = compute_cagr(latest.fcf_per_share, projected_fcf_per_share, years)
    result.update({
        "status": "model_based" if result["status"] == "ok" else result["status"],
        "terminal_fcf_per_share": projected_fcf_per_share,
        "assumptions": {"revenue_cagr": revenue_growth,
                        "median_historical_fcf_margin": fcf_margin,
                        "min_historical_fcf_margin": margin_min,
                        "max_historical_fcf_margin": margin_max,
                        "recent_3y_median_fcf_margin": recent_three_margin,
                        "fcf_margin_warnings": margin_warnings,
                        "diluted_share_cagr": share_growth, "forecast_years": years},
        "reason": "基于完整年度收入、FCF 利润率和可比股数口径的基准情景；不代表公司指引",
    })
    return result


def risk_adjusted_return_from_fcf(current_price: float,
                                  current_fcf_per_share: float | None,
                                  terminal_fcf_per_share: float | None,
                                  years: int = 5,
                                  dividends_per_share: float = 0.0,
                                  downside_penalty: float = 0.5) -> dict[str, Any]:
    """Estimate five-year return using DCF-implied exit multiples independent of entry price.

    This is a transparent scenario model, not a historical-multiple backtest.
    Terminal multiples are Gordon-growth implied: (1 + g) / (cost_of_equity - g).
    """
    price = _finite_number(current_price)
    current_fcf = _finite_number(current_fcf_per_share)
    terminal_fcf = _finite_number(terminal_fcf_per_share)
    dividends = _finite_number(dividends_per_share)
    if price is None or price <= 0 or current_fcf is None or current_fcf <= 0:
        return {"status": "not_applicable", "reason": "当前价格或当前每股 FCF 无效，无法建立估值基础"}
    if terminal_fcf is None or terminal_fcf <= 0 or dividends is None or dividends < 0:
        return {"status": "not_applicable", "reason": "预测期末每股 FCF 或股息假设无效"}
    if years <= 0:
        return {"status": "not_applicable", "reason": "预测期限无效"}

    assumptions = (
        {"name": "bear", "probability": 0.25, "fcf_factor": 0.75,
         "cost_of_equity": 0.12, "terminal_growth": 0.015},
        {"name": "base", "probability": 0.50, "fcf_factor": 1.00,
         "cost_of_equity": 0.10, "terminal_growth": 0.025},
        {"name": "bull", "probability": 0.25, "fcf_factor": 1.20,
         "cost_of_equity": 0.09, "terminal_growth": 0.03},
    )
    scenarios: list[dict[str, Any]] = []
    for item in assumptions:
        spread = item["cost_of_equity"] - item["terminal_growth"]
        if spread <= 0:
            return {"status": "not_applicable", "reason": "终值折现率必须高于永续增长率"}
        exit_multiple = (1 + item["terminal_growth"]) / spread
        scenario_terminal_fcf = terminal_fcf * item["fcf_factor"]
        terminal_value = scenario_terminal_fcf * exit_multiple
        scenarios.append({
            "name": item["name"], "probability": item["probability"],
            "terminal_price": terminal_value,
            "dividends_per_share": dividends * years,
            "terminal_fcf_per_share": scenario_terminal_fcf,
            "exit_multiple": exit_multiple,
            "cost_of_equity": item["cost_of_equity"],
            "terminal_growth": item["terminal_growth"],
        })
    result = risk_adjusted_annual_return(
        price, scenarios, years=years, downside_penalty=downside_penalty
    )
    annualized_by_name = {item["name"]: item["annualized_return"] for item in result["scenarios"]}
    result["scenarios"] = [
        {**item, "annualized_return": annualized_by_name[item["name"]]}
        for item in scenarios
    ]
    result.update({
        "status": "scenario_based",
        "model": "dcf_implied_exit_multiple",
        "valuation_quality": "assumption_based",
        "assumptions": {
            "bear_probability": 0.25, "base_probability": 0.50,
            "bull_probability": 0.25,
            "bear_fcf_factor": 0.75, "base_fcf_factor": 1.0,
            "bull_fcf_factor": 1.2,
            "exit_multiple_method": "(1 + 永续增长率) / (股权回报要求 - 永续增长率)",
            "historical_multiple_backtest": False,
        },
        "reason": "基于独立于当前买入价的DCF隐含退出倍数；属于假设情景估算，非历史估值回测",
    })
    return result




def _linear_percentile(values: Sequence[float], probability: float) -> float | None:
    """Linear-interpolated percentile, matching the PIT diagnostic implementation."""
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * probability
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight




def implied_5y_fcf_growth_from_price(
    current_price: float,
    current_fcf_per_share: float | None,
    cost_of_equity: float,
    terminal_growth: float,
    years: int = 5,
    fade_years: int = 5,
    fcf_factor: float = 1.0,
    lower_growth_bound: float = -0.50,
    upper_growth_bound: float = 1.00,
    iterations: int = 80,
) -> dict[str, Any]:
    """Reverse-DCF: solve the five-year FCF/share CAGR implied by today's price."""
    price = _finite_number(current_price)
    base_fcf = _finite_number(current_fcf_per_share)
    discount_rate = _finite_number(cost_of_equity)
    stable_growth = _finite_number(terminal_growth)
    factor = _finite_number(fcf_factor)
    low = _finite_number(lower_growth_bound)
    high = _finite_number(upper_growth_bound)
    if (price is None or price <= 0 or base_fcf is None or base_fcf <= 0
            or discount_rate is None or stable_growth is None or factor is None
            or factor <= 0 or low is None or high is None or low <= -1 or high <= low
            or discount_rate <= stable_growth or stable_growth <= -1
            or years <= 0 or fade_years <= 0 or iterations < 1):
        return {"status": "not_applicable", "reason": "反向现金流估值参数无效"}

    def intrinsic_value(growth: float) -> float:
        projected = base_fcf
        cash_flows = []
        for _ in range(years):
            projected *= 1 + growth
            cash_flows.append(projected * factor)
        for step in range(1, fade_years + 1):
            annual_growth = growth + (stable_growth - growth) * step / fade_years
            projected *= 1 + annual_growth
            cash_flows.append(projected * factor)
        value = sum(
            cash_flow / ((1 + discount_rate) ** period)
            for period, cash_flow in enumerate(cash_flows, start=1)
        )
        terminal = projected * factor * (1 + stable_growth) / (discount_rate - stable_growth)
        return value + terminal / ((1 + discount_rate) ** (years + fade_years))

    value_low = intrinsic_value(low)
    value_high = intrinsic_value(high)
    if price < value_low or price > value_high:
        return {
            "status": "not_bracketed",
            "reason": "当前价格对应的隐含增长率超出模型搜索区间",
            "value_at_lower_growth": value_low,
            "value_at_upper_growth": value_high,
            "growth_search_range": [low, high],
        }
    left, right = low, high
    for _ in range(iterations):
        middle = (left + right) / 2
        if intrinsic_value(middle) < price:
            left = middle
        else:
            right = middle
    implied = (left + right) / 2
    return {
        "status": "ok",
        "implied_5y_fcf_per_share_cagr": implied,
        "intrinsic_value_at_implied_growth": intrinsic_value(implied),
        "growth_search_range": [low, high],
        "cost_of_equity": discount_rate,
        "terminal_growth": stable_growth,
        "fcf_factor": factor,
    }


def risk_adjusted_return_from_multistage_fcf(
    current_price: float,
    current_fcf_per_share: float | None,
    forecast_5y_growth: float | None,
    years: int = 5,
    fade_years: int = 5,
    dividends_per_share: float = 0.0,
    downside_penalty: float = 0.5,
    scenarios: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Estimate horizon value by discounting an explicit post-horizon FCF fade.

    Forecast FCF/share through the first five years using the supplied growth
    estimate. Then fade growth linearly to a stable rate and discount future
    FCF/share plus a Gordon terminal value back to the investment horizon.
    No market exit multiple is assumed or imported from a peer group.
    """
    price = _finite_number(current_price)
    base_fcf = _finite_number(current_fcf_per_share)
    growth = _finite_number(forecast_5y_growth)
    dividends = _finite_number(dividends_per_share)
    if price is None or price <= 0 or base_fcf is None or base_fcf <= 0:
        return {"status": "not_applicable", "reason": "当前价格或每股自由现金流无效"}
    if growth is None or growth <= -1 or growth > 1:
        return {"status": "not_applicable", "reason": "未来五年每股自由现金流增长假设无效"}
    if dividends is None or dividends < 0 or years <= 0 or fade_years <= 0:
        return {"status": "not_applicable", "reason": "预测期限、过渡期或股息假设无效"}

    assumptions = scenarios or (
        {"name": "bear", "probability": 0.25, "fcf_factor": 0.75,
         "cost_of_equity": 0.12, "terminal_growth": 0.02},
        {"name": "base", "probability": 0.50, "fcf_factor": 1.00,
         "cost_of_equity": 0.10, "terminal_growth": 0.025},
        {"name": "bull", "probability": 0.25, "fcf_factor": 1.20,
         "cost_of_equity": 0.09, "terminal_growth": 0.03},
    )
    scenario_rows = []
    for item in assumptions:
        probability = _finite_number(item.get("probability"))
        fcf_factor = _finite_number(item.get("fcf_factor", 1.0))
        discount_rate = _finite_number(item.get("cost_of_equity"))
        terminal_growth = _finite_number(item.get("terminal_growth"))
        if (probability is None or probability < 0 or fcf_factor is None or fcf_factor <= 0
                or discount_rate is None or terminal_growth is None
                or discount_rate <= terminal_growth or terminal_growth <= -1):
            return {"status": "not_applicable", "reason": "多阶段估值情景参数无效"}
        horizon_fcf = base_fcf * ((1 + growth) ** years) * fcf_factor
        projected_fcf = horizon_fcf
        horizon_value = 0.0
        for step in range(1, fade_years + 1):
            annual_growth = growth + (terminal_growth - growth) * step / fade_years
            projected_fcf *= (1 + annual_growth)
            horizon_value += projected_fcf / ((1 + discount_rate) ** step)
        terminal_value = projected_fcf * (1 + terminal_growth) / (discount_rate - terminal_growth)
        horizon_value += terminal_value / ((1 + discount_rate) ** fade_years)
        implied_multiple = horizon_value / horizon_fcf if horizon_fcf > 0 else None
        market_implied = implied_5y_fcf_growth_from_price(
            price, base_fcf, discount_rate, terminal_growth,
            years=years, fade_years=fade_years, fcf_factor=fcf_factor,
        )
        scenario_rows.append({
            "name": str(item.get("name", "scenario")),
            "probability": probability,
            "terminal_price": horizon_value,
            "dividends_per_share": dividends,
            "terminal_fcf_per_share": horizon_fcf,
            "exit_multiple": implied_multiple,
            "cost_of_equity": discount_rate,
            "terminal_growth": terminal_growth,
            "fcf_factor": fcf_factor,
            "fade_years": fade_years,
            "market_implied_5y_fcf_per_share_cagr": market_implied.get("implied_5y_fcf_per_share_cagr"),
            "forecast_vs_market_implied_growth_gap": (
                growth - market_implied["implied_5y_fcf_per_share_cagr"]
                if market_implied.get("status") == "ok" else None
            ),
        })

    result = risk_adjusted_annual_return(
        price, scenario_rows, years=years, downside_penalty=downside_penalty
    )
    annualized = {row["name"]: row["annualized_return"] for row in result["scenarios"]}
    result["scenarios"] = [
        {**row, "annualized_return": annualized[row["name"]]}
        for row in scenario_rows
    ]
    result.update({
        "model": "multi_stage_fcf_fade_dcf",
        "valuation_quality": "fundamental_assumption_based",
        "forecast_5y_fcf_per_share_growth": growth,
        "explicit_fade_years": fade_years,
        "terminal_value_method": "explicit_fcf_fade_then_gordon_growth",
        "market_exit_multiple_used": False,
        "reason": "先预测五年每股自由现金流，再将后续增长逐步过渡至稳定增长并折现；隐含倍数是DCF结果，不是预设退出倍数",
    })
    return result



def risk_adjusted_return_from_historical_pit_series(
    current_price: float,
    terminal_fcf_per_share: float | None,
    daily_pit_valuation: Sequence[Mapping[str, Any]],
    as_of_date: str,
    lookback_days: int = 1095,
    sample_step: int = 21,
    minimum_observations: int = 36,
    years: int = 5,
    downside_penalty: float = 0.5,
) -> dict[str, Any]:
    """Build a strictly prior, rolling and approximately monthly PIT multiple sample.

    The as-of date is exclusive. Daily marks are sampled every 21 observations
    to reduce the domination of highly autocorrelated adjacent trading days.
    """
    try:
        cutoff = date.fromisoformat(as_of_date)
    except (TypeError, ValueError):
        return {"status": "not_applicable", "reason": "估值基准日期无效"}
    if lookback_days <= 0 or sample_step <= 0 or minimum_observations < 1:
        return {"status": "not_applicable", "reason": "历史回看窗口或采样参数无效"}
    start = date.fromordinal(cutoff.toordinal() - lookback_days)
    by_date: dict[date, float] = {}
    for row in daily_pit_valuation:
        try:
            observation_date = date.fromisoformat(str(row.get("date", ""))[:10])
        except (TypeError, ValueError):
            continue
        if observation_date < start or observation_date >= cutoff:
            continue
        multiple = _finite_number(row.get("p_fcf_proxy"))
        if multiple is None or multiple <= 0:
            continue
        by_date[observation_date] = multiple
    ordered = sorted(by_date.items())
    sampled = ordered[::sample_step]
    if ordered and sampled[-1][0] != ordered[-1][0]:
        sampled.append(ordered[-1])
    values = [multiple for _, multiple in sampled]
    if len(values) < minimum_observations:
        return {
            "status": "insufficient_history",
            "reason": f"回看窗口内有效月度估值样本不足：{len(values)}，至少需要 {minimum_observations}",
            "historical_observation_count": len(values),
            "minimum_observations": minimum_observations,
            "as_of_date": cutoff.isoformat(),
            "lookback_start": start.isoformat(),
            "lookback_days": lookback_days,
            "sample_step_observations": sample_step,
        }
    result = risk_adjusted_return_from_historical_multiples(
        current_price=current_price,
        terminal_fcf_per_share=terminal_fcf_per_share,
        historical_p_fcf_multiples=values,
        years=years,
        downside_penalty=downside_penalty,
        minimum_observations=minimum_observations,
    )
    result.update({
        "model": "rolling_pit_historical_p_fcf_percentiles",
        "historical_sample_method": "approximately_monthly_from_daily_pit_series",
        "historical_sample_start": sampled[0][0].isoformat(),
        "historical_sample_end": sampled[-1][0].isoformat(),
        "as_of_date": cutoff.isoformat(),
        "lookback_days": lookback_days,
        "sample_step_observations": sample_step,
    })
    return result


def risk_adjusted_return_from_historical_multiples(
    current_price: float,
    terminal_fcf_per_share: float | None,
    historical_p_fcf_multiples: Sequence[float],
    years: int = 5,
    dividends_per_share: float = 0.0,
    downside_penalty: float = 0.5,
    minimum_observations: int = 252,
) -> dict[str, Any]:
    """Estimate scenario returns using point-in-time historical P/FCF percentiles.

    The supplied multiples must be built from point-in-time financial facts and
    split-consistent prices. P25/P50/P75 define bear/base/bull exit multiples.
    This is a historical-regime calibration, not a guarantee that the future
    valuation regime will match the past.
    """
    price = _finite_number(current_price)
    terminal_fcf = _finite_number(terminal_fcf_per_share)
    dividends = _finite_number(dividends_per_share)
    if price is None or price <= 0 or terminal_fcf is None or terminal_fcf <= 0:
        return {"status": "not_applicable", "reason": "当前价格或预测期末每股 FCF 无效"}
    if dividends is None or dividends < 0 or years <= 0:
        return {"status": "not_applicable", "reason": "股息或预测期限假设无效"}
    if minimum_observations < 1:
        raise ValueError("minimum_observations must be positive")

    values = [
        number for raw in historical_p_fcf_multiples
        if (number := _finite_number(raw)) is not None and number > 0
    ]
    if len(values) < minimum_observations:
        return {
            "status": "insufficient_history",
            "reason": f"有效历史 P/FCF 样本不足：{len(values)}，至少需要 {minimum_observations}",
            "historical_observation_count": len(values),
            "minimum_observations": minimum_observations,
        }

    bear_multiple = _linear_percentile(values, 0.25)
    base_multiple = _linear_percentile(values, 0.50)
    bull_multiple = _linear_percentile(values, 0.75)
    assumptions = (
        {"name": "bear", "probability": 0.25, "fcf_factor": 0.75,
         "exit_multiple": bear_multiple},
        {"name": "base", "probability": 0.50, "fcf_factor": 1.00,
         "exit_multiple": base_multiple},
        {"name": "bull", "probability": 0.25, "fcf_factor": 1.20,
         "exit_multiple": bull_multiple},
    )
    scenarios = []
    for item in assumptions:
        terminal_value = terminal_fcf * item["fcf_factor"] * item["exit_multiple"]
        scenarios.append({
            "name": item["name"],
            "probability": item["probability"],
            "terminal_price": terminal_value,
            "dividends_per_share": dividends * years,
            "terminal_fcf_per_share": terminal_fcf * item["fcf_factor"],
            "exit_multiple": item["exit_multiple"],
        })
    result = risk_adjusted_annual_return(
        price, scenarios, years=years, downside_penalty=downside_penalty
    )
    annualized_by_name = {
        item["name"]: item["annualized_return"] for item in result["scenarios"]
    }
    result["scenarios"] = [
        {**item, "annualized_return": annualized_by_name[item["name"]]}
        for item in scenarios
    ]
    result.update({
        "model": "pit_historical_p_fcf_percentiles",
        "valuation_quality": "historical_pit_calibrated",
        "model_role": "cross_check_only",
        "recommended_for_primary_forecast": False,
        "historical_observation_count": len(values),
        "historical_multiple_percentiles": {
            "p25": bear_multiple, "p50": base_multiple, "p75": bull_multiple,
        },
        "assumptions": {
            "scenario_multiple_source": "point_in_time_historical_p_fcf_distribution",
            "bear_percentile": 0.25, "base_percentile": 0.50,
            "bull_percentile": 0.75,
            "bear_fcf_factor": 0.75, "base_fcf_factor": 1.0,
            "bull_fcf_factor": 1.2,
            "historical_regime_repeats": False,
        },
        "reason": "退出倍数取自点时历史 P/FCF 分位数；历史估值制度不保证未来重复，需结合基本面变化判断",
    })
    return result

def risk_adjusted_annual_return(current_price: float, scenarios: Sequence[Mapping[str, Any]],
                                years: int = 5, downside_penalty: float = 0.5) -> dict[str, Any]:
    """Probability-weighted annualized scenario return minus downside-deviation penalty.

    Each scenario: {name, probability, terminal_price, dividends_per_share}.
    The penalty is an explicit heuristic, not a regulatory or academic risk metric.
    """
    price = _finite_number(current_price)
    if price is None or price <= 0:
        raise ValueError("current_price must be positive")
    penalty = _finite_number(downside_penalty)
    if years <= 0 or penalty is None or penalty < 0:
        raise ValueError("years must be positive and downside_penalty finite and non-negative")
    if not scenarios:
        raise ValueError("at least one scenario is required")

    parsed: list[tuple[str, float, float]] = []
    for scenario in scenarios:
        probability = _finite_number(scenario.get("probability"))
        terminal = _finite_number(scenario.get("terminal_price"))
        dividends = _finite_number(scenario.get("dividends_per_share", 0.0))
        if probability is None or probability < 0 or terminal is None or terminal < 0 or dividends is None:
            raise ValueError("scenario probabilities, terminal prices and dividends must be valid")
        if dividends < 0:
            raise ValueError("dividends_per_share cannot be negative")
        annualized = ((terminal + dividends) / price) ** (1 / years) - 1 if terminal + dividends > 0 else -1.0
        parsed.append((str(scenario.get("name", "scenario")), probability, annualized))

    probability_sum = sum(item[1] for item in parsed)
    if abs(probability_sum - 1.0) > 1e-6:
        raise ValueError("scenario probabilities must sum to 1")
    expected = sum(prob * annualized for _, prob, annualized in parsed)
    downside_variance = sum(prob * min(annualized - expected, 0.0) ** 2
                            for _, prob, annualized in parsed)
    downside_deviation = downside_variance ** 0.5
    adjusted = expected - penalty * downside_deviation
    return {
        "expected_annual_return": expected,
        "downside_deviation": downside_deviation,
        "risk_adjusted_annual_return": adjusted,
        "status": "scenario_based",
        "downside_penalty": penalty,
        "scenarios": [{"name": name, "probability": probability,
                       "annualized_return": annualized}
                      for name, probability, annualized in parsed],
        "reason": "概率加权情景年化回报减去显式下行波动惩罚；属于启发式指标",
    }


def validate_forecast_quality(records: Sequence[AnnualFinancial],
                               forecast: Mapping[str, Any]) -> dict[str, Any]:
    """Add conservative, explainable checks around the five-year FCF/share estimate."""
    ordered = sorted(records, key=lambda row: row.fiscal_year)
    value = _finite_number(forecast.get("value"))
    if value is None:
        reason = forecast.get("reason") or "预测数据不足，暂不作增长判断"
        blocked = forecast.get("status") == "caution"
        checks = [reason] if blocked else []
        discontinuities = forecast.get("share_count_discontinuities") or []
        if discontinuities:
            checks.append("股数跳变：" + "；".join(
                f"{item['from_year']}-{item['to_year']} 年 {item['change']:+.1%}"
                for item in discontinuities
            ))
        return {"status": "caution" if blocked else "unavailable",
                "label": "需核实数据口径" if blocked else "暂不可解读",
                "interpretation": reason,
                "checks": checks}

    latest_year = ordered[-1].fiscal_year if ordered else None
    by_year = {row.fiscal_year: row for row in ordered}
    required_years = list(range(latest_year - 5, latest_year + 1)) if latest_year else []
    missing_years = [year for year in required_years if year not in by_year]
    proxy_years = [row.fiscal_year for row in ordered
                   if row.share_count_basis == "diluted_eps_derived_proxy"]
    incomplete_years = [row.fiscal_year for row in ordered
                        if row.fiscal_year in required_years and
                        any(getattr(row, field) is None
                            for field in ("cfo", "capex", "diluted_shares", "revenue"))]

    checks: list[str] = []
    cautions: list[str] = []
    if missing_years:
        cautions.append("五年预测窗口存在缺失财年")
        checks.append("缺失财年：" + ", ".join(map(str, missing_years)))
    if incomplete_years:
        cautions.append("部分年度财务字段不完整")
        checks.append("字段不完整：" + ", ".join(map(str, incomplete_years)))
    if proxy_years:
        relevant_proxy = [year for year in proxy_years if year in required_years]
        if relevant_proxy:
            cautions.append("每股数据使用估算股数，结果可能偏差")
            checks.append("估算股数年份：" + ", ".join(map(str, relevant_proxy)))

    # A change in share-count methodology is a comparability break even when
    # the numerical share count happens to move by less than the jump threshold.
    comparable_rows = [by_year[year] for year in required_years if year in by_year]
    basis_changes = [
        (previous.fiscal_year, current.fiscal_year,
         previous.share_count_basis, current.share_count_basis)
        for previous, current in zip(comparable_rows, comparable_rows[1:])
        if current.fiscal_year == previous.fiscal_year + 1
        and previous.share_count_basis != current.share_count_basis
    ]
    if basis_changes:
        cautions.append("稀释股数来源发生变化，年度每股数据可能不可直接比较")
        checks.append("股数来源变化：" + "；".join(
            f"{first}-{second} 年 {old} → {new}"
            for first, second, old, new in basis_changes
        ))

    # Inspect cash-conversion stability without changing the forecast formula.
    margin_rows = [
        by_year[year] for year in required_years
        if year in by_year and by_year[year].fcf is not None
        and by_year[year].revenue is not None and by_year[year].revenue > 0
    ]
    if len(margin_rows) >= 3:
        margins = [row.fcf / row.revenue for row in margin_rows]
        margin_min, margin_max = min(margins), max(margins)
        margin_median = median(margins)
        recent_median = median(margins[-3:])
        if margin_min <= 0:
            cautions.append("历史窗口存在非正 FCF 利润率，现金流表现有波动")
            checks.append(f"FCF/收入范围：{margin_min:.1%} 至 {margin_max:.1%}")
        if margin_max - margin_min >= 0.20:
            cautions.append("FCF 利润率波动较大，历史中位数未必代表可持续水平")
            checks.append(f"FCF/收入区间：{margin_min:.1%} 至 {margin_max:.1%}")
        if abs(recent_median - margin_median) >= 0.10:
            cautions.append("最近三年 FCF 利润率与五年中位数差异较大")
            checks.append(
                f"FCF/收入中位数：五年 {margin_median:.1%}；最近三年 {recent_median:.1%}"
            )

    # A large gap between the five-year and recent three-year revenue trends
    # signals that the long window may be dominated by an earlier growth phase.
    if latest_year is not None:
        five_start = by_year.get(latest_year - 5)
        three_start = by_year.get(latest_year - 3)
        latest_record = by_year.get(latest_year)
        if (five_start and three_start and latest_record
                and five_start.revenue and three_start.revenue and latest_record.revenue
                and five_start.revenue > 0 and three_start.revenue > 0
                and latest_record.revenue > 0):
            five_year_growth = (latest_record.revenue / five_start.revenue) ** (1 / 5) - 1
            recent_three_growth = (latest_record.revenue / three_start.revenue) ** (1 / 3) - 1
            gap = five_year_growth - recent_three_growth
            if abs(gap) >= 0.10:
                direction = "放缓" if gap > 0 else "加速"
                cautions.append(f"收入增长窗口差异较大，近三年较五年趋势{direction}")
                checks.append(
                    f"收入增速窗口对比：过去五年 {five_year_growth:+.1%}；"
                    f"最近三年 {recent_three_growth:+.1%}"
                )

    # EPS-derived share counts can jump when historical EPS is not restated
    # consistently after bonus issues, capital-reserve conversions or placements.
    # Do not treat such a discontinuity as a sustainable dilution/growth rate.
    proxy_rows = [row for row in ordered
                  if row.share_count_basis == "diluted_eps_derived_proxy"
                  and row.diluted_shares is not None and row.diluted_shares > 0]
    proxy_rows.sort(key=lambda row: row.fiscal_year)
    share_jumps = [
        (previous.fiscal_year, current.fiscal_year,
         current.diluted_shares / previous.diluted_shares - 1)
        for previous, current in zip(proxy_rows, proxy_rows[1:])
        if current.fiscal_year == previous.fiscal_year + 1
        and abs(current.diluted_shares / previous.diluted_shares - 1) >= 0.20
    ]
    if share_jumps:
        cautions.append("估算股数存在年度大幅跳变，可能受送转股、增发或数据口径变化影响")
        checks.append("股数跳变：" + "；".join(
            f"{start}-{end} 年 {change:+.1%}" for start, end, change in share_jumps
        ))

    trend = classify_fcf_trend(ordered)
    if value > 0.15:
        cautions.append("增长预测较高，需要确认收入增长和现金流利润率能否持续")
    elif value < 0:
        cautions.append("预测每股自由现金流收缩，不代表股价必然下跌")
        if trend.get("status") == "positive_improving":
            cautions.append("预测与最近两年现金流改善方向不同，建议复核长期假设")
    if not cautions:
        return {"status": "passed", "label": "基础校验通过",
                "interpretation": ("模型按历史收入增长、自由现金流利润率和股数变化推算；"
                                   "表示现金流增长情景，不是股票收益率或公司承诺。"),
                "checks": ["预测窗口与关键财务字段完整", "未发现估算股数"]}
    return {"status": "caution", "label": "需结合数据谨慎解读",
            "interpretation": "；".join(dict.fromkeys(cautions)) +
                "。该数值是基于历史数据的情景推算，不是公司指引，也不代表股价回报。",
            "checks": checks}


def build_long_term_metrics(records: Sequence[AnnualFinancial], *,
                            annual_fcf_growth: float | None = None,
                            annual_share_dilution: float = 0.0,
                            current_price: float | None = None,
                            scenarios: Sequence[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    ordered = sorted(records, key=lambda row: row.fiscal_year)
    latest = ordered[-1] if ordered else None
    historical = historical_fcf_per_share_cagr(ordered, years=5)
    forecast: dict[str, Any] = {
        "value": None, "terminal_fcf_per_share": None,
        "status": "missing_data", "reason": "缺少足够历史收入、FCF 或股数数据",
    }
    if latest and annual_fcf_growth is not None:
        forecast = forecast_fcf_per_share_cagr(
            latest.fcf_per_share, annual_fcf_growth, annual_share_dilution, 5
        )
    elif ordered:
        forecast = forecast_fcf_per_share_from_history(ordered, years=5)
    risk: dict[str, Any] = {"status": "not_configured", "reason": "未提供当前股价"}
    if current_price is not None and scenarios is not None:
        risk = risk_adjusted_annual_return(current_price, scenarios, years=5)
    elif current_price is not None and latest is not None:
        risk = risk_adjusted_return_from_fcf(
            current_price, latest.fcf_per_share,
            forecast.get("terminal_fcf_per_share"), years=5,
        )
        if risk.get("status") == "scenario_based":
            if any(row.share_count_basis == "diluted_eps_derived_proxy" for row in ordered):
                risk["valuation_quality"] = "caution_proxy_shares"
                risk["reason"] += "；历史股数含估算值，结果需谨慎解读"
            elif forecast.get("status") == "caution":
                risk["valuation_quality"] = "caution_forecast"
                risk["reason"] += "；FCF预测存在质量警示，结果需谨慎解读"
    required_fields = ("cfo", "capex", "diluted_shares", "revenue")
    has_incomplete_history = any(
        any(getattr(row, field) is None for field in required_fields)
        for row in ordered
    )
    has_proxy_shares = any(
        row.share_count_basis == "diluted_eps_derived_proxy" for row in ordered
    )
    if not ordered:
        data_quality = "no_data"
    elif has_incomplete_history and has_proxy_shares:
        data_quality = "partial_history_proxy_share_count"
    elif has_incomplete_history:
        data_quality = "partial_history"
    elif has_proxy_shares:
        data_quality = "proxy_share_count"
    else:
        data_quality = "verified_fields"
    return {
        "ticker": latest.ticker if latest else None,
        "latest_fiscal_year": latest.fiscal_year if latest else None,
        "latest_fcf_per_share": latest.fcf_per_share if latest else None,
        "fcf_trend": classify_fcf_trend(ordered),
        "historical_5y_fcf_per_share_cagr": historical,
        "forecast_5y_fcf_per_share_cagr": forecast,
        "forecast_validation": validate_forecast_quality(ordered, forecast),
        "risk_adjusted_5y_annual_return": risk,
        "history_years_available": len(ordered),
        "data_quality": data_quality,
    }


def _annual_sec_fact_observations(facts: Mapping[str, Any], tags: Iterable[str],
                                 start_year: int, end_year: int) -> dict[int, list[dict[str, Any]]]:
    """Return every eligible annual observation with its original filing provenance."""
    namespaces = facts.get("facts", {})
    merged: dict[int, list[dict[str, Any]]] = {}
    for taxonomy in ("us-gaap", "ifrs-full"):
        taxonomy_facts = namespaces.get(taxonomy, {})
        for tag in tags:
            item = taxonomy_facts.get(tag)
            if not item:
                continue
            found: dict[int, list[dict[str, Any]]] = {}
            for unit, observations in item.get("units", {}).items():
                for observation in observations:
                    end = observation.get("end")
                    start = observation.get("start")
                    if not end or not start:
                        continue
                    if observation.get("form") not in {"10-K", "20-F", "40-F"}:
                        continue
                    try:
                        duration = (date.fromisoformat(end) - date.fromisoformat(start)).days
                        year = int(end[:4])
                    except (TypeError, ValueError):
                        continue
                    if not 330 <= duration <= 400 or not start_year <= year <= end_year:
                        continue
                    row = {**observation, "unit": unit, "tag": tag}
                    found.setdefault(year, []).append(row)
            # Keep the preferred tag where present, but backfill years from alternate tags.
            for year, observations in found.items():
                if year in merged:
                    continue
                unique: dict[tuple[str, str, str, str], dict[str, Any]] = {}
                for row in observations:
                    key = (str(row.get("filed") or ""), str(row.get("accn") or ""),
                           str(row.get("unit") or ""), str(row.get("val") or ""))
                    unique[key] = row
                merged[year] = sorted(
                    unique.values(),
                    key=lambda row: (str(row.get("filed") or "9999-99-99"),
                                     str(row.get("accn") or ""),
                                     str(row.get("unit") or "")),
                )
    return merged


def _annual_sec_fact(facts: Mapping[str, Any], tags: Iterable[str],
                     start_year: int, end_year: int) -> dict[int, dict[str, Any]]:
    """Select the first public annual observation, not a later comparative restatement."""
    histories = _annual_sec_fact_observations(facts, tags, start_year, end_year)
    return {year: observations[0] for year, observations in histories.items() if observations}


def parse_sec_companyfacts(ticker: str, payload: Mapping[str, Any],
                           start_year: int, end_year: int) -> list[AnnualFinancial]:
    cfo_history = _annual_sec_fact_observations(payload, CFO_TAGS, start_year, end_year)
    capex_history = _annual_sec_fact_observations(payload, CAPEX_TAGS, start_year, end_year)
    shares_history = _annual_sec_fact_observations(payload, DILUTED_SHARES_TAGS, start_year, end_year)
    revenue_history = _annual_sec_fact_observations(payload, REVENUE_TAGS, start_year, end_year)
    cfo = {year: rows[0] for year, rows in cfo_history.items() if rows}
    capex = {year: rows[0] for year, rows in capex_history.items() if rows}
    # For the current cold archive, use the latest SEC comparative observation
    # for each fiscal year. Later 10-Ks may retrospectively restate weighted
    # average shares after a stock split (e.g. ISRG 3-for-1 in 2021). Keep the
    # full ordered history unchanged: point-in-time reconstruction below still
    # selects only observations filed by its historical cutoff.
    shares = {year: rows[-1] for year, rows in shares_history.items() if rows}
    revenue = {year: rows[0] for year, rows in revenue_history.items() if rows}
    rows = []
    for year in range(start_year, end_year + 1):
        a, b, c, d = cfo.get(year), capex.get(year), shares.get(year), revenue.get(year)
        selected = [x for x in (a, b, c, d) if x]
        rows.append(AnnualFinancial(
            ticker=ticker, fiscal_year=year,
            cfo=_finite_number(a.get("val")) if a else None,
            capex=_finite_number(b.get("val")) if b else None,
            diluted_shares=_finite_number(c.get("val")) if c else None,
            currency=(a or {}).get("unit", "unknown"),
            amount_unit=(a or {}).get("unit", "unknown"),
            share_count_basis="reported_diluted_weighted_average",
            source="SEC EDGAR companyfacts",
            announcement_date=normalize_announcement_date(
                max([x.get("filed", "") for x in selected] or [""])
            ),
            cfo_tag=(a or {}).get("tag"), capex_tag=(b or {}).get("tag"),
            shares_tag=(c or {}).get("tag"),
            revenue=_finite_number(d.get("val")) if d else None,
            revenue_tag=(d or {}).get("tag"),
            sec_fact_history={
                "cfo": cfo_history.get(year, []),
                "capex": capex_history.get(year, []),
                "diluted_shares": shares_history.get(year, []),
                "revenue": revenue_history.get(year, []),
            },
        ))
    return rows


def select_sec_financial_records_as_of(
    records: Sequence[AnnualFinancial], as_of: date
) -> list[AnnualFinancial]:
    """Rebuild annual financial rows using only SEC facts filed on/before a cutoff date.

    Rows without SEC fact-level provenance are omitted rather than silently using
    today's restated values in a historical point-in-time analysis.
    """
    result: list[AnnualFinancial] = []
    fields = {
        "cfo": ("cfo", "cfo_tag"),
        "capex": ("capex", "capex_tag"),
        "diluted_shares": ("diluted_shares", "shares_tag"),
        "revenue": ("revenue", "revenue_tag"),
    }
    cutoff = as_of.isoformat()
    for record in records:
        history = record.sec_fact_history or {}
        values: dict[str, Any] = {}
        selected_facts: list[dict[str, Any]] = []
        for field, (value_key, tag_key) in fields.items():
            candidates = [
                item for item in history.get(field, [])
                if item.get("filed") and str(item["filed"])[:10] <= cutoff
            ]
            if not candidates:
                values[value_key] = None
                values[tag_key] = None
                continue
            chosen = max(
                candidates,
                key=lambda item: (str(item.get("filed") or ""),
                                  str(item.get("accn") or "")),
            )
            values[value_key] = _finite_number(chosen.get("val"))
            values[tag_key] = chosen.get("tag")
            selected_facts.append(chosen)
        if not selected_facts:
            continue
        latest_filed = max(str(item.get("filed") or "") for item in selected_facts)
        result.append(AnnualFinancial(
            ticker=record.ticker,
            fiscal_year=record.fiscal_year,
            cfo=values["cfo"],
            capex=values["capex"],
            diluted_shares=values["diluted_shares"],
            currency=next((item.get("unit") for item in selected_facts
                           if item.get("tag") == values["cfo_tag"]), record.currency),
            amount_unit=next((item.get("unit") for item in selected_facts
                              if item.get("tag") == values["cfo_tag"]), record.amount_unit),
            share_count_basis=record.share_count_basis,
            source=record.source,
            announcement_date=normalize_announcement_date(latest_filed),
            cfo_tag=values["cfo_tag"],
            capex_tag=values["capex_tag"],
            shares_tag=values["shares_tag"],
            revenue=values["revenue"],
            revenue_tag=values["revenue_tag"],
            sec_fact_history=history,
        ))
    return result

class SECProvider:
    """SEC client with conservative pacing and bounded retry/backoff."""

    def __init__(self, user_agent: str, timeout: float = 20.0,
                 session: requests.Session | None = None,
                 min_interval: float = 1.1, max_retries: int = 4):
        if not user_agent or "@" not in user_agent:
            raise ValueError("SEC_USER_AGENT must include an identifiable app and contact email")
        if min_interval < 0 or max_retries < 0:
            raise ValueError("min_interval and max_retries must be non-negative")
        self.user_agent = user_agent
        self.timeout = timeout
        self.session = session or requests.Session()
        self.min_interval = min_interval
        self.max_retries = max_retries
        self._last_request_at: float | None = None

    def _get_companyfacts(self, cik: str) -> Mapping[str, Any]:
        url = SEC_COMPANYFACTS_URL.format(cik=cik.zfill(10))
        headers = {"User-Agent": self.user_agent, "Accept-Encoding": "gzip, deflate"}
        for attempt in range(self.max_retries + 1):
            if self._last_request_at is not None:
                wait = self.min_interval - (time.monotonic() - self._last_request_at)
                if wait > 0:
                    time.sleep(wait)
            self._last_request_at = time.monotonic()
            try:
                response = self.session.get(url, headers=headers, timeout=self.timeout)
                status = getattr(response, "status_code", 200)
                if status == 429 or status in {500, 502, 503, 504}:
                    if attempt >= self.max_retries:
                        response.raise_for_status()
                    retry_after = getattr(response, "headers", {}).get("Retry-After")
                    try:
                        delay = max(0.0, float(retry_after)) if retry_after else 2 ** attempt
                    except (TypeError, ValueError):
                        delay = 2 ** attempt
                    time.sleep(min(delay, 60.0))
                    continue
                response.raise_for_status()
                return response.json()
            except (requests.Timeout, requests.ConnectionError):
                if attempt >= self.max_retries:
                    raise
                time.sleep(min(2 ** attempt, 60.0))
        raise FinancialDataError("SEC request exhausted retries")

    def fetch_annual_financials(self, ticker: str, years: int = 10,
                                as_of: date | None = None) -> list[AnnualFinancial]:
        if ticker not in SEC_COMPANIES:
            raise ValueError(f"Unsupported SEC sample ticker: {ticker}")
        if years <= 0:
            raise ValueError("years must be positive")
        end_year = (as_of or date.today()).year - 1
        start_year = end_year - years + 1
        _, cik = SEC_COMPANIES[ticker]
        payload = self._get_companyfacts(cik)
        return parse_sec_companyfacts(ticker, payload, start_year, end_year)


def _latest_tushare_annual(rows: Sequence[Mapping[str, Any]],
                           start_year: int, end_year: int) -> dict[int, dict[str, Any]]:
    latest: dict[int, dict[str, Any]] = {}
    for raw in rows:
        row = dict(raw)
        end_date = str(row.get("end_date") or "")
        if not end_date.endswith("1231"):
            continue
        try:
            year = int(end_date[:4])
        except ValueError:
            continue
        if not start_year <= year <= end_year:
            continue
        previous = latest.get(year)
        is_latest = str(row.get("update_flag") or "") == "1"
        previous_is_latest = str((previous or {}).get("update_flag") or "") == "1"
        if (previous is None or (is_latest and not previous_is_latest)
                or (is_latest == previous_is_latest
                    and str(row.get("ann_date") or "") > str(previous.get("ann_date") or ""))):
            latest[year] = row
    return latest


def parse_tushare_annual_financials(ticker: str, cashflow_rows: Sequence[Mapping[str, Any]],
                                    income_rows: Sequence[Mapping[str, Any]],
                                    start_year: int, end_year: int) -> list[AnnualFinancial]:
    if ticker not in CN_COMPANIES:
        raise ValueError(f"Unsupported A-share sample ticker: {ticker}")
    cashflows = _latest_tushare_annual(cashflow_rows, start_year, end_year)
    incomes = _latest_tushare_annual(income_rows, start_year, end_year)
    result = []
    for year in range(start_year, end_year + 1):
        cf, inc = cashflows.get(year), incomes.get(year)
        # TuShare monetary statement fields are CNY 10k; normalize all amounts to CNY.
        amount_scale = 10_000.0
        cfo_raw = _finite_number((cf or {}).get("n_cashflow_act"))
        capex_raw = _finite_number((cf or {}).get("c_pay_acq_const_fiolta"))
        net_income_raw = _finite_number((inc or {}).get("n_income_attr_p"))
        revenue_raw = _finite_number((inc or {}).get("total_revenue"))
        diluted_eps = _finite_number((inc or {}).get("diluted_eps"))
        cfo = cfo_raw * amount_scale if cfo_raw is not None else None
        capex = capex_raw * amount_scale if capex_raw is not None else None
        net_income = net_income_raw * amount_scale if net_income_raw is not None else None
        revenue = revenue_raw * amount_scale if revenue_raw is not None else None
        # EPS is CNY/share, so the normalized net income produces actual shares.
        # This remains a proxy, never a reported weighted-average share count.
        proxy_shares = net_income / diluted_eps if (
            net_income is not None and diluted_eps is not None and diluted_eps > 0
        ) else None
        result.append(AnnualFinancial(
            ticker=ticker, fiscal_year=year, cfo=cfo, capex=capex,
            diluted_shares=proxy_shares, currency="CNY",
            amount_unit="CNY",
            share_count_basis="diluted_eps_derived_proxy" if proxy_shares else "unavailable",
            source="TuShare Pro", announcement_date=normalize_announcement_date((cf or {}).get("ann_date")),
            cfo_tag="n_cashflow_act", capex_tag="c_pay_acq_const_fiolta",
            shares_tag="n_income_attr_p / diluted_eps (proxy)" if proxy_shares else None,
            revenue=revenue, revenue_tag="total_revenue",
        ))
    return result


class TuShareProvider:
    def __init__(self, token: str, timeout: float = 25.0,
                 session: requests.Session | None = None):
        if not token:
            raise ValueError("TUSHARE_TOKEN is required")
        self.token = token
        self.timeout = timeout
        self.session = session or requests.Session()

    def _call(self, api_name: str, params: Mapping[str, Any], fields: str) -> list[dict[str, Any]]:
        response = self.session.post(TUSHARE_URL, json={
            "api_name": api_name, "token": self.token,
            "params": dict(params), "fields": fields,
        }, timeout=self.timeout)
        response.raise_for_status()
        body = response.json()
        if body.get("code") != 0:
            raise FinancialDataError(f"TuShare {api_name}: {body.get('msg', 'unknown error')}")
        data = body.get("data") or {}
        return [dict(zip(data.get("fields", []), row)) for row in data.get("items", [])]

    def fetch_annual_financials(self, ticker: str, years: int = 10,
                                as_of: date | None = None) -> list[AnnualFinancial]:
        if ticker not in CN_COMPANIES:
            raise ValueError(f"Unsupported A-share sample ticker: {ticker}")
        if years <= 0:
            raise ValueError("years must be positive")
        end_year = (as_of or date.today()).year - 1
        start_year = end_year - years + 1
        params = {
            "ts_code": ticker, "start_date": f"{start_year}0101",
            "end_date": (as_of or date.today()).strftime("%Y%m%d"),
            "report_type": "1", "comp_type": "1",
        }
        cashflow_fields = "ts_code,ann_date,end_date,report_type,comp_type,n_cashflow_act,c_pay_acq_const_fiolta,update_flag"
        income_fields = "ts_code,ann_date,end_date,report_type,comp_type,total_revenue,n_income_attr_p,diluted_eps,update_flag"
        cashflows = self._call("cashflow", params, cashflow_fields)
        incomes = self._call("income", params, income_fields)
        return parse_tushare_annual_financials(ticker, cashflows, incomes, start_year, end_year)
