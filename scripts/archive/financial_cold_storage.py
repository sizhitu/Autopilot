#!/usr/bin/env python3
"""Fetch, normalize and archive long-history financials as versioned Parquet + JSON."""
from __future__ import annotations
import argparse, hashlib, json, os, sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any
import pandas as pd

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/"trading_tool"))
from financial_cold_storage import (AKShareProvider, validate_annual_record,
                                    validate_existing_archive_rows, write_staging_snapshot,
                                    format_ingest_warnings)
from long_term_value import (CN_COMPANIES, SEC_COMPANIES, AnnualFinancial,
                             SECProvider, build_long_term_metrics, normalize_announcement_date)

def _hash(row:dict[str,Any])->str:
    stable={k:row.get(k) for k in sorted(row) if k not in {"fetched_at_utc","record_hash"}}
    return hashlib.sha256(json.dumps(stable,ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()

def _clean(value:Any)->Any:
    """Convert pandas/NumPy/Arrow values to JSON-safe Python scalars.

    Nested SEC filing history may be represented as multi-element NumPy arrays
    after a Parquet round-trip. ndarray.item() only accepts a single element;
    normalize containers through tolist() before handling scalar wrappers.
    """
    if value is None:
        return None
    if isinstance(value, dict):
        return {str(key): _clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    tolist = getattr(value, "tolist", None)
    if callable(tolist) and not isinstance(value, (str, bytes)):
        try:
            converted = tolist()
        except (TypeError, ValueError):
            converted = value
        if converted is not value:
            return _clean(converted)
    try:
        missing = pd.isna(value)
        if isinstance(missing, (bool,)) and missing:
            return None
        # NumPy bool_ is not always a builtin bool; accept scalar truth values only.
        if getattr(missing, "ndim", None) == 0 and bool(missing):
            return None
    except (TypeError, ValueError):
        pass
    item = getattr(value, "item", None)
    if callable(item):
        try:
            scalar = item()
        except (TypeError, ValueError):
            return value
        if scalar is not value:
            return _clean(scalar)
    return value

def _write_json(path:Path,payload:Any)->None:
    path.parent.mkdir(parents=True,exist_ok=True)
    temp=path.with_suffix(path.suffix+".tmp")
    temp.write_text(json.dumps(payload,ensure_ascii=False,indent=2,default=str),encoding="utf-8")
    temp.replace(path)

def _archive(root:Path,ticker:str,records:list[AnnualFinancial],fetched_at:str,
             start_year:int,end_year:int,staging_root:Path)->dict[str,Any]:
    accepted=[]; rejected=[]; staging_entries=[]
    quality_counts={"pass":0,"warning":0,"rejected":0}
    for rec in records:
        check=validate_annual_record(rec,ticker,start_year,end_year)
        quality_counts[check["quality"]]+=1
        entry={"record":rec.to_dict(),"validation":check,"origin":"incoming"}
        staging_entries.append(entry)
        if check["status"] == "rejected":
            rejected.append(entry)
        else:
            accepted.append((rec,check))
    safe=ticker.replace(".","_")
    stamp=fetched_at.replace("-","").replace(":","").replace("+","_").replace(".","_")
    write_staging_snapshot(staging_root/safe/f"{stamp}.json",ticker,fetched_at,staging_entries)
    path=root/"annual"/f"{safe}.parquet"; path.parent.mkdir(parents=True,exist_ok=True)
    old=pd.read_parquet(path) if path.exists() else pd.DataFrame()
    if not old.empty:
        legacy_rows=[{k:_clean(v) for k,v in row.to_dict().items()} for _,row in old.iterrows()]
        retained_rows,legacy_rejected=validate_existing_archive_rows(
            legacy_rows,ticker,start_year,end_year)
        rejected.extend(legacy_rejected)
        old=pd.DataFrame(retained_rows,columns=old.columns)
        # Historical Parquet snapshots may encode warning metadata as either
        # Arrow lists or strings. Normalize before concatenating new rows.
        if "ingest_warnings" in old.columns:
            old["ingest_warnings"] = old["ingest_warnings"].map(format_ingest_warnings)
    if rejected:
        _write_json(root/"quarantine"/f"{date.today().isoformat()}_{safe}.json",{
            "ticker":ticker,"fetched_at_utc":fetched_at,"rejected_records":rejected})
    if not accepted and old.empty:
        raise RuntimeError(f"{ticker}: no valid incoming or legacy rows; existing snapshot preserved")
    records=[item[0] for item in accepted]
    quality_by_year={rec.fiscal_year:check for rec,check in accepted}
    def completeness(row:dict[str,Any])->int:
        return sum(row.get(k) is not None and not pd.isna(row.get(k))
                   for k in ("cfo","capex","revenue","diluted_shares"))
    old_best={}
    if not old.empty:
        current=old.sort_values("fetched_at_utc").drop_duplicates(["ticker","fiscal_year"],keep="last")
        old_best={int(row["fiscal_year"]):row.to_dict() for _,row in current.iterrows()}
    incoming=[]
    for rec in records:
        row=rec.to_dict()
        quality=quality_by_year.get(rec.fiscal_year,{"quality":"warning","warnings":["missing_validation_result"]})
        row["ingest_quality"]=quality["quality"]
        row["ingest_warnings"]=format_ingest_warnings(quality["warnings"])
        previous=old_best.get(rec.fiscal_year)
        # Do not replace a fuller saved annual record with a newly returned partial row.
        protected_fields=("cfo","capex","revenue","diluted_shares")
        loses_existing_facts=bool(previous) and any(
            previous.get(field) is not None and row.get(field) is None
            for field in protected_fields
        )
        old_basis=str(previous.get("share_count_basis") or "") if previous else ""
        new_basis=str(row.get("share_count_basis") or "")
        basis_downgrade=(old_basis == "reported_diluted_weighted_average"
                         and new_basis != old_basis)
        if previous and (completeness(row)<completeness(previous)
                         or loses_existing_facts or basis_downgrade):
            continue
        row["fetched_at_utc"]=fetched_at
        row["record_hash"]=_hash(row)
        incoming.append(row)
    new=pd.DataFrame(incoming)
    if not old.empty:
        known=set(old["record_hash"].dropna().astype(str)) if "record_hash" in old else set()
        if not new.empty: new=new[~new["record_hash"].astype(str).isin(known)]
        combined=pd.concat([old,new],ignore_index=True)
    else:
        combined=new
    if not combined.empty:
        combined=combined.drop_duplicates(subset=["ticker","fiscal_year","record_hash"],keep="last")
        combined=combined.sort_values(["fiscal_year","fetched_at_utc"])
        temp=path.with_suffix(".parquet.tmp"); combined.to_parquet(temp,index=False,engine="pyarrow"); temp.replace(path)
    latest={}
    if not combined.empty:
        current=combined.sort_values("fetched_at_utc").drop_duplicates(["ticker","fiscal_year"],keep="last")
        latest={str(int(row["fiscal_year"])):{k:_clean(v) for k,v in row.to_dict().items()} for _,row in current.iterrows()}
    # Normalize historical records too, not only newly fetched provider rows.
    for row in latest.values():
        row["announcement_date"] = normalize_announcement_date(row.get("announcement_date"))
    fields=AnnualFinancial.__dataclass_fields__
    latest_records=[AnnualFinancial(**{k:v for k,v in row.items() if k in fields}) for row in latest.values()]
    metrics=build_long_term_metrics(latest_records)
    snapshot={"ticker":ticker,"fetched_at_utc":fetched_at,"record_count":len(latest_records),
      "history_years_available":metrics["history_years_available"],"data_quality":metrics["data_quality"],
      "latest_fiscal_year":metrics["latest_fiscal_year"],"metrics":metrics,"records":list(latest.values())}
    _write_json(root/"latest"/f"{safe}.json",snapshot)
    return {"ticker":ticker,"records":len(records),"new_versions":len(new),
      "history_years_available":metrics["history_years_available"],
      "latest_fiscal_year":metrics["latest_fiscal_year"],"data_quality":metrics["data_quality"],
      "ingest_quality_counts":quality_counts,"rejected_records":len(rejected),
      "parquet":str(path.relative_to(root))}

def main()->int:
    p=argparse.ArgumentParser()
    p.add_argument("--out",default="data/financial")
    p.add_argument("--years",type=int,default=None,help="Legacy override applied to both US and CN providers")
    p.add_argument("--us-years",type=int,default=20)
    p.add_argument("--cn-years",type=int,default=10)
    p.add_argument("--symbols",choices=["all","us","cn"],default="all")
    p.add_argument("--staging-out",default=os.path.join(os.getenv("RUNNER_TEMP","/tmp"),"financial-staging"))
    args=p.parse_args()
    us_years=args.years if args.years is not None else args.us_years
    cn_years=args.years if args.years is not None else args.cn_years
    if us_years<=0 or cn_years<=0: p.error("US and CN history years must be positive")
    root=Path(args.out); now=date.today(); fetched=datetime.now(timezone.utc).isoformat()
    end_year=now.year-1
    us_start_year=end_year-us_years+1
    cn_start_year=end_year-cn_years+1
    staging_root=Path(args.staging_out)
    results=[]; errors=[]
    if args.symbols in {"all","us"}:
        ua=os.getenv("SEC_USER_AGENT","").strip()
        if not ua or "@" not in ua: errors.append({"provider":"SEC","error":"SEC_USER_AGENT missing or invalid"})
        else:
            provider=SECProvider(ua)
            for ticker in SEC_COMPANIES:
                try:
                    records=provider.fetch_annual_financials(ticker,us_years,now)
                    # SEC XBRL company facts begin around the 2009–2011 phase-in; omit empty placeholders.
                    records=[row for row in records if any(getattr(row,field) is not None
                             for field in ("cfo","capex","diluted_shares","revenue"))]
                    results.append(_archive(root,ticker,records,fetched,us_start_year,end_year,staging_root))
                except Exception as exc: errors.append({"ticker":ticker,"provider":"SEC","error":str(exc)[:500]})
    if args.symbols in {"all","cn"}:
        provider=AKShareProvider()
        for ticker in CN_COMPANIES:
            try: results.append(_archive(root,ticker,provider.fetch_annual_financials(ticker,cn_years,now),fetched,cn_start_year,end_year,staging_root))
            except Exception as exc: errors.append({"ticker":ticker,"provider":"AKShare","error":str(exc)[:500]})
    report={"run_date_utc":now.isoformat(),"fetched_at_utc":fetched,
      "years_requested":args.years,"years_requested_us":us_years,"years_requested_cn":cn_years,
      "results":results,"errors":errors,"success_count":len(results),"error_count":len(errors)}
    _write_json(root/"runs"/f"{now.isoformat()}.json",report)
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if results else 1

if __name__=="__main__": raise SystemExit(main())
