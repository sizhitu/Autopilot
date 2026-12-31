"""
自选看板后端数据聚合
=================================
批量计算所有关注股票的状态：
  - 操盘建议（三层信号）
  - 神奇九转状态
  - 历史新高 / 近N日新高 / 新低
  - 近5日涨跌幅
"""

import sys
import os
import time
import logging
import threading
import pandas as pd
import numpy as np
from datetime import datetime
from dataclasses import dataclass, field
from typing import List, Optional
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from data_fetcher import DataFetcher
from strategy_engine import FujimotoStrategy

def _adjust_nine_turn_strength(base_strength: int, layers: dict, side: str) -> tuple:
    """九转只负责识别时机；三层校验只调整其强度，不改写九转状态或综合策略。"""
    layers = layers if isinstance(layers, dict) else {}
    system = layers.get("系统层（趋势+指标）") or {}
    tool = layers.get("工具层（斐波那契反应）") or {}
    timing = layers.get("时机层（九转+量价+Fib）") or {}

    system_state = str(system.get("状态") or "")
    system_ok = bool(system.get("通过"))
    timing_ok = bool(timing.get("通过"))
    # 时机层总「通过」是买/卖侧 OR 汇总；强度使用独立方向字段，
    # 避免一侧九转借用另一侧确认。旧缓存/旧测试数据缺字段时再按状态文案兼容。
    timing_state = str(timing.get("状态") or "")
    side_timing_key = "买侧通过" if side == "buy" else "卖侧通过"
    if side_timing_key in timing:
        timing_aligned = timing_ok and bool(timing.get(side_timing_key))
    else:
        timing_aligned = timing_ok and (
            (side == "buy" and timing_state.startswith("买侧确认："))
            or (side == "sell" and timing_state.startswith("卖侧确认："))
        )
    tool_ok = bool(tool.get("通过"))

    # 系统层必须与九转方向一致；空头系统层不能给买侧九转加分，反之亦然。
    if side == "buy":
        system_aligned = system_ok and "空头趋势" not in system_state and "强空头" not in system_state
        tool_aligned = tool_ok
    elif side == "sell":
        system_aligned = system_ok and ("空头趋势" in system_state or "强空头" in system_state)
        # 当前斐波那契工具层只输出买侧反应确认，卖侧不把它误当作反向证据。
        tool_aligned = False
    else:
        return max(0, min(5, int(base_strength))), "无方向，不调整"

    score = int(base_strength)
    score += 1 if system_aligned else -1
    score += 1 if tool_aligned else 0
    score += 1 if timing_aligned else -1

    # 买侧只有三层全部通过才允许达到 5/5；卖侧当前缺少对称的 Fib 卖侧层，封顶 4/5。
    all_buy_layers = side == "buy" and system_aligned and tool_aligned and timing_aligned
    score = max(1, min(5 if all_buy_layers else 4, score))
    detail = (
        f"三层强度修正：系统层{'通过' if system_aligned else '未确认/方向不符'}，"
        f"工具层{'通过' if tool_aligned else ('卖侧暂不计分' if side == 'sell' else '未确认')}，"
        f"时机层{'同向通过' if timing_aligned else ('方向不符' if timing_ok else '未通过')}"
    )
    return score, detail


from nine_turn import calc_nine_turn_display
from db import get_conn, db_lock
from daily_store import store_daily_bars
import symbols
import watchlist_store

logger = logging.getLogger(__name__)
fetcher = DataFetcher()

# ----------------------------------------------------------------------
#  默认看板（两档）
#  - USER：普通用户 / 未登录精简默认
#  - ADMIN：管理员默认全量（原完整关注列表 + TSLA）
#  - WATCHLIST：兼容旧代码，等同 USER
# ----------------------------------------------------------------------
WATCHLIST_USER_DEFAULT = {
    '000001': '上证指数',
    '159501': '纳指ETF嘉实',
    '399300': '沪深300',
    'TSLA': '特斯拉',
    'SPCX': 'SpaceX',
    'NVDA': '英伟达',
    'WTI': '原油WTI',
}

WATCHLIST_ADMIN_DEFAULT = {
    'OUST': 'Ouster', 'FLY': 'Firefly Aerospace', 'SPCX': 'SpaceX',
    'FIGR': 'Figure Technology', 'MU': '美光科技', 'VCX': 'Fundrise Innovation Fund',
    'ETN': '伊顿', 'GEV': 'GE Vernova', 'HIMS': 'Hims & Hers', 'APP': 'AppLovin',
    'ICE': '洲际交易所', 'SMH': '半导体指数ETF', 'VGT': '领航信息技术',
    'JEPI': '摩根JEPi', 'GOOG': '谷歌C', 'LITE': 'Lumentum',
    'ASTS': 'AST SpaceMobile', 'FCX': 'Freeport-McMoRan', 'ASM': 'ASM International',
    'EUV': 'EUV', 'WTI': '原油WTI', 'AVGO': '博通', 'NVDA': '英伟达', 'INTC': '英特尔',
    'TSLA': '特斯拉',
    '600887': '伊利股份', '600111': '北方稀土', '601899': '紫金矿业',
    '159880': '有色ETF鹏华', '518850': '黄金ETF华夏', '560710': '船舶ETF富国', '159985': '豆粕ETF',
    '159501': '纳指ETF嘉实', '562500': '机器人ETF华夏', '513310': '中韩半导体ETF华泰柏瑞',
    '000001': '上证指数', '399300': '沪深300',
}

WATCHLIST = dict(WATCHLIST_USER_DEFAULT)


# ----------------------------------------------------------------------
#  按用户的自选看板（sqlite / Supabase 持久化）
#  未登录 → 精简默认；管理员无自选 → 全量管理员默认；普通用户清空后不回退。
# ----------------------------------------------------------------------
def get_user_watchlist_symbols(user_id, access_token: str = None) -> list:
    """返回 [(symbol, name), ...]，按 sort_order, created_at 升序。须尽量带 access_token 以通过 RLS。"""
    try:
        items = watchlist_store.get_items(user_id, access_token)
        return items if items else []
    except Exception:
        # 读库失败时不要伪装成「用户删光了」，交由上层降级
        raise


def add_user_watchlist(user_id: int, symbol: str, name: str = "") -> bool:
    symbol = (symbol or "").strip()
    if not symbol:
        return False
    norm = symbols.normalize_symbol(symbol)
    ok = watchlist_store.add(user_id, norm["symbol"], name or "", norm["market"], "")
    # 让该用户看板缓存立即失效，下一次请求会即时重算（修复"添加后不刷新"）
    _invalidate_cache(user_id)
    return ok


def remove_user_watchlist(user_id: int, symbol: str) -> bool:
    symbol = (symbol or "").strip().upper()
    ok = watchlist_store.remove(user_id, symbol)
    # 同上：删除后让看板缓存立即失效
    _invalidate_cache(user_id)
    return ok


def _invalidate_cache(user_id) -> None:
    """使某用户的看板缓存失效（增删自选后调用）。"""
    caches = globals().get("_CACHES")
    if caches is None or user_id is None:
        return
    uid = str(user_id)
    for k in (
        user_id, uid,
        f"admin_default:{uid}", f"admin_default:{user_id}",
        f"user_fallback:{uid}", f"user_fallback:{user_id}",
    ):
        caches.pop(k, None)


def invalidate_user_cache(user_id) -> None:
    """对外接口：添加/删除自选后调用，确保下次看板请求拿到最新列表。"""
    _invalidate_cache(user_id)


def resolve_watchlist_items(user_id=None, is_admin: bool = False, access_token: str = None) -> list:
    """有用户自选用自选；否则管理员全量默认 / 其他精简默认。"""
    if user_id:
        items = get_user_watchlist_symbols(user_id, access_token)
        if items:
            return items
        if is_admin:
            return list(WATCHLIST_ADMIN_DEFAULT.items())
        return list(WATCHLIST_USER_DEFAULT.items())
    return list(WATCHLIST_USER_DEFAULT.items())


# 新高新低检测窗口（天数，从大到小）
HIGH_LOW_WINDOWS = [
    (99999, '历史新高'),
    (250, '近一年新高'),
    (120, '近半年新高'),
    (60, '近60天新高'),
    (30, '近30天新高'),
    (20, '近20天新高'),
    (10, '近10天新高'),
    (5, '近5天新高'),
]

LOW_WINDOWS = [
    (250, '近一年新低'),
    (120, '近半年新低'),
    (60, '近60天新低'),
    (30, '近30天新低'),
    (20, '近20天新低'),
    (10, '近10天新低'),
    (5, '近5天新低'),
]

# 持仓定位：压舱石(稳健蓝筹/指数/宽基ETF) / 高赔率(高成长科技) / 周期弹性(有色/原油/矿业) / 卫星仓(投机小仓)
# 不同定位用不同估值算法（见 ROLE_VAL_CONFIG）。
STOCK_ROLE = {
    # 压舱石：稳健蓝筹、宽基/行业ETF、指数
    '000001': '压舱石', '399300': '压舱石', '600887': '压舱石', 'GOOG': '压舱石',
    'ICE': '压舱石', 'ETN': '压舱石', 'VCX': '压舱石', 'SMH': '压舱石', 'VGT': '压舱石',
    'JEPI': '压舱石', '159501': '压舱石', '518850': '压舱石',
    # 高赔率：高成长科技/半导体
    'NVDA': '高赔率', 'MU': '高赔率', 'AVGO': '高赔率', 'ASM': '高赔率', 'APP': '高赔率',
    'HIMS': '高赔率', 'GEV': '高赔率', 'LITE': '高赔率', '562500': '高赔率', '513310': '高赔率',
    # 周期弹性：有色/原油/矿业/周期品
    '600111': '周期弹性', '601899': '周期弹性', 'FCX': '周期弹性', 'WTI': '周期弹性',
    '159880': '周期弹性', '560710': '周期弹性', '159985': '周期弹性', 'INTC': '周期弹性',
    # 卫星仓：投机/高方差小仓
    'OUST': '卫星仓', 'FLY': '卫星仓', 'SPCX': '卫星仓', 'FIGR': '卫星仓',
    'ASTS': '卫星仓', 'EUV': '卫星仓',
}
DEFAULT_ROLE = '压舱石'

# 各定位的估值算法配置
#   method='ma'  : 收盘价相对均线偏离度，over/under 为高估/低估阈值（小数）
#   method='pct' : 收盘价在近 window 日区间的分位数，over/under 为高估/低估分位阈值
ROLE_VAL_CONFIG = {
    '压舱石':   {'method': 'ma',  'ma': 250, 'over': 0.08,  'under': -0.08},
    '高赔率':   {'method': 'ma',  'ma': 250, 'over': 0.35,  'under': -0.35},
    '周期弹性': {'method': 'ma',  'ma': 120, 'over': 0.18,  'under': -0.18},
    '卫星仓':   {'method': 'pct', 'window': 250, 'over': 0.80, 'under': 0.20},
}


@dataclass
class StockStatus:
    """单只股票状态"""
    code: str
    name: str
    market: str
    price: float = 0
    bar_date: str = ""  # 现价对应的K线交易日 YYYY-MM-DD
    bar_stale: bool = False
    bar_count: int = 0  # 明显落后于应有交易日
    change_1d: float = 0          # 当日涨跌幅%（最近一根K线相对前一根）
    change_5d: float = 0          # 近5日涨跌幅%
    signal: str = "观望"          # 兼容旧字段：操盘动作（汇总用）
    signal_color: str = "gray"    # 操盘动作颜色
    trend: str = ""
    # 结构化三列：时机 / 趋势过滤 / 操盘动作
    timing: str = "—"             # 九转时机
    timing_color: str = "gray"
    trend_filter: str = "—"       # 趋势过滤（系统层）
    trend_filter_color: str = "gray"
    action: str = "观望"          # 操盘动作（综合）
    action_color: str = "gray"
    action_reason: str = ""       # 一句话理由
    action_strength: int = 0      # 非观望动作强度 1~5（0=观望不展示）
    action_side: str = ""         # buy / sell / ""
    nine_turn: str = "无"         # 九转状态（日级|月级 合并文本）
    nine_turn_dir: str = "none"   # down/up/none（主级别方向）
    nine_turn_level: str = "日"   # 主级别：月/日
    nine_turn_daily: str = "日·无九转信号"
    nine_turn_monthly: str = "月·—"
    nine_turn_daily_state: str = "none"
    nine_turn_monthly_state: str = "none"
    nine_turn_complete: bool = False
    nine_turn_completing: bool = False
    high_low: str = "—"           # 新高新低状态（最大幅度）
    high_low_type: str = "none"   # high/low/none
    role: str = "压舱石"          # 持仓定位：压舱石/高赔率/周期弹性/卫星仓
    valuation: str = "合理"       # 估值状态：低估/高估/合理
    valuation_type: str = "fair"  # under/over/fair
    valuation_detail: str = ""    # 估值依据（如 "MA250 -8%" / "分位85%"）
    analyst_target: object = None  # 参考价：个股=去极值分析师均价；基金=NAV float | None
    analyst_upside_pct: object = None  # 相对现价涨幅空间% | None
    crowding_pct: object = None    # A股成交量历史分位；美股复合评分×100（非历史分位）
    crowding_level: str = ""       # 正常/偏高/高/极端
    crowding_speed: str = ""       # 平稳/上升/快速上升/下降 或 空头来源说明
    short_pct_float: object = None # 美股：空头占流通 %
    short_interest: object = None  # 美股：官方空头持仓股数
    float_shares: object = None   # 美股：流通股数
    short_history: list = field(default_factory=list) # 美股：官方空头历史
    days_to_cover: object = None   # 美股：回补天数
    crowding_source: str = ""      # 数据来源与滞后说明
    error: str = ""


def _detect_high_low(df: pd.DataFrame) -> tuple:
    """
    检测新高/新低状态，只返回最大幅度的那个

    Returns: (状态文本, 类型high/low/none)
    """
    if len(df) < 5:
        return ("—", "none")

    cur_close = df['close'].iloc[-1]
    n = len(df)

    # 检测新高（从大到小，取第一个满足的）
    for window, label in HIGH_LOW_WINDOWS:
        lookback = min(window, n - 1)  # 不含当前日
        if lookback < 1:
            continue
        window_data = df['close'].iloc[:-1].tail(lookback)
        if len(window_data) > 0 and cur_close > window_data.max():
            return (label, "high")

    # 检测新低
    for window, label in LOW_WINDOWS:
        lookback = min(window, n - 1)
        if lookback < 1:
            continue
        window_data = df['close'].iloc[:-1].tail(lookback)
        if len(window_data) > 0 and cur_close < window_data.min():
            return (label, "low")

    return ("—", "none")


def _pct_rank(closes, window: int, close: float) -> float:
    win = closes.tail(min(window, len(closes)))
    if win is None or len(win) < 5:
        return 0.5
    return float((win.values <= close).sum()) / float(len(win))


def _auto_style(df: pd.DataFrame) -> str:
    """用近250日波动与最大回撤自动分型：稳定/成长/周期/高波动。"""
    closes = df['close'].astype(float)
    n = len(closes)
    if n < 30:
        return "成长"
    ret = closes.pct_change().dropna()
    win = ret.tail(min(250, len(ret)))
    vol = float(win.std()) if len(win) else 0.02
    cwin = closes.tail(min(250, n))
    peak = cwin.cummax()
    dd = float(((cwin / peak) - 1.0).min()) if len(cwin) else 0.0
    if vol >= 0.035 or dd <= -0.50:
        return "高波动"
    if vol <= 0.012 and dd >= -0.22:
        return "稳定"
    if dd <= -0.32 and vol >= 0.018:
        return "周期"
    return "成长"


def _ma250_context(df: pd.DataFrame) -> dict:
    closes = df['close'].astype(float)
    n = len(closes)
    close = float(closes.iloc[-1])
    win = 250 if n >= 250 else max(20, n)
    ma_s = closes.rolling(win, min_periods=min(60, win)).mean()
    ma = float(ma_s.iloc[-1]) if pd.notna(ma_s.iloc[-1]) else float(closes.mean())
    slope = None
    valid = ma_s.dropna()
    if len(valid) >= 61 and float(valid.iloc[-61]) > 0:
        slope = float(valid.iloc[-1]) / float(valid.iloc[-61]) - 1.0
    elif len(valid) >= 21 and float(valid.iloc[0]) > 0:
        slope = float(valid.iloc[-1]) / float(valid.iloc[0]) - 1.0
    if slope is None or (isinstance(slope, float) and (slope != slope)):
        slope = 0.0
        slope_tag = "横盘"
    elif slope > 0.03:
        slope_tag = "上升"
    elif slope < -0.03:
        slope_tag = "下降"
    else:
        slope_tag = "横盘"
    z = 0.0
    diff = (closes - ma_s).dropna()
    if len(diff) >= 20 and ma > 0:
        sd = float(diff.std())
        if sd > 1e-9:
            z = (close - ma) / sd
    pct_1y = _pct_rank(closes, 252, close)
    # 5年分位需要足够长历史，否则与1年重复，无参考价值
    pct_5y = _pct_rank(closes, 1250, close) if n >= 600 else None
    hi_52 = float(closes.tail(min(252, n)).max())
    dd_52 = (close / hi_52 - 1.0) if hi_52 > 0 else 0.0
    return {
        "ma": ma, "slope": slope or 0.0, "slope_tag": slope_tag, "z": z,
        "pct_1y": pct_1y, "pct_5y": pct_5y, "dd_52": dd_52, "close": close,
        "style": _auto_style(df), "bars": n,
    }


