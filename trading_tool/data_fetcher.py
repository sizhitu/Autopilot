"""
真实数据源模块
=================================
支持：
  - 美股：Yahoo Finance v8 API（免费、无需API Key）
  - A股：东财前复权 → 腾讯前复权 → 新浪未复权+拆分修正（避免 ETF 拆分假涨跌）
  - 指数：Yahoo Finance（^GSPC=标普500, ^DJI=道琼斯, ^IXIC=纳斯达克）
         新浪（sh000001=上证指数, sz399001=深证成指, sz399006=创业板指）
"""

import requests
import json
import re
import time
import random
import os
import contextvars
from html.parser import HTMLParser
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import pandas as pd
import numpy as np


class _YahooConsentInputParser(HTMLParser):
    """Extract Yahoo consent form hidden fields without an extra dependency."""
    def __init__(self):
        super().__init__()
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "input":
            return
        values = dict(attrs)
        name = values.get("name")
        if name in ("csrfToken", "sessionId"):
            self.fields[name] = values.get("value", "")


# ================================================================
#  系统性限流防护（熔断）
#  Yahoo 一旦被限流（429），进入冷却期；冷却期内所有美股请求直接走
#  Nasdaq 兜底，避免逐个代码反复空等 429 把限流拖得更久。
#  这是“系统性”处理，不需要为每只股票单独写逻辑。
# ================================================================
_YAHOO_COOLDOWN_UNTIL = 0.0
_YAHOO_COOLDOWN_SEC = 900  # 认证失败/限流后冷却15分钟，避免逐标的重复撞接口
_NASDAQ_COOLDOWN_UNTIL = 0.0
_NASDAQ_COOLDOWN_SEC = 600  # Nasdaq 连续超时后冷却10分钟

# 分析师目标价缓存：symbol -> (unix_ts, mean_target|None)
_ANALYST_CACHE = {}
_ANALYST_CACHE_TTL = 6 * 3600  # 6 小时


def invalidate_analyst_target_cache(symbol: str) -> None:
    """清除单只股票的分析师目标价进程缓存，供连续手动刷新穿透 TTL。"""
    key = str(symbol or "").strip().upper()
    if key:
        _ANALYST_CACHE.pop(key, None)
_FUND_NAV_CACHE = {}
_FUND_NAV_CACHE_TTL = 2 * 3600  # 净值缓存 2 小时


def _log_data_stage(stage: str, started: float, outcome: str = "ok",
                    attempts: int = None, rows: int = None) -> None:
    """Opt-in upstream timing without ticker, URL, or response payload data."""
    if (os.getenv("API_PERF_LOGGING") or "").strip().lower() not in ("1", "true", "yes", "on"):
        return
    duration_ms = (time.perf_counter() - started) * 1000
    suffix = ""
    if attempts is not None:
        suffix += f" attempts={int(attempts)}"
    if rows is not None:
        suffix += f" rows={int(rows)}"
    trace_id = _PROFILE_TRACE_ID.get()
    if trace_id:
        suffix += f" trace_id={trace_id}"
    print(
        f"data_stage stage={stage} outcome={outcome} duration_ms={duration_ms:.2f}{suffix}",
        flush=True,
    )



def _timed_data_request(session, stage: str, *args, **kwargs):
    """Time one upstream request without logging its URL, parameters, or payload."""
    started = time.perf_counter()
    outcome = "error"
    try:
        response = session.get(*args, **kwargs)
        status = getattr(response, "status_code", None)
        outcome = "ok" if status == 200 else (f"http_{int(status)}" if status is not None else "ok")
        return response
    except Exception as exc:
        outcome = f"error_{type(exc).__name__}"
        raise
    finally:
        _log_data_stage(stage, started, outcome=outcome)

def _trimmed_mean(vals):
    """去掉一个最小值、一个最大值后再取平均；样本不足 3 个时退回普通均值。"""
    nums = []
    for v in vals or []:
        try:
            x = float(v)
            if x > 0 and x == x:  # 排除 NaN
                nums.append(x)
        except Exception:
            continue
    if not nums:
        return None
    if len(nums) < 3:
        return sum(nums) / len(nums)
    nums.sort()
    core = nums[1:-1]  # 去掉一个最小、一个最大
    return sum(core) / len(core) if core else None



def _yahoo_in_cooldown() -> bool:
    return time.time() < _YAHOO_COOLDOWN_UNTIL


def _trigger_yahoo_cooldown(seconds: int = _YAHOO_COOLDOWN_SEC) -> None:
    global _YAHOO_COOLDOWN_UNTIL
    _YAHOO_COOLDOWN_UNTIL = max(_YAHOO_COOLDOWN_UNTIL, time.time() + seconds)


def _clear_yahoo_cooldown() -> None:
    global _YAHOO_COOLDOWN_UNTIL
    _YAHOO_COOLDOWN_UNTIL = 0.0



# ================================================================
#  自选股人工维护元数据（行业分类 + 简短主营业务）
#  作用：美股/ETF/指数在沙箱环境常被 Yahoo 限流、且免费接口
#        普遍拿不到行业与简介，故对自选持仓做人工维护，保证
#        详情页与看板无论沙箱还是本机都能稳定展示。
#        不在本表中的代码（临时搜索）仍走动态数据源兜底。
# ================================================================
STOCK_META = {
    # 美股
    'OUST': {'industry': '激光雷达', 'desc': '研发制造高分辨率数字激光雷达，用于自动驾驶、工业与机器人感知。'},
    'FLY':  {'industry': '商业航天', 'desc': '商业航天公司，研制 Alpha 火箭与蓝幽灵月球着陆器，提供发射与太空运输服务。'},
    'SPCX': {'industry': '商业航天', 'desc': '私营航天与卫星互联网公司，运营猎鹰火箭与星链(Starlink)星座。'},
    'FIGR': {'industry': '金融科技', 'desc': '区块链金融科技公司，聚焦房屋净值贷款与数字资产借贷(Figure Markets)。'},
    'MU':   {'industry': '半导体·存储', 'desc': '全球领先 DRAM 与 NAND 闪存制造商，主营存储芯片。'},
    'VCX':  {'industry': '私募创投', 'desc': 'Fundrise 旗下创投基金，投资房地产科技与初创企业（注：本基金为非上市私募，行情取自对应代码）。'},
    'ETN':  {'industry': '电气设备', 'desc': '全球电力管理与流体动力设备供应商，服务数据中心、电网与工业。'},
    'GEV':  {'industry': '电力设备', 'desc': '通用电气分拆的能源业务，主营发电设备、风电与电网技术。'},
    'HIMS': {'industry': '数字医疗', 'desc': '远程医疗与直接面向消费者的健康品牌，主营处方药与保健订阅。'},
    'APP':  {'industry': '移动广告', 'desc': '移动广告变现与营销平台，AXON AI 引擎驱动广告投放。'},
    'ICE':  {'industry': '交易所', 'desc': '运营纽交所(NYSE)及多家清算所，主营交易所与数据服务。'},
    'SMH':  {'industry': '半导体ETF', 'desc': '跟踪 ICE 半导体指数，集中持有全球半导体龙头（设计/设备/制造）。'},
    'VGT':  {'industry': '信息技术ETF', 'desc': '跟踪 MSCI 美国可投资市场信息技术指数，覆盖软硬件与互联网。'},
    'JEPI': {'industry': '高股息策略ETF', 'desc': '通过期权叠加策略获取标普500成分股股息与收益。'},
    'GOOG': {'industry': '互联网·广告', 'desc': '谷歌母公司，主营搜索广告、YouTube、云与安卓生态。'},
    'LITE': {'industry': '光通信', 'desc': '光学元件与激光器供应商，服务光通信与工业市场。'},
    'ASTS': {'industry': '卫星通信', 'desc': '构建天基蜂窝宽带网络，直连普通手机的低轨卫星星座。'},
    'FCX':  {'industry': '有色金属·矿业', 'desc': '全球最大上市铜矿商之一，主营铜、金、钼开采。'},
    'ASM':  {'industry': '半导体设备', 'desc': '半导体沉积设备供应商，服务晶圆制造前端工艺。'},
    'EUV':  {'industry': '半导体设备', 'desc': '极紫外(EUV)光刻相关半导体设备标的。'},
    'WTI':  {'industry': '大宗商品·原油', 'desc': '跟踪美国 WTI 原油价格的商品标的（期货/ETF）。'},
    'AVGO': {'industry': '半导体·软件', 'desc': '通信与 AI 定制芯片(ASIC)及基础设施软件(VMware)供应商。'},
    'NVDA': {'industry': '半导体·AI芯片', 'desc': 'GPU 与加速计算龙头，主营数据中心 AI 芯片、游戏显卡与网络。'},
    'TSLA': {'industry': '新能源车·自动驾驶', 'desc': '电动汽车与储能、机器人业务，主营整车销售与 FSD 软件。'},
    '159501': {'industry': '纳指ETF', 'desc': '嘉实跟踪纳斯达克100，配置美股科技龙头的 QDII-ETF。'},
    'INTC': {'industry': '半导体·CPU', 'desc': '全球主要 CPU 与晶圆代工供应商，覆盖 PC、数据中心与代工。'},
    'AAPL': {'industry': '消费电子·软件', 'desc': '苹果公司，主营 iPhone、Mac、服务与可穿戴设备。'},
    'MSFT': {'industry': '软件·云计算', 'desc': '微软，主营 Windows、Office、Azure 云与企业软件。'},
    'AMZN': {'industry': '电商·云计算', 'desc': '亚马逊，主营电商、AWS 云服务与数字媒体。'},
    'META': {'industry': '社交媒体·广告', 'desc': 'Meta（脸书），主营社交网络广告、短视频与 VR/元宇宙。'},
    'GOOGL': {'industry': '互联网·广告', 'desc': '谷歌母公司 A 类股，主营搜索广告、YouTube、云与安卓。'},
    'AMD': {'industry': '半导体·CPU/GPU', 'desc': '超威半导体，主营 PC/服务器 CPU 与数据中心 GPU。'},
    'PLTR': {'industry': '软件·大数据', 'desc': 'Palantir，主营政府与企业大数据分析与 AI 平台。'},
    'NFLX': {'industry': '流媒体', 'desc': '奈飞，全球流媒体订阅与内容制作平台。'},
    'BABA': {'industry': '电商·云计算', 'desc': '阿里巴巴，主营中国电商、云与数字支付。'},
    'PDD': {'industry': '电商', 'desc': '拼多多母公司，主营中国与跨境电商平台。'},
    'JD': {'industry': '电商·物流', 'desc': '京东，主营自营电商与物流履约。'},
    'CRM': {'industry': '软件·SaaS', 'desc': 'Salesforce，企业级 CRM 与云应用平台。'},
    'ORCL': {'industry': '软件·数据库', 'desc': '甲骨文，主营数据库、云基础设施与企业软件。'},
    'QCOM': {'industry': '半导体·通信', 'desc': '高通，主营手机与物联网通信芯片与授权。'},
    'TXN': {'industry': '半导体·模拟', 'desc': '德州仪器，主营模拟与嵌入式处理芯片。'},
    'ASML': {'industry': '半导体设备', 'desc': '阿斯麦，极紫外(EUV)光刻机龙头设备商。'},
    'TSM': {'industry': '半导体·代工', 'desc': '台积电，全球领先晶圆代工企业。'},
    'BRK.B': {'industry': '多元金融', 'desc': '伯克希尔·哈撒韦 B 类股，多元控股与保险投资。'},
    'JPM': {'industry': '银行', 'desc': '摩根大通，全球系统重要性银行与投行。'},
    'V': {'industry': '支付', 'desc': 'Visa，全球电子支付与清算网络。'},
    'MA': {'industry': '支付', 'desc': '万事达，全球电子支付与清算网络。'},
    'XOM': {'industry': '石油天然气', 'desc': '埃克森美孚，上下游一体化油气公司。'},
    'CVX': {'industry': '石油天然气', 'desc': '雪佛龙，上下游一体化油气公司。'},
    'COIN': {'industry': '加密货币交易', 'desc': 'Coinbase，美国主流加密货币交易与托管平台。'},
    'SQ': {'industry': '金融科技', 'desc': 'Block（原 Square），移动支付与 Cash App 等金融服务。'},
    'SHOP': {'industry': '电商软件', 'desc': 'Shopify，面向商家的电商建站与支付 SaaS。'},
    'UBER': {'industry': '出行·本地生活', 'desc': '优步，网约车、外卖配送与货运平台。'},
    'ABNB': {'industry': '在线旅游', 'desc': '爱彼迎，全球短租与住宿预订平台。'},
    'SNOW': {'industry': '软件·数据云', 'desc': 'Snowflake，云数据仓库与数据云平台。'},
    'NET': {'industry': '网络安全·CDN', 'desc': 'Cloudflare，CDN、安全与边缘计算服务。'},
    'PANW': {'industry': '网络安全', 'desc': 'Palo Alto Networks，企业网络安全与云安全。'},
    'CRWD': {'industry': '网络安全', 'desc': 'CrowdStrike，终端与云安全、威胁检测。'},
    'MSTR': {'industry': '软件·比特币持仓', 'desc': 'MicroStrategy，企业分析软件并大规模持有比特币。'},
    'IWM': {'industry': '指数ETF', 'desc': '跟踪罗素 2000 小盘股指数的 ETF。'},
    'QQQ': {'industry': '纳指ETF', 'desc': '跟踪纳斯达克 100 的 ETF。'},
    'SPY': {'industry': '宽基ETF', 'desc': '跟踪标普 500 的 ETF。'},
    'GLD': {'industry': '黄金ETF', 'desc': '跟踪黄金现货价格的 ETF。'},
    'SLV': {'industry': '白银ETF', 'desc': '跟踪白银现货价格的 ETF。'},
    'USO': {'industry': '原油ETF', 'desc': '跟踪 WTI 原油相关期货的 ETF。'},
    'XLE': {'industry': '能源ETF', 'desc': '跟踪能源板块的行业 ETF。'},
    'XLF': {'industry': '金融ETF', 'desc': '跟踪金融板块的行业 ETF。'},
    'XLK': {'industry': '科技ETF', 'desc': '跟踪科技板块的行业 ETF。'},
    'CF': {'industry': '化肥·农化', 'desc': 'CF Industries，北美氮肥龙头，主营氨、尿素等氮肥生产与销售。'},
    'CEG': {'industry': '电力·清洁能源', 'desc': 'Constellation Energy，美国最大核电运营商之一，提供清洁电力与能源服务。'},
    'CBT': {'industry': '特种化学品', 'desc': 'Cabot Corporation，主营炭黑、气相二氧化硅等特种化学品与高性能材料。'},
    'B': {'industry': '黄金·矿业', 'desc': 'Barrick Mining（巴里克），全球主要金矿与铜矿生产商之一。'},
    # A股 ETF（基金，东财 F10 无 ORG_PROFILE，故人工维护兜底）
    '159880': {'industry': '有色金属ETF', 'desc': '跟踪有色金属指数的场内基金，覆盖铜、铝、黄金等工业金属与贵金属。'},
    '518850': {'industry': '黄金ETF', 'desc': '跟踪国内黄金现货价格，配置黄金资产的场内交易型基金。'},
    '560710': {'industry': '船舶ETF', 'desc': '跟踪船舶制造产业指数，覆盖造船、海工与航运装备产业链。'},
    '159985': {'industry': '农产品ETF', 'desc': '跟踪大商所豆粕期货价格指数，挂钩农产品粕类商品的基金。'},
    '516150': {'industry': '纳指ETF', 'desc': '跟踪美国纳斯达克100指数，配置美股科技龙头的 QDII-ETF。'},
    '562500': {'industry': '机器人ETF', 'desc': '跟踪机器人产业指数，覆盖工业机器人、服务机器人及核心零部件。'},
    '513310': {'industry': '半导体ETF', 'desc': '跟踪中韩半导体指数，配置中韩两国半导体龙头公司。'},
    # 指数
    '000001': {'industry': '宽基指数', 'desc': '上交所编制的 A 股大盘基准指数，反映沪市整体表现。'},
    '399300': {'industry': '宽基指数', 'desc': '沪深两市市值与流动性居前的 300 只股票，A 股核心宽基指数。'},
}


