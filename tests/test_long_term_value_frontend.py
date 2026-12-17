from pathlib import Path


def test_long_term_value_panel_is_loaded_outside_quote_request_path():
    html = Path("frontend/index.html").read_text(encoding="utf-8")
    assert 'id="longTermValueCard"' in html
    assert 'id="ltvForecastValue"' in html
    assert 'id="ltvRiskValue"' in html
    assert 'id="ltvRiskDetails"' in html
    assert 'id="ltvRiskBreakdown"' in html
    assert "近两年现金流：" in html
    assert 'id="ltvDataQuality"' not in html
    assert "字段完整度：" not in html
    assert "过去5年每股自由现金流复合年增长率：" in html
    assert "未来5年每股自由现金流复合年增长率" in html
    assert "FCF CAGR" not in html
    assert "当前市值与自由现金流之比：" in html
    assert "loadLongTermValue(symbol, json.meta && json.meta.last_close, !!json.stale);" in html
    assert "api('/api/long-term-value/'" in html
    assert "长期价值数据独立读取，不等待其返回" in html


def test_risk_breakdown_is_compact_and_shows_scenarios():
    html = Path("frontend/index.html").read_text(encoding="utf-8")
    assert "current_p_to_fcf" in html
    assert "annualized_return" in html
    assert "期末估值假设：当前倍数的 75% / 100% / 125%" in html
    assert "0.5 × 下行偏差" not in html
    assert "该惩罚系数为简化启发式" not in html
    assert "风险调整方式：" not in html


def test_long_term_value_metrics_use_distinct_semantic_colors():
    html = Path("frontend/index.html").read_text(encoding="utf-8")
    assert ".ltv-growth-positive { color: #34B887; }" in html
    assert ".ltv-return-positive { color: #65A9E8; }" in html
    assert ".ltv-negative { color: #E07A72; }" in html
    assert 'class="ltv-metric-value ltv-neutral"' in html
    assert "_setLtvMetricTone(forecastValueEl, forecast, 'value', 'ltv-growth-positive');" in html
    assert "_setLtvMetricTone(riskValueEl, risk, 'risk_adjusted_annual_return', 'ltv-return-positive');" in html
