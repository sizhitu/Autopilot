#!/usr/bin/env python3
"""Fetch a small historical-financial sample and export normalized records.

This is a manual, opt-in probe. It does not connect to /api/quote and does not
produce a five-year forecast unless explicit assumptions are added separately.
"""
from __future__ import annotations

import csv
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from trading_tool.long_term_value import (  # noqa: E402
    CN_COMPANIES,
    SEC_COMPANIES,
    SECProvider,
    TuShareProvider,
    build_long_term_metrics,
)


def main() -> int:
    rows = []
    errors = []
    sec_user_agent = os.getenv("SEC_USER_AGENT", "").strip()
    tushare_token = os.getenv("TUSHARE_TOKEN", "").strip()

    if sec_user_agent:
        provider = SECProvider(sec_user_agent)
        for ticker in SEC_COMPANIES:
            try:
                records = provider.fetch_annual_financials(ticker, years=10)
                rows.extend(record.to_dict() for record in records)
            except Exception as exc:  # keep one ticker's failure isolated
                errors.append({"ticker": ticker, "provider": "SEC", "error": str(exc)})
    else:
        errors.append({
            "ticker": "ETN, ISRG, ASTS", "provider": "SEC",
            "error": "SEC_USER_AGENT missing; set an identifiable app name and contact email",
        })

    if tushare_token:
        provider = TuShareProvider(tushare_token)
        for ticker in CN_COMPANIES:
            try:
                records = provider.fetch_annual_financials(ticker, years=10)
                rows.extend(record.to_dict() for record in records)
            except Exception as exc:
                errors.append({"ticker": ticker, "provider": "TuShare", "error": str(exc)})
    else:
        errors.append({
            "ticker": "600519.SH, 300750.SZ, 002415.SZ", "provider": "TuShare",
            "error": "TUSHARE_TOKEN missing; A-share requests skipped",
        })

    out_dir = ROOT / "financial_probe_output"
    out_dir.mkdir(exist_ok=True)
    payload = {
        "sample": list(SEC_COMPANIES) + list(CN_COMPANIES),
        "years_requested": 10,
        "records": rows,
        "errors": errors,
        "metrics": {},
    }
    for ticker in payload["sample"]:
        ticker_rows = [r for r in rows if r["ticker"] == ticker]
        # Build metrics from typed records, not from CSV serialization.
        from trading_tool.long_term_value import AnnualFinancial
        typed = [AnnualFinancial(**{k: r[k] for k in AnnualFinancial.__dataclass_fields__})
                 for r in ticker_rows]
        payload["metrics"][ticker] = build_long_term_metrics(typed)

    json_path = out_dir / "financial_probe.json"
    csv_path = out_dir / "financial_probe.csv"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if rows:
        columns = list(dict.fromkeys(key for row in rows for key in row))
        with csv_path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)

    print(f"Records: {len(rows)}; errors: {len(errors)}")
    for ticker, metrics in payload["metrics"].items():
        print(f"{ticker}: years={metrics['history_years_available']}, "
              f"data_quality={metrics['data_quality']}, "
              f"latest_fcf_per_share={metrics['latest_fcf_per_share']}")
    for error in errors:
        print(f"ERROR {error['ticker']} ({error['provider']}): {error['error']}",
              file=sys.stderr)
    print(f"Output: {json_path}")
    if rows:
        print(f"Output: {csv_path}")
    return 0 if rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
