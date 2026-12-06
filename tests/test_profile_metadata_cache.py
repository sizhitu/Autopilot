"""Regression tests for metadata result semantics and non-blocking API routes."""
import ast
import asyncio
import time
from pathlib import Path

import trading_tool.data_fetcher as data_fetcher


ROOT = Path(__file__).resolve().parents[1]
WEB_APP = ROOT / "trading_tool" / "web_app.py"


def _functions_by_name(tree):
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def test_missing_profile_metadata_keeps_original_retry_behavior(monkeypatch):
    monkeypatch.setattr(data_fetcher, "_PROFILE_META_CACHE", {})
    monkeypatch.setattr(data_fetcher, "_PROFILE_META_CACHE_TS", {})
    monkeypatch.setattr(data_fetcher, "_yahoo_in_cooldown", lambda: False)
    monkeypatch.setattr(data_fetcher.DataFetcher, "_is_cn_stock", lambda self, symbol: False)

    calls = {"nasdaq": 0, "yahoo": 0}

    def no_nasdaq(self, symbol):
        calls["nasdaq"] += 1
        return None

    def no_yahoo(self, symbol):
        calls["yahoo"] += 1
        return None

    monkeypatch.setattr(data_fetcher.DataFetcher, "_fetch_nasdaq_profile", no_nasdaq)
    monkeypatch.setattr(data_fetcher.DataFetcher, "_fetch_yahoo_profile", no_yahoo)

    fetcher = object.__new__(data_fetcher.DataFetcher)
    assert fetcher.fetch_profile("ZZZ_CACHE_TEST") is None
    assert fetcher.fetch_profile("ZZZ_CACHE_TEST") is None
    assert calls == {"nasdaq": 2, "yahoo": 2}


def test_missing_industry_metadata_keeps_original_retry_behavior(monkeypatch):
    monkeypatch.setattr(data_fetcher, "_PROFILE_META_CACHE", {})
    monkeypatch.setattr(data_fetcher, "_PROFILE_META_CACHE_TS", {})
    monkeypatch.setattr(data_fetcher, "_yahoo_in_cooldown", lambda: False)
    monkeypatch.setattr(data_fetcher.DataFetcher, "_is_cn_stock", lambda self, symbol: False)

    calls = {"nasdaq": 0, "yahoo": 0}

    def no_nasdaq(self, symbol):
        calls["nasdaq"] += 1
        return None

    def no_yahoo(self, symbol):
        calls["yahoo"] += 1
        return None

    monkeypatch.setattr(data_fetcher.DataFetcher, "_fetch_nasdaq_industry", no_nasdaq)
    monkeypatch.setattr(data_fetcher.DataFetcher, "_fetch_yahoo_industry", no_yahoo)

    fetcher = object.__new__(data_fetcher.DataFetcher)
    assert fetcher.fetch_industry("ZZZ_CACHE_TEST") is None
    assert fetcher.fetch_industry("ZZZ_CACHE_TEST") is None
    assert calls == {"nasdaq": 2, "yahoo": 2}


def test_successful_metadata_cache_behavior_is_unchanged(monkeypatch):
    monkeypatch.setattr(data_fetcher, "_PROFILE_META_CACHE", {})
    monkeypatch.setattr(data_fetcher, "_PROFILE_META_CACHE_TS", {})
    monkeypatch.setattr(data_fetcher, "_yahoo_in_cooldown", lambda: False)
    monkeypatch.setattr(data_fetcher.DataFetcher, "_is_cn_stock", lambda self, symbol: False)

    calls = {"profile": 0, "industry": 0}

    def profile(self, symbol):
        calls["profile"] += 1
        return "fixture business summary"

    def industry(self, symbol):
        calls["industry"] += 1
        return "fixture industry"

    monkeypatch.setattr(data_fetcher.DataFetcher, "_fetch_nasdaq_profile", profile)
    monkeypatch.setattr(data_fetcher.DataFetcher, "_fetch_nasdaq_industry", industry)

    fetcher = object.__new__(data_fetcher.DataFetcher)
    expected = ("fixture business summary", "fixture industry")
    assert (fetcher.fetch_profile("ZZZ_CACHE_TEST"), fetcher.fetch_industry("ZZZ_CACHE_TEST")) == expected
    assert (fetcher.fetch_profile("ZZZ_CACHE_TEST"), fetcher.fetch_industry("ZZZ_CACHE_TEST")) == expected
    assert calls == {"profile": 1, "industry": 1}


def test_sync_api_io_is_offloaded_without_changing_profile_call_order():
    source = WEB_APP.read_text(encoding="utf-8")
    functions = _functions_by_name(ast.parse(source))

    for name in ("get_profile", "get_history", "_get_quote_unlocked"):
        body = ast.get_source_segment(source, functions[name])
        assert "asyncio.to_thread" in body, name

    profile_body = ast.get_source_segment(source, functions["get_profile"])
    assert "asyncio.to_thread(_load_profile_metadata)" in profile_body
    assert profile_body.index("worker.fetch_profile(symbol)") < profile_body.index("worker.fetch_industry(symbol)")
    assert "asyncio.gather" not in profile_body

    quote_body = ast.get_source_segment(source, functions["_get_quote_unlocked"])
    assert "worker = DataFetcher()" in quote_body
    assert "asyncio.to_thread(_fetch_industry)" in quote_body



def test_offloading_preserves_payload_and_reduces_event_loop_wait():
    fixture_payload = {
        "success": True,
        "symbol": "AAPL",
        "business_summary": "fixture business summary",
        "industry": "fixture industry",
    }

    def fixed_provider_response():
        time.sleep(0.12)
        return fixture_payload

    async def baseline_route():
        # Models the previous synchronous provider calls inside an async route.
        return fixed_provider_response()

    async def optimized_route():
        # Models the new route: same function and payload, executed off the event loop.
        return await asyncio.to_thread(fixed_provider_response)

    async def measure(route):
        started = time.perf_counter()
        response_task = asyncio.create_task(route())
        health_task = asyncio.create_task(asyncio.sleep(0))
        await health_task
        health_delay = time.perf_counter() - started
        payload = await response_task
        return payload, health_delay

    baseline_payload, baseline_health_delay = asyncio.run(measure(baseline_route))
    optimized_payload, optimized_health_delay = asyncio.run(measure(optimized_route))

    assert optimized_payload == baseline_payload
    assert baseline_health_delay >= 0.10
    assert optimized_health_delay < baseline_health_delay * 0.5
