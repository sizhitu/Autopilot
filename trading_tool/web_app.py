"""
藤本茂融合策略 - Web API 后端（前后端分离版）
============================================
FastAPI 纯 API 服务，前端部署在 Cloudflare Pages，后端部署在 Render。
新增能力：
  - 用户注册 / 邮箱验证 / 登录（sqlite 存储，SMTP 发验证码）
  - 按用户的自选看板（增删，sqlite 持久化）
  - 每日粒度行情落库（daily_data），支持实时失败时回退到本地存储
  - CORS，允许 Pages 前端跨域调用

原有分析能力（analyze / quote / backtest / search / ladder / profile）保留。
"""

import sys
import os
import io
import json
import math
import re
import time
import logging
import threading
import asyncio
import secrets
from concurrent.futures import Future
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
from typing import Optional


import warnings
# 抑制 supabase/httpx 在新版 SDK 中的弃用噪声（不影响功能）
warnings.filterwarnings("ignore", message=r".*timeout.*deprecated.*", category=DeprecationWarning)
warnings.filterwarnings("ignore", message=r".*verify.*deprecated.*", category=DeprecationWarning)
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"supabase.*")
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"postgrest.*")
warnings.filterwarnings("ignore", category=DeprecationWarning, module=r"httpx.*")

from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Query, Header, Depends, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# 导入策略引擎和数据源
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from strategy_engine import FujimotoStrategy, generate_sample_data, SignalType, TrendType
from data_fetcher import DataFetcher, invalidate_kline_cache, set_profile_trace_id, reset_profile_trace_id
from backtest import Backtester, result_to_dict as bt_to_dict
import ai_client
from watchlist import (
    get_watchlist_status, get_user_watchlist_symbols,
    add_user_watchlist, remove_user_watchlist,
    invalidate_user_cache,
    _detect_high_low, _calc_valuation, STOCK_ROLE, DEFAULT_ROLE,
)
from nine_turn import calc_nine_turn_display
import db
import auth


# 免费体验固定真实行情代码（与 /api/watchlist/free-preview 一致）
FREE_PREVIEW_SYMBOLS = frozenset({"AAPL", "TSLA"})


def _norm_sym(symbol: str) -> str:
    return str(symbol or "").strip().upper().replace(".US", "").replace(".SS", "").replace(".SZ", "")


def _is_free_preview_symbol(symbol: str) -> bool:
    return _norm_sym(symbol) in FREE_PREVIEW_SYMBOLS


def _require_pro(authorization: Optional[str] = None):

    """核心功能门禁：BILLING_REQUIRED 时必须登录且为 pro/lifetime/admin。"""
    try:
        auth.ensure_entitled_from_header(authorization)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=402, detail="需要订阅后使用此功能") from e

import mailer
import daily_store
import user_store
import waffo_client
import ticket_store
import settings_store
import supabase_client
import symbols
import watchlist_store
import cache
import analysis_store
import ratelimit
import reports
import volume_convergence
import volume_profile

def _log_api_stage(component: str, stage: str, started: float, outcome: str = "ok", rows: int = None, trace_id: str = None):
    """Opt-in, privacy-safe stage timing; never logs symbols, URLs, or user data."""
    if (os.getenv("API_PERF_LOGGING") or "").strip().lower() not in ("1", "true", "yes", "on"):
        return
    duration_ms = (time.perf_counter() - started) * 1000
    suffix = f" rows={int(rows)}" if rows is not None else ""
    if trace_id:
        suffix += f" trace_id={trace_id}"
    print(
        f"api_stage component={component} stage={stage} outcome={outcome} "
        f"duration_ms={duration_ms:.2f}{suffix}",
        flush=True,
    )


def _safe_volume_convergence(df):
    """量能收敛失败时不阻断行情接口。"""
    try:
        return volume_convergence.compute_volume_convergence(df)
    except Exception as e:
        return {
            "daily": {"timeframe": "D", "label": "日线", "status": "计算失败", "converging": False,
                      "summary": str(e)[:120], "vols": [], "upper_line": [], "lower_line": []},
            "weekly": {"timeframe": "W", "label": "周线", "status": "计算失败", "converging": False,
                       "summary": "", "vols": [], "upper_line": [], "lower_line": []},
            "monthly": {"timeframe": "M", "label": "月线", "status": "计算失败", "converging": False,
                        "summary": "", "vols": [], "upper_line": [], "lower_line": []},
            "overall": "量能收敛计算暂时不可用",
        }


app = FastAPI(title="藤本茂融合策略 Web 工具 API", version="3.0")
fetcher = DataFetcher()


def _is_api_debug() -> bool:
    return (os.getenv("API_DEBUG") or os.getenv("DEBUG") or "").strip().lower() in ("1", "true", "yes", "on")


def _log_exc(context: str, exc: BaseException) -> None:
    try:
        import logging
        logging.getLogger("autopilot").exception("%s: %s", context, exc)
    except Exception:
        pass


def _client_http_error(status: int, public_msg: str, exc: BaseException = None) -> HTTPException:
    """对客户端返回简短错误；完整异常仅写日志。API_DEBUG=1 时附带异常摘要。"""
    if exc is not None:
        _log_exc(public_msg, exc)
        if _is_api_debug():
            return HTTPException(status, f"{public_msg}: {type(exc).__name__}: {str(exc)[:200]}")
    return HTTPException(status, public_msg)


# ----------------------------------------------------------------------
#  CORS：允许 Cloudflare Pages 前端跨域调用。
#  通过 CORS_ORIGINS 环境变量配置（逗号分隔），默认放行所有来源。
# ----------------------------------------------------------------------
_cors_origins = os.getenv("CORS_ORIGINS", "*")
if _cors_origins.strip() == "*":
    allow_origins = ["*"]
else:
    # 始终保留本站正式域名和 Cloudflare Pages 默认域名，避免 Render
    # 控制台中的旧 CORS_ORIGINS 覆盖 render.yaml 后导致前端被拒绝。
    required_origins = {
        "https://www.timebricks.bid",
        "https://timebricks.bid",
        "https://autopilot.pages.dev",
    }
    configured_origins = {
        origin.strip().rstrip("/")
        for origin in _cors_origins.split(",")
        if origin.strip()
    }
    allow_origins = sorted(configured_origins | required_origins)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept", "X-Requested-With"],
)


@app.middleware("http")
async def api_performance_metrics(request: Request, call_next):
    """可选 API 请求耗时日志；不记录查询参数、请求头、用户标识或请求体。"""
    enabled = (os.getenv("API_PERF_LOGGING") or "").strip().lower() in ("1", "true", "yes", "on")
    if not enabled:
        return await call_next(request)

    started = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        route = request.scope.get("route")
        route_template = getattr(route, "path", "unmatched")
        duration_ms = (time.perf_counter() - started) * 1000
        # Print directly to stdout: Render captures stdout, while the root
        # Python logger may filter INFO messages before they reach its handlers.
        print(
            "api_request method=%s route=%s status=%s duration_ms=%.2f"
            % (request.method, route_template, status_code, duration_ms),
            flush=True,
        )


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """安全响应头：不引入 Google/国外验证码，不阻断国内网络。"""
    response = await call_next(request)
    # 防点击劫持
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    # 权限收敛（相机/麦克风等默认禁用）
    response.headers.setdefault(
        "Permissions-Policy",
        "camera=(), microphone=(), geolocation=(), payment=()",
    )
    # 温和 CSP：允许本站、Supabase、内联脚本（现有前端依赖），禁止随意嵌套
    # 不强制 upgrade-insecure；不引入 reCAPTCHA / 谷歌域名
    csp = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.jsdelivr.net https://*.supabase.co; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob: https:; "
        "font-src 'self' data:; "
        "connect-src 'self' https: wss:; "
        "frame-ancestors 'self'; "
        "base-uri 'self'; "
        "form-action 'self' https:"
    )
    response.headers.setdefault("Content-Security-Policy", csp)
    return response


# 服务启动：初始化数据库
@app.on_event("startup")
def _on_startup():
    db.init_db()


# ================================================================
#  辅助：策略结果转 JSON
# ================================================================
def _to_jsonable(v):
    """递归将 numpy 类型转为原生 Python 类型"""
    if isinstance(v, (np.bool_, bool)):
        return bool(v)
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating,)):
        return float(v)
    if isinstance(v, dict):
        return {str(k): _to_jsonable(val) for k, val in v.items()}
    if isinstance(v, (list, tuple)):
        return [_to_jsonable(x) for x in v]
    return v


def result_to_dict(result) -> dict:
    """将 StrategyResult 转为可 JSON 序列化的字典"""
    d = {
        "trend": result.trend.value,
        "trend_label": getattr(result, "trend_label", result.trend.value),
        "signal": result.signal.value,
        "action": result.action,
        "position_pct": round(result.position_pct * 100, 2),
        "entry_price": round(result.entry_price, 2) if result.entry_price else None,
        "stop_loss": round(result.stop_loss, 2) if result.stop_loss else None,
        "target_prices": [round(float(t), 2) for t in result.target_prices],
        "indicators": [
            {
                "name": ind.name,
                "value": round(float(ind.value), 4),
                "signal": ind.signal,
                "detail": ind.detail
            } for ind in result.indicators
        ],
        "fib_bearish_levels": [
            {
                "level": float(fl.level),
                "price": round(float(fl.price), 2),
                "tested": bool(fl.tested),
                "reacted": bool(fl.reacted),
                "reaction_signal": fl.reaction_signal,
                "signal_date": getattr(fl, "signal_date", None)
            } for fl in result.chart_data.get("fib_bearish_levels", [])
        ],
        "fib_signal_history": result.chart_data.get("fib_signal_history", []),
        "fib_levels": [
            {
                "level": float(fl.level),
                "price": round(float(fl.price), 2),
                "tested": bool(fl.tested),
                "reacted": bool(fl.reacted),
                "reaction_signal": fl.reaction_signal,
                "signal_date": getattr(fl, "signal_date", None)
            } for fl in result.fib_levels
        ],
        "layers": _to_jsonable(result.layers_consistent),
        "risk_warning": result.risk_warning,
        "chart_data": {
            "swing_high": round(float(result.chart_data.get("swing_high", 0)), 2),
            "swing_low": round(float(result.chart_data.get("swing_low", 0)), 2),
            "target_prices": [round(float(t), 2) for t in result.chart_data.get("target_prices", [])],
            "fib_levels": [
                {"level": float(fl.level), "price": round(float(fl.price), 2),
                 "reacted": bool(fl.reacted)}
                for fl in result.fib_levels
            ],
            "fib_bearish_levels": [
                {"level": float(fl.level), "price": round(float(fl.price), 2),
                 "tested": bool(fl.tested), "reacted": bool(fl.reacted),
                 "reaction_signal": fl.reaction_signal,
                 "signal_date": getattr(fl, "signal_date", None)}
                for fl in result.chart_data.get("fib_bearish_levels", [])
            ],
            "vwma": round(float(result.chart_data.get("vwma")), 2) if result.chart_data.get("vwma") else None,
            "volume_price_divergence": _to_jsonable(
                result.chart_data.get("volume_price_divergence") or {}
            ),
            "volume_convergence_timing": _to_jsonable(
                result.chart_data.get("volume_convergence_timing") or {}
            ),
            "price_triangle": _to_jsonable(
                result.chart_data.get("price_triangle") or {}
            ),
        },
        "volume_price_divergence": _to_jsonable(
            result.chart_data.get("volume_price_divergence") or {}
        ),
        "price_triangle": _to_jsonable(
            result.chart_data.get("price_triangle") or {}
        ),
    }
    return d


CHART_BARS = 300  # 全站分析、行情图和筹码峰统一使用的日线窗口


_TRIM_STARTED = False

def _schedule_idle_trim():
    """空闲时在后台线程偶发裁剪缓存，不占用健康检查。"""
    global _TRIM_STARTED
    if _TRIM_STARTED:
        return
    _TRIM_STARTED = True
    import threading
    def _loop():
        import time as _t
        while True:
            try:
                _t.sleep(180)
                from watchlist import maybe_trim_caches
                maybe_trim_caches()
            except Exception:
                pass
    try:
        threading.Thread(target=_loop, daemon=True, name="idle-trim").start()
    except Exception:
        pass


def _run_heavy(fn, *args, **kwargs):

    """限制同时进行的行情/策略重计算，降低 Render 免费实例 OOM 重启概率。"""
    import threading
    import gc
    try:
        from watchlist import _HEAVY_SEM
    except Exception:
        _HEAVY_SEM = getattr(_run_heavy, "_sem", None)
        if _HEAVY_SEM is None:
            _run_heavy._sem = threading.Semaphore(2)
            _HEAVY_SEM = _run_heavy._sem
    _HEAVY_SEM.acquire()
    try:
        return fn(*args, **kwargs)
    finally:
        try:
            gc.collect()
        except Exception:
            pass
        try:
            _HEAVY_SEM.release()
        except Exception:
            pass


# Keep CPU-heavy quote strategy analysis off the event loop while preserving
# the previous single-analysis-at-a-time behavior for this stage.
_QUOTE_STRATEGY_ANALYSIS_SEM = threading.Semaphore(1)


def _run_quote_strategy_analysis(strategy, df, scheduled_at: float):
    _QUOTE_STRATEGY_ANALYSIS_SEM.acquire()
    try:
        _log_api_stage("quote", "strategy_worker_wait", scheduled_at)
        return strategy.analyze(df)
    finally:
        _QUOTE_STRATEGY_ANALYSIS_SEM.release()


def _quote_payload_is_fresh(payload: dict, symbol: str = "") -> bool:
    """完整分析缓存也必须通过最后一根日线日期校验，不能只看K线数量。"""
    try:
        from data_fetcher import quote_cache_is_fresh
        meta = payload.get("meta") or {}
        return quote_cache_is_fresh(meta.get("end_date"), symbol or payload.get("symbol"))
    except Exception:
        return False


def _quote_payload_has_current_volume_convergence(payload: dict) -> bool:
    """Reject quote-cache entries created before weekly/monthly price-score schema existed."""
    try:
        vc = payload.get("volume_convergence")
        chart = payload.get("chart") or {}
        profile = chart.get("volume_profile") if isinstance(chart, dict) else None
        profile_required = {
            "status", "bins", "value_areas", "current_price",
            "algorithm_version", "window", "data_start_date", "data_end_date",
            "price_basis", "profile_price_basis", "volume_basis", "data_source", "data_quality",
        }
        if not isinstance(profile, dict) or not profile_required.issubset(profile):
            return False
        if profile.get("algorithm_version") != "2.4.0":
            return False
        # Reject cached payloads whose profile was built from the retired 500-bar
        # extension; profile and chart must describe the same recent-bar window.
        candle_count = len(chart.get("candles") or [])
        if candle_count and int(profile.get("window") or 0) > candle_count:
            return False
        if not isinstance(vc, dict):
            return False
        required = (
            "weekly", "monthly", "weekly_price", "monthly_price",
            "weekly_tape", "monthly_tape", "weekly_alignment", "monthly_alignment",
        )
        if not all(isinstance(vc.get(key), dict) for key in required):
            return False
        for key in ("weekly_price", "monthly_price"):
            item = vc[key]
            if not {"forming", "status", "breakout", "score", "summary"}.issubset(item):
                return False
        for key in ("weekly_alignment", "monthly_alignment"):
            item = vc[key]
            if not {"label", "volume_forming", "price_forming", "breakout", "breakout_state"}.issubset(item):
                return False
        return True
    except Exception:
        return False


def _quote_payload_has_complete_ipo_history(payload: dict) -> bool:
    """缓存结果只有带可信上市日且覆盖上市首日至最新交易日，才允许少于250根。"""
    try:
        from data_fetcher import _bar_is_stale
        meta = payload.get("meta") or {}
        listing_date = str(meta.get("listing_date") or "").strip()
        start_date = str(meta.get("start_date") or "").strip()
        end_date = str(meta.get("end_date") or "").strip()
        rows = int(meta.get("rows") or len(((payload.get("chart") or {}).get("candles")) or []))
        symbol = str(payload.get("symbol") or "").strip().lower()
        cn_indices = {"000001", "000300", "399300", "399001", "399006", "399005", "sh000001", "sh000300", "sz399300", "sz399001", "sz399006", "sz399005"}
        suffix = symbol[2:] if symbol.startswith(("sh", "sz", "bj")) else symbol
        is_cn_stock = (symbol.startswith(("sh", "sz", "bj")) and symbol not in cn_indices) or (suffix.isdigit() and len(suffix) == 6 and suffix not in cn_indices)
        market = "cn" if is_cn_stock else "us"
        if not listing_date or not start_date or not end_date or rows < 20:
            return False
        if start_date > listing_date:
            return False
        return not _bar_is_stale(datetime.strptime(end_date[:10], "%Y-%m-%d").date(), market=market)
    except Exception:
        return False


def _quote_df_has_complete_ipo_history(df, symbol: str = "") -> bool:
    try:
        from data_fetcher import is_complete_ipo_history
        raw = str(symbol or "").strip().lower()
        cn_indices = {"000001", "000300", "399300", "399001", "399006", "399005", "sh000001", "sh000300", "sz399300", "sz399001", "sz399006", "sz399005"}
        suffix = raw[2:] if raw.startswith(("sh", "sz", "bj")) else raw
        is_cn_stock = (raw.startswith(("sh", "sz", "bj")) and raw not in cn_indices) or (suffix.isdigit() and len(suffix) == 6 and suffix not in cn_indices)
        return bool(is_complete_ipo_history(df, market="cn" if is_cn_stock else "us"))
    except Exception:
        return False


def _clamp_quote_chart(payload: dict) -> dict:
    """保证返回的 chart 恰好最多 CHART_BARS 根，并同步 meta.rows。"""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    ch = out.get("chart")
    if isinstance(ch, dict) and isinstance(ch.get("candles"), list):
        n0 = len(ch["candles"])
        if n0 > CHART_BARS:
            ch = dict(ch)
            for k, v in list(ch.items()):
                if isinstance(v, list) and len(v) == n0:
                    ch[k] = v[-CHART_BARS:]
            mas = ch.get("mas")
            if isinstance(mas, dict):
                mas2 = {}
                for pk, pv in mas.items():
                    if isinstance(pv, dict) and isinstance(pv.get("data"), list) and len(pv["data"]) == n0:
                        mas2[pk] = {**pv, "data": pv["data"][-CHART_BARS:]}
                    else:
                        mas2[pk] = pv
                ch["mas"] = mas2
            ch["candles"] = ch["candles"][-CHART_BARS:]
            ch["count"] = len(ch["candles"])
            out["chart"] = ch
        n = len((out.get("chart") or {}).get("candles") or [])
        meta = dict(out.get("meta") or {})
        meta["rows"] = n
        meta["chart_bars"] = n
        out["meta"] = meta
    return out


def df_to_chart_json(df: pd.DataFrame, result, show_last=None) -> dict:
    """提取K线+均线数据；主图和筹码峰统一使用最近300根日线。"""
    show_last = CHART_BARS
    recent = df.tail(min(show_last, len(df))).copy().reset_index(drop=True)
    profile_frame = recent

    candles = []
    for _, row in recent.iterrows():
        candles.append({
            "o": round(float(row['open']), 2),
            "h": round(float(row['high']), 2),
            "l": round(float(row['low']), 2),
            "c": round(float(row['close']), 2),
            "v": int(row['volume']),
        })

    # 均线
    ma_periods = [5, 10, 20, 30, 50, 100, 120, 150, 200, 250]
    ma_colors = {
        5: "#3498db", 10: "#9b59b6", 20: "#e67e22", 30: "#1abc9c",
        50: "#f39c12", 100: "#e74c3c", 120: "#f1c40f", 150: "#34495e",
        200: "#7f8c8d", 250: "#bdc3c7",
    }
    mas = {}
    for p in ma_periods:
        if len(df) >= p:
            ma_series = df['close'].rolling(p).mean().tail(show_last).values
            ma_clean = [None if pd.isna(v) else round(float(v), 2) for v in ma_series]
            mas[str(p)] = {"data": ma_clean, "color": ma_colors[p]}

    # RSI
    rsi_data = []
    if len(df) >= 15:
        delta = df['close'].diff()
        gain = delta.where(delta > 0, 0).rolling(14).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(14).mean()
        rs = gain / loss.replace(0, np.nan)
        rsi = 100 - (100 / (1 + rs))
        rsi_tail = rsi.tail(show_last).values
        rsi_data = [None if pd.isna(v) else round(float(v), 2) for v in rsi_tail]

    # 斐波那契
    fib_lines = []
    if result:
        for fl in result.fib_levels:
            fib_lines.append({
                "level": float(fl.level),
                "price": round(float(fl.price), 2),
                "reacted": bool(fl.reacted),
                "tested": bool(fl.tested),
                "reaction_signal": fl.reaction_signal
            })

    target_lines = []
    if result:
        for t in result.target_prices:
            target_lines.append(round(float(t), 2))

    return {
        "candles": candles,
        "count": len(candles),
        "mas": mas,
        "rsi": rsi_data,
        "fib_lines": fib_lines,
        "target_lines": target_lines,
        "entry_price": round(float(result.entry_price), 2) if result and result.entry_price else None,
        "stop_loss": round(float(result.stop_loss), 2) if result and result.stop_loss else None,
        "swing_high": round(float(result.chart_data.get("swing_high", 0)), 2) if result else None,
        "swing_low": round(float(result.chart_data.get("swing_low", 0)), 2) if result else None,
        "volume_profile": volume_profile.compute_volume_profile(profile_frame),
    }


