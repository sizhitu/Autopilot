"""Free A-share annual financial provider using AKShare/Sina public statements."""
from __future__ import annotations
from datetime import date
import json
from pathlib import Path
import inspect
import time
from typing import Any, Mapping, Sequence
try:
    from .long_term_value import (AnnualFinancial, CN_COMPANIES, FinancialDataError,
                                 _finite_number, normalize_announcement_date)
except ImportError:  # script execution with trading_tool on PYTHONPATH
    from long_term_value import (AnnualFinancial, CN_COMPANIES, FinancialDataError,
                                  _finite_number, normalize_announcement_date)

def _as_records(frame: Any) -> list[dict[str, Any]]:
    if frame is None: return []
    if hasattr(frame, "to_dict"):
        try: return [dict(row) for row in frame.to_dict("records")]
        except TypeError: pass
    if isinstance(frame, Sequence) and not isinstance(frame, (str, bytes)):
        return [dict(row) for row in frame if isinstance(row, Mapping)]
    raise FinancialDataError("AKShare returned an unsupported table format")

def _find_value(row: Mapping[str, Any], aliases: Sequence[str]) -> Any:
    for alias in aliases:
        if alias in row: return row[alias]
    for key, value in row.items():
        label = str(key).replace(" ", "").replace("\n", "")
        if any(alias in label for alias in aliases): return value
    return None

def _number(value: Any) -> float | None:
    if value is None: return None
    if isinstance(value, str):
        value=value.strip().replace(",","").replace("，","")
        if value in {"","-","--","—","不适用","None","nan"}: return None
        if value.startswith("(") and value.endswith(")"): value="-"+value[1:-1]
    return _finite_number(value)

def _unit_multiplier(row: Mapping[str, Any]) -> tuple[float,str]:
    unit=str(_find_value(row,("单位","报表单位")) or "元").strip()
    if "亿元" in unit: return 100_000_000.0,"CNY"
    if "万元" in unit: return 10_000.0,"CNY"
    if "千元" in unit: return 1_000.0,"CNY"
    return 1.0,"CNY"

def _report_year(row: Mapping[str, Any]) -> int | None:
    raw=_find_value(row,("报告日","报告日期","报表日期","截止日期","日期"))
    if raw is None: return None
    value=str(raw).strip().replace("/","-")
    try: parsed=date.fromisoformat(value[:10])
    except ValueError:
        digits="".join(ch for ch in value if ch.isdigit())
        if len(digits)<8: return None
        try: parsed=date(int(digits[:4]),int(digits[4:6]),int(digits[6:8]))
        except ValueError: return None
    return parsed.year if parsed.month==12 and parsed.day==31 else None


def format_ingest_warnings(warnings: Any) -> str:
    """Keep archive warning metadata compatible with the existing Parquet string column."""
    if warnings is None:
        return ""
    if isinstance(warnings, str):
        return warnings
    if isinstance(warnings, Sequence) and not isinstance(warnings, (str, bytes)):
        return "; ".join(str(item) for item in warnings)
    return str(warnings)


def validate_annual_record(record: AnnualFinancial, expected_ticker: str,
                           start_year: int, end_year: int) -> dict[str, Any]:
    """Reject structurally invalid rows; retain valid-but-incomplete rows with warnings."""
    errors: list[str] = []
    warnings: list[str] = []
    if record.ticker != expected_ticker:
        errors.append("ticker_mismatch")
    if not isinstance(record.fiscal_year, int) or not start_year <= record.fiscal_year <= end_year:
        errors.append("fiscal_year_out_of_range")
    if record.currency not in {"USD", "CNY"}:
        errors.append("unsupported_currency")
    if record.amount_unit != record.currency:
        errors.append("amount_unit_currency_mismatch")
    if not str(record.source or "").strip():
        errors.append("missing_source")
    present = []
    for field in ("cfo", "capex", "diluted_shares", "revenue"):
        value = getattr(record, field)
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            errors.append(f"invalid_{field}")
            continue
        from math import isfinite
        if not isfinite(number):
            errors.append(f"non_finite_{field}")
            continue
        present.append(field)
        if field == "diluted_shares" and number <= 0:
            errors.append("non_positive_diluted_shares")
    if not present:
        errors.append("no_usable_financial_facts")
    if record.cfo is None or record.capex is None:
        warnings.append("incomplete_fcf_inputs")
    if record.revenue is None:
        warnings.append("missing_revenue")
    if record.diluted_shares is None:
        warnings.append("missing_share_count")
    elif record.share_count_basis == "diluted_eps_derived_proxy":
        warnings.append("proxy_share_count")
    elif not record.share_count_basis:
        warnings.append("unknown_share_count_basis")
    return {
        "status": "rejected" if errors else "accepted",
        "quality": "rejected" if errors else ("warning" if warnings else "pass"),
        "errors": errors,
        "warnings": warnings,
    }