# ================================================================
#  抗限流工具：多 UA 轮换 + K 线短时效缓存
# ================================================================
# 多 User-Agent 轮换，降低单一 UA 指纹被限流的概率
_USER_AGENTS = [
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15',
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36',
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0',
]
def _rotate_ua() -> str:
    return random.choice(_USER_AGENTS)


# Stooq 指数代码映射（美股个股用 <代码>.us，指数单独映射）
_STOOQ_INDEX = {'^GSPC': '.inx', '^IXIC': '.ixic', '^DJI': '.dji', '^VIX': '^vix'}


# K线缓存：同一标的短时间内（看板刷新 + 详情页）只真实抓取一次，显著降低限流命中率
_KLINE_CACHE = {}
_KLINE_CACHE_TS = {}
_KLINE_TTL = 120  # 秒
_KLINE_CACHE_MAX = 32  # 最多缓存多少份 DataFrame，防止 OOM

# 行业/简介短缓存（减少重复外呼，不进 quote 热路径阻塞）
_PROFILE_META_CACHE = {}
_PROFILE_META_CACHE_TS = {}
_PROFILE_META_TTL = 6 * 3600

# Request-scoped opaque correlation ID; asyncio.to_thread propagates ContextVars.
_PROFILE_TRACE_ID = contextvars.ContextVar("profile_trace_id", default=None)


def set_profile_trace_id(trace_id: str):
    return _PROFILE_TRACE_ID.set(trace_id)


def reset_profile_trace_id(token) -> None:
    _PROFILE_TRACE_ID.reset(token)

# A股上市日期独立缓存：成功结果24小时，失败结果1小时，避免分析页反复请求F10。
_LISTING_DATE_CACHE = {}
_LISTING_DATE_CACHE_TTL = 24 * 3600
_LISTING_DATE_NEGATIVE_TTL = 3600

# A股公司行为缓存：公司送股/转增按代码缓存；基金份额拆分按年份缓存。
_CN_SHARE_ACTION_CACHE = {}
_CN_FUND_SPLIT_CACHE = {}
_CN_SHARE_ACTION_CACHE_TTL = 24 * 3600
_CN_SHARE_ACTION_NEGATIVE_TTL = 15 * 60
_CN_FUND_SPLIT_CACHE_TTL = 24 * 3600


def _safe_action_number(value):
    try:
        if value is None or value == "":
            return None
        number = float(value)
        return number if np.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_cn_share_action_events(rows):
    """Parse implemented A-share bonus/transfer events; ratios are per 10 old shares."""
    selected = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        raw_date = row.get("EX_DIVIDEND_DATE")
        event_date = pd.to_datetime(raw_date, errors="coerce")
        if pd.isna(event_date):
            continue
        status = str(row.get("ASSIGN_PROGRESS") or "").strip()
        if any(token in status for token in ("未实施", "不实施", "停止实施", "终止", "取消")):
            continue
        if status and "实施" not in status:
            continue

        bonus = _safe_action_number(row.get("BONUS_RATIO"))
        transfer = _safe_action_number(row.get("IT_RATIO"))
        combined_ratio = _safe_action_number(row.get("BONUS_IT_RATIO"))
        separate_ratio = (bonus or 0.0) + (transfer or 0.0)
        if bonus is not None and transfer is not None and separate_ratio > 0:
            total_ratio = separate_ratio
        elif combined_ratio is not None:
            total_ratio = combined_ratio
        else:
            total_ratio = separate_ratio
        if total_ratio is None or total_ratio <= 0:
            continue
        factor = 1.0 + total_ratio / 10.0
        if not np.isfinite(factor) or factor <= 0 or factor > 20:
            continue

        date_key = event_date.strftime("%Y-%m-%d")
        notice = str(row.get("NOTICE_DATE") or row.get("PLAN_NOTICE_DATE") or "")
        candidate = {
            "ex_date": date_key,
            "share_factor": float(factor),
            "source": "eastmoney_sharebonus",
            "notice_date": notice,
        }
        previous = selected.get(date_key)
        if previous is None or notice >= previous.get("notice_date", ""):
            selected[date_key] = candidate

    return [
        {key: value for key, value in event.items() if key != "notice_date"}
        for _, event in sorted(selected.items())
    ]


def _parse_cn_fund_split_events(response_text, fund_code):
    """Parse Eastmoney fund split rows; split ratio is the new/old unit multiplier."""
    text = str(response_text or "")
    start = text.find("[[")
    if start < 0:
        if "var jjcf" in text and "[]" in text:
            return []
        raise ValueError("基金拆分接口未返回可识别的数据")
    end = text.find(";var jjcf_jjgs", start)
    if end < 0:
        end = text.find(";", start)
    if end < 0:
        end = len(text)
    rows = json.loads(text[start:end].strip())
    code = str(fund_code).strip().zfill(6)
    selected = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        if str(row[0]).strip().zfill(6) != code:
            continue
        event_date = pd.to_datetime(row[2], errors="coerce")
        factor = _safe_action_number(row[4])
        split_type = str(row[3] or "").strip()
        if pd.isna(event_date) or factor is None or factor <= 0:
            continue
        if split_type and not any(token in split_type for token in ("分拆", "折算")):
            continue
        date_key = event_date.strftime("%Y-%m-%d")
        selected[date_key] = {
            "ex_date": date_key,
            "share_factor": float(factor),
            "source": "eastmoney_fund_split",
        }
    return [selected[key] for key in sorted(selected)]


def _apply_cn_share_action_adjustments(frame, events, adjust_prices=False):
    """Normalize pre-event volume into post-event share units without changing strategy volume."""
    if frame is None or not isinstance(frame, pd.DataFrame) or frame.empty:
        return frame
    if "date" not in frame.columns or "volume" not in frame.columns:
        return frame
    out = frame.copy()
    dates = pd.to_datetime(out["date"], errors="coerce")
    volume_column = "profile_volume" if "profile_volume" in out.columns else "volume"
    profile_volume = pd.to_numeric(out[volume_column], errors="coerce").fillna(0.0).astype(float).copy()
    applied = 0
    for event in events or []:
        event_date = pd.to_datetime(event.get("ex_date"), errors="coerce")
        factor = _safe_action_number(event.get("share_factor"))
        if pd.isna(event_date) or factor is None or factor <= 0 or np.isclose(factor, 1.0):
            continue
        before_event = dates < event_date
        if not bool(before_event.any()):
            continue
        profile_volume.loc[before_event] *= factor
        if adjust_prices:
            for column in ("open", "high", "low", "close"):
                if column in out.columns:
                    out.loc[before_event, column] = (
                        pd.to_numeric(out.loc[before_event, column], errors="coerce") / factor
                    )
        applied += 1

    out["profile_volume"] = profile_volume
    attrs = dict(getattr(frame, "attrs", {}) or {})
    attrs["volume_basis"] = (
        "corporate_action_adjusted_to_current_share_units"
        if applied else "provider_volume_no_share_action_in_window"
    )
    attrs["share_action_source"] = (
        ",".join(sorted({str(e.get("source") or "unknown") for e in (events or [])}))
        if applied else "eastmoney_no_applicable_share_actions"
    )
    attrs["share_action_count"] = int(applied)
    if adjust_prices:
        attrs["price_basis"] = (
            "corporate_action_adjusted_share_units"
            if applied else "raw_no_share_action_in_window"
        )
        attrs["data_source"] = attrs.get("data_source") or (
            "sina_corporate_action_adjusted" if applied else "sina_raw_no_action_in_window"
        )
    out.attrs.update(attrs)
    return out


def _kline_cache_prune(now=None):
    now = now if now is not None else time.time()
    dead = [k for k, ts in list(_KLINE_CACHE_TS.items()) if (now - ts) >= _KLINE_TTL]
    for k in dead:
        _KLINE_CACHE.pop(k, None)
        _KLINE_CACHE_TS.pop(k, None)
    if len(_KLINE_CACHE) <= _KLINE_CACHE_MAX:
        return
    ordered = sorted(_KLINE_CACHE_TS.items(), key=lambda x: x[1])
    for k, _ in ordered[: max(0, len(_KLINE_CACHE) - _KLINE_CACHE_MAX)]:
        _KLINE_CACHE.pop(k, None)
        _KLINE_CACHE_TS.pop(k, None)


def _kline_cache_get(key):
    _kline_cache_prune()
    ts = _KLINE_CACHE_TS.get(key)
    if ts and (time.time() - ts) < _KLINE_TTL:
        return _KLINE_CACHE.get(key)
    return None


def _kline_cache_set(key, frame):
    _KLINE_CACHE[key] = frame
    _KLINE_CACHE_TS[key] = time.time()
    _kline_cache_prune()


def invalidate_kline_cache(symbol=None) -> None:
    """强制刷新时清掉内存 K 线缓存。symbol 为 None 时清空全部。"""
    if symbol is None:
        _KLINE_CACHE.clear()
        _KLINE_CACHE_TS.clear()
        return
    su = str(symbol).strip().upper()
    for k in list(_KLINE_CACHE.keys()):
        try:
            k0 = k[0] if isinstance(k, tuple) else k
        except Exception:
            k0 = k
        if str(k0).strip().upper() == su:
            _KLINE_CACHE.pop(k, None)
            _KLINE_CACHE_TS.pop(k, None)



def _is_missing_num(x) -> bool:
    if x is None:
        return True
    try:
        if isinstance(x, (float, int, np.floating, np.integer)):
            return bool(np.isnan(x))
    except Exception:
        pass
    try:
        return bool(pd.isna(x))
    except Exception:
        return False


def _df_last_date(df):
    """返回 DataFrame 最后一根 K 的 date（datetime.date）或 None。"""
    try:
        if df is None or len(df) == 0 or "date" not in getattr(df, "columns", []):
            return None
        import pandas as pd
        ts = pd.to_datetime(df["date"].iloc[-1])
        return ts.date()
    except Exception:
        return None


def _yahoo_exchange_date(timestamp, exchange_timezone="America/New_York"):
    """将 Yahoo epoch 转为交易所本地自然日；美股缺少时区元数据时按纽约时间处理。"""
    try:
        tz = ZoneInfo(str(exchange_timezone or "America/New_York"))
    except Exception:
        tz = ZoneInfo("America/New_York")
    return datetime.fromtimestamp(int(timestamp), tz=tz).date().isoformat()


def _parse_yahoo_chart_frame(data):
    """解析 Yahoo 日线；不将扩展时段报价或未复权报价混入复权日线。"""
    import pandas as pd

    meta = data.get("meta") or {}
    exchange_tz = meta.get("exchangeTimezoneName") or "America/New_York"
    timestamps = data.get("timestamp") or []
    quote = (data.get("indicators", {}).get("quote") or [{}])[0] or {}
    adj_indicator = (data.get("indicators", {}).get("adjclose") or [])
    has_adjusted_close = bool(adj_indicator)
    adj_values = (adj_indicator[0] or {}).get("adjclose") if has_adjusted_close else None

    def aligned(values):
        values = values or []
        return list(values[:len(timestamps)]) + [None] * max(0, len(timestamps) - len(values))

    raw_open = aligned(quote.get("open"))
    raw_high = aligned(quote.get("high"))
    raw_low = aligned(quote.get("low"))
    raw_close = aligned(quote.get("close"))
    close_values = aligned(adj_values) if has_adjusted_close else raw_close
    dates = [_yahoo_exchange_date(ts, exchange_tz) for ts in timestamps]
    # Yahoo chart OHLC and volume are already retroactively split-adjusted.
    # Do not apply split-event factors again: that would double-adjust both sides.
    # adjclose differs by the cash-dividend component, so profile prices use quote OHLC.
    volume_values = aligned(quote.get("volume"))
    split_events = (data.get("events") or {}).get("splits") or {}
    split_events_observed = len(split_events)
    profile_open = raw_open
    profile_high = raw_high
    profile_low = raw_low
    profile_close = raw_close
    # Downstream quote serialization and strategy code expect pandas timestamps,
    # not ISO strings. Keep the exchange-local calendar date while restoring the
    # established datetime64[ns] DataFrame contract.
    date_values = pd.to_datetime(dates, errors="coerce")
    df = pd.DataFrame({
        "date": date_values,
        "open": aligned(quote.get("open")),
        "high": aligned(quote.get("high")),
        "low": aligned(quote.get("low")),
        "close": close_values,
        "volume": volume_values,
        "profile_open": profile_open,
        "profile_high": profile_high,
        "profile_low": profile_low,
        "profile_close": profile_close,
    })

    # 仅在原始（未复权）日线中，且 regularMarketTime 与最后一根日线属于
    # 同一交易所自然日时，才允许用 regularMarketPrice 补齐缺失 close。
    # 有 adjclose 序列时不能用未复权 RMP 填洞，否则会破坏整个复权序列。
    if len(df) and not has_adjusted_close:
        try:
            rmp = meta.get("regularMarketPrice")
            rmt = meta.get("regularMarketTime")
            last_bar_day = dates[-1] if dates else None
            rmt_day = _yahoo_exchange_date(rmt, exchange_tz) if rmt else None
            if rmp is not None and rmt_day == last_bar_day:
                last_i = df.index[-1]
                if _is_missing_num(df.loc[last_i, "close"]) or df.loc[last_i, "close"] == 0:
                    df.loc[last_i, "close"] = float(rmp)
                    for col in ("open", "high", "low"):
                        if _is_missing_num(df.loc[last_i, col]) or df.loc[last_i, col] == 0:
                            df.loc[last_i, col] = float(rmp)
        except (TypeError, ValueError, OverflowError):
            pass

    # OHLC 与 adjclose 使用同一复权因子；缺失值不推断因子。
    if has_adjusted_close and len(raw_close) == len(close_values):
        for i, (raw, adjusted) in enumerate(zip(raw_close, close_values)):
            if (not _is_missing_num(raw) and not _is_missing_num(adjusted)
                    and float(raw) > 0 and float(adjusted) > 0):
                ratio = float(adjusted) / float(raw)
                for col in ("open", "high", "low"):
                    value = df.loc[i, col]
                    if not _is_missing_num(value):
                        df.loc[i, col] = float(value) * ratio

    df = df.dropna(subset=["close"])
    df = df[df["close"] > 0].reset_index(drop=True)
    if len(df):
        df["open"] = df["open"].fillna(df["close"])
        df["high"] = df["high"].fillna(df["close"])
        df["low"] = df["low"].fillna(df["close"])
    df["volume"] = df["volume"].fillna(0).astype(float)
    first_trade_ts = meta.get("firstTradeDate")
    if first_trade_ts:
        try:
            df.attrs["listing_date"] = datetime.fromtimestamp(int(first_trade_ts), tz=timezone.utc).date().isoformat()
        except (TypeError, ValueError, OverflowError):
            pass
    df.attrs["price_basis"] = "adjusted" if has_adjusted_close else "raw"
    df.attrs["profile_price_basis"] = "yahoo_split_adjusted_ohlc"
    df.attrs["volume_basis"] = "yahoo_split_adjusted_shares"
    df.attrs["split_events_observed"] = split_events_observed
    df.attrs["data_source"] = "yahoo_chart"
    return df


def is_complete_ipo_history(frame, market: str = "us", min_bars: int = 20) -> bool:
    """仅在行情源明确提供上市日、且K线覆盖上市首日至最新交易日时接受短历史。"""
    try:
        if frame is None or len(frame) < max(10, int(min_bars)) or "date" not in frame.columns:
            return False
        raw = (getattr(frame, "attrs", {}) or {}).get("listing_date")
        if not raw:
            return False
        listing_day = pd.to_datetime(raw, errors="coerce")
        first_day = pd.to_datetime(frame["date"].iloc[0], errors="coerce")
        if pd.isna(listing_day) or pd.isna(first_day):
            return False
        # 不允许用“返回数据的第一根K线”反推上市日；必须由行情源提供上市元数据。
        if first_day.date() > listing_day.date():
            return False
        return not _bar_is_stale(_df_last_date(frame), market=market)
    except Exception:
        return False


# 休市日（仅非周末）。A股含国庆等长假；美股含主要休市。
# 2026 国庆：10-01 起休市，最近收盘为 09-30。
_CN_HOLIDAYS = {
    "2026-01-01", "2026-01-02",
    "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20", "2026-02-23",
    "2026-04-04", "2026-04-05", "2026-04-06",
    "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",
    "2026-06-19", "2026-06-20", "2026-06-21",
    "2026-09-25", "2026-09-26", "2026-09-27",
    "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04", "2026-10-05", "2026-10-06", "2026-10-07",
}
_US_HOLIDAYS = {
    "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
    "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
}