def _extra_metrics(df: pd.DataFrame, symbol: str = None) -> dict:
    """计算新高/新低 与 估值状态，供股票详情页（分析页）展示。"""
    role = STOCK_ROLE.get(symbol, DEFAULT_ROLE) if symbol else DEFAULT_ROLE
    try:
        hl_text, hl_type = _detect_high_low(df)
    except Exception:
        hl_text, hl_type = "—", "none"
    try:
        val_text, val_type, val_detail = _calc_valuation(df, role)
    except Exception:
        val_text, val_type, val_detail = "合理", "fair", ""
    return {
        "high_low": {"text": hl_text, "type": hl_type},
        "valuation": {
            "text": val_text,
            "type": val_type,
            "detail": val_detail,
            "role": role,
        },
    }


def _df_from_stored(rows: list) -> Optional[pd.DataFrame]:
    """将 daily_data 行转为分析用的 DataFrame。"""
    if not rows:
        return None
    df = pd.DataFrame(rows)
    df = df.rename(columns={"trade_date": "date"})
    df['date'] = pd.to_datetime(df['date'])
    for c in ['open', 'high', 'low', 'close', 'volume']:
        df[c] = pd.to_numeric(df[c], errors='coerce')
    df = df.sort_values('date').reset_index(drop=True)
    return df


def _optional_user(authorization: Optional[str] = Header(None)) -> Optional[dict]:
    """可选登录：有合法令牌则返回用户，否则返回 None（用于看板回退到默认）。"""
    return auth.get_optional_user(authorization)


def _bearer(authorization: Optional[str] = Header(None)) -> str:
    """从 Authorization 头提取原始 Bearer token（用于用户态 RLS 客户端）。"""
    if authorization and authorization.lower().startswith("bearer "):
        return authorization.split(" ", 1)[1].strip()
    return ""


# ----------------------------------------------------------------------
#  限流辅助：按「用户优先、否则客户端 IP」构造计数键，超限抛 429
# ----------------------------------------------------------------------
def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _action_log_payload(symbol: str) -> list:
    """Return action records with an exact-date daily close when cached data exists."""
    try:
        import cache as _cache
        rows = _cache.get_action_log(symbol) or []
        try:
            daily_bars = _cache.get_daily_cache(symbol) or []
        except Exception:
            daily_bars = []
        close_by_date = {}
        for bar in daily_bars:
            if not isinstance(bar, dict):
                continue
            trade_date = str(bar.get("trade_date") or bar.get("date") or "")[:10]
            close = bar.get("close")
            try:
                close_value = float(close)
            except (TypeError, ValueError):
                continue
            if trade_date and close_value > 0:
                close_by_date[trade_date] = close_value
        return [
            {**row, "close_price": close_by_date.get(str(row.get("date") or "")[:10])}
            for row in rows
            if isinstance(row, dict)
        ]
    except Exception:
        return []


def _rate_check(authorization: Optional[str], request: Request, name: str,
                max_req: int, window: int) -> None:
    """对指定接口做固定窗口限流；超限时抛 429 友好提示。"""
    user = auth.get_optional_user(authorization)
    ident = user["id"] if user else _client_ip(request)
    key = f"rl:{name}:{ident}"
    res = ratelimit.limit(key, max_req, window)
    if not res["allowed"]:
        raise HTTPException(
            status_code=429,
            detail=f"请求过于频繁，请 {res['retry_after']} 秒后再试（接口限流保护）",
        )


# 全站 API 宽松总限流（按 IP/用户）；各接口可另有更严规则
_GLOBAL_RL_SKIP = {
    "/api/health", "/api/config",
    "/api/billing/webhook", "/api/billing/webhook/waffo", "/api/billing/webhook/polar",
    "/api/cron/reports", "/api/cron/prewarm-cache",
}

@app.middleware("http")
async def global_api_rate_limit(request: Request, call_next):
    path = request.url.path or ""
    if path.startswith("/api/") and path not in _GLOBAL_RL_SKIP and not path.startswith("/api/billing/webhook"):
        try:
            # 仅按 IP 限流，禁止在中间件里解析 JWT/打 Supabase（否则易拖死实例）
            _rate_check(None, request, "global_api", 180, 60)
        except HTTPException as he:
            from fastapi.responses import JSONResponse
            return JSONResponse(status_code=he.status_code, content={"detail": he.detail})
        except Exception:
            pass
    return await call_next(request)


# ================================================================
#  健康检查
# ================================================================
# ----------------------------------------------------------------------
# NYSE Group public short-interest aggregate (cold-backup JSON)
# ----------------------------------------------------------------------
_NYSE_AGGREGATE_CACHE = {"at": 0.0, "data": None}


def _load_nyse_aggregate_latest() -> dict:
    """Read aggregate-only latest.json from the private cold-backup repo."""
    now = time.time()
    cached = _NYSE_AGGREGATE_CACHE.get("data")
    if cached and now - float(_NYSE_AGGREGATE_CACHE.get("at") or 0) < 300:
        return cached

    token = (os.getenv("DATA_REPO_TOKEN") or "").strip()
    if not token:
        raise HTTPException(
            status_code=503,
            detail="NYSE aggregate archive is not connected: DATA_REPO_TOKEN is not configured on the API service",
        )

    import base64
    from urllib.request import Request, urlopen
    from urllib.error import HTTPError, URLError

    url = (
        "https://api.github.com/repos/sizhitu/Autopilot-data/contents/"
        "data/nyse_short_interest/latest.json?ref=main"
    )
    req = Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Autopilot-API",
    })
    try:
        with urlopen(req, timeout=12) as response:
            payload = json.loads(response.read().decode("utf-8"))
        decoded = base64.b64decode(payload.get("content") or "").decode("utf-8")
        data = json.loads(decoded)
    except HTTPError as exc:
        if exc.code == 404:
            raise HTTPException(status_code=404, detail="No NYSE aggregate report has been archived yet")
        raise HTTPException(status_code=502, detail=f"Cold-backup read failed (GitHub HTTP {exc.code})")
    except (URLError, TimeoutError, ValueError, KeyError) as exc:
        raise HTTPException(status_code=502, detail=f"Could not read NYSE aggregate archive: {type(exc).__name__}")

    if data.get("scope") != "exchange_aggregate" or not isinstance(data.get("rows"), list):
        raise HTTPException(status_code=502, detail="NYSE archive schema/scope validation failed")
    if any("symbol" in row or "ticker" in row for row in data["rows"]):
        raise HTTPException(status_code=502, detail="Unexpected ticker-level fields in aggregate dataset")

    _NYSE_AGGREGATE_CACHE["at"] = now
    _NYSE_AGGREGATE_CACHE["data"] = data
    return data


@app.get("/api/short-interest/nyse/aggregate")
async def nyse_short_interest_aggregate():
    """NYSE Group exchange-level aggregate only; never a per-symbol SI endpoint."""
    data = await asyncio.to_thread(_load_nyse_aggregate_latest)
    return data


@app.get("/api/health")
async def health():
    """必须极快返回：Render 健康检查仅 5s；禁止任何缓存清理/DB/行情。"""
    return {
        "success": True,
        "service": "autopilot-api",
        "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ok": True,
    }

try:
    _schedule_idle_trim()
except Exception:
    pass


_MARKET_SPREAD_KEY = "market_spread_v10"
_MARKET_SPREAD_TTL = 18 * 3600
_MARKET_SPREAD_FRESH = 4 * 3600
_MARKET_SPREAD_MEM = {"ts": 0, "data": None}
_MARKET_SPREAD_REFRESHING = {"on": False}


def _spread_age(data):
    try:
        return max(0, time.time() - float((data or {}).get("stored_at") or 0))
    except Exception:
        return 1e12


def _spread_data_day(data):
    try:
        cn = str(((data or {}).get("cn") or {}).get("date") or "")[:10]
        us = str(((data or {}).get("us") or {}).get("date") or "")[:10]
        return max(cn, us)
    except Exception:
        return ""


def _spread_behind_session(data) -> bool:
    """缓存数据日落后于该市场最近收盘日，就要更新。"""
    try:
        from data_fetcher import _expected_session_date
        day = _spread_data_day(data)
        if not day:
            return True
        cn_exp = _expected_session_date("cn").isoformat()
        us_exp = _expected_session_date("us").isoformat()
        cn = str(((data or {}).get("cn") or {}).get("date") or "")[:10]
        us = str(((data or {}).get("us") or {}).get("date") or "")[:10]
        if cn and cn < cn_exp:
            return True
        if us and us < us_exp:
            return True
        return False
    except Exception:
        return False


def _refresh_market_spread():
    import threading
    if _MARKET_SPREAD_REFRESHING.get("on"):
        return
    _MARKET_SPREAD_REFRESHING["on"] = True
    def _run():
        try:
            import cache
            from market_spread import build_market_spread_fast
            prev = _MARKET_SPREAD_MEM.get("data") if isinstance(_MARKET_SPREAD_MEM.get("data"), dict) else {}
            data = build_market_spread_fast()
            data["stored_at"] = time.time()
            data["cache_layer"] = "live"
            if not data.get("hint_history") and prev.get("hint_history"):
                data["hint_history"] = prev.get("hint_history")
            if not data.get("us_hint_history") and prev.get("us_hint_history"):
                data["us_hint_history"] = prev.get("us_hint_history")
            # 快照先落地，历史提示再补，避免页面一直没有历史
            if (not data.get("hint_history") or not data.get("us_hint_history")
                    or not (data.get("congestion_history") or {}).get("cn")
                    or not (data.get("congestion_history") or {}).get("us")):
                try:
                    from market_spread import build_market_spread
                    full = build_market_spread()
                    if full.get("hint_history"):
                        data["hint_history"] = full.get("hint_history")
                    if full.get("us_hint_history"):
                        data["us_hint_history"] = full.get("us_hint_history")
                    if full.get("congestion_history"):
                        data["congestion_history"] = full.get("congestion_history")
                    data["congestion_history_checked_at"] = time.time()
                except Exception as e:
                    print(f"[market-spread] history fill failed: {e}")
            cache.set_json(_MARKET_SPREAD_KEY, data, _MARKET_SPREAD_TTL)
            _MARKET_SPREAD_MEM["ts"] = time.time()
            _MARKET_SPREAD_MEM["data"] = data
        except Exception as e:
            print(f"[market-spread] refresh failed: {e}")
        finally:
            _MARKET_SPREAD_REFRESHING["on"] = False
    threading.Thread(target=_run, daemon=True, name="market-spread-refresh").start()


@app.get("/api/market-spread")
async def market_spread():
    """全站共用一份日快照。用户请求只读缓存，不按人重复打外部源。"""
    import cache
    now = time.time()
    mem = _MARKET_SPREAD_MEM.get("data")
    mem_hist = (mem or {}).get("congestion_history") or {}
    mem_history_checked = bool((mem or {}).get("congestion_history_checked_at"))
    if isinstance(mem, dict) and mem.get("success") and ((mem_hist.get("cn") and mem_hist.get("us")) or mem_history_checked) and _spread_age(mem) < _MARKET_SPREAD_FRESH and not _spread_behind_session(mem):
        out = dict(mem)
        out["cached"] = True
        out["cache_layer"] = out.get("cache_layer") or "memory"
        return JSONResponse(content=out, headers={"Cache-Control": "public, max-age=300"})
    hit = None
    try:
        hit = await asyncio.wait_for(asyncio.to_thread(cache.get_json, _MARKET_SPREAD_KEY), timeout=2.5)
    except Exception:
        hit = None
    if isinstance(hit, dict) and hit.get("success"):
        age = _spread_age(hit)
        hit = dict(hit)
        hit["cached"] = True
        hit["cache_layer"] = "supabase"
        _MARKET_SPREAD_MEM["ts"] = now
        _MARKET_SPREAD_MEM["data"] = hit
        hist = hit.get("congestion_history") or {}
        history_checked = bool(hit.get("congestion_history_checked_at"))
        if age >= _MARKET_SPREAD_FRESH or _spread_behind_session(hit) or ((not hist.get("cn") or not hist.get("us")) and not history_checked):
            _refresh_market_spread()
        return JSONResponse(content=hit, headers={"Cache-Control": "public, max-age=300"})
    # 没有快照也不在请求里现拉，否则免费实例容易挂住。先回兜底，后台更新。
    _refresh_market_spread()
    fallback = {
        "success": True,
        "cached": True,
        "cache_layer": "fallback",
        "as_of": "2026-10-19",
        "stored_at": now,
        "cn": {
            "ok": True, "name": "沪深300", "date": "2026-10-19",
            "pe": 12.38, "earnings_yield": 8.08, "bond_yield": 1.65, "spread": 6.43,
            "band": {"mean": 6.11, "std": 0.5, "upper": 7.12, "lower": 5.1, "position": "略高于两年半中枢"},
            "note": "兜底快照，后台正在更新",
        },
        "us": {
            "ok": True, "name": "标普500", "date": "2026-10-16",
            "pe": 26.12, "earnings_yield": 3.83, "bond_yield": 5.1, "spread": -1.28,
            "band": {"mean": -0.67, "std": 0.3, "upper": -0.06, "lower": -1.28, "position": "靠近下轨·相对债券贵"},
            "note": "兜底快照，后台正在更新",
        },
        "smh": {"ok": False, "name": "SMH半导体"},
        "congestion": {
            "cn": {"ok": True, "date": "2026-10-19", "value": 42.06, "position": "集中升温", "note": "成交向头部集中，留意局部过热"},
            "us": {"ok": True, "value": 18.16, "position": "正常", "note": "波动正常，不构成拥挤或恐慌"},
        },
        "congestion_history": {"cn": [], "us": []},
        "hint_history": [],
        "us_hint_history": [],
        "disclaimer": "只管总仓位和节奏，不替代个股操盘动作。不是投资建议。",
    }
    return JSONResponse(content=fallback, headers={"Cache-Control": "public, max-age=600"})



# Market-wide sentiment temperature: separate CN/US snapshots and durable daily history.
_MARKET_TEMPERATURE_CACHE = {"data": {}, "refreshing": set()}
_MARKET_TEMPERATURE_TTL = 5 * 60
_MARKET_TEMPERATURE_MEM_TTL = 5 * 60
_MARKET_TEMPERATURE_REFRESH_LOCKS = {"cn": threading.Lock(), "us": threading.Lock()}

def _persist_market_temperature(snapshot: dict) -> None:
    try:
        if not supabase_client.using_supabase(): return
        day=str(snapshot.get("as_of") or datetime.now().date().isoformat())[:10]
        supabase_client.get_service_client().table("market_temperature_daily").upsert({
            "market":snapshot["market"],"trade_date":day,"temperature":snapshot.get("temperature"),
            "regime":snapshot.get("regime") or "暂无数据","coverage":100,"method_version":"provider-index-1.0",
            "components":{},"snapshot":snapshot,"calculated_at":snapshot.get("fetched_at"),
            "updated_at":datetime.now().isoformat()
        },on_conflict="market,trade_date").execute()
    except Exception as exc: print(f"[market-temperature] persistence failed: {type(exc).__name__}: {exc}")

def _load_market_temperature_from_supabase(market: str):
    """Restore the latest validated provider snapshot after process/cache loss."""
    if market not in ("cn", "us") or not supabase_client.using_supabase():
        return None
    try:
        rows=(supabase_client.get_service_client().table("market_temperature_daily")
              .select("trade_date,snapshot")
              .eq("market",market).order("trade_date",desc=True).limit(1).execute().data or [])
        if not rows or not isinstance(rows[0].get("snapshot"),dict):
            return None
        snapshot=dict(rows[0]["snapshot"])
        if snapshot.get("market") != market or snapshot.get("status") != "ok":
            return None
        try:
            score=float(snapshot.get("temperature"))
            snapshot_day=str(snapshot.get("as_of") or rows[0].get("trade_date") or "")[:10]
            age=(datetime.now().date()-datetime.fromisoformat(snapshot_day).date()).days
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(score) or not 0 <= score <= 100 or age < -1 or age > 14:
            return None
        snapshot["temperature"]=score
        snapshot["as_of"]=snapshot_day
        snapshot["stored_at"]=time.time()
        snapshot["supabase_restored"]=True
        return snapshot
    except Exception as exc:
        print(f"[market-temperature] Supabase snapshot read failed: {type(exc).__name__}: {exc}")
        return None


# A timed-out HTTP waiter must not cancel the blocking Supabase query running
# in its worker thread. Share one Future per market until that query completes.
_MARKET_TEMPERATURE_SUPABASE_LOADS = {}
_MARKET_TEMPERATURE_SUPABASE_LOADS_LOCK = threading.Lock()


def _market_temperature_supabase_future(market: str) -> Future:
    if market not in ("cn", "us"):
        raise ValueError("Unsupported market")
    with _MARKET_TEMPERATURE_SUPABASE_LOADS_LOCK:
        existing = _MARKET_TEMPERATURE_SUPABASE_LOADS.get(market)
        if existing is not None and not existing.done():
            return existing
        future = Future()
        _MARKET_TEMPERATURE_SUPABASE_LOADS[market] = future

    def _run():
        try:
            restored = _load_market_temperature_from_supabase(market)
            if isinstance(restored, dict) and restored.get("temperature") is not None:
                # Cache the durable snapshot even if the original HTTP request
                # already timed out; the next request can serve it immediately.
                _MARKET_TEMPERATURE_CACHE["data"][market] = restored
            future.set_result(restored)
        except BaseException as exc:
            future.set_exception(exc)
        finally:
            with _MARKET_TEMPERATURE_SUPABASE_LOADS_LOCK:
                if _MARKET_TEMPERATURE_SUPABASE_LOADS.get(market) is future:
                    _MARKET_TEMPERATURE_SUPABASE_LOADS.pop(market, None)

    try:
        threading.Thread(
            target=_run, daemon=True, name=f"market-temperature-restore-{market}"
        ).start()
    except BaseException as exc:
        with _MARKET_TEMPERATURE_SUPABASE_LOADS_LOCK:
            if _MARKET_TEMPERATURE_SUPABASE_LOADS.get(market) is future:
                _MARKET_TEMPERATURE_SUPABASE_LOADS.pop(market, None)
        future.set_exception(exc)
    return future


def _market_temperature_history(market: str, limit: int = 30) -> list:
    try:
        if not supabase_client.using_supabase(): return []
        rows=(supabase_client.get_service_client().table("market_temperature_daily")
              .select("trade_date,temperature,regime,coverage,components,method_version")
              .eq("market",market).order("trade_date",desc=True).limit(limit).execute().data or [])
        return list(reversed(rows))
    except Exception as exc:
        print(f"[market-temperature] history read failed: {type(exc).__name__}: {exc}")
        return []

def _refresh_market_temperature(market: str) -> None:
    state=_MARKET_TEMPERATURE_CACHE
    lock = _MARKET_TEMPERATURE_REFRESH_LOCKS.get(market)
    if market in state["refreshing"] or lock is None or not lock.acquire(blocking=False): return
    state["refreshing"].add(market)
    def _run():
        try:
            from market_temperature import fetch_market_sentiment
            snap=fetch_market_sentiment(market)
            _persist_market_temperature(snap)
            snap["history_db"]=_market_temperature_history(market,30)
            snap["stored_at"]=time.time()
            try:
                import cache as _cache
                _cache.set_json(f"market_temperature_v4_{market}",snap,_MARKET_TEMPERATURE_TTL)
            except Exception as exc: print(f"[market-temperature] cache write failed: {type(exc).__name__}: {exc}")
            state["data"][market]=snap
        except Exception as exc:
            print(f"[market-temperature] {market} provider refresh failed: {type(exc).__name__}: {exc}")
            # Never overwrite a last-known-good value with an error response.
        finally:
            state["refreshing"].discard(market)
            lock.release()
    try:
        threading.Thread(target=_run,daemon=True,name=f"market-sentiment-{market}").start()
    except Exception:
        state["refreshing"].discard(market)
        lock.release()
        raise