def _calc_valuation(df: pd.DataFrame, role: str = DEFAULT_ROLE) -> tuple:
    """估值：MA250偏离 + 斜率 + 1Y/5Y分位 + Z-score。新高不直接判高估，新低不直接判低估。"""
    ctx = _ma250_context(df)
    style = ctx["style"]
    z, slope_tag = ctx["z"], ctx["slope_tag"]
    p1, p5 = ctx["pct_1y"], ctx["pct_5y"]
    dev = (ctx["close"] - ctx["ma"]) / ctx["ma"] if ctx["ma"] else 0.0
    # 5年分位仅周期股且历史足够时展示（一年低、五年高才有赔率含义）
    show_5y = (p5 is not None) and (style == "周期" or (p5 is not None and abs((p5 or 0) - p1) >= 0.08))
    parts = [f"MA250{dev*100:+.0f}%", f"斜率{slope_tag}", f"Z{z:+.1f}", f"1Y分位{p1*100:.0f}%"]
    if show_5y:
        parts.append(f"5Y分位{p5*100:.0f}%")
    parts.append(style)
    detail = " ".join(parts)
    # 新低 + 均线下降：下跌趋势，不标「低估可买」
    if p1 <= 0.12 and slope_tag == "下降":
        return ("合理", "fair", detail)
    # 新高 + 均线上升：趋势未坏，不标「高估该卖」
    if p1 >= 0.92 and slope_tag == "上升":
        return ("合理", "fair", detail)

    # Z 为主，分位与斜率纠偏
    if z <= -2 and slope_tag != "下降" and (p5 is None or p5 <= 0.40):
        return ("低估", "under", detail)
    if z <= -1 and slope_tag == "上升" and p1 <= 0.35:
        return ("低估", "under", detail)
    if z >= 2 and slope_tag != "上升" and (p5 is not None and p5 >= 0.70):
        return ("高估", "over", detail)
    if z >= 1.5 and slope_tag == "下降" and p1 >= 0.80:
        return ("高估", "over", detail)
    # 稳定型对偏离更敏感
    if style == "稳定" and abs(dev) >= 0.15:
        return (("高估", "over", detail) if dev > 0 else ("低估", "under", detail))
    return ("合理", "fair", detail)




_SHORT_CACHE = {}
_SHORT_TTL = 3600 * 12  # 12 小时，半月数据不需要频繁拉
_SHORT_FAILURE_TTL = 300  # 数据源故障短暂负缓存，避免每次看板请求重试
_SHORT_REFRESHING = set()
_SHORT_REFRESH_LOCK = threading.Lock()
_SHORT_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="short-crowding")
_FLOAT_SHARES_CACHE = {}
_FLOAT_SHARES_TTL = 3600 * 24


def _fetch_float_shares(code: str):
    """从 Yahoo Finance defaultKeyStatistics 读取公开流通股数；失败时不以总股本替代。"""
    import time
    code = str(code or "").strip().upper()
    if not code:
        return None
    cached = _FLOAT_SHARES_CACHE.get(code)
    if cached and time.time() - cached.get("ts", 0) < _FLOAT_SHARES_TTL:
        return cached.get("value")
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    for domain in ("query2.finance.yahoo.com", "query1.finance.yahoo.com"):
        try:
            response = fetcher.session.get(
                f"https://{domain}/v10/finance/quoteSummary/{code}",
                params={"modules": "defaultKeyStatistics", "corsDomain": "finance.yahoo.com"},
                headers=headers, timeout=5,
            )
            if response.status_code != 200:
                continue
            results = (response.json().get("quoteSummary") or {}).get("result") or []
            if not results:
                continue
            stats = results[0].get("defaultKeyStatistics") or {}
            raw = stats.get("floatShares")
            value = raw.get("raw") if isinstance(raw, dict) else raw
            value = float(value)
            if value > 0 and np.isfinite(value):
                _FLOAT_SHARES_CACHE[code] = {"ts": time.time(), "value": value}
                return value
        except Exception:
            continue
    # 不缓存失败结果，避免 Yahoo 临时限流导致整整一天都拿不到流通股数据。
    return None


def _compute_short_pct_float(short_interest, float_shares):
    """空头持仓量 / 流通股数 × 100，返回百分数。"""
    try:
        short_shares = float(short_interest)
        float_count = float(float_shares)
        if not np.isfinite(short_shares) or not np.isfinite(float_count) or short_shares < 0 or float_count <= 0:
            return None
        return round(short_shares / float_count * 100.0, 4)
    except (TypeError, ValueError):
        return None


def _compute_short_composite(short_pct_float, days_to_cover):
    """Short % Float（百分数）转比例后乘以 DTC；缺任一项不生成复合分。"""
    try:
        pct = float(short_pct_float)
        days = float(days_to_cover)
        if not np.isfinite(pct) or not np.isfinite(days) or pct < 0 or days <= 0 or days >= 999.99:
            return None
        return round((pct / 100.0) * days, 4)
    except (TypeError, ValueError):
        return None


def _short_composite_level(score):
    """复合分阈值：沿用既有 0.5 / 1 / 2 分级。"""
    if score is None:
        return "数据不足"
    if score >= 2.0:
        return "极端"
    if score >= 1.0:
        return "高"
    if score >= 0.5:
        return "偏高"
    return "正常"


def _enrich_short_crowding(data: dict, code: str = "") -> dict:
    """统一生成美股空头复合拥挤度；缺少任一原始指标时明确留空。"""
    result = dict(data or {})
    if result.get("short_pct_float") is None and result.get("short_interest") is not None and code:
        float_shares = _fetch_float_shares(code)
        pct = _compute_short_pct_float(result.get("short_interest"), float_shares)
        if pct is not None:
            result["short_pct_float"] = pct
            result["float_shares"] = float_shares
            result["float_source"] = "Yahoo Finance defaultKeyStatistics"
            base_source = result.get("source") or "官方空头持仓"
            result["source"] = f"{base_source} · 流通股数：Yahoo Finance"
    score = _compute_short_composite(
        result.get("short_pct_float"), result.get("days_to_cover")
    )
    result["composite"] = score
    result["metric_type"] = "short_composite_score" if score is not None else "short_interest_incomplete"
    result["crowding_level"] = _short_composite_level(score)
    return result


def _refresh_short_cache(code: str) -> None:
    """后台更新官方空头数据；外部数据源绝不阻塞看板主链路。"""
    key = str(code or "").strip().upper()
    try:
        data = _enrich_short_crowding(_fetch_us_short_interest(key), key)
        status = str((data or {}).get("status") or "")
        ttl = _SHORT_FAILURE_TTL if status in ("source_error", "provider_error") else _SHORT_TTL
        _SHORT_CACHE[key] = {"ts": time.time(), "ttl": ttl, "data": data or {}}
    except Exception as exc:
        _SHORT_CACHE[key] = {
            "ts": time.time(), "ttl": _SHORT_FAILURE_TTL,
            "data": {"status": "source_error", "source": "FINRA/Nasdaq",
                     "message": f"后台数据源暂不可用：{type(exc).__name__}"},
        }
    finally:
        with _SHORT_REFRESH_LOCK:
            _SHORT_REFRESHING.discard(key)


def _get_cached_short(code: str) -> dict:
    """只读缓存并异步触发更新；调用方始终快速返回，不等待 FINRA/Nasdaq/Yahoo。"""
    key = str(code or "").strip().upper()
    if not key:
        return {}
    now = time.time()
    hit = _SHORT_CACHE.get(key)
    if hit:
        ttl = float(hit.get("ttl") or _SHORT_TTL)
        if now - float(hit.get("ts") or 0) < ttl:
            return hit.get("data") or {}
    # 过期数据可先继续展示，同时单飞刷新，避免同一股票重复打外部接口。
    with _SHORT_REFRESH_LOCK:
        if key not in _SHORT_REFRESHING:
            _SHORT_REFRESHING.add(key)
            try:
                _SHORT_EXECUTOR.submit(_refresh_short_cache, key)
            except Exception:
                _SHORT_REFRESHING.discard(key)
    return (hit or {}).get("data") or {}


_FINRA_TOKEN_CACHE = {"token": None, "expires_at": 0}