def _is_market_closed(d, market: str = "us") -> bool:
    if d is None:
        return True
    if d.weekday() >= 5:
        return True
    key = d.strftime("%Y-%m-%d")
    hol = _CN_HOLIDAYS if market == "cn" else _US_HOLIDAYS
    return key in hol


def _expected_session_date(market: str = "us", now=None):
    """最近应有收盘日；美股使用 IANA 时区自动处理夏令时。"""
    from datetime import datetime, timedelta, timezone, date
    try:
        if market == "cn":
            tz = timezone(timedelta(hours=8))
            current = now.astimezone(tz) if now is not None and now.tzinfo else (now.replace(tzinfo=tz) if now is not None else datetime.now(tz))
            d = current.date()
            if current.hour < 15:
                d -= timedelta(days=1)
        else:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo("America/New_York")
            current = now.astimezone(tz) if now is not None and now.tzinfo else (now.replace(tzinfo=tz) if now is not None else datetime.now(tz))
            d = current.date()
            if current.hour < 16:
                d -= timedelta(days=1)
        for _ in range(14):
            if not _is_market_closed(d, market):
                return d
            d -= timedelta(days=1)
        return d
    except Exception:
        d = date.today()
        while _is_market_closed(d, market):
            d -= timedelta(days=1)
        return d


def _bar_is_stale(last_date, market: str = "us", grace_days: int = 0) -> bool:
    """最后一根 K 是否落后于最近应有交易日；默认不容忍漏掉一个交易日。"""
    if last_date is None:
        return True
    try:
        exp = _expected_session_date(market)
        if last_date >= exp:
            return False
        delta = (exp - last_date).days
        return delta > max(0, int(grace_days or 0))
    except Exception:
        return True

def quote_cache_is_fresh(end_date, symbol: str) -> bool:
    """判断分析缓存最后一根日线是否达到该市场最近应有的正式收盘日。"""
    try:
        parsed = pd.to_datetime(str(end_date or "").strip()[:10], errors="coerce")
        if pd.isna(parsed):
            return False
        raw = str(symbol or "").strip().lower()
        cn_indices = {
            "000001", "000300", "399300", "399001", "399006", "399005",
            "sh000001", "sh000300", "sz399300", "sz399001", "sz399006", "sz399005",
        }
        suffix = raw[2:] if raw.startswith(("sh", "sz", "bj")) else raw
        is_cn_stock = (
            (raw.startswith(("sh", "sz", "bj")) and raw not in cn_indices)
            or (suffix.isdigit() and len(suffix) == 6 and suffix not in cn_indices)
        )
        market = "cn" if is_cn_stock else "us"
        return not _bar_is_stale(parsed.date(), market=market)
    except Exception:
        return False


def _pick_freshest(frames):
    """日期优先，但禁止用 <90 根的新片段替换已有长序列。"""
    best = None
    best_d = None
    for df in frames:
        if df is None or len(df) == 0:
            continue
        d = _df_last_date(df)
        if d is None:
            continue
        if best is None:
            best, best_d = df, d
            continue
        long_best = len(best) >= 90
        long_df = len(df) >= 90
        if long_best and not long_df:
            continue
        if long_df and not long_best:
            best, best_d = df, d
            continue
        if d > best_d or (d == best_d and len(df) > len(best)):
            best, best_d = df, d
    return best


def _merge_ohlc_frames(frames):
    """多源按日期合并：保留更长历史，同一天用较新源覆盖。避免 Nasdaq 15 根盖掉 Yahoo 300 根。"""
    import pandas as pd
    parts = []
    for df in frames:
        if df is None or len(df) == 0 or "date" not in getattr(df, "columns", []):
            continue
        parts.append(df[["date", "open", "high", "low", "close", "volume"]].copy())
    if not parts:
        return None
    out = pd.concat(parts, ignore_index=True)
    out["date"] = pd.to_datetime(out["date"])
    out = out.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
    # 合并行情时保留可信的 Yahoo 上市日期元数据；冲突或缺失时不猜测。
    listing_dates = {
        str((getattr(frame, "attrs", {}) or {}).get("listing_date"))
        for frame in frames
        if frame is not None and (getattr(frame, "attrs", {}) or {}).get("listing_date")
    }
    if len(listing_dates) == 1:
        out.attrs["listing_date"] = next(iter(listing_dates))
    return out



def _load_stored_daily_frame(symbol: str):
    try:
        import cache as _cache
        rows = _cache.get_daily_cache(symbol)
        if not rows:
            rows = _cache.get_daily_cache(str(symbol).upper())
        if not rows:
            return None
        import pandas as pd
        recs = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            ds = r.get("date") or r.get("d")
            cl = r.get("close") or r.get("c")
            if ds is None or cl is None:
                continue
            recs.append({
                "date": pd.to_datetime(ds),
                "open": float(r.get("open") if r.get("open") is not None else cl),
                "high": float(r.get("high") if r.get("high") is not None else cl),
                "low": float(r.get("low") if r.get("low") is not None else cl),
                "close": float(cl),
                "volume": float(r.get("volume") or r.get("v") or 0),
            })
        if not recs:
            return None
        return pd.DataFrame(recs).sort_values("date").drop_duplicates("date").reset_index(drop=True)
    except Exception:
        return None

