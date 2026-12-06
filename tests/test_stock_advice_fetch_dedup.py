"""Static regression tests for avoiding redundant stock-advice history fetches."""

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_stock_advice_only_fetches_alignment_prices_when_short_history_exists():
    source = (ROOT / "trading_tool" / "web_app.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    route = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "stock_position_advice"
    )

    guards = [
        node for node in ast.walk(route)
        if isinstance(node, ast.If) and ast.unparse(node.test) == "short_history"
    ]
    assert len(guards) == 1
    guarded_source = ast.unparse(guards[0])
    assert "df_hist_for_advice = await asyncio.to_thread(_fetch_for_advice, sym)" in guarded_source


def test_stock_advice_reuses_alignment_prices_for_volume_fallback():
    source = (ROOT / "trading_tool" / "web_app.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    route = next(
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "stock_position_advice"
    )

    guards = [
        node for node in ast.walk(route)
        if isinstance(node, ast.If) and ast.unparse(node.test) == "need_volume_reference"
    ]
    assert len(guards) == 1
    guarded_source = ast.unparse(guards[0])
    assert "df = df_hist_for_advice" in guarded_source
    assert "if df is None" in guarded_source
    assert "df = await asyncio.to_thread(_fetch_for_advice, sym)" in guarded_source
