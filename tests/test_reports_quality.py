from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "trading_tool"))

import reports


def _item(code: str, name: str, industry: str = "", business_summary: str = "") -> dict:
    return {
        "code": code,
        "symbol": code,
        "name": name,
        "industry": industry,
        "business_summary": business_summary,
        "bucket": "down",
        "valuation": "估值位置",
        "timing": "上涨九转·卖点",
        "trend_filter": "震荡整理",
        "action": "关注卖出",
    }


def test_yili_uses_dairy_context_even_if_provider_industry_is_wrong():
    thesis = reports._structural_thesis(
        "互联网广告", "乳制品企业，主营乳品生产和销售", "伊利股份", "600887"
    )
    combined = " ".join(thesis)
    assert "乳制品" in combined
    assert "原奶成本" in combined
    assert "广告加载率" not in combined
    assert "流量入口" not in combined


def test_berkshire_uses_capital_allocation_and_insurance_context():
    thesis = reports._structural_thesis("相关行业", "", "伯克希尔", "BRK-B")
    combined = " ".join(thesis)
    assert "资本配置" in combined
    assert "浮存金" in combined
    assert "保险" in combined


def test_unknown_company_fails_closed_instead_of_using_generic_sector_story():
    thesis = reports._structural_thesis("", "", "Unknown Co", "UNKNOWN")
    assert "基本面资料不足" in thesis[0]
    assert "不推断" in thesis[1]


def test_fallback_report_sections_pass_quality_gate_for_known_companies():
    samples = [
        _item("FCX", "Freeport-McMoRan", "铜矿与金属矿业", "国际金属矿业公司"),
        _item("600887", "伊利股份", "互联网广告", "乳制品企业"),
        _item("BRK-B", "伯克希尔", "相关行业", ""),
    ]
    for item in samples:
        html = reports._fallback_deep(item)
        valid, reason = reports._validate_deep_html(html, [item])
        assert valid, (item["code"], reason)
        assert "…" not in html
        assert "..." not in html


def test_yili_cross_industry_ai_output_is_rejected():
    item = _item("600887", "伊利股份", "乳制品", "乳制品企业")
    bad_html = (
        "<h3>600887 伊利股份</h3><ul>"
        "<li>平台价值取决于流量入口与变现闭环。</li>"
        "<li>质地看用户时长和广告加载率。</li></ul>"
    )
    valid, reason = reports._validate_deep_html(bad_html, [item])
    assert not valid
    assert reason == "cross_industry_contamination"


def test_berkshire_generic_template_is_rejected():
    item = _item("BRK-B", "伯克希尔", "多元化控股与保险", "")
    bad_html = "<h3>BRK-B 伯克希尔</h3><ul><li>相关行业需求与供给瓶颈。</li></ul>"
    valid, reason = reports._validate_deep_html(bad_html, [item])
    assert not valid
    assert reason in ("placeholder", "missing_business_specific_content")


def test_truncated_or_placeholder_output_is_rejected():
    item = _item("FCX", "Freeport-McMoRan", "铜矿与金属矿业", "矿业公司")
    for bad_html in (
        "<h3>FCX</h3><p>业务画像：……</p>",
        "<h3>FCX</h3><p>矿山供给仍然受限…</p>",
        "<h3>FCX</h3><p>相关行业供需。</p>",
    ):
        valid, _ = reports._validate_deep_html(bad_html, [item])
        assert not valid


def test_conflicting_company_fields_only_pass_when_explicitly_downgraded():
    item = _item("UNKNOWN", "Unknown Co", "互联网广告", "乳制品企业")
    safe_html = reports._fallback_deep(item)
    valid, reason = reports._validate_deep_html(safe_html, [item])
    assert valid, reason



def test_ai_output_is_retried_once_after_quality_failure(monkeypatch):
    item = _item("600887", "伊利股份", "乳制品", "乳制品企业")
    bad = (
        "<h3>600887 伊利股份</h3><ul>"
        "<li>平台价值取决于流量入口与变现闭环。</li></ul>"
    )
    good = reports._fallback_deep(item)
    calls = []

    def fake_chat(system, user, max_tokens=3500, temperature=0.3):
        calls.append((user, temperature))
        return bad if len(calls) == 1 else good

    monkeypatch.setattr(reports.ai_client, "chat", fake_chat)
    classified = {"focus": [item]}
    result = reports._generate_validated_ai_html("system", "user", classified)
    assert result == good
    assert len(calls) == 2
    assert calls[1][1] == 0.2
    assert "质量校验" in calls[1][0]


def test_ai_output_falls_back_after_second_quality_failure(monkeypatch):
    item = _item("600887", "伊利股份", "乳制品", "乳制品企业")
    bad = "<h3>600887 伊利股份</h3><p>平台流量入口和广告加载率。</p>"
    calls = []

    def fake_chat(system, user, max_tokens=3500, temperature=0.3):
        calls.append(user)
        return bad

    monkeypatch.setattr(reports.ai_client, "chat", fake_chat)
    result = reports._generate_validated_ai_html("system", "user", {"focus": [item]})
    assert result == ""
    assert len(calls) == 2


def test_company_profile_is_not_cut_off_with_an_ellipsis():
    item = _item("SCCO", "Southern Copper", "铜矿与金属矿业", "铜矿业务。" * 80)
    html = reports._fallback_deep(item)
    assert item["business_summary"] in html
    assert "…" not in html


def test_falsification_conditions_are_business_specific():
    mining = reports._falsification_condition("mining")
    dairy = reports._falsification_condition("dairy")
    berkshire = reports._falsification_condition("conglomerate")
    assert "铜" in mining and "矿山" in mining
    assert "原奶" in dairy and "渠道库存" in dairy
    assert "承保纪律" in berkshire and "浮存金" in berkshire
    assert mining != dairy != berkshire



def test_generic_falsification_sentence_is_rejected_even_when_other_sections_are_valid():
    item = _item("600887", "伊利股份", "乳制品", "乳制品企业")
    valid_template = reports._fallback_deep(item)
    generic = valid_template.replace(
        reports._falsification_condition("dairy"),
        "若行业资本开支/政策或需求主线被公开数据证伪，原叙事需降权。",
    )
    valid, reason = reports._validate_deep_html(generic, [item])
    assert not valid
    assert reason == "generic_falsification"



def test_ai_prompt_receives_canonical_issuer_context_not_provider_mismatch():
    item = _item("600887", "伊利股份", "互联网广告", "平台流量与广告变现")
    facts = reports._focus_facts(item)
    assert facts["industry"] == "乳制品"
    assert "乳制品企业" in facts["business_summary"]
    assert "平台流量" not in facts["business_summary"]

    classified = {"focus": [item], "up_count": 0, "down_count": 1}
    _, prompt = reports._build_prompts("weekly", "", classified)
    assert '"industry": "乳制品"' in prompt
    assert '"falsification_hint"' in prompt
    assert "原奶成本" in prompt



def test_minimal_safe_fallback_is_itself_a_valid_published_result():
    item = _item("UNKNOWN", "Unknown Co", "", "")
    html = reports._safe_insufficient_deep(item)
    valid, reason = reports._validate_deep_html(html, [item])
    assert valid, reason
    assert "基本面资料不足" in html
    assert "不推断需求与供给约束" in html



def test_exchange_prefixed_china_ticker_resolves_to_same_issuer():
    assert reports._report_symbol_key("SH600887") == "600887"
    assert reports._report_symbol_key("600887.SS") == "600887"
    assert reports._industry_family("unknown", "", "", "SH600887") == "dairy"