@app.get("/api/market-temperature")
async def market_temperature(market: str = Query("cn", regex="^(cn|us)$")):
    import cache as _cache
    now=time.time()
    current=_MARKET_TEMPERATURE_CACHE["data"].get(market)
    if isinstance(current,dict):
        age=now-float(current.get("stored_at") or 0)
        if age<_MARKET_TEMPERATURE_TTL:
            out=dict(current); out["cached"]=True
            return JSONResponse(content=_to_jsonable(out),headers={"Cache-Control":"public, max-age=60"})
        _refresh_market_temperature(market)
        out=dict(current); out.update({"cached":True,"stale":True})
        return JSONResponse(content=_to_jsonable(out),headers={"Cache-Control":"no-store"})
    # Upstash is the fastest shared cache. When Supabase is the configured cache
    # backend, read the durable daily snapshot directly instead of making two DB
    # round-trips (cache table miss followed by history table lookup).
    hit=None
    if _cache.cache_backend_name() != "supabase":
        try:
            hit=await asyncio.wait_for(asyncio.to_thread(_cache.get_json,f"market_temperature_v4_{market}"),timeout=1.5)
        except Exception: hit=None
    if isinstance(hit,dict) and hit.get("market")==market and hit.get("temperature") is not None:
        hit=dict(hit); _MARKET_TEMPERATURE_CACHE["data"][market]=hit; _refresh_market_temperature(market)
        hit.update({"cached":True,"stale":True})
        return JSONResponse(content=_to_jsonable(hit),headers={"Cache-Control":"no-store"})
    try:
        restore_future = _market_temperature_supabase_future(market)
        restored = await asyncio.wait_for(
            asyncio.shield(asyncio.wrap_future(restore_future)), timeout=1.25
        )
    except Exception: restored=None
    if isinstance(restored,dict) and restored.get("temperature") is not None:
        _MARKET_TEMPERATURE_CACHE["data"][market]=restored
        _refresh_market_temperature(market)
        restored.update({"cached":True,"stale":True,"supabase_restored":True})
        return JSONResponse(content=_to_jsonable(restored),headers={"Cache-Control":"no-store"})
    try:
        from market_temperature_cold_backup import read_cold_snapshot
        cold=await asyncio.wait_for(asyncio.to_thread(read_cold_snapshot,market),timeout=2.5)
    except Exception: cold=None
    if isinstance(cold,dict) and cold.get("market")==market and cold.get("temperature") is not None:
        cold=dict(cold); cold["stored_at"]=now; cold["cold_backup"]=True; cold["cached"]=True
        _MARKET_TEMPERATURE_CACHE["data"][market]=cold; _refresh_market_temperature(market)
        return JSONResponse(content=_to_jsonable(cold),headers={"Cache-Control":"no-store"})
    _refresh_market_temperature(market)
    return JSONResponse(content={"market":market,"temperature":None,"regime":"正在获取数据",
      "source":"财联社市场情绪" if market=="cn" else "CNN Fear & Greed","status":"pending",
      "message":"首次请求正在后台获取第三方市场情绪指数"},headers={"Cache-Control":"no-store"})

@app.get("/api/config")
async def public_config():
    """公开配置：前端用其初始化 supabase-js（anon key / url 均为公开安全值）。"""
    return {
        "success": True,
        "supabase_url": supabase_client.SUPABASE_URL,
        "supabase_anon_key": supabase_client.SUPABASE_ANON_KEY,
        "support_email": mailer.SUPPORT_EMAIL,
        "site_name": mailer.SITE_NAME,
        "using_supabase": supabase_client.using_supabase(),
        # 多设备实时同步（Supabase Realtime 订阅 watchlists），默认关闭，需显式开启
        "realtime_enabled": os.getenv("ENABLE_REALTIME", "false").lower() in ("1", "true", "yes", "on"),
    }


# ================================================================
#  认证 API
#  认证本身由前端 supabase-js + Supabase Auth 完成（注册 / 邮箱 OTP / Magic Link）。
#  后端只校验前端传来的 JWT，并返回/同步用户资料。
# ================================================================
def _client_country(request: Request) -> str:
    """从边缘/代理头取国家码（如 AU、CN）；无则空串。不写 IP。"""
    for h in ("cf-ipcountry", "CF-IPCountry", "x-vercel-ip-country", "x-country-code"):
        v = (request.headers.get(h) or "").strip().upper()
        if v and v not in ("XX", "T1", "UNKNOWN", "ZZ"):
            return v[:8]
    return ""


@app.get("/api/auth/me")
async def api_me(request: Request, user: dict = Depends(auth.get_current_user)):
    """返回当前登录用户信息；同步 profiles，并更新 last_seen / 会话级 last_login。"""
    profile = user_store.get_or_create_profile(user["id"], user.get("email", ""))
    country = _client_country(request)
    try:
        touched = user_store.touch_profile_activity(user["id"], country=country or None)
        if touched:
            profile.update({k: touched[k] for k in touched if k != "id"})
    except Exception:
        pass
    digest = user_store.get_digest_prefs(user["id"])
    is_adm = bool(profile.get("is_admin") or user.get("is_admin"))
    ent = user_store.entitlement_from_profile(profile, is_admin_user=is_adm)
    return {
        "success": True,
        "user": {
            "id": user["id"],
            "email": user.get("email", ""),
            "display_name": profile.get("display_name") or (user.get("email", "").split("@")[0]),
            "verified": True,
            "is_admin": is_adm,
            "digest_enabled": digest.get("enabled", False),
            "digest_freq": digest.get("freq", "weekly"),
            "last_login_at": profile.get("last_login_at"),
            "last_seen_at": profile.get("last_seen_at"),
            "last_login_country": profile.get("last_login_country"),
            "login_count": int(profile.get("login_count") or 0),
            "plan": ent.get("plan"),
            "plan_source": ent.get("plan_source"),
            "entitled": ent.get("entitled"),
            "billing_required": ent.get("billing_required"),
            "price_usd": ent.get("price_usd"),
            "plan_expires_at": ent.get("plan_expires_at"),
        },
    }


class DigestPrefsRequest(BaseModel):
    enabled: bool = False
    freq: str = "weekly"  # weekly | biweekly


@app.get("/api/user/digest")
async def get_digest_prefs_api(user: dict = Depends(auth.get_current_user)):
    prefs = user_store.get_digest_prefs(user["id"])
    return {"success": True, **prefs}


@app.post("/api/user/digest")
async def set_digest_prefs_api(req: DigestPrefsRequest, user: dict = Depends(auth.get_current_user)):
    _rate_check(None, request, "digest_set", 20, 60)
    profile = user_store.get_or_create_profile(user["id"], user.get("email", ""))
    ent = user_store.entitlement_from_profile(
        profile, is_admin_user=bool(user.get("is_admin") or profile.get("is_admin"))
    )
    # 开启邮件推送需要 Plus / 终身 / 管理员
    if req.enabled and not ent.get("can_digest"):
        raise HTTPException(
            status_code=402,
            detail={
                "code": "plus_required",
                "message": "邮件推送需升级到 Plus 套餐",
                "price_usd": ent.get("price_plus_usd"),
            },
        )
    freq = req.freq if req.freq in ("weekly", "biweekly") else "weekly"
    prefs = user_store.set_digest_prefs(user["id"], enabled=req.enabled, freq=freq)
    return {"success": True, **prefs}


# ================================================================
#  用户管理 / EDM / 工单（管理员 + 公开咨询）
# ================================================================
class SmtpSettingsRequest(BaseModel):
    smtp_host: str = ""
    smtp_port: str = ""
    smtp_user: str = ""
    smtp_pass: str = ""
    smtp_from: str = ""
    smtp_tls: str = ""


class EdmRequest(BaseModel):
    subject: str
    body: str
    scope: str = "all"   # all | verified


class ContactRequest(BaseModel):
    name: str = ""
    email: str
    country: str = ""
    message: str


class TicketReplyRequest(BaseModel):
    reply: str


@app.get("/api/admin/stats")
async def admin_stats(admin: dict = Depends(auth.require_admin)):
    """注册用户统计：总数 / 已验证 / 近7天 / 近30天 / 未处理工单。"""
    s = user_store.user_stats()
    s["open_tickets"] = ticket_store.count_open()
    s["success"] = True
    return s


@app.get("/api/admin/users")
async def admin_users(limit: int = 100, offset: int = 0, admin: dict = Depends(auth.require_admin)):
    """注册用户列表（脱敏：不含密码哈希）。"""
    users, total = user_store.list_profiles(limit, offset)
    return {"success": True, "count": len(users), "total": total, "users": users}


@app.get("/api/admin/settings/smtp")
async def admin_get_smtp(admin: dict = Depends(auth.require_admin)):
    """查看当前 SMTP 配置（密码脱敏）。Resend 优先，SMTP 作为回退。"""
    def g(k, env):
        v = settings_store.get_setting(k)
        return v if v is not None else os.getenv(env, "")
    host = g("smtp_host", "SMTP_HOST")
    user = g("smtp_user", "SMTP_USER")
    frm = g("smtp_from", "SMTP_FROM") or user
    return {
        "success": True,
        "resend_configured": bool(mailer.RESEND_API_KEY),
        "configured": bool(host),
        "smtp_host": host,
        "smtp_port": g("smtp_port", "SMTP_PORT") or "465",
        "smtp_user": user,
        "smtp_from": frm,
        "smtp_tls": g("smtp_tls", "SMTP_TLS") or "true",
        "support_email": mailer.SUPPORT_EMAIL,
    }


@app.post("/api/admin/settings/smtp")
async def admin_set_smtp(req: SmtpSettingsRequest, admin: dict = Depends(auth.require_admin)):
    """后台配置 SMTP（保存到 settings 层，覆盖环境变量）。空字符串=保留/不覆盖。"""
    mapping = {
        "smtp_host": req.smtp_host, "smtp_port": req.smtp_port,
        "smtp_user": req.smtp_user, "smtp_pass": req.smtp_pass,
        "smtp_from": req.smtp_from, "smtp_tls": req.smtp_tls,
    }
    written = {}
    for k, v in mapping.items():
        if v not in (None, ""):
            settings_store.set_setting(k, v)
            written[k] = True
    # 测试连通性（发一封到管理员自己的邮箱）
    ok = mailer.send_email(
        to_email=req.smtp_user or admin["email"],
        subject=f"【{mailer.SITE_NAME}】SMTP 配置已生效",
        body="这是一封测试邮件，说明你的 SMTP 发信配置已成功生效。",
    )
    return {"success": True, "written": list(written.keys()), "test_sent": bool(ok)}


@app.post("/api/admin/edm/send")
async def admin_edm_send(req: EdmRequest, admin: dict = Depends(auth.require_admin)):
    """向注册用户群发 EDM（新特性通知等）。scope=all|verified（Supabase 模式均已验证）。"""
    if not req.subject or not req.body:
        raise HTTPException(400, "主题与正文不能为空")
    # 分页拉取全部用户邮箱
    recipients = []
    offset = 0
    while True:
        rows, _ = user_store.list_profiles(limit=500, offset=offset)
        if not rows:
            break
        recipients.extend([r["email"] for r in rows if r.get("email")])
        if len(rows) < 500:
            break
        offset += 500
    sent = mailer.send_edm(req.subject, req.body, recipients)
    return {"success": True, "targets": len(recipients), "sent": sent}


class ReportGenRequest(BaseModel):
    period: str = "weekly"          # weekly | monthly
    email: str = ""                 # 可选：仅给该邮箱生成一封（用于测试 / 预览）
    force: bool = False             # True=忽略每周/双周节流（测新模板）


@app.post("/api/admin/reports/generate")
async def admin_reports_generate(req: ReportGenRequest, admin: dict = Depends(auth.require_admin)):
    """手动触发生成并发送 AI 周报/月报。生产由定时任务（Render Cron / 外部调度）调用。

    - 不传 email：遍历全部用户生成并群发，返回 {sent, skipped}。
    - 传 email：仅给该邮箱生成一封（便于预览/测试），返回 {sent}。
    """
    if req.period not in ("weekly", "monthly"):
        raise HTTPException(400, "period 仅支持 weekly / monthly")
    if req.email:
        ok = reports.generate_for_user("", req.email, req.period)
        return {"success": True, "sent": 1 if ok else 0, "forced": True}
    stats = reports.run_reports(req.period, force=bool(req.force))
    return {"success": True, **stats}


_REPORTS_RUNNING = {"on": False}


@app.post("/api/cron/reports")
async def cron_reports_generate(
    period: str = Query("weekly"),
    force: bool = Query(False, description="true=忽略节流，用于测试新邮件模板"),
    x_cron_secret: str = Header(None, alias="X-Cron-Secret"),
):
    """供 GitHub Actions / 外部定时器调用（免费调度）。

    鉴权：请求头 X-Cron-Secret 必须等于环境变量 CRON_SECRET。
    默认只向开启推送且到达频率的用户发送；force=true 可立即重发（测试用）。
    立即返回，实际发送放后台，避免免费实例同步生成被代理打成 502。
    """
    expected = (os.getenv("CRON_SECRET") or "").strip()
    if not expected:
        raise HTTPException(503, "服务端未配置 CRON_SECRET")
    if not x_cron_secret or x_cron_secret.strip() != expected:
        raise HTTPException(401, "无效的 Cron 密钥")
    if period not in ("weekly", "monthly"):
        raise HTTPException(400, "period 仅支持 weekly / monthly")
    if _REPORTS_RUNNING.get("on"):
        return {"success": True, "queued": True, "already_running": True, "period": period, "force": bool(force)}
    _REPORTS_RUNNING["on"] = True

    def _run():
        import threading
        try:
            stats = reports.run_reports(period, force=bool(force))
            print(f"[reports-bg] {stats}")
        except Exception as e:
            print(f"[reports-bg] failed: {e}")
        finally:
            _REPORTS_RUNNING["on"] = False

    threading.Thread(target=_run, daemon=True, name="reports-bg").start()
    return {"success": True, "queued": True, "period": period, "force": bool(force)}


@app.post("/api/cron/prewarm-cache")
async def cron_prewarm_cache(
    market: str = Query("all", description="us | cn | all"),
    limit: int = Query(200, description="最多预热标的数"),
    x_cron_secret: str = Header(None, alias="X-Cron-Secret"),
):
    """收盘后预热：拉取用户自选最新行情并写入 quote/状态缓存，降低用户访问等待。

    鉴权：X-Cron-Secret == CRON_SECRET
    建议：A股收盘后约 1h（UTC 08:00）、美股收盘后约 1h（UTC 22:00）由 GitHub Actions 触发。
    """
    expected = (os.getenv("CRON_SECRET") or "").strip()
    if not expected:
        raise HTTPException(503, "服务端未配置 CRON_SECRET")
    if not x_cron_secret or x_cron_secret.strip() != expected:
        raise HTTPException(401, "无效的 Cron 密钥")

    market = (market or "all").strip().lower()
    if market not in ("us", "cn", "all"):
        raise HTTPException(400, "market 仅支持 us / cn / all")
    # 免费实例：单次不宜过大，否则同步分析易 502/超时/OOM
    limit = max(1, min(int(limit or 40), 80))

    # 1) 全站自选去重 + 默认看板代码
    symbols = []
    try:
        symbols.extend(watchlist_store.list_all_distinct_symbols(limit=limit * 2))
    except Exception:
        pass
    try:
        from watchlist import WATCHLIST_USER_DEFAULT, WATCHLIST_ADMIN_DEFAULT
        for d in (WATCHLIST_USER_DEFAULT, WATCHLIST_ADMIN_DEFAULT):
            for c in (d or {}).keys():
                symbols.append(str(c).strip().upper())
    except Exception:
        pass

    # 去重并按市场过滤
    seen = set()
    ordered = []
    for s in symbols:
        s = str(s or "").strip().upper()
        if not s or s in seen:
            continue
        is_cn = s.isdigit() or s.startswith(("SH", "SZ", "BJ")) or (len(s) == 6 and s[:1] in "036")
        # 粗分：6位数字/带市场前缀 → A股，其余美股/ETF
        if market == "cn" and not (s.isdigit() or s[:2] in ("SH", "SZ", "BJ") or (len(s) >= 6 and s[-6:].isdigit())):
            # 也接受纯 6 位
            if not (len(s) == 6 and s.isdigit()):
                continue
        if market == "us" and (s.isdigit() or (len(s) == 6 and s.isdigit()) or s[:2] in ("SH", "SZ", "BJ")):
            continue
        seen.add(s)
        ordered.append(s)
        if len(ordered) >= limit:
            break

    # 后台执行预热，立即返回，避免 Render 健康检查 5s 超时与 502
    import threading
    def _bg_prewarm():
        try:
            # 复用本函数后续逻辑的精简版：按标的轻量刷新状态缓存
            from watchlist import _status_dict_cached
            from data_fetcher import _expected_session_date
            done = 0
            for sym in ordered[:limit]:
                try:
                    _status_dict_cached(sym, sym, 300, force_live=True)
                    done += 1
                    time.sleep(0.25)
                except Exception:
                    pass
            print(f"[prewarm-bg] market={market} done={done}/{len(ordered)}")
            try:
                _refresh_market_spread()
            except Exception:
                pass
        except Exception as e:
            print(f"[prewarm-bg] error: {e}")
    threading.Thread(target=_bg_prewarm, daemon=True, name="prewarm-bg").start()
    return {
        "success": True,
        "accepted": True,
        "queued": True,
        "market": market,
        "total": len(ordered),
        "ok": 0,
        "fail": 0,
        "stale": max(1, len(ordered)),  # 提示 Action 下一轮可再试
        "skipped": 0,
        "seconds": 0,
        "message": "prewarm started in background",
    }



@app.get("/api/cron/universe-symbols")
async def cron_universe_symbols(
    limit: int = Query(500, description="最多返回去重代码数"),
    x_cron_secret: str = Header(None, alias="X-Cron-Secret"),
):
    """供 GitHub Action 拉取全站自选并集（service 逻辑），写入冷备 symbols。"""
    expected = (os.getenv("CRON_SECRET") or "").strip()
    if not expected:
        raise HTTPException(503, "服务端未配置 CRON_SECRET")
    if not x_cron_secret or x_cron_secret.strip() != expected:
        raise HTTPException(401, "无效的 Cron 密钥")
    limit = max(1, min(int(limit or 500), 2000))
    symbols = []
    try:
        symbols = watchlist_store.list_all_distinct_symbols(limit=limit)
    except Exception as e:
        raise HTTPException(500, f"读取自选并集失败: {str(e)[:120]}")
    return {"success": True, "count": len(symbols), "symbols": symbols}


@app.post("/api/contact")
async def api_contact(req: ContactRequest, request: Request):
    """公开咨询入口：收集 姓名/邮箱/国家/问题，落库并立即转发到 support 邮箱（自动建单）。"""
    _rate_check(None, request, "contact", 8, 3600)  # 每小时最多 8 次，防灌水
    email = (req.email or "").strip().lower()
    message = (req.message or "").strip()
    if not email or "@" not in email:
        raise HTTPException(400, "请填写有效邮箱")
    if len(message) < 3:
        raise HTTPException(400, "请填写咨询内容")
    if len(message) > 4000:
        raise HTTPException(400, "内容过长，请精简后提交")
    # 落库（service 操作）+ 立即转发到客服邮箱
    tid = ticket_store.create_ticket(req.name.strip(), email, req.country.strip(), message)
    mailed = mailer.send_ticket_notification(req.name, email, req.country, message, tid)
    return {"success": True, "ticket_id": tid, "notified": bool(mailed)}


@app.get("/api/admin/tickets")
async def admin_tickets(limit: int = 50, admin: dict = Depends(auth.require_admin)):
    """工单列表（最新在前）。"""
    tickets = ticket_store.list_tickets(limit)
    return {"success": True, "count": len(tickets), "tickets": tickets}


@app.post("/api/admin/tickets/{ticket_id}/reply")
async def admin_ticket_reply(ticket_id: int, req: TicketReplyRequest, admin: dict = Depends(auth.require_admin)):
    """回复工单（保存回复文本，并邮件通知客户）。"""
    reply = (req.reply or "").strip()
    if not reply:
        raise HTTPException(400, "回复内容不能为空")
    to_email = ticket_store.get_ticket_email(ticket_id)
    if not to_email:
        raise HTTPException(404, "工单不存在")
    ticket_store.reply_ticket(ticket_id, reply)
    mailer.send_email(
        to_email=to_email,
        subject=f"【{mailer.SITE_NAME}】关于您的咨询（工单 #{ticket_id}）的回复",
        body=f"您好，\n\n我们对您提交的咨询回复如下：\n\n{reply}\n\n——{mailer.SITE_NAME} 客服团队",
    )
    return {"success": True, "ticket_id": ticket_id}


# ================================================================
#  真实数据源 API
# ================================================================
@app.get("/api/search")
async def search_stocks(q: str = Query(..., description="股票代码或名称关键词"),
                        request: Request = None,
                        authorization: Optional[str] = Header(None)):
    """搜索股票代码"""
    _require_pro(authorization)
    _rate_check(authorization, request, "search", 60, 60)
    # Search providers use synchronous HTTP clients; keep them off the event loop.
    results = await asyncio.to_thread(fetcher.search, q)
    return {"success": True, "results": results, "count": len(results)}


class QuoteRequest(BaseModel):
    symbol: str
    days: int = 300
    force: bool = False