def _get_finra_access_token() -> str:
    """Get/cache a FINRA OAuth token using a free Public API Credential."""
    import os
    import time
    import requests

    client_id = os.getenv("FINRA_API_CLIENT_ID", "").strip()
    client_secret = os.getenv("FINRA_API_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        raise RuntimeError("缺少 FINRA_API_CLIENT_ID / FINRA_API_CLIENT_SECRET（免费 Public Credential）")

    now = time.time()
    if _FINRA_TOKEN_CACHE.get("token") and now < _FINRA_TOKEN_CACHE.get("expires_at", 0) - 60:
        return _FINRA_TOKEN_CACHE["token"]

    response = requests.post(
        "https://ews.fip.finra.org/fip/rest/ews/oauth2/access_token",
        params={"grant_type": "client_credentials"},
        auth=(client_id, client_secret),
        timeout=8,
    )
    if response.status_code != 200:
        raise RuntimeError(f"FINRA OAuth HTTP {response.status_code}")
    payload = response.json() or {}
    token = payload.get("access_token")
    if not token:
        raise RuntimeError("FINRA OAuth 响应缺少 access_token")
    expires_in = int(payload.get("expires_in") or 1800)
    _FINRA_TOKEN_CACHE.update({"token": token, "expires_at": now + min(expires_in, 1800)})
    return token


def _fetch_finra_short_interest(code: str) -> dict:
    """FINRA consolidated short interest: cross-exchange, bi-monthly official positions."""
    import requests
    code = str(code or "").strip().upper()
    token = _get_finra_access_token()
    url = "https://api.finra.org/data/group/otcMarket/name/consolidatedShortInterest"
    body = {
        "compareFilters": [
            {"compareType": "EQUAL", "fieldName": "symbolCode", "fieldValue": code}
        ],
        "fields": [
            "symbolCode", "issueName", "settlementDate",
            "currentShortPositionQuantity", "previousShortPositionQuantity",
            "averageDailyVolumeQuantity", "daysToCoverQuantity",
        ],
        "limit": 1000,
    }
    response = requests.post(
        url, json=body,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": "application/json"},
        timeout=12,
    )
    if response.status_code == 204:
        rows = []
    elif response.status_code != 200:
        raise RuntimeError(f"FINRA consolidatedShortInterest HTTP {response.status_code}")
    else:
        payload = response.json()
        rows = payload if isinstance(payload, list) else (payload.get("data") or payload.get("results") or [])

    history = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            settlement = _normalize_short_date(row.get("settlementDate"))
            shares_raw = row.get("currentShortPositionQuantity")
            if not settlement or shares_raw in (None, ""):
                continue
            shares = float(shares_raw)
            if shares < 0:
                continue
            avg_raw = row.get("averageDailyVolumeQuantity")
            avg_volume = float(avg_raw) if avg_raw not in (None, "") else None
            days_raw = row.get("daysToCoverQuantity")
            days = (shares / avg_volume) if avg_volume and avg_volume > 0 else (
                float(days_raw) if days_raw not in (None, "") else None
            )
            # FINRA 用 999.99 表示无法可靠计算 DTC（通常是平均成交量为零）。
            if days is not None and (not np.isfinite(days) or days >= 999.99 or days < 0):
                days = None
            history.append({
                "date": settlement,
                "short_interest": shares,
                "previous_short_interest": float(row.get("previousShortPositionQuantity") or 0),
                "avg_volume": avg_volume,
                "days_to_cover": round(days, 2) if days is not None and days >= 0 else None,
            })
        except (TypeError, ValueError):
            continue

    history = sorted({item["date"]: item for item in history}.values(), key=lambda item: item["date"])
    if not history:
        return {
            "status": "no_records", "source": "FINRA 官方合并空头持仓",
            "message": f"FINRA 没有返回 {code} 最近 12 个月的合并空头持仓记录。",
            "history": [],
        }
    latest = history[-1]
    return {
        "status": "ok",
        "short_interest": latest["short_interest"],
        "avg_volume": latest.get("avg_volume"),
        "days_to_cover": latest.get("days_to_cover"),
        "short_pct_float": None,
        "composite": None,
        "settlement_date": latest["date"],
        "history": history[-24:],
        "source": "FINRA 官方合并空头持仓",
    }


def _normalize_short_date(value) -> str:
    """将 Nasdaq/FINRA OTC 的结算日期统一为 YYYY-MM-DD。"""
    from datetime import datetime
    raw = str(value or "").strip()
    if not raw:
        return ""
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d", "%m-%d-%Y"):
        try:
            return datetime.strptime(raw[:10], fmt).date().isoformat()
        except ValueError:
            continue
    try:
        return pd.to_datetime(raw, errors="coerce").strftime("%Y-%m-%d")
    except Exception:
        return raw[:10]


_LISTING_EXCHANGE_CACHE = {"loaded_at": 0, "symbols": {}}
_LISTING_EXCHANGE_TTL = 60 * 60 * 12
_LISTING_EXCHANGE_LOCK = threading.Lock()


def _symbol_lookup_keys(value: str) -> set:
    value = str(value or "").strip().upper()
    if not value:
        return set()
    keys = {value}
    # Nasdaq screener and user-entered tickers sometimes differ in class separators.
    keys.add(value.replace(".", "-"))
    keys.add(value.replace("-", "."))
    return keys


def _fetch_listing_exchange(code: str) -> str:
    """Resolve primary listing venue from Nasdaq's public US stock screener.

    Returns NASDAQ, NYSE, AMEX, or UNKNOWN. The screener is a public operational
    endpoint (not a formal SLA API), so failures fail closed and are not cached.
    """
    import requests
    import time

    code = str(code or "").strip().upper()
    if not code:
        return "UNKNOWN"
    now = time.time()
    cached = _LISTING_EXCHANGE_CACHE
    if now - cached.get("loaded_at", 0) < _LISTING_EXCHANGE_TTL:
        for key in _symbol_lookup_keys(code):
            venue = cached.get("symbols", {}).get(key)
            if venue:
                return venue
        return "UNKNOWN"

    with _LISTING_EXCHANGE_LOCK:
        cached = _LISTING_EXCHANGE_CACHE
        now = time.time()
        if now - cached.get("loaded_at", 0) < _LISTING_EXCHANGE_TTL:
            for key in _symbol_lookup_keys(code):
                venue = cached.get("symbols", {}).get(key)
                if venue:
                    return venue
            return "UNKNOWN"

        symbols = {}
        headers = {
            "User-Agent": "Mozilla/5.0",
            "Accept": "application/json,text/plain,*/*",
            "Origin": "https://www.nasdaq.com",
            "Referer": "https://www.nasdaq.com/market-activity/stocks/screener",
        }
        try:
            for exchange in ("NASDAQ", "NYSE", "AMEX"):
                offset = 0
                while True:
                    response = requests.get(
                        "https://api.nasdaq.com/api/screener/stocks",
                        params={"tableonly": "true", "limit": 5000, "offset": offset,
                                "exchange": exchange, "download": "true"},
                        headers=headers, timeout=20,
                    )
                    response.raise_for_status()
                    payload = response.json() or {}
                    data = payload.get("data") or {}
                    rows = data.get("rows") or []
                    if not isinstance(rows, list):
                        raise ValueError("Nasdaq screener rows 格式异常")
                    for row in rows:
                        if not isinstance(row, dict):
                            continue
                        for key in _symbol_lookup_keys(row.get("symbol")):
                            symbols[key] = exchange
                    total = int(data.get("totalrecords") or len(rows))
                    offset += len(rows)
                    if not rows or offset >= total or len(rows) < 5000:
                        break
            if not symbols:
                raise ValueError("Nasdaq screener 未返回交易所股票列表")
            _LISTING_EXCHANGE_CACHE.update({"loaded_at": now, "symbols": symbols})
        except Exception:
            # Do not cache a partial/failed universe; next request can retry.
            return "UNKNOWN"

    for key in _symbol_lookup_keys(code):
        venue = _LISTING_EXCHANGE_CACHE["symbols"].get(key)
        if venue:
            return venue
    return "UNKNOWN"


def _fetch_nasdaq_short_interest(code: str) -> dict:
    """Nasdaq 官方半月度空头报告，仅用于 Nasdaq primary-listed securities。"""
    import requests

    url = f"https://api.nasdaq.com/api/quote/{code}/short-interest?assetclass=stocks"
    response = requests.get(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        timeout=8,
    )
    if response.status_code != 200:
        return {"status": "provider_error", "source": "Nasdaq 官方空头报告",
                "message": f"Nasdaq HTTP {response.status_code}", "history": []}
    payload = response.json() or {}
    rows = payload.get("data", {}).get("shortInterestTable", {}).get("rows", []) or []

    def _num(value):
        raw = str(value or "").replace(",", "").replace("$", "").strip()
        return float(raw) if raw else 0.0

    history = []
    for row in rows:
        try:
            report_date = _normalize_short_date(row.get("settlementDate"))
            shares = _num(row.get("interest"))
            avg_volume = _num(row.get("avgDailyShareVolume"))
            reported_days = _num(row.get("daysToCover"))
            days = shares / avg_volume if avg_volume > 0 else reported_days
            if report_date and shares >= 0:
                history.append({
                    "date": report_date, "short_interest": shares,
                    "avg_volume": avg_volume or None,
                    "days_to_cover": round(days, 2) if days > 0 else None,
                })
        except (TypeError, ValueError):
            continue
    history = sorted({item["date"]: item for item in history}.values(),
                     key=lambda item: item["date"])
    if not history:
        return {"status": "no_records", "source": "Nasdaq 官方空头报告",
                "message": f"Nasdaq 没有返回 {code} 的官方空头报告。", "history": []}
    latest = history[-1]
    return {
        "status": "ok", "short_interest": latest["short_interest"],
        "avg_volume": latest.get("avg_volume"),
        "days_to_cover": latest.get("days_to_cover"),
        "short_pct_float": None, "composite": None,
        "settlement_date": latest["date"], "history": history[-24:],
        "source": "Nasdaq 官方空头报告", "provider": "nasdaq",
        "listing_exchange": "NASDAQ", "metric_type": "days_to_cover",
    }


def _fetch_us_short_interest(code: str) -> dict:
    """先查 FINRA 全市场合并空头持仓；Nasdaq 公共页面作为 Nasdaq 个股补充来源。"""
    code = str(code or "").strip().upper()
    if not code:
        return {"status": "invalid_symbol", "message": "股票代码为空。", "history": []}

    # FINRA 是跨交易所合并源；先查 FINRA，成功时无需再扫描 Nasdaq 全市场股票列表。
    # 交易所识别只在 FINRA 无结果时用于判断能否使用 Nasdaq 个股补充源。
    venue = "UNKNOWN"
    finra_error = ""
    try:
        result = _fetch_finra_short_interest(code)
        if result.get("status") == "ok":
            result["provider"] = "finra_consolidated"
            result["metric_type"] = "days_to_cover"
            result["source"] = "FINRA 官方合并空头持仓"
            return result
        finra_error = result.get("message") or "FINRA 未返回匹配记录"
    except Exception as exc:
        finra_error = f"FINRA 查询失败：{type(exc).__name__}"

    venue = _fetch_listing_exchange(code)
    # Nasdaq 的公开个股页面作为补充，不能把 Nasdaq 数据套到 NYSE/AMEX 股票。
    if venue == "NASDAQ":
        try:
            result = _fetch_nasdaq_short_interest(code)
            if result.get("status") == "ok":
                result["listing_exchange"] = venue
                result["provider"] = "nasdaq"
                result["metric_type"] = "days_to_cover"
                result["source"] = "Nasdaq 官方空头报告"
                return result
            nasdaq_error = result.get("message") or "Nasdaq 未返回官方报告"
        except Exception as exc:
            nasdaq_error = f"Nasdaq 请求失败：{type(exc).__name__}"
        return {
            "status": "no_records", "source": "FINRA / Nasdaq 官方空头报告",
            "provider": None, "listing_exchange": venue,
            "message": f"{code} 未取得官方空头持仓记录。{finra_error}；{nasdaq_error}",
            "history": [],
        }

    return {
        "status": "no_records" if finra_error else "source_error",
        "source": "FINRA 官方合并空头持仓",
        "provider": "finra_consolidated",
        "listing_exchange": venue if venue != "UNKNOWN" else None,
        "message": f"{code} 未取得 FINRA 官方合并空头持仓记录：{finra_error or '未知原因'}",
        "history": [],
    }


def _fetch_volume_only(code: str) -> "pd.Series | None":
    """专门取成交量。美股走 Stooq，A股走腾讯。失败返回 None。"""
    try:
        import data_fetcher
        f = data_fetcher.DataFetcher()
        is_cn = str(code).isdigit() or str(code).upper().startswith(("SH", "SZ", "BJ"))
        if is_cn:
            df = f.fetch_cn_stock(code, days=250)
        else:
            try:
                df = f._fetch_stooq(code, days=250)
            except Exception:
                df = f._fetch_us_stock_nasdaq(code, days=250)
        if df is not None and "volume" in df.columns and len(df) >= 20:
            vol = df["volume"].astype(float)
            if (vol > 0).sum() >= 20:
                return vol
    except Exception:
        pass
    return None


def compute_stock_status_from_df(code: str, name: str, df) -> StockStatus:
    """从已有 OHLCV DataFrame 计算看板状态（不访问网络）。冷备 parquet 还原 JSON 用。"""
    market = '美股' if not str(code).isdigit() else 'A股'
    status = StockStatus(code=code, name=name or code, market=market)
    status.role = STOCK_ROLE.get(code, DEFAULT_ROLE)
    try:
        if df is None or len(df) < 10:
            status.error = f"数据不足({0 if df is None else len(df)}根)"
            return status
        # 统一列名
        colmap = {c.lower(): c for c in df.columns}
        rename = {}
        for need in ('date', 'open', 'high', 'low', 'close', 'volume'):
            if need not in df.columns and need in colmap:
                rename[colmap[need]] = need
        if rename:
            df = df.rename(columns=rename)
        df = df.copy()
        if 'date' in df.columns:
            df['date'] = pd.to_datetime(df['date'], errors='coerce')
            df = df.dropna(subset=['date', 'close']).sort_values('date').reset_index(drop=True)
        if len(df) < 10:
            status.error = f"数据不足({len(df)}根)"
            return status

        last_close = float(df['close'].iloc[-1])
        status.price = round(last_close, 2)
        try:
            _ld = df['date'].iloc[-1]
            status.bar_date = _ld.strftime('%Y-%m-%d') if hasattr(_ld, 'strftime') else str(_ld)[:10]
        except Exception:
            status.bar_date = ""
        status.bar_stale = False

        if len(df) >= 2:
            prev_close = float(df['close'].iloc[-2])
            status.change_1d = round((last_close - prev_close) / prev_close * 100, 2)
        lookback_5 = min(5, len(df) - 1)
        if lookback_5 > 0:
            prev_5 = float(df['close'].iloc[-1 - lookback_5])
            status.change_5d = round((last_close - prev_5) / prev_5 * 100, 2)

        # 拥挤度：美股优先用空头数据，A股用成交量分位
        try:
            is_us = _is_us_crowding_symbol(code, status.market)
            if is_us:
                si = _get_cached_short(code)
                if si:
                    status.days_to_cover = si.get("days_to_cover")
                    status.short_pct_float = si.get("short_pct_float")
                    status.short_interest = si.get("short_interest")
                    status.float_shares = si.get("float_shares")
                    status.short_history = si.get("history") or []
                    status.crowding_source = si.get("source") or ""
                    comp = si.get("composite")
                    days = si.get("days_to_cover")
                    if comp is not None:
                        status.crowding_pct = round(float(comp) * 100, 1)
                        status.crowding_level = _short_composite_level(comp)
                    # 不允许 DTC 单指标冒充复合拥挤度；原始指标仍单独展示。
                    pct_label = si.get("short_pct_float")
                    status.crowding_speed = (
                        f"空头占流通{pct_label if pct_label is not None else '--'}% · "
                        f"回补{days if days is not None else '--'}天"
                    )
                    if si.get("short_pct_float") and si["short_pct_float"] > 10:
                        status.crowding_speed = (status.crowding_speed or "") + " · 次新/小流通盘需结合锁定期和套利盘理解"
            # 美股复合分缺失时可展示成交量活跃度分位，但必须标注为替代参考。
            if not is_us or status.crowding_pct is None:
                vol = None
                if 'volume' in df.columns:
                    vol = df['volume'].astype(float)
                if vol is None or vol.sum() <= 0 or (vol > 0).sum() < 20:
                    vol = _fetch_volume_only(code)
                if vol is not None and len(vol) >= 20:
                    recent = vol.tail(20).mean()
                    hist = vol.tail(min(250, len(vol)))
                    if hist.sum() > 0 and recent > 0:
                        pct = float((hist < recent).mean() * 100)
                        status.crowding_pct = round(pct, 1)
                        if pct >= 95:
                            status.crowding_level = "极端"
                        elif pct >= 80:
                            status.crowding_level = "高"
                        elif pct >= 60:
                            status.crowding_level = "偏高"
                        else:
                            status.crowding_level = "正常"
                        if len(vol) >= 40:
                            prev = vol.iloc[-40:-20].mean()
                            chg = (recent - prev) / prev * 100 if prev > 0 else 0
                            if chg > 30:
                                status.crowding_speed = "快速上升"
                            elif chg > 10:
                                status.crowding_speed = "上升"
                            elif chg < -20:
                                status.crowding_speed = "下降"
                            else:
                                status.crowding_speed = "平稳"
                        status.crowding_source = (
                            "成交量历史分位（替代参考，非空头拥挤度）" if is_us
                            else "成交量历史分位"
                        )
        except Exception:
            pass

        strategy = FujimotoStrategy(total_capital=100000)
        # 看板只展示当前 Fib 位与当前信号；逐日历史重放由分析页单独负责。
        result = strategy.analyze(df, include_fib_history=False)
        status.trend = result.trend.value
        trend_label = getattr(result, "trend_label", "区间震荡") or "区间震荡"
        nt_signal = result.signal.value
        nt = calc_nine_turn_display(df)

        buy_ladder_hit = status.change_5d is not None and status.change_5d <= -15.0
        sell_ladder_hit = status.change_5d is not None and status.change_5d >= 25.0

        if nt.get('conflict'):
            status.timing = "九转背离"
            status.timing_color = "gray"
        elif nt.get('is_complete') and nt.get('direction') == 'down':
            status.timing = "下跌九转·买点"
            status.timing_color = "orange"
        elif nt.get('is_completing') and nt.get('direction') == 'down':
            status.timing = "下跌九转临近"
            status.timing_color = "orange"
        elif nt.get('is_complete') and nt.get('direction') == 'up':
            status.timing = "上涨九转·卖点"
            status.timing_color = "red"
        elif nt.get('is_completing') and nt.get('direction') == 'up':
            status.timing = "上涨九转临近"
            status.timing_color = "red"
        else:
            status.timing = "无明确九转"
            status.timing_color = "gray"

        trend = status.trend or "震荡"
        sys_layer = (result.layers_consistent if isinstance(getattr(result, "layers_consistent", None), dict) else {}).get("系统层（趋势+指标）") or {}
        sys_ok = bool(sys_layer.get("通过"))
        if trend_label == "强势多头":
            status.trend_filter = trend_label
            status.trend_filter_color = "green" if sys_ok else "orange"
        elif trend_label == "震荡多头":
            status.trend_filter = trend_label
            status.trend_filter_color = "green" if sys_ok else "orange"
        elif trend_label == "多头回调":
            status.trend_filter = trend_label
            status.trend_filter_color = "orange"
        elif trend_label == "空头趋势":
            status.trend_filter = trend_label
            status.trend_filter_color = "red" if sys_ok else "orange"
        else:
            status.trend_filter = "区间震荡"
            status.trend_filter_color = "gray"

        timing_buy = status.timing_color == "orange" and "九转" in status.timing
        timing_sell = status.timing_color == "red" and "九转" in status.timing
        reasons = []
        nt_complete = bool(nt.get("is_complete"))
        nt_completing = bool(nt.get("is_completing"))
        chg5 = float(status.change_5d or 0)

        if nt.get('conflict'):
            status.action = "观望"
            status.action_color = "gray"
            reasons.append("日/月九转方向冲突")
        elif timing_buy and trend == "空头趋势":
            status.action = "观望"
            status.action_color = "gray"
            reasons.append("九转买点与空头趋势背离，观望")
        elif timing_sell and trend_label in ("强势多头", "震荡多头", "多头回调"):
            status.action = "观望"
            status.action_color = "gray"
            reasons.append("九转卖点与多头趋势背离，观望")
        elif timing_buy and trend_label == "多头回调":
            status.action = "关注买入"
            status.action_color = "orange"
            status.action_side = "buy"
            base_strength = 3 if nt_complete else (2 if nt_completing else 1)
            status.action_strength, strength_detail = _adjust_nine_turn_strength(
                base_strength, result.layers_consistent, "buy"
            )
            reasons.append("中期多头但短期回调，买入强度降级")
            reasons.append(strength_detail)
        elif timing_buy and trend_label in ("强势多头", "震荡多头"):
            status.action = "关注买入"
            status.action_color = "orange"
            status.action_side = "buy"
            base_strength = 3 if nt_complete else (2 if nt_completing else 1)
            status.action_strength, strength_detail = _adjust_nine_turn_strength(
                base_strength, result.layers_consistent, "buy"
            )
            reasons.append("九转买点与多头同向")
            reasons.append(strength_detail)
        elif timing_sell and trend == "空头趋势":
            status.action = "关注卖出"
            status.action_color = "red"
            status.action_side = "sell"
            base_strength = 3 if nt_complete else (2 if nt_completing else 1)
            status.action_strength, strength_detail = _adjust_nine_turn_strength(
                base_strength, result.layers_consistent, "sell"
            )
            reasons.append("九转卖点与空头同向")
            reasons.append(strength_detail)
        elif timing_buy:
            status.action = "关注买入"
            status.action_color = "orange"
            status.action_side = "buy"
            base_strength = 3 if nt_complete else (2 if nt_completing else 1)
            status.action_strength, strength_detail = _adjust_nine_turn_strength(
                base_strength, result.layers_consistent, "buy"
            )
            reasons.append(status.timing)
            reasons.append(strength_detail)
        elif timing_sell:
            status.action = "关注卖出"
            status.action_color = "red"
            status.action_side = "sell"
            base_strength = 3 if nt_complete else (2 if nt_completing else 1)
            status.action_strength, strength_detail = _adjust_nine_turn_strength(
                base_strength, result.layers_consistent, "sell"
            )
            reasons.append(status.timing)
            reasons.append(strength_detail)
        elif buy_ladder_hit:
            status.action = "阶梯抄底关注"
            status.action_color = "orange"
            status.action_side = "buy"
            status.action_strength = 3 if chg5 <= -30 else (2 if chg5 <= -20 else 1)
            reasons.append(f"近5日{status.change_5d:+.1f}%触及藤本茂买入档")
        elif sell_ladder_hit:
            status.action = "阶梯止盈关注"
            status.action_color = "red"
            status.action_side = "sell"
            status.action_strength = 3 if chg5 >= 45 else (2 if chg5 >= 30 else 1)
            reasons.append(f"近5日{status.change_5d:+.1f}%触及藤本茂卖出档")
        else:
            status.action = "观望"
            status.action_color = "gray"
            status.action_strength = 0
            status.action_side = ""
            if nt_signal in ('买入', '加仓', '卖出', '持有'):
                reasons.append(f"无明确时机共振（策略信号仅供参考：{nt_signal}）")
            else:
                reasons.append("无共振时机")

        if status.action == "观望":
            status.action_strength = 0
            status.action_side = ""
        status.action_reason = "；".join(reasons)
        if status.action_strength > 0:
            side_cn = "买侧" if status.action_side == "buy" else ("卖侧" if status.action_side == "sell" else "")
            status.action_reason += f"；{side_cn}强度{status.action_strength}/5"
        if status.action in ("关注买入", "阶梯抄底关注"):
            status.signal = "即将上涨关注"
            status.signal_color = "orange"
        elif status.action in ("关注卖出", "阶梯止盈关注"):
            status.signal = "上涨见顶关注"
            status.signal_color = "red"
        else:
            status.signal = "下跌观望"
            status.signal_color = "gray"

        status.nine_turn = nt['text']
        status.nine_turn_dir = nt['direction']
        status.nine_turn_level = nt['level']
        status.nine_turn_daily = nt['daily_text']
        status.nine_turn_monthly = nt['monthly_text']
        status.nine_turn_daily_state = nt['daily_state']
        status.nine_turn_monthly_state = nt['monthly_state']
        status.nine_turn_complete = nt['is_complete']
        status.nine_turn_completing = nt['is_completing']

        hl_text, hl_type = _detect_high_low(df)
        status.high_low = hl_text
        status.high_low_type = hl_type
        val_text, val_type, val_detail = _calc_valuation(df, status.role)
        status.valuation = val_text
        status.valuation_type = val_type
        status.valuation_detail = val_detail
        try:
            if status.action_side == "sell" and hl_type == "high" and not bool(nt.get("is_complete")):
                status.action = "观望"
                status.action_color = "gray"
                status.action_strength = 0
                status.action_side = ""
                status.action_reason = (status.action_reason or "") + "；新高不直接卖"
            if status.action_side == "buy" and hl_type == "low" and not bool(nt.get("is_complete")):
                # 均线仍下降时不接飞刀
                if "下降" in (val_detail or "") or "新低不接飞刀" in (val_detail or ""):
                    status.action = "观望"
                    status.action_color = "gray"
                    status.action_strength = 0
                    status.action_side = ""
                    status.action_reason = (status.action_reason or "") + "；新低不接飞刀"
        except Exception:
            pass
        # 冷备路径不拉分析师目标价
        status.analyst_target = None
        status.analyst_upside_pct = None
    except Exception as e:
        status.error = str(e)[:80]
    return status


def _is_us_crowding_symbol(code: str, market: str = "") -> bool:
    """区分美股与 A 股/港股代码，兼容 600000.SH、SH600000 等常见写法。"""
    raw = str(code or "").strip().upper()
    market_name = str(market or "").strip()
    if market_name in ("A股", "港股", "沪深", "中国市场"):
        return False
    if raw.startswith(("SH", "SZ", "BJ")) and raw[2:].isdigit() and len(raw[2:]) == 6:
        return False
    if raw.endswith((".SH", ".SZ", ".BJ")):
        bare = raw.rsplit(".", 1)[0]
        if bare.isdigit() and len(bare) == 6:
            return False
    if raw.endswith(".HK"):
        return False
    if raw.isdigit() and len(raw) in (5, 6):
        return False
    return True


def get_stock_status(code: str, name: str, days: int = 1250) -> StockStatus:
    """获取单只股票完整状态"""
    market = '美股' if _is_us_crowding_symbol(code) else ('港股' if str(code).upper().endswith('.HK') else 'A股')
    status = StockStatus(code=code, name=name, market=market)
    status.role = STOCK_ROLE.get(code, DEFAULT_ROLE)

    try:
        df = fetcher.fetch(code, max(int(days or 1250), 1250))
        if df is None or len(df) < 10:
            status.error = f"数据不足({0 if df is None else len(df)}根)"
            return status
        df_val = df.copy()
        # 九转/趋势固定最近 300 根；估值用更长历史（最多约5年）
        if len(df) > 300:
            df = df.tail(300).reset_index(drop=True)
        status.bar_count = int(len(df))

        # 用全精度收盘价计算涨跌幅，避免“先四舍五入价格再算”导致
        # 低价/微小波动股（如 8.626→8.63）涨跌幅符号翻转。
        last_close = float(df['close'].iloc[-1])
        status.price = round(last_close, 2)
        try:
            _ld = df['date'].iloc[-1]
            if hasattr(_ld, 'strftime'):
                status.bar_date = _ld.strftime('%Y-%m-%d')
            else:
                status.bar_date = str(_ld)[:10]
        except Exception:
            status.bar_date = ""
        try:
            from data_fetcher import _df_last_date, _bar_is_stale
            mkt = "cn" if str(code).isdigit() else "us"
            status.bar_stale = bool(_bar_is_stale(_df_last_date(df), market=mkt))
            # 若仍陈旧：清缓存再拉一次，取更新结果
            if status.bar_stale:
                try:
                    from data_fetcher import invalidate_kline_cache
                    invalidate_kline_cache(code)
                    df2 = fetcher.fetch(code, days)
                    if df2 is not None and len(df2) >= 5:
                        d2 = _df_last_date(df2)
                        d1 = _df_last_date(df)
                        if d2 and (d1 is None or d2 >= d1):
                            df_val = df2.copy()
                            df = df2.tail(300).reset_index(drop=True) if len(df2) > 300 else df2
                            last_close = float(df['close'].iloc[-1])
                            status.price = round(last_close, 2)
                            status.bar_date = d2.strftime('%Y-%m-%d') if d2 else status.bar_date
                            status.bar_stale = bool(_bar_is_stale(d2, market=mkt))
                except Exception:
                    pass
        except Exception:
            status.bar_stale = False

        # 当日涨跌幅（昨收口径：今收/昨收 - 1，即最近一根K线收盘价相对前一根）。
        # A-share primary K-line is Eastmoney forward-adjusted; avoids false day-change after split/dividend.
        if len(df) >= 2:
            prev_close = float(df['close'].iloc[-2])
            status.change_1d = round((last_close - prev_close) / prev_close * 100, 2)

        # 近5日涨跌幅（同样用全精度）
        lookback_5 = min(5, len(df) - 1)
        if lookback_5 > 0:
            prev_5 = float(df['close'].iloc[-1 - lookback_5])
            status.change_5d = round((last_close - prev_5) / prev_5 * 100, 2)

        # A股/港股在正常看板计算路径中使用成交量历史分位；不发起额外网络请求。
        # 美股拥挤度由响应层的空头数据缓存异步补齐，不能混用成交量分位。
        try:
            if not _is_us_crowding_symbol(code, status.market) and 'volume' in df.columns:
                vol = pd.to_numeric(df['volume'], errors='coerce').fillna(0).astype(float)
                if len(vol) >= 20 and (vol > 0).sum() >= 20:
                    recent = float(vol.tail(20).mean())
                    hist = vol.tail(min(250, len(vol)))
                    if float(hist.sum()) > 0 and recent > 0:
                        pct = float((hist < recent).mean() * 100)
                        status.crowding_pct = round(pct, 1)
                        if pct >= 95:
                            status.crowding_level = "极端"
                        elif pct >= 80:
                            status.crowding_level = "高"
                        elif pct >= 60:
                            status.crowding_level = "偏高"
                        else:
                            status.crowding_level = "正常"
                        if len(vol) >= 40:
                            prev = float(vol.iloc[-40:-20].mean())
                            chg = (recent - prev) / prev * 100 if prev > 0 else 0
                            if chg > 30:
                                status.crowding_speed = "快速上升"
                            elif chg > 10:
                                status.crowding_speed = "上升"
                            elif chg < -20:
                                status.crowding_speed = "下降"
                            else:
                                status.crowding_speed = "平稳"
                        status.crowding_source = "成交量历史分位"
        except Exception:
            pass

        strategy = FujimotoStrategy(total_capital=100000)
        result = strategy.analyze(df, include_fib_history=False)
        status.trend = result.trend.value
        nt_signal = result.signal.value  # 策略原始信号：买入/卖出/持有/加仓/观望
        nt = calc_nine_turn_display(df)

        # 藤本茂阶梯：近5日相对涨跌触及档位（无成本价时的粗筛）
        buy_ladder_hit = status.change_5d <= -15.0
        sell_ladder_hit = status.change_5d >= 25.0

        # ---------- 1) 九转时机 ----------
        if nt.get('conflict'):
            status.timing = "九转背离"
            status.timing_color = "gray"
        elif nt.get('is_complete') and nt.get('direction') == 'down':
            status.timing = "下跌九转·买点"
            status.timing_color = "orange"
        elif nt.get('is_completing') and nt.get('direction') == 'down':
            status.timing = "下跌九转临近"
            status.timing_color = "orange"
        elif nt.get('is_complete') and nt.get('direction') == 'up':
            status.timing = "上涨九转·卖点"
            status.timing_color = "red"
        elif nt.get('is_completing') and nt.get('direction') == 'up':
            status.timing = "上涨九转临近"
            status.timing_color = "red"
        else:
            status.timing = "无明确九转"
            status.timing_color = "gray"

        # ---------- 2) 趋势过滤（均线趋势标签；≠ 系统层是否通过）----------
        trend = status.trend or "震荡"
        sys_layer = (result.layers_consistent if isinstance(getattr(result, "layers_consistent", None), dict) else {}).get("系统层（趋势+指标）") or {}
        sys_ok = bool(sys_layer.get("通过"))
        if trend == "多头趋势":
            if sys_ok:
                status.trend_filter = "多头趋势"
                status.trend_filter_color = "green"
            else:
                # 均线偏多但加权指标未过 → 与详情页系统层红叉一致
                status.trend_filter = "多·指标未齐"
                status.trend_filter_color = "orange"
        elif trend == "空头趋势":
            if sys_ok:
                status.trend_filter = "空头趋势"
                status.trend_filter_color = "red"
            else:
                status.trend_filter = "空·指标未齐"
                status.trend_filter_color = "orange"
        else:
            status.trend_filter = "震荡整理"
            status.trend_filter_color = "gray"

        # ---------- 3) 操盘动作（时机 × 趋势 × 阶梯，冲突则降权）----------
        timing_buy = status.timing_color == "orange" and "九转" in status.timing
        timing_sell = status.timing_color == "red" and "九转" in status.timing
        reasons = []

        # 九转完成度（用于强度）
        nt_complete = bool(nt.get("is_complete"))
        nt_completing = bool(nt.get("is_completing"))
        chg5 = float(status.change_5d or 0)

        if nt.get('conflict'):
            status.action = "观望"
            status.action_color = "gray"
            reasons.append("日/月九转方向冲突")
        elif timing_buy and trend == "空头趋势":
            status.action = "观望"
            status.action_color = "gray"
            reasons.append("九转买点与空头趋势背离，观望")
        elif timing_sell and trend == "多头趋势":
            status.action = "观望"
            status.action_color = "gray"
            reasons.append("九转卖点与多头趋势背离，观望")
        elif timing_buy and trend == "多头趋势":
            status.action = "关注买入"
            status.action_color = "orange"
            status.action_side = "buy"
            # 九转完成度提供基础分；三层校验只调整强度，不覆盖九转识别。
            base_strength = 3 if nt_complete else (2 if nt_completing else 1)
            status.action_strength, strength_detail = _adjust_nine_turn_strength(
                base_strength, result.layers_consistent, "buy"
            )
            reasons.append("九转买点与多头同向")
            reasons.append(strength_detail)
        elif timing_sell and trend == "空头趋势":
            status.action = "关注卖出"
            status.action_color = "red"
            status.action_side = "sell"
            base_strength = 3 if nt_complete else (2 if nt_completing else 1)
            status.action_strength, strength_detail = _adjust_nine_turn_strength(
                base_strength, result.layers_consistent, "sell"
            )
            reasons.append("九转卖点与空头同向")
            reasons.append(strength_detail)
        elif timing_buy:
            status.action = "关注买入"
            status.action_color = "orange"
            status.action_side = "buy"
            base_strength = 3 if nt_complete else (2 if nt_completing else 1)
            status.action_strength, strength_detail = _adjust_nine_turn_strength(
                base_strength, result.layers_consistent, "buy"
            )
            reasons.append(status.timing)
            reasons.append(strength_detail)
        elif timing_sell:
            status.action = "关注卖出"
            status.action_color = "red"
            status.action_side = "sell"
            base_strength = 3 if nt_complete else (2 if nt_completing else 1)
            status.action_strength, strength_detail = _adjust_nine_turn_strength(
                base_strength, result.layers_consistent, "sell"
            )
            reasons.append(status.timing)
            reasons.append(strength_detail)
        elif buy_ladder_hit:
            status.action = "阶梯抄底关注"
            status.action_color = "orange"
            status.action_side = "buy"
            # 跌幅越深强度略高（仍低于九转+趋势共振）
            if chg5 <= -30:
                status.action_strength = 3
            elif chg5 <= -20:
                status.action_strength = 2
            else:
                status.action_strength = 1
            reasons.append(f"近5日{status.change_5d:+.1f}%触及藤本茂买入档")
        elif sell_ladder_hit:
            status.action = "阶梯止盈关注"
            status.action_color = "red"
            status.action_side = "sell"
            if chg5 >= 45:
                status.action_strength = 3
            elif chg5 >= 30:
                status.action_strength = 2
            else:
                status.action_strength = 1
            reasons.append(f"近5日{status.change_5d:+.1f}%触及藤本茂卖出档")
        else:
            status.action = "观望"
            status.action_color = "gray"
            status.action_strength = 0
            status.action_side = ""
            if nt_signal in ('买入', '加仓', '卖出', '持有'):
                reasons.append(f"无明确时机共振（策略信号仅供参考：{nt_signal}）")
            else:
                reasons.append("无共振时机")

        if status.action == "观望":
            status.action_strength = 0
            status.action_side = ""
        status.action_reason = "；".join(reasons)
        if status.action_strength > 0:
            side_cn = "买侧" if status.action_side == "buy" else ("卖侧" if status.action_side == "sell" else "")
            status.action_reason += f"；{side_cn}强度{status.action_strength}/5"
        # 汇总仅三类，与列表行一一对应
        if status.action in ("关注买入", "阶梯抄底关注"):
            status.signal = "即将上涨关注"
            status.signal_color = "orange"
        elif status.action in ("关注卖出", "阶梯止盈关注"):
            status.signal = "上涨见顶关注"
            status.signal_color = "red"
        else:
            status.signal = "下跌观望"
            status.signal_color = "gray"

        # 九转状态文本（日级与月级并列展示）
        status.nine_turn = nt['text']
        status.nine_turn_dir = nt['direction']
        status.nine_turn_level = nt['level']
        status.nine_turn_daily = nt['daily_text']
        status.nine_turn_monthly = nt['monthly_text']
        status.nine_turn_daily_state = nt['daily_state']
        status.nine_turn_monthly_state = nt['monthly_state']
        status.nine_turn_complete = nt['is_complete']
        status.nine_turn_completing = nt['is_completing']

        # 新高新低
        hl_text, hl_type = _detect_high_low(df)
        status.high_low = hl_text
        status.high_low_type = hl_type

        val_text, val_type, val_detail = _calc_valuation(df_val, status.role)
        status.valuation = val_text
        status.valuation_type = val_type
        status.valuation_detail = val_detail
        try:
            if status.action_side == "sell" and hl_type == "high" and not bool(nt.get("is_complete")):
                status.action = "观望"
                status.action_color = "gray"
                status.action_strength = 0
                status.action_side = ""
                status.action_reason = (status.action_reason or "") + "；新高不直接卖"
            if status.action_side == "buy" and hl_type == "low" and not bool(nt.get("is_complete")):
                if "下降" in (val_detail or "") or "新低不接飞刀" in (val_detail or ""):
                    status.action = "观望"
                    status.action_color = "gray"
                    status.action_strength = 0
                    status.action_side = ""
                    status.action_reason = (status.action_reason or "") + "；新低不接飞刀"
        except Exception:
            pass

        # 参考价（个股：去极值分析师均价；基金/ETF：NAV）+ 相对现价涨幅空间
        try:
            tgt = _fetch_reference_target(code)
            if tgt and last_close and last_close > 0:
                status.analyst_target = round(float(tgt), 2)
                status.analyst_upside_pct = round((float(tgt) / float(last_close) - 1.0) * 100.0, 2)
            else:
                status.analyst_target = None
                status.analyst_upside_pct = None
        except Exception:
            status.analyst_target = None
            status.analyst_upside_pct = None

        # 顺手把当日粒度行情落库（daily_data），供回测 / 指标分析 / 容错使用
        try:
            store_daily_bars(code, df, source="watchlist")
        except Exception:
            pass

    except Exception as e:
        status.error = str(e)[:50]

    return status


def _status_to_dict(st: StockStatus) -> dict:
    """StockStatus 转字典"""
    return {
        'code': st.code,
        'name': st.name,
        'market': st.market,
        'price': st.price,
        'bar_date': getattr(st, 'bar_date', '') or '',
        'bar_stale': bool(getattr(st, 'bar_stale', False)),
        'bar_count': int(getattr(st, 'bar_count', 0) or 0),
        'change_1d': st.change_1d,
        'change_5d': st.change_5d,
        'signal': st.signal,
        'signal_color': st.signal_color,
        'trend': st.trend,
        'timing': st.timing,
        'timing_color': st.timing_color,
        'trend_filter': st.trend_filter,
        'trend_filter_color': st.trend_filter_color,
        'action': st.action,
        'action_color': st.action_color,
        'action_reason': st.action_reason,
        'action_strength': int(getattr(st, 'action_strength', 0) or 0),
        'action_side': getattr(st, 'action_side', '') or '',
        'nine_turn': st.nine_turn,
        'nine_turn_dir': st.nine_turn_dir,
        'nine_turn_level': st.nine_turn_level,
        'nine_turn_daily': st.nine_turn_daily,
        'nine_turn_monthly': st.nine_turn_monthly,
        'nine_turn_daily_state': st.nine_turn_daily_state,
        'nine_turn_monthly_state': st.nine_turn_monthly_state,
        'nine_turn_complete': st.nine_turn_complete,
        'nine_turn_completing': st.nine_turn_completing,
        'high_low': st.high_low,
        'high_low_type': st.high_low_type,
        'role': st.role,
        'valuation': st.valuation,
        'valuation_type': st.valuation_type,
        'valuation_detail': st.valuation_detail,
        'analyst_target': st.analyst_target,
        'analyst_upside_pct': st.analyst_upside_pct,
        'analyst_target_version': _ANALYST_TARGET_CACHE_VERSION,
        'analyst_target_checked_at': time.time(),
        'crowding_pct': getattr(st, 'crowding_pct', None),
        'crowding_level': getattr(st, 'crowding_level', '') or '',
        'crowding_speed': getattr(st, 'crowding_speed', '') or '',
        'short_pct_float': getattr(st, 'short_pct_float', None),
        'short_interest': getattr(st, 'short_interest', None),
        'float_shares': getattr(st, 'float_shares', None),
        'short_history': getattr(st, 'short_history', []) or [],
        'days_to_cover': getattr(st, 'days_to_cover', None),
        'crowding_source': getattr(st, 'crowding_source', '') or '',
        'error': st.error,
    }


# 缓存：按 user_id 分桶（0 = 全局默认看板），后台刷新，接口永远秒回
_CACHES = {}          # key -> {'data':..., 'ts':..., 'refreshing':...}
_FORCE_STREAK = {}    # key -> {n, ts} 手动 force 连续次数
_WATCHLIST_SOFT_TTL = 45    # 秒内纯内存命中，毫秒级返回
_WATCHLIST_TTL = 600
_STATUS_CACHE = {}
_STATUS_TTL = 180
_STATUS_CACHE_MAX = 64
_CACHES_MAX = 12            # 最多保留多少套看板缓存
_refresh_lock = threading.Lock()
_BG_SEM = threading.Semaphore(1)  # 同时最多 1 个看板后台任务（免费实例内存紧）
_HEAVY_SEM = threading.Semaphore(2)  # 全局重计算（状态/行情分析）并发上限
_LAST_TRIM_TS = 0.0


def _bar_date_str(row) -> str:
    """YYYY-MM-DD；无法解析则空串。"""
    if not row or not isinstance(row, dict):
        return ""
    d = str(row.get("bar_date") or "").strip()
    return d[:10] if d else ""


def _row_richness(s: dict) -> int:
    """指标完整度：防止半残行（仅有价/空指标）盖住完整行。"""
    if not s or not isinstance(s, dict):
        return 0
    n = 0
    px = s.get("price")
    if px not in (None, "", "-", "…"):
        n += 2
    if _bar_date_str(s):
        n += 2
    for k in ("timing", "trend_filter", "action", "signal", "nine_turn"):
        v = s.get(k)
        if v not in (None, "", "-", "—", "…", "计算中"):
            n += 1
    if s.get("crowding_pct") not in (None, ""):
        n += 2
    if s.get("crowding_level") not in (None, ""):
        n += 1
    if s.get("crowding_source") not in (None, ""):
        n += 1
    if s.get("error"):
        n -= 3
    if s.get("pending"):
        n -= 2
    return n


def _row_fresher(a: dict, b: dict) -> dict:
    """两者都可用时取 bar_date 更新的；同日优先收盘后抓取，再比完整度。盘中完整行不能盖收盘价。"""
    ua = _row_usable(a) if a else False
    ub = _row_usable(b) if b else False
    if ua and not ub:
        return a
    if ub and not ua:
        return b
    if not ua and not ub:
        ra, rb = _row_richness(a), _row_richness(b)
        if rb > ra:
            return b
        return a if a else b
    da, db = _bar_date_str(a), _bar_date_str(b)
    if da and db:
        if db > da:
            return b
        if da > db:
            return a
        code = (a or {}).get("code") or (b or {}).get("code") or ""
        oa = _row_is_official_close(a, code)
        ob = _row_is_official_close(b, code)
        if oa and not ob:
            return a
        if ob and not oa:
            return b
        sa = bool((a or {}).get("bar_stale"))
        sb = bool((b or {}).get("bar_stale"))
        if sa and not sb:
            return b
        if sb and not sa:
            return a
        ra, rb = _row_richness(a), _row_richness(b)
        if rb > ra:
            return b
        return a
    if db and not da:
        return b
    if da and not db:
        return a
    ra, rb = _row_richness(a), _row_richness(b)
    if rb > ra:
        return b
    return a if a else b


_STATUS_PERSIST_TTL = 36 * 3600  # 跨 Render 休眠，仍能按交易日复用


def _status_persist_key(k: str) -> str:
    return f"wlstat:{str(k or '').strip().upper()}"


def _load_persisted_status(k: str):
    """进程重启后从 Supabase/Redis 读回完整看板行。只接受可用且带行情日的。"""
    try:
        import cache as _cache
        row = _cache.get_json(_status_persist_key(k))
    except Exception:
        return None
    if not isinstance(row, dict):
        return None
    if _row_incomplete(row) or not _bar_date_str(row):
        return None
    row = dict(row)
    row["pending"] = False
    row["data_source"] = "persisted_status"
    return row


def _status_cache_put(k: str, data: dict) -> None:
    now = time.time()
    # 禁止用更旧 bar_date / 半残指标行覆盖状态缓存
    try:
        hit = _STATUS_CACHE.get(k)
        if hit and isinstance(hit.get("data"), dict) and isinstance(data, dict):
            old = hit["data"]
            old_d = _bar_date_str(old)
            new_d = _bar_date_str(data)
            if old_d and new_d and old_d > new_d:
                return
            if old_d and not new_d:
                return
            # 同日或新行不可用：旧行更完整则保留
            if _row_usable(old) and not _row_usable(data):
                return
            if old_d and new_d and old_d == new_d:
                code = (data or {}).get("code") or k
                old_off = _row_is_official_close(old, code)
                new_off = _row_is_official_close(data, code)
                # 盘中完整行不能盖掉收盘后的行
                if new_off and not old_off:
                    pass
                elif old_off and not new_off:
                    return
                elif _row_richness(old) > _row_richness(data):
                    return
    except Exception:
        pass
    if isinstance(data, dict) and not data.get("fetched_at"):
        data["fetched_at"] = now
    _STATUS_CACHE[k] = {"ts": now, "data": data}
    # 淘汰过期 + 超上限
    dead = [ck for ck, v in list(_STATUS_CACHE.items()) if (now - v.get("ts", 0)) >= _STATUS_TTL]
    for ck in dead:
        _STATUS_CACHE.pop(ck, None)
    if len(_STATUS_CACHE) > _STATUS_CACHE_MAX:
        ordered = sorted(_STATUS_CACHE.items(), key=lambda x: x[1].get("ts", 0))
        for ck, _ in ordered[: len(_STATUS_CACHE) - _STATUS_CACHE_MAX]:
            _STATUS_CACHE.pop(ck, None)
    # 只持久化完整行，避免半残缓存覆盖用户看到的数据
    try:
        if isinstance(data, dict) and not _row_incomplete(data) and _bar_date_str(data):
            import cache as _cache
            slim = dict(data)
            slim.pop("pending", None)
            _cache.set_json(_status_persist_key(k), slim, _STATUS_PERSIST_TTL)
    except Exception:
        pass


def _caches_put(key, entry: dict) -> None:
    _CACHES[key] = entry
    if len(_CACHES) <= _CACHES_MAX:
        return
    # 优先淘汰非 refreshing、最旧 ts
    items = []
    for k, v in list(_CACHES.items()):
        if k == key:
            continue
        if v.get("refreshing"):
            continue
        items.append((v.get("ts") or 0, k))
    items.sort()
    need = len(_CACHES) - _CACHES_MAX
    for _, k in items[:need]:
        _CACHES.pop(k, None)


def _expected_bar_date_str(code: str) -> str:
    try:
        from data_fetcher import _expected_session_date
        mkt = _market_of_code(code)
        exp = _expected_session_date(mkt)
        return exp.strftime("%Y-%m-%d") if exp else ""
    except Exception:
        return ""



def _row_incomplete(s: dict) -> bool:
    if not s:
        return True
    if s.get('pending') or s.get('error'):
        return True
    px = s.get('price')
    if px in (None, '', '-', '…', '...'):
        return True
    sig = str(s.get('signal') or '')
    if sig in ('', '计算中'):
        return True
    return False


def _rows_all_session_fresh(stocks) -> bool:
    """全部行都有现价，且日期已是各市场最近收盘，才允许跳过重拉。"""
    rows = [s for s in (stocks or []) if s]
    if not rows:
        return False
    usable = 0
    for s in rows:
        if _row_incomplete(s):
            return False
        code = str(s.get('code') or '')
        if not _row_is_official_close(s, code):
            return False
        usable += 1
    return usable > 0


def _market_of_code(code: str) -> str:
    s = str(code or "").strip().upper()
    if s.isdigit() or s[:2] in ("SH", "SZ", "BJ"):
        return "cn"
    return "us"


def _row_price_date_fresh(row: dict, code: str = "") -> bool:
    """现价日期是否已是该市场最近收盘（含周末/假期）。A股、美股同一套。"""
    if not row or not isinstance(row, dict):
        return False
    px = row.get("price")
    if px in (None, "", "-", "…"):
        return False
    bd = _bar_date_str(row)
    if not bd:
        return False
    exp = _expected_bar_date_str(code or row.get("code") or "")
    if not exp:
        return True
    return bd[:10] >= exp[:10]


def _session_close_epoch(code: str, bar_date: str = "") -> float:
    """该交易日官方收盘的时间戳。A股 15:00 北京，美股 16:00 美东。"""
    from datetime import datetime, timezone, timedelta
    c = str(code or "")
    cn = c.isdigit() or c[:2].upper() in ("SH", "SZ", "BJ")
    if cn:
        tz = timezone(timedelta(hours=8))
        close_h = 15
    else:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/New_York")
        close_h = 16
    bd = (bar_date or "")[:10]
    if len(bd) < 10:
        bd = datetime.now(tz).strftime("%Y-%m-%d")
    y, m, d = [int(x) for x in bd.split("-")]
    return datetime(y, m, d, close_h, 0, tzinfo=tz).timestamp()


def _price_close_enough(a, b) -> bool:
    try:
        a, b = float(a), float(b)
    except Exception:
        return False
    if a <= 0 or b <= 0:
        return False
    return abs(a - b) <= 0.02 or abs(a - b) / max(a, b) <= 0.001


def _latest_close_quote(code: str):
    """只取最新一根收盘，用来和缓存比价。失败返回空。"""
    try:
        from data_fetcher import invalidate_kline_cache, DataFetcher, _df_last_date
        invalidate_kline_cache(code)
        df = DataFetcher().fetch(code, days=8)
        if df is None or len(df) < 1:
            return None, ""
        px = round(float(df["close"].iloc[-1]), 2)
        last = _df_last_date(df)
        day = last.strftime("%Y-%m-%d") if hasattr(last, "strftime") else str(last or "")[:10]
        return px, day
    except Exception:
        return None, ""


def _row_close_is_stale(row: dict, code: str = "") -> bool:
    """先比日期，再比收盘价。日期落后，或同日收盘价已变，都算旧。"""
    if not row or not isinstance(row, dict):
        return True
    if not _row_price_date_fresh(row, code):
        return True
    px, day = _latest_close_quote(code)
    if px is None:
        return not _row_is_official_close(row, code)
    bd = _bar_date_str(row)
    if day and bd and day[:10] > bd[:10]:
        return True
    return not _price_close_enough(row.get("price"), px)


def _row_is_official_close(row: dict, code: str = "") -> bool:
    """日期够新，且是收盘后抓到的。盘中抓的同日价格不能当收盘。"""
    if not _row_price_date_fresh(row, code):
        return False
    fetched = row.get("fetched_at") or 0
    try:
        fetched = float(fetched)
    except Exception:
        fetched = 0
    if fetched <= 0:
        return False
    bd = _bar_date_str(row)
    return fetched >= _session_close_epoch(code or row.get("code") or "", bd) - 90


def _row_is_date_fresh(row: dict, code: str = "") -> bool:
    """行情日已最新，且指标不是占位。用于决定要不要重算指标，不单独决定拉行情。"""
    if not row or not isinstance(row, dict):
        return False
    if row.get("pending") or row.get("error"):
        return False
    if not _row_price_date_fresh(row, code):
        return False
    tm = str(row.get("timing") or "")
    if tm in ("", "—", "-", "计算中"):
        return False
    return True


_ANALYST_TARGET_CACHE_VERSION = 3
_ANALYST_TARGET_REFRESH_TTL = 6 * 3600
_ANALYST_TARGET_RETRY_TTL = 20 * 60


def _fetch_reference_target(code: str):
    """股票/ETF沿用原口径；可转债使用独立的转股价值估值。"""
    raw = str(code or "").strip()
    if raw.isdigit() and len(raw) == 6 and raw.startswith(
        ("110", "111", "113", "118", "123", "125", "126", "127", "128")
    ):
        return fetcher.fetch_convertible_bond_reference(raw)
    return fetcher.fetch_analyst_mean_target(raw)


def _refresh_cached_analyst_target(row: dict, code: str, force: bool = False) -> dict:
    """只刷新旧状态行的参考价，避免旧持久化缓存继续展示历史错误口径。"""
    if not isinstance(row, dict):
        return row
    now = time.time()
    try:
        version = int(row.get("analyst_target_version") or 0)
        checked_at = float(row.get("analyst_target_checked_at") or 0)
    except (TypeError, ValueError):
        version, checked_at = 0, 0
    ttl = _ANALYST_TARGET_REFRESH_TTL if row.get("analyst_target") is not None else _ANALYST_TARGET_RETRY_TTL
    if not force and version >= _ANALYST_TARGET_CACHE_VERSION and now - checked_at < ttl:
        return row

    try:
        target = _fetch_reference_target(code)
        price_text = str(row.get("price") or "").replace(",", "").replace("$", "").strip()
        try:
            last_close = float(price_text)
        except (TypeError, ValueError, OverflowError):
            last_close = None
        if target is not None and last_close is not None and last_close > 0:
            row["analyst_target"] = round(float(target), 2)
            row["analyst_upside_pct"] = round((float(target) / last_close - 1.0) * 100.0, 2)
        else:
            row["analyst_target"] = None
            row["analyst_upside_pct"] = None
    except Exception:
        row["analyst_target"] = None
        row["analyst_upside_pct"] = None

    row["analyst_target_version"] = _ANALYST_TARGET_CACHE_VERSION
    row["analyst_target_checked_at"] = now
    try:
        _status_cache_put(str(code).strip().upper(), row)
    except Exception:
        pass
    return row


def _status_dict_cached(code: str, name: str, days: int = 1250, force_live: bool = False,
                        force_analyst_target: bool = False) -> dict:
    k = str(code).strip().upper()
    hit = _STATUS_CACHE.get(k)
    if not force_live and not (hit and isinstance(hit.get("data"), dict)):
        persisted = _load_persisted_status(k)
        if persisted:
            hit = {"ts": time.time(), "data": persisted}
            _STATUS_CACHE[k] = hit
    now = time.time()
    cached_row = None
    if hit and isinstance(hit.get("data"), dict):
        cached_row = dict(hit["data"])
        if name:
            cached_row["name"] = name
        cached_row["pending"] = False
        # 已是收盘后的最新交易日才直接返回。盘中同日快照在 force 时必须重拉。
        if _bar_date_str(cached_row) and _row_is_official_close(cached_row, k):
            cached_row["data_source"] = "status_cache_fresh"
            cached_row = _refresh_cached_analyst_target(cached_row, k, force=force_analyst_target)
            try:
                import cache as _cache
                if cached_row.get("bar_date") and not cached_row.get("error"):
                    _cache.append_action_log(k, {
                        "date": cached_row.get("bar_date"),
                        "action": cached_row.get("action") or cached_row.get("signal") or "观望",
                        "strength": cached_row.get("action_strength") or 0,
                        "side": cached_row.get("action_side") or "",
                        "timing": cached_row.get("timing") or "",
                        "trend": cached_row.get("trend_filter") or cached_row.get("trend") or "",
                        "price": cached_row.get("price"),
                        "reason": cached_row.get("action_reason") or "",
                    })
            except Exception:
                pass
            return cached_row
        if (not force_live) and _bar_date_str(cached_row) and _row_is_date_fresh(cached_row, k):
            cached_row["data_source"] = "status_cache_fresh"
            cached_row = _refresh_cached_analyst_target(cached_row, k, force=force_analyst_target)
            return cached_row
        if (not force_live) and (now - hit["ts"]) < _STATUS_TTL:
            cached_row["data_source"] = "status_cache"
    # 实盘拉取
    if force_live:
        try:
            from data_fetcher import invalidate_kline_cache
            invalidate_kline_cache(code)
            invalidate_kline_cache(k)
        except Exception:
            pass
    try:
        _HEAVY_SEM.acquire()
        try:
            st = get_stock_status(code, name, days=days)
        finally:
            _HEAVY_SEM.release()
    except NameError:
        st = get_stock_status(code, name, days=days)
    d = _status_to_dict(st)
    d["pending"] = False
    d["data_source"] = "live_fetch"
    if name:
        d["name"] = name
    try:
        import cache as _cache
        if d.get("bar_date") and not d.get("error"):
            _cache.append_action_log(code, {
                "date": d.get("bar_date"),
                "action": d.get("action") or d.get("signal") or "观望",
                "strength": d.get("action_strength") or 0,
                "side": d.get("action_side") or "",
                "timing": d.get("timing") or "",
                "trend": d.get("trend_filter") or d.get("trend") or "",
                "price": d.get("price"),
                "reason": d.get("action_reason") or "",
            })
    except Exception:
        pass
    # 与缓存比：取更新的，但标注最终来源
    if cached_row:
        picked = _row_fresher(d, cached_row)
        if picked is cached_row or _bar_date_str(picked) == _bar_date_str(cached_row) and _bar_date_str(d) < _bar_date_str(cached_row):
            picked = dict(cached_row)
            picked["data_source"] = "status_cache_kept_fresher"
        else:
            picked = dict(d)
            picked["data_source"] = "live_fetch"
        d = picked
    _status_cache_put(k, dict(d))
    return d


def _patch_row_price_date(row: dict, code: str, name: str = "") -> dict:
    """仅更新现价/交易日/日涨幅，不重算九转/趋势/三层等指标。"""
    import time as _time
    from data_fetcher import invalidate_kline_cache, _df_last_date, _bar_is_stale
    out = dict(row) if isinstance(row, dict) else {}
    out.setdefault("code", code)
    if name:
        out["name"] = name
    mkt = "cn" if str(code).isdigit() or str(code).upper()[:2] in ("SH", "SZ", "BJ") else "us"
    df = None
    last_d = None
    # Symbol invalidation is case-insensitive; one purge is sufficient.
    # A 30-day window already contains enough bars for price/date validation.
    # Retry with 60 days only when the provider returned no usable frame;
    # a stale latest date is not fixed by requesting a longer historical window.
    try:
        invalidate_kline_cache(code)
    except Exception:
        pass
    for days in (30, 60):
        try:
            df = fetcher.fetch(code, days)
        except Exception:
            df = None
        if df is not None and len(df) >= 2:
            last_d = _df_last_date(df)
            break
        if days == 30:
            _time.sleep(0.15)
    if df is None or len(df) < 1:
        out["data_source"] = "price_fetch_fail"
        return out
    try:
        last_close = float(df["close"].iloc[-1])
        out["price"] = round(last_close, 2)
        if len(df) >= 2:
            prev = float(df["close"].iloc[-2])
            if prev:
                out["change_1d"] = round((last_close - prev) / prev * 100, 2)
        if last_d is None:
            last_d = _df_last_date(df)
        if last_d is not None:
            out["bar_date"] = last_d.strftime("%Y-%m-%d") if hasattr(last_d, "strftime") else str(last_d)[:10]
        out["bar_stale"] = bool(_bar_is_stale(last_d, market=mkt))
        out["data_source"] = "price_date_only"
        out["pending"] = False
    except Exception as e:
        out["data_source"] = f"price_patch_err:{(str(e))[:40]}"
    return out


def verify_and_refresh_symbols(symbols_with_names: list) -> dict:
    """仅校验现价对应交易日是否最新；过旧则只补价/日期，不重算指标。"""
    _verify_started = time.perf_counter()
    fixed = []
    details = []
    _fresh_skipped = 0
    _price_date_fetches = 0
    _stale_after_fetch = 0
    for item in symbols_with_names or []:
        if isinstance(item, (list, tuple)):
            code, name = item[0], (item[1] if len(item) > 1 else item[0])
        elif isinstance(item, dict):
            code, name = item.get("code") or item.get("symbol"), item.get("name") or ""
        else:
            code, name = item, str(item)
        code = str(code or "").strip().upper()
        if not code:
            continue
        name = name or code
        before = None
        hit = _STATUS_CACHE.get(code)
        if hit and isinstance(hit.get("data"), dict):
            before = dict(hit["data"])
        if before is None and isinstance(item, dict) and item.get("price") not in (None, "", "-"):
            before = dict(item)
        # 保留原有 freshness 语义：必须是官方收盘数据且字段完整才可跳过修复。
        if before and _row_is_official_close(before, code) and not _row_incomplete(before):
            row = dict(before)
            row["data_source"] = row.get("data_source") or "already_fresh"
            row["pending"] = False
            ok = True
            _fresh_skipped += 1
        else:
            _price_date_fetches += 1
            base = dict(before) if before else {
                "code": code, "name": name,
                "market": "A股" if code.isdigit() else "美股",
                "price": "-", "pending": False,
            }
            row = _patch_row_price_date(base, code, name)
            ok = _row_is_date_fresh(row, code)
            if not ok:
                _stale_after_fetch += 1
            # 写回状态缓存：只合并价/日期字段，保留原有指标
            try:
                merged = dict(base)
                for k in ("price", "bar_date", "bar_stale", "change_1d", "data_source", "pending"):
                    if k in row:
                        merged[k] = row[k]
                if _row_usable(merged) or _bar_date_str(merged):
                    _status_cache_put(code, merged)
                row = merged
            except Exception:
                pass
        details.append({
            "code": code,
            "bar_date": _bar_date_str(row),
            "expected": _expected_bar_date_str(code),
            "fresh": ok,
            "data_source": row.get("data_source"),
            "bar_stale": bool(row.get("bar_stale")),
        })
        fixed.append(row)
    _fresh_count = sum(1 for d in details if d.get("fresh"))
    _stale_count = len(details) - _fresh_count
    print(
        "watchlist_verify_fresh "
        f"total={len(details)} fresh_skipped={_fresh_skipped} "
        f"price_date_fetches={_price_date_fetches} stale_after_fetch={_stale_after_fetch} "
        f"duration_ms={(time.perf_counter() - _verify_started) * 1000:.2f}",
        flush=True,
    )
    return {
        "success": True,
        "stocks": fixed,
        "details": details,
        "fresh_count": _fresh_count,
        "stale_count": _stale_count,
        "mode": "price_date_only",
    }


def _tag_stocks_date_freshness(stocks: list) -> tuple:
    """给每行打 date_fresh / expected_bar_date；返回 (tagged_stocks, stale_items[(code,name)])。"""
    out = []
    stale = []
    for s in stocks or []:
        if not isinstance(s, dict):
            continue
        row = dict(s)
        code = str(row.get("code") or "").strip().upper()
        if not code:
            out.append(row)
            continue
        fresh = _row_price_date_fresh(row, code)
        row["date_fresh"] = bool(fresh)
        row["expected_bar_date"] = _expected_bar_date_str(code)
        row["bar_stale"] = not fresh
        if not fresh:
            row["bar_stale"] = True
            stale.append((code, row.get("name") or code))
        out.append(row)
    return out, stale


def _merge_price_fields_into_board(key, updated_rows: list) -> None:
    """把仅价/日期更新合并进看板缓存，供下次登录直接命中新日期。"""
    if not key or not updated_rows:
        return
    entry = _CACHES.get(key)
    if not entry or not isinstance(entry.get("data"), dict):
        return
    data = dict(entry["data"])
    stocks = list(data.get("stocks") or [])
    by = {str(r.get("code")).upper(): r for r in updated_rows if r and r.get("code")}
    new_stocks = []
    for s in stocks:
        if not isinstance(s, dict) or not s.get("code"):
            new_stocks.append(s)
            continue
        cu = str(s["code"]).upper()
        u = by.get(cu)
        if not u:
            new_stocks.append(s)
            continue
        merged = dict(s)
        for k in ("price", "bar_date", "bar_stale", "change_1d", "date_fresh", "expected_bar_date", "data_source"):
            if k in u and u.get(k) is not None:
                merged[k] = u[k]
        # 防回退
        merged = _row_fresher(merged, s)
        merged["date_fresh"] = _row_is_date_fresh(merged, cu)
        new_stocks.append(merged)
    data["stocks"] = new_stocks
    data["date_stale_count"] = sum(1 for s in new_stocks if isinstance(s, dict) and not s.get("date_fresh", True))
    data["cache_date_stale"] = data["date_stale_count"] > 0
    entry = dict(entry)
    entry["data"] = data
    entry["ts"] = time.time()
    _caches_put(key, entry)


def _background_price_date_refresh(key, symbols_with_names: list) -> None:
    """后台只补现价日期，写 STATUS + 看板缓存，避免用户重登仍读旧日期。"""
    try:
        result = verify_and_refresh_symbols(symbols_with_names)
        rows = result.get("stocks") or []
        for r in rows:
            if not r or not r.get("code"):
                continue
            cu = str(r["code"]).upper()
            try:
                hit = _STATUS_CACHE.get(cu)
                base = dict(hit["data"]) if hit and isinstance(hit.get("data"), dict) else dict(r)
                for k in ("price", "bar_date", "bar_stale", "change_1d", "data_source", "pending"):
                    if k in r:
                        base[k] = r[k]
                base["date_fresh"] = _row_is_date_fresh(base, cu)
                base["expected_bar_date"] = _expected_bar_date_str(cu)
                _status_cache_put(cu, base)
            except Exception:
                pass
        if key == "__free_preview__":
            try:
                # 延迟导入，避免与 web_app 循环依赖
                import web_app as _wa
                if hasattr(_wa, "merge_free_preview_price_rows"):
                    _wa.merge_free_preview_price_rows(rows)
            except Exception:
                pass
        elif key is not None:
            _merge_price_fields_into_board(key, rows)
    except Exception:
        pass


def _schedule_price_date_refresh(key, stale_items: list) -> None:
    if not stale_items:
        return
    try:
        def _run():
            if not _BG_SEM.acquire(blocking=False):
                return  # 已有足够后台任务，跳过避免堆积
            try:
                _background_price_date_refresh(key, list(stale_items)[:80])
            finally:
                try:
                    _BG_SEM.release()
                except Exception:
                    pass
        threading.Thread(target=_run, daemon=True, name="price-date-refresh").start()
    except Exception:
        pass



def maybe_trim_caches() -> None:
    """健康检查/空闲时轻量裁剪进程缓存，避免 Render 免费实例 OOM。"""
    global _LAST_TRIM_TS
    now = time.time()
    if now - float(_LAST_TRIM_TS or 0) < 120:
        return
    _LAST_TRIM_TS = now
    try:
        # STATUS 过期清理
        dead = [ck for ck, v in list(_STATUS_CACHE.items()) if (now - v.get("ts", 0)) >= _STATUS_TTL]
        for ck in dead:
            _STATUS_CACHE.pop(ck, None)
        if len(_STATUS_CACHE) > _STATUS_CACHE_MAX:
            ordered = sorted(_STATUS_CACHE.items(), key=lambda x: x[1].get("ts", 0))
            for ck, _ in ordered[: max(0, len(_STATUS_CACHE) - _STATUS_CACHE_MAX)]:
                _STATUS_CACHE.pop(ck, None)
        # 看板缓存超上限
        if len(_CACHES) > _CACHES_MAX:
            items = sorted(
                ((v.get("ts") or 0, k) for k, v in list(_CACHES.items()) if not v.get("refreshing")),
                key=lambda x: x[0],
            )
            for _, k in items[: max(0, len(_CACHES) - _CACHES_MAX)]:
                _CACHES.pop(k, None)
        import gc
        gc.collect()
    except Exception:
        pass


def _note_force_streak(key, force: bool) -> int:
    """记录手动刷新连击；3 分钟内累计，返回当前次数。"""
    if not force:
        return 0
    now = time.time()
    k = str(key)
    ent = _FORCE_STREAK.get(k) or {"n": 0, "ts": 0.0}
    if now - float(ent.get("ts") or 0) > 180:
        ent = {"n": 0, "ts": now}
    ent["n"] = int(ent.get("n") or 0) + 1
    ent["ts"] = now
    _FORCE_STREAK[k] = ent
    return int(ent["n"])


def _hard_purge_stale_symbols(stocks_or_items) -> list:
    """对非最新交易日代码：清 STATUS + K 线缓存，返回 [(code,name),...]。"""
    from data_fetcher import invalidate_kline_cache
    stale = []
    seen = set()
    # stocks list of dicts or items list of tuples
    rows = []
    for x in stocks_or_items or []:
        if isinstance(x, dict):
            rows.append(x)
        elif isinstance(x, (list, tuple)) and x:
            rows.append({"code": x[0], "name": x[1] if len(x) > 1 else x[0]})
        else:
            rows.append({"code": x})
    tagged, stale_items = _tag_stocks_date_freshness(rows)
    # 若传入的是 items 且无 bar_date，全部视为需强刷
    if not stale_items and rows:
        for r in rows:
            code = str((r or {}).get("code") or "").strip().upper()
            if not code or code in seen:
                continue
            if not _bar_date_str(r) or not _row_is_official_close(r, code):
                stale_items.append((code, (r or {}).get("name") or code))
    for code, name in stale_items:
        code = str(code).upper()
        if code in seen:
            continue
        seen.add(code)
        stale.append((code, name or code))
        _STATUS_CACHE.pop(code, None)
        try:
            invalidate_kline_cache(code)
            invalidate_kline_cache(str(code).lower())
        except Exception:
            pass
        try:
            import cache as _cache
            _cache.delete(_status_persist_key(code))
        except Exception:
            pass
    return stale


# 看板响应路径不得同步访问 position_advice_logs / 远端 cache。
# 历史回退读取和快照双写均在独立小线程池执行，并按 symbol/day 去重。
_POS_ADVICE_IO = ThreadPoolExecutor(max_workers=2, thread_name_prefix="pos-advice-io")
_POS_ADVICE_LOCK = threading.Lock()
_POS_ADVICE_HISTORY_CACHE = {}   # symbol -> {ts, row}
_POS_ADVICE_HISTORY_PENDING = set()
_POS_ADVICE_WRITE_PENDING = set()
_POS_ADVICE_WRITE_LAST = {}       # (symbol, day) -> (signature, attempted_at)
_POS_ADVICE_HISTORY_TTL = 300
_POS_ADVICE_WRITE_RETRY = 300


def _load_pos_advice_history_async(code: str) -> None:
    key = str(code or "").strip().upper()
    if not key:
        return
    with _POS_ADVICE_LOCK:
        cached = _POS_ADVICE_HISTORY_CACHE.get(key)
        if cached and time.time() - cached.get("ts", 0) < _POS_ADVICE_HISTORY_TTL:
            return
        if key in _POS_ADVICE_HISTORY_PENDING:
            return
        _POS_ADVICE_HISTORY_PENDING.add(key)

    def _run():
        row = None
        try:
            import cache as _cache
            rows = _cache.get_position_advice(key) or []
            row = next((r for r in rows if isinstance(r, dict) and
                        (r.get("percentile") is not None or r.get("score") is not None or
                         r.get("days_to_cover") is not None or r.get("short_pct_float") is not None)), None)
        except Exception:
            row = None
        finally:
            with _POS_ADVICE_LOCK:
                _POS_ADVICE_HISTORY_CACHE[key] = {"ts": time.time(), "row": row}
                _POS_ADVICE_HISTORY_PENDING.discard(key)

    try:
        _POS_ADVICE_IO.submit(_run)
    except Exception:
        with _POS_ADVICE_LOCK:
            _POS_ADVICE_HISTORY_PENDING.discard(key)


def _cached_pos_advice_history(code: str):
    key = str(code or "").strip().upper()
    with _POS_ADVICE_LOCK:
        hit = _POS_ADVICE_HISTORY_CACHE.get(key)
        if hit and time.time() - hit.get("ts", 0) < _POS_ADVICE_HISTORY_TTL:
            return hit.get("row")
    _load_pos_advice_history_async(key)
    return None


def _persist_pos_advice_async(code: str, row: dict, si=None) -> None:
    key = str(code or "").strip().upper()
    day = str((row or {}).get("bar_date") or (si or {}).get("settlement_date") or "")[:10]
    if not key or not day:
        return
    is_us_row = _is_us_crowding_symbol(key, (row or {}).get("market"))
    si = si or {
        "short_interest": (row or {}).get("short_interest"),
        "float_shares": (row or {}).get("float_shares"),
        "short_pct_float": (row or {}).get("short_pct_float"),
        "days_to_cover": (row or {}).get("days_to_cover"),
        "composite": (float(row.get("crowding_pct")) / 100.0
                      if is_us_row and row.get("crowding_pct") is not None and
                      not str(row.get("crowding_source") or "").startswith("成交量历史分位") else None),
        "history": (row or {}).get("short_history") or [],
    }
    metric_type = (
        "short_composite_score" if is_us_row and si.get("composite") is not None
        else "short_interest_incomplete" if is_us_row and (si.get("short_pct_float") is not None or si.get("days_to_cover") is not None)
        else "volume_percentile"
    )
    # 看板价格字段可能带有占位符（如 "-" / "…"）或非有限数值；
    # 数据库 price 为 numeric，无法解析时按可空字段写入 NULL。
    raw_price = row.get("price")
    try:
        safe_price = float(raw_price)
        if not np.isfinite(safe_price):
            safe_price = None
    except (TypeError, ValueError, OverflowError):
        safe_price = None
    payload = {
        "bar_date": day,
        "level": row.get("crowding_level") or "",
        "percentile": row.get("crowding_pct") if (not is_us_row or metric_type == "volume_percentile") else None,
        "score": si.get("composite") if is_us_row else None,
        "metric_type": metric_type,
        "speed": row.get("crowding_speed") or "",
        "reason": si.get("source") or row.get("crowding_source") or "",
        "source": si.get("source") or row.get("crowding_source") or "",
        "as_of": si.get("settlement_date") or row.get("bar_date") or "",
        "short_interest": si.get("short_interest"),
        "float_shares": si.get("float_shares"),
        "short_pct_float": si.get("short_pct_float") if is_us_row else None,
        "days_to_cover": si.get("days_to_cover") if is_us_row else None,
        "history": None,
        "short_history": si.get("history") if is_us_row else None,
        "provider": si.get("provider"),
        "listing_exchange": si.get("listing_exchange"),
        "price": safe_price,
        "quality_status": "valid" if row.get("crowding_pct") is not None or row.get("short_pct_float") is not None else "partial",
    }
    signature = tuple(str(payload.get(k)) for k in (
        "level", "percentile", "score", "metric_type", "speed", "source",
        "short_interest", "float_shares", "short_pct_float", "days_to_cover", "price",
    ))
    marker = (key, day)
    now = time.time()
    with _POS_ADVICE_LOCK:
        previous = _POS_ADVICE_WRITE_LAST.get(marker)
        if previous and previous[0] == signature and now - previous[1] < _POS_ADVICE_WRITE_RETRY:
            return
        if marker in _POS_ADVICE_WRITE_PENDING:
            return
        _POS_ADVICE_WRITE_PENDING.add(marker)

    def _run():
        try:
            import cache as _cache
            _cache.append_position_advice(key, payload)
            with _POS_ADVICE_LOCK:
                _POS_ADVICE_WRITE_LAST[marker] = (signature, time.time())
        except Exception:
            pass
        finally:
            with _POS_ADVICE_LOCK:
                _POS_ADVICE_WRITE_PENDING.discard(marker)

    try:
        _POS_ADVICE_IO.submit(_run)
    except Exception:
        with _POS_ADVICE_LOCK:
            _POS_ADVICE_WRITE_PENDING.discard(marker)


def _fill_crowding_if_missing(stocks: list) -> list:
    """只做内存补齐；历史读取与 Supabase/Redis 持久化均异步执行。"""
    if not stocks:
        return stocks
    out = []
    for row in stocks:
        if not isinstance(row, dict):
            out.append(row)
            continue
        s = dict(row)
        code = str(s.get("code") or "").strip().upper()
        if not code:
            out.append(s)
            continue
        is_us = _is_us_crowding_symbol(code, s.get("market"))
        has_primary_live = s.get("crowding_pct") is not None
        if has_primary_live:
            _persist_pos_advice_async(code, s)
        else:
            saved = _cached_pos_advice_history(code)
            if saved:
                s["crowding_pct"] = (
                    round(float(saved["score"]) * 100, 1) if saved.get("score") is not None
                    else saved.get("percentile")
                )
                s["crowding_level"] = saved.get("level") or ""
                s["crowding_speed"] = saved.get("speed") or ""
                if s.get("short_pct_float") is None:
                    s["short_pct_float"] = saved.get("short_pct_float")
                if s.get("days_to_cover") is None:
                    s["days_to_cover"] = saved.get("days_to_cover")
                s["crowding_source"] = (
                    f"历史回退（截至{str(saved.get('bar_date') or saved.get('as_of') or '')[:10]}） · "
                    f"{saved.get('source') or '已保存指标'}"
                )
                s["crowding_stale"] = True
            elif any(s.get(k) is not None for k in ("short_pct_float", "days_to_cover")):
                _persist_pos_advice_async(code, s)

        if is_us:
            source = str(s.get("crowding_source") or "")
            if not (source.startswith(("成交量历史分位", "成交量活跃度", "FINRA 官方", "Nasdaq 官方"))
                    and s.get("crowding_pct") is not None):
                si = _get_cached_short(code)  # 仅读进程内缓存；缺失时只排后台数据源任务
                if si:
                    s["days_to_cover"] = si.get("days_to_cover") if si.get("days_to_cover") is not None else s.get("days_to_cover")
                    s["short_pct_float"] = si.get("short_pct_float") if si.get("short_pct_float") is not None else s.get("short_pct_float")
                    comp = si.get("composite")
                    if comp is not None:
                        s["crowding_pct"] = round(float(comp) * 100, 1)
                        s["crowding_level"] = _short_composite_level(comp)
                        s["crowding_source"] = si.get("source") or "FINRA/Nasdaq 官方空头数据"
                    days = si.get("days_to_cover")
                    s["crowding_speed"] = (
                        f"空头占流通{s.get('short_pct_float') if s.get('short_pct_float') is not None else '--'}% · "
                        f"回补{days if days is not None else '--'}天"
                    )
                    if comp is not None or s.get("short_pct_float") is not None or days is not None:
                        _persist_pos_advice_async(code, s, si)
        out.append(s)
    return out

def _annotate_and_maybe_refresh_dates(out: dict, key, items: list = None) -> dict:
    """响应前打标；有过旧现价日期则后台更新缓存。"""
    if not isinstance(out, dict):
        return out
    stocks = out.get("stocks") or []
    stocks = _fill_crowding_if_missing(stocks)
    tagged, stale = _tag_stocks_date_freshness(stocks)
    out = dict(out)
    out["stocks"] = tagged
    out["date_stale_count"] = len(stale)
    out["cache_date_stale"] = len(stale) > 0
    # 后台补齐；items 用于补全 name
    name_map = {}
    if items:
        for c, n in items:
            name_map[str(c).upper()] = n
    stale_named = [(c, name_map.get(c, n)) for c, n in stale]
    if not stale_named and items:
        # 也检查 items 里缓存缺失的
        have = {str(s.get("code")).upper() for s in tagged if s}
        for c, n in items:
            cu = str(c).upper()
            if cu not in have:
                stale_named.append((cu, n or cu))
    _schedule_price_date_refresh(key, stale_named)
    return out


def _has_usable_stocks(data: dict) -> bool:
    for s in (data or {}).get("stocks") or []:
        if not s or s.get("error"):
            continue
        px = s.get("price")
        if px not in (None, "", "-", "…") and s.get("signal") not in (None, "", "计算中"):
            return True
    return False


def _align_stocks_to_items(stocks, items: list) -> list:
    """按当前自选列表对齐行：去掉已删、为新增代码补占位。"""
    if not items:
        return []
    by = {}
    for s in stocks or []:
        if s and s.get('code') is not None:
            by[str(s['code']).upper()] = dict(s)
    out = []
    for c, n in items:
        cu = str(c).upper()
        if cu in by:
            row = dict(by[cu])
            if n:
                row['name'] = n
            out.append(row)
        else:
            out.append({
                'code': c, 'name': n or c,
                'market': '美股' if not str(c).isdigit() else 'A股',
                'price': '-', 'bar_date': '', 'change_1d': None, 'change_5d': None,
                'signal': '计算中', 'signal_color': 'gray',
                'action': '计算中', 'action_color': 'gray',
                'timing': '—', 'timing_color': 'gray',
                'trend_filter': '—', 'trend_filter_color': 'gray',
                'nine_turn': '—', 'high_low': '—',
                'pending': True, 'error': None,
            })
    return out


def _prev_updated_at(cache_entry) -> str:
    if not cache_entry or not isinstance(cache_entry.get("data"), dict):
        return ""
    return (cache_entry["data"].get("updated_at")
            or cache_entry["data"].get("prev_updated_at")
            or "")


def _placeholder_row(code: str, name: str) -> dict:
    return {
        'code': code, 'name': name or code,
        'market': '美股' if not str(code).isdigit() else 'A股',
        'price': '-', 'bar_date': '', 'change_1d': None, 'change_5d': None,
        'signal': '计算中', 'signal_color': 'gray',
        'action': '计算中', 'action_color': 'gray',
        'timing': '—', 'timing_color': 'gray',
        'trend_filter': '—', 'trend_filter_color': 'gray',
        'nine_turn': '—', 'high_low': '—',
        'analyst_target': None, 'analyst_upside_pct': None,
        'pending': True, 'error': None,
    }


def _row_usable(s: dict) -> bool:
    if not s or s.get('error') or s.get('pending'):
        return False
    px = s.get('price')
    return px not in (None, '', '-', '…') and s.get('signal') not in (None, '', '计算中')


def _compute_watchlist(items: list = None, user_id: int = None, key=None,
                       bust_status_cache: bool = False,
                       bust_analyst_target_cache: bool = False) -> dict:
    """并行计算看板；刷新时以旧行为底图逐只替换，并控制内存。"""
    _refresh_started = time.perf_counter()
    _worker_timings = []
    _worker_timing_lock = threading.Lock()
    _failed_count = 0
    if items is None:
        items = resolve_watchlist_items(user_id)
    total = len(items)
    name_of = {str(c): (n or c) for c, n in items}

    if bust_analyst_target_cache:
        try:
            from data_fetcher import invalidate_analyst_target_cache
            for c, _ in items:
                invalidate_analyst_target_cache(c)
        except Exception:
            logger.exception("[watchlist] 分析师目标价缓存清理失败")

    def _sort_key(x):
        return (0 if (x.get('market') or '美股') == '美股' else 1, str(x.get('code') or ''))

    base = {}
    prev_ts = ""
    existing = _CACHES.get(key) if key is not None else None
    if existing:
        prev_ts = _prev_updated_at(existing)
        if isinstance(existing.get('data'), dict):
            for s in existing['data'].get('stocks') or []:
                if s and s.get('code'):
                    base[str(s['code']).upper()] = dict(s)

    if bust_status_cache:
        # 用户手动刷新：每只都清 STATUS/K线，必须实拉，避免「点了刷新仍用旧缓存」
        try:
            from data_fetcher import invalidate_kline_cache
        except Exception:
            invalidate_kline_cache = None
        for c, _ in items:
            cu = str(c).strip().upper()
            _STATUS_CACHE.pop(cu, None)
            if invalidate_kline_cache:
                try:
                    invalidate_kline_cache(c)
                    invalidate_kline_cache(cu)
                except Exception:
                    pass

    def _assemble(done_map: dict) -> list:
        rows = []
        for c, n in items:
            cu = str(c).upper()
            new_r = dict(done_map[cu]) if cu in done_map else None
            old_r = dict(base[cu]) if cu in base else None
            if new_r and old_r:
                # 新行只有价、指标是空：不要用它盖掉已有指标，除非它是更新的收盘且旧行不是收盘
                new_thin = _row_incomplete(new_r) or _row_richness(new_r) + 2 < _row_richness(old_r)
                if bust_status_cache and not new_thin:
                    npx = new_r.get('price')
                    r = dict(new_r) if npx not in (None, '', '-', '…') else _row_fresher(new_r, old_r)
                else:
                    r = _row_fresher(new_r, old_r)
                    if new_thin and _row_is_official_close(new_r, cu) and not _row_is_official_close(old_r, cu):
                        r = dict(old_r)
                        for k in ("price", "bar_date", "bar_stale", "change_1d", "fetched_at", "data_source"):
                            if new_r.get(k) not in (None, "", "-"):
                                r[k] = new_r.get(k)
                        r["indicators_stale"] = True
                r['name'] = n or r.get('name') or c
                r['pending'] = False
                rows.append(r)
            elif new_r:
                r = new_r
                r['name'] = n or r.get('name') or c
                r['pending'] = False
                rows.append(r)
            elif old_r and _row_usable(old_r):
                r = old_r
                r['name'] = n or r.get('name') or c
                rows.append(r)
            else:
                rows.append(_placeholder_row(c, n or c))
        rows.sort(key=_sort_key)
        return rows

    if key is not None:
        display0 = _assemble({})
        _caches_put(key, {
            'data': {
                'success': True, 'computing': True,
                'updated_at': prev_ts, 'prev_updated_at': prev_ts,
                'count': sum(1 for s in display0 if _row_usable(s)),
                'total': total,
                'summary': (existing.get('data') or {}).get('summary', {}) if existing else {},
                'stocks': display0,
                'symbols': [{'code': c, 'name': n} for c, n in items],
            },
            'ts': (existing.get('ts') if existing else time.time()),
            'refreshing': True,
        })

    done_map = {}
    # 并行计算；每完成 1～3 个写进度（大列表更密），避免只见前 5 只
    _batch = 1 if total <= 8 else 3
    _done_n = 0
    _workers = min(2, max(1, len(items)))  # Render 免费实例：最多 2 路并行，防分析页并发时 OOM
    _workers_submitted_at = time.perf_counter()
    with ThreadPoolExecutor(max_workers=_workers) as ex:
        def _one(code, name):
            _worker_started = time.perf_counter()
            try:
                cu = str(code).upper()
                prev = base.get(cu) if base else None
                if not prev or _row_incomplete(prev):
                    persisted = _load_persisted_status(cu)
                    if persisted:
                        prev = persisted
                # 收盘后的最新价才跳过。盘中快照在手动刷新时重拉收盘价。
                if bust_status_cache:
                    fl = True
                    if prev and (not _row_incomplete(prev)) and _row_is_official_close(prev, cu):
                        try:
                            fl = _row_close_is_stale(prev, cu)
                        except Exception:
                            fl = True
                elif prev and (not _row_incomplete(prev)) and _row_is_official_close(prev, cu):
                    fl = False
                elif prev and (not _row_incomplete(prev)) and _row_price_date_fresh(prev, cu):
                    fl = False
                else:
                    fl = True
                # A manual refresh still reuses a verified complete official-close row
                # when it is not stale. Seed the process cache so _status_dict_cached
                # does not fetch the identical persisted row from Supabase again.
                if (
                    bust_status_cache and not fl and prev
                    and not _row_incomplete(prev)
                    and _row_is_official_close(prev, cu)
                ):
                    _STATUS_CACHE[cu] = {"ts": time.time(), "data": dict(prev)}
                return _status_dict_cached(code, name, 300, force_live=fl,
                                           force_analyst_target=bust_analyst_target_cache)
            finally:
                _elapsed_ms = (time.perf_counter() - _worker_started) * 1000
                _queue_wait_ms = max(0.0, (_worker_started - _workers_submitted_at) * 1000)
                with _worker_timing_lock:
                    _worker_timings.append((_elapsed_ms, _queue_wait_ms))
        futs = {ex.submit(_one, code, name): code for code, name in items}
        for fut in as_completed(futs):
            code = futs[fut]
            try:
                row = fut.result()
            except Exception:
                _failed_count += 1
                logger.exception("[watchlist] 单只股票计算失败")
                row = {
                    'code': code, 'name': name_of.get(str(code), code),
                    'market': '美股' if not str(code).isdigit() else 'A股',
                    'price': '-', 'signal': '观望', 'error': '获取失败', 'pending': False,
                }
            done_map[str(code).upper()] = row
            _done_n += 1
            # 每 5 个或全部完成时更新一次，减少缓存写抖动；轮询可见分批结果
            if key is not None and (_done_n % _batch == 0 or _done_n >= total):
                display = _assemble(done_map)
                entry = _CACHES.get(key) or {}
                entry['data'] = {
                    'success': True, 'computing': True,
                    'updated_at': prev_ts, 'prev_updated_at': prev_ts,
                    'count': sum(1 for s in display if _row_usable(s)),
                    'total': total, 'summary': {},
                    'stocks': display,
                    'symbols': [{'code': c, 'name': n} for c, n in items],
                    'progress': {'done': _done_n, 'total': total},
                }
                entry['refreshing'] = True
                entry['ts'] = time.time()
                _CACHES[key] = entry

    partial = _assemble(done_map)
    # 再与 base 逐行取更新，双保险
    try:
        fixed = []
        for s in partial:
            if not s or not s.get("code"):
                fixed.append(s)
                continue
            cu = str(s.get("code")).upper()
            fixed.append(_row_fresher(s, base.get(cu)) if cu in base else s)
        partial = fixed
    except Exception:
        pass
    summary = {'即将上涨关注': 0, '上涨见顶关注': 0, '下跌观望': 0, 'error': 0}
    for s in partial:
        if s.get('error'):
            summary['error'] += 1
            # 错误行也计入观望侧，保证三类之和 ≈ 列表总数
            summary['下跌观望'] += 1
            continue
        if s.get('pending') or s.get('signal') == '计算中':
            summary['下跌观望'] += 1
            continue
        sig = (s.get('signal') or '').strip()
        act = (s.get('action') or '').strip()
        if sig == '即将上涨关注' or act in ('关注买入', '阶梯抄底关注', '轻仓试探', '轻仓加仓', '关注加仓'):
            summary['即将上涨关注'] += 1
        elif sig == '上涨见顶关注' or act in ('关注卖出', '阶梯止盈关注', '减仓观察'):
            summary['上涨见顶关注'] += 1
        else:
            # 观望 / 九转背离·观望 / 轻仓观察 / 持有 等一律进观望桶
            summary['下跌观望'] += 1

    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    final = {
        'success': True, 'computing': False,
        'updated_at': now_str,
        'count': len(partial), 'total': total,
        'summary': summary, 'stocks': partial,
        'symbols': [{'code': c, 'name': n} for c, n in items],
        'progress': {'done': total, 'total': total},
        'cache_flushed': True,
    }
    try:
        final = _annotate_and_maybe_refresh_dates(final, key, items)
        partial = final.get('stocks') or partial
    except Exception:
        pass
    # 刷新完成：强制把最新行写回单标的状态缓存 + 看板缓存，避免下次仍命中旧 STATUS/看板
    try:
        for s in partial:
            if not s or not s.get('code'):
                continue
            if s.get('pending') or s.get('signal') == '计算中':
                continue
            cu = str(s['code']).strip().upper()
            row = dict(s)
            row['pending'] = False
            _status_cache_put(cu, row)
    except Exception:
        pass
    if key is not None:
        _caches_put(key, {'data': final, 'ts': time.time(), 'refreshing': False})
        # 再写一次，防止 put 过程中被并发覆盖回 computing 中态
        try:
            _CACHES[key] = {'data': dict(final), 'ts': time.time(), 'refreshing': False}
        except Exception:
            pass
    try:
        import gc
        gc.collect()
    except Exception:
        pass
    try:
        _elapsed = sorted(x[0] for x in _worker_timings)
        _queue_wait = sorted(x[1] for x in _worker_timings)
        def _percentile(values, p):
            if not values:
                return 0.0
            return values[min(len(values) - 1, int((len(values) - 1) * p))]
        _source_counts = {}
        for _row in done_map.values():
            _source = str((_row or {}).get("data_source") or "unknown")
            _source_counts[_source] = _source_counts.get(_source, 0) + 1
        print(
            "watchlist_refresh_batch "
            f"total={total} workers={_workers} force_live={bool(bust_status_cache)} "
            f"duration_ms={(time.perf_counter() - _refresh_started) * 1000:.2f} "
            f"worker_ms_median={_percentile(_elapsed, 0.5):.2f} "
            f"worker_ms_p90={_percentile(_elapsed, 0.9):.2f} "
            f"worker_ms_max={max(_elapsed) if _elapsed else 0.0:.2f} "
            f"queue_wait_ms_p90={_percentile(_queue_wait, 0.9):.2f} "
            f"failed={_failed_count} sources={_source_counts}",
            flush=True,
        )
    except Exception:
        pass
    return final


def _background_refresh(key, items, user_id, bust_status_cache: bool = False,
                        bust_analyst_target_cache: bool = False):
    """后台刷新某个看板缓存；任务级异常必须显式暴露，不能伪装成全部成功。"""
    refresh_exception = None
    try:
        _compute_watchlist(items=items, user_id=user_id, key=key,
                           bust_status_cache=bust_status_cache,
                           bust_analyst_target_cache=bust_analyst_target_cache)
    except Exception as exc:
        refresh_exception = exc
        logger.exception(
            "[watchlist] 后台看板刷新任务失败 symbols=%s",
            len(items or []),
        )
    finally:
        entry = _CACHES.get(key)
        total = len(items) if items else 0
        if not entry:
            failed_data = {
                'success': True, 'computing': False,
                'updated_at': '',
                'count': 0, 'total': total,
                'summary': {}, 'stocks': [],
                'progress': {'done': 0, 'total': total},
            }
            if refresh_exception is not None:
                failed_data['refresh_failed'] = True
                failed_data['refresh_error'] = '后台计算异常，未能完成本次刷新'
            _CACHES[key] = {
                'data': failed_data,
                'ts': time.time(), 'refreshing': False,
            }
            return

        entry['refreshing'] = False
        data = entry.get('data')
        if not isinstance(data, dict):
            data = {}
            entry['data'] = data
        data['computing'] = False
        data.setdefault('total', total)

        if refresh_exception is not None:
            # 保留上次成功时间和已计算行；不得将失败任务标记为 done=total。
            data['refresh_failed'] = True
            data['refresh_error'] = '后台计算异常，已保留已有行情'
            progress = data.get('progress') if isinstance(data.get('progress'), dict) else {}
            try:
                done = max(0, min(int(progress.get('done') or 0), int(progress.get('total') or total)))
            except (TypeError, ValueError):
                done = 0
            data['progress'] = {'done': done, 'total': total}
        else:
            data.pop('refresh_failed', None)
            data.pop('refresh_error', None)
            # 正常完成才把进度标记为全部完成。
            data['progress'] = {'done': total, 'total': total}

        # 只有正常完成且确有可用行时才更新完成时间；失败时保留旧时间。
        if refresh_exception is None:
            if not data.get('updated_at') or data.get('updated_at') == data.get('prev_updated_at'):
                stocks = data.get('stocks') or []
                usable = any(
                    s and not s.get('pending') and s.get('price') not in (None, '', '-', '…')
                    for s in stocks
                )
                if usable or not data.get('updated_at'):
                    data['updated_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')

        entry['ts'] = time.time()
        _CACHES[key] = entry


def get_watchlist_status(user_id=None, force: bool = False, is_admin: bool = False,
                         access_token: str = None, hard: bool = False,
                         watchlist_items: list = None) -> dict:
    """
    获取关注股票看板状态（接口永远秒回）。
      - 已登录且有自选 → 计算该用户看板
      - 已登录普通用户自选为空 → 空列表（允许删光，不回退）
      - 已登录管理员自选为空 → 管理员全量默认看板
      - 未登录 → 精简默认看板（约 7 只）
      - 读自选库失败 → 降级为对应默认列表，避免整页失败
    """
    if user_id is not None:
        cache_uid = str(user_id)
        user_items = None
        read_err = None
        try:
            if watchlist_items is None:
                user_items = get_user_watchlist_symbols(user_id, access_token)
            else:
                user_items = [
                    (str(row.get("symbol") or "").strip().upper(), str(row.get("name") or ""))
                    for row in watchlist_items
                    if isinstance(row, dict) and str(row.get("symbol") or "").strip()
                ]
        except Exception as e:
            read_err = str(e)[:120]
            user_items = None

        if user_items:
            key, items = cache_uid, user_items
        elif user_items is not None and len(user_items) == 0 and not is_admin:
            # 明确空列表（读成功且无行）
            empty = {
                'success': True,
                'computing': False,
                'updated_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'count': 0,
                'total': 0,
                'summary': {},
                'stocks': [],
                'empty': True,
            }
            _CACHES[cache_uid] = {'data': empty, 'ts': time.time(), 'refreshing': False}
            return empty
        elif is_admin:
            key, items = f"admin_default:{cache_uid}", list(WATCHLIST_ADMIN_DEFAULT.items())
        else:
            # 读库失败：降级精简默认，标记 degraded，避免登录后整板失败
            key, items = f"user_fallback:{cache_uid}", list(WATCHLIST_USER_DEFAULT.items())
    else:
        key, items = 0, list(WATCHLIST_USER_DEFAULT.items())

    now = time.time()
    cache = _CACHES.get(key)
    force_streak = _note_force_streak(key, bool(force))
    # 连续手动刷新 ≥3 次：对仍非最新日期的代码强制清缓存
    hard = bool(hard) or (bool(force) and force_streak >= 3)
    # 连续第三次手动刷新（或显式 hard）同时穿透分析师目标价的独立缓存。
    bust_analyst_target_cache = bool(hard)
    hard_purged = []
    # 同一看板已有后台刷新时，复用该任务；不能再次逐只清 K 线/远端持久化缓存。
    # 否则重复点击会在计算过程中删除正在更新的状态，并额外串行等待 Supabase。
    refresh_in_progress = bool(cache and cache.get("refreshing"))
    # 盘后手动刷新：先清掉还不是收盘后抓取的代码，避免只提示不清缓存
    if force and cache and isinstance(cache.get("data"), dict) and not refresh_in_progress:
        try:
            hard_purged = _hard_purge_stale_symbols(cache["data"].get("stocks") or items)
        except Exception:
            hard_purged = []
    if hard and cache and isinstance(cache.get("data"), dict) and not refresh_in_progress:
        hard_purged = _hard_purge_stale_symbols(cache["data"].get("stocks") or items)
        if not hard_purged:
            hard_purged = _hard_purge_stale_symbols(items)
    elif hard and not refresh_in_progress:
        hard_purged = _hard_purge_stale_symbols(items)

    # 卡死看门狗：refreshing 过久且进度仍为 0，释放状态允许重开后台
    try:
        if cache and cache.get('refreshing'):
            age = now - float(cache.get('ts') or 0)
            pdata = cache.get('data') if isinstance(cache.get('data'), dict) else {}
            pr = (pdata.get('progress') or {}) if isinstance(pdata, dict) else {}
            done_n = int(pr.get('done') or 0)
            if age > 180:
                cache['refreshing'] = False
                if isinstance(pdata, dict):
                    pdata['computing'] = False
                    pdata['stalled'] = True
                    pdata['refresh_error'] = (
                        f"后台刷新超过 180 秒未完成（已完成 {done_n}/{pdata.get('total') or 0}）"
                    )
                cache['ts'] = now - _WATCHLIST_SOFT_TTL - 1
    except Exception:
        pass

    # 资源繁忙时进入短暂冷却；普通轮询直接返回缓存，不重复创建后台线程。
    if cache and not force:
        try:
            retry_after = float(cache.get('retry_after') or 0)
        except (TypeError, ValueError):
            retry_after = 0
        if retry_after > now and isinstance(cache.get('data'), dict):
            out = dict(cache['data'])
            out['computing'] = False
            out['refresh_deferred'] = True
            out['refresh_error'] = out.get('refresh_error') or '后台计算资源繁忙，已保留现有行情'
            return _annotate_and_maybe_refresh_dates(out, key, items)
        elif retry_after:
            cache.pop('retry_after', None)
            cache.pop('refresh_deferred', None)

    # 软 TTL：完整可用数据 → 毫秒级返回；但必须与当前自选 codes 对齐
    # 若后台仍在 refreshing（例如刚点了二次强制刷新），禁止早退，否则前端停轮询、页面不重绘
    if (not force and cache and isinstance(cache.get('data'), dict)
            and not cache.get('refreshing')
            and (now - cache.get('ts', 0)) < _WATCHLIST_SOFT_TTL
            and _has_usable_stocks(cache['data'])):
        out = dict(cache['data'])
        aligned = _align_stocks_to_items(out.get('stocks') or [], items)
        # 自选有增删时不能当纯命中，需后台补齐新代码
        cached_codes = {str(s.get('code')).upper() for s in (out.get('stocks') or []) if s}
        want_codes = {str(c).upper() for c, _ in items}
        incomplete = [s for s in aligned if _row_incomplete(s)]
        if cached_codes == want_codes and not incomplete:
            out['stocks'] = aligned
            out['count'] = len(aligned)
            out['total'] = len(items)
            out['symbols'] = [{'code': c, 'name': n} for c, n in items]
            out['computing'] = False
            out['cache_hit'] = True
            out['stale'] = False
            return _annotate_and_maybe_refresh_dates(out, key, items)
        # codes 不一致：走 SWR 刷新

    # SWR：有上次结果 → 立刻返回对齐后的列表（新增代码先占位），后台刷新
    if cache and isinstance(cache.get('data'), dict) and _has_usable_stocks(cache['data']):
        out = dict(cache['data'])
        out['stocks'] = _align_stocks_to_items(out.get('stocks') or [], items)
        out['count'] = len(out['stocks'])
        out['total'] = len(items)
        out['symbols'] = [{'code': c, 'name': n} for c, n in items]
        out['cache_hit'] = True
        out['stale'] = (now - cache.get('ts', 0)) >= _WATCHLIST_SOFT_TTL
        prev_ts = out.get('updated_at') or out.get('prev_updated_at') or ''
        out['prev_updated_at'] = prev_ts
        out['updated_at'] = prev_ts  # 刷新完成前不改展示时间
        # 交易日未变（含周末）：锁定已有九转/操盘，不因 45s TTL 或普通刷新重算
        session_locked = False
        try:
            # 手动刷新不锁。盘中快照即使日期已是今天，也不能挡住盘后收盘重拉。
            session_locked = (not force) and (not hard) and _rows_all_session_fresh(out.get('stocks') or [])
        except Exception:
            session_locked = False
        if session_locked:
            force_needed = False
            out['computing'] = False
            out['cache_hit'] = True
            out['stale'] = False
            out['skipped_force'] = True
            out['session_locked'] = True
            return _annotate_and_maybe_refresh_dates(out, key, items)
        force_needed = bool(force)
        if hard and hard_purged:
            force_needed = True
        need_refresh = force_needed or out['stale'] or any(
            _row_incomplete(s) for s in (out.get('stocks') or [])
        )
        if need_refresh:
            start_refresh = False
            with _refresh_lock:
                c2 = _CACHES.get(key)
                # 同一看板已有任务时，普通刷新和 force 刷新都复用该任务。
                # 不得把仍在运行的任务标记为 stopped 后再启动第二个线程；
                # 否则第二个线程可能拿不到全局信号量，却把第一个任务的状态清成 false。
                if c2 and c2.get('refreshing'):
                    out['computing'] = True
                else:
                    if c2 is None:
                        c2 = {'data': out, 'ts': time.time(), 'refreshing': False}
                        _CACHES[key] = c2
                    c2['refreshing'] = True
                    if isinstance(c2.get('data'), dict):
                        c2['data']['computing'] = True
                        c2['data']['prev_updated_at'] = prev_ts
                        c2['data']['updated_at'] = prev_ts
                        c2['data']['progress'] = {
                            'done': 0,
                            'total': len(items),
                        }
                        c2['data'].pop('refresh_failed', None)
                        c2['data'].pop('refresh_error', None)
                    start_refresh = True
            if start_refresh:
                def _run_bg():
                    # 不在后台线程等待全局计算锁；拿不到资源就冷却，避免堆积等待线程。
                    got = _BG_SEM.acquire(blocking=False)
                    if not got:
                        ent = _CACHES.get(key)
                        if ent:
                            ent['refreshing'] = False
                            ent['retry_after'] = time.time() + 20
                            ent['refresh_deferred'] = True
                            if isinstance(ent.get('data'), dict):
                                ent['data']['computing'] = False
                                ent['data']['refresh_deferred'] = True
                                ent['data']['refresh_error'] = "后台计算资源繁忙，已保留现有行情，请 20 秒后重试"
                            ent['ts'] = time.time()
                        return
                    try:
                        ent = _CACHES.get(key)
                        if ent:
                            ent.pop('retry_after', None)
                            ent.pop('refresh_deferred', None)
                        _background_refresh(key, items, user_id, bool(force or hard),
                                           bust_analyst_target_cache=bust_analyst_target_cache)
                    finally:
                        try:
                            _BG_SEM.release()
                        except Exception:
                            pass
                threading.Thread(target=_run_bg, daemon=True, name="wl-refresh").start()
            out['computing'] = True
            if hard:
                out['hard_refresh'] = True
                out['hard_purged'] = [c for c, _ in (hard_purged or [])]
                out['force_streak'] = force_streak
        else:
            out['computing'] = bool(cache.get('refreshing'))
        out = _annotate_and_maybe_refresh_dates(out, key, items)
        if hard:
            out['hard_refresh'] = True
            out['hard_purged'] = [c for c, _ in (hard_purged or [])]
            out['force_streak'] = force_streak
        return out

    # 无可用缓存：骨架 + 后台计算
    with _refresh_lock:
        cache = _CACHES.get(key)
        if not (cache and cache.get('refreshing')):
            item_codes = [c for c, _ in items]
            item_name = {c: n for c, n in items}
            prev = []
            prev_ts = _prev_updated_at(cache) if cache else ''
            if cache and isinstance(cache.get('data'), dict):
                prev = list(cache['data'].get('stocks') or [])
            code_set = set(item_codes)
            seeded = [s for s in prev if s.get('code') in code_set]
            have = {str(s.get('code') or '').upper() for s in seeded}
            for c in item_codes:
                cu = str(c).upper()
                if cu in have:
                    continue
                # 冷启动 API 响应不能逐只同步读取远端状态缓存（Supabase/Upstash）。
                # 后台 _compute_watchlist 的 worker 会并发恢复持久状态；此处先返回占位，
                # 前端同时可从本地完整快照恢复旧数据。
                seeded.append({
                        'code': c, 'name': item_name.get(c) or c,
                        'market': '美股' if not str(c).isdigit() else 'A股',
                        'price': '-', 'change_1d': None, 'change_5d': None,
                        'signal': '计算中', 'signal_color': 'gray',
                        'action': '计算中', 'action_color': 'gray',
                        'timing': '—', 'timing_color': 'gray',
                        'trend_filter': '—', 'trend_filter_color': 'gray',
                        'nine_turn': '—', 'high_low': '—',
                        'pending': True, 'error': None,
                    })
            all_fresh = bool(seeded) and all(
                (not _row_incomplete(s)) and _row_price_date_fresh(s, s.get("code") or "")
                for s in seeded
            )
            _CACHES[key] = {
                'data': {'success': True, 'computing': not all_fresh,
                         'updated_at': prev_ts, 'prev_updated_at': prev_ts,
                         'count': len(seeded), 'total': len(items),
                         'summary': {}, 'stocks': seeded,
                         'symbols': [{'code': c, 'name': n} for c, n in items]},
                'ts': time.time(), 'refreshing': not all_fresh,
            }
            def _run_bg2():
                if all_fresh:
                    return
                got = _BG_SEM.acquire(blocking=False)
                if not got:
                    # 冷启动时也设置冷却窗口；避免每次前端轮询都创建新线程抢同一把锁。
                    try:
                        ent = _CACHES.get(key)
                        if ent:
                            ent['refreshing'] = False
                            ent['retry_after'] = time.time() + 20
                            ent['refresh_deferred'] = True
                            if isinstance(ent.get('data'), dict):
                                ent['data']['computing'] = False
                                ent['data']['refresh_deferred'] = True
                                ent['data']['refresh_error'] = "后台计算资源繁忙，已保留现有行情，请 20 秒后重试"
                            ent['ts'] = time.time()
                    except Exception:
                        pass
                    return
                try:
                    ent = _CACHES.get(key)
                    if ent:
                        ent.pop('retry_after', None)
                        ent.pop('refresh_deferred', None)
                    _background_refresh(key, items, user_id, force,
                                       bust_analyst_target_cache=bust_analyst_target_cache)
                finally:
                    try:
                        _BG_SEM.release()
                    except Exception:
                        pass
            threading.Thread(target=_run_bg2, daemon=True, name="wl-refresh-cold").start()

    cache = _CACHES.get(key)
    if cache and cache['data'] is not None:
        return cache['data']
    return {'success': True, 'computing': True, 'updated_at': '',
            'count': 0, 'total': len(items), 'summary': {}, 'stocks': [],
            'symbols': [{'code': c, 'name': n} for c, n in items]}


if __name__ == "__main__":
    # CLI 直接同步计算（不走后台增量缓存，便于本地排障）
    data = _compute_watchlist(items=list(WATCHLIST_ADMIN_DEFAULT.items()), key=None)
    print(f"关注股票: {data['count']}只  更新时间: {data['updated_at']}")
    print(f"{'代码':8s} {'名称':12s} {'现价':>10s} {'5日%':>7s} {'信号':6s} {'九转':20s} {'高低':12s}")
    print("-" * 90)
    for s in data['stocks']:
        if s['error']:
            print(f"{s['code']:8s} {s['name']:12s} ERROR: {s['error']}")
        else:
            print(f"{s['code']:8s} {s['name']:12s} {s['price']:>10.2f} {s['change_5d']:>6.1f}% {s['signal']:6s} {s['nine_turn']:20s} {s['high_low']:12s}")


def _warm_default_watchlist():
    try:
        time.sleep(1.5)
        get_watchlist_status(user_id=None, force=True, is_admin=False)
    except Exception:
        pass


threading.Thread(target=_warm_default_watchlist, daemon=True, name="warm-watchlist").start()
