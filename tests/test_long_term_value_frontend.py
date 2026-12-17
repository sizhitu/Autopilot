from pathlib import Path


def test_long_term_value_panel_is_loaded_outside_quote_request_path():
    html = Path("frontend/index.html").read_text(encoding="utf-8")
    assert 'id="longTermValueCard"' in html
    assert 'id="ltvForecastValue"' in html
    assert 'id="ltvRiskValue"' in html
    assert 'id="ltvRiskDetails"' in html
    assert 'id="ltvRiskBreakdown"' in html
    assert "近两年现金流：" in html
    assert "loadLongTermValue(symbol, json.meta && json.meta.last_close, !!json.stale);" in html
    assert "api('/api/long-term-value/'" in html
    assert "长期价值数据独立读取，不等待其返回" in html


def test_risk_breakdown_exposes_multiple_scenarios_and_penalty_method():
    html = Path("frontend/index.html").read_text(encoding="utf-8")
    assert "current_p_to_fcf" in html
    assert "annualized_return" in html
    assert "0.5 × 下行偏差" in html
    assert "75% / 100% / 125%" in html