async def _get_quote_unlocked(req: QuoteRequest, request: Request = None,
                    authorization: Optional[str] = Header(None)):
    """
    获取真实行情并自动分析。
    数据分层：原始 K 线写入缓存层（不落业务库）；实时拉取失败时，
    优先回退行情缓存，再回退每日 K 线缓存，并标记 stale=True 告知前端数据可能延迟。
    """
    # 免费体验代码可免订阅拉真实行情；其余仍需 Pro
    if not _is_free_preview_symbol(getattr(req, "symbol", "") or ""):
        _require_pro(authorization)
    _rate_check(authorization, request, "quote", 20, 60)
    # 命中短时分析结果缓存：直接返回（同一标的重复打开详情页秒开）
    # 若缓存 K 线过少（旧逻辑/残缺数据），忽略缓存并重新拉取
    _quote_cache_started = time.perf_counter()
    cached_hit = cache.get_quote_cache(req.symbol)
    _log_api_stage("quote", "quote_cache_read", _quote_cache_started)
    _force = bool(getattr(req, "force", False))
    if (cached_hit and not _force
            and isinstance(cached_hit, dict)
            and isinstance(cached_hit.get("chart"), dict)
            and (cached_hit.get("chart") or {}).get("candles")):
        _nc = len((cached_hit.get("chart") or {}).get("candles") or [])
        # 少于 250 根仅在具备完整上市历史证明时接受，否则视为旧截断缓存
        _cache_history_ok = (
            _nc >= 250 or _quote_payload_has_complete_ipo_history(cached_hit)
        )
        _cache_date_ok = _quote_payload_is_fresh(cached_hit, req.symbol)
        _cache_schema_ok = _quote_payload_has_current_volume_convergence(cached_hit)
        if _cache_history_ok and _cache_date_ok and _cache_schema_ok:
            cached_hit = _clamp_quote_chart(dict(cached_hit))
            _nc3 = len(((cached_hit.get("chart") or {}).get("candles")) or [])
            if _nc3 >= 250 or _quote_payload_has_complete_ipo_history(cached_hit):
                cached_hit["stale"] = False
                cached_hit["cache_hit"] = True
                cached_hit["action_log"] = _action_log_payload(req.symbol)
                return JSONResponse(content=_to_jsonable(cached_hit),
                                    headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})
        elif _cache_history_ok and not _cache_date_ok:
            # 保留旧缓存作为行情源失败时的 stale fallback，但绝不把它当新鲜数据返回。
            _log_api_stage("quote", "quote_cache_stale_rejected", time.perf_counter(),
                           outcome="stale", rows=_nc)
        elif _cache_history_ok and not _cache_schema_ok:
            # Old quote payloads can contain stale geometry and lack price scores.
            # Force one recomputation from K-line data after a response-schema upgrade.
            _log_api_stage("quote", "quote_cache_schema_rejected", time.perf_counter(),
                           outcome="legacy_volume_convergence_schema", rows=_nc)
        else:
            # 短 K 线缓存作废（含历史 15/80 根污染）
            try:
                cache.delete_quote_cache(req.symbol)
            except Exception:
                try:
                    cache.set_quote_cache(req.symbol, None)
                except Exception:
                    pass
    # force 刷新不仅要绕过分析结果缓存，还必须清除 DataFetcher 的短时 K 线缓存。
    # 否则 fetch() 可能在 120 秒 TTL 内直接返回旧的同日价格，造成“强制更新”仍显示旧价。
    if _force:
        invalidate_kline_cache(req.symbol)
        _log_api_stage("quote", "kline_memory_cache_invalidated", time.perf_counter(),
                       outcome="force", rows=0)

    def _quote_fetch_df():
        _days = CHART_BARS
        df0 = fetcher.fetch(req.symbol, _days)
        if df0 is None or (len(df0) < 200 and not _quote_df_has_complete_ipo_history(df0, req.symbol)):
            try:
                invalidate_kline_cache(req.symbol)
            except Exception:
                pass
            df0 = fetcher.fetch(req.symbol, CHART_BARS)
        return df0

    _fetch_started = time.perf_counter()
    try:
        df = await asyncio.to_thread(_run_heavy, _quote_fetch_df)
        _log_api_stage("quote", "market_data_fetch", _fetch_started,
                       outcome="ok", rows=len(df) if df is not None else 0)
        source = "live"
        try:
            _last_bar_date = df["date"].iloc[-1] if df is not None and len(df) and "date" in df.columns else None
            from data_fetcher import quote_cache_is_fresh
            stale = not quote_cache_is_fresh(_last_bar_date, req.symbol)
            _log_api_stage(
                "quote", "market_data_freshness", time.perf_counter(),
                outcome="stale" if stale else "fresh", rows=len(df) if df is not None else 0,
            )
        except Exception:
            stale = True
            _log_api_stage("quote", "market_data_freshness", time.perf_counter(),
                           outcome="unknown_stale")
    except Exception as e:
        _log_api_stage("quote", "market_data_fetch", _fetch_started, outcome="error")
        # 第一层兜底：直接用此前缓存的完整行情分析结果
        cached = cache.get_quote_cache(req.symbol)
        if cached and isinstance(cached, dict):
            _nc2 = len(((cached.get("chart") or {}).get("candles")) or [])
            if ((_nc2 >= 250 or _quote_payload_has_complete_ipo_history(cached))
                    and _quote_payload_has_current_volume_convergence(cached)):
                cached = _clamp_quote_chart(dict(cached))
                cached["stale"] = True
                cached["action_log"] = _action_log_payload(req.symbol)
                return JSONResponse(content=_to_jsonable(cached),
                                    headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})
            try:
                cache.delete_quote_cache(req.symbol)
            except Exception:
                pass
        # 第二层兜底：用缓存的每日 K 线重建 DataFrame
        stored = cache.get_daily_cache(req.symbol)
        df = _df_from_stored(stored) if stored else None
        if df is None or len(df) < 5:
            raise _client_http_error(400, "获取数据失败且无缓存，请稍后重试", e)
        source = "cache"
        stale = True

    if len(df) < 5:
        raise HTTPException(400, f"数据不足: 仅{len(df)}根K线，无法分析")
    # 常规标的继续补足长历史；已确认完整的新股历史不因根数不足而重复强拉
    if len(df) < 250 and not _quote_df_has_complete_ipo_history(df, req.symbol):
        try:
            invalidate_kline_cache(req.symbol)
            cache.delete_quote_cache(req.symbol)
        except Exception:
            pass
        try:
            df2 = fetcher.fetch(req.symbol, CHART_BARS)
            if df2 is not None and len(df2) > len(df):
                df = df2
        except Exception:
            pass

    # 筹码峰直接复用主行情 DataFrame，不再单独请求500日历史。
    # 实时成功时，把每日 K 线写入缓存层（供回测 / 指标分析 / 容错）
    if source == "live" and not stale and df is not None and (len(df) >= 180 or _quote_df_has_complete_ipo_history(df, req.symbol)):
        try:
            _daily_store_started = time.perf_counter()
            daily_store.store_daily_bars(req.symbol, df, source=source)
            _log_api_stage("quote", "daily_bars_cache_write", _daily_store_started)
        except Exception:
            pass

    # 固定保留最近 300 根，避免 meta 出现 400、图却 300 的不一致
    if df is not None and len(df) > CHART_BARS:
        df = df.tail(CHART_BARS).reset_index(drop=True)

    _analysis_started = time.perf_counter()
    strategy = FujimotoStrategy(total_capital=100000)
    # Fibonacci history analysis is CPU-heavy; keep it off the event loop so
    # unrelated async API requests (e.g. /api/profile) remain responsive.
    result = await asyncio.to_thread(
        _run_quote_strategy_analysis, strategy, df, _analysis_started
    )
    _log_api_stage("quote", "strategy_analyze", _analysis_started, rows=len(df))

    _nine_started = time.perf_counter()
    nine_turn = calc_nine_turn_display(df)
    _log_api_stage("quote", "nine_turn_display", _nine_started, rows=len(df))

    _extra_started = time.perf_counter()
    extra = _extra_metrics(df, req.symbol)
    _log_api_stage("quote", "extra_metrics", _extra_started, rows=len(df))
    _log_api_stage("quote", "analysis_calculation", _analysis_started, rows=len(df))

    # 本地映射行业/简介：随 quote 一并返回，避免前端再等一轮 /api/profile
    _metadata_started = time.perf_counter()
    _ind = None
    _biz = None
    try:
        from data_fetcher import STOCK_META
        _m = STOCK_META.get(str(req.symbol).upper()) or STOCK_META.get(str(req.symbol))
        if _m:
            _ind = _m.get("industry")
            _biz = _m.get("desc")
        if not _ind:
            def _fetch_industry():
                worker = DataFetcher()
                try:
                    return worker.fetch_industry(req.symbol)
                finally:
                    worker.session.close()

            _ind = await asyncio.to_thread(_fetch_industry)
        if not _biz:
            # 仅在映射缺失时才走网络；常见标的不额外耗时
            pass
    except Exception:
        pass
    _log_api_stage("quote", "industry_metadata", _metadata_started,
                   outcome="ok" if _ind or _biz else "fallback_or_empty")

    _chart_started = time.perf_counter()
    chart_payload = df_to_chart_json(
        df, result, show_last=CHART_BARS
    )
    _log_api_stage("quote", "chart_serialization", _chart_started, rows=len(df))
    _volume_started = time.perf_counter()
    volume_payload = _safe_volume_convergence(df)
    _log_api_stage("quote", "response_volume_convergence", _volume_started, rows=len(df))
    _data_started = time.perf_counter()
    result_payload = result_to_dict(result)
    _log_api_stage("quote", "result_serialization", _data_started, rows=len(df))
    _serialize_started = time.perf_counter()
    _action_log_started = time.perf_counter()
    action_log_payload = _action_log_payload(req.symbol)
    _log_api_stage("quote", "action_log_read", _action_log_started)
    payload = _to_jsonable({
        "success": True,
        "symbol": req.symbol,
        "stale": stale,
        "data": result_payload,
        "chart": chart_payload,
        "nine_turn": nine_turn,
        "high_low": extra["high_low"],
        "valuation": extra["valuation"],
        "volume_convergence": volume_payload,
        "industry": _ind,
        "business_summary": _biz,
        "meta": {
            "rows": len(df),
            "last_close": round(float(df['close'].iloc[-1]), 2),
            "start_date": df['date'].iloc[0].strftime('%Y-%m-%d') if 'date' in df.columns else "",
            "end_date": df['date'].iloc[-1].strftime('%Y-%m-%d') if 'date' in df.columns else "",
            "listing_date": (getattr(df, "attrs", {}) or {}).get("listing_date"),
        },
        "action_log": action_log_payload,
    })
    _log_api_stage("quote", "response_json_conversion", _serialize_started, rows=len(df))

    payload = _clamp_quote_chart(payload)

    # 常规历史缓存阈值仍为250根；可信且完整的新股历史允许少于250根缓存。
    if source == "live" and not stale:
        try:
            _cn = len(((payload.get("chart") or {}).get("candles")) or [])
            if _cn >= 250 or _quote_payload_has_complete_ipo_history(payload):
                _quote_cache_write_started = time.perf_counter()
                cache.set_quote_cache(req.symbol, payload)
                _log_api_stage("quote", "quote_cache_write", _quote_cache_write_started)
            else:
                cache.delete_quote_cache(req.symbol)
        except Exception:
            pass

    # 已登录用户：把本次分析结果写入分析历史（关联 user + symbol），失败不阻断主流程
    user = auth.get_optional_user(authorization)
    if user:
        try:
            record = {
                "symbol": req.symbol.upper(),
                "data": payload["data"],
                "nine_turn": payload["nine_turn"],
                "high_low": payload["high_low"],
                "valuation": payload["valuation"],
                "meta": payload["meta"],
            }
            _history_write_started = time.perf_counter()
            analysis_store.add(user["id"], req.symbol, "", record, _bearer(authorization))
            _log_api_stage("quote", "analysis_history_write", _history_write_started)
        except Exception:
            pass

    return JSONResponse(content=_to_jsonable(payload),
                        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})


# 同一进程内同一标的只允许一个 quote 计算任务；等待者在锁内重新检查缓存。
_QUOTE_LOCKS = {}
_QUOTE_LOCKS_GUARD = threading.Lock()


def _quote_lock_for(symbol: str):
    key = _norm_sym(symbol)
    with _QUOTE_LOCKS_GUARD:
        lock = _QUOTE_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _QUOTE_LOCKS[key] = lock
        # 控制长期运行进程中的锁表大小；只回收当前未持有的锁。
        if len(_QUOTE_LOCKS) > 256:
            for old_key, old_lock in list(_QUOTE_LOCKS.items()):
                if old_key != key and not old_lock.locked():
                    _QUOTE_LOCKS.pop(old_key, None)
                    if len(_QUOTE_LOCKS) <= 192:
                        break
        return lock


@app.post("/api/quote")
async def get_quote(req: QuoteRequest, request: Request = None,
                    authorization: Optional[str] = Header(None)):
    lock = _quote_lock_for(req.symbol)
    waited = lock.locked()
    async with lock:
        # 同一标的并发请求的等待者复用先行请求写入的缓存，不再次强制拉行情。
        effective_req = req
        if waited and req.force:
            effective_req = req.copy(update={"force": False})
        return await _get_quote_unlocked(effective_req, request, authorization)


# ================================================================
#  每日行情存储 API（回测 / 指标分析）
# ================================================================
@app.get("/api/daily/{symbol}")
async def get_daily(symbol: str, limit: int = Query(0, description="0=全部，>0 取最近 N 天")):
    """取回某标的已存储的每日行情，用于数据回测与指标分析。"""
    rows = daily_store.get_stored_daily(symbol, limit=limit or None)
    return {
        "success": True,
        "symbol": symbol,
        "count": len(rows),
        "data": rows,
    }


# ================================================================
#  长期价值指标 API（只读财务冷备，不进入行情请求链路）
# ================================================================
@app.get("/api/long-term-value/{symbol}")
async def get_long_term_value(
    symbol: str,
    price: Optional[float] = Query(None, gt=0, description="行情接口返回的最新收盘价"),
    request: Request = None,
    authorization: Optional[str] = Header(None),
):
    """从独立财务冷备读取年度记录；价格由前端复用已有行情结果传入。"""
    from long_term_value_service import (
        build_long_term_value_payload,
        load_financial_snapshot,
        normalize_financial_ticker,
    )

    ticker = normalize_financial_ticker(symbol)
    if not ticker:
        raise HTTPException(status_code=400, detail="暂不支持该标的的长期财务分析")
    if not _is_free_preview_symbol(symbol):
        _require_pro(authorization)
    _rate_check(authorization, request, "long_term_value", 30, 60)

    try:
        snapshot = await asyncio.to_thread(load_financial_snapshot, ticker)
        payload = build_long_term_value_payload(snapshot, current_price=price)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return _to_jsonable({"success": True, **payload})


# ================================================================
#  自选看板 API（按用户）
# ================================================================

def merge_free_preview_price_rows(rows: list) -> None:
    """后台补价后写回未登录 free-preview 进程缓存（只升不降）。"""
    global _FREE_PREVIEW_CACHE
    try:
        _FREE_PREVIEW_CACHE
    except NameError:
        _FREE_PREVIEW_CACHE = {"ts": 0, "data": None}
    if not rows or not isinstance(_FREE_PREVIEW_CACHE.get("data"), dict):
        return
    try:
        from watchlist import _row_fresher, _row_is_date_fresh, _tag_stocks_date_freshness
        data = dict(_FREE_PREVIEW_CACHE["data"])
        stocks = list(data.get("stocks") or [])
        by = {str(r.get("code")).upper(): r for r in rows if r and r.get("code")}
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
            merged = _row_fresher(merged, s)
            merged["date_fresh"] = _row_is_date_fresh(merged, cu)
            new_stocks.append(merged)
        tagged, stale = _tag_stocks_date_freshness(new_stocks)
        data["stocks"] = tagged
        data["date_stale_count"] = len(stale)
        data["cache_date_stale"] = len(stale) > 0
        import time as _t
        _FREE_PREVIEW_CACHE = {"ts": _t.time(), "data": data}
    except Exception:
        pass


@app.get("/api/watchlist/free-preview")
async def watchlist_free_preview(request: Request, refresh: bool = False, hard: bool = False):
    """免费/未登录固定两只真实行情；与登录看板同一套日期新鲜度与防回退逻辑。"""
    _rate_check(None, request, "free_preview", 30, 60)
    # 手动刷新更严：每分钟最多 6 次，避免打挂实例
    if refresh:
        _rate_check(None, request, "free_preview_refresh", 6, 60)
    import time as _time
    from watchlist import (
        _status_dict_cached, _row_is_date_fresh, _row_fresher, _bar_date_str,
    )

    items = [
        ("AAPL", "苹果"),
        ("TSLA", "特斯拉"),
    ]
    global _FREE_PREVIEW_CACHE
    try:
        _FREE_PREVIEW_CACHE
    except NameError:
        _FREE_PREVIEW_CACHE = {"ts": 0, "data": None}

    now = _time.time()
    # 短缓存命中：若两只均已最新则直接返回；否则当作未命中重算
    if (not refresh) and _FREE_PREVIEW_CACHE.get("data") and (now - float(_FREE_PREVIEW_CACHE.get("ts") or 0) < 6 * 3600):
        payload = dict(_FREE_PREVIEW_CACHE["data"])
        stocks0 = payload.get("stocks") or []
        all_fresh = bool(stocks0) and all(
            isinstance(s, dict) and _row_is_date_fresh(s, s.get("code") or "")
            for s in stocks0
        )
        if all_fresh:
            payload["cached"] = True
            payload["data_source"] = "free_preview_cache"
            payload["cache_date_stale"] = False
            payload["date_stale_count"] = 0
            return JSONResponse(content=_to_jsonable(payload),
                                headers={"Cache-Control": "no-store, max-age=0"})
        # 缓存里有旧日期：先标记返回，同时后台只补价/日期写回缓存（避免重登再读旧）
        try:
            from watchlist import _schedule_price_date_refresh, _tag_stocks_date_freshness
            tagged, stale = _tag_stocks_date_freshness(stocks0)
            payload["stocks"] = tagged
            payload["cache_date_stale"] = True
            payload["date_stale_count"] = len(stale)
            payload["cached"] = True
            payload["data_source"] = "free_preview_cache_stale"
            _schedule_price_date_refresh("__free_preview__", stale)
            # 仍继续同步拉新，尽量本次就返回新日期
        except Exception:
            pass
        # 缓存里有旧日期 → 继续往下强制刷新

    # 连续手动刷新 / hard：对非最新代码清 STATUS+K线
    try:
        from watchlist import _note_force_streak, _hard_purge_stale_symbols
        _streak = _note_force_streak("__free_preview__", bool(refresh))
        if hard or (refresh and _streak >= 2):
            hard = True
            prev_stocks = ((_FREE_PREVIEW_CACHE.get("data") or {}).get("stocks") or [])
            purged = _hard_purge_stale_symbols(prev_stocks or items)
            try:
                _FREE_PREVIEW_CACHE["ts"] = 0  # 失效进程缓存时间戳，强制重写
            except Exception:
                pass
    except Exception:
        hard = bool(hard)

    # 手动刷新：清空进程缓存 + STATUS，避免立刻返回旧 free_preview 缓存
    prev_by = {}
    try:
        for s in ((_FREE_PREVIEW_CACHE.get("data") or {}).get("stocks") or []):
            if isinstance(s, dict) and s.get("code"):
                prev_by[str(s["code"]).upper()] = dict(s)
    except Exception:
        prev_by = {}
    if refresh or hard:
        try:
            from watchlist import _STATUS_CACHE
            from data_fetcher import invalidate_kline_cache
            for code, _ in items:
                cu = str(code).upper()
                _STATUS_CACHE.pop(cu, None)
                try:
                    invalidate_kline_cache(code)
                    invalidate_kline_cache(cu)
                except Exception:
                    pass
            _FREE_PREVIEW_CACHE = {"ts": 0, "data": None}
        except Exception:
            pass

    def _build_free_rows():
        stocks_local = []
        for code, name in items:
            try:
                need_live = bool(refresh or hard or not _row_is_date_fresh(prev_by.get(str(code).upper()) or {}, code))
                row = _status_dict_cached(code, name, 300, force_live=bool(need_live))
                if isinstance(row, dict):
                    row = dict(row)
                    prev = prev_by.get(str(code).upper())
                    if prev and (refresh or hard):
                        px = row.get("price")
                        if px in (None, "", "-", "…") and prev.get("price") not in (None, "", "-", "…"):
                            row = dict(prev)
                            row["data_source"] = "free_preview_fallback"
                    elif prev:
                        row = _row_fresher(row, prev)
                    row["pending"] = False
                    row["demo"] = False
                    row["free_fixed"] = True
                    stocks_local.append(row)
            except Exception as e:
                prev = prev_by.get(str(code).upper())
                if prev and prev.get("price") not in (None, "", "-", "…"):
                    p = dict(prev)
                    p["free_fixed"] = True
                    stocks_local.append(p)
                else:
                    stocks_local.append({
                        "code": code, "name": name, "market": "美股",
                        "price": "-", "error": str(e)[:40], "pending": False, "free_fixed": True,
                    })
        return stocks_local
    stocks = await asyncio.to_thread(_build_free_rows)

    # 轻量：未最新已在上面 force_live；不再同步跑完整 verify（避免未登录刷新卡住）
    def _sum_stocks(stocks_list):
        summary = {"即将上涨关注": 0, "上涨见顶关注": 0, "下跌观望": 0, "error": 0}
        for s in stocks_list:
            if not isinstance(s, dict):
                continue
            if s.get("error"):
                summary["error"] += 1
                summary["下跌观望"] += 1
                continue
            sig = (s.get("signal") or "").strip()
            act = (s.get("action") or "").strip()
            if sig == "即将上涨关注" or act in ("关注买入", "阶梯抄底关注"):
                summary["即将上涨关注"] += 1
            elif sig == "上涨见顶关注" or act in ("关注卖出", "阶梯止盈关注"):
                summary["上涨见顶关注"] += 1
            else:
                summary["下跌观望"] += 1
        summary["count"] = len(stocks_list)
        summary["free_preview"] = True
        return summary

    # 仅当整体不比旧缓存更旧时才写入进程缓存
    data = {
        "success": True,
        "stocks": stocks,
        "count": len(stocks),
        "total": len(stocks),
        "computing": False,
        "free_preview": True,
        "updated_at": _time.strftime("%Y-%m-%d %H:%M:%S"),
        "notes": {},
        "summary": _sum_stocks(stocks),
        "cached": False,
    }
    try:
        from watchlist import _tag_stocks_date_freshness, _row_usable, _row_richness
        old_stocks = ((_FREE_PREVIEW_CACHE.get("data") or {}).get("stocks") or [])
        merged_store = []
        old_map = {str(s.get("code")).upper(): s for s in old_stocks if isinstance(s, dict)}
        # 若本次清空了进程缓存，仍可用 prev_by（本函数上文）兜底完整行
        for s in stocks:
            cu = str((s or {}).get("code") or "").upper()
            prev = old_map.get(cu) or prev_by.get(cu)
            if prev and _row_usable(prev) and not _row_usable(s):
                # 实拉失败/半残：保留上一份完整指标，避免缓存被空行污染
                keep = dict(prev)
                keep["free_fixed"] = True
                keep["data_source"] = "free_preview_kept_full"
                merged_store.append(keep)
            elif prev:
                merged_store.append(_row_fresher(s, prev))
            else:
                merged_store.append(s)
        tagged, stale = _tag_stocks_date_freshness(merged_store)
        data["stocks"] = tagged
        data["summary"] = _sum_stocks(tagged)
        data["date_stale_count"] = len(stale)
        data["cache_date_stale"] = len(stale) > 0
        # 有至少一只可用才写进程缓存，避免把双空行锁进 6h 缓存
        if any(_row_usable(s) for s in tagged if isinstance(s, dict)):
            _FREE_PREVIEW_CACHE = {"ts": now, "data": data}
        if stale:
            from watchlist import _schedule_price_date_refresh
            _schedule_price_date_refresh("__free_preview__", stale)
    except Exception:
        _FREE_PREVIEW_CACHE = {"ts": now, "data": data}

    return JSONResponse(content=_to_jsonable(data),
                        headers={"Cache-Control": "no-store, max-age=0"})



