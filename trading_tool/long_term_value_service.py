"""Read-only long-term FCF metrics from the private financial cold archive."""
from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from typing import Any

try:
    from .long_term_value import AnnualFinancial, build_long_term_metrics
except ImportError:
    from long_term_value import AnnualFinancial, build_long_term_metrics


_CACHE_TTL_SECONDS = 900
_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()


def normalize_financial_ticker(symbol: str) -> str | None:
    """Map quote symbols to the exact ticker keys used by Autopilot-data."""
    value = str(symbol or "").strip().upper()
    value = value.replace(".US", "")
    if re.fullmatch(r"\d{6}", value):
        value += ".SH" if value.startswith("6") else ".SZ"
    elif value.endswith(".SS"):
        value = value[:-3] + ".SH"
    if re.fullmatch(r"\d{6}\.(SH|SZ)", value):
        return value
    if re.fullmatch(r"[A-Z][A-Z0-9.-]{0,9}", value):
        return value
    return None


def _archive_filename(ticker: str) -> str:
    return ticker.replace(".", "_") + ".json"


def load_financial_snapshot(ticker: str) -> dict[str, Any]:
    """Load one latest JSON snapshot; cache the archive read for 15 minutes."""
    now = time.time()
    with _CACHE_LOCK:
        cached = _CACHE.get(ticker)
        if cached and now - cached[0] < _CACHE_TTL_SECONDS:
            return dict(cached[1])

    token = (os.getenv("DATA_REPO_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("财务冷备仓库未连接")

    path = f"data/financial/latest/{_archive_filename(ticker)}"
    url = f"https://api.github.com/repos/sizhitu/Autopilot-data/contents/{path}?ref=main"
    request = Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Autopilot-API",
    })
    try:
        with urlopen(request, timeout=10) as response:
            content = json.loads(response.read().decode("utf-8"))
        decoded = base64.b64decode(content.get("content") or "").decode("utf-8")
        snapshot = json.loads(decoded)
    except HTTPError as exc:
        if exc.code == 404:
            raise FileNotFoundError(f"{ticker} 暂无可用财务冷备数据") from exc
        raise RuntimeError(f"读取财务冷备失败（HTTP {exc.code}）") from exc
    except (URLError, TimeoutError, ValueError, KeyError) as exc:
        raise RuntimeError("读取财务冷备失败，请稍后重试") from exc

    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("records"), list):
        raise RuntimeError("财务冷备数据格式不完整")
    with _CACHE_LOCK:
        _CACHE[ticker] = (time.time(), snapshot)
    return dict(snapshot)


def build_long_term_value_payload(
    snapshot: dict[str, Any], current_price: float | None = None
) -> dict[str, Any]:
    """Recompute metrics from archived records, using the current quote only as an input."""
    fields = AnnualFinancial.__dataclass_fields__
    records = [
        AnnualFinancial(**{key: value for key, value in row.items() if key in fields})
        for row in snapshot.get("records", [])
        if isinstance(row, dict)
    ]
    if not records:
        raise ValueError("财务冷备中没有可计算的年度记录")
    metrics = build_long_term_metrics(records, current_price=current_price)
    latest = max(records, key=lambda row: row.fiscal_year)
    return {
        "ticker": latest.ticker,
        "latest_fiscal_year": latest.fiscal_year,
        "currency": latest.currency,
        "latest_fcf": latest.fcf,
        "latest_fcf_per_share": latest.fcf_per_share,
        "current_price": current_price,
        "history_years_available": metrics.get("history_years_available"),
        "data_quality": metrics.get("data_quality"),
        "source": latest.source,
        "fetched_at_utc": snapshot.get("fetched_at_utc"),
        "metrics": metrics,
    }
