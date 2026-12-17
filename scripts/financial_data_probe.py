#!/usr/bin/env python3
"""Probe historical FCF inputs for US SEC XBRL and China A-share TuShare Pro.

Usage:
  python scripts/financial_data_probe.py
  TUSHARE_TOKEN=... python scripts/financial_data_probe.py

This is a data-quality probe only. It does not feed /api/quote or calculate forecasts.
"""
from __future__ import annotations

import csv
import json
import os
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any

import requests

YEARS = 10
US = {
    "ETN": ("Eaton", "0001551182"),
    "ISRG": ("Intuitive Surgical", "0001035267"),
    "ASTS": ("AST SpaceMobile", "0001780312"),
}
CN = {
    "600519.SH": "贵州茅台",
    "300750.SZ": "宁德时代",
    "002415.SZ": "海康威视",
}
SEC_BASE = "https://data.sec.gov/api/xbrl/companyfacts/CIK{}.json"
SEC_HEADERS = {
    "User-Agent": os.getenv("SEC_USER_AGENT", "Autopilot financial research contact@example.com"),
    "Accept-Encoding": "gzip, deflate",
}
TUSHARE_URL = "https://api.tushare.pro"


def sec_fact(companyfacts: dict[str, Any], taxonomy: str, tags: list[str],
             start_year: int, end_year: int) -> dict[int, dict[str, Any]]:
    facts = companyfacts.get("facts", {}).get(taxonomy, {})
    for tag in tags:
        item = facts.get(tag)
        if not item:
            continue
        candidates: dict[int, dict[str, Any]] = {}
        for unit, observations in item.get("units", {}).items():
            for obs in observations:
                end = obs.get("end")
                if not end or obs.get("form") not in {"10-K", "20-F", "40-F"}:
                    continue
                # Annual duration facts only; exclude quarterly and YTD observations.
                start = obs.get("start")
                if start:
                    days = (date.fromisoformat(end) - date.fromisoformat(start)).days
                    if not 330 <= days <= 400:
                        continue
                else:
                    continue
                year = int(end[:4])
                if not start_year <= year <= end_year:
                    continue
                row = {**obs, "unit": unit, "tag": tag}
                prev = candidates.get(year)
                # Prefer the latest filed fact for the same fiscal year.
                if prev is None or (row.get("filed", "") > prev.get("filed", "")):
                    candidates[year] = row
        if candidates:
            return candidates
    return {}


def probe_us(ticker: str, name: str, cik: str, start_year: int, end_year: int) -> list[dict[str, Any]]:
    url = SEC_BASE.format(cik)
    response = requests.get(url, headers=SEC_HEADERS, timeout=25)
    response.raise_for_status()
    facts = response.json()
    cfo = sec_fact(facts, "us-gaap", [
        "NetCashProvidedByUsedInOperatingActivities",
        "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
    ], start_year, end_year)
    capex = sec_fact(facts, "us-gaap", [
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsToAcquireProductiveAssets",
    ], start_year, end_year)
    shares = sec_fact(facts, "us-gaap", [
        "WeightedAverageNumberOfDilutedSharesOutstanding",
    ], start_year, end_year)

    rows = []
    for year in range(start_year, end_year + 1):
        a, b, c = cfo.get(year), capex.get(year), shares.get(year)
        fcf = None if not a or not b else float(a["val"]) - abs(float(b["val"]))
        rows.append({
            "market": "US", "ticker": ticker, "name": name, "fiscal_year": year,
            "cfo": a.get("val") if a else None, "capex": abs(b["val"]) if b else None,
            "diluted_weighted_avg_shares": c.get("val") if c else None,
            "fcf": fcf,
            "fcf_per_share": fcf / float(c["val"]) if fcf is not None and c and c["val"] else None,
            "cfo_tag": a.get("tag") if a else None, "capex_tag": b.get("tag") if b else None,
            "shares_tag": c.get("tag") if c else None,
            "cfo_filed": a.get("filed") if a else None,
            "capex_filed": b.get("filed") if b else None,
            "shares_filed": c.get("filed") if c else None,
            "currency_unit": a.get("unit") if a else None,
            "status": "ok" if a and b and c else "missing_fields",
        })
    return rows


def tushare_call(token: str, api_name: str, params: dict[str, Any], fields: str) -> list[dict[str, Any]]:
    payload = {"api_name": api_name, "token": token, "params": params, "fields": fields}
    response = requests.post(TUSHARE_URL, json=payload, timeout=30)
    response.raise_for_status()
    body = response.json()
    if body.get("code") != 0:
        raise RuntimeError(f"{api_name}: {body.get('msg', body)}")
    data = body.get("data") or {}
    return [dict(zip(data.get("fields", []), row)) for row in data.get("items", [])]


