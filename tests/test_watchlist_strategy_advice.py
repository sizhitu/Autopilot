from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_watchlist_exposes_the_same_strategy_inputs_used_by_analysis_page():
    watchlist = (ROOT / "trading_tool/watchlist.py").read_text(encoding="utf-8")
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")

    # The watchlist reuses its existing strategy analysis; no second quote/strategy request is added.
    assert "result = strategy.analyze(df, include_fib_history=False)" in watchlist
    assert "status.strategy_signal = nt_signal" in watchlist
    assert "status.strategy_action = str(result.action or \"\")" in watchlist
    assert "dict(result.layers_consistent)" in watchlist
    assert "status.strategy_nine_turn = dict(nt)" in watchlist

    # All fields survive the StockStatus serializer and are available to the board renderer.
    for field in ("strategy_signal", "strategy_action", "strategy_layers", "strategy_nine_turn"):
        assert f"'{field}':" in watchlist
        assert f"s.{field}" in html

    # Dashboard and analysis detail both call the same final-decision function with matching inputs.
    assert "synthesizeDecision(actionText, s.strategy_signal, s.strategy_action, s.strategy_layers, actStr, s.strategy_nine_turn)" in html
    assert "synthesizeDecision(boardAct, data.signal, data.action, data.layers, boardMeta.strength, nineTurn)" in html

    # Original board action and 1–5 strength remain visible and unchanged.
    assert "const actionText = s.action || s.signal || '观望';" in html
    assert "const actStr = Number(s.action_strength || 0);" in html
    assert "const strengthHtml = (actionText !== '观望' && actStr >= 1)" in html
    assert "最终：${strategyLabel}" in html


def test_legacy_watchlist_cache_is_recomputed_until_strategy_advice_exists():
    watchlist = (ROOT / "trading_tool/watchlist.py").read_text(encoding="utf-8")
    assert 'str(cached_row.get("strategy_signal") or "").strip()' in watchlist
    assert '"strategy_signal")' in watchlist[watchlist.index("def _row_richness"):watchlist.index("def _row_fresher")]
