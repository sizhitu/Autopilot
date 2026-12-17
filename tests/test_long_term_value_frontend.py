from pathlib import Path


def test_long_term_value_panel_is_loaded_outside_quote_request_path():
    html = Path("frontend/index.html").read_text(encoding="utf-8")
    assert 'id="longTermValueCard"' in html
    assert 'id="ltvForecastValue"' in html
    assert 'id="ltvRiskValue"' in html
    assert "loadLongTermValue(symbol, json.meta && json.meta.last_close, !!json.stale);" in html
    assert "api('/api/long-term-value/'" in html
    assert "长期价值数据独立读取，不等待其返回" in html
