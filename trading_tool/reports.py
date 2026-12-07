"""
AI 观察报告流水线（周报 / 月报）
================================
定时为「开启看板邮件推送」的用户生成观察邮件：
  - 有自选 → 分析其自选；无自选 → 回退默认看板。
  - 邮件含：彩色看板表格（类似网页）+ 重点标的深度分析（量化事实 + 芒格式质地推演）。
  - 不再附「观望一句话」列表，避免冗长刷屏。
  - **不给买卖建议**；文末固定免责声明。
  - AI 不可用时降级为结构化 HTML。
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import os
import re
from datetime import datetime
import time
from typing import List, Dict, Any, Tuple

import ai_client
import mailer
import user_store
import watchlist_store
import watchlist

logger = logging.getLogger("reports")

MAX_SYMBOLS = int(os.getenv("REPORT_MAX_SYMBOLS", "30"))
MAX_FOCUS = int(os.getenv("REPORT_MAX_FOCUS", "5"))
MIN_FOCUS = int(os.getenv("REPORT_MIN_FOCUS", "3"))

# 邮件配色（与网页看板接近，内联样式兼容多数客户端）
C_BG = "#0f1218"
C_CARD = "#1a1f2b"
C_BORDER = "#2a3344"
C_TEXT = "#e8eaed"
C_DIM = "#8b95a8"
C_GREEN = "#2ecc71"
C_RED = "#e74c3c"
C_ORANGE = "#e67e22"
C_GOLD = "#d4af37"
C_BLUE = "#5b9fd4"
SITE_URL = "https://www.timebricks.bid"


def _report_period_label(period: str = "weekly") -> Tuple[str, str]:
    """返回 (正式期号文案, 短标签)。周报用 ISO 年+周序。"""
    now = datetime.now()
    iso = now.isocalendar()  # year, week, weekday
    y, w = int(iso[0]), int(iso[1])
    if period == "monthly":
        formal = f"{now.year}年{now.month}月月报"
        short = f"{now.year}-{now.month:02d}"
    else:
        formal = f"{y}年第{w}周周报"
        short = f"{y}-W{w:02d}"
    return formal, short



def _norm_symbol_rows(items) -> list:
    """兼容 get_all 的 dict 与 get_items 的 (symbol, name) 元组。"""
    out = []
    seen = set()
    for i in items or []:
        if isinstance(i, (list, tuple)):
            sym = str(i[0] if i else "").strip()
            nm = str(i[1] if len(i) > 1 else "").strip()
        elif isinstance(i, dict):
            sym = str(i.get("symbol") or i.get("code") or "").strip()
            nm = str(i.get("name") or "").strip()
        else:
            continue
        if not sym:
            continue
        key = sym.upper()
        if key in seen:
            continue
        seen.add(key)
        out.append((sym, nm))
        if len(out) >= MAX_SYMBOLS:
            break
    return out


def get_target_symbols(uid: str) -> list:
    """只取该账号自选。读不到时不要用管理员默认清单顶替。"""
    items = []
    if uid:
        try:
            items = watchlist_store.get_items(uid)
        except Exception as e:
            logger.warning("读取自选 get_items 失败 uid=%s: %s", uid, e)
            items = []
        if not items:
            try:
                items = watchlist_store.get_all(uid)
            except Exception as e:
                logger.warning("读取自选 get_all 失败 uid=%s: %s", uid, e)
                items = []
    out = _norm_symbol_rows(items)
    if out:
        logger.info("周报自选 uid=%s count=%s", uid, len(out))
        return out
    logger.warning("周报自选为空 uid=%s，不回退默认看板，避免每周固定伊利/黄金ETF", uid)
    return []


def _bucket(st: dict) -> str:
    action = (st.get("action") or "").strip()
    signal = (st.get("signal") or "").strip()
    timing = (st.get("timing") or "").strip()
    if action in ("关注买入", "阶梯抄底关注", "策略偏多") or signal == "即将上涨关注":
        return "up"
    if "买点" in timing or "下跌九转" in timing:
        return "up"
    if action in ("关注卖出", "阶梯止盈关注", "策略偏空", "减仓观察") or signal == "上涨见顶关注":
        return "down"
    if "卖点" in timing or "上涨九转" in timing:
        return "down"
    return "watch"


def _priority(st: dict) -> tuple:
    timing = st.get("timing") or ""
    complete = 2 if "完成" in timing else (1 if "临近" in timing else 0)
    try:
        chg = abs(float(st.get("change_5d") or 0))
    except Exception:
        chg = 0.0
    return (complete, chg)


_fetcher = None

def _get_fetcher():
    global _fetcher
    if _fetcher is None:
        from data_fetcher import DataFetcher
        _fetcher = DataFetcher()
    return _fetcher


def _resolve_display_name(symbol: str, name: str = "") -> str:
    """周报展示用名称：自选名 → 本地表 → 行情反查；避免只剩代码。"""
    sym = (symbol or "").strip()
    nm = (name or "").strip()
    if nm and nm.upper() != sym.upper() and nm != sym:
        return nm
    # 本地默认看板 / 美股中文表
    try:
        local = watchlist.WATCHLIST.get(sym) or watchlist.WATCHLIST.get(sym.upper())
        if local and str(local).upper() != sym.upper():
            return str(local)
    except Exception:
        pass
    try:
        f = _get_fetcher()
        # A股基金/个股
        if sym.isdigit() or (len(sym) >= 6 and sym[:2].lower() in ("sh", "sz", "bj")):
            hit = f.CN_STOCKS.get(sym) or f.CN_STOCKS.get(sym.lstrip("shszbjSHSZBJ")[-6:] if len(sym) > 6 else sym)
            if hit:
                return hit
            looked = f.lookup_cn_name(sym) or f.lookup_name(sym)
            if looked:
                return looked
        else:
            hit = f.US_STOCKS.get(sym.upper())
            if hit:
                return hit
            looked = f.lookup_us_name(sym) or f.lookup_name(sym)
            if looked:
                return looked
    except Exception:
        pass
    return nm or sym


def analyze_symbol(symbol: str, name: str = "") -> dict:
    name = _resolve_display_name(symbol, name)
    try:
        d = None
        try:
            d = watchlist._status_dict_cached(symbol, name, 300, force_live=False)
        except Exception:
            d = None
        if not isinstance(d, dict) or d.get("error"):
            st = watchlist.get_stock_status(symbol, name, days=300)
            d = watchlist._status_to_dict(st)
        # 状态里若仍是代码占位，再补一次展示名
        if not d.get("name") or str(d.get("name")).upper() == str(symbol).upper():
            d["name"] = name
        if d.get("error"):
            return {"symbol": symbol, "code": symbol, "name": name, "error": d["error"]}
        d["code"] = d.get("code") or symbol
        d["bucket"] = _bucket(d)
        try:
            f = _get_fetcher()
            d["industry"] = f.fetch_industry(symbol) or ""
            d["business_summary"] = f.fetch_profile(symbol) or ""
        except Exception:
            d["industry"] = ""
            d["business_summary"] = ""
        override = _REPORT_ENTITY_OVERRIDES.get(_report_symbol_key(symbol))
        if override:
            d["name"] = override["name"]
            d["industry"] = override["industry"]
            d["business_summary"] = override["business_summary"]
        return d
    except Exception as e:
        return {"symbol": symbol, "code": symbol, "name": name, "error": str(e)[:80]}


def classify_analyses(analyses: List[dict]) -> Dict[str, Any]:
    """邮件只关心方向明确的标的：观望一律不进入邮件正文。"""
    ups = [a for a in analyses if a.get("bucket") == "up"]
    downs = [a for a in analyses if a.get("bucket") == "down"]
    watches = [a for a in analyses if a.get("bucket") == "watch"]
    ups.sort(key=_priority, reverse=True)
    downs.sort(key=_priority, reverse=True)

    # 看板区：先方向明确的，再带上观望，覆盖用户全部已算出的自选
    board = ups + downs + watches

    focus = (ups + downs)[:max(MAX_FOCUS, 12)]
    # 不把观望凑进深写

    return {
        "board": board,
        "focus": focus,
        "up_count": len(ups),
        "down_count": len(downs),
        "watch_count": len(watches),  # 仅统计，不展示列表
    }


def _pct(v) -> str:
    if isinstance(v, (int, float)):
        return f"{v:+.2f}%"
    return "—"


def _analyst_line(a: dict) -> str:
    """参考价/涨幅；无数据为 --。"""
    tgt = a.get("analyst_target")
    up = a.get("analyst_upside_pct")
    if tgt is None or tgt == "" or tgt == "--":
        return f"参考价/涨幅 <span style='color:{C_DIM};'>--</span>"
    try:
        tgt_s = f"{float(tgt):.2f}"
    except Exception:
        return f"参考价/涨幅 <span style='color:{C_DIM};'>--</span>"
    if isinstance(up, (int, float)):
        col = C_RED if up >= 0 else C_GREEN
        up_s = f"<span style='color:{col};font-weight:700;'>{up:+.2f}%</span>"
    else:
        up_s = f"<span style='color:{C_DIM};'>--</span>"
    return f"参考价/涨幅 <strong>{tgt_s}</strong>/{up_s}"


def _color_for_action(a: dict) -> str:
    c = (a.get("action_color") or a.get("signal_color") or "gray").lower()
    return {
        "red": C_RED, "orange": C_ORANGE, "green": C_GREEN,
        "blue": C_BLUE, "gold": C_GOLD,
    }.get(c, C_DIM)


def _color_for_chg(v) -> str:
    if not isinstance(v, (int, float)):
        return C_DIM
    if v > 0:
        return C_GREEN
    if v < 0:
        return C_RED
    return C_DIM


def _color_for_timing(a: dict) -> str:
    c = (a.get("timing_color") or "").lower()
    return {
        "red": C_RED, "orange": C_ORANGE, "green": C_GREEN,
    }.get(c, C_DIM)


def _color_for_trend(a: dict) -> str:
    c = (a.get("trend_filter_color") or "").lower()
    t = (a.get("trend_filter") or a.get("trend") or "")
    if c in ("green", "red", "orange"):
        return {"green": C_GREEN, "red": C_RED, "orange": C_ORANGE}[c]
    if "多头" in t:
        return C_GREEN
    if "空头" in t:
        return C_RED
    return C_DIM


def _build_board_table(analyses: List[dict]) -> str:
    """自选全覆盖：上涨/下跌卡片 + 其余观望精简列表。"""
    if not analyses:
        return (
            f"<p style='color:{C_DIM};font-size:13px;line-height:1.6;'>"
            f"本期未能读到该账号自选。请到 "
            f"<a href='{SITE_URL}' style='color:{C_BLUE};text-decoration:underline;'>网页看板</a> 确认列表。</p>"
        )

    ups = [a for a in analyses if a.get("bucket") == "up"]
    downs = [a for a in analyses if a.get("bucket") == "down"]
    watches = [a for a in analyses if a.get("bucket") not in ("up", "down")]
    parts = []

    def _card(a: dict, side_label: str, side_color: str) -> str:
        code = a.get("code") or a.get("symbol") or ""
        name = a.get("name") or ""
        if not name or str(name).strip().upper() == str(code).strip().upper():
            name = _resolve_display_name(str(code), str(name or ""))
        px = a.get("price") if a.get("price") is not None else "—"
        chg1, chg5 = a.get("change_1d"), a.get("change_5d")
        timing = a.get("timing") or "—"
        trend = a.get("trend_filter") or a.get("trend") or "—"
        action = a.get("action") or a.get("signal") or "—"
        name_html = (
            f"<span style='color:{C_TEXT};font-size:13px;margin-left:6px;'>{name}</span>"
            if name and str(name).strip().upper() != str(code).strip().upper()
            else ""
        )
        return (
            f"<div style='border-left:4px solid {side_color};border:1px solid {C_BORDER};"
            f"border-left:4px solid {side_color};border-radius:8px;background:{C_CARD};"
            f"padding:10px 12px;margin:0 0 8px;'>"
            f"<div style='margin-bottom:6px;'>"
            f"<span style='background:{side_color};color:#0f1218;font-size:11px;font-weight:700;"
            f"padding:2px 8px;border-radius:4px;margin-right:8px;'>{side_label}</span>"
            f"<span style='color:{C_GOLD};font-weight:700;font-size:15px;'>{code}</span>"
            f"{name_html}"
            f"</div>"
            f"<div style='font-size:12px;line-height:1.65;color:{C_TEXT};'>"
            f"现价 <strong>{px}</strong>"
            f" · 日 <span style='color:{_color_for_chg(chg1)};font-weight:700;'>{_pct(chg1)}</span>"
            f" · 近5日 <span style='color:{_color_for_chg(chg5)};font-weight:700;'>{_pct(chg5)}</span>"
            f"<br>九转 <span style='color:{_color_for_timing(a)};font-weight:700;'>{timing}</span>"
            f" · 趋势 <span style='color:{_color_for_trend(a)};font-weight:700;'>{trend}</span>"
            f"<br>动作 <span style='color:{_color_for_action(a)};font-weight:700;'>{action}</span>"
            f"<br>{_analyst_line(a)}"
            f"</div></div>"
        )

    if ups:
        parts.append(f"<p style='color:{C_GREEN};font-weight:700;font-size:13px;margin:12px 0 6px;'>▲ 即将上涨关注（{len(ups)}）</p>")
        for a in ups:
            parts.append(_card(a, "上涨侧", C_GREEN))
    if downs:
        parts.append(f"<p style='color:{C_RED};font-weight:700;font-size:13px;margin:12px 0 6px;'>▼ 即将下跌关注（{len(downs)}）</p>")
        for a in downs:
            parts.append(_card(a, "下跌侧", C_RED))
    if watches:
        parts.append(
            f"<p style='color:{C_DIM};font-weight:700;font-size:13px;margin:12px 0 6px;'>"
            f"● 其余自选（{len(watches)}）观望或数据暂缺</p>"
        )
        for a in watches:
            code = a.get("code") or a.get("symbol") or ""
            name = a.get("name") or ""
            if not name or str(name).strip().upper() == str(code).strip().upper():
                name = _resolve_display_name(str(code), str(name or ""))
            act = a.get("action") or "观望"
            parts.append(
                f"<div style='font-size:12px;line-height:1.6;color:{C_TEXT};padding:4px 0;"
                f"border-bottom:1px solid {C_BORDER};'>"
                f"<span style='color:{C_GOLD};font-weight:700;'>{code}</span> "
                f"<span style='color:{C_DIM};'>{name}</span>"
                f" · {act}</div>"
            )
    return "".join(parts)


def _focus_facts(a: dict) -> dict:
    return {
        "code": a.get("code"),
        "name": a.get("name"),
        "price": a.get("price"),
        "change_1d": a.get("change_1d"),
        "change_5d": a.get("change_5d"),
        "timing": a.get("timing"),
        "trend_filter": a.get("trend_filter") or a.get("trend"),
        "action": a.get("action"),
        "action_reason": a.get("action_reason"),
        "nine_turn_daily": a.get("nine_turn_daily"),
        "nine_turn_monthly": a.get("nine_turn_monthly"),
        "high_low": a.get("high_low"),
        "valuation": a.get("valuation"),
        "valuation_detail": a.get("valuation_detail"),
        "analyst_target": a.get("analyst_target"),
        "analyst_upside_pct": a.get("analyst_upside_pct"),
        "role": a.get("role"),
        "bucket": a.get("bucket"),
        "industry": _report_entity_context(a)[0] or a.get("industry") or "",
        "business_summary": _report_business_summary(a),
    }


DISCLAIMER = (
    "免责声明：本邮件仅基于量化规则与公开行情数据的客观描述与思维框架推演，"
    "供研究与信息参考，不构成任何投资建议，不承诺收益。"
    "「公司质地」部分为查理·芒格式检查清单思路的结构化讨论，"
    "在缺乏完整财报与一手调研时结论有限，请独立验证。市场有风险，决策需独立判断。"
)

LAYER_QUOTE = (
    "对用户给出的股票/ETF清单，按护城河、现金流质量、需求确定性和周期属性分成五层，"
    "只把生意能活过周期、长期需求清晰的标的标为「大回撤可加重」，"
    "商品股与高叙事亏损股一律降为配置仓或投机仓，并明确这不是投资建议。"
)


_REPORT_ENTITY_OVERRIDES = {
    "FCX": {"name": "Freeport-McMoRan", "industry": "铜矿与金属矿业", "family": "mining", "business_summary": "铜矿与金属矿业公司，围绕铜及其他金属资源的开采、加工和销售开展业务；具体产品占比、矿山产量和财务数据以最新公司披露为准。"},
    "600887": {"name": "伊利股份", "industry": "乳制品", "family": "dairy", "business_summary": "乳制品企业，围绕液态奶、奶粉及相关乳制品的生产、销售和品牌渠道经营；产品结构与经营数据以最新公司披露为准。"},
    "BRK-B": {"name": "伯克希尔·哈撒韦", "industry": "多元化控股与保险", "family": "conglomerate", "business_summary": "多元化控股公司，重点观察保险业务、全资经营企业、公开市场投资组合与现金储备；具体子公司经营情况以最新年报为准。"},
    "BRK.B": {"name": "伯克希尔·哈撒韦", "industry": "多元化控股与保险", "family": "conglomerate", "business_summary": "多元化控股公司，重点观察保险业务、全资经营企业、公开市场投资组合与现金储备；具体子公司经营情况以最新年报为准。"},
}


def _report_symbol_key(symbol: str) -> str:
    key = re.sub(r"[^A-Z0-9.\-]", "", str(symbol or "").upper())
    if key.startswith(("SH", "SZ", "BJ")) and key[2:].isdigit():
        key = key[2:]
    if key.endswith((".SS", ".SZ")):
        key = key[:-3]
    return key


def _industry_family(industry: str, biz: str = "", name: str = "", symbol: str = "") -> str:
    """Resolve a conservative business family; conflicting source fields fail closed."""
    override = _REPORT_ENTITY_OVERRIDES.get(_report_symbol_key(symbol))
    if override:
        return override["family"]

    def family(value: str) -> str:
        value = str(value or "").lower()
        if any(k in value for k in ("乳制品", "乳业", "奶制品", "奶粉", "乳品", "dairy", "yili")):
            return "dairy"
        if any(k in value for k in ("矿业", "铜", "有色", "金属", "矿山", "采矿", "mining", "copper", "metals")):
            return "mining"
        if any(k in value for k in ("伯克希尔", "berkshire", "多元化控股", "conglomerate", "保险控股")):
            return "conglomerate"
        if any(k in value for k in ("广告", "互联网", "搜索", "社交", "电商", "platform", "advertising")):
            return "internet"
        if any(k in value for k in ("半导体", "芯片", "gpu", "存储", "晶圆", "光刻")):
            return "semiconductor"
        if any(k in value for k in ("医疗", "健康", "制药", "生物", "pharma", "healthcare")):
            return "healthcare"
        if any(k in value for k in ("航天", "卫星", "发射", "space", "satellite")):
            return "aerospace"
        if any(k in value for k in ("etf", "指数", "基金")):
            return "fund"
        if any(k in value for k in ("电力", "电气", "电网", "能源", "风电", "utility", "power")):
            return "power"
        return ""

    fields = [family(industry), family(biz), family(name)]
    known = [item for item in fields if item]
    if not known:
        return ""
    # Industry/profile/name disagreeing is a data-quality problem, not a reason to guess.
    if len(set(known)) > 1:
        return "conflict"
    return known[0]


def _report_entity_context(a: dict) -> tuple:
    symbol = str(a.get("code") or a.get("symbol") or "")
    override = _REPORT_ENTITY_OVERRIDES.get(_report_symbol_key(symbol))
    industry = override["industry"] if override else str(a.get("industry") or "")
    family = _industry_family(industry, a.get("business_summary") or "", a.get("name") or "", symbol)
    return industry, family


def _report_business_summary(a: dict) -> str:
    override = _REPORT_ENTITY_OVERRIDES.get(
        _report_symbol_key(str(a.get("code") or a.get("symbol") or ""))
    )
    return override["business_summary"] if override else str(a.get("business_summary") or "")


def _falsification_condition(family: str) -> str:
    """Return a falsifiable, business-specific condition; never reuse one sector's risks."""
    conditions = {
        "mining": "若铜等核心产品实现价格持续低于边际现金成本、矿山品位/产量恶化或关键项目资本开支失控，供给约束与盈利弹性逻辑需要下修。",
        "dairy": "若原奶成本上升而产品提价无法传导、渠道库存持续累积且终端动销和现金回款同步转弱，品牌与渠道优势的判断需要下修。",
        "conglomerate": "若保险承保纪律持续恶化、浮存金成本上升，或主要经营子公司盈利与资本配置回报长期下降，应重新评估其复利能力。",
        "internet": "若用户活跃与留存下滑、广告加载/转化效率下降或监管改变核心变现模式，平台网络效应和盈利质量判断需要下修。",
        "semiconductor": "若关键产品份额、客户认证或毛利率持续下滑，且库存与资本开支上升未转化为现金流，技术卡位逻辑需要下修。",
        "healthcare": "若核心产品临床/注册进展受阻、支付与报销条件恶化，或获客费用持续快于收入增长，增长质量判断需要下修。",
        "aerospace": "若发射/交付里程碑持续延期、合同无法转化为现金回款或融资需求显著上升，商业化兑现逻辑需要下修。",
        "fund": "若指数成分、跟踪规则或流动性发生实质变化，或费用与跟踪误差持续扩大，应重新评估该工具是否仍匹配原配置目标。",
        "power": "若订单取消、交付周期缩短伴随价格竞争加剧，且产能利用率和现金回款同步恶化，电网/电气化瓶颈溢价逻辑需要下修。",
    }
    return conditions.get(
        family,
        "在公司主营业务与资料来源核实前，不设置公司特定的基本面证伪条件；价格结构失效仅说明技术判断需要重估。",
    )