class DataFetcher:
    """统一数据获取接口"""

    # 美股常见代码映射
    US_STOCKS = {
        'AAPL': '苹果', 'MSFT': '微软', 'GOOGL': '谷歌', 'GOOG': '谷歌C', 'AMZN': '亚马逊',
        'NVDA': '英伟达', 'META': 'Meta', 'TSLA': '特斯拉', 'BRK-B': '伯克希尔',
        'JPM': '摩根大通', 'V': 'Visa', 'WMT': '沃尔玛', 'MA': '万事达',
        'JNJ': '强生', 'PG': '宝洁', 'UNH': '联合健康', 'HD': '家得宝',
        'DIS': '迪士尼', 'BABA': '阿里巴巴', 'NKE': '耐克', 'KO': '可口可乐',
        'PEP': '百事可乐', 'PFE': '辉瑞', 'MRK': '默克', 'ABBV': '艾伯维',
        'CVX': '雪佛龙', 'XOM': '埃克森美孚', 'BA': '波音', 'INTC': '英特尔',
        'CF': 'CF工业', 'CEG': '星座能源', 'CBT': '卡博特', 'B': '巴里克黄金',
        'CSCO': '思科', 'ORCL': '甲骨文', 'ADBE': 'Adobe', 'NFLX': '奈飞',
        'PYPL': 'PayPal', 'CRM': 'Salesforce', 'AMD': 'AMD', 'AVGO': '博通',
        'COST': '好市多', 'TMO': '赛默飞', 'ABT': '雅培', 'MCD': '麦当劳',
        'SBUX': '星巴克', 'GS': '高盛', 'MS': '摩根士丹利', 'BAC': '美国银行',
        'WFC': '富国银行', 'C': '花旗', 'GE': '通用电气', 'F': '福特',
        'GM': '通用汽车', 'IBM': 'IBM', 'QCOM': '高通', 'TXN': '德州仪器',
        'SHOP': 'Shopify', 'SQ': 'Block', 'ROKU': 'Roku', 'ZM': 'Zoom',
        'PLTR': 'Palantir', 'COIN': 'Coinbase', 'UBER': '优步', 'LYFT': 'Lyft',
        'ABNB': '爱彼迎', 'SNAP': 'Snap', 'PINS': 'Pinterest', 'SPOT': 'Spotify',
        'T': 'AT&T', 'VZ': 'Verizon', 'TMUS': 'T-Mobile', 'DISH': 'Dish',
        'X': '美国钢铁', 'NUE': '纽柯钢铁', 'CAT': '卡特彼勒', 'DE': '迪尔',
        'DUK': '杜克能源', 'SO': '南方电力', 'NEE': 'NextEra能源',
        'BIDU': '百度', 'JD': '京东', 'PDD': '拼多多', 'BILI': '哔哩哔哩',
        'NTES': '网易', 'TME': '腾讯音乐', 'WB': '微博', 'IQ': '爱奇艺',
        'NIO': '蔚来', 'XPEV': '小鹏', 'LI': '理想', 'BYDDY': '比亚迪ADR',
        'TCEHY': '腾讯ADR', 'BABA': '阿里巴巴', 'TCBJY': '工商银行ADR',
        # --- 用户关注 ---
        'OUST': 'Ouster', 'FLY': 'Firefly Aerospace', 'SPCX': 'SpaceX',
        'FIGR': 'Figure Technology', 'MU': '美光科技', 'VCX': 'Fundrise Innovation Fund',
        'ETN': '伊顿', 'GEV': 'GE Vernova', 'HIMS': 'Hims & Hers', 'APP': 'AppLovin',
        # --- 新增关注 ---
        'ICE': '洲际交易所', 'SMH': '半导体指数ETF', 'VGT': '领航信息技术',
        'JEPI': '摩根JEPi', 'GOOG': '谷歌C', 'LITE': 'Lumentum',
        'ASTS': 'AST SpaceMobile', 'FCX': 'Freeport-McMoRan', 'ASM': 'ASM International',
        'EUV': 'EUV', 'WTI': '原油WTI',
    }

    # A股常见代码映射（注：000001 作为上证指数在 CN_INDICES / 指数代码表中处理，不在此作个股）
    CN_STOCKS = {
        '600519': '贵州茅台', '000858': '五粮液',
        '601318': '中国平安', '600036': '招商银行', '000651': '格力电器',
        '601166': '兴业银行', '600276': '恒瑞医药', '000333': '美的集团',
        '600030': '中信证券', '601398': '工商银行', '600000': '浦发银行',
        '002594': '比亚迪', '300750': '宁德时代', '600887': '伊利股份',
        '601012': '隆基绿能', '002475': '立讯精密', '600031': '三一重工',
        # --- 用户关注 ---
        '600111': '北方稀土', '601899': '紫金矿业',
        # ETF
        '159880': '有色ETF鹏华', '518850': '黄金ETF华夏',
        '560710': '船舶ETF富国', '159985': '豆粕ETF',
        '516150': '纳指ETF嘉实', '562500': '机器人ETF华夏', '513310': '中韩半导体ETF华泰柏瑞',
    }

    # 指数代码
    US_INDICES = {'^GSPC': '标普500', '^DJI': '道琼斯', '^IXIC': '纳斯达克', '^VIX': '波动率指数'}
    CN_INDICES = {'sh000001': '上证指数', 'sz399001': '深证成指', 'sz399006': '创业板指', 'sz399300': '沪深300'}

    # A股指数数字代码 → 新浪代码（用户输入 000001 / 399300 等时正确路由到指数而非个股）
    CN_INDEX_CODES = {
        '000001': 'sh000001',   # 上证指数
        '000300': 'sh000300',   # 沪深300（沪）
        '399300': 'sz399300',   # 沪深300（深）
        '399001': 'sz399001',   # 深证成指
        '399006': 'sz399006',   # 创业板指
        '399005': 'sz399005',   # 中小板指
    }

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                          '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'application/json, text/plain, */*',
            # Yahoo cookie 由 session 在运行时协商；不要硬编码静态 Cookie，
            # 否则会覆盖 requests.Session 的动态 cookie jar，导致 crumb 不匹配。
        })

    def _is_cn_stock(self, symbol: str) -> bool:
        """判断是否为A股代码"""
        s = symbol.strip().lower()
        # 纯数字 → A股
        if s.isdigit() and len(s) == 6:
            return True
        # 带前缀 sh/sz
        if s.startswith(('sh', 'sz', 'bj')):
            return True
        return False

    def _normalize_cn_symbol(self, symbol: str) -> str:
        """标准化A股代码为新浪格式，显式识别沪深北市场。"""
        s = symbol.strip().lower()
        if s in self.CN_INDEX_CODES:
            return self.CN_INDEX_CODES[s]
        # 已带市场前缀时保留，避免北交所代码被改写成深市。
        if len(s) == 8 and s[:2] in ("sh", "sz", "bj") and s[2:].isdigit():
            return s
        if s.isdigit() and len(s) == 6:
            if s.startswith(("4", "8", "92")):
                return f"bj{s}"
            if s.startswith(("60", "68", "11", "51", "50", "52", "56", "58")):
                return f"sh{s}"
            return f"sz{s}"
        return s

    def _is_us_index(self, symbol: str) -> bool:
        return symbol.strip().upper().startswith('^')

    def _is_cn_index(self, symbol: str) -> bool:
        """上证/沪深300 等宽基指数（无分析师目标价，也不应套用基金净值）。"""
        s = (symbol or "").strip().lower()
        if s in self.CN_INDEX_CODES or s in self.CN_INDICES:
            return True
        if s.startswith(("sh000", "sz399")):
            return True
        meta = STOCK_META.get((symbol or "").strip().upper()) or STOCK_META.get((symbol or "").strip()) or {}
        if "指数" in str(meta.get("industry") or "") and "ETF" not in str(meta.get("industry") or ""):
            return True
        return False

    def _is_index(self, symbol: str) -> bool:
        return self._is_us_index(symbol) or self._is_cn_index(symbol)

    def fetch_us_stock(self, symbol: str, days: int = 300) -> pd.DataFrame:
        """
        通过 Yahoo Finance v8 API 获取美股/指数数据

        Args:
            symbol: 股票代码（会自动标准化，如 BRK.B → BRK-B）
            days: 期望获取的交易日天数
        """
        # 标准化代码：Yahoo 用横线不用点号
        symbol = symbol.strip().upper().replace('.', '-')
        if symbol == "WTI":
            symbol = "CL=F"
        if symbol in ("VIX",):
            symbol = "^VIX"
        elif symbol in ("SPX", "GSPC"):
            symbol = "^GSPC"
        elif symbol == "DJI":
            symbol = "^DJI"
        elif symbol == "IXIC":
            symbol = "^IXIC"

        # 分析/看板需要长 K 线。Yahoo 冷却时仍保留长历史优先策略，短历史兜底放到 Stooq/Nasdaq。

        # days 是交易日，转换为日历天（交易日约占日历天的 5/7）
        # 额外多取 40 天日历时间，确保足够
        calendar_days = int(days * 7 / 5) + 40

        end_ts = int(time.time())
        start_ts = end_ts - calendar_days * 86400

        params = {
            'period1': start_ts,
            'period2': end_ts,
            'interval': '1d',
        }

        # 尝试多个域名；仅在两个域名都失败时触发全局冷却并降级，
        # 避免单域名“瞬时限流”即放弃（提升抗限流健壮性）。
        domains = ['query1.finance.yahoo.com', 'query2.finance.yahoo.com']
        last_error = None
        parsed = None
        yahoo_started = time.perf_counter()
        yahoo_attempts = 0
        ytimeout = 4 if _yahoo_in_cooldown() else 8
        for domain in domains:
            yahoo_attempts += 1
            url = f"https://{domain}/v8/finance/chart/{symbol}"
            try:
                r = self.session.get(url, params=params, timeout=ytimeout)
                if r.status_code == 429:
                    last_error = f"Yahoo({domain}) 429"
                    continue
                if r.status_code != 200:
                    last_error = f"Yahoo({domain}) {r.status_code}"
                    continue
                d = r.json()
                result = d.get('chart', {}).get('result')
                if not result:
                    last_error = f"Yahoo 错误: {d.get('chart', {}).get('error', {}).get('description', '未知')}"
                    continue

                # —— 解析（两域名共用）——
                data = result[0]
                df = _parse_yahoo_chart_frame(data)
                if len(df) > days:
                    df = df.tail(days).reset_index(drop=True)
                parsed = df
                break
            except Exception as e:
                last_error = str(e)
                continue

        _log_data_stage("us_yahoo", yahoo_started,
                        outcome="ok" if parsed is not None else "unavailable",
                        attempts=yahoo_attempts, rows=len(parsed) if parsed is not None else 0)

        # 分析页需要长历史。只要 Yahoo 已返回足够长的序列，就先保留它；
        # 是否落后一个交易日由行情新鲜度层单独标记，不应因此牺牲 300 根历史或阻塞页面。
        min_history = min(max(1, int(days)), max(180, int(max(1, days) * 0.85)))
        last_d = _df_last_date(parsed) if parsed is not None else None
        exp_d = _expected_session_date("us")
        if parsed is not None and len(parsed) >= min_history:
            _clear_yahoo_cooldown()
            return parsed

        if parsed is None:
            _trigger_yahoo_cooldown()

        # Yahoo 无法提供足够历史时，先尝试 Stooq 的长历史 CSV。
        # Nasdaq 免费历史通常只有约 15 根，只作为最后的近期行情兜底。
        fallback_frames = []
        df_s = None
        stooq_started = time.perf_counter()
        try:
            df_s = self._fetch_stooq(symbol, days)
            if df_s is not None and len(df_s) > 0:
                fallback_frames.append(df_s)
                if len(df_s) >= min_history:
                    return df_s.tail(days).reset_index(drop=True)
        except Exception as se:
            last_error = f"{last_error}；Stooq: {se}"
        finally:
            _log_data_stage("us_stooq", stooq_started,
                            outcome="ok" if df_s is not None and len(df_s) else "unavailable",
                            rows=len(df_s) if df_s is not None else 0)

        df_n = None
        nasdaq_started = time.perf_counter()
        try:
            df_n = self._fetch_us_stock_nasdaq(symbol, days)
            if df_n is not None and len(df_n) > 0:
                fallback_frames.append(df_n)
        except Exception as ne:
            last_error = f"{last_error}；Nasdaq: {ne}"
        finally:
            _log_data_stage("us_nasdaq", nasdaq_started,
                            outcome="ok" if df_n is not None and len(df_n) else "unavailable",
                            rows=len(df_n) if df_n is not None else 0)

        # 不跨供应商拼接日线：Yahoo adjclose 与 Stooq/Nasdaq 原始 close
        # 可能采用不同复权基准；即使日期不重叠，拼接也会污染收益率与指标。
        # 选择历史覆盖最长的单一来源，避免制造看似完整但价格口径不一致的序列。
        candidates = [frame for frame in [parsed, *fallback_frames]
                      if frame is not None and len(frame) > 0]
        best = max(candidates, key=len).copy() if candidates else None

        if best is not None and len(best) > 0:
            if parsed is not None and (getattr(parsed, "attrs", {}) or {}).get("listing_date"):
                best.attrs["listing_date"] = parsed.attrs["listing_date"]
            if _df_last_date(best) and exp_d and _df_last_date(best) >= exp_d:
                _clear_yahoo_cooldown()
            return best.tail(days).reset_index(drop=True)

        raise ValueError(f"Yahoo/Stooq/Nasdaq 均失败: {last_error}")

    def _fetch_us_stock_nasdaq(self, symbol: str, days: int = 300) -> pd.DataFrame:
        """
        Nasdaq 免费历史接口兜底（覆盖主流美股 / ETF / 基金 / 指数，无需 API Key）。
        注意：免费接口返回的交易日数量有限，不足以支撑完整 300 天策略，
        仅用于在 Yahoo 被限流时仍能显示最新价与近期走势。
        部分 ETF / 基金 / 指数在 Nasdaq 按不同 assetclass 归类，故依次尝试
        stocks → etf → fund → index，任一成功即返回（系统性兜底，无需逐只硬编码）。
        """
        from datetime import datetime as _dt, timedelta as _td
        end = _dt.now()
        start = end - _td(days=max(days, 365))
        url = f"https://api.nasdaq.com/api/quote/{symbol}/historical"
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                          '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'application/json',
            'Accept-Language': 'en-US,en;q=0.9',
            'Origin': 'https://www.nasdaq.com',
            'Referer': 'https://www.nasdaq.com/',
        }

        def _num(x):
            return float(str(x).replace('$', '').replace(',', '').strip() or 0)

        last_err = None
        for assetclass in ('stocks', 'etf', 'fund', 'index'):
            params = {
                'assetclass': assetclass,
                'fromdate': start.strftime('%Y-%m-%d'),
                'todate': end.strftime('%Y-%m-%d'),
            }
            try:
                r = self.session.get(url, params=params, headers=headers, timeout=4)
                if r.status_code != 200:
                    last_err = f"Nasdaq({assetclass}) 返回 {r.status_code}"
                    continue
                d = r.json()
                if d.get('status', {}).get('rCode') != 200:
                    msg = d.get('status', {}).get('bCodeMessage', [{}])[0].get('errorMessage', '未知错误')
                    last_err = f"Nasdaq({assetclass}): {msg}"
                    continue
                rows = d.get('data', {}).get('tradesTable', {}).get('rows', [])
                if not rows:
                    last_err = f"Nasdaq({assetclass}) 未返回历史数据"
                    continue
                recs = []
                for row in rows:
                    recs.append({
                        'date': _dt.strptime(row['date'], '%m/%d/%Y'),
                        'open': _num(row['open']),
                        'high': _num(row['high']),
                        'low': _num(row['low']),
                        'close': _num(row['close']),
                        'volume': _num(row['volume']),
                    })
                df = pd.DataFrame(recs).sort_values('date').reset_index(drop=True)
                return df
            except Exception as e:
                last_err = f"Nasdaq({assetclass}): {e}"
                continue
        raise ValueError(f"{last_err}")

    def _fetch_stooq(self, symbol: str, days: int = 300) -> pd.DataFrame:
        """
        Stooq 免费 CSV 历史接口兜底（无需 API Key、限流极宽松，覆盖美股/ETF/指数）。
        作为 Yahoo + Nasdaq 之后的第三层兜底，显著提升抗限流能力。
        """
        import csv as _csv, io as _io
        ysym = symbol.replace('.', '-').upper()
        st = self._STOOQ_INDEX.get(ysym)
        if st is None:
            st = (ysym + '.us') if not ysym.startswith('^') else ysym.lower()
        url = f"https://stooq.com/q/d/l/?s={st}&i=d"
        r = self.session.get(url, timeout=10, headers={'User-Agent': _rotate_ua()})
        if r.status_code != 200 or r.text.lstrip().lower().startswith('<!doctype'):
            raise ValueError(f"Stooq 未返回 CSV（{r.status_code}）")
        rows = list(_csv.reader(_io.StringIO(r.text.strip())))
        if len(rows) < 2 or rows[0][0].strip().lower() != 'date':
            raise ValueError("Stooq 返回格式异常")
        recs = []
        for row in rows[1:]:
            if len(row) < 6:
                continue
            try:
                recs.append({
                    'date': datetime.strptime(row[0].strip(), '%Y-%m-%d'),
                    'open': float(row[1]), 'high': float(row[2]),
                    'low': float(row[3]), 'close': float(row[4]),
                    'volume': float(row[5] or 0),
                })
            except Exception:
                continue
        if not recs:
            raise ValueError("Stooq 无有效数据行")
        df = pd.DataFrame(recs).sort_values('date').reset_index(drop=True)
        df.attrs.update({
            "price_basis": "raw",
            "volume_basis": "provider_reported_raw_shares",
            "data_source": "stooq",
        })
        if len(df) > days:
            df = df.tail(days).reset_index(drop=True)
        return df

    def _fetch_em_kline(self, sina_symbol: str, days: int = 300) -> pd.DataFrame:
        """
        东方财富日 K 线（前复权 fqt=1）。
        最新价=真实价，历史价按复权因子缩放，拆分/除权不产生虚假跳空涨跌幅。
        A 股主源；失败时由 fetch_cn_stock 回退新浪未复权。
        """
        code = sina_symbol[2:] if sina_symbol[:2] in ('sh', 'sz', 'bj') else sina_symbol
        secid = ('1.' if sina_symbol[:2] == 'sh' else '0.') + code
        url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
        params = {'fields1': 'f1,f2,f3,f4,f5,f6',
                  'fields2': 'f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61',
                  'klt': '101', 'fqt': '1', 'secid': secid,
                  'end': '20500101', 'lmt': str(min(days + 60, 800))}
        r = self.session.get(url, params=params, timeout=4,
                             headers={'User-Agent': _rotate_ua(),
                                      'Referer': 'https://quote.eastmoney.com/'})
        if r.status_code != 200:
            raise ValueError(f"东财 {r.status_code}")
        d = r.json()
        kl = (d.get('data') or {}).get('klines') or []
        if not kl:
            raise ValueError("东财无K线数据")
        recs = []
        for line in kl:
            p = line.split(',')
            if len(p) < 7:
                continue
            try:
                recs.append({'date': datetime.strptime(p[0], '%Y-%m-%d'),
                             'open': float(p[1]), 'close': float(p[2]),
                             'high': float(p[3]), 'low': float(p[4]),
                             'volume': float(p[5])})
            except Exception:
                continue
        if not recs:
            raise ValueError("东财K线解析为空")
        df = pd.DataFrame(recs)
        df.attrs.update({
            "price_basis": "qfq_vendor",
            "volume_basis": "provider_reported_volume_basis_unverified",
            "data_source": "eastmoney",
            "provider_symbol": sina_symbol,
        })
        if len(df) > days:
            df = df.tail(days).reset_index(drop=True)
        return df

    def _swap_exchange(self, sina_symbol: str) -> str:
        """sh<->sz 前缀互换（用于取数失败时自动换市场重试）"""
        if sina_symbol.startswith('sh'):
            return 'sz' + sina_symbol[2:]
        if sina_symbol.startswith('sz'):
            return 'sh' + sina_symbol[2:]
        return sina_symbol

    def _fetch_sina_kline(self, sina_symbol: str, days: int) -> pd.DataFrame:
        """向新浪请求单只 K 线并解析为 DataFrame；无数据/解析失败返回空 DataFrame。"""
        datalen = min(days + 50, 1023)  # 新浪最大1023
        url = "https://quotes.sina.cn/cn/api/jsonp_v2.php/var/CN_MarketDataService.getKLineData"
        params = {'symbol': sina_symbol, 'scale': 240, 'ma': 'no', 'datalen': datalen}
        r = self.session.get(url, params=params, timeout=15,
                             headers={'Referer': 'https://finance.sina.com.cn'})
        if r.status_code != 200:
            return pd.DataFrame()
        text = r.text
        m = re.search(r'=\((\[.*\])\)', text, re.DOTALL)
        if not m:
            m = re.search(r'(\[.*\])', text, re.DOTALL)
        if not m:
            return pd.DataFrame()
        try:
            data = json.loads(m.group(1))
        except Exception:
            return pd.DataFrame()
        if not data:
            return pd.DataFrame()
        df = pd.DataFrame(data).rename(columns={'day': 'date'})
        df['date'] = pd.to_datetime(df['date'])
        for col in ['open', 'high', 'low', 'close', 'volume']:
            df[col] = pd.to_numeric(df[col], errors='coerce')
        df = df.dropna(subset=['close'])
        return df


    def _fetch_tencent_qfq_kline(self, sina_symbol: str, days: int = 300) -> pd.DataFrame:
        """
        腾讯财经前复权日 K（qfq）。东财在海外/部分机房常被断开时的可靠补充源。
        接口字段顺序: date, open, close, high, low, volume
        """
        code = sina_symbol.strip().lower()
        if not code.startswith(('sh', 'sz', 'bj')):
            code = self._normalize_cn_symbol(code)
        need = min(max(days + 40, 50), 800)
        param = f"{code},day,,,{need},qfq"
        url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
        r = self.session.get(
            url,
            params={"param": param},
            timeout=10,
            headers={"User-Agent": _rotate_ua(), "Referer": "https://finance.qq.com/"},
        )
        if r.status_code != 200:
            raise ValueError(f"腾讯K线 HTTP {r.status_code}")
        text = r.text.strip()
        if text and text[0] not in "{[" and "=" in text[:16]:
            text = text.split("=", 1)[1]
        try:
            payload = json.loads(text)
        except Exception as e:
            raise ValueError(f"腾讯K线 JSON 解析失败: {e}")
        data = (payload.get("data") or {}).get(code) or {}
        rows = data.get("qfqday") or data.get("day") or []
        if not rows:
            raise ValueError("腾讯K线无数据")
        recs = []
        for row in rows:
            if not row or len(row) < 6:
                continue
            try:
                recs.append({
                    "date": datetime.strptime(str(row[0])[:10], "%Y-%m-%d"),
                    "open": float(row[1]),
                    "close": float(row[2]),
                    "high": float(row[3]),
                    "low": float(row[4]),
                    "volume": float(row[5]),
                })
            except Exception:
                continue
        if not recs:
            raise ValueError("腾讯K线解析为空")
        out = pd.DataFrame(recs).sort_values("date").reset_index(drop=True)
        out.attrs.update({
            "price_basis": "qfq_vendor",
            "volume_basis": "provider_reported_volume_basis_unverified",
            "data_source": "tencent",
            "provider_symbol": code,
        })
        if len(out) > days:
            out = out.tail(days).reset_index(drop=True)
        return out

    def _fetch_cn_raw_volume(self, data_source: str, provider_symbol: str, days: int):
        """Fetch unadjusted same-provider volume so share actions are never applied twice."""
        try:
            if not provider_symbol:
                return None
            need = min(max(int(days) + 40, 50), 800)
            rows = []
            if data_source == "tencent":
                response = self.session.get(
                    "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                    params={"param": f"{provider_symbol},day,,,{need},"},
                    timeout=3,
                    headers={"User-Agent": _rotate_ua(), "Referer": "https://finance.qq.com/"},
                )
                if response.status_code != 200:
                    return None
                body = response.text.strip()
                if body and body[0] not in "{[" and "=" in body[:24]:
                    body = body.split("=", 1)[1]
                payload = json.loads(body)
                node = ((payload.get("data") or {}).get(provider_symbol) or {})
                raw_rows = node.get("day") or []
                for row in raw_rows:
                    if not row or len(row) < 6:
                        continue
                    try:
                        rows.append({
                            "date": pd.to_datetime(str(row[0])[:10]),
                            "volume": float(row[5]),
                        })
                    except (TypeError, ValueError, OverflowError):
                        continue
            elif data_source == "eastmoney":
                prefix, code = provider_symbol[:2], provider_symbol[2:]
                market_id = "1" if prefix == "sh" else "0"
                response = self.session.get(
                    "https://push2his.eastmoney.com/api/qt/stock/kline/get",
                    params={
                        "secid": f"{market_id}.{code}",
                        "fields1": "f1,f2,f3,f4,f5,f6",
                        "fields2": "f51,f52,f53,f54,f55,f56",
                        "klt": "101",
                        "fqt": "0",
                        "end": "20500101",
                        "lmt": str(need),
                    },
                    timeout=3,
                    headers={"User-Agent": _rotate_ua(), "Referer": "https://quote.eastmoney.com/"},
                )
                if response.status_code != 200:
                    return None
                payload = response.json() or {}
                raw_rows = ((payload.get("data") or {}).get("klines") or [])
                for row in raw_rows:
                    parts = row.split(",") if isinstance(row, str) else row
                    if len(parts) < 6:
                        continue
                    try:
                        rows.append({
                            "date": pd.to_datetime(str(parts[0])[:10]),
                            "volume": float(parts[5]),
                        })
                    except (TypeError, ValueError, OverflowError):
                        continue
            if not rows:
                return None
            raw = pd.DataFrame(rows).drop_duplicates(subset=["date"], keep="last")
            return raw.sort_values("date").reset_index(drop=True)
        except Exception:
            return None

    def _fetch_cn_share_actions(self, symbol: str, frame: pd.DataFrame):
        """Fetch implemented stock bonus/transfer or fund split events for the visible history."""
        global _CN_SHARE_ACTION_CACHE, _CN_FUND_SPLIT_CACHE
        try:
            normalized = self._normalize_cn_symbol(symbol)
            code = normalized[2:]
            dates = pd.to_datetime(frame["date"], errors="coerce").dropna()
            if not code or dates.empty:
                return None
            first_date = dates.min()
            last_date = dates.max()
            is_fund = code.startswith(("15", "16", "50", "51", "56", "58"))
            if is_fund:
                events = []
                for year in range(int(first_date.year), int(last_date.year) + 1):
                    cached = _CN_FUND_SPLIT_CACHE.get(year)
                    now = time.time()
                    cached_ttl = (
                        _CN_SHARE_ACTION_NEGATIVE_TTL
                        if cached and cached[1] is None else _CN_FUND_SPLIT_CACHE_TTL
                    )
                    if cached and now - cached[0] < cached_ttl:
                        year_rows = cached[1]
                    else:
                        try:
                            response = self.session.get(
                                "https://fund.eastmoney.com/Data/funddataIndex_Interface.aspx",
                                params={
                                    "dt": "9", "page": "-1", "rank": "FSRQ",
                                    "sort": "desc", "gs": "", "ftype": "", "year": str(year),
                                },
                                timeout=3,
                                headers={"User-Agent": _rotate_ua(), "Referer": "https://fund.eastmoney.com/"},
                            )
                            if response.status_code != 200:
                                raise ValueError(f"基金拆分接口 HTTP {response.status_code}")
                            # Parse all rows once; cache the raw decoded records by year.
                            body = response.text or ""
                            start = body.find("[[")
                            if start < 0:
                                if "var jjcf" in body and "[]" in body:
                                    year_rows = []
                                    _CN_FUND_SPLIT_CACHE[year] = (now, year_rows)
                                    continue
                                raise ValueError("基金拆分接口响应格式异常")
                            end = body.find(";var jjcf_jjgs", start)
                            if end < 0:
                                end = body.find(";", start)
                            if end < 0:
                                end = len(body)
                            year_rows = json.loads(body[start:end].strip())
                            _CN_FUND_SPLIT_CACHE[year] = (now, year_rows)
                        except Exception:
                            _CN_FUND_SPLIT_CACHE[year] = (now, None)
                            return None
                    if year_rows is None:
                        return None
                    for row in year_rows:
                        if not isinstance(row, (list, tuple)) or len(row) < 5:
                            continue
                        if str(row[0]).strip().zfill(6) != code:
                            continue
                        event_date = pd.to_datetime(row[2], errors="coerce")
                        factor = _safe_action_number(row[4])
                        split_type = str(row[3] or "").strip()
                        if pd.isna(event_date) or factor is None or factor <= 0:
                            continue
                        if split_type and not any(token in split_type for token in ("分拆", "折算")):
                            continue
                        events.append({
                            "ex_date": event_date.strftime("%Y-%m-%d"),
                            "share_factor": float(factor),
                            "source": "eastmoney_fund_split",
                        })
                unique = {event["ex_date"]: event for event in events}
                return [
                    unique[key] for key in sorted(unique)
                    if first_date < pd.Timestamp(key) <= last_date
                ]

            cached = _CN_SHARE_ACTION_CACHE.get(code)
            now = time.time()
            if cached:
                ttl = _CN_SHARE_ACTION_CACHE_TTL if cached[1] is not None else _CN_SHARE_ACTION_NEGATIVE_TTL
                if now - cached[0] < ttl:
                    if cached[1] is None:
                        return None
                    all_events = cached[1]
                else:
                    all_events = None
            else:
                all_events = None
            if all_events is None:
                response = self.session.get(
                    "https://datacenter-web.eastmoney.com/api/data/v1/get",
                    params={
                        "reportName": "RPT_SHAREBONUS_DET",
                        "columns": "ALL",
                        "filter": f'(SECURITY_CODE="{code}")',
                        "pageSize": 500,
                        "pageNumber": 1,
                        "sortColumns": "EX_DIVIDEND_DATE",
                        "sortTypes": -1,
                        "source": "WEB",
                        "client": "WEB",
                    },
                    timeout=3,
                    headers={"User-Agent": _rotate_ua(), "Referer": "https://data.eastmoney.com/"},
                )
                if response.status_code != 200:
                    raise ValueError(f"公司行为接口 HTTP {response.status_code}")
                payload = response.json() or {}
                result = payload.get("result")
                if not isinstance(result, dict):
                    raise ValueError("公司行为接口响应缺少 result")
                data_rows = result.get("data") or []
                if not isinstance(data_rows, list):
                    raise ValueError("公司行为接口 result.data 格式异常")
                all_events = _parse_cn_share_action_events(data_rows)
                _CN_SHARE_ACTION_CACHE[code] = (now, all_events)
            return [
                event for event in all_events
                if first_date < pd.Timestamp(event["ex_date"]) <= last_date
            ]
        except Exception:
            try:
                _CN_SHARE_ACTION_CACHE[code] = (time.time(), None)
            except Exception:
                pass
            return None

    @staticmethod
    def _adjust_cn_splits(
        df: pd.DataFrame,
        tol: float = 0.08,
        share_actions=None,
    ) -> pd.DataFrame:
        """
        未复权序列优先按已实施公司行为调整；公司行为源不可用时才用价格缺口估算。
        """
        if share_actions is not None:
            return _apply_cn_share_action_adjustments(df, share_actions, adjust_prices=True)
        if df is None or len(df) < 2:
            return df
        out = df.copy()
        for col in ("open", "high", "low", "close"):
            if col not in out.columns:
                return df
        closes = out["close"].astype(float).values.copy()
        opens = out["open"].astype(float).values.copy()
        highs = out["high"].astype(float).values.copy()
        lows = out["low"].astype(float).values.copy()
        volumes = out["volume"].astype(float).values.copy() if "volume" in out.columns else None
        factors = [0.5, 1.0 / 3.0, 0.25, 2.0, 3.0, 4.0]
        for i in range(len(closes) - 1, 0, -1):
            prev, cur = float(closes[i - 1]), float(closes[i])
            if prev <= 0 or cur <= 0:
                continue
            ratio = cur / prev
            hit = None
            for f in factors:
                if abs(ratio - f) / f <= tol:
                    hit = f
                    break
            if hit is None:
                continue
            closes[:i] *= hit
            opens[:i] *= hit
            highs[:i] *= hit
            lows[:i] *= hit
            if volumes is not None:
                volumes[:i] /= hit
        out["close"] = closes
        out["open"] = opens
        out["high"] = highs
        out["low"] = lows
        if volumes is not None:
            # Keep original volume untouched for strategy logic; normalize only for profile.
            out["profile_volume"] = volumes
        out.attrs.update({
            "price_basis": "split_adjusted_estimate",
            "volume_basis": (
                "split_adjusted_estimate" if volumes is not None
                else "volume_unavailable"
            ),
            "data_source": "sina_split_heuristic",
        })
        return out



    def _fetch_em_listing_date(self, symbol: str):
        """从东方财富证券快照 f189 获取 A 股上市日期；只缓存元数据，不参与行情主链路。"""
        key = str(symbol or "").strip().lower()
        if not key or self._is_cn_index(key):
            return None
        now = time.time()
        cached = _LISTING_DATE_CACHE.get(key)
        if cached and now - cached[0] < (_LISTING_DATE_CACHE_TTL if cached[1] else _LISTING_DATE_NEGATIVE_TTL):
            return cached[1]
        try:
            normalized = self._normalize_cn_symbol(key)
            prefix, code = normalized[:2], normalized[2:]
            market_id = "1" if prefix == "sh" else ("2" if prefix == "bj" else "0")
            response = self.session.get(
                "https://push2.eastmoney.com/api/qt/stock/get",
                params={"secid": f"{market_id}.{code}", "fields": "f57,f58,f189"},
                timeout=2.0,
                headers={"User-Agent": _rotate_ua(), "Referer": "https://quote.eastmoney.com/"},
            )
            if response.status_code != 200:
                raise ValueError(f"东方财富上市日期 HTTP {response.status_code}")
            data = (response.json() or {}).get("data") or {}
            digits = str(data.get("f189") or "").strip()
            if len(digits) != 8 or not digits.isdigit() or digits == "00000000":
                raise ValueError("东方财富未返回有效上市日期")
            parsed = datetime.strptime(digits, "%Y%m%d").date()
            if parsed > datetime.now().date():
                raise ValueError("上市日期晚于当前日期")
            result = parsed.isoformat()
            _LISTING_DATE_CACHE[key] = (now, result)
            return result
        except Exception:
            _LISTING_DATE_CACHE[key] = (now, None)
            return None

    def fetch_cn_stock(self, symbol: str, days: int = 300) -> pd.DataFrame:
        """
        A 股日 K 优先级（兼顾速度与复权准确性）：
          1) 腾讯前复权（qfq）——海外/Render 上通常最快、最稳
          2) 东方财富前复权（fqt=1，短超时）
          3) 新浪未复权 + 本地拆分修正

        解决：159880 等 ETF 拆分后，未复权昨收导致日涨跌约 -50% 的假值。
        """
        sina_symbol = self._normalize_cn_symbol(symbol)
        out = pd.DataFrame()
        used_sina_fallback = False

        # 1) 腾讯前复权（海外机房优先，避免先等东财超时）
        for sym in (sina_symbol, self._swap_exchange(sina_symbol)):
            if len(out) > 0:
                break
            try:
                out = self._fetch_tencent_qfq_kline(sym, days)
            except Exception:
                out = pd.DataFrame()

        # 2) 东财前复权（短超时）
        if len(out) == 0:
            for sym in (sina_symbol, self._swap_exchange(sina_symbol)):
                if len(out) > 0:
                    break
                try:
                    out = self._fetch_em_kline(sym, days)
                except Exception:
                    out = pd.DataFrame()

        # 3) 新浪 + 拆分修正
        if len(out) == 0:
            out = self._fetch_sina_kline(sina_symbol, days)
            if len(out) == 0:
                alt = self._swap_exchange(sina_symbol)
                if alt != sina_symbol:
                    out = self._fetch_sina_kline(alt, days)
            if len(out) > 0:
                used_sina_fallback = True

        if len(out) == 0:
            raise ValueError("腾讯/东方财富/新浪均未返回数据，请检查股票代码")

        share_actions = self._fetch_cn_share_actions(symbol, out)
        if used_sina_fallback:
            # Sina is unadjusted: use dated, implemented corporate actions when available.
            # Only fall back to the legacy price-gap heuristic if the event feed is unavailable.
            out = (
                self._adjust_cn_splits(out, share_actions=share_actions)
                if share_actions is not None else self._adjust_cn_splits(out)
            )
        elif share_actions is None:
            # Without an event record, do not infer share-count changes from qfq price factors:
            # cash dividends also affect those prices.
            out = out.copy()
            out["profile_volume"] = pd.to_numeric(out["volume"], errors="coerce").fillna(0.0)
            attrs = dict(getattr(out, "attrs", {}) or {})
            attrs["volume_basis"] = "provider_volume_actions_unavailable"
            attrs["share_action_source"] = "unavailable"
            attrs["share_action_count"] = 0
            out.attrs.update(attrs)
        elif share_actions:
            # qfq vendors may already normalize volume. Re-fetch unadjusted volume from
            # the same provider, then apply only dated share-unit factors once.
            raw_volume = self._fetch_cn_raw_volume(
                out.attrs.get("data_source", ""),
                out.attrs.get("provider_symbol", ""),
                days,
            )
            if raw_volume is not None:
                raw_map = dict(zip(
                    pd.to_datetime(raw_volume["date"]).dt.strftime("%Y-%m-%d"),
                    pd.to_numeric(raw_volume["volume"], errors="coerce"),
                ))
                date_keys = pd.to_datetime(out["date"], errors="coerce").dt.strftime("%Y-%m-%d")
                aligned_volume = date_keys.map(raw_map)
                if aligned_volume.notna().all():
                    out = out.copy()
                    out["profile_volume"] = aligned_volume.astype(float)
                    out = _apply_cn_share_action_adjustments(out, share_actions, adjust_prices=False)
                else:
                    out = out.copy()
                    out["profile_volume"] = pd.to_numeric(out["volume"], errors="coerce").fillna(0.0)
                    attrs = dict(getattr(out, "attrs", {}) or {})
                    attrs["volume_basis"] = "provider_volume_action_basis_unverified"
                    attrs["share_action_source"] = "raw_volume_date_alignment_failed"
                    attrs["share_action_count"] = 0
                    out.attrs.update(attrs)
            else:
                out = out.copy()
                out["profile_volume"] = pd.to_numeric(out["volume"], errors="coerce").fillna(0.0)
                attrs = dict(getattr(out, "attrs", {}) or {})
                attrs["volume_basis"] = "provider_volume_action_basis_unverified"
                attrs["share_action_source"] = "raw_volume_fetch_unavailable"
                attrs["share_action_count"] = 0
                out.attrs.update(attrs)
        else:
            # No split/bonus event inside the chart window: the vendor's volume is already
            # expressed in the current share unit for every bar in this window.
            out = _apply_cn_share_action_adjustments(out, [], adjust_prices=False)

        # 上市日期是独立的辅助元数据；获取失败不影响正常K线返回。
        listing_date = self._fetch_em_listing_date(symbol)
        result = out.tail(days).reset_index(drop=True)
        result.attrs.update(getattr(out, "attrs", {}) or {})
        if listing_date:
            result.attrs["listing_date"] = listing_date
        return result



    def fetch(self, symbol: str, days: int = 300) -> pd.DataFrame:
        """
        统一获取接口，自动判断美股/A股。
        带短时效（120s）内存缓存：同一标的短时间内（如看板刷新 + 详情页）只真实抓取一次，
        显著降低重复请求导致的限流命中率。

        Args:
            symbol: 股票代码
                - 美股: AAPL, MSFT, ^GSPC(指数)
                - A股: 600519, 000001, sh600519
            days: 获取最近N个交易日
        Returns:
            pd.DataFrame with columns: date, open, high, low, close, volume
        """
        symbol = symbol.strip()
        _INDEX_ALIAS = {
            "VIX": "^VIX", "波动率": "^VIX", "波动率指数": "^VIX",
            "SPX": "^GSPC", "GSPC": "^GSPC", "标普": "^GSPC", "标普500": "^GSPC",
            "DJI": "^DJI", "道指": "^DJI", "道琼斯": "^DJI",
            "IXIC": "^IXIC", "纳指": "^IXIC", "纳斯达克": "^IXIC",
        }
        symbol = _INDEX_ALIAS.get(symbol.upper(), symbol)
        days = int(days or 300)
        key = (symbol, days)
        market = "cn" if self._is_cn_stock(symbol) and not self._is_us_index(symbol) else "us"
        # 老股至少约 180～300 根；15 根残片一律作废。
        # 新上市：最后一根已是最新交易日则视为「上市至今全集」，允许 <90 根。
        min_ok = max(180, min(days, int(days * 0.6))) if days >= 200 else max(90, min(days, int(days * 0.6)))

        def _enough(frame, allow_ipo=False) -> bool:
            try:
                if frame is None or len(frame) < 10:
                    return False
                if len(frame) >= min_ok:
                    return True
                return bool(allow_ipo and is_complete_ipo_history(frame, market=market))
            except Exception:
                return False

        cached = _kline_cache_get(key)
        if cached is not None:
            if _enough(cached, allow_ipo=True) and not _bar_is_stale(_df_last_date(cached), market=market):
                return cached.copy()
            try:
                invalidate_kline_cache(symbol)
            except Exception:
                pass

        if self._is_us_index(symbol) or not self._is_cn_stock(symbol):
            df = self.fetch_us_stock(symbol, days)
        else:
            df = self.fetch_cn_stock(symbol, days)

        # 实拉过短时，与已缓存的日 K 合并（Yahoo 冷却时 Nasdaq 只有约 15 根）
        if df is None or len(df) < 180:
            stored_df = _load_stored_daily_frame(symbol)
            if stored_df is not None and len(stored_df) > 0:
                df = _merge_ohlc_frames([stored_df, df] if df is not None else [stored_df])

        # 过短结果：再试一次更大窗口（常见于源站截断/临时失败）
        if not _enough(df, allow_ipo=True):
            try:
                if self._is_us_index(symbol) or not self._is_cn_stock(symbol):
                    df2 = self.fetch_us_stock(symbol, max(days, 400))
                else:
                    df2 = self.fetch_cn_stock(symbol, max(days, 400))
                if _enough(df2, allow_ipo=True):
                    df = df2
            except Exception:
                pass

        # 仅缓存足够长的序列，避免 15 根污染回测/分析
        if _enough(df, allow_ipo=True):
            _kline_cache_set(key, df)
            if _bar_is_stale(_df_last_date(df), market=market):
                try:
                    _KLINE_CACHE_TS[key] = time.time() - max(0, _KLINE_TTL - 30)
                except Exception:
                    pass
        return df


    def _search_yahoo_quotes(self, keyword: str, limit: int = 8) -> list:
        """Yahoo finance search（美股代码/英文名较稳；中文常 400）。"""
        kw = (keyword or "").strip()
        if not kw or _yahoo_in_cooldown():
            return []
        try:
            r = self.session.get(
                "https://query1.finance.yahoo.com/v1/finance/search",
                params={"q": kw, "quotesCount": limit, "newsCount": 0, "listsCount": 0},
                timeout=8,
                headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            )
            if r.status_code == 429:
                _trigger_yahoo_cooldown()
                return []
            if r.status_code != 200:
                return []
            out = []
            for q in (r.json() or {}).get("quotes") or []:
                sym = (q.get("symbol") or "").strip()
                if not sym:
                    continue
                # 过滤权证/场外杂项
                qt = (q.get("quoteType") or "").upper()
                if qt in ("OPTION", "CRYPTOCURRENCY", "CURRENCY"):
                    continue
                name = (q.get("shortname") or q.get("longname") or q.get("shortName") or sym).strip()
                exch = (q.get("exchDisp") or q.get("exchange") or "").upper()
                # 粗分市场
                if sym.startswith("^") or qt == "INDEX":
                    mkt = "美股"
                elif any(x in exch for x in ("SHANGHAI", "SHENZHEN", "SSE", "SZSE")) or sym.endswith((".SS", ".SZ")):
                    mkt = "A股"
                    sym = sym.replace(".SS", "").replace(".SZ", "")
                else:
                    mkt = "美股"
                if "." in sym and not sym.startswith("^"):
                    continue
                out.append({"code": sym, "name": name, "market": mkt})
                if len(out) >= limit:
                    break
            return out
        except Exception:
            return []

    def _search_eastmoney(self, keyword: str, limit: int = 10) -> list:
        """东方财富码表搜索：中文名/A股代码/部分美股均可用。"""
        kw = (keyword or "").strip()
        if not kw:
            return []
        try:
            r = self.session.get(
                "https://search-codetable.eastmoney.com/codetable/search",
                params={"keyword": kw, "pageSize": limit, "pageIndex": 1},
                timeout=8,
                headers={
                    "User-Agent": "Mozilla/5.0",
                    "Accept": "application/json",
                    "Referer": "https://www.eastmoney.com/",
                },
            )
            if r.status_code != 200:
                return []
            rows = (r.json() or {}).get("result") or []
            out = []
            for it in rows:
                code = str(it.get("code") or "").strip()
                name = str(it.get("shortName") or it.get("name") or "").strip()
                if not code:
                    continue
                market_id = it.get("market")
                # market: 0深 1沪 2北；中文检索只要沪深京六位
                is_cn_mkt = (isinstance(market_id, int) and market_id in (0, 1, 2)) or (
                    code.isdigit() and len(code) == 6
                )
                if is_cn_mkt:
                    if not (code.isdigit() and len(code) == 6):
                        continue
                    mkt = "A股"
                else:
                    if code.isdigit():
                        continue
                    mkt = "美股"
                    code = code.upper()
                out.append({"code": code, "name": name or code, "market": mkt})
                if len(out) >= limit:
                    break
            return out
        except Exception:
            return []

    def _search_sina_suggest(self, keyword: str, limit: int = 10) -> list:
        """新浪联想：中文名 → A股代码（如 茅台、宁德时代）。"""
        kw = (keyword or "").strip()
        if not kw:
            return []
        try:
            r = self.session.get(
                "https://suggest3.sinajs.cn/suggest/type=11,12,13,14,15&key=" + kw,
                timeout=6,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://finance.sina.com.cn/"},
            )
            if r.status_code != 200 or "suggestvalue=" not in r.text:
                return []
            # var suggestvalue="贵州茅台,11,600519,sh600519,...;...";
            body = r.text.split("suggestvalue=", 1)[-1].strip().strip(";").strip('"')
            if not body:
                return []
            out = []
            for part in body.split(";"):
                cols = part.split(",")
                if len(cols) < 4:
                    continue
                name = (cols[0] or "").strip()
                code6 = (cols[2] or "").strip()
                sina = (cols[3] or "").strip().lower()
                if code6.isdigit() and len(code6) == 6:
                    code = code6
                elif sina[:2] in ("sh", "sz", "bj") and len(sina) >= 8:
                    code = sina[2:]
                else:
                    continue
                out.append({"code": code, "name": name or code, "market": "A股"})
                if len(out) >= limit:
                    break
            return out
        except Exception:
            return []

    def search(self, keyword: str) -> list:
        """搜索股票代码，精确匹配优先"""
        raw_kw = (keyword or "").strip()
        keyword = raw_kw.upper()
        # 中文名保留原文匹配（upper 对中文无影响，但统一用 raw 比 name）
        name_kw = raw_kw
        exact = []     # 精确匹配
        partial = []   # 模糊匹配
        # 别名：谷歌 → GOOGL 优先
        _NAME_ALIAS = {
            "谷歌": "GOOGL", "GOOGLE": "GOOGL", "ALPHABET": "GOOGL",
            "谷歌A": "GOOGL", "谷歌C": "GOOG",
        }
        if name_kw in _NAME_ALIAS or keyword in _NAME_ALIAS:
            code = _NAME_ALIAS.get(name_kw) or _NAME_ALIAS.get(keyword)
            nm = self.US_STOCKS.get(code) or ("谷歌" if code.startswith("GOOG") else code)
            exact.append({"code": code, "name": nm, "market": "美股"})
        _INDEX_ALIAS = {
            "VIX": ("^VIX", "波动率指数"), "波动率指数": ("^VIX", "波动率指数"),
            "SPX": ("^GSPC", "标普500"), "GSPC": ("^GSPC", "标普500"), "标普500": ("^GSPC", "标普500"),
            "DJI": ("^DJI", "道琼斯"), "道琼斯": ("^DJI", "道琼斯"),
            "IXIC": ("^IXIC", "纳斯达克"), "纳斯达克": ("^IXIC", "纳斯达克"),
        }
        if keyword in _INDEX_ALIAS or name_kw in _INDEX_ALIAS:
            code, nm = _INDEX_ALIAS.get(keyword) or _INDEX_ALIAS.get(name_kw)
            exact.insert(0, {"code": code, "name": nm, "market": "美股"})

        # 指数
        for code, name in {**self.US_INDICES, **self.CN_INDICES}.items():
            if code.upper() == keyword:
                exact.append({'code': code, 'name': name, 'market': '美股' if code.startswith('^') else 'A股'})
            elif keyword in code.upper() or keyword in name:
                partial.append({'code': code, 'name': name, 'market': '美股' if code.startswith('^') else 'A股'})

        # 美股
        for code, name in self.US_STOCKS.items():
            if any(r.get("code") == code for r in exact):
                continue
            if code == keyword:
                exact.append({'code': code, 'name': name, 'market': '美股'})
            elif keyword in code or name_kw in str(name) or keyword in str(name).upper():
                partial.append({'code': code, 'name': name, 'market': '美股'})

        # A股
        for code, name in self.CN_STOCKS.items():
            if code == keyword:
                exact.append({'code': code, 'name': name, 'market': 'A股'})
            elif keyword in code or name_kw in str(name) or keyword in str(name):
                partial.append({'code': code, 'name': name, 'market': 'A股'})

        results = exact + partial

        # 如果keyword是纯数字或带sh/sz前缀，直接作为A股代码
        kw_lower = keyword.lower()
        if kw_lower.startswith(('sh', 'sz', 'bj')) or (keyword.isdigit() and len(keyword) == 6):
            if kw_lower not in [r['code'] for r in results]:
                # 反查真实公司简称（东方财富/新浪），失败再回退"自定义A股"
                cn_code = kw_lower[2:] if kw_lower[:2] in ('sh', 'sz', 'bj') else kw_lower
                cn_name = self.lookup_cn_name(cn_code) or '自定义A股'
                results.insert(0, {'code': kw_lower, 'name': cn_name, 'market': 'A股'})

        # 美股代码可能包含字母、横线或点号（如 BRK-B, BRK.B）
        normalized = keyword.replace('.', '-')
        cleaned = keyword.replace('-', '').replace('.', '')
        is_us_ticker = cleaned.isascii() and cleaned.isalpha() and 1 <= len(keyword) <= 8

        # —— 在线联想补全（本地表覆盖不全时关键）——
        # A股中文名：新浪 + 东财；美股代码/英文：Yahoo + 东财
        remote = []
        has_cjk = any('\u4e00' <= ch <= '\u9fff' for ch in name_kw)
        try:
            if has_cjk or (keyword.isdigit() and len(keyword) <= 6):
                remote.extend(self._search_sina_suggest(name_kw, limit=10))
                remote.extend(self._search_eastmoney(name_kw, limit=10))
            if is_us_ticker or (name_kw.isascii() and len(name_kw) >= 2):
                remote.extend(self._search_yahoo_quotes(name_kw if not is_us_ticker else normalized, limit=10))
                remote.extend(self._search_eastmoney(normalized if is_us_ticker else name_kw, limit=8))
            elif has_cjk:
                # 中文偶发也查东财美股映射
                remote.extend(self._search_eastmoney(name_kw, limit=8))
        except Exception:
            pass

        seen = set()
        for r in results:
            seen.add(str(r.get('code') or '').upper())

        def _push(item, front=False):
            code = str(item.get('code') or '').strip()
            if not code:
                return
            key = code.upper()
            if key in seen:
                # 若已有「自定义美股」占位，用更好名称替换
                for i, old in enumerate(results):
                    if str(old.get('code') or '').upper() == key:
                        if (old.get('name') in (None, '', '自定义美股', '自定义A股')) and item.get('name'):
                            results[i] = {'code': code, 'name': item['name'], 'market': item.get('market') or old.get('market') or '美股'}
                        break
                return
            seen.add(key)
            row = {'code': code, 'name': item.get('name') or code, 'market': item.get('market') or '美股'}
            if front:
                results.insert(0, row)
            else:
                results.append(row)

        # 精确代码优先插到最前
        for item in remote:
            code_u = str(item.get('code') or '').upper()
            if is_us_ticker and code_u == normalized:
                _push(item, front=True)
            elif keyword.isdigit() and code_u == keyword:
                _push(item, front=True)
            else:
                _push(item, front=False)

        # 仍无结果时的美股 ticker 兜底（尽量带真名）
        has_existing = any(str(r.get('code') or '').upper() == normalized for r in results)
        if not has_existing and is_us_ticker:
            us_name = self.lookup_us_name(normalized) or '自定义美股'
            results.insert(0, {'code': normalized, 'name': us_name, 'market': '美股'})

        # 最左前缀优先。不把「没对上关键词」的 A 股整段顶到前面。
        def _digits(code):
            c = str(code or '').upper()
            if c[:2] in ('SH', 'SZ', 'BJ') and c[2:].isdigit():
                return c[2:]
            return c

        def _hit(r):
            c = str(r.get('code') or '').upper()
            n = str(r.get('name') or '')
            nu = n.upper()
            d = _digits(c)
            if keyword.isdigit():
                return d.startswith(keyword) or c.startswith(keyword)
            if has_cjk:
                return n.startswith(name_kw) or name_kw in n
            return c.startswith(keyword) or c.startswith(normalized) or nu.startswith(keyword) or keyword in nu

        results = [r for r in results if _hit(r)]

        def _rank(r):
            c = str(r.get('code') or '').upper()
            n = str(r.get('name') or '')
            nu = n.upper()
            d = _digits(c)
            if c == keyword or c == normalized or d == keyword:
                return (0, 0, c)
            if keyword.isdigit() and d.startswith(keyword):
                return (1, len(d), c)
            if has_cjk and n.startswith(name_kw):
                return (1, len(n), c)
            if (not has_cjk) and (c.startswith(keyword) or c.startswith(normalized)):
                return (1, len(c), c)
            if (not has_cjk) and nu.startswith(keyword):
                return (2, len(n), c)
            if name_kw and name_kw in n:
                return (3, n.find(name_kw), c)
            return (4, 0, c)
        results.sort(key=_rank)
        return results[:12]

    # ================================================================
    #  公司名称反查（搜索兜底：避免展示"自定义股票"）
    # ================================================================
    def lookup_cn_name(self, code: str) -> "str | None":
        """通过东方财富 F10 / 新浪实时行情反查 A股 6位代码对应的公司简称。"""
        code = code.strip().lower()
        if code[:2] in ('sh', 'sz', 'bj'):   # 兼容 sh600519 / sz000822 形式
            code = code[2:]
        if not (code.isdigit() and len(code) == 6):
            return None
        # 1) 东方财富 F10（权威简称）
        try:
            em = ('SH' if code.startswith('6') else 'SZ') + code
            r = self.session.get(
                f"https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax?code={em}",
                timeout=6,
                headers={'User-Agent': 'Mozilla/5.0',
                         'Referer': 'https://emweb.securities.eastmoney.com/'})
            if r.status_code == 200:
                d = r.json()
                jb = (d.get('jbzl') or [{}])[0]
                abbr = jb.get('SECURITY_NAME_ABBR') or jb.get('STR_NAMEA')
                if abbr:
                    return abbr.strip()
        except Exception:
            pass
        # 2) 新浪实时行情兜底（首字段即公司名）
        try:
            sina = self._normalize_cn_symbol(code)
            r2 = self.session.get(
                f"https://hq.sinajs.cn/list={sina}",
                headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://finance.sina.com.cn'},
                timeout=10)
            r2.encoding = 'gbk'
            m = re.search(r'"([^",]+),', r2.text)
            if m and m.group(1) and m.group(1) != code:
                return m.group(1).strip()
        except Exception:
            pass
        return None

    def lookup_us_name(self, symbol: str) -> "str | None":
        """美股/ETF 名称反查：Yahoo chart → Yahoo search → Nasdaq info。"""
        ysym = symbol.replace('.', '-').upper().strip()
        if not ysym:
            return None
        # 1) Yahoo chart meta
        if not _yahoo_in_cooldown():
            try:
                r = self.session.get(
                    f"https://query1.finance.yahoo.com/v8/finance/chart/{ysym}",
                    params={'interval': '1d', 'range': '1d'}, timeout=8)
                if r.status_code == 429:
                    _trigger_yahoo_cooldown()
                elif r.status_code == 200:
                    meta = (r.json().get('chart') or {}).get('result') or [{}]
                    meta = (meta[0] or {}).get('meta') or {}
                    nm = meta.get('shortName') or meta.get('longName')
                    if nm:
                        return str(nm).strip()
            except Exception:
                pass
        # 2) Yahoo search 精确代码
        try:
            for hit in self._search_yahoo_quotes(ysym, limit=6):
                if str(hit.get('code') or '').upper() == ysym and hit.get('name'):
                    return hit['name']
        except Exception:
            pass
        # 3) Nasdaq quote info
        try:
            r = self.session.get(
                f"https://api.nasdaq.com/api/quote/{ysym}/info",
                params={'assetclass': 'stocks'},
                headers={
                    'User-Agent': 'Mozilla/5.0',
                    'Accept': 'application/json',
                    'Origin': 'https://www.nasdaq.com',
                    'Referer': 'https://www.nasdaq.com/',
                },
                timeout=8,
            )
            if r.status_code == 200:
                d = (r.json() or {}).get('data') or {}
                nm = d.get('companyName') or d.get('companyname')
                if nm:
                    return str(nm).strip().replace(' Common Stock', '').strip()
        except Exception:
            pass
        return None

    def lookup_name(self, symbol: str) -> "str | None":
        """统一名称反查：A股走东方财富/新浪，其余走 Yahoo。"""
        sym = symbol.strip()
        if self._is_cn_stock(sym):
            return self.lookup_cn_name(sym)
        return self.lookup_us_name(sym)

    # ================================================================
    #  公司主营业务（多数据源兜底）
    # ================================================================
    def _fetch_em_profile(self, em_code: str) -> "str | None":
        """东方财富 F10 公司概况：优先公司简介(ORG_PROFILE)，其次经营范围(BUSINESS_SCOPE)。"""
        try:
            r = _timed_data_request(self.session, "profile_eastmoney_request", 
                f"https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax?code={em_code}",
                timeout=6,
                headers={'User-Agent': 'Mozilla/5.0',
                         'Referer': 'https://emweb.securities.eastmoney.com/'})
            if r.status_code != 200:
                return None
            d = r.json()
            jb = (d.get('jbzl') or [{}])[0]
            prof = jb.get('ORG_PROFILE') or jb.get('BUSINESS_SCOPE')
            return prof.strip() if prof else None
        except Exception:
            return None

    def _fetch_yahoo_profile(self, ysym: str) -> "str | None":
        try:
            r = _timed_data_request(self.session, "profile_yahoo_request", 
                f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{ysym}",
                params={'modules': 'assetProfile'}, timeout=10)
            if r.status_code == 429:
                _trigger_yahoo_cooldown()
                return None
            if r.status_code != 200:
                return None
            result = r.json().get('quoteSummary', {}).get('result')
            if not result:
                return None
            s = result[0].get('assetProfile', {}).get('longBusinessSummary')
            return s.strip() if s else None
        except Exception:
            return None

    def _nasdaq_headers(self) -> dict:
        return {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                          '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'en-US,en;q=0.9',
            'Origin': 'https://www.nasdaq.com',
            'Referer': 'https://www.nasdaq.com/',
        }

    def _fetch_nasdaq_profile(self, ysym: str) -> "str | None":
        """Nasdaq 公司简介：优先 company-profile，其次 quote/info。"""
        sym = (ysym or '').strip().upper()
        if not sym or sym.startswith('^'):
            return None
        nh = self._nasdaq_headers()
        # 1) 官方 company-profile（描述最完整）
        try:
            r = _timed_data_request(self.session, "profile_nasdaq_company_profile_request", 
                f"https://api.nasdaq.com/api/company/{sym}/company-profile",
                headers=nh, timeout=12)
            if r.status_code == 200:
                data = (r.json() or {}).get('data') or {}
                for key in ('CompanyDescription', 'companyDescription', 'Description'):
                    node = data.get(key)
                    if isinstance(node, dict):
                        val = (node.get('value') or '').strip()
                        if val:
                            return val
                    elif isinstance(node, str) and node.strip():
                        return node.strip()
        except Exception:
            pass
        # 2) quote/info 兜底
        try:
            r = _timed_data_request(self.session, "profile_nasdaq_quote_info_request", 
                f"https://api.nasdaq.com/api/quote/{sym}/info",
                params={'assetclass': 'stocks'}, headers=nh, timeout=12)
            if r.status_code != 200:
                return None
            d = (r.json() or {}).get('data') or {}
            prof = (d.get('summary') or {}).get('profile') or {}
            desc = prof.get('Description') or prof.get('description') or d.get('keyStats', {}).get('Description')
            if isinstance(desc, dict):
                desc = desc.get('value')
            return desc.strip() if desc else None
        except Exception:
            return None

    def _fetch_nasdaq_industry(self, ysym: str) -> "str | None":
        """Nasdaq summary：Industry / Sector，美股个股较稳定。"""
        sym = (ysym or '').strip().upper()
        if not sym or sym.startswith('^'):
            return None
        try:
            r = _timed_data_request(self.session, "industry_nasdaq_summary_request", 
                f"https://api.nasdaq.com/api/quote/{sym}/summary",
                params={'assetclass': 'stocks'},
                headers=self._nasdaq_headers(),
                timeout=12)
            if r.status_code != 200:
                return None
            sd = ((r.json() or {}).get('data') or {}).get('summaryData') or {}
            for key in ('Industry', 'Sector'):
                node = sd.get(key) or {}
                if isinstance(node, dict):
                    val = (node.get('value') or '').strip()
                    if val:
                        return val
                elif isinstance(node, str) and node.strip():
                    return node.strip()
            return None
        except Exception:
            return None

    def fetch_profile(self, symbol: str) -> "str | None":
        """
        获取公司主营业务简介（最简短描述）。多数据源兜底，任一成功即返回：

          A股  ：东方财富 F10(公司简介/经营范围) → Yahoo .SS/.SZ assetProfile(受冷却保护)
          美股/ETF：Nasdaq company-profile / summary → Yahoo assetProfile → 本地映射兜底
          指数  ：Yahoo quoteSummary（无则 None）

        说明：美股行业/简介以 Nasdaq 公开 JSON 为主（相对稳定）；Yahoo 作次选并受冷却保护。
        任何失败均返回 None（前端隐藏该区域）。
        """
        sym = symbol.strip()
        key = sym.upper()
        now = time.time()
        hit = _PROFILE_META_CACHE.get(('biz', key))
        if hit is not None:
            ts = _PROFILE_META_CACHE_TS.get(('biz', key)) or 0
            if now - ts < _PROFILE_META_TTL:
                return hit

        def _cache_biz(val):
            _PROFILE_META_CACHE[('biz', key)] = val
            _PROFILE_META_CACHE_TS[('biz', key)] = time.time()
            return val

        # —— A股：东方财富为主，Yahoo 兜底；本地映射仅作最后兜底 ——
        if self._is_cn_stock(sym):
            code = sym.lower()
            if code[:2] in ('sh', 'sz', 'bj'):
                code = code[2:]
            em_code = ('SH' if code.startswith('6') else 'SZ') + code
            s = self._fetch_em_profile(em_code)
            if s:
                return _cache_biz(s)
            if not _yahoo_in_cooldown():
                y = f"{code}.SS" if code.startswith('6') else f"{code}.SZ"
                s = self._fetch_yahoo_profile(y)
                if s:
                    return _cache_biz(s)
            meta = STOCK_META.get(key) or STOCK_META.get(sym)
            if meta and meta.get('desc'):
                return _cache_biz(meta['desc'])
            return _cache_biz(None)

        # —— 美股/ETF：Nasdaq 公司简介优先（稳定、不依赖 Yahoo 冷却）——
        ysym = sym if sym.startswith('^') else sym.replace('.', '-').upper()
        if not sym.startswith('^'):
            s = self._fetch_nasdaq_profile(ysym)
            if s:
                return _cache_biz(s)
        if not _yahoo_in_cooldown():
            s = self._fetch_yahoo_profile(ysym)
            if s:
                return _cache_biz(s)
        meta = STOCK_META.get(key) or STOCK_META.get(sym)
        if meta and meta.get('desc'):
            return _cache_biz(meta['desc'])
        return _cache_biz(None)

    # ================================================================
    #  行业分类（多数据源兜底）
    # ================================================================
    def _fetch_em_industry(self, em_code: str) -> "str | None":
        """东方财富 F10 证监会行业分类（INDUSTRYCSRC1，如 '制造业-有色金属冶炼和压延加工业'）。"""
        try:
            r = _timed_data_request(self.session, "industry_eastmoney_request", 
                f"https://emweb.securities.eastmoney.com/PC_HSF10/CompanySurvey/PageAjax?code={em_code}",
                timeout=6,
                headers={'User-Agent': 'Mozilla/5.0',
                         'Referer': 'https://emweb.securities.eastmoney.com/'})
            if r.status_code != 200:
                return None
            d = r.json()
            jb = (d.get('jbzl') or [{}])[0]
            ind = jb.get('INDUSTRYCSRC1')
            return ind.strip() if ind else None
        except Exception:
            return None

    def _yahoo_symbol(self, symbol: str) -> str:
        """转为 Yahoo 代码。"""
        s = symbol.strip()
        if self._is_cn_stock(s):
            ns = self._normalize_cn_symbol(s)
            code = ns[2:] if ns[:2] in ('sh', 'sz', 'bj') else ns
            if ns.startswith('sh'):
                return f"{code}.SS"
            if ns.startswith('sz'):
                return f"{code}.SZ"
            if ns.startswith('bj'):
                return f"{code}.BJ"
            return f"{code}.SS"
        return s.upper().replace('.', '-')

    def _parse_yahoo_price_field(self, obj):
        """Yahoo 字段可能是数字或 {raw, fmt}。"""
        if obj is None:
            return None
        if isinstance(obj, dict):
            obj = obj.get("raw", obj.get("fmt"))
        try:
            if obj is None or obj == "N/A":
                return None
            v = float(str(obj).replace(",", "").replace("%", "").strip())
            return v if v > 0 else None
        except Exception:
            return None

    def _fetch_yahoo_target_mean(self, ysym: str):
        """Yahoo analyst target mean; fall back from basic auth to Yahoo's CSRF consent flow."""
        if _yahoo_in_cooldown():
            return None
        ua = self.session.headers.get("User-Agent", "Mozilla/5.0")
        headers = {"User-Agent": ua, "Accept": "application/json, text/plain, */*"}
        crumb = getattr(self, "_yahoo_crumb", None)
        strategy = getattr(self, "_yahoo_auth_strategy", "basic")
        crumb_ts = getattr(self, "_yahoo_crumb_ts", 0)
        try:
            if not crumb or time.time() - crumb_ts >= 30 * 60:
                crumb = None
                # Basic strategy: fc.yahoo.com often returns 404 but sets the A3 cookie.
                try:
                    _timed_data_request(self.session, "yahoo_target_cookie", "https://fc.yahoo.com",
                        headers=headers, timeout=(3.05, 8), allow_redirects=True)
                    basic = _timed_data_request(self.session, "yahoo_target_crumb",
                        "https://query1.finance.yahoo.com/v1/test/getcrumb",
                        headers=headers, timeout=(3.05, 8), allow_redirects=True)
                    if basic.status_code == 200:
                        candidate = (basic.text or "").strip()
                        if candidate and "<html" not in candidate.lower() and len(candidate) <= 256:
                            crumb, strategy = candidate, "basic"
                except requests.RequestException:
                    pass

                # CSRF strategy: complete Yahoo's consent form, then use query2's crumb.
                if not crumb:
                    consent_headers = {"User-Agent": ua,
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
                    consent = _timed_data_request(self.session, "yahoo_target_consent",
                        "https://guce.yahoo.com/consent", headers=consent_headers,
                        timeout=(3.05, 10), allow_redirects=True)
                    if consent.status_code != 200:
                        if consent.status_code in (401, 403, 429):
                            _trigger_yahoo_cooldown()
                        return None
                    parser = _YahooConsentInputParser()
                    parser.feed(consent.text or "")
                    csrf_token = parser.fields.get("csrfToken")
                    session_id = parser.fields.get("sessionId")
                    if not csrf_token or not session_id:
                        _trigger_yahoo_cooldown()
                        return None
                    consent_data = {"agree": ["agree", "agree"], "consentUUID": "default",
                        "sessionId": session_id, "csrfToken": csrf_token,
                        "originalDoneUrl": "https://finance.yahoo.com/", "namespace": "yahoo"}
                    post_started = time.perf_counter()
                    try:
                        posted = self.session.post("https://consent.yahoo.com/v2/collectConsent",
                            params={"sessionId": session_id}, data=consent_data,
                            headers={**consent_headers, "Referer": consent.url},
                            timeout=(3.05, 10), allow_redirects=True)
                        _log_data_stage("yahoo_target_consent_post", post_started,
                            outcome="ok" if posted.status_code < 400 else f"http_{posted.status_code}")
                        if posted.status_code >= 400:
                            _trigger_yahoo_cooldown()
                            return None
                    except Exception as exc:
                        _log_data_stage("yahoo_target_consent_post", post_started,
                            outcome=f"error_{type(exc).__name__}")
                        return None
                    _timed_data_request(self.session, "yahoo_target_consent_copy",
                        "https://guce.yahoo.com/copyConsent", params=consent_data,
                        headers=consent_headers, timeout=(3.05, 10), allow_redirects=True)
                    csrf = _timed_data_request(self.session, "yahoo_target_crumb_csrf",
                        "https://query2.finance.yahoo.com/v1/test/getcrumb",
                        headers=headers, timeout=(3.05, 8), allow_redirects=True)
                    if csrf.status_code != 200:
                        if csrf.status_code in (401, 403, 429):
                            _trigger_yahoo_cooldown()
                        return None
                    candidate = (csrf.text or "").strip()
                    if not candidate or "<html" in candidate.lower() or len(candidate) > 256:
                        _trigger_yahoo_cooldown()
                        return None
                    crumb, strategy = candidate, "csrf"
                self._yahoo_crumb = crumb
                self._yahoo_crumb_ts = time.time()
                self._yahoo_auth_strategy = strategy

            domain = "query2.finance.yahoo.com" if strategy == "csrf" else "query1.finance.yahoo.com"
            response = _timed_data_request(self.session, "yahoo_target_request",
                f"https://{domain}/v10/finance/quoteSummary/{ysym}",
                params={"modules": "financialData", "crumb": crumb}, headers=headers,
                timeout=(3.05, 10), allow_redirects=True)
            if response.status_code in (401, 403, 406, 429):
                _trigger_yahoo_cooldown()
                return None
            if response.status_code != 200:
                return None
            payload = response.json() or {}
            result = (payload.get("quoteSummary") or {}).get("result")
            if not result:
                return None
            fd = (result[0] or {}).get("financialData") or {}
            return self._parse_yahoo_price_field(fd.get("targetMeanPrice"))
        except Exception:
            return None

    def _fetch_em_target_mean(self, symbol: str):
        """按近90天研报计算A股机构去重目标价均值；字段/机构/日期不完整时不猜值。"""
        try:
            raw = (symbol or "").strip()
            if not raw:
                return None
            normalized = self._normalize_cn_symbol(raw) if not raw.isdigit() else raw
            code = normalized[2:] if normalized[:2] in ("sh", "sz", "bj") else normalized
            if not (code.isdigit() and len(code) == 6):
                return None

            # reportapi 返回逐篇研报；只使用明确的单篇目标价 indvObjectivePrice。
            # 不再把目标价区间上下限、含义不明的字段或 F10 混合字段当作机构均价。
            today = datetime.now().date()
            begin = (today - timedelta(days=90)).strftime("%Y-%m-%d")
            end = today.strftime("%Y-%m-%d")
            response = self.session.get(
                "https://reportapi.eastmoney.com/report/list",
                params={
                    "industry": "*",
                    "rating": "",
                    "pageSize": "100",
                    "beginTime": begin,
                    "endTime": end,
                    "pageNo": "1",
                    "qType": "0",
                    "code": code,
                    "orgCode": "",
                    "author": "",
                },
                headers={
                    "Referer": "https://data.eastmoney.com/",
                    "User-Agent": _rotate_ua(),
                    "Accept": "application/json, text/plain, */*",
                },
                timeout=10,
            )
            if response.status_code != 200:
                return None
            payload = response.json() or {}
            rows = payload.get("data") or []
            if not isinstance(rows, list):
                return None

            # 同一研究机构只保留最近一篇含有效目标价的研报，避免重复报告放大权重。
            latest_by_org = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                org = str(row.get("orgSName") or "").strip()
                published = pd.to_datetime(row.get("publishDate"), errors="coerce")
                if not org or pd.isna(published):
                    continue
                report_day = published.date()
                if report_day > today or (today - report_day).days > 90:
                    continue

                raw_price = row.get("indvObjectivePrice")
                if raw_price is None:
                    continue
                try:
                    # 只接受单一数值；拒绝“12-15”等区间、评级文本和其他混合字符串。
                    text_price = str(raw_price).replace(",", "").replace("¥", "").replace("￥", "").strip()
                    if not re.fullmatch(r"\d+(?:\.\d+)?", text_price):
                        continue
                    price = float(text_price)
                except (TypeError, ValueError, OverflowError):
                    continue
                if not np.isfinite(price) or price <= 0:
                    continue

                org_key = re.sub(r"\s+", "", org).casefold()
                previous = latest_by_org.get(org_key)
                if previous is None or report_day > previous[0]:
                    latest_by_org[org_key] = (report_day, price)

            # 至少两家独立机构才称为“机构均值”；单家研报不冒充一致预期。
            prices = [item[1] for item in latest_by_org.values()]
            if len(prices) < 2:
                return None
            return _trimmed_mean(prices)
        except Exception:
            return None

    def _fetch_nasdaq_target_mean(self, symbol: str):
        """Nasdaq 当前分析师一致目标价；上游不可达时快速熔断。"""
        global _NASDAQ_COOLDOWN_UNTIL
        if time.time() < _NASDAQ_COOLDOWN_UNTIL:
            return None
        try:
            sym = symbol.strip().upper().replace('.', '-')
            if not sym or sym.startswith('^'):
                return None
            r = _timed_data_request(
                self.session, "nasdaq_target_request",
                f"https://api.nasdaq.com/api/analyst/{sym}/targetprice",
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "Accept": "application/json, text/plain, */*",
                    "Origin": "https://www.nasdaq.com",
                    "Referer": f"https://www.nasdaq.com/market-activity/stocks/{sym.lower()}/analyst-target-price",
                },
                timeout=(3.05, 5),
            )
            if r.status_code in (403, 429, 500, 502, 503, 504):
                _NASDAQ_COOLDOWN_UNTIL = time.time() + _NASDAQ_COOLDOWN_SEC
                return None
            if r.status_code != 200:
                return None
            data = (r.json() or {}).get("data") or {}
            overview = data.get("consensusOverview") or {}
            # 只接受当前 consensusOverview.priceTarget；不回退历史序列。
            pt = overview.get("priceTarget")
            if pt is None:
                return None
            v = float(pt)
            return v if np.isfinite(v) and v > 0 else None
        except requests.exceptions.Timeout:
            # 单次慢响应不应让所有美股代码整整 10 分钟失去 Nasdaq；
            # 短暂冷却可避免请求风暴，同时允许稍后自动恢复。
            # A full read timeout indicates the endpoint is not reachable from
            # this egress path; use Yahoo fallback and avoid repeating a slow probe.
            _NASDAQ_COOLDOWN_UNTIL = time.time() + _NASDAQ_COOLDOWN_SEC
            return None
        except Exception:
            return None


    def _is_fund_like(self, symbol: str) -> bool:
        """判断是否为基金/ETF（无分析师目标价，改用 NAV/IOPV 作合理价）。"""
        s = (symbol or "").strip()
        if not s:
            return False
        if self._is_index(s):
            return False
        su = s.upper()
        meta = STOCK_META.get(su) or STOCK_META.get(s) or {}
        ind = str(meta.get("industry") or "")
        desc = str(meta.get("desc") or "")
        if "指数" in ind and "ETF" not in ind:
            return False
        if any(k in ind or k in desc for k in ("ETF", "基金", "FOF", "LOF", "QDII", "封闭式", "CEF", "创投")):
            return True
        # A 股场内基金常见代码段
        if s.isdigit() and len(s) == 6:
            # 15/16/18 深市 ETF/LOF；50/51/56/58 沪市 ETF/基金；与部分债券/货币基金
            if s.startswith(("15", "16", "18", "50", "51", "52", "56", "58")):
                return True
        # 美股常见被动 ETF 后缀/名单（轻量启发式；未知字母代码不强制）
        us_etf_hints = {
            "SPY", "QQQ", "IWM", "DIA", "GLD", "SLV", "USO", "UNG", "TLT", "HYG",
            "EEM", "EFA", "VTI", "VOO", "VEA", "VWO", "SMH", "XLF", "XLE", "XLK",
            "ARKK", "TQQQ", "SQQQ", "JEPI", "VGT",
        }
        if su in us_etf_hints:
            return True
        name = (
            self.US_STOCKS.get(su)
            or self.CN_STOCKS.get(s)
            or self.CN_STOCKS.get(su)
            or ""
        )
        if any(k in str(name) for k in ("ETF", "基金", "LOF", "FOF")):
            return True
        return False

    def _fetch_cn_fund_nav(self, symbol: str):
        """A 股基金/ETF 最新单位净值（DWJZ / 新浪 f_ 接口）。"""
        try:
            s = symbol.strip()
            code = s
            if not s.isdigit():
                ns = self._normalize_cn_symbol(s)
                code = ns[2:] if len(ns) > 2 and ns[:2] in ("sh", "sz", "bj") else ns
            if not (str(code).isdigit() and len(str(code)) == 6):
                return None
            code = str(code)
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Referer": "https://finance.sina.com.cn",
            }
            # 1) 新浪 f_ 实时/最新净值（轻量）
            try:
                r = self.session.get(
                    f"https://hq.sinajs.cn/list=f_{code}",
                    headers=headers,
                    timeout=8,
                )
                if r.status_code == 200 and "=" in r.text:
                    body = r.text.split("=", 1)[-1].strip().strip(";").strip('"')
                    parts = body.split(",")
                    # name, 单位净值, 累计净值, ...
                    if len(parts) >= 2:
                        v = float(parts[1])
                        if v > 0:
                            return v
            except Exception:
                pass
            # 2) 东财历史净值最新一条
            try:
                r2 = self.session.get(
                    "https://api.fund.eastmoney.com/f10/lsjz",
                    params={"fundCode": code, "pageIndex": 1, "pageSize": 1},
                    headers={
                        "User-Agent": headers["User-Agent"],
                        "Referer": "https://fund.eastmoney.com/",
                    },
                    timeout=10,
                )
                if r2.status_code == 200:
                    lst = ((r2.json() or {}).get("Data") or {}).get("LSJZList") or []
                    if lst:
                        v = float(lst[0].get("DWJZ"))
                        if v > 0:
                            return v
            except Exception:
                pass
            return None
        except Exception:
            return None

    def _fetch_us_fund_nav(self, symbol: str):
        """美股 ETF/基金 NAV（Yahoo defaultKeyStatistics.navPrice 等，best-effort）。"""
        if _yahoo_in_cooldown():
            return None
        ysym = self._yahoo_symbol(symbol)
        headers = {
            "User-Agent": _rotate_ua() if "_rotate_ua" in dir() else "Mozilla/5.0",
            "Accept": "application/json",
        }
        try:
            headers["User-Agent"] = _rotate_ua()
        except Exception:
            pass
        for domain in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
            try:
                r = self.session.get(
                    f"https://{domain}/v10/finance/quoteSummary/{ysym}",
                    params={"modules": "defaultKeyStatistics,price,summaryDetail"},
                    headers=headers,
                    timeout=12,
                )
                if r.status_code == 429:
                    _trigger_yahoo_cooldown()
                    return None
                if r.status_code != 200:
                    continue
                result = (r.json().get("quoteSummary") or {}).get("result") or []
                if not result:
                    continue
                row = result[0] or {}
                dks = row.get("defaultKeyStatistics") or {}
                for key in ("navPrice", "navAmount", "bookValue"):
                    v = self._parse_yahoo_price_field(dks.get(key)) if hasattr(self, "_parse_yahoo_price_field") else None
                    if v is None:
                        raw = dks.get(key)
                        if isinstance(raw, dict):
                            raw = raw.get("raw")
                        try:
                            v = float(raw) if raw is not None else None
                        except Exception:
                            v = None
                    if v is not None and v > 0:
                        return v
            except Exception:
                continue
        return None

    def fetch_fund_nav(self, symbol: str):
        """基金/ETF 最新净值（合理价基准）。成功缓存 2h。"""
        global _FUND_NAV_CACHE
        sym = (symbol or "").strip()
        if not sym:
            return None
        key = sym.upper()
        now = time.time()
        hit = _FUND_NAV_CACHE.get(key)
        if hit and now - hit[0] < _FUND_NAV_CACHE_TTL:
            return hit[1]
        nav = None
        try:
            if self._is_cn_stock(sym) or (sym.isdigit() and len(sym) == 6):
                nav = self._fetch_cn_fund_nav(sym)
            else:
                nav = self._fetch_us_fund_nav(sym)
        except Exception:
            nav = None
        _FUND_NAV_CACHE[key] = (now, nav)
        return nav

    def fetch_listing_price(self, symbol: str):
        """新上市/无分析师覆盖时的兜底参考价：取可查到的首根日 K 收盘价（近似上市定价）。"""
        sym = (symbol or "").strip()
        if not sym or self._is_index(sym):
            return None
        try:
            ysym = self._yahoo_symbol(sym) if hasattr(self, "_yahoo_symbol") else sym
            if not self._is_cn_stock(sym) and not _yahoo_in_cooldown():
                headers = {"User-Agent": _rotate_ua(), "Accept": "application/json"}
                for domain in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
                    try:
                        r = self.session.get(
                            f"https://{domain}/v8/finance/chart/{ysym}",
                            params={"range": "max", "interval": "1d"},
                            headers=headers,
                            timeout=12,
                        )
                        if r.status_code == 429:
                            _trigger_yahoo_cooldown()
                            break
                        if r.status_code != 200:
                            continue
                        result = (r.json().get("chart") or {}).get("result") or []
                        if not result:
                            continue
                        res = result[0]
                        closes = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
                        for c in closes:
                            if c is not None:
                                v = float(c)
                                if v > 0:
                                    return v
                    except Exception:
                        continue
            df = self.fetch(sym, days=400)
            if df is not None and len(df) > 0:
                v = float(df.iloc[0]["close"])
                if v > 0:
                    return v
        except Exception:
            return None
        return None

    def fetch_convertible_bond_reference(self, symbol: str):
        """免费东财可转债行情：以转股价值为锚，叠加保守的中性溢价假设。
        仅在可转债代码命中且转股价值有效时返回；不回退到股票分析师目标价。
        """
        code = str(symbol or "").strip()
        if not (code.isdigit() and len(code) == 6 and
                code.startswith(("110", "111", "113", "118", "123", "125", "126", "127", "128"))):
            return None
        cache_key = "CB_REF:" + code
        now = time.time()
        hit = _ANALYST_CACHE.get(cache_key)
        if hit and now - hit[0] < 15 * 60:
            return hit[1]
        quote_columns = (
            "f2~01~CONVERT_STOCK_CODE~CONVERT_STOCK_PRICE,"
            "f235~10~SECURITY_CODE~TRANSFER_PRICE,"
            "f236~10~SECURITY_CODE~TRANSFER_VALUE,"
            "f2~10~SECURITY_CODE~CURRENT_BOND_PRICE,"
            "f237~10~SECURITY_CODE~TRANSFER_PREMIUM_RATIO,"
            "f239~10~SECURITY_CODE~RESALE_TRIG_PRICE,"
            "f240~10~SECURITY_CODE~REDEEM_TRIG_PRICE"
        )
        try:
            response = self.session.get(
                "https://datacenter-web.eastmoney.com/api/data/v1/get",
                params={
                    "reportName": "RPT_BOND_CB_LIST",
                    "columns": "ALL",
                    "quoteColumns": quote_columns,
                    "quoteType": "0",
                    "source": "WEB",
                    "client": "WEB",
                    "filter": f'(SECURITY_CODE="{code}")',
                    "pageSize": "1",
                    "pageNumber": "1",
                },
                timeout=5,
                headers={"Referer": "https://data.eastmoney.com/kzz/default.html"},
            )
            response.raise_for_status()
            payload = response.json()
            rows = ((payload.get("result") or {}).get("data")) or []
            if not rows:
                return None
            row = rows[0]
            conversion_value = float(row.get("TRANSFER_VALUE") or 0)
            conversion_price = float(row.get("TRANSFER_PRICE") or 0)
            if conversion_value <= 0 or conversion_price <= 0:
                return None
            # 中性估值暂取 1.6% 转股溢价；合理区间按 0%–3.3% 展示口径定义。
            # 这是透明的估值假设，不是行情源直接给出的目标价。
            target = round(conversion_value * 1.016, 2)
            _ANALYST_CACHE[cache_key] = (now, target)
            return target
        except Exception:
            return None

    def fetch_analyst_mean_target(self, symbol: str):

        """
        指数：不计算参考价（返回 None）。
        个股：只返回当前分析师目标均价；无可靠覆盖时返回 None，不使用上市首日价冒充目标价。
        基金/ETF：最新 NAV/IOPV；无 NAV 时仍允许上市首日价兜底。
        成功缓存 6h；失败短缓存 20min。
        """
        global _ANALYST_CACHE
        sym = (symbol or "").strip()
        if not sym:
            return None
        key = sym.upper()
        now = time.time()
        hit = _ANALYST_CACHE.get(key)
        if hit:
            ts, val = hit[0], hit[1]
            ttl = _ANALYST_CACHE_TTL if val is not None else 20 * 60
            if now - ts < ttl:
                return val

        mean = None
        try:
            # 指数：无「分析师合理价」概念，避免 000001 被误当成个股取 ~14 元目标价
            if self._is_index(sym):
                mean = None
            elif self._is_fund_like(sym):
                # 基金/ETF：优先 NAV；取不到时用上市首日价兜底（部分封闭式/私募份额）
                mean = self.fetch_fund_nav(sym)
                if mean is None:
                    mean = self.fetch_listing_price(sym)
            else:
                if self._is_cn_stock(sym):
                    mean = self._fetch_em_target_mean(sym)
                    if mean is None:
                        ysym = self._yahoo_symbol(sym)
                        mean = self._fetch_yahoo_target_mean(ysym)
                else:
                    mean = self._fetch_nasdaq_target_mean(sym)
                    if mean is None:
                        ysym = self._yahoo_symbol(sym)
                        mean = self._fetch_yahoo_target_mean(ysym)
                if mean is None and str(sym).isdigit() and str(sym).startswith(
                    ("15", "16", "18", "50", "51", "52", "56", "58")
                ):
                    mean = self.fetch_fund_nav(sym)
                # 个股没有可靠的当前分析师目标价时返回 None。
                # 禁止用上市首日收盘价填充 analyst_target，避免被误读为分析师参考价。
        except Exception:
            mean = None

        _ANALYST_CACHE[key] = (now, mean)
        return mean

    def _fetch_yahoo_industry(self, ysym: str) -> "str | None":
        """Yahoo assetProfile 的 sector / industry（本机可用，沙箱常限流）。"""
        if _yahoo_in_cooldown():
            return None
        try:
            r = _timed_data_request(self.session, "industry_yahoo_request", 
                f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{ysym}",
                params={'modules': 'assetProfile'}, timeout=10)
            if r.status_code == 429:
                _trigger_yahoo_cooldown()
                return None
            if r.status_code != 200:
                return None
            result = r.json().get('quoteSummary', {}).get('result')
            if not result:
                return None
            ap = result[0].get('assetProfile', {})
            # industry 更细；sector 作兜底
            s = ap.get('industry') or ap.get('sector')
            return s.strip() if s else None
        except Exception:
            return None

    def fetch_industry(self, symbol: str) -> "str | None":
        """
        获取行业分类（最简短标签）。多数据源兜底，任一成功即返回：

          A股  ：东方财富 F10 → Yahoo → 本地映射兜底
          美股/ETF：Nasdaq quote/summary（Industry/Sector）→ Yahoo → 本地映射兜底

        说明：优先接口自动拉取，本地映射仅在外源失败时兜底。
        """
        sym = symbol.strip()
        key = sym.upper()
        now = time.time()
        hit = _PROFILE_META_CACHE.get(('ind', key))
        if hit is not None:
            ts = _PROFILE_META_CACHE_TS.get(('ind', key)) or 0
            if now - ts < _PROFILE_META_TTL:
                return hit
        out = None
        # 1) A股：东方财富 → Yahoo → 本地映射兜底
        if self._is_cn_stock(sym):
            code = sym.lower()
            if code[:2] in ('sh', 'sz', 'bj'):
                code = code[2:]
            em_code = ('SH' if code.startswith('6') else 'SZ') + code
            out = self._fetch_em_industry(em_code)
            if not out:
                ysym = f"{code}.SS" if code.startswith('6') else f"{code}.SZ"
                out = self._fetch_yahoo_industry(ysym)
        else:
            # 2) 美股/ETF：Nasdaq summary（Industry/Sector）优先，再 Yahoo
            ysym = sym if sym.startswith('^') else sym.replace('.', '-').upper()
            if not sym.startswith('^'):
                out = self._fetch_nasdaq_industry(ysym)
            if not out and not _yahoo_in_cooldown():
                out = self._fetch_yahoo_industry(ysym)
        # 3) 本地映射仅兜底（新股/外源失败时）
        if not out:
            meta = STOCK_META.get(key) or STOCK_META.get(sym)
            if meta and meta.get('industry'):
                out = meta['industry']
        _PROFILE_META_CACHE[('ind', key)] = out
        _PROFILE_META_CACHE_TS[('ind', key)] = now
        return out


# ================================================================
#  测试
# ================================================================
if __name__ == "__main__":
    fetcher = DataFetcher()

    print("=== 搜索测试 ===")
    for r in fetcher.search('茅台'):
        print(f"  {r['code']:10s} {r['name']:10s} {r['market']}")
    for r in fetcher.search('AAPL'):
        print(f"  {r['code']:10s} {r['name']:10s} {r['market']}")

    print("\n=== 美股 AAPL ===")
    df = fetcher.fetch('AAPL', 300)
    print(f"rows={len(df)}, last={df.iloc[-1]['date'].strftime('%Y-%m-%d')} close={df.iloc[-1]['close']:.2f}")

    print("\n=== A股 600519 贵州茅台 ===")
    df2 = fetcher.fetch('600519', 300)
    print(f"rows={len(df2)}, last={df2.iloc[-1]['date'].strftime('%Y-%m-%d')} close={df2.iloc[-1]['close']:.2f}")

    print("\n=== 指数 ^GSPC 标普500 ===")
    df3 = fetcher.fetch('^GSPC', 300)
    print(f"rows={len(df3)}, last={df3.iloc[-1]['date'].strftime('%Y-%m-%d')} close={df3.iloc[-1]['close']:.2f}")