def probe_cn(ts_code: str, name: str, token: str, start_year: int, end_year: int) -> list[dict[str, Any]]:
    # start_date/end_date filter announcement dates, not fiscal periods.
    # Include current announcements so FY2025 annual reports filed in 2026 are retained.
    start_date, end_date = f"{start_year}0101", date.today().strftime("%Y%m%d")
    cf_fields = "ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,n_cashflow_act,c_pay_acq_const_fiolta,update_flag"
    inc_fields = "ts_code,ann_date,f_ann_date,end_date,report_type,comp_type,n_income_attr_p,diluted_eps,update_flag"
    cf = tushare_call(token, "cashflow", {"ts_code": ts_code, "start_date": start_date, "end_date": end_date, "report_type": "1", "comp_type": "1"}, cf_fields)
    inc = tushare_call(token, "income", {"ts_code": ts_code, "start_date": start_date, "end_date": end_date, "report_type": "1", "comp_type": "1"}, inc_fields)

    def annual_latest(records: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
        out: dict[int, dict[str, Any]] = {}
        for row in records:
            period = str(row.get("end_date") or "")
            if not period.endswith("1231"):
                continue
            year = int(period[:4])
            if not start_year <= year <= end_year:
                continue
            prev = out.get(year)
            # Prefer the provider-marked latest revision when update_flag is supplied.
            is_latest = str(row.get("update_flag") or "") == "1"
            prev_is_latest = str((prev or {}).get("update_flag") or "") == "1"
            if (prev is None or (is_latest and not prev_is_latest)
                    or (is_latest == prev_is_latest
                        and str(row.get("ann_date") or "") > str(prev.get("ann_date") or ""))):
                out[year] = row
        return out

    cf_by_year, inc_by_year = annual_latest(cf), annual_latest(inc)
    rows = []
    for year in range(start_year, end_year + 1):
        a, b = cf_by_year.get(year), inc_by_year.get(year)
        cfo = a.get("n_cashflow_act") if a else None
        capex = a.get("c_pay_acq_const_fiolta") if a else None
        net_income = b.get("n_income_attr_p") if b else None
        diluted_eps = b.get("diluted_eps") if b else None
        # This is a derived proxy, not a directly disclosed diluted weighted-average share count.
        shares_proxy = (float(net_income) / float(diluted_eps)
                        if net_income not in (None, 0, "") and diluted_eps not in (None, 0, "") else None)
        fcf = float(cfo) - abs(float(capex)) if cfo not in (None, "") and capex not in (None, "") else None
        rows.append({
            "market": "CN", "ticker": ts_code, "name": name, "fiscal_year": year,
            "cfo": cfo, "capex": abs(float(capex)) if capex not in (None, "") else None,
            "diluted_weighted_avg_shares": None,
            "diluted_shares_proxy_net_income_over_diluted_eps": shares_proxy,
            "fcf": fcf,
            "fcf_per_share_proxy": fcf / shares_proxy if fcf is not None and shares_proxy else None,
            "cfo_tag": "n_cashflow_act", "capex_tag": "c_pay_acq_const_fiolta",
            "shares_tag": "derived: n_income_attr_p / diluted_eps" if shares_proxy else None,
            "cfo_filed": a.get("ann_date") if a else None,
            "capex_filed": a.get("ann_date") if a else None,
            "shares_filed": b.get("ann_date") if b else None,
            "financial_statement_amount_unit": "TuShare statement amounts (commonly CNY 10k; verify returned API documentation)",
            "diluted_share_proxy_unit": "10k shares if net income is CNY 10k and diluted_eps is CNY/share",
            "fcf_per_share_proxy_unit": "CNY/share (derived proxy)",
            "status": "ok_with_share_proxy" if a and b and cfo not in (None, "") and capex not in (None, "") and shares_proxy else "missing_fields",
        })
    return rows


def main() -> int:
    end_year = date.today().year - 1
    start_year = end_year - YEARS + 1
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for ticker, (name, cik) in US.items():
        try:
            rows.extend(probe_us(ticker, name, cik, start_year, end_year))
            time.sleep(0.15)
        except Exception as exc:
            errors.append({"ticker": ticker, "error": str(exc)})
    token = os.getenv("TUSHARE_TOKEN", "").strip()
    if token:
        for ticker, name in CN.items():
            try:
                rows.extend(probe_cn(ticker, name, token, start_year, end_year))
            except Exception as exc:
                errors.append({"ticker": ticker, "error": str(exc)})
    else:
        errors.append({"ticker": "A-share samples", "error": "TUSHARE_TOKEN not set; A-share live probe skipped"})

    out_dir = Path("financial_probe_output")
    out_dir.mkdir(exist_ok=True)
    json_path, csv_path = out_dir / "financial_probe.json", out_dir / "financial_probe.csv"
    json_path.write_text(json.dumps({"period": [start_year, end_year], "rows": rows, "errors": errors},
                                    ensure_ascii=False, indent=2), encoding="utf-8")
    if rows:
        columns = list(dict.fromkeys(k for row in rows for k in row))
        with csv_path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            writer.writerows(rows)

    print(f"Period: {start_year}-{end_year}; rows: {len(rows)}; errors: {len(errors)}")
    for row in rows:
        print(f"{row['ticker']} {row['fiscal_year']}: {row['status']} "
              f"CFO={row.get('cfo')} CapEx={row.get('capex')} FCF/share={row.get('fcf_per_share') or row.get('fcf_per_share_proxy')}")
    for error in errors:
        print(f"ERROR {error['ticker']}: {error['error']}", file=sys.stderr)
    print(f"Output: {json_path} and {csv_path}")
    return 0 if rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
