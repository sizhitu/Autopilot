#!/usr/bin/env python3
"""Build a strict point-in-time historical P/FCF reference series for SEC issuers.

For each fiscal year, use the first date on which CFO, capex and diluted shares
were all publicly filed. Enter the valuation only at the next trading session's
close. Yahoo's split-adjusted historical close is converted back to the share
unit in effect on that date using disclosed split events. This is a valuation
history diagnostic, not a forward-return backtest or a total-return series.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from datetime import date, datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any

import requests

from trading_tool.long_term_value import (
    AnnualFinancial,
    select_sec_financial_records_as_of,
)

YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; AutopilotFinancialPIT/1.0)"}
REQUIRED_FACTS = ("cfo", "capex", "diluted_shares")


def load_records(path: Path) -> list[AnnualFinancial]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    records = []
    for raw in payload.get("records", []):
        fields = AnnualFinancial.__dataclass_fields__
        records.append(AnnualFinancial(**{k: raw[k] for k in fields if k in raw}))
    return sorted(records, key=lambda row: row.fiscal_year)


def first_fully_disclosed_record(record: AnnualFinancial) -> tuple[date, AnnualFinancial, dict[str, str]] | None:
    """Return the earliest cutoff when all FCF/share inputs were public."""
    history = record.sec_fact_history or {}
    dates = sorted({
        str(item.get("filed"))[:10]
        for field in REQUIRED_FACTS
        for item in history.get(field, [])
        if item.get("filed") and len(str(item.get("filed"))) >= 10
    })
    for raw_cutoff in dates:
        cutoff = date.fromisoformat(raw_cutoff)
        selected = select_sec_financial_records_as_of([record], cutoff)
        if not selected:
            continue
        row = selected[0]
        if any(getattr(row, field) is None for field in REQUIRED_FACTS):
            continue
        if row.fcf is None or row.diluted_shares is None or row.diluted_shares <= 0:
            continue
        selected_filed = {}
        for field in REQUIRED_FACTS:
            candidates = [
                item for item in history.get(field, [])
                if item.get("filed") and str(item["filed"])[:10] <= raw_cutoff
            ]
            chosen = max(candidates, key=lambda item: (str(item.get("filed") or ""),
                                                       str(item.get("accn") or "")))
            selected_filed[field] = str(chosen["filed"])[:10]
        return cutoff, row, selected_filed
    return None


def restore_split_adjusted_close(close: float, bar_timestamp: int, splits: list[dict[str, Any]]) -> tuple[float, float]:
    factor = math.prod(float(item['ratio']) for item in splits if int(item['timestamp']) > int(bar_timestamp))
    return float(close) * factor, factor


def fetch_yahoo_daily(symbol: str, session: requests.Session | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch max daily history and split events; return split-restored as-traded closes."""
    client = session or requests.Session()
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            response = client.get(
                YAHOO_URL.format(symbol),
                params={"range": "10y", "interval": "1d", "events": "splits"},
                headers=HEADERS,
                timeout=30,
            )
            if response.status_code == 429:
                raise RuntimeError("Yahoo rate limited request (HTTP 429)")
            response.raise_for_status()
            chart = response.json().get("chart") or {}
            if chart.get("error"):
                raise RuntimeError(f"Yahoo chart error: {chart['error']}")
            results = chart.get("result") or []
            if not results:
                raise RuntimeError("Yahoo returned no chart result")
            data = results[0]
            quote = (data.get("indicators", {}).get("quote") or [{}])[0]
            timestamps = data.get("timestamp") or []
            closes = quote.get("close") or []
            adjclose_rows = (data.get("indicators", {}).get("adjclose") or [{}])[0]
            adjusted_closes = adjclose_rows.get("adjclose") or []
            if len(adjusted_closes) != len(timestamps):
                raise RuntimeError("Yahoo adjusted-close series is missing or misaligned; total-return backtest refused")
            splits = []
            for stamp, event in (data.get("events", {}).get("splits") or {}).items():
                numerator = float(event.get("numerator") or 0)
                denominator = float(event.get("denominator") or 0)
                if numerator > 0 and denominator > 0:
                    splits.append({
                        "timestamp": int(stamp),
                        "date": datetime.fromtimestamp(int(stamp), timezone.utc).date().isoformat(),
                        "ratio": numerator / denominator,
                    })
            splits.sort(key=lambda item: item["timestamp"])
            rows = []
            for stamp, close, adjusted_close in zip(timestamps, closes, adjusted_closes):
                if (close is None or adjusted_close is None
                        or not math.isfinite(float(close)) or float(close) <= 0
                        or not math.isfinite(float(adjusted_close)) or float(adjusted_close) <= 0):
                    continue
                # Yahoo daily bars are timestamped at UTC session boundaries.
                # Converting midnight UTC to New York shifts valid bars to the prior day.
                session_date = datetime.fromtimestamp(int(stamp), timezone.utc).date()
                # Yahoo's historical close is split-adjusted. Restore the price
                # unit that actually traded on this date for pairing with shares
                # reported on the same historical share basis.
                close_as_traded, factor = restore_split_adjusted_close(float(close), int(stamp), splits)
                rows.append({
                    "date": session_date.isoformat(),
                    "close_split_adjusted": float(close),
                    "adjusted_close_total_return": float(adjusted_close),
                    "split_restore_factor": factor,
                    "close_as_traded_estimate": close_as_traded,
                })
            rows.sort(key=lambda item: item["date"])
            if len(rows) < 1500:
                raise RuntimeError(
                    f"Yahoo returned only {len(rows)} daily rows for a 10-year request; "
                    "refusing to treat sparse data as daily history"
                )
            return rows, splits
        except Exception as exc:
            last_error = exc
            if attempt < 3:
                time.sleep(2 ** attempt)
    raise RuntimeError(f"{symbol}: {last_error}")


