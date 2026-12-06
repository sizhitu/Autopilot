"""Regression checks for API timing telemetry and watchlist mutation routes."""
import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WEB_APP = ROOT / "trading_tool" / "web_app.py"


def _functions_by_name(tree):
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def test_watchlist_mutation_routes_receive_fastapi_request():
    tree = ast.parse(WEB_APP.read_text(encoding="utf-8"))
    functions = _functions_by_name(tree)

    for name in ("watchlist_reorder", "watchlist_note"):
        args = functions[name].args
        names = [arg.arg for arg in args.args]
        assert "request" in names
        request_arg = args.args[names.index("request")]
        assert isinstance(request_arg.annotation, ast.Name)
        assert request_arg.annotation.id == "Request"


def test_api_timing_middleware_is_opt_in_and_uses_route_templates():
    source = WEB_APP.read_text(encoding="utf-8")
    tree = ast.parse(source)
    middleware = _functions_by_name(tree)["api_performance_metrics"]
    middleware_source = ast.get_source_segment(source, middleware)

    assert 'os.getenv("API_PERF_LOGGING")' in middleware_source
    assert "time.perf_counter()" in middleware_source
    assert "print(" in middleware_source
    assert "flush=True" in middleware_source
    assert 'request.scope.get("route")' in middleware_source
    assert "duration_ms" in middleware_source

    # Telemetry must not expose query strings, request headers, tokens, or bodies.
    for forbidden in ("request.url", "request.headers", "request.query_params", "request.body"):
        assert forbidden not in middleware_source


def test_stage_timing_helpers_are_opt_in_and_do_not_log_symbols():
    data_source = (ROOT / "trading_tool" / "data_fetcher.py").read_text(encoding="utf-8")
    data_tree = ast.parse(data_source)
    data_helper = _functions_by_name(data_tree)["_log_data_stage"]
    data_helper_source = ast.get_source_segment(data_source, data_helper)

    web_source = WEB_APP.read_text(encoding="utf-8")
    web_tree = ast.parse(web_source)
    web_helper = _functions_by_name(web_tree)["_log_api_stage"]
    web_helper_source = ast.get_source_segment(web_source, web_helper)

    for helper_source in (data_helper_source, web_helper_source):
        assert 'os.getenv("API_PERF_LOGGING")' in helper_source
        assert "time.perf_counter()" in helper_source
        assert "print(" in helper_source
        assert "flush=True" in helper_source
        for forbidden in ("symbol=", "req.symbol", "authorization", "request.url", "request.headers", "request.body"):
            assert forbidden not in helper_source

    assert '_log_data_stage("us_yahoo"' in data_source
    assert '_log_data_stage("us_stooq"' in data_source
    assert '_log_data_stage("us_nasdaq"' in data_source
    assert '_log_api_stage("quote", "market_data_fetch"' in web_source
    assert '_log_api_stage("quote", "analysis_calculation"' in web_source
    assert '_log_api_stage("stock_advice", "history_fetch_300"' in web_source