def write_staging_snapshot(path: str | Path, ticker: str, fetched_at: str,
                           entries: Sequence[Mapping[str, Any]]) -> None:
    """Persist normalized pre-archive rows and quality decisions outside the cold store."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ticker": ticker,
        "fetched_at_utc": fetched_at,
        "stage": "normalized_before_archive",
        "records": list(entries),
    }
    temporary = target.with_suffix(target.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    temporary.replace(target)

class AKShareProvider:
    """AKShare/Sina provider. No API token is required."""
    def __init__(self, ak_module: Any | None=None, min_interval: float=2.0,
                 max_retries: int=3):
        if min_interval < 0 or max_retries < 0:
            raise ValueError("min_interval and max_retries must be non-negative")
        self._ak=ak_module
        self.min_interval=min_interval
        self.max_retries=max_retries
        self._last_request_at: float | None=None

    def _fetch_statement(self, stock: str, statement: str):
        """Fetch one Sina statement across old and current AKShare signatures.

        AKShare's current API uses (symbol='sh600519', indicator='利润表').
        Older releases used (stock='600519', symbol='利润表').
        """
        function = self.ak.stock_financial_report_sina
        parameters = inspect.signature(function).parameters
        if "indicator" in parameters and "symbol" in parameters:
            call = lambda: function(symbol=stock, indicator=statement)
        elif "stock" in parameters and "symbol" in parameters:
            legacy_stock = stock[2:] if stock.startswith(("sh", "sz")) else stock
            call = lambda: function(stock=legacy_stock, symbol=statement)
        else:
            raise FinancialDataError(
                "Unsupported AKShare stock_financial_report_sina signature"
            )
        for attempt in range(self.max_retries + 1):
            if self._last_request_at is not None:
                wait=self.min_interval-(time.monotonic()-self._last_request_at)
                if wait > 0: time.sleep(wait)
            self._last_request_at=time.monotonic()
            try:
                return call()
            except Exception:
                if attempt >= self.max_retries: raise
                time.sleep(min(2 ** attempt,30))
    @property
    def ak(self):
        if self._ak is None:
            try: import akshare as ak
            except ImportError as exc:
                raise FinancialDataError("Install AKShare with pip install akshare") from exc
            self._ak=ak
        return self._ak
    def fetch_annual_financials(self,ticker:str,years:int=10,as_of:date|None=None)->list[AnnualFinancial]:
        if ticker not in CN_COMPANIES: raise ValueError(f"Unsupported A-share ticker: {ticker}")
        if years<=0: raise ValueError("years must be positive")
        today=as_of or date.today(); end_year=today.year-1; start_year=end_year-years+1
        code=ticker.split(".")[0]
        exchange=ticker.rsplit(".",1)[-1]
        market_prefix={"SH":"sh","SZ":"sz"}.get(exchange)
        if market_prefix is None:
            raise ValueError(f"Unsupported A-share exchange suffix: {exchange}")
        sina_symbol=f"{market_prefix}{code}"
        try:
            cashflow=_as_records(self._fetch_statement(sina_symbol,"现金流量表"))
            income=_as_records(self._fetch_statement(sina_symbol,"利润表"))
        except Exception as exc: raise FinancialDataError(f"AKShare {ticker} request failed: {exc}") from exc
        cf_by_year={}; inc_by_year={}
        for target,rows in ((cf_by_year,cashflow),(inc_by_year,income)):
            for row in rows:
                year=_report_year(row)
                if year is None or not start_year<=year<=end_year: continue
                prev=target.get(year)
                ann=str(_find_value(row,("公告日期","公告日","披露日期")) or "")
                prev_ann=str(_find_value(prev or {},("公告日期","公告日","披露日期")) or "")
                if prev is None or ann>=prev_ann: target[year]=row
        records=[]
        for year in range(start_year,end_year+1):
            cf,inc=cf_by_year.get(year),inc_by_year.get(year)
            multiplier,currency=_unit_multiplier(cf or inc or {})
            cfo=_number(_find_value(cf or {},("经营活动产生的现金流量净额","经营活动现金流量净额")))
            capex=_number(_find_value(cf or {},("购建固定资产、无形资产和其他长期资产支付的现金","购建固定资产、无形资产和其他长期资产")))
            revenue=_number(_find_value(inc or {},("营业总收入","营业收入","一、营业总收入")))
            net_income=_number(_find_value(inc or {},("归属于母公司所有者的净利润","归属于母公司股东的净利润")))
            diluted_eps=_number(_find_value(inc or {},("稀释每股收益","稀释每股收益(元)")))
            cfo=cfo*multiplier if cfo is not None else None
            capex=capex*multiplier if capex is not None else None
            revenue=revenue*multiplier if revenue is not None else None
            net_income=net_income*multiplier if net_income is not None else None
            shares=net_income/diluted_eps if net_income is not None and diluted_eps is not None and diluted_eps>0 else None
            announcement=str(_find_value(cf or inc or {},("公告日期","公告日","披露日期")) or "") or None
            records.append(AnnualFinancial(
                ticker=ticker,fiscal_year=year,cfo=cfo,capex=capex,diluted_shares=shares,
                currency=currency,amount_unit="CNY",
                share_count_basis="diluted_eps_derived_proxy" if shares is not None else "unavailable",
                source="AKShare/Sina annual statements",announcement_date=announcement,
                cfo_tag="经营活动产生的现金流量净额",
                capex_tag="购建固定资产、无形资产和其他长期资产支付的现金",
                shares_tag="归母净利润/稀释每股收益（代理值）" if shares is not None else None,
                revenue=revenue,revenue_tag="营业总收入/营业收入"))
        return records


def validate_existing_archive_rows(rows: Sequence[Mapping[str, Any]],
                                   expected_ticker: str, start_year: int,
                                   end_year: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split legacy archive rows into retained and quarantined records."""
    fields = AnnualFinancial.__dataclass_fields__
    retained: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for row in rows:
        payload = dict(row)
        try:
            record = AnnualFinancial(**{key: payload[key] for key in fields if key in payload})
            check = validate_annual_record(record, expected_ticker, start_year, end_year)
        except (TypeError, ValueError) as exc:
            check = {"status": "rejected", "quality": "rejected",
                     "errors": ["invalid_legacy_record_schema", str(exc)],
                     "warnings": []}
        if check["status"] == "rejected":
            rejected.append({"record": payload, "validation": check,
                             "origin": "existing_archive"})
        else:
            retained.append(payload)
    return retained, rejected
