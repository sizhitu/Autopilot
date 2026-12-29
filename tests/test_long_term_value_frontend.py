from pathlib import Path


def test_unsupported_long_term_value_panel_is_not_shown_or_requested():
    html = Path("frontend/index.html").read_text(encoding="utf-8")
    assert 'id="longTermValueCard"' not in html
    assert "loadLongTermValue" not in html
    assert "/api/long-term-value/" not in html
