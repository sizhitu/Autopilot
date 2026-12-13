from pathlib import Path


def test_volume_profile_legend_explains_all_visual_encodings():
    source = (Path(__file__).resolve().parents[1] / "frontend" / "index.html").read_text(encoding="utf-8")
    assert "'>低密度</span>'" in source
    assert "'>高密度</span>'" in source
    assert "'>POC 核心</span>'" in source
    assert "'>价值区间</span>'" in source
    assert "'>现价</span>'" in source


def test_volume_profile_poc_and_price_levels_have_distinct_visual_hierarchy():
    source = (Path(__file__).resolve().parents[1] / "frontend" / "index.html").read_text(encoding="utf-8")
    assert "const opacity = isPoc ? 1 : 0.48 + ratio * 0.44;" in source
    assert 'stroke="#fff0a6" stroke-width="1" stroke-opacity=".95"' in source
    assert 'stroke="#38bdf8" stroke-width="2" stroke-dasharray="6 3"' in source
    assert 'stroke="var(--text)" stroke-width="1.4"' in source
    assert "color:#d4af37;" in source
    assert "color:#38bdf8;" in source