def _structural_thesis(industry: str, biz: str, name: str, symbol: str = "") -> tuple:
    """
    参考优质研报骨架：旧地图→新需求→供给约束→质地锚点。
    返回 (叙事锚点, 供需/瓶颈, 质地要点) —— 不编造具体财报数字。
    """
    override = _REPORT_ENTITY_OVERRIDES.get(_report_symbol_key(symbol))
    if override:
        industry = override["industry"]
    family = _industry_family(industry, biz, name, symbol)
    if family == "conflict" or not family:
        return (
            "基本面资料不足或公司/行业信息不一致，暂不形成公司级投资叙事。",
            "公司主营业务与行业归属尚未可靠确认；不推断需求驱动、供给瓶颈或竞争格局。",
            "暂不评价护城河、成本优势或资产负债表质量，待核实公司资料后再补充。",
        )
    if family == "dairy":
        return (
            "乳制品企业的核心变量是居民消费、产品结构升级与渠道效率，而不是互联网流量变现。",
            "需求观察常温奶、低温奶、奶粉及功能营养品的消费变化；供给与竞争约束来自原奶成本、产能利用率、渠道库存和冷链覆盖。",
            "质地重点看品牌信任、全国渠道与供应链效率；同时检查原奶价格波动、促销强度、库存周转和现金流。",
        )
    if family == "conglomerate":
        return (
            "伯克希尔的价值框架不是单一行业景气，而是资本配置平台：保险浮存金、全资经营企业、公开市场持股与现金储备共同决定长期复利。",
            "重点观察保险承保纪律与浮存金成本、主要经营子公司的盈利韧性、投资组合集中度，以及现金部署相对资本回报率的机会成本。",
            "质地重点看管理层资本配置、保险风险定价、子公司现金上缴能力、资产负债表韧性与对关键管理人的依赖。",
        )
    t = f"{industry} {biz} {name}"
    # AI / 算力 / 半导体
    if any(k in t for k in ("半导体", "AI芯片", "GPU", "存储", "光通信", "Chiplet", "晶圆", "光刻")):
        return (
            "算力扩张最终受<strong>物理瓶颈</strong>约束：芯片、封装、互联与散热比「软件叙事」更硬。",
            "需求侧看数据中心与端侧算力；供给侧看先进制程、设备交期与封装密度。"
            "价格弹性往往来自<strong>产能与良率的滞后</strong>，而非单季主题热度。",
            "质地关键看：是否卡在不可替代环节（设计/设备/材料）、客户认证壁垒、以及周期下行时的现金与库存纪律。",
        )
    # 铜铝有色 / 矿业
    if any(k in t for k in ("铜", "铝", "镍", "锡", "有色", "矿业", "黄金", "金属")):
        return (
            "工业金属正从「地产周期影子」转向<strong>电力与电气化的物理底座</strong>；瓶颈在矿山与冶炼，不在主题口号。",
            "需求看电网、数据中心、新能源车与轻量化；供给看矿山品位下降、审批与资本开支断层。"
            "真正的错配是<strong>多年 CapEx 不足带来的产量滞后</strong>。",
            "质地关键看：现金成本位置、资源品位与年限、是否「纯暴露」于该金属（避免被其他大宗拖累）。",
        )
    # 航天 / 卫星
    if any(k in t for k in ("航天", "卫星", "发射", "星链", "月球")):
        return (
            "商业航天比拼的是<strong>发射成本曲线与合同兑现</strong>，不是单次发射新闻。",
            "需求来自通信、遥感与政府/商业载荷；供给约束在运力、频谱与资质。失败与延期会瞬间改写融资条件。",
            "质地关键看：技术里程碑是否可验证、客户合同质量、以及再融资依赖程度。",
        )
    # 医疗
    if any(k in t for k in ("医疗", "健康", "制药", "生物")):
        return (
            "医疗消费的核心是<strong>续费、合规与获客成本</strong>，增长叙事必须能落到单位经济模型。",
            "需求看渗透率与适应症扩展；约束看监管、支付方与竞争仿制。政策与安全事件是非线性风险。",
            "质地关键看：复购/订阅粘性、合规护城河、以及营销费用是否透支增长。",
        )
    # 互联网 / 广告
    if any(k in t for k in ("广告", "互联网", "搜索", "社交", "电商")):
        return (
            "平台价值取决于<strong>流量入口与变现闭环</strong>；广告预算周期会放大盈利波动。",
            "需求随企业营销开支；约束来自监管、隐私与平台政策。算法优势可被政策一刀切改写。",
            "质地关键看：用户时长与付费深度、广告加载率弹性、以及多元化收入是否降低单一周期暴露。",
        )
    # ETF / 指数
    if any(k in t for k in ("ETF", "指数", "基金")):
        return (
            "工具型暴露：收益由<strong>成分与规则</strong>决定，讨论重点是跟踪误差与行业贝塔，不是单体护城河。",
            "需求是配置需求；「供给」是份额与流动性。主题 ETF 的弹性来自成分景气，也同步承担集中度风险。",
            "质地关键看：费用率、持仓透明度、以及是否与你的宏观判断一致（而非代码本身的故事）。",
        )
    # 电力 / 电气设备
    if any(k in t for k in ("电力", "电气", "电网", "能源", "风电")):
        return (
            "电力设备与电网是算力与电气化的<strong>上游约束</strong>；交货周期与产能比短期订单更决定定价权。",
            "需求来自数据中心、新能源并网与电网改造；供给看产能扩张速度与关键部件瓶颈。",
            "质地关键看：订单能见度、产能利用率、以及是否绑定长周期客户资本开支。",
        )
    # default
    biz_s = (biz or industry or "该行业").strip()
    return (
        f"先问<strong>旧地图是否失效</strong>：市场仍用什么旧框架定价「{industry or name}」，真实需求是否已切到新约束。",
        f"围绕「{biz_s[:80]}」识别：增量需求从哪来、供给最慢的一环是什么；价格波动要区分周期噪声与瓶颈溢价。",
        "质地看三件事：是否可理解、竞争中是否可能有切换成本或成本优势、下行时资产负债表能否撑过错杀。",
    )