class VerifyFreshRequest(BaseModel):
    symbols: list = []  # [{code,name}] 或 ["AAPL",...]


@app.post("/api/watchlist/verify-fresh")
async def watchlist_verify_fresh(req: VerifyFreshRequest, request: Request = None,
                                 authorization: Optional[str] = Header(None)):
    """刷新完成后二次校验：未达最新交易日的代码强制实拉，并返回 data_source 便于定位缓存/接口。"""
    if not _is_free_preview_symbol(""):  # always rate-limit lightly
        pass
    _rate_check(authorization, request, "verify_fresh", 30, 60)
    from watchlist import verify_and_refresh_symbols
    items = []
    for s in (req.symbols or []):
        if isinstance(s, dict):
            items.append((s.get("code") or s.get("symbol"), s.get("name") or ""))
        else:
            items.append((s, str(s)))
    # 未传则用当前用户自选
    if not items:
        user = auth.get_optional_user(authorization)
        if user:
            try:
                token = _bearer(authorization) if authorization else ""
                for it in watchlist_store.get_all(user["id"], token or None):
                    items.append((it.get("symbol"), it.get("name") or ""))
            except Exception:
                pass
    if not items:
        return {"success": True, "stocks": [], "details": [], "fresh_count": 0, "stale_count": 0}
    out = await asyncio.to_thread(verify_and_refresh_symbols, items[:80])
    return out


@app.get("/api/watchlist")
async def get_watchlist(refresh: bool = False, hard: bool = False,
                        user: Optional[dict] = Depends(_optional_user),
                        authorization: Optional[str] = Header(None),
                        request: Request = None):
    """获取自选看板。已登录用其自选（按用户排序、附带备注），未登录回退默认看板。

    refresh=1 时强制后台重新计算；hard=1（或短时间内连续两次 refresh）对仍非最新日期的代码清缓存强拉。
    """
    # 读缓存不严限；手动刷新限流
    if refresh:
        _rate_check(authorization, request, "watchlist_refresh", 6, 60)
        if hard:
            _rate_check(authorization, request, "watchlist_hard", 3, 60)
    user_id = user["id"] if user else None
    # 带了登录头但用户还没解析出来：不要回未登录样例清单，避免打开页面先闪 7 只样例
    if user_id is None and authorization:
        return {
            "success": True,
            "computing": False,
            "stocks": [],
            "count": 0,
            "total": 0,
            "summary": {},
            "user_scoped": False,
            "auth_pending": True,
            "empty": True,
        }
    try:
        is_admin = bool(user and (user.get("is_admin") or False))
        # 若 profile 里才有 is_admin，尽量补一次
        if user and not is_admin:
            try:
                import user_store
                p = await asyncio.to_thread(
                    user_store.get_or_create_profile,
                    user["id"],
                    user.get("email") or "",
                )
                is_admin = bool(p.get("is_admin"))
            except Exception:
                pass
        token = _bearer(authorization) if authorization else ""
        # 一次读取同时供看板计算、排序和备注使用，避免重复访问 Supabase。
        items = None
        if user_id:
            _watchlist_read_started = time.perf_counter()
            try:
                def _read_watchlist_items():
                    _log_api_stage("watchlist", "user_list_worker_queue_wait", _watchlist_read_started)
                    return watchlist_store.get_all(user_id, token or None)

                items = await asyncio.to_thread(_read_watchlist_items)
                _log_api_stage(
                    "watchlist", "user_list_read", _watchlist_read_started,
                    outcome="empty" if not items else "ok", rows=len(items or []),
                )
            except Exception as exc:
                _log_api_stage(
                    "watchlist", "user_list_read", _watchlist_read_started,
                    outcome=f"error_{type(exc).__name__}",
                )
                items = None
        data = await asyncio.to_thread(
            get_watchlist_status,
            user_id,
            force=refresh,
            is_admin=is_admin,
            access_token=token or None,
            hard=bool(hard),
            watchlist_items=items,
        )
        data["user_scoped"] = user_id is not None
        if not isinstance(data.get("stocks"), list):
            data["stocks"] = []
        if user_id:
            try:
                rows = items if items is not None else []
                order = [i["symbol"] for i in rows if i.get("symbol")]
                notes = {i["symbol"]: (i.get("note") or "") for i in rows if i.get("symbol")}
                if order and data["stocks"]:
                    rank = {s: i for i, s in enumerate(order)}
                    data["stocks"].sort(key=lambda x: rank.get(x.get("code"), 1 << 30))
                data["notes"] = notes
                if not order:
                    if is_admin or data.get("stocks"):
                        # 管理员默认池 / 读库降级精简默认：保留已计算结果
                        data["empty"] = False
                        data["default_board"] = True
                    else:
                        data["empty"] = True
                        data["stocks"] = []
                        data["count"] = 0
                        data["total"] = 0
                        data["computing"] = False
            except Exception:
                data.setdefault("notes", {})
        return JSONResponse(content=_to_jsonable(data),
                            headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})
    except Exception as e:
        raise _client_http_error(500, "获取自选列表失败，请稍后重试", e)


class WatchAddRequest(BaseModel):
    symbol: str
    name: str = ""



class WatchStatusOneRequest(BaseModel):
    symbol: str
    name: str = ""


@app.get("/api/watchlist/action-log")
async def get_watchlist_action_log(symbol: str = "", authorization: Optional[str] = Header(None),
                                   request: Request = None):
    """按代码返回最近若干个交易日的操盘建议快照（全站同一套规则，非账户私有）。"""
    _rate_check(authorization, request, "action_log", 30, 60)
    sym = (symbol or "").strip().upper()
    if not sym:
        raise HTTPException(400, "缺少 symbol")
    try:
        import cache as _cache
        rows = _cache.get_action_log(sym) or []
        # Close prices are display-only metadata from already cached daily bars.
        # Keep the persisted action price unchanged as the original signal-time price.
        try:
            daily_bars = _cache.get_daily_cache(sym) or []
        except Exception:
            daily_bars = []
        close_by_date = {
            str(bar.get("trade_date") or bar.get("date") or "")[:10]: bar.get("close")
            for bar in daily_bars
            if isinstance(bar, dict)
            and str(bar.get("trade_date") or bar.get("date") or "")[:10]
            and bar.get("close") is not None
        }
        rows = [
            {**row, "close_price": close_by_date.get(str(row.get("date") or "")[:10])}
            for row in rows
            if isinstance(row, dict)
        ]
    except Exception:
        rows = []
    return {"success": True, "symbol": sym, "rows": rows}


@app.post("/api/watchlist/status-one")
async def watchlist_status_one(req: WatchStatusOneRequest, request: Request,
                               user: dict = Depends(auth.get_current_user),
                               authorization: Optional[str] = Header(None)):
    """只计算一只自选的完整看板指标，供增删后局部刷新，避免全表重算。"""
    _rate_check(authorization, request, "watchlist_status_one", 40, 60)
    raw = (req.symbol or "").strip()
    if not raw:
        raise HTTPException(400, "代码不能为空")
    name = (req.name or "").strip()
    try:
        norm = symbols.normalize_symbol(raw)
        code = norm.get("symbol") or raw
    except Exception:
        code = raw
    if not name:
        try:
            name = fetcher.lookup_name(code) or name
        except Exception:
            pass
    from watchlist import _status_dict_cached
    row = await asyncio.to_thread(_status_dict_cached, code, name or code, 200, True)
    if not isinstance(row, dict):
        row = {"code": code, "name": name or code, "error": "计算失败"}
    return JSONResponse(content=_to_jsonable({"success": True, "stock": row}),
                        headers={"Cache-Control": "no-store"})


@app.post("/api/watchlist/add")
async def watchlist_add(req: WatchAddRequest, request: Request,
                        user: dict = Depends(auth.get_current_user),
                        authorization: Optional[str] = Header(None)):
    """添加自选（需登录）。支持「代码」或「名称」输入；多市场自动归一化。"""
    _rate_check(authorization, request, "watchlist_add", 30, 60)
    raw = (req.symbol or "").strip()
    if not raw:
        raise HTTPException(400, "代码/名称不能为空")
    name = (req.name or "").strip()
    # 常见别名（谷歌/Google → GOOGL）
    _ALIASES = {
        "谷歌": "GOOGL", "GOOGLE": "GOOGL", "ALPHABET": "GOOGL",
        "谷歌A": "GOOGL", "谷歌C": "GOOG", "GOOG": "GOOG", "GOOGL": "GOOGL",
        "VIX": "^VIX", "波动率指数": "^VIX",
        "SPX": "^GSPC", "GSPC": "^GSPC", "标普500": "^GSPC",
        "DJI": "^DJI", "道琼斯": "^DJI",
        "IXIC": "^IXIC", "纳斯达克": "^IXIC",
    }
    alias_key = raw.strip().upper() if symbols.is_code_like(raw) else raw.strip()
    if alias_key in _ALIASES or raw.strip() in _ALIASES:
        mapped = _ALIASES.get(alias_key) or _ALIASES.get(raw.strip())
        if mapped:
            raw = mapped
            if not name:
                name = {"GOOGL": "谷歌", "GOOG": "谷歌", "^VIX": "波动率指数", "^GSPC": "标普500", "^DJI": "道琼斯", "^IXIC": "纳斯达克"}.get(mapped, name)
    # 代码型（不含中文）直接当作代码；否则视为名称，走搜索解析
    if not symbols.is_code_like(raw):
        try:
            hits = fetcher.search(raw)
            if hits:
                raw = hits[0]["code"]
                name = name or hits[0].get("name", "")
        except Exception:
            pass
    norm = symbols.normalize_symbol(raw)
    if not norm.get("symbol"):
        raise HTTPException(400, "无法识别的股票代码")
    if not name:
        try:
            name = fetcher.lookup_name(norm["symbol"]) or ""
        except Exception:
            name = ""
    try:
        ok = watchlist_store.add(user["id"], norm["symbol"], name, norm["market"], "",
                                 _bearer(authorization))
    except Exception as e:
        raise HTTPException(400, f"写入自选失败：{str(e)[:120]}")
    if not ok:
        raise HTTPException(400, "添加失败，请稍后重试")
    try:
        invalidate_user_cache(user["id"])
    except Exception:
        pass
    return {"success": True, "symbol": norm["symbol"], "name": name, "market": norm["market"]}


@app.delete("/api/watchlist/remove")
async def watchlist_remove(symbol: str = Query(...), user: dict = Depends(auth.get_current_user),
                           authorization: Optional[str] = Header(None)):
    """删除自选（需登录）。"""
    symbol = (symbol or "").strip().upper()
    ok = watchlist_store.remove(user["id"], symbol, _bearer(authorization))
    try:
        invalidate_user_cache(user["id"])
    except Exception:
        pass
    return {"success": ok, "symbol": symbol}


class WatchAiChatRequest(BaseModel):
    message: str = ""


def _resolve_symbol_for_watch(raw: str) -> dict:
    """把用户输入（代码或名称）解析为 {symbol, name, market}。失败返回空。"""
    raw = (raw or "").strip()
    if not raw:
        return {}
    name = ""
    _ALIASES = {
        "谷歌": "GOOGL", "GOOGLE": "GOOGL", "ALPHABET": "GOOGL",
        "谷歌A": "GOOGL", "谷歌C": "GOOG",
        "特斯拉": "TSLA", "TESLA": "TSLA",
        "苹果": "AAPL", "APPLE": "AAPL",
        "英伟达": "NVDA", "NVIDIA": "NVDA",
        "微软": "MSFT", "MICROSOFT": "MSFT",
        "亚马逊": "AMZN", "AMAZON": "AMZN",
        "伊利": "600887", "伊利股份": "600887",
        "VIX": "^VIX", "波动率指数": "^VIX",
        "SPX": "^GSPC", "标普500": "^GSPC", "标普": "^GSPC",
        "DJI": "^DJI", "道琼斯": "^DJI",
        "IXIC": "^IXIC", "纳斯达克": "^IXIC",
    }
    key = raw.upper() if symbols.is_code_like(raw) else raw
    if key in _ALIASES or raw in _ALIASES:
        mapped = _ALIASES.get(key) or _ALIASES.get(raw)
        if mapped:
            raw = mapped
            name = {"GOOGL": "谷歌", "TSLA": "特斯拉", "AAPL": "苹果", "NVDA": "英伟达",
                    "MSFT": "微软", "AMZN": "亚马逊", "600887": "伊利股份",
                    "^VIX": "波动率指数", "^GSPC": "标普500", "^DJI": "道琼斯", "^IXIC": "纳斯达克"}.get(mapped, "")
    if not symbols.is_code_like(raw):
        try:
            hits = fetcher.search(raw)
            if hits:
                raw = hits[0]["code"]
                name = name or hits[0].get("name", "")
        except Exception:
            pass
    norm = symbols.normalize_symbol(raw)
    if not norm.get("symbol"):
        return {}
    if not name:
        try:
            name = fetcher.lookup_name(norm["symbol"]) or ""
        except Exception:
            name = ""
    return {"symbol": norm["symbol"], "name": name, "market": norm.get("market", "")}


def _parse_watch_intent(message: str, current: list) -> dict:
    """规则优先解析增删查意图。返回 {intent, symbols, reply}。"""
    text = (message or "").strip()
    low = text.lower()
    # 查询
    if any(k in text for k in ("我的自选", "所有自选", "自选列表", "有哪些", "看一下自选", "列出")) or low in ("list", "ls"):
        return {"intent": "list", "symbols": [], "reply": ""}
    # 删除
    if any(k in text for k in ("删除", "移除", "去掉", "取消", "删掉")) or low.startswith(("remove ", "delete ", "del ")):
        # 提取可能的代码/名称
        cleaned = re.sub(r"(删除|移除|去掉|取消|删掉|自选|股票|代码)", " ", text)
        cleaned = re.sub(r"(?i)\b(remove|delete|del)\b", " ", cleaned)
        parts = [p.strip() for p in re.split(r"[,，、\s]+", cleaned) if p.strip()]
        return {"intent": "remove", "symbols": parts, "reply": ""}
    # 添加
    if any(k in text for k in ("添加", "加入", "增加", "加上", "关注")) or low.startswith(("add ", "加 ")):
        cleaned = re.sub(r"(添加|加入|增加|加上|关注|自选|股票|代码|帮我|请)", " ", text)
        cleaned = re.sub(r"(?i)\badd\b", " ", cleaned)
        parts = [p.strip() for p in re.split(r"[,，、\s]+", cleaned) if p.strip()]
        return {"intent": "add", "symbols": parts, "reply": ""}
    return {"intent": "query", "symbols": [], "reply": ""}


@app.post("/api/watchlist/ai-chat")
async def watchlist_ai_chat(req: WatchAiChatRequest, request: Request,
                            user: dict = Depends(auth.get_current_user),
                            authorization: Optional[str] = Header(None)):
    """自然语言管理自选：添加 / 删除 / 列出。需登录。"""
    _rate_check(authorization, request, "watchlist_ai", 20, 60)
    msg = (req.message or "").strip()
    if not msg:
        raise HTTPException(400, "请输入内容")
    if len(msg) > 500:
        raise HTTPException(400, "内容过长")

    token = _bearer(authorization)
    try:
        items = watchlist_store.get_all(user["id"], token) or []
    except Exception:
        items = []
    current = [{"symbol": it.get("symbol"), "name": it.get("name") or ""} for it in items]

    # 规则解析优先（稳定、快）；AI 仅在意图不清时辅助
    parsed = _parse_watch_intent(msg, current)
    intent = parsed.get("intent") or "query"
    raw_syms = parsed.get("symbols") or []

    # 意图不清时尝试 AI
    if intent == "query" and ai_client.available():
        try:
            sys_p = (
                "你是自选股管理助手。用户会用中文或英文说想添加、删除或查看自选。"
                "只返回 JSON，不要其他文字。格式："
                '{"intent":"add|remove|list|query","symbols":["代码或名称"],"reply":"一句话回复"}'
                "。symbols 只放股票代码或中文名称，不要放动词。"
                f"当前自选：{json.dumps(current, ensure_ascii=False)[:800]}"
            )
            ai_text = await asyncio.to_thread(ai_client.chat, sys_p, msg, 400, 0.1)
            m = re.search(r"\{.*\}", ai_text or "", re.S)
            if m:
                ai_obj = json.loads(m.group(0))
                if ai_obj.get("intent") in ("add", "remove", "list"):
                    intent = ai_obj["intent"]
                    raw_syms = ai_obj.get("symbols") or []
                    parsed["reply"] = ai_obj.get("reply") or ""
        except Exception:
            pass

    added, removed, failed = [], [], []
    if intent == "add":
        for raw in raw_syms[:10]:
            resolved = await asyncio.to_thread(_resolve_symbol_for_watch, raw)
            if not resolved:
                failed.append(raw)
                continue
            try:
                ok = watchlist_store.add(
                    user["id"], resolved["symbol"], resolved.get("name") or "",
                    resolved.get("market") or "", "", token,
                )
                if ok:
                    added.append(resolved)
                else:
                    failed.append(raw)
            except Exception:
                failed.append(raw)
        try:
            invalidate_user_cache(user["id"])
        except Exception:
            pass
    elif intent == "remove":
        # 先用当前自选做模糊匹配（代码、名称、包含）
        by_code = {str(it.get("symbol") or "").upper(): it for it in items}
        by_name = {}
        for it in items:
            nm = str(it.get("name") or "").strip()
            if nm:
                by_name[nm] = it
                by_name[nm.upper()] = it
        for raw in raw_syms[:10]:
            key = raw.strip()
            hit = by_code.get(key.upper()) or by_name.get(key) or by_name.get(key.upper())
            if not hit:
                # 名称包含匹配
                for nm, it in by_name.items():
                    if key and (key in nm or nm in key):
                        hit = it
                        break
            if not hit:
                # 再尝试解析
                resolved = await asyncio.to_thread(_resolve_symbol_for_watch, key)
                if resolved:
                    hit = by_code.get(resolved["symbol"].upper())
            if not hit:
                failed.append(raw)
                continue
            try:
                ok = watchlist_store.remove(user["id"], hit["symbol"], token)
                if ok:
                    removed.append({"symbol": hit["symbol"], "name": hit.get("name") or ""})
                else:
                    failed.append(raw)
            except Exception:
                failed.append(raw)
        try:
            invalidate_user_cache(user["id"])
        except Exception:
            pass

    # 重新取最新列表
    try:
        latest = watchlist_store.get_all(user["id"], token) or []
    except Exception:
        latest = items
    latest_brief = [{"symbol": it.get("symbol"), "name": it.get("name") or ""} for it in latest]

    # 组织回复
    if intent == "list":
        if not latest_brief:
            reply = "你还没有自选股。可以说「添加 苹果 特斯拉」来加入。"
        else:
            lines = [f"{it['symbol']}" + (f"（{it['name']}）" if it["name"] else "") for it in latest_brief]
            reply = f"你当前有 {len(lines)} 只自选：\n" + "、".join(lines)
    elif intent == "add":
        parts = []
        if added:
            parts.append("已添加：" + "、".join(
                f"{a['symbol']}" + (f"（{a['name']}）" if a.get("name") else "") for a in added
            ))
        if failed:
            parts.append("未识别：" + "、".join(failed))
        reply = "；".join(parts) or "没有识别到要添加的股票。可以说「添加 NVDA 伊利股份」。"
    elif intent == "remove":
        parts = []
        if removed:
            parts.append("已删除：" + "、".join(
                f"{r['symbol']}" + (f"（{r['name']}）" if r.get("name") else "") for r in removed
            ))
        if failed:
            parts.append("未在自选中找到：" + "、".join(failed))
        reply = "；".join(parts) or "没有识别到要删除的股票。"
    else:
        reply = parsed.get("reply") or (
            "我可以帮你管理自选。试试：\n"
            "· 添加 苹果 特斯拉 NVDA\n"
            "· 删除 伊利股份\n"
            "· 我的自选"
        )

    return {
        "success": True,
        "intent": intent,
        "reply": reply,
        "added": added,
        "removed": removed,
        "failed": failed,
        "watchlist": latest_brief,
    }