def test_strategy_substage_telemetry_is_opt_in_and_covers_expensive_calculations():
    source = (ROOT / "trading_tool" / "strategy_engine.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    helper = _functions_by_name(tree)["_strategy_perf_call"]
    helper_source = ast.get_source_segment(source, helper)
    assert 'os.getenv("API_PERF_LOGGING")' in helper_source
    assert "time.perf_counter()" in helper_source
    assert "strategy_stage stage=" in helper_source
    assert "flush=True" in helper_source
    for forbidden in ("symbol=", "req.symbol", "authorization", "request.url", "request.body"):
        assert forbidden not in helper_source

    for stage in (
        "fibonacci_bullish", "fibonacci_bearish", "nine_turn",
        "volume_price_divergence", "volume_convergence", "price_triangle",
        "fibonacci_signal_history", "fibonacci_swing_detection",
    ):
        assert f'"{stage}"' in source
    assert "stage=fibonacci_history_breakdown" in source


def test_history_and_watchlist_worker_queue_wait_are_instrumented():
    source = WEB_APP.read_text(encoding="utf-8")
    assert '"watchlist", "user_list_worker_queue_wait"' in source
    assert '"history", "worker_queue_wait"' in source

    watchlist_store = (ROOT / "trading_tool" / "watchlist_store.py").read_text(encoding="utf-8")
    assert "component=watchlist stage=" in watchlist_store
    assert '"client_init"' in watchlist_store
    assert '"supabase_read"' in watchlist_store

    history_store = (ROOT / "trading_tool" / "analysis_store.py").read_text(encoding="utf-8")
    assert '"client_init"' in history_store


def test_quote_response_stages_are_timed_separately():
    source = WEB_APP.read_text(encoding="utf-8")
    for stage in (
        "strategy_analyze", "nine_turn_display", "extra_metrics",
        "chart_serialization", "response_volume_convergence",
        "result_serialization", "response_json_conversion",
    ):
        assert f'_log_api_stage("quote", "{stage}"' in source



def test_profile_history_and_persistence_stages_are_instrumented():
    source = WEB_APP.read_text(encoding="utf-8")
    expected = (
        '_log_api_stage("profile", "business_summary_provider"',
        '_log_api_stage("profile", "industry_provider"',
        '_log_api_stage("profile", "worker_queue_wait"',
        '_log_api_stage("profile", "metadata_total"',
        '_log_api_stage("history", "analysis_history_read"',
        '_log_api_stage("quote", "quote_cache_read"',
        '_log_api_stage("quote", "daily_bars_cache_write"',
        '_log_api_stage("quote", "action_log_read"',
        '_log_api_stage("quote", "quote_cache_write"',
        '_log_api_stage("quote", "analysis_history_write"',
        '_log_api_stage("stock_advice", "short_interest_lookup"',
        '_log_api_stage("stock_advice", "volume_fallback_calculation"',
        '_log_api_stage("stock_advice", "advice_snapshot_write"',
        '_log_api_stage("stock_advice", "advice_timeline_read"',
    )
    for marker in expected:
        assert marker in source

def test_cache_backend_io_telemetry_is_sanitized_and_stage_specific():
    source = (ROOT / "trading_tool" / "cache.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    helper = _functions_by_name(tree)["_log_cache_io_stage"]
    helper_source = ast.get_source_segment(source, helper)
    assert "cache_io component=cache" in helper_source
    assert 'os.getenv("API_PERF_LOGGING")' in helper_source
    assert "time.perf_counter()" in helper_source
    assert "flush=True" in helper_source
    for forbidden in ("key=", "symbol=", "authorization", "request.url", "request.body", "token="):
        assert forbidden not in helper_source

    for marker in (
        '"remote_request"', '"response_decode"', '"client_init"',
        '"database_query"', '"database_upsert"', '"fallback_request"',
    ):
        assert marker in source



def test_quote_strategy_analysis_runs_off_event_loop_with_single_worker_slot():
    source = WEB_APP.read_text(encoding="utf-8")
    tree = ast.parse(source)
    functions = _functions_by_name(tree)
    worker = functions["_run_quote_strategy_analysis"]
    worker_source = ast.get_source_segment(source, worker)
    quote = functions["_get_quote_unlocked"]
    quote_source = ast.get_source_segment(source, quote)

    assert "_QUOTE_STRATEGY_ANALYSIS_SEM.acquire()" in worker_source
    assert "_QUOTE_STRATEGY_ANALYSIS_SEM.release()" in worker_source
    assert '_log_api_stage("quote", "strategy_worker_wait"' in worker_source
    assert "await asyncio.to_thread(" in quote_source
    assert "_run_quote_strategy_analysis" in quote_source
    assert "result = strategy.analyze(df)" not in quote_source


def test_profile_provider_requests_have_sanitized_stage_timing():
    source = (ROOT / "trading_tool" / "data_fetcher.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    helper = _functions_by_name(tree)["_timed_data_request"]
    helper_source = ast.get_source_segment(source, helper)

    assert "session.get(*args, **kwargs)" in helper_source
    assert "_log_data_stage(stage, started, outcome=outcome)" in helper_source
    assert "time.perf_counter()" in helper_source
    for forbidden in ("symbol=", "url=", "params=", "request.url", "request.body", "token="):
        assert forbidden not in helper_source

    for stage in (
        "profile_eastmoney_request", "profile_yahoo_request",
        "profile_nasdaq_company_profile_request", "profile_nasdaq_quote_info_request",
        "industry_eastmoney_request", "industry_nasdaq_summary_request",
        "industry_yahoo_request",
    ):
        assert f'"{stage}"' in source