def _build_prompts(period: str, email: str, classified: dict) -> tuple:
    period_cn = "周报" if period == "weekly" else "月报"
    focus = [_focus_facts(a) for a in classified["focus"]]
    # 预置结构提纲，帮助模型对齐研报思路且保持短
    for f in focus:
        th, sup, qual = _structural_thesis(
            f.get("industry") or "", f.get("business_summary") or "", f.get("name") or "", f.get("code") or ""
        )
        f["thesis_hint"] = th
        f["supply_demand_hint"] = sup
        f["quality_hint"] = qual
        _industry, _family = _report_entity_context(f)
        f["falsification_hint"] = _falsification_condition(_family)
    payload = {
        "period": period_cn,
        "focus": focus,
        "up_count": classified["up_count"],
        "down_count": classified["down_count"],
    }
    data_json = json.dumps(payload, ensure_ascii=False, indent=2)

    system = (
        "你是投研编辑。写法对齐高质量主题研究的骨架，但篇幅必须短（每只 5 条以内）。\n"
        "研究骨架（学习，不要写成长文）：\n"
        "① 范式/叙事：旧框架哪里失效，新约束是什么（如「算力尽头是电力与金属」这类结构判断）；\n"
        "② 供需与瓶颈：需求机制 + 供给最慢的一环（品位、CapEx 断层、交期、监管）；\n"
        "③ 公司/工具质地：成本位置、暴露纯度、价值链卡位（对标「谁掌握瓶颈谁有溢价」）；\n"
        "④ 与当前价格行为交叉：JSON 中的估值位置、九转、趋势，只解释含义，不给操作建议；\n"
        "⑤ 证伪条件：1 条即可。\n\n"
        "硬规则：\n"
        "- 可使用 JSON 里的 thesis_hint / supply_demand_hint / quality_hint 并改写得更贴该标的，禁止空话；\n"
        "- 禁止编造未给出的财报数字、矿区产量、具体 PE；信息不足就基于业务描述做逻辑推演并标明推断；\n"
        "- 禁止买入/卖出/加仓等建议；\n"
        "- 输出 HTML：每只一个 h3 + ul，最多 5 个 li；用 strong 标关键词；不要长段落。\n"
    )
    user = (
        f"为用户写【{period_cn}】重点研究速读（仅 focus，{len(focus)} 只）。\n"
        f"上涨侧 {classified['up_count']} / 下跌侧 {classified['down_count']}。\n"
        f"每只固定 5 条 li 标签建议：叙事 / 供需瓶颈 / 质地 / 信号交叉 / 证伪。\n"
        f"JSON：\n{data_json}"
    )
    return system, user