class WatchReorderRequest(BaseModel):
    order: list = []   # 期望的完整 symbol 顺序


@app.post("/api/watchlist/reorder")
async def watchlist_reorder(request: Request, req: WatchReorderRequest,
                            user: dict = Depends(auth.get_current_user),
                            authorization: Optional[str] = Header(None)):
    """调整自选顺序（需登录）。传入期望的 symbol 顺序列表。"""
    _rate_check(authorization, request, "watchlist_reorder", 20, 60)
    ok = watchlist_store.reorder(user["id"], [str(s).upper() for s in req.order],
                                 _bearer(authorization))
    return {"success": ok}


class WatchNoteRequest(BaseModel):
    symbol: str
    note: str = ""


@app.post("/api/watchlist/note")
async def watchlist_note(request: Request, req: WatchNoteRequest,
                         user: dict = Depends(auth.get_current_user),
                         authorization: Optional[str] = Header(None)):
    """为某自选添加/修改备注（需登录）。"""
    _rate_check(authorization, request, "watchlist_note", 30, 60)
    symbol = (req.symbol or "").strip().upper()
    if not symbol:
        raise HTTPException(400, "代码不能为空")
    ok = watchlist_store.set_note(user["id"], symbol, req.note or "", _bearer(authorization))
    return {"success": ok, "symbol": symbol}


# ================================================================
#  分析历史（关联用户，可回溯查看）
# ================================================================
@app.get("/api/history")
async def get_history(user: dict = Depends(auth.get_current_user),
                      authorization: Optional[str] = Header(None),
                      symbol: str = Query(None, description="可选：按标的过滤"),
                      limit: int = Query(20, ge=1, le=100),
                      offset: int = Query(0, ge=0)):
    """返回当前用户的分析历史（按时间倒序）。需登录。"""
    _history_read_started = time.perf_counter()
    try:
        def _read_analysis_history():
            _log_api_stage("history", "worker_queue_wait", _history_read_started)
            return analysis_store.list_for_user(
                user["id"], symbol=symbol, limit=limit, offset=offset,
                access_token=_bearer(authorization),
            )

        rows = await asyncio.to_thread(_read_analysis_history)
    except Exception as exc:
        _log_api_stage(
            "history", "analysis_history_read", _history_read_started,
            outcome=f"error_{type(exc).__name__}",
        )
        raise
    # Recalculate archived Fibonacci forward returns against the latest cached daily bars.
    # Historical snapshots are immutable records; without this step old "pending" events
    # remain pending forever even after five or more subsequent trading sessions exist.
    if symbol:
        try:
            import cache as _cache
            daily_rows = _cache.get_daily_cache(str(symbol).strip().upper()) or []
            bars = []
            for bar in daily_rows:
                if not isinstance(bar, dict):
                    continue
                raw_date = bar.get("trade_date") or bar.get("date")
                try:
                    close = float(bar.get("close"))
                except (TypeError, ValueError):
                    continue
                parsed_date = pd.to_datetime(raw_date, errors="coerce")
                if pd.isna(parsed_date) or not np.isfinite(close):
                    continue
                bars.append((parsed_date.strftime("%Y-%m-%d"), close))
            bars.sort(key=lambda item: item[0])
            date_positions = {date: idx for idx, (date, _) in enumerate(bars)}
            closes = [close for _, close in bars]
            if len(bars) >= 6:
                for row in rows:
                    payload = row.get("result_json") if isinstance(row, dict) else None
                    if isinstance(payload, str):
                        try:
                            payload = json.loads(payload)
                        except (TypeError, ValueError):
                            continue
                    if not isinstance(payload, dict):
                        continue
                    data = payload.get("data")
                    if not isinstance(data, dict):
                        continue
                    events = data.get("fib_signal_history")
                    if not isinstance(events, list):
                        continue
                    for event in events:
                        if not isinstance(event, dict):
                            continue
                        event_date = str(event.get("signal_date") or "")[:10]
                        position = date_positions.get(event_date)
                        future_position = position + 5 if position is not None else len(closes)
                        if (position is None or future_position >= len(closes)
                                or closes[position] <= 0):
                            continue
                        forward_return = (closes[future_position] / closes[position] - 1.0) * 100.0
                        side = event.get("side")
                        event["forward_5d_status"] = "matured"
                        event["forward_5d_return_pct"] = round(float(forward_return), 4)
                        event["forward_5d_win"] = (
                            forward_return > 0 if side == "bullish"
                            else forward_return < 0 if side == "bearish"
                            else None
                        )
                    row["result_json"] = payload
        except Exception as exc:
            logging.warning("history Fibonacci return refresh skipped: %s", type(exc).__name__)
    _log_api_stage("history", "analysis_history_read", _history_read_started, rows=len(rows))
    return {"success": True, "items": rows, "count": len(rows)}


# ================================================================
#  分析 / 回测 / 阶梯 / 公司简介
# ================================================================
@app.post("/api/analyze")
async def analyze_csv(
    file: UploadFile = File(None),
    capital: float = Form(100000),
    position: float = Form(0),
    entry_price: float = Form(0),
    use_sample: bool = Form(False),
    request: Request = None,
    authorization: Optional[str] = Header(None),
):
    """分析上传的 CSV 或模拟数据。模拟数据对免费用户开放，真实分析需 Pro。"""
    _rate_check(authorization, request, "analyze", 10, 60)
    try:
        if use_sample or file is None:
            df = generate_sample_data(300)
            sym_label = "模拟数据"
        else:
            _require_pro(authorization)
            content = await file.read()
            df = pd.read_csv(io.BytesIO(content))

            col_map = {}
            for c in df.columns:
                cl = c.lower().strip()
                if cl in ['date', 'datetime', 'time', '日期', '时间']:
                    col_map[c] = 'date'
                elif cl in ['open', '开盘']:
                    col_map[c] = 'open'
                elif cl in ['high', '最高']:
                    col_map[c] = 'high'
                elif cl in ['low', '最低']:
                    col_map[c] = 'low'
                elif cl in ['close', '收盘']:
                    col_map[c] = 'close'
                elif cl in ['volume', 'vol', '成交量']:
                    col_map[c] = 'volume'
            df = df.rename(columns=col_map)

            required = ['open', 'high', 'low', 'close', 'volume']
            missing = [c for c in required if c not in df.columns]
            if missing:
                raise HTTPException(400, f"CSV缺少列: {missing}")

            if 'date' in df.columns:
                df['date'] = pd.to_datetime(df['date'])
                df = df.sort_values('date').reset_index(drop=True)
            sym_label = (file.filename or "CSV上传")

        entry = entry_price if entry_price > 0 else None
        strategy = FujimotoStrategy(total_capital=capital, entry_price=entry)
        result = strategy.analyze(df, current_position_pct=position / 100.0)

        nine_turn = calc_nine_turn_display(df)
        extra = _extra_metrics(df)

        response_data = {
            "success": True,
            "data": result_to_dict(result),
            "chart": df_to_chart_json(df, result, show_last=CHART_BARS),
            "nine_turn": nine_turn,
            "high_low": extra["high_low"],
            "valuation": extra["valuation"],
            "volume_convergence": _safe_volume_convergence(df),
            "meta": {
                "rows": len(df),
                "last_close": round(float(df['close'].iloc[-1]), 2),
                "capital": capital,
                "position": position,
                "entry_price": entry,
            }
        }

        # 已登录用户：把本次分析写入历史（CSV/模拟数据以标签作为 symbol）
        user = auth.get_optional_user(authorization)
        if user:
            try:
                record = {
                    "symbol": sym_label,
                    "data": response_data["data"],
                    "nine_turn": nine_turn,
                    "high_low": extra["high_low"],
                    "valuation": extra["valuation"],
                    "meta": response_data["meta"],
                }
                analysis_store.add(user["id"], sym_label, "", record, _bearer(authorization))
            except Exception:
                pass

        return JSONResponse(content=_to_jsonable(response_data))
    except HTTPException:
        raise
    except Exception as e:
        raise _client_http_error(500, "分析失败，请稍后重试", e)


class LadderRequest(BaseModel):
    price_change: float
    current_position: float = 0


@app.post("/api/ladder")
async def calc_ladder(req: LadderRequest, request: Request,
                      authorization: Optional[str] = Header(None)):
    """藤本茂阶梯仓位计算器（公开参考，无需 Pro）"""
    _rate_check(authorization, request, "ladder", 30, 60)
    strategy = FujimotoStrategy()
    change = req.price_change / 100.0
    desc, delta = strategy._fujimoto_action(change, req.current_position)

    action_type = "none"
    if delta > 0:
        action_type = "buy"
    elif delta < 0:
        action_type = "sell"

    return {
        "success": True,
        "desc": desc,
        "delta": round(delta * 100, 1),
        "action_type": action_type,
        "price_change": req.price_change,
    }


@app.get("/api/ladder_table")
async def ladder_table():
    """返回藤本茂完整阶梯表（固定参考，无需登录）"""
    return {
        "buy_ladder": [
            {"trigger": "-5%", "action": "不操作", "desc": "噪音区间，不动如山"},
            {"trigger": "-15%", "action": "+10%", "desc": "第一档承接，试探性入场"},
            {"trigger": "-25%", "action": "+25%", "desc": "加重仓，恐慌中接筹码"},
            {"trigger": "-35%+", "action": "止损评估", "desc": "设硬止损，避免深套"},
        ],
        "sell_ladder": [
            {"trigger": "+5%", "action": "持有", "desc": "趋势初期，让利润奔跑"},
            {"trigger": "+15%", "action": "持有", "desc": "趋势确认，不动如山"},
            {"trigger": "+25%", "action": "-10%", "desc": "开始兑现，落袋为安"},
            {"trigger": "+35%", "action": "-20%", "desc": "加速兑现"},
            {"trigger": "+45%", "action": "-30%", "desc": "大幅减仓"},
            {"trigger": "+60%", "action": "-40%", "desc": "接近清仓"},
            {"trigger": "+100%", "action": "清仓", "desc": "极端泡沫，离场观望"},
        ]
    }


class BacktestRequest(BaseModel):
    symbol: str = ""
    days: int = 300
    initial_capital: float = 100000
    risk_per_trade: float = 0.02
    max_position: float = 0.70
    commission: float = 0.0003
    warmup: int = 60
    entry_price: float = 0
    initial_position_pct: float = 0


@app.post("/api/backtest")
async def run_backtest(req: BacktestRequest, request: Request = None,
                       authorization: Optional[str] = Header(None)):
    """执行策略回测"""
    _require_pro(authorization)
    _rate_check(authorization, request, "backtest", 10, 60)
    try:
        if req.symbol:
            need = int(req.warmup or 60) + 30
            days = max(int(req.days or 300), need + 30, 200)
            # 优先用已有 K 线缓存，避免每次回测都清缓存重拉（可省数十秒）
            df = fetcher.fetch(req.symbol, days)
            if df is None or len(df) < need:
                try:
                    from data_fetcher import invalidate_kline_cache
                    invalidate_kline_cache(req.symbol)
                except Exception:
                    pass
                df = fetcher.fetch(req.symbol, max(days, 400))
            # 回测同样落库每日数据
            try:
                daily_store.store_daily_bars(req.symbol, df, source="backtest")
            except Exception:
                pass
        else:
            df = generate_sample_data(req.days)

        if df is None or len(df) < req.warmup + 30:
            raise ValueError(
                f"数据不足: 需要{req.warmup+30}根，实际{0 if df is None else len(df)}根。"
                f"可能是行情源临时截断或缓存过短，请稍后重试或更换代码。"
            )

        _mp = float(req.max_position or 0.7)
        if _mp > 1.0:
            _mp = min(_mp / 100.0, 1.0)
        _mp = max(0.05, min(_mp, 1.0))
        bt = Backtester(
            initial_capital=req.initial_capital,
            risk_per_trade=req.risk_per_trade,
            max_position=_mp,
            commission=req.commission,
            warmup=req.warmup
        )
        _ep = float(getattr(req, "entry_price", 0) or 0) or None
        _ip = float(getattr(req, "initial_position_pct", 0) or 0)
        if _ip > 1.0:
            _ip = _ip / 100.0
        result = bt.run(df, entry_price=_ep, initial_position_pct=_ip)

        if result.config.get("error"):
            raise ValueError(result.config["error"])

        return JSONResponse(content=_to_jsonable({
            "success": True,
            "symbol": req.symbol or "模拟数据",
            "result": bt_to_dict(result)
        }))
    except Exception as e:
        raise _client_http_error(400, "回测失败，请检查参数后重试", e)


@app.get("/api/profile")
async def get_profile(symbol: str = Query(..., description="股票代码")):
    """获取公司主营业务简介 + 行业分类（best-effort，失败返回 null）"""
    trace_id = secrets.token_hex(4)
    trace_token = set_profile_trace_id(trace_id)
    try:
        _profile_started = time.perf_counter()

        def _load_profile_summary():
            worker = DataFetcher()
            token = set_profile_trace_id(trace_id)
            try:
                started = time.perf_counter()
                summary = worker.fetch_profile(symbol)
                _log_api_stage("profile", "business_summary_provider", started, trace_id=trace_id)
                return summary
            finally:
                reset_profile_trace_id(token)
                worker.session.close()

        def _load_profile_industry():
            worker = DataFetcher()
            token = set_profile_trace_id(trace_id)
            try:
                started = time.perf_counter()
                industry = worker.fetch_industry(symbol)
                _log_api_stage("profile", "industry_provider", started, trace_id=trace_id)
                return industry
            finally:
                reset_profile_trace_id(token)
                worker.session.close()

        def _load_profile_metadata():
            _log_api_stage("profile", "worker_queue_wait", _profile_started, trace_id=trace_id)
            # Independent provider requests use separate sessions and run concurrently.
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="profile-provider") as pool:
                summary_future = pool.submit(_load_profile_summary)
                industry_future = pool.submit(_load_profile_industry)
                return summary_future.result(), industry_future.result()

        # Keep blocking provider work outside the ASGI event loop.
        summary, industry = await asyncio.to_thread(_load_profile_metadata)
        _log_api_stage("profile", "metadata_total", _profile_started, trace_id=trace_id)
        return {"success": True, "symbol": symbol,
                "business_summary": summary, "industry": industry}
    except Exception:
        return {"success": True, "symbol": symbol,
                "business_summary": None, "industry": None}
    finally:
        reset_profile_trace_id(trace_token)


if __name__ == "__main__":
    import uvicorn
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host=host, port=port)


# ========== 订阅 / Waffo Pancake（首选）+ Polar/Stripe 遗留；统一 $9.9/月；lifetime 不受影响 ==========

def _billing_provider_configured() -> dict:
    waffo = False
    try:
        waffo = waffo_client.configured()
    except Exception:
        waffo = bool(
            os.getenv("WAFFO_MERCHANT_ID", "").strip()
            and os.getenv("WAFFO_PRIVATE_KEY", "").strip()
            and os.getenv("WAFFO_PRODUCT_ID", "").strip()
        )
    polar = bool(os.getenv("POLAR_ACCESS_TOKEN", "").strip() and os.getenv("POLAR_PRODUCT_ID", "").strip())
    polar_link = bool(os.getenv("POLAR_CHECKOUT_LINK", "").strip())
    stripe = bool(os.getenv("STRIPE_SECRET_KEY", "").strip() and os.getenv("STRIPE_PRICE_ID", "").strip())
    if waffo:
        provider = "waffo"
    elif polar or polar_link:
        provider = "polar"
    elif stripe:
        provider = "stripe"
    else:
        provider = None
    return {
        "waffo": waffo,
        "polar": polar or polar_link,
        "polar_api": polar,
        "polar_link": polar_link,
        "stripe": stripe,
        "any": bool(provider),
        "provider": provider,
    }


def _client_ip(request: Request) -> str:
    xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if xff:
        return xff
    return (request.headers.get("cf-connecting-ip")
            or request.headers.get("true-client-ip")
            or (request.client.host if request.client else "")
            or "")