def next_session_close(price_rows: list[dict[str, Any]], cutoff: date,
                       max_calendar_gap: int = 4) -> dict[str, Any] | None:
    for row in price_rows:
        session_date = date.fromisoformat(row["date"])
        if session_date <= cutoff:
            continue
        if session_date.weekday() >= 5:
            continue
        if (session_date - cutoff).days > max_calendar_gap:
            return None
        return row
    return None


def _percentile(values: list[float], probability: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * probability
    lower = int(math.floor(position))
    upper = int(math.ceil(position))
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1 - weight) + ordered[upper] * weight


def build_daily_pit_valuation_series(
    records: list[AnnualFinancial],
    price_rows: list[dict[str, Any]],
    splits: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Mark daily prices against the latest fully public annual FCF/share.

    SEC facts are selected only through the calendar day before each price
    session. Share counts are rolled forward through splits after the filing
    date so the share unit matches the as-traded close on each session.
    """
    series = []
    for price in price_rows:
        price_date = date.fromisoformat(price["date"])
        cutoff = date.fromordinal(price_date.toordinal() - 1)
        candidates = []
        for record in records:
            selected = select_sec_financial_records_as_of([record], cutoff)
            if not selected:
                continue
            row = selected[0]
            if any(getattr(row, field) is None for field in REQUIRED_FACTS):
                continue
            if row.fcf is None or row.diluted_shares is None or row.diluted_shares <= 0:
                continue
            candidates.append((row, record))
        if not candidates:
            continue
        # Keep the SEC provenance attached to the exact fiscal-year row selected.
        row, selected_record = max(candidates, key=lambda item: item[0].fiscal_year)
        if row.fcf <= 0:
            continue
        # The share count must be rolled forward from its own filing date.
        # CFO/CapEx may have been filed later; using the latest date across all
        # facts would miss splits between the share filing and the final fact.
        share_history = (selected_record.sec_fact_history or {}).get("diluted_shares", [])
        eligible_share_facts = [
            item for item in share_history
            if item.get("filed") and str(item["filed"])[:10] <= cutoff.isoformat()
        ]
        if not eligible_share_facts:
            continue
        share_fact = max(
            eligible_share_facts,
            key=lambda item: (str(item.get("filed") or ""),
                              str(item.get("accn") or "")),
        )
        shares_filed_date = date.fromisoformat(str(share_fact["filed"])[:10])
        split_factor = math.prod(
            float(event["ratio"])
            for event in splits
            if shares_filed_date < date.fromisoformat(event["date"]) <= price_date
        )
        shares_at_session = row.diluted_shares * split_factor
        fcf_per_share = row.fcf / shares_at_session
        close = float(price["close_as_traded_estimate"])
        if fcf_per_share <= 0 or close <= 0:
            continue
        series.append({
            "date": price["date"],
            "latest_public_fiscal_year": row.fiscal_year,
            "financial_filed_through": row.announcement_date,
            "price_close_as_traded_estimate": close,
            "fcf": row.fcf,
            "diluted_shares_at_filing": row.diluted_shares,
            "diluted_shares_filed_date": shares_filed_date.isoformat(),
            "split_factor_since_filing": split_factor,
            "diluted_shares_in_session_units": shares_at_session,
            "fcf_per_share_in_session_units": fcf_per_share,
            "p_fcf_proxy": close / fcf_per_share,
        })
    return series



def _bucket_from_trailing_history(history: list[float], value: float) -> str | None:
    """Classify an entry multiple using only the prior 3 years of observed multiples."""
    if len(history) < 252:
        return None
    p25 = _percentile(history, 0.25)
    p50 = _percentile(history, 0.50)
    p75 = _percentile(history, 0.75)
    if value <= p25:
        return "低估值（≤历史P25）"
    if value <= p50:
        return "偏低估值（P25–P50）"
    if value <= p75:
        return "偏高估值（P50–P75）"
    return "高估值（>历史P75）"


def build_forward_return_backtest(
    daily_valuation: list[dict[str, Any]],
    price_rows: list[dict[str, Any]],
    horizons: dict[str, int] | None = None,
    sample_step: int = 63,
    lookback: int = 756,
) -> dict[str, Any]:
    """PIT valuation buckets vs dividend-adjusted forward total returns.

    Entry classifications use only the preceding lookback trading sessions.
    Yahoo adjusted close is a total-return proxy. Whether entry samples overlap
    depends on the sampling step and each forward-return horizon.
    """
    horizons = horizons or {"1y": 252, "3y": 756, "5y": 1260}
    prices = [row for row in price_rows if row.get("adjusted_close_total_return")]
    valuation_by_date = {row["date"]: float(row["p_fcf_proxy"])
                         for row in daily_valuation}
    adjusted = [float(row["adjusted_close_total_return"]) for row in prices]
    dates = [row["date"] for row in prices]
    samples: list[dict[str, Any]] = []
    first_entry = lookback
    for entry_idx in range(first_entry, len(prices), sample_step):
        entry_date = dates[entry_idx]
        multiple = valuation_by_date.get(entry_date)
        if multiple is None:
            continue
        prior_values = [
            valuation_by_date[dates[i]]
            for i in range(max(0, entry_idx - lookback), entry_idx)
            if dates[i] in valuation_by_date
        ]
        bucket = _bucket_from_trailing_history(prior_values, multiple)
        if bucket is None:
            continue
        for horizon, steps in horizons.items():
            exit_idx = entry_idx + steps
            if exit_idx >= len(prices):
                continue
            entry_adj = adjusted[entry_idx]
            exit_adj = adjusted[exit_idx]
            if entry_adj <= 0 or exit_adj <= 0:
                continue
            path = adjusted[entry_idx:exit_idx + 1]
            peak = path[0]
            drawdowns = []
            for point in path:
                peak = max(peak, point)
                drawdowns.append(point / peak - 1.0)
            samples.append({
                "entry_date": entry_date,
                "exit_date": dates[exit_idx],
                "horizon": horizon,
                "entry_p_fcf": multiple,
                "valuation_bucket": bucket,
                "total_return": exit_adj / entry_adj - 1.0,
                "max_drawdown": min(drawdowns),
            })

    summaries = {}
    for horizon, horizon_steps in horizons.items():
        horizon_samples = [item for item in samples if item["horizon"] == horizon]
        horizon_overlaps = sample_step < horizon_steps
        summaries[horizon] = {}
        for bucket in ("低估值（≤历史P25）", "偏低估值（P25–P50）",
                       "偏高估值（P50–P75）", "高估值（>历史P75）"):
            group = [item for item in horizon_samples if item["valuation_bucket"] == bucket]
            returns = [item["total_return"] for item in group]
            drawdowns = [item["max_drawdown"] for item in group]
            summaries[horizon][bucket] = {
                "count": len(group),
                "positive_return_rate": (
                    sum(value > 0 for value in returns) / len(returns) if returns else None
                ),
                "median_total_return": _percentile(returns, 0.50),
                "median_max_drawdown": _percentile(drawdowns, 0.50),
                "warning": (
                    "入场样本在该持有期限内存在重叠，统计量不代表独立样本概率"
                    if group and horizon_overlaps else
                    ("年度入场样本在该期限内不重叠" if group else "样本不足")
                ),
            }
    overlapping_horizons = [
        horizon for horizon, horizon_days in horizons.items()
        if sample_step < horizon_days
    ]
    non_overlapping_horizons = [
        horizon for horizon, horizon_days in horizons.items()
        if sample_step >= horizon_days
    ]
    return {
        "method": "pit_valuation_bucket_forward_total_return",
        "return_basis": "Yahoo adjusted close ratio; dividend-adjusted total-return proxy",
        "sampling": {"step_trading_days": sample_step, "lookback_trading_days": lookback},
        "overlapping_samples": bool(overlapping_horizons),
        "overlapping_horizons": overlapping_horizons,
        "non_overlapping_horizons": non_overlapping_horizons,
        "horizons_trading_days": horizons,
        "sample_count": len(samples),
        "samples": samples,
        "summary_by_horizon_and_valuation_bucket": summaries,
        "limitations": [
            "Yahoo adjusted close is a dividend-adjusted total-return proxy, not independently reconciled to issuer dividend records.",
            "Entry samples overlap only for horizons longer than the entry sampling interval; overlapping observations are not statistically independent.",
            "Valuation buckets use only the configured trailing lookback window of available PIT observations; at least 252 prior observations are required.",
            "P/FCF remains a proxy based on diluted weighted-average shares, not exact market capitalization divided by FCF.",
            "Results are descriptive historical associations, not causal evidence or guaranteed future returns.",
        ],
    }



def build_robustness_checks(
    daily_valuation: list[dict[str, Any]],
    price_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compare sampling frequency and trailing-lookback sensitivity."""
    variants = {
        "baseline_quarterly_3y_lookback": {"sample_step": 63, "lookback": 756},
        "semiannual_3y_lookback": {"sample_step": 126, "lookback": 756},
        "annual_entries_3y_lookback": {"sample_step": 252, "lookback": 756},
        "quarterly_2y_lookback": {"sample_step": 63, "lookback": 504},
    }
    results = {}
    for name, config in variants.items():
        report = build_forward_return_backtest(
            daily_valuation, price_rows,
            sample_step=config["sample_step"], lookback=config["lookback"],
        )
        summaries = {}
        for horizon, buckets in report["summary_by_horizon_and_valuation_bucket"].items():
            summaries[horizon] = {}
            for bucket, metrics in buckets.items():
                count = int(metrics["count"])
                summaries[horizon][bucket] = {
                    **metrics,
                    "sample_quality": (
                        "insufficient" if count < 5 else
                        "small" if count < 10 else
                        "limited" if count < 20 else "more_usable"
                    ),
                }
        results[name] = {
            "sampling": report["sampling"],
            "overlapping_samples": report["overlapping_samples"],
            "overlapping_horizons": report["overlapping_horizons"],
            "non_overlapping_horizons": report["non_overlapping_horizons"],
            "sample_count": report["sample_count"],
            "summary_by_horizon_and_valuation_bucket": summaries,
        }
    return {
        "purpose": "检验回测结果对采样频率和估值回看窗口的敏感性，不用于调参",
        "variants": results,
        "interpretation_rules": [
            "年度采样降低入场样本重叠，但不同持有期限的收益区间仍可能重叠。",
            "季度、半年和年度采样的估值分组方向一致，才说明结论对采样频率更稳健。",
            "2年与3年估值回看窗口结论明显不同，说明分组依赖窗口设定。",
            "分组样本少于5为insufficient，5至9为small，10至19为limited；不据此校准模型参数。",
        ],
    }

def build_symbol_report(symbol: str, archive_path: Path,
                        price_rows: list[dict[str, Any]],
                        splits: list[dict[str, Any]]) -> dict[str, Any]:
    records = load_records(archive_path)
    observations = []
    skipped = []
    for record in records:
        selected = first_fully_disclosed_record(record)
        if selected is None:
            skipped.append({"fiscal_year": record.fiscal_year,
                            "reason": "no_complete_point_in_time_filing_facts"})
            continue
        cutoff, row, field_filed = selected
        price = next_session_close(price_rows, cutoff)
        if price is None:
            skipped.append({"fiscal_year": record.fiscal_year,
                            "reason": "no_next_trading_session_price"})
            continue
        fcf_per_share = row.fcf_per_share
        if fcf_per_share is None or fcf_per_share <= 0:
            skipped.append({"fiscal_year": record.fiscal_year,
                            "reason": "non_positive_or_missing_fcf_per_share",
                            "filing_date": cutoff.isoformat()})
            continue
        p_fcf = price["close_as_traded_estimate"] / fcf_per_share
        observations.append({
            "fiscal_year": record.fiscal_year,
            "filing_cutoff_date": cutoff.isoformat(),
            "field_filed_dates": field_filed,
            "price_date": price["date"],
            "price_close_as_traded_estimate": price["close_as_traded_estimate"],
            "price_close_split_adjusted": price["close_split_adjusted"],
            "split_restore_factor": price["split_restore_factor"],
            "cfo": row.cfo,
            "capex": row.capex,
            "fcf": row.fcf,
            "diluted_shares": row.diluted_shares,
            "fcf_per_share": fcf_per_share,
            "p_fcf_proxy": p_fcf,
            "share_count_basis": row.share_count_basis,
            "source_accessions": {
                field: max(
                    (item for item in (record.sec_fact_history or {}).get(field, [])
                     if item.get("filed") and str(item["filed"])[:10] <= cutoff.isoformat()),
                    key=lambda item: (str(item.get("filed") or ""), str(item.get("accn") or "")),
                ).get("accn")
                for field in REQUIRED_FACTS
            },
        })
    daily_series = build_daily_pit_valuation_series(records, price_rows, splits)
    values = [item["p_fcf_proxy"] for item in observations]
    daily_values = [item["p_fcf_proxy"] for item in daily_series]
    forward_backtest = build_forward_return_backtest(daily_series, price_rows)
    robustness_checks = build_robustness_checks(daily_series, price_rows)
    return {
        "ticker": symbol,
        "price_provider": "Yahoo Finance chart v8 (unofficial)",
        "price_method": "split-adjusted close restored to as-traded share units using Yahoo split events",
        "entry_method": "first trading-session close strictly after all required annual facts were filed",
        "valuation_metric": "P/FCF proxy = historical close / annual FCF per diluted weighted-average share",
        "observations": observations,
        "skipped_years": skipped,
        "forward_return_backtest": forward_backtest,
        "robustness_checks": robustness_checks,
        "daily_pit_valuation": {
            "method": "daily close / latest fully disclosed annual FCF per share; SEC facts known through prior calendar day; split-adjusted share count",
            "observations": daily_series,
            "summary": {
                "count": len(daily_values),
                "p10": _percentile(daily_values, 0.10),
                "p25": _percentile(daily_values, 0.25),
                "median": _percentile(daily_values, 0.50),
                "p75": _percentile(daily_values, 0.75),
                "p90": _percentile(daily_values, 0.90),
                "min": min(daily_values) if daily_values else None,
                "max": max(daily_values) if daily_values else None,
            },
        },
        "summary": {
            "count": len(values),
            "median_p_fcf": median(values) if values else None,
            "min_p_fcf": min(values) if values else None,
            "max_p_fcf": max(values) if values else None,
        },
        "price_data_coverage": {
            "daily_rows": len(price_rows),
            "first_session": price_rows[0]["date"] if price_rows else None,
            "last_session": price_rows[-1]["date"] if price_rows else None,
            "weekend_rows": sum(date.fromisoformat(row["date"]).weekday() >= 5
                                for row in price_rows),
        },
        "split_events": splits,
        "limitations": [
            "P/FCF uses diluted weighted-average shares, not period-end shares outstanding; it is a proxy, not exact market-cap/FCF.",
            "Yahoo's chart endpoint is unofficial; split restoration depends on complete split-event metadata.",
            "The separate forward-return section is descriptive and does not establish causality or calibrate scenario probabilities.",
            "Cash dividends are not included because this is a valuation multiple, not an investor total-return series.",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive-dir", required=True, type=Path)
    parser.add_argument("--symbols", default="ETN,ISRG")
    parser.add_argument("--output", default="reports/financial_pit_valuation.json", type=Path)
    args = parser.parse_args()
    report = {
        "method": "strict_pit_historical_p_fcf_diagnostic",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "symbols": {},
        "errors": {},
    }
    for symbol in [item.strip().upper() for item in args.symbols.split(",") if item.strip()]:
        path = args.archive_dir / f"{symbol}.json"
        try:
            if not path.exists():
                raise FileNotFoundError(f"Archive snapshot not found: {path}")
            prices, splits = fetch_yahoo_daily(symbol)
            report["symbols"][symbol] = build_symbol_report(symbol, path, prices, splits)
        except Exception as exc:
            report["errors"][symbol] = str(exc)[:500]
        time.sleep(1.0)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["symbols"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