def _validate_deep_html(deep_html: str, focus: list) -> tuple:
    """Deterministic publish gate for placeholders, truncation and cross-company leakage."""
    if not isinstance(deep_html, str) or not deep_html.strip():
        return False, "empty_output"
    plain = html_lib.unescape(re.sub(r"<[^>]+>", " ", deep_html))
    plain = re.sub(r"\s+", " ", plain).strip()
    if any(token in plain for token in ("相关行业", "待补充", "公司名称待确认", "业务画像：…", "……")):
        return False, "placeholder"
    if "…" in plain or "..." in plain:
        return False, "truncated_output"
    for item in focus or []:
        symbol = str(item.get("code") or item.get("symbol") or "").strip()
        if symbol and symbol not in deep_html:
            return False, "missing_symbol_section"
        industry, family = _report_entity_context(item)
        start = deep_html.find(symbol) if symbol else -1
        if start >= 0:
            next_start = deep_html.find("<h3", start + len(symbol))
            section = deep_html[start:next_start if next_start >= 0 else len(deep_html)]
        else:
            section = deep_html
        section_plain = html_lib.unescape(re.sub(r"<[^>]+>", " ", section)).lower()
        company_name = str(item.get("name") or "").strip()
        if company_name and company_name.lower() not in section_plain:
            return False, "missing_company_name"
        required_labels = ("叙事", "供需瓶颈", "质地", "信号交叉", "证伪")
        if "基本面资料不足" in section_plain and "暂不形成公司级投资叙事" in section_plain:
            if any(label not in section_plain for label in required_labels):
                return False, "missing_report_section"
            continue
        if family in ("conflict", ""):
            # Unknown or conflicting identity is acceptable only as an explicit safe downgrade.
            if "基本面资料不足" not in section_plain:
                return False, "unverified_business_identity"
            if any(label not in section_plain for label in required_labels):
                return False, "missing_report_section"
            continue
        if family == "dairy":
            if any(k in section_plain for k in ("流量入口", "广告加载率", "广告预算", "用户时长", "平台变现")):
                return False, "cross_industry_contamination"
            if not any(k in section_plain for k in ("乳制品", "原奶", "液态奶", "奶粉", "渠道库存")):
                return False, "missing_business_specific_content"
        if family == "conglomerate":
            if not any(k in section_plain for k in ("伯克希尔", "保险", "浮存金", "资本配置", "经营企业", "现金储备")):
                return False, "missing_business_specific_content"
        if family == "mining":
            if any(k in section_plain for k in ("广告加载率", "流量入口", "用户时长")):
                return False, "cross_industry_contamination"
            if not any(k in section_plain for k in ("矿", "铜", "金属", "品位", "冶炼")):
                return False, "missing_business_specific_content"
        if any(label not in section_plain for label in required_labels):
            return False, "missing_report_section"
        falsification = section_plain.rsplit("证伪", 1)[-1]
        if any(k in falsification for k in ("若行业资本开支/政策", "行业资本开支/政策或需求主线")):
            return False, "generic_falsification"
        falsification_terms = {
            "mining": ("铜", "矿山", "现金成本", "品位", "冶炼"),
            "dairy": ("原奶", "渠道库存", "终端动销", "现金回款"),
            "conglomerate": ("保险", "浮存金", "承保", "资本配置"),
        }.get(family)
        if falsification_terms and not any(term in falsification for term in falsification_terms):
            return False, "non_specific_falsification"
    return True, "ok"