def _verify_polar_webhook(body: bytes, headers, secret: str) -> bool:
    """Standard Webhooks (Polar): webhook-id / webhook-timestamp / webhook-signature."""
    import base64
    import hashlib
    import hmac
    import time

    if not secret:
        return False
    msg_id = headers.get("webhook-id") or headers.get("Webhook-Id")
    ts = headers.get("webhook-timestamp") or headers.get("Webhook-Timestamp")
    sig_header = headers.get("webhook-signature") or headers.get("Webhook-Signature")
    if not msg_id or not ts or not sig_header:
        return False
    try:
        if abs(time.time() - int(ts)) > 300:
            return False
    except Exception:
        return False

    # secret 可能是 polar_whs_xxx / whsec_xxx / 原始串
    raw = secret
    for prefix in ("polar_whs_", "whsec_"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break
    key_candidates = []
    try:
        key_candidates.append(base64.b64decode(raw))
    except Exception:
        pass
    key_candidates.append(raw.encode("utf-8"))

    signed = f"{msg_id}.{ts}.".encode("utf-8") + body
    expected_set = set()
    for key in key_candidates:
        dig = hmac.new(key, signed, hashlib.sha256).digest()
        expected_set.add(base64.b64encode(dig).decode("ascii"))

    for part in sig_header.split(" "):
        part = part.strip()
        if not part:
            continue
        # v1,<base64>
        sig = part.split(",", 1)[-1] if "," in part else part
        if sig in expected_set:
            return True
    return False


def _uid_from_polar_data(data: dict) -> str:
    if not isinstance(data, dict):
        return ""
    # checkout / order / subscription 常见挂载点
    meta = data.get("metadata") or {}
    if isinstance(meta, dict):
        uid = meta.get("user_id") or meta.get("external_customer_id") or ""
        if uid:
            return str(uid)
    cust = data.get("customer") or {}
    if isinstance(cust, dict):
        uid = cust.get("external_id") or ""
        if uid:
            return str(uid)
    uid = data.get("external_customer_id") or ""
    return str(uid) if uid else ""


@app.get("/api/billing/status")
async def billing_status(user: dict = Depends(auth.get_current_user)):
    profile = user_store.get_or_create_profile(user["id"], user.get("email", ""))
    ent = user_store.entitlement_from_profile(
        profile, is_admin_user=bool(user.get("is_admin") or profile.get("is_admin"))
    )
    cfg = _billing_provider_configured()
    return {
        "success": True,
        **ent,
        "provider": cfg.get("provider"),
        "waffo_configured": bool(cfg.get("waffo")),
        "polar_configured": bool(cfg.get("polar")),
        "stripe_configured": bool(cfg.get("stripe")),
    }


@app.post("/api/billing/checkout")
async def billing_checkout(request: Request, user: dict = Depends(auth.get_current_user)):
    """创建结账会话：优先 Polar，其次静态 Checkout Link，最后 Stripe。"""
    _rate_check(None, request, "billing_checkout", 10, 60)
    profile = user_store.get_or_create_profile(user["id"], user.get("email", ""))
    ent = user_store.entitlement_from_profile(
        profile, is_admin_user=bool(user.get("is_admin") or profile.get("is_admin"))
    )
    # 已有付费权益：若请求升级到 plus 且当前仅 basic，仍允许结账
    _req_plan = "basic"
    try:
        _body_early = {}
    except Exception:
        pass
    if ent.get("plan") in ("lifetime",) and ent.get("entitled"):
        return {"success": True, "already_entitled": True, "plan": ent.get("plan")}
    if ent.get("plan") in ("plus",) and ent.get("entitled"):
        return {"success": True, "already_entitled": True, "plan": ent.get("plan")}

    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    success_url = (body.get("success_url") or os.getenv("BILLING_SUCCESS_URL") or "").strip()
    if not success_url:
        success_url = "https://timebricks.bid/?billing=success"
    # 防开放重定向：仅允许本站与 CORS 白名单域名
    try:
        from urllib.parse import urlparse
        _su = urlparse(success_url)
        _host = (_su.hostname or "").lower()
        _allowed_hosts = {"timebricks.bid", "www.timebricks.bid"}
        for o in allow_origins:
            if o and o != "*":
                try:
                    h = urlparse(o if "://" in o else f"https://{o}").hostname
                    if h:
                        _allowed_hosts.add(h.lower())
                except Exception:
                    pass
        _origin = (request.headers.get("origin") or "").strip()
        if _origin:
            try:
                oh = urlparse(_origin).hostname
                if oh:
                    _allowed_hosts.add(oh.lower())
            except Exception:
                pass
        if _su.scheme not in ("https", "http") or _host not in _allowed_hosts:
            success_url = "https://timebricks.bid/?billing=success"
    except Exception:
        success_url = "https://timebricks.bid/?billing=success"

    cfg = _billing_provider_configured()
    if not cfg.get("any"):
        raise HTTPException(
            status_code=503,
            detail="未配置收款：请设置 WAFFO_MERCHANT_ID / WAFFO_PRIVATE_KEY / WAFFO_PRODUCT_ID",
        )

    # ---- Waffo Pancake（首选）----
    if cfg.get("waffo"):
        if not success_url:
            origin = (request.headers.get("origin") or "").rstrip("/")
            if origin:
                success_url = origin + "/?billing=success"
        uid = user["id"]
        want = (body.get("plan") or "pro").strip().lower()
        if want in ("basic", "pro"):
            want = "pro"
        elif want != "plus":
            want = "pro"
        product_id = os.getenv("WAFFO_PRODUCT_ID", "").strip()
        price_pro = float(os.getenv("PRO_PRICE_USD", "9.9") or "9.9")
        price_plus = float(os.getenv("PLUS_PRICE_USD", str(round(price_pro + 3, 1))) or (price_pro + 3))
        extra = {}
        if want == "plus":
            plus_pid = os.getenv("WAFFO_PRODUCT_ID_PLUS", "").strip()
            if plus_pid:
                product_id = plus_pid
            else:
                # 无独立 Plus 产品时，用价格快照 +$3
                extra["priceSnapshot"] = {
                    "amount": f"{price_plus:.2f}",
                    "taxCategory": "saas",
                }
        try:
            session = waffo_client.create_checkout_session(
                product_id=product_id or None,
                buyer_email=(user.get("email") or "").strip().lower() or None,
                success_url=success_url or None,
                order_merchant_external_id=str(uid),
                metadata={"userId": str(uid), "user_id": str(uid), "plan": want},
                **{k: v for k, v in extra.items()},
            )
        except TypeError:
            # 旧版 create_checkout_session 无 priceSnapshot 参数
            try:
                session = waffo_client.create_checkout_session(
                    product_id=product_id or None,
                    buyer_email=(user.get("email") or "").strip().lower() or None,
                    success_url=success_url or None,
                    order_merchant_external_id=str(uid),
                    metadata={"userId": str(uid), "user_id": str(uid), "plan": want},
                )
            except Exception as e:
                raise _client_http_error(502, "创建结账失败，请稍后重试或联系客服", e)
        except Exception as e:
            raise _client_http_error(502, "创建结账失败，请稍后重试或联系客服", e)
        url = session.get("checkoutUrl") or session.get("url")
        if not url:
            raise HTTPException(status_code=502, detail=f"Waffo 未返回 checkoutUrl: {session}")
        # 记录待确认，支付回跳时可确认开通（防 webhook 延迟/丢单）
        try:
            import cache as _cache
            sid = session.get("sessionId") or session.get("id") or ""
            _cache.set_setting(
                f"billing.pending.{uid}",
                {"session_id": sid, "plan": want, "ts": __import__("time").time()},
            ) if hasattr(_cache, "set_setting") else None
            if hasattr(_cache, "set_cache"):
                _cache.set_cache(f"billing.pending.{uid}", {"session_id": sid, "plan": want}, ttl=7200)
        except Exception:
            try:
                import settings_store
                import json as _json, time as _time
                settings_store.set_setting(
                    f"billing.pending.{uid}",
                    _json.dumps({"session_id": session.get("sessionId"), "plan": want, "ts": _time.time()}),
                )
            except Exception:
                pass
        return {
            "success": True,
            "url": url,
            "provider": "waffo",
            "session_id": session.get("sessionId") or session.get("id"),
            "plan": want,
        }

    # ---- Polar API Checkout（遗留）----
    polar_token = os.getenv("POLAR_ACCESS_TOKEN", "").strip()
    polar_product = os.getenv("POLAR_PRODUCT_ID", "").strip()
    if polar_token and polar_product:
        import urllib.request
        import urllib.error

        payload = {
            "products": [polar_product],
            "success_url": success_url if "{CHECKOUT_ID}" in success_url else (
                success_url + ("&" if "?" in success_url else "?") + "checkout_id={CHECKOUT_ID}"
            ),
            "external_customer_id": user["id"],
            "customer_email": (user.get("email") or "") or None,
            "metadata": {
                "user_id": user["id"],
                "email": user.get("email") or "",
            },
        }
        ip = _client_ip(request)
        if ip:
            payload["customer_ip_address"] = ip
        # 去掉 None
        payload = {k: v for k, v in payload.items() if v is not None}

        api_base = os.getenv("POLAR_API_BASE", "https://api.polar.sh").rstrip("/")
        req = urllib.request.Request(
            f"{api_base}/v1/checkouts/",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {polar_token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")[:500]
            raise _client_http_error(502, "创建结账失败，请稍后重试或联系客服", e)
        except Exception as e:
            raise _client_http_error(502, "支付服务暂时不可用，请稍后重试", e)

        url = data.get("url")
        if not url:
            raise HTTPException(status_code=502, detail="Polar 未返回 checkout url")
        return {"success": True, "url": url, "provider": "polar", "session_id": data.get("id")}

    # ---- Polar 静态 Checkout Link（后台配置好的固定链接）----
    polar_link = os.getenv("POLAR_CHECKOUT_LINK", "").strip()
    if polar_link:
        import urllib.parse
        sep = "&" if "?" in polar_link else "?"
        q = f"customer_email={urllib.parse.quote(user.get('email') or '')}"
        q += f"&external_customer_id={urllib.parse.quote(user['id'])}"
        return {
            "success": True,
            "url": f"{polar_link}{sep}{q}",
            "provider": "polar_link",
        }

    # ---- Stripe 回退 ----
    secret = os.getenv("STRIPE_SECRET_KEY", "").strip()
    price_id = os.getenv("STRIPE_PRICE_ID", "").strip()
    if secret and price_id:
        try:
            import stripe
            stripe.api_key = secret
        except ImportError:
            raise HTTPException(status_code=503, detail="未安装 stripe 包")
        cancel_url = (body.get("cancel_url") or os.getenv("BILLING_CANCEL_URL") or success_url).strip()
        kwargs = {
            "mode": "subscription",
            "line_items": [{"price": price_id, "quantity": 1}],
            "success_url": success_url,
            "cancel_url": cancel_url,
            "client_reference_id": user["id"],
            "metadata": {"user_id": user["id"], "email": user.get("email") or ""},
            "customer_email": user.get("email") or None,
        }
        session = stripe.checkout.Session.create(**{k: v for k, v in kwargs.items() if v is not None})
        return {"success": True, "url": session.url, "provider": "stripe", "session_id": session.id}

    raise HTTPException(
        status_code=503,
        detail="未配置收款：请设置 POLAR_ACCESS_TOKEN + POLAR_PRODUCT_ID（或 POLAR_CHECKOUT_LINK）",
    )




@app.post("/api/billing/confirm")
async def billing_confirm(user: dict = Depends(auth.get_current_user)):
    """支付成功回跳后由前端调用：若存在 pending 结账记录则开通对应套餐（弥补 webhook 延迟）。"""
    uid = user["id"]
    profile = user_store.get_or_create_profile(uid, user.get("email", ""))
    cur = (profile.get("plan") or "free").lower()
    if cur in ("lifetime", "plus"):
        ent = user_store.entitlement_from_profile(profile, is_admin_user=bool(profile.get("is_admin")))
        return {"success": True, "already": True, **ent}
    pending = None
    try:
        import settings_store, json as _json
        raw = settings_store.get_setting(f"billing.pending.{uid}", None)
        if isinstance(raw, str) and raw:
            pending = _json.loads(raw)
        elif isinstance(raw, dict):
            pending = raw
    except Exception:
        pending = None
    if not pending:
        # 无 pending 时：若已是 basic/pro 直接返回；否则不擅自开通
        if cur in ("basic", "pro", "plus"):
            ent = user_store.entitlement_from_profile(profile, is_admin_user=bool(profile.get("is_admin")))
            return {"success": True, "already": True, **ent}
        raise HTTPException(status_code=400, detail="未找到待确认的支付会话，请等待 webhook 同步或联系客服")
    want = (pending.get("plan") or "pro").lower()
    if want in ("basic", "pro"):
        want = "pro"
    elif want != "plus":
        want = "pro"
    # 不可降级：已 plus 不写成 basic
    if cur == "plus":
        want = "plus"
    user_store.set_plan(uid, plan=want, plan_source="waffo")
    try:
        import settings_store
        settings_store.set_setting(f"billing.pending.{uid}", "")
    except Exception:
        pass
    profile = user_store.get_or_create_profile(uid, user.get("email", ""))
    ent = user_store.entitlement_from_profile(profile, is_admin_user=bool(profile.get("is_admin")))
    return {"success": True, "confirmed": True, **ent}


@app.post("/api/billing/cancel")
async def billing_cancel(user: dict = Depends(auth.get_current_user)):
    """取消自动续费（Waffo：账期结束才失效；lifetime/赠送不可取消）。"""
    import json as _json
    from datetime import datetime as _dt
    uid = user["id"]
    profile = user_store.get_or_create_profile(uid, user.get("email", ""))
    plan = (profile.get("plan") or "").lower()
    source = (profile.get("plan_source") or "").lower()
    if plan == "lifetime" or source in ("grandfather", "admin", "manual", "gift", "lifetime", "comp", "complimentary"):
        raise HTTPException(status_code=400, detail="赠送/老用户权益不支持自助取消")
    if plan not in ("pro", "basic", "plus"):
        return {"success": True, "message": "当前不是付费订阅", "status": "none"}
    order_id = (profile.get("stripe_subscription_id") or "").strip()
    if not order_id:
        raise HTTPException(status_code=400, detail="未找到订阅订单号，请联系客服处理")

    # 已提交过取消：幂等返回，避免重复调支付侧
    try:
        prev = settings_store.get_setting(f"billing.cancel.{uid}", None)
        if isinstance(prev, str) and prev:
            try:
                prev = _json.loads(prev)
            except Exception:
                prev = {"raw": prev}
        if isinstance(prev, dict) and (prev.get("status") or "").lower() in ("canceling", "canceled"):
            return {
                "success": True,
                "status": prev.get("status") or "canceling",
                "message": "已取消自动续费，权益保留至当前账期结束",
                "cancel_requested_at": prev.get("at"),
            }
    except Exception:
        pass

    if source == "waffo" or order_id.startswith("ORD_"):
        try:
            import waffo_client
            res = waffo_client.api_call(
                "POST",
                "/v1/actions/subscription-order/cancel-order",
                {"orderId": order_id},
            )
        except Exception as e:
            # 支付侧可能已取消：仍记本地状态，避免用户反复点
            err_s = str(e).lower()
            if any(k in err_s for k in ("already", "cancel", "not active", "已取消")):
                try:
                    settings_store.set_setting(
                        f"billing.cancel.{uid}",
                        _json.dumps({"status": "canceling", "at": _dt.utcnow().isoformat() + "Z", "order_id": order_id}, ensure_ascii=False),
                    )
                except Exception:
                    pass
                return {"success": True, "status": "canceling", "message": "已取消自动续费，权益保留至当前账期结束"}
            raise _client_http_error(502, "取消订阅失败，请稍后重试或联系客服", e)
        # 周期结束才降级；本地标记 canceling，plan 仍保持至 webhook
        try:
            settings_store.set_setting(
                f"billing.cancel.{uid}",
                _json.dumps({
                    "status": "canceling",
                    "at": _dt.utcnow().isoformat() + "Z",
                    "order_id": order_id,
                }, ensure_ascii=False),
            )
        except Exception:
            pass
        return {"success": True, "status": "canceling", "raw": res, "message": "已提交取消，权益保留至当前账期结束"}
    raise HTTPException(status_code=400, detail="当前订阅渠道暂不支持自助取消")


@app.get("/api/billing/portal")
async def billing_portal(user: dict = Depends(auth.get_current_user)):
    """返回订阅管理信息（状态、订单号、是否可取消/退费）。

    赠送/老用户（lifetime、grandfather、admin 等）不可自助取消或退费。
    """
    profile = user_store.get_or_create_profile(user["id"], user.get("email", ""))
    ent = user_store.entitlement_from_profile(
        profile, is_admin_user=bool(user.get("is_admin") or profile.get("is_admin"))
    )
    raw_plan = (profile.get("plan") or "").strip().lower()
    source = (profile.get("plan_source") or ent.get("plan_source") or "").strip().lower()
    order_id = (profile.get("stripe_subscription_id") or "").strip()
    # 赠送权益：老用户特殊处理、终身、管理员开通等
    complimentary = (
        raw_plan == "lifetime"
        or (ent.get("plan") or "").lower() == "lifetime"
        or source in ("grandfather", "admin", "manual", "gift", "lifetime", "comp", "complimentary")
        or (ent.get("reason") or "") in ("grandfather", "admin")
    )
    paid_plan = raw_plan in ("pro", "basic", "plus") or (ent.get("plan") or "").lower() in ("pro", "plus")
    can_manage = bool(paid_plan and order_id and not complimentary)
    cancel_pending = False
    cancel_requested_at = None
    try:
        import json as _json
        prev = settings_store.get_setting(f"billing.cancel.{user['id']}", None)
        if isinstance(prev, str) and prev:
            try:
                prev = _json.loads(prev)
            except Exception:
                prev = None
        if isinstance(prev, dict) and (prev.get("status") or "").lower() in ("canceling", "canceled"):
            cancel_pending = True
            cancel_requested_at = prev.get("at")
    except Exception:
        pass
    return {
        "success": True,
        **ent,
        "order_id": order_id,
        "plan_source": source or ent.get("plan_source") or "",
        "complimentary": complimentary,
        "can_cancel": can_manage and not cancel_pending,
        "can_refund": can_manage,
        "cancel_pending": cancel_pending,
        "cancel_requested_at": cancel_requested_at,
    }


@app.post("/api/billing/webhook/waffo")
@app.post("/api/billing/webhook/polar")
@app.post("/api/billing/webhook")  # 兼容旧路径；优先 Waffo，再 Polar / Stripe
async def billing_webhook(request: Request):
    """Waffo / Polar / Stripe Webhook → 更新 plan。lifetime / grandfather 永不降级。"""
    body = await request.body()
    polar_secret = os.getenv("POLAR_WEBHOOK_SECRET", "").strip()
    stripe_wh = os.getenv("STRIPE_WEBHOOK_SECRET", "").strip()
    stripe_key = os.getenv("STRIPE_SECRET_KEY", "").strip()

    # ---------- Waffo Pancake ----------
    waffo_sig = request.headers.get("X-Waffo-Signature") or request.headers.get("x-waffo-signature")
    try:
        _probe = json.loads(body.decode("utf-8") or "{}")
    except Exception:
        _probe = {}
    _etype_probe = (_probe.get("eventType") or _probe.get("type") or _probe.get("event") or "").strip()
    looks_waffo = bool(waffo_sig) or _etype_probe.startswith(("order.", "subscription.", "refund."))
    if looks_waffo and (waffo_sig or os.getenv("WAFFO_MERCHANT_ID", "").strip()):
        raw_text = body.decode("utf-8", errors="replace")
        pub = waffo_client.load_webhook_public_key_pem()
        if pub and waffo_sig:
            if not waffo_client.verify_webhook_signature(raw_text, waffo_sig):
                raise HTTPException(status_code=401, detail="Waffo webhook 签名校验失败")
        try:
            event = json.loads(raw_text)
        except Exception:
            raise HTTPException(status_code=400, detail="无效 JSON")
        etype = (event.get("eventType") or event.get("type") or event.get("event") or "").strip()
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        uid = waffo_client.extract_uid_from_event(event)
        if not uid:
            email = (data.get("buyerEmail") or data.get("buyer_email") or data.get("email") or "").strip().lower()
            if email and supabase_client.using_supabase():
                try:
                    rows = (supabase_client.get_service_client()
                            .table("profiles").select("id")
                            .eq("email", email).limit(1).execute())
                    if rows.data:
                        uid = rows.data[0]["id"]
                except Exception:
                    pass
        order_id = data.get("orderId") or data.get("id") or event.get("id")
        exp = data.get("currentPeriodEnd") or data.get("current_period_end")
        if isinstance(exp, (int, float)):
            exp = None

        activate = etype in (
            "subscription.activated",
            "subscription.uncanceled",
            "subscription.updated",
            "order.completed",
            "subscription.payment_succeeded",
        )
        if etype == "subscription.updated":
            st = (data.get("orderStatus") or data.get("status") or "").lower()
            if st and st not in ("active", "trialing"):
                activate = False
        if activate and uid:
            meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            want = (meta.get("plan") or meta.get("user_plan") or "pro")
            want = str(want).lower()
            if want in ("basic", "pro"):
                want = "pro"
            elif want != "plus":
                want = "pro"
            # 不覆盖 lifetime；plus 不被 basic 降级
            prev = {}
            try:
                prev = user_store.get_or_create_profile(uid) or {}
                prev_plan = (prev.get("plan") or "").lower()
                if prev_plan == "lifetime" or (prev.get("plan_source") or "") == "grandfather":
                    want = "lifetime"
                elif prev_plan == "plus" and want == "pro":
                    want = "plus"
            except Exception:
                prev = {}
            if want == "lifetime":
                pass  # 不改动终身
            else:
                user_store.set_plan(
                    uid,
                    plan=want,
                    plan_source="waffo",
                    stripe_subscription_id=str(order_id) if order_id else None,
                    plan_expires_at=str(exp) if exp else None,
                )
            try:
                import settings_store
                settings_store.set_setting(f"billing.pending.{uid}", "")
            except Exception:
                pass
        elif etype in ("subscription.canceled", "subscription.past_due", "refund.succeeded"):
            if uid:
                try:
                    prof = user_store.get_or_create_profile(uid)
                    if (prof.get("plan") or "") == "lifetime" or (prof.get("plan_source") or "") == "grandfather":
                        pass
                    elif etype == "subscription.past_due":
                        pass
                    else:
                        user_store.set_plan(
                            uid, plan="free", plan_source="waffo",
                            stripe_subscription_id=str(order_id) if order_id else None,
                        )
                except Exception:
                    pass
        return {"received": True, "provider": "waffo", "eventType": etype}

    # ---------- Polar ----------
    if polar_secret and (
        request.headers.get("webhook-id") or request.headers.get("Webhook-Id")
    ):
        if not _verify_polar_webhook(body, request.headers, polar_secret):
            raise HTTPException(status_code=400, detail="Polar webhook 签名校验失败")
        try:
            event = json.loads(body.decode("utf-8"))
        except Exception:
            raise HTTPException(status_code=400, detail="无效 JSON")
        etype = event.get("type") or ""
        data = event.get("data") or {}
        uid = _uid_from_polar_data(data)
        sub_id = data.get("id") if etype.startswith("subscription.") else (data.get("subscription_id") or data.get("subscription"))
        if isinstance(sub_id, dict):
            sub_id = sub_id.get("id")
        cust = data.get("customer")
        cust_id = cust.get("id") if isinstance(cust, dict) else cust

        if etype in (
            "subscription.created",
            "subscription.active",
            "subscription.updated",
            "subscription.uncanceled",
            "order.paid",
            "checkout.updated",
        ):
            # checkout.updated 仅 status=confirmed/succeeded 时放行
            if etype == "checkout.updated":
                st = (data.get("status") or "").lower()
                if st not in ("confirmed", "succeeded", "complete", "completed"):
                    return {"received": True, "ignored": True}
            if not uid:
                # order.paid 可能只有 customer.external_id
                pass
            if uid:
                status = (data.get("status") or "").lower()
                # 取消态不升 pro
                if status in ("canceled", "revoked", "incomplete_expired", "unpaid"):
                    pass
                else:
                    exp = None
                    for k in ("current_period_end", "ends_at", "cancel_at"):
                        v = data.get(k)
                        if v:
                            exp = v if isinstance(v, str) else None
                            break
                    user_store.set_plan(
                        uid,
                        plan="pro",
                        plan_source="polar",
                        stripe_customer_id=str(cust_id) if cust_id else None,
                        stripe_subscription_id=str(sub_id) if sub_id else None,
                        plan_expires_at=exp,
                    )
        elif etype in ("subscription.canceled", "subscription.revoked"):
            if uid:
                try:
                    prof = user_store.get_or_create_profile(uid)
                    if (prof.get("plan") or "") == "lifetime" or (prof.get("plan_source") or "") == "grandfather":
                        pass
                    else:
                        user_store.set_plan(
                            uid, plan="free", plan_source="polar",
                            stripe_customer_id=str(cust_id) if cust_id else None,
                            stripe_subscription_id=str(sub_id) if sub_id else None,
                        )
                except Exception:
                    user_store.set_plan(uid, plan="free", plan_source="polar")
        return {"received": True, "provider": "polar", "type": etype}

    # ---------- Stripe ----------
    if stripe_key:
        try:
            import stripe
            stripe.api_key = stripe_key
        except ImportError:
            raise HTTPException(status_code=503, detail="未安装 stripe")
        if stripe_wh:
            try:
                event = stripe.Webhook.construct_event(
                    body, request.headers.get("stripe-signature", ""), stripe_wh
                )
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"Stripe webhook 签名失败: {e}")
        else:
            event = stripe.Event.construct_from(json.loads(body), stripe_key)

        etype = event["type"] if not isinstance(event, dict) else event.get("type")
        data = event["data"]["object"] if not isinstance(event, dict) else event.get("data", {}).get("object", {})

        if etype == "checkout.session.completed":
            uid = data.get("client_reference_id") or (data.get("metadata") or {}).get("user_id") or ""
            if uid:
                user_store.set_plan(
                    uid, plan="pro", plan_source="stripe",
                    stripe_customer_id=data.get("customer"),
                    stripe_subscription_id=data.get("subscription"),
                )
        elif etype in ("customer.subscription.updated", "customer.subscription.deleted"):
            status = data.get("status")
            cust = data.get("customer")
            sub_id = data.get("id")
            uid = (data.get("metadata") or {}).get("user_id") or ""
            if not uid and cust and supabase_client.using_supabase():
                try:
                    rows = (supabase_client.get_service_client()
                            .table("profiles").select("id")
                            .eq("stripe_customer_id", cust).limit(1).execute())
                    if rows.data:
                        uid = rows.data[0]["id"]
                except Exception:
                    pass
            if uid:
                if status in ("active", "trialing"):
                    exp = None
                    try:
                        period_end = data.get("current_period_end")
                        if period_end:
                            from datetime import datetime, timezone
                            exp = datetime.fromtimestamp(int(period_end), tz=timezone.utc).isoformat()
                    except Exception:
                        exp = None
                    user_store.set_plan(
                        uid, plan="pro", plan_source="stripe",
                        stripe_customer_id=cust, stripe_subscription_id=sub_id,
                        plan_expires_at=exp,
                    )
                else:
                    try:
                        prof = user_store.get_or_create_profile(uid)
                        if (prof.get("plan") or "") == "lifetime" or (prof.get("plan_source") or "") == "grandfather":
                            pass
                        else:
                            user_store.set_plan(
                                uid, plan="free", plan_source="stripe",
                                stripe_customer_id=cust, stripe_subscription_id=sub_id,
                            )
                    except Exception:
                        user_store.set_plan(uid, plan="free", plan_source="stripe")
        return {"received": True, "provider": "stripe", "type": etype}

    raise HTTPException(status_code=503, detail="未配置 Polar 或 Stripe Webhook")


# ---------------------------------------------------------------------------
#  个股仓位建议（拥挤度三维度，独立模块，失败不影响其他接口）
# ---------------------------------------------------------------------------
class StockAdviceRequest(BaseModel):
    symbol: str = ""


def _compute_crowding_from_df(df) -> dict:
    """从行情 DataFrame 计算拥挤度三维度。失败返回空。"""
    try:
        if df is None or len(df) < 20:
            return {}
        close = df["close"].astype(float)
        vol = None
        if "volume" in df.columns:
            vol = df["volume"].astype(float)
        if vol is None or vol.sum() <= 0 or (vol > 0).sum() < 20:
            return {}  # 真实成交量不足
        # 近 20 日均成交量 vs 过去 1 年分位
        win = 20
        recent = vol.tail(win).mean()
        hist = vol.tail(min(250, len(vol)))
        pct = float((hist < recent).mean() * 100)
        # 变化速度：近 20 日 vs 前 20 日
        if len(vol) >= 40:
            prev = vol.iloc[-40:-20].mean()
            speed_chg = (recent - prev) / prev * 100 if prev > 0 else 0
        else:
            speed_chg = 0
        # 价格变化
        price_chg = (close.iloc[-1] / close.iloc[-20] - 1) * 100 if len(close) >= 20 else 0
        # 维度判断
        if pct >= 95:
            level = "极端"
        elif pct >= 80:
            level = "高"
        elif pct >= 60:
            level = "偏高"
        else:
            level = "正常"
        if speed_chg > 30:
            speed = "快速上升"
        elif speed_chg > 10:
            speed = "上升"
        elif speed_chg < -20:
            speed = "下降"
        else:
            speed = "平稳"
        # 背离
        if price_chg > 5 and speed_chg < -10:
            divergence = "价涨拥挤降"
        elif price_chg < -5 and speed_chg > 15:
            divergence = "价跌拥挤升"
        elif price_chg > 8 and speed_chg > 25:
            divergence = "价涨拥挤同步升"
        else:
            divergence = ""
        # 建议
        advice = ""
        reason = ""
        if level in ("高", "极端") and speed in ("快速上升", "上升"):
            advice = "暂停加仓"
            reason = f"拥挤度{level}（{pct:.0f}%分位）且{speed}"
        elif level == "极端":
            advice = "避免追涨"
            reason = f"拥挤度极端（{pct:.0f}%分位）"
        elif divergence == "价涨拥挤同步升":
            advice = "仓位打7折"
            reason = "价格与拥挤度同步快速上升"
        elif divergence == "价跌拥挤升":
            advice = "观察不追"
            reason = "下跌中拥挤度仍在上升"
        elif level == "正常" and speed == "下降" and price_chg < -5:
            advice = "可考虑分批"
            reason = "拥挤度回落且价格回调"
        return {
            "percentile": round(pct, 1),
            "level": level,
            "speed": speed,
            "speed_chg": round(speed_chg, 1),
            "divergence": divergence,
            "price_chg": round(price_chg, 1),
            "advice": advice,
            "reason": reason,
        }
    except Exception:
        return {}


def _build_volume_crowding_history(df, limit: int = 60) -> list:
    """生成日频成交量拥挤度历史序列，口径与当前值一致。"""
    try:
        if df is None or len(df) < 20 or "volume" not in df.columns or "close" not in df.columns:
            return []
        work = df.copy()
        vol = pd.to_numeric(work["volume"], errors="coerce")
        close = pd.to_numeric(work["close"], errors="coerce")
        dates = pd.DatetimeIndex(pd.to_datetime(work["date"], errors="coerce") if "date" in work.columns else pd.to_datetime(work.index, errors="coerce"))
        rows = []
        for i in range(19, len(work)):
            recent = vol.iloc[i-19:i+1].dropna()
            hist = vol.iloc[max(0, i-249):i+1].dropna()
            px = close.iloc[i]
            if len(recent) < 20 or len(hist) < 20 or not pd.notna(px) or px <= 0:
                continue
            avg20 = float(recent.mean())
            if not np.isfinite(avg20) or avg20 <= 0:
                continue
            pct = float((hist < avg20).mean() * 100)
            d = dates[i]
            if pd.isna(d):
                continue
            rows.append({
                "date": d.strftime("%Y-%m-%d"),
                "percentile": round(pct, 1),
                "level": "极端" if pct >= 95 else "高" if pct >= 80 else "偏高" if pct >= 60 else "正常",
                "avg_volume_20": round(avg20, 2),
                "volume": round(float(vol.iloc[i]), 2) if pd.notna(vol.iloc[i]) else None,
                "close": round(float(px), 4),
            })
        return rows[-max(2, min(int(limit), 120)):]
    except Exception:
        return []


def _fetch_for_advice(symbol: str):
    """多源兜底取行情。优先已有缓存，再 Yahoo，再 Stooq。"""
    import cache as _cache
    # 1) 已有 kline 缓存
    _cache_started = time.perf_counter()
    try:
        cached = _cache.get_kline(symbol)
        if cached is not None and len(cached) >= 30:
            _log_api_stage("stock_advice", "kline_cache", _cache_started,
                           outcome="hit", rows=len(cached))
            return cached
    except Exception:
        pass
    _log_api_stage("stock_advice", "kline_cache", _cache_started, outcome="miss")
    # 2) fetcher（内部已有 Yahoo/Stooq 等多源）
    _fetch_started = time.perf_counter()
    try:
        df = fetcher.fetch(symbol, days=300)
        _log_api_stage("stock_advice", "history_fetch_300", _fetch_started,
                       outcome="ok" if df is not None else "empty",
                       rows=len(df) if df is not None else 0)
        if df is not None and len(df) >= 30:
            return df
    except Exception:
        _log_api_stage("stock_advice", "history_fetch_300", _fetch_started, outcome="error")
    # 3) 再试一次更短窗口
    _retry_started = time.perf_counter()
    try:
        df = fetcher.fetch(symbol, days=120)
        _log_api_stage("stock_advice", "history_fetch_120_retry", _retry_started,
                       outcome="ok" if df is not None else "empty",
                       rows=len(df) if df is not None else 0)
        if df is not None and len(df) >= 30:
            return df
    except Exception:
        _log_api_stage("stock_advice", "history_fetch_120_retry", _retry_started, outcome="error")
    return None


@app.get("/api/position/stock-advice")
async def stock_position_advice(symbol: str = "", authorization: Optional[str] = Header(None),
                                request: Request = None):
    """个股拥挤度统一接口。看板、分析页、仓位页共用同一口径。"""
    try:
        _rate_check(authorization, request, "stock_advice", 30, 60)
    except Exception:
        pass
    sym = (symbol or "").strip().upper()
    if not sym:
        return {"success": False, "advice": None, "timeline": [], "error": "缺少代码"}
    try:
        is_us = not (sym.isdigit() or sym.startswith(("SH", "SZ", "BJ")))
        metrics = {}
        bar_date = ""
        short_interest_note = None
        df_hist_for_advice = None
        if is_us:
            try:
                from watchlist import _get_cached_short, _short_composite_level
                _short_started = time.perf_counter()
                si = _get_cached_short(sym)
                _log_api_stage("stock_advice", "short_interest_lookup", _short_started)
                if si and si.get("status") not in (None, "ok"):
                    short_interest_note = si.get("message") or "当前没有可用的官方空头持仓数据。"
                if si and si.get("status") == "ok":
                    score = si.get("composite")
                    days = si.get("days_to_cover")
                    metrics = {
                        "percentile": None,
                        "score": score,
                        "metric_type": "short_composite_score" if score is not None else "short_interest_incomplete",
                        "level": _short_composite_level(score),
                        "speed": "",
                        "speed_chg": None,
                        "divergence": "",
                        "price_chg": None,
                        "short_behavior": {"state": "insufficient", "label": "历史数据不足", "short_change_pct": None, "price_change_pct": None, "history": []},
                        "advice": "",
                        "reason": si.get("source") or "Nasdaq/FINRA OTC",
                        "short_pct_float": si.get("short_pct_float"),
                        "short_interest": si.get("short_interest"),
                        "float_shares": si.get("float_shares"),
                        "short_history": si.get("history") or [],
                        "days_to_cover": days,
                        "float_source": si.get("float_source"),
                        "source": si.get("source") or "Nasdaq/FINRA OTC",
                        "provider": si.get("provider") or ("nasdaq" if "Nasdaq" in str(si.get("source") or "") else None),
                        "listing_exchange": si.get("listing_exchange"),
                        "as_of": si.get("settlement_date") or None,
                        "published_date": si.get("published_date"),
                    }
                    # 将每期官方空头报告与相同结算日期附近的收盘价对齐，识别空头变化与价格关系。
                    try:
                        short_history = si.get("history") or []
                        aligned = []
                        # Only fetch price history when there are settlement records to align.
                        if short_history:
                            df_hist_for_advice = await asyncio.to_thread(_fetch_for_advice, sym)
                        if df_hist_for_advice is not None and len(df_hist_for_advice) and short_history:
                            _df = df_hist_for_advice.copy()
                            if "date" in _df.columns:
                                _df["_date"] = pd.to_datetime(_df["date"], errors="coerce").dt.strftime("%Y-%m-%d")
                            else:
                                _df["_date"] = pd.to_datetime(_df.index, errors="coerce").strftime("%Y-%m-%d")
                            _df = _df.dropna(subset=["_date"]).sort_values("_date")
                            for h in short_history:
                                try:
                                    raw_d = str(h.get("date") or "")
                                    parsed_d = pd.to_datetime(raw_d, errors="coerce")
                                    hd = parsed_d.strftime("%Y-%m-%d") if pd.notna(parsed_d) else raw_d[:10]
                                    prior = _df[_df["_date"] <= hd]
                                    if prior.empty:
                                        continue
                                    close = float(prior.iloc[-1]["close"])
                                    aligned.append({"date": hd, "short_interest": h.get("short_interest"),
                                                    "days_to_cover": h.get("days_to_cover"), "close": close})
                                except Exception:
                                    continue
                        aligned.sort(key=lambda x: x["date"])
                        behavior = {"state": "insufficient", "label": "历史数据不足",
                                    "short_change_pct": None, "price_change_pct": None, "history": aligned}
                        if len(aligned) >= 2:
                            prev, cur = aligned[-2], aligned[-1]
                            si0, si1 = float(prev["short_interest"]), float(cur["short_interest"])
                            p0, p1 = float(prev["close"]), float(cur["close"])
                            sc = (si1 / si0 - 1) * 100 if si0 > 0 else None
                            pc = (p1 / p0 - 1) * 100 if p0 > 0 else None
                            if sc is not None and pc is not None:
                                if sc >= 5 and pc <= -2:
                                    state, label = "A", "空头增加 · 股价下跌"
                                elif sc >= 5 and pc >= 2:
                                    state, label = "B", "空头增加 · 股价上涨"
                                elif sc <= -5 and pc >= 2:
                                    state, label = "C", "空头减少 · 股价上涨"
                                elif sc <= -5 and pc <= -2:
                                    state, label = "D", "空头减少 · 股价下跌"
                                else:
                                    state, label = "mixed", "变化不明显 / 信号混合"
                                behavior = {"state": state, "label": label,
                                            "short_change_pct": round(sc, 2), "price_change_pct": round(pc, 2),
                                            "from_date": prev["date"], "to_date": cur["date"], "history": aligned}
                        metrics["short_behavior"] = behavior
                    except Exception:
                        pass
                    raw_settlement = str(si.get("settlement_date") or "").strip()
                    if raw_settlement:
                        try:
                            from datetime import datetime
                            bar_date = datetime.strptime(raw_settlement, "%m/%d/%Y").date().isoformat()
                        except ValueError:
                            bar_date = raw_settlement[:10]
            except Exception:
                metrics = {}
        # 美股优先官方空头复合指标；缺失或复合分无法计算时，提供成交量历史分位作为“替代参考”，
        # 并明确标注它不是空头拥挤度。A股继续使用原成交量分位口径。
        need_volume_reference = (not metrics) if not is_us else (not metrics or metrics.get("score") is None)
        if need_volume_reference:
            # Reuse the price history already fetched for short-interest alignment.
            df = df_hist_for_advice
            if df is None:
                df = await asyncio.to_thread(_fetch_for_advice, sym)
            _volume_started = time.perf_counter()
            volume_metrics = _compute_crowding_from_df(df) if df is not None else {}
            _log_api_stage("stock_advice", "volume_fallback_calculation", _volume_started, rows=len(df) if df is not None else 0)
            if df is not None and len(df):
                try:
                    raw_date = df["date"].iloc[-1] if "date" in df.columns else df.index[-1]
                    bar_date = raw_date.strftime("%Y-%m-%d") if hasattr(raw_date, "strftime") else str(raw_date)[:10]
                except Exception:
                    bar_date = ""
            if volume_metrics:
                previous_metrics = metrics or {}
                metrics = dict(volume_metrics)
                metrics.update({
                    "score": None,
                    "metric_type": "volume_percentile",
                    "source": (
                        "日线成交量历史分位（替代参考，非空头拥挤度）" if is_us
                        else "日线成交量"
                    ),
                    "as_of": bar_date or None,
                })
                if is_us:
                    for key in ("short_pct_float", "days_to_cover", "short_behavior",
                                "short_interest_status", "short_interest_note", "reason",
                                "provider", "listing_exchange"):
                        if previous_metrics.get(key) is not None:
                            metrics[key] = previous_metrics[key]
                    if previous_metrics.get("metric_type") == "short_interest_incomplete":
                        metrics["short_interest_note"] = (
                            metrics.get("short_interest_note") or
                            "已取得部分官方空头数据，但缺少流通股数或有效 DTC，无法计算复合评分。"
                        )
                metrics["volume_history"] = _build_volume_crowding_history(df, limit=60)
        if short_interest_note:
            metrics["short_interest_status"] = "unavailable"
            metrics["short_interest_note"] = short_interest_note
        # 保存有效指标快照；中性状态也记录，不以 advice 是否为空作为门槛。
        if metrics and (metrics.get("percentile") is not None or metrics.get("score") is not None or metrics.get("days_to_cover") is not None):
            from datetime import date
            import cache as _cache
            snapshot_date = bar_date or date.today().isoformat()
            row = {
                "bar_date": snapshot_date,
                "level": metrics.get("level") or "",
                "percentile": metrics.get("percentile"),
                "score": metrics.get("score"),
                "metric_type": metrics.get("metric_type") or "",
                "speed": metrics.get("speed") or "",
                "divergence": metrics.get("divergence") or "",
                "advice": metrics.get("advice") or "",
                "reason": metrics.get("reason") or "",
                "source": metrics.get("source") or "",
                "provider": metrics.get("provider"),
                "listing_exchange": metrics.get("listing_exchange"),
                "as_of": metrics.get("as_of") or snapshot_date,
                "short_interest": metrics.get("short_interest"),
                "float_shares": metrics.get("float_shares"),
                "short_pct_float": metrics.get("short_pct_float"),
                "days_to_cover": metrics.get("days_to_cover"),
                "price": metrics.get("close"),
                "volume": metrics.get("volume"),
                "avg_volume_20": metrics.get("avg_volume_20"),
                "history": metrics.get("volume_history"),
                "short_history": metrics.get("short_history") or (metrics.get("short_behavior") or {}).get("history"),
                "short_behavior": metrics.get("short_behavior"),
                "published_date": metrics.get("published_date"),
                "float_source": metrics.get("float_source"),
                "speed_change_pct": metrics.get("speed_chg"),
                "price_change_pct": metrics.get("price_chg"),
                "quality_status": "partial" if metrics.get("metric_type") == "short_interest_incomplete" else "valid",
            }
            try:
                _advice_write_started = time.perf_counter()
                _cache.append_position_advice(sym, row)
                _log_api_stage("stock_advice", "advice_snapshot_write", _advice_write_started)
            except Exception:
                pass
        import cache as _cache
        _advice_read_started = time.perf_counter()
        timeline = _cache.get_position_advice(sym) or []
        _log_api_stage("stock_advice", "advice_timeline_read", _advice_read_started, rows=len(timeline))
        # 本次外部数据源不可用/指标缺失时，恢复最后一份有效持久化快照。
        # 明确标记为历史回退，绝不把旧数据伪装成实时数据。
        if not metrics or (metrics.get("percentile") is None and metrics.get("score") is None):
            saved = next((r for r in timeline if isinstance(r, dict) and
                          (r.get("percentile") is not None or r.get("score") is not None or
                           r.get("days_to_cover") is not None or r.get("short_pct_float") is not None)), None)
            if saved:
                metrics = {
                    "percentile": saved.get("percentile"),
                    "score": saved.get("score"),
                    "metric_type": saved.get("metric_type") or "persisted_snapshot",
                    "level": saved.get("level") or "",
                    "speed": saved.get("speed") or "",
                    "divergence": saved.get("divergence") or "",
                    "advice": saved.get("advice") or "",
                    "reason": saved.get("reason") or "",
                    "source": saved.get("source") or "",
                    "short_interest": saved.get("short_interest"),
                    "short_history": saved.get("short_history") or [],
                    "short_behavior": saved.get("short_behavior") or {},
                    "published_date": saved.get("published_date"),
                    "float_source": saved.get("float_source"),
                    "speed_chg": saved.get("speed_change_pct"),
                    "price_chg": saved.get("price_change_pct"),
                    "float_shares": saved.get("float_shares"),
                    "short_pct_float": saved.get("short_pct_float"),
                    "days_to_cover": saved.get("days_to_cover"),
                    "provider": saved.get("provider"),
                    "listing_exchange": saved.get("listing_exchange"),
                    "as_of": saved.get("as_of") or saved.get("bar_date"),
                    "volume_history": saved.get("history") if saved.get("metric_type") == "volume_percentile" else None,
                    "data_status": "stale_fallback",
                    "is_stale": True,
                    "stale_since": saved.get("bar_date"),
                }
        return {"success": True, "symbol": sym, "current": metrics, "timeline": timeline[:60]}
    except Exception as e:
        return {"success": False, "advice": None, "timeline": [], "error": str(e)[:120]}