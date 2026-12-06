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