def _generate_validated_ai_html(system: str, user: str, classified: dict) -> str:
    """One normal generation plus one repair attempt only when deterministic QA fails."""
    focus = classified.get("focus") or []
    candidate = ai_client.chat(system, user, max_tokens=3500, temperature=0.3)
    valid, reason = _validate_deep_html(candidate, focus)
    if valid:
        return candidate.strip()
    logger.warning("报告内容质量闸门未通过 stage=ai reason=%s", reason)
    repair_prompt = (
        user
        + "\n\n上一次输出未通过质量校验（"
        + reason
        + "）。请重新生成完整 HTML，逐只严格对应 JSON 中的证券代码和公司业务；"
        + "不得跨标的复用行业叙事，不得使用占位符、省略号或截断内容。"
    )
    repaired = ai_client.chat(system, repair_prompt, max_tokens=3500, temperature=0.2)
    valid, reason = _validate_deep_html(repaired, focus)
    if valid:
        logger.info("报告内容质量闸门通过 stage=ai_retry")
        return repaired.strip()
    logger.warning("报告内容质量闸门未通过 stage=ai_retry reason=%s; use_safe_fallback=true", reason)
    return ""


def _fallback_deep(a: dict) -> str:
    """短版研报骨架：叙事→供需→质地→信号→证伪。"""
    code = a.get("code") or ""
    name = a.get("name") or ""
    industry, _family = _report_entity_context(a)
    industry = industry.strip()
    biz = _report_business_summary(a).strip()
    val = a.get("valuation") or "—"
    val_d = a.get("valuation_detail") or ""
    timing = a.get("timing") or "—"
    trend = a.get("trend_filter") or a.get("trend") or "—"
    action = a.get("action") or "—"
    side = "上涨侧" if a.get("bucket") == "up" else "下跌侧"
    side_c = C_GREEN if a.get("bucket") == "up" else C_RED
    th, sup, qual = _structural_thesis(industry, biz, name, code)
    # Keep the provider description intact; quality gating rejects truncated source text.
    biz_one = biz if biz and len(biz) <= 1200 and not any(mark in biz for mark in ("…", "...", "……")) else ""

    return (
        f"<div style='margin:0 0 28px;padding:0 0 20px;border-bottom:1px solid {C_BORDER};'>"
        f"<h3 style='color:{C_GOLD};font-size:15px;margin:0 0 12px;line-height:1.4;'>{code} {name} "
        f"<span style='color:{side_c};font-size:12px;font-weight:700;'>· {side}</span></h3>"
        f"<ul style='color:{C_TEXT};font-size:13px;line-height:1.85;margin:0;padding-left:18px;'>"
        f"<li style='margin:0 0 10px;'><strong style='color:{C_BLUE};'>叙事</strong>：{th}"
        f"{(' 业务画像：' + biz_one) if biz_one else ''}</li>"
        f"<li style='margin:0 0 10px;'><strong style='color:{C_ORANGE};'>供需瓶颈</strong>：{sup}</li>"
        f"<li style='margin:0 0 10px;'><strong style='color:{C_GOLD};'>质地</strong>：{qual}</li>"
        f"<li style='margin:0 0 10px;'><strong style='color:{side_c};'>信号交叉</strong>：相对位置 "
        f"<span style='color:{C_GOLD};font-weight:700;'>{val}</span>"
        f"{('（' + val_d + '）') if val_d else ''}，近5日 "
        f"<span style='color:{_color_for_chg(a.get('change_5d'))};font-weight:700;'>{_pct(a.get('change_5d'))}</span>；"
        f"九转 <span style='color:{_color_for_timing(a)};font-weight:700;'>{timing}</span>，"
        f"趋势 <span style='color:{_color_for_trend(a)};font-weight:700;'>{trend}</span>，"
        f"动作 <span style='color:{_color_for_action(a)};font-weight:700;'>{action}</span>；"
        f"{_analyst_line(a)}。"
        f"同向则价格行为与结构叙事较一致；背离则优先降低单标签权重。</li>"
        f"<li style='margin:0;'><strong style='color:{C_DIM};'>证伪</strong>：{_falsification_condition(_report_entity_context(a)[1])} "
        f"价格跌破关键结构且放量反向时，技术判断另行失效。</li>"
        f"</ul></div>"
    )


