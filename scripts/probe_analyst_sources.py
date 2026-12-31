#!/usr/bin/env python3
"""Non-blocking connectivity probe for the two approved analyst-target sources.

This runs in GitHub Actions to distinguish provider-wide failures from Render
network/egress-specific failures. It never prints cookie or crumb values.
"""
import re
import sys
import time
from pathlib import Path
import requests
import httpx
from html.parser import HTMLParser


UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class ConsentParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        if tag.lower() == "input":
            fields = dict(attrs)
            if fields.get("name") in ("csrfToken", "sessionId"):
                self.fields[fields["name"]] = fields.get("value", "")


def probe(label, fn):
    started = time.perf_counter()
    try:
        result = fn()
        print(f"{label}: {result} elapsed_ms={(time.perf_counter()-started)*1000:.0f}")
    except Exception as exc:
        print(f"{label}: error={type(exc).__name__} elapsed_ms={(time.perf_counter()-started)*1000:.0f}")


def main():
    # Nasdaq endpoint
    def nasdaq():
        session = requests.Session()
        response = session.get(
            "https://api.nasdaq.com/api/analyst/asts/targetprice",
            headers={
                "User-Agent": UA,
                "Accept": "application/json, text/plain, */*",
                "Origin": "https://www.nasdaq.com",
                "Referer": "https://www.nasdaq.com/market-activity/stocks/asts/analyst-target-price",
            },
            timeout=(3.05, 12),
        )
        target = None
        if response.status_code == 200:
            data = (response.json() or {}).get("data") or {}
            target = ((data.get("consensusOverview") or {}).get("priceTarget"))
        return f"status={response.status_code} has_consensus_target={target is not None}"
    probe("nasdaq_api", nasdaq)

    # Same publisher, alternate public analyst-research page host.
    def nasdaq_page():
        response = requests.get(
            "https://www.nasdaq.com/market-activity/stocks/asts/analyst-research",
            headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*",
                     "Referer": "https://www.nasdaq.com/"},
            timeout=(3.05, 12),
        )
        body = response.text or ""
        has_target_markers = any(token in body.lower() for token in
                                 ("consensusoverview", "pricetarget", "analyst-target-price"))
        return f"status={response.status_code} bytes={len(body)} target_markers={has_target_markers}"
    probe("nasdaq_analyst_page", nasdaq_page)

    def nasdaq_http2():
        with httpx.Client(http2=True, follow_redirects=True, timeout=httpx.Timeout(12.0, connect=3.05)) as client:
            response = client.get(
                "https://api.nasdaq.com/api/analyst/ASTS/targetprice",
                headers={"User-Agent": UA, "Accept": "application/json, text/plain, */*",
                         "Origin": "https://www.nasdaq.com",
                         "Referer": "https://www.nasdaq.com/market-activity/stocks/asts/analyst-target-price"},
            )
        target = None
        if response.status_code == 200:
            target = (((response.json().get("data") or {}).get("consensusOverview") or {}).get("priceTarget"))
        return f"status={response.status_code} http_version={response.http_version} has_target={target is not None}"
    probe("nasdaq_http2", nasdaq_http2)

    # Yahoo Basic cookie + query1 crumb + quoteSummary
    basic_session = requests.Session()
    basic_headers = {"User-Agent": UA, "Accept": "application/json, text/plain, */*"}
    def yahoo_basic():
        bootstrap = basic_session.get("https://fc.yahoo.com", headers=basic_headers,
                                      timeout=(3.05, 8), allow_redirects=True)
        crumb = basic_session.get("https://query1.finance.yahoo.com/v1/test/getcrumb",
                                  headers=basic_headers, timeout=(3.05, 8))
        valid = crumb.status_code == 200 and bool(crumb.text.strip()) and "<html" not in crumb.text.lower()
        summary_status = None
        has_target = False
        if valid:
            summary = basic_session.get(
                "https://query1.finance.yahoo.com/v10/finance/quoteSummary/ASTS",
                params={"modules": "financialData", "crumb": crumb.text.strip()},
                headers=basic_headers, timeout=(3.05, 10),
            )
            summary_status = summary.status_code
            if summary.status_code == 200:
                result = ((summary.json().get("quoteSummary") or {}).get("result") or [])
                has_target = bool(result and (result[0].get("financialData") or {}).get("targetMeanPrice"))
        return (f"bootstrap={bootstrap.status_code} cookie_count={len(basic_session.cookies)} "
                f"crumb={crumb.status_code} crumb_valid={valid} "
                f"summary={summary_status} has_target={has_target}")
    probe("yahoo_basic", yahoo_basic)

    # Yahoo CSRF consent fallback
    csrf_session = requests.Session()
    html_headers = {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
    def yahoo_csrf():
        consent = csrf_session.get("https://guce.yahoo.com/consent", headers=html_headers,
                                   timeout=(3.05, 10), allow_redirects=True)
        parser = ConsentParser()
        parser.feed(consent.text or "")
        token = parser.fields.get("csrfToken")
        sid = parser.fields.get("sessionId")
        if consent.status_code != 200 or not token or not sid:
            return f"consent={consent.status_code} token_present={bool(token)} session_present={bool(sid)}"
        data = {"agree": ["agree", "agree"], "consentUUID": "default",
                "sessionId": sid, "csrfToken": token,
                "originalDoneUrl": "https://finance.yahoo.com/", "namespace": "yahoo"}
        posted = csrf_session.post("https://consent.yahoo.com/v2/collectConsent",
                                   params={"sessionId": sid}, data=data,
                                   headers={**html_headers, "Referer": consent.url},
                                   timeout=(3.05, 10), allow_redirects=True)
        copied = csrf_session.get("https://guce.yahoo.com/copyConsent", params=data,
                                  headers=html_headers, timeout=(3.05, 10),
                                  allow_redirects=True)
        crumb = csrf_session.get("https://query2.finance.yahoo.com/v1/test/getcrumb",
                                 headers=basic_headers, timeout=(3.05, 8),
                                 allow_redirects=True)
        valid = crumb.status_code == 200 and bool(crumb.text.strip()) and "<html" not in crumb.text.lower()
        summary_status = None
        has_target = False
        if valid:
            summary = csrf_session.get(
                "https://query2.finance.yahoo.com/v10/finance/quoteSummary/ASTS",
                params={"modules": "financialData", "crumb": crumb.text.strip()},
                headers=basic_headers, timeout=(3.05, 10),
            )
            summary_status = summary.status_code
            if summary.status_code == 200:
                result = ((summary.json().get("quoteSummary") or {}).get("result") or [])
                has_target = bool(result and (result[0].get("financialData") or {}).get("targetMeanPrice"))
        return (f"consent={consent.status_code} post={posted.status_code} copy={copied.status_code} "
                f"crumb={crumb.status_code} crumb_valid={valid} "
                f"summary={summary_status} has_target={has_target}")
    probe("yahoo_csrf", yahoo_csrf)

    # Trigger one real, unauthenticated default-watchlist refresh on Render.
    # This exercises the deployed code and records source-stage logs there.
    def render_watchlist():
        response = requests.get(
            "https://autopilot-598c.onrender.com/api/watchlist",
            params={"refresh": "true", "hard": "true"},
            headers={"User-Agent": UA, "Accept": "application/json"},
            timeout=(5, 90),
        )
        payload = response.json() if response.status_code == 200 else {}
        # The API uses stale-while-revalidate: poll until the background refresh finishes.
        deadline = time.time() + 55
        while payload.get("computing") and time.time() < deadline:
            time.sleep(3)
            poll = requests.get(
                "https://autopilot-598c.onrender.com/api/watchlist",
                headers={"User-Agent": UA, "Accept": "application/json"},
                timeout=(5, 20),
            )
            if poll.status_code == 200:
                payload = poll.json()
        stocks = payload.get("stocks") or []
        rows = []
        for row in stocks:
            if isinstance(row, dict):
                symbol = row.get("code") or row.get("symbol")
                if symbol in ("ASTS", "PLTR", "OUST", "FLY", "HIMS", "TSLA", "NVDA", "SPCX"):
                    target = row.get("analyst_target")
                    rows.append(f"{symbol}:target={target if target is not None else 'missing'}")
        return f"post_deploy status={response.status_code} computing={payload.get('computing')} stock_count={len(stocks)} " + " ".join(rows)
    probe("render_live_watchlist_refresh", render_watchlist)

    # Run the production DataFetcher path against the five user-priority tickers
    # from the GitHub runner. This complements the real Render watchlist check.
    def production_fetcher_five():
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "trading_tool"))
        from data_fetcher import DataFetcher, invalidate_analyst_target_cache
        fetcher = DataFetcher()
        rows = []
        for symbol in ("ASTS", "PLTR", "OUST", "FLY", "HIMS"):
            invalidate_analyst_target_cache(symbol)
            value = fetcher.fetch_analyst_mean_target(symbol)
            rows.append(f"{symbol}={value if value is not None else 'missing'}")
        return " ".join(rows)
    probe("production_fetcher_priority_five", production_fetcher_five)


if __name__ == "__main__":
    main()
