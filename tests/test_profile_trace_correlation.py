"""Privacy-safe request correlation for Profile provider timing."""
import ast
import os
from pathlib import Path

import trading_tool.data_fetcher as data_fetcher


ROOT = Path(__file__).resolve().parents[1]


def test_profile_trace_id_is_attached_to_provider_timing(monkeypatch, capsys):
    monkeypatch.setenv("API_PERF_LOGGING", "1")
    token = data_fetcher.set_profile_trace_id("a1b2c3d4")
    try:
        data_fetcher._log_data_stage("fixture_provider", 0.0, outcome="ok")
    finally:
        data_fetcher.reset_profile_trace_id(token)

    output = capsys.readouterr().out
    assert "stage=fixture_provider" in output
    assert "trace_id=a1b2c3d4" in output
    assert "symbol=" not in output
    assert "user_id=" not in output


def test_profile_route_uses_random_trace_id_and_shares_it_with_thread():
    source = (ROOT / "trading_tool" / "web_app.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    route = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "get_profile"
    )
    body = ast.get_source_segment(source, route)
    assert "secrets.token_hex(4)" in body
    assert "set_profile_trace_id(trace_id)" in body
    assert "asyncio.to_thread(_load_profile_metadata)" in body
    assert "reset_profile_trace_id(trace_token)" in body
    assert body.count("trace_id=trace_id") == 4
    assert "asyncio.gather" not in body


def test_trace_id_helper_is_opt_in_and_does_not_log_request_data():
    source = (ROOT / "trading_tool" / "data_fetcher.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    helper = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_log_data_stage"
    )
    body = ast.get_source_segment(source, helper)
    assert 'os.getenv("API_PERF_LOGGING")' in body
    assert "_PROFILE_TRACE_ID.get()" in body
    for forbidden in ("symbol=", "user_id=", "request.url", "request.body", "token="):
        assert forbidden not in body