def _wrap_email(period_cn: str, email: str, classified: dict, deep_html: str) -> str:
    table = _build_board_table(classified.get("board") or [])
    w = classified.get("watch_count") or 0
    watch_note = (
        f'另有 {w} 只观望未列入本邮件（'
        f'<a href="{SITE_URL}" style="color:{C_BLUE};text-decoration:underline;">到网页查看</a>）。'
        if w else
        f'本期无额外观望省略项 · '
        f'<a href="{SITE_URL}" style="color:{C_BLUE};text-decoration:underline;">www.timebricks.bid</a>'
    )
    period_key = "monthly" if "月" in (period_cn or "") else "weekly"
    formal, short = _report_period_label(period_key)
    gen_ts = datetime.now().strftime("%Y年%m月%d日 %H:%M")
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Autopilot {formal}</title></head>
<body style="margin:0;padding:0;background:{C_BG};color:{C_TEXT};">
<div style="max-width:640px;margin:0 auto;padding:18px 12px;font-family:Georgia,'Times New Roman',Songti SC,SimSun,serif;">
  <p style="margin:0 0 4px;text-align:center;letter-spacing:0.28em;font-size:11px;color:{C_DIM};text-transform:uppercase;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;">
    AUTOPILOT RESEARCH BRIEF
  </p>
  <p style="margin:0 0 14px;text-align:center;font-size:20px;font-weight:600;color:{C_GOLD};letter-spacing:0.06em;line-height:1.4;">
    {formal}
  </p>
  <p style="margin:0 0 16px;text-align:center;font-size:12px;color:{C_DIM};font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;line-height:1.6;">
    <span style="color:{C_TEXT};">{short}</span>
    · {gen_ts}
    <br>
    <span style="color:{C_GREEN};font-weight:700;">上涨侧 {classified.get('up_count', 0)}</span>
    · <span style="color:{C_RED};font-weight:700;">下跌侧 {classified.get('down_count', 0)}</span>
    · {watch_note}
  </p>
  <h1 style="color:{C_TEXT};font-size:16px;margin:0 0 12px;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;font-weight:600;border-top:1px solid {C_BORDER};padding-top:14px;">
    方向速读
  </h1>

  <h2 style="color:{C_TEXT};font-size:15px;margin:0 0 8px;">一、只需盯的方向</h2>
  <p style="color:{C_DIM};font-size:11px;margin:0 0 8px;">只列即将上涨 / 即将下跌；纵向阅读，无需左右滑。</p>
  {table}

  <div style="margin-top:28px;">
    <h2 style="color:{C_TEXT};font-size:15px;margin:0 0 10px;">二、重点研究速读</h2>
    <p style="color:{C_DIM};font-size:11px;margin:0 0 14px;line-height:1.6;">叙事 → 供需瓶颈 → 质地 → 信号交叉 → 证伪（短版深研，非操作建议）。</p>
    <div style="line-height:1.85;">
    {deep_html}
    </div>
  </div>

  <blockquote style="margin:28px 0 0;padding:16px 16px 16px 18px;background:#141924;border-left:4px solid {C_GOLD};border-radius:0 10px 10px 0;border-top:1px solid {C_BORDER};border-right:1px solid {C_BORDER};border-bottom:1px solid {C_BORDER};">
    <p style="margin:0 0 8px;font-size:10px;letter-spacing:0.16em;color:{C_GOLD};font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;">
      研究框架 · 五层仓位背景墙
    </p>
    <p style="margin:0;font-size:13px;line-height:1.8;color:{C_TEXT};font-style:italic;">
      {LAYER_QUOTE}
    </p>
  </blockquote>
  <p style="color:{C_DIM};font-size:11px;margin:16px 0 0;line-height:1.65;">
    {DISCLAIMER}
  </p>
  <p style="text-align:center;margin:18px 0 8px;font-size:13px;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;">
    <a href="{SITE_URL}" style="color:{C_BLUE};text-decoration:underline;font-weight:600;">打开 TimeBricks 网页看板 →</a>
  </p>
  <p style="text-align:center;margin:0 0 6px;font-size:11px;color:{C_DIM};font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;">
    {SITE_URL}
  </p>
</div>
</body></html>"""


def _safe_insufficient_deep(a: dict) -> str:
    code = str(a.get("code") or a.get("symbol") or "")
    name = str(a.get("name") or code)
    side = "上涨侧" if a.get("bucket") == "up" else "下跌侧"
    side_color = C_GREEN if a.get("bucket") == "up" else C_RED
    return (
        f"<div style='margin:0 0 28px;padding:0 0 20px;border-bottom:1px solid {C_BORDER};'>"
        f"<h3 style='color:{C_GOLD};font-size:15px;'>{code} {name} · {side}</h3>"
        f"<ul style='color:{C_TEXT};font-size:13px;line-height:1.85;'>"
        "<li><strong>叙事</strong>：基本面资料不足，暂不形成公司级投资叙事。</li>"
        "<li><strong>供需瓶颈</strong>：公司主营业务尚未可靠确认，不推断需求与供给约束。</li>"
        "<li><strong>质地</strong>：暂不评价护城河、成本优势或资产负债表质量。</li>"
        f"<li><strong>信号交叉</strong>：九转 {a.get('timing') or '—'}；趋势 {a.get('trend_filter') or a.get('trend') or '—'}；"
        f"动作 {a.get('action') or '—'}。这仅是量化状态，不替代基本面判断。</li>"
        "<li><strong>证伪</strong>：待核实公司身份与主营业务后再设定公司特定证伪条件；技术结构失效单独判断。</li>"
        "</ul></div>"
    )


def _fallback_html(period: str, email: str, classified: dict) -> str:
    period_cn = "周报" if period == "weekly" else "月报"
    focus = classified.get("focus") or []
    if not focus:
        deep = f"<p style='color:{C_DIM};'>本期无明确上涨/下跌标签标的，故无重点展开。</p>"
    else:
        deep = "".join(_fallback_deep(a) for a in focus)
        valid, reason = _validate_deep_html(deep, focus)
        if not valid:
            logger.warning("报告内容质量闸门未通过 stage=fallback reason=%s; use_minimal_safe_output=true", reason)
            deep = "".join(_safe_insufficient_deep(a) for a in focus)
            valid, reason = _validate_deep_html(deep, focus)
            if not valid:
                logger.error("报告安全降级仍未通过质量校验 reason=%s; omit_deep_analysis=true", reason)
                deep = f"<p style='color:{C_DIM};'>本期重点分析未通过质量校验，已隐藏基本面叙事，请稍后重试。</p>"
    logger.info("报告质量闭环 stage=fallback focus_count=%d quality_pass=%s", len(focus), bool(focus) and valid if focus else True)
    return _wrap_email(period_cn, email, classified, deep)


def _strong_side(action: str, strength) -> str:
    """买/卖且强度>=4 才进周报。返回 buy/sell/空。"""
    try:
        st = int(strength or 0)
    except Exception:
        st = 0
    if st < 4:
        return ""
    act = str(action or "")
    if "买" in act or "抄底" in act:
        return "buy"
    if "卖" in act or "止盈" in act or "减仓" in act:
        return "sell"
    return ""


def _week_hits(symbol: str) -> list:
    """近 7 个自然日该代码的强度>=4 买卖快照。"""
    from datetime import date, timedelta
    cutoff = (date.today() - timedelta(days=7)).isoformat()
    hits = []
    try:
        import cache
        for r in cache.get_action_log(symbol) or []:
            if not isinstance(r, dict):
                continue
            day = str(r.get("date") or "")[:10]
            if not day or day < cutoff:
                continue
            side = _strong_side(r.get("action"), r.get("strength"))
            if side:
                hits.append(r)
    except Exception:
        return []
    return hits


def build_report_html(uid: str, email: str, period: str = "weekly") -> "str | None":
    symbols = get_target_symbols(uid)
    if not symbols:
        return None
    analyses = []
    for item in symbols:
        if isinstance(item, (list, tuple)):
            s, nm = item[0], (item[1] if len(item) > 1 else "")
        elif isinstance(item, dict):
            s, nm = item.get("symbol") or item.get("code"), item.get("name") or ""
        else:
            s, nm = item, ""
        a = analyze_symbol(str(s), str(nm or ""))
        if a.get("error"):
            a["bucket"] = "watch"
            a["action"] = a.get("action") or "数据暂缺"
            a["timing"] = a.get("timing") or "—"
            a["trend_filter"] = a.get("trend_filter") or "—"
            a["_failed"] = True
        side = _strong_side(a.get("action"), a.get("action_strength"))
        hits = _week_hits(str(s))
        if not side and not hits:
            continue
        if hits:
            last = hits[-1]
            a["week_hit"] = f"{last.get('date')} {last.get('action')} ·{last.get('strength')}"
        elif side:
            a["week_hit"] = f"当前 {a.get('action')} ·{a.get('action_strength')}"
        analyses.append(a)
    if not analyses:
        logger.info("周报无强度>=4 精选 uid=%s email=%s", uid, email)
        return None
    classified = classify_analyses(analyses)
    period_cn = "周报" if period == "weekly" else "月报"

    deep_html = ""
    if ai_client.available():
        try:
            system, user = _build_prompts(period, email, classified)
            deep_html = _generate_validated_ai_html(system, user, classified)
            if deep_html and deep_html.startswith("```"):
                deep_html = deep_html.strip("`")
                if deep_html.startswith("html"):
                    deep_html = deep_html[4:].lstrip()
        except Exception as e:
            logger.warning("AI 生成失败，降级: %s", e)
            deep_html = ""

    if not deep_html:
        return _fallback_html(period, email, classified)

    valid, reason = _validate_deep_html(deep_html, classified.get("focus") or [])
    if not valid:
        logger.warning("报告内容质量闸门未通过 stage=final reason=%s; use_safe_fallback=true", reason)
        return _fallback_html(period, email, classified)
    logger.info(
        "报告质量闭环 stage=ai outcome=pass focus_count=%d",
        len(classified.get("focus") or []),
    )

    # AI 只负责深度分析段；看板表由模板保证彩色与可滚动
    if "免责" not in deep_html and "不构成" not in deep_html:
        deep_html += f"<h3>免责声明</h3><p style='color:{C_DIM};font-size:12px;'>{DISCLAIMER}</p>"
    return _wrap_email(period_cn, email, classified, deep_html)


def _resolve_uid_by_email(email: str) -> str:
    """根据邮箱从 profiles 反查 uid（测试单发时用）。"""
    email = (email or "").strip().lower()
    if not email:
        return ""
    try:
        rows, _ = user_store.list_profiles(limit=10000, offset=0)
        for r in rows:
            if (r.get("email") or "").strip().lower() == email:
                return r.get("id") or ""
    except Exception as e:
        logger.warning("按邮箱查 uid 失败: %s", e)
    return ""


def generate_for_user(uid: str, email: str, period: str = "weekly") -> bool:
    if not email:
        return False
    if not uid:
        uid = _resolve_uid_by_email(email)
    html = build_report_html(uid, email, period)
    if not html:
        return False
    period_cn = "周报" if period == "weekly" else "月报"
    formal, short = _report_period_label(period)
    subject = f"Autopilot {formal} · 方向速读"
    try:
        return mailer.send_email(email, subject, html, html=html)
    except Exception as e:
        logger.warning("发送报告邮件失败 %s: %s", email, e)
        return False


def _due_for_send(prefs_freq: str, last_sent: str, period: str) -> bool:
    """是否到达发送周期。

    - weekly：上一封不在本 ISO 周，且至少间隔约 5 天（避免同周重复；修复「刚好差几小时 .days=6」卡边）
    - biweekly：至少约 13 天
    - 从双周改回每周后：只要跨周且≥5 天即可发，不再被 12 天卡住
    """
    from datetime import datetime, timedelta
    if not last_sent:
        return True
    try:
        last = datetime.fromisoformat(str(last_sent).replace("Z", "").replace("z", ""))
        if last.tzinfo is not None:
            last = last.replace(tzinfo=None)
    except Exception:
        return True
    now = datetime.now()
    delta = now - last
    if prefs_freq == "biweekly":
        return delta >= timedelta(days=13)
    # weekly（默认）
    try:
        same_iso_week = (now.isocalendar()[0], now.isocalendar()[1]) == (
            last.isocalendar()[0], last.isocalendar()[1]
        )
    except Exception:
        same_iso_week = delta < timedelta(days=5)
    if same_iso_week:
        return False
    return delta >= timedelta(days=5)


def run_reports(period: str = "weekly", force: bool = False) -> dict:
    """force=True 时忽略 last_sent 节流（仅用于测试新模板）。"""
    from datetime import datetime
    subs = user_store.list_digest_subscribers()
    sent = skipped = 0
    total = len(subs)
    throttle_skip = 0
    gen_fail = 0
    if total == 0:
        logger.warning(
            "周报订阅者为 0：请确认用户已开启推送，且 plan 为 plus/lifetime/admin（list_profiles 须带 plan 字段）"
        )
    for u in subs:
        email = u.get("email")
        uid = u.get("id")
        freq = u.get("freq") or "weekly"
        if period != "monthly" and not force:
            if not _due_for_send(freq, u.get("last_sent"), period):
                throttle_skip += 1
                skipped += 1
                logger.info(
                    "周报节流跳过 email=%s freq=%s last_sent=%s",
                    email, freq, u.get("last_sent"),
                )
                continue
        try:
            if generate_for_user(uid, email, "weekly" if period != "monthly" else period):
                user_store.set_digest_prefs(uid, last_sent=datetime.now().isoformat(timespec="seconds"))
                sent += 1
            else:
                gen_fail += 1
                skipped += 1
        except Exception as e:
            logger.warning("报告生成失败 %s: %s", email, e)
            gen_fail += 1
            skipped += 1
        time.sleep(1.5)
    logger.info(
        "报告任务完成 period=%s force=%s sent=%d skipped=%d throttle_skip=%d gen_fail=%d subscribers=%d",
        period, force, sent, skipped, throttle_skip, gen_fail, total,
    )
    return {
        "sent": sent,
        "skipped": skipped,
        "throttle_skip": throttle_skip,
        "gen_fail": gen_fail,
        "total": total,
        "subscribers": total,
        "force": force,
    }


if __name__ == "__main__":
    import sys
    _period = sys.argv[1] if len(sys.argv) > 1 else "weekly"
    print(json.dumps(run_reports(_period), ensure_ascii=False))
