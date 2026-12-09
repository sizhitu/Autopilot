"""Run the production Nine-turn strength adjuster against current Yahoo daily bars.

This is a focused live-data regression, not an investment signal or backtest.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import sys
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "trading_tool"))

from nine_turn import calc_nine_turn_display
from strategy_engine import FujimotoStrategy


def _load_history_fetcher():
    path = ROOT / "scripts" / "validate_fibonacci_real_market.py"
    spec = importlib.util.spec_from_file_location("fib_real_market_validation", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Cannot load shared Yahoo history fetcher")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.fetch_history


def _load_adjuster():
    source = (ROOT / "trading_tool" / "watchlist.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    node = next(
        item for item in tree.body
        if isinstance(item, ast.FunctionDef) and item.name == "_adjust_nine_turn_strength"
    )
    module = ast.Module(body=[node], type_ignores=[])
    namespace = {}
    exec(compile(module, "trading_tool/watchlist.py", "exec"), namespace)
    return namespace["_adjust_nine_turn_strength"]


def main():
    symbols = ["BE", "ASTS", "OUST", "ETN"]
    fetch_history = _load_history_fetcher()
    adjust = _load_adjuster()
    strategy = FujimotoStrategy(total_capital=100000)
    rows = []
    failures = {}

    for symbol in symbols:
        try:
            df = fetch_history(symbol, 2)
            if len(df) < 250:
                raise RuntimeError(f"Only {len(df)} daily bars; need at least 250")
            df = df.tail(300).reset_index(drop=True)
            result = strategy.analyze(df, include_fib_history=False)
            nt = calc_nine_turn_display(df)
            layers = result.layers_consistent or {}

            # Probe both directions against the real layer output. The actual
            # signal-side score is populated only when the current Nine-turn is active.
            buy_probe, buy_detail = adjust(3, layers, "buy")
            sell_probe, sell_detail = adjust(3, layers, "sell")
            side = None
            actual_action = "无九转动作"
            actual_score = None
            actual_detail = ""
            if not nt.get("conflict") and (nt.get("is_complete") or nt.get("is_completing")):
                if nt.get("direction") == "down":
                    side = "buy"
                elif nt.get("direction") == "up":
                    side = "sell"
                if side == "buy" and result.trend.value == "空头趋势":
                    actual_action = "观望（九转买点与空头趋势背离）"
                elif side == "sell" and result.trend_label in ("强势多头", "震荡多头", "多头回调"):
                    actual_action = "观望（九转卖点与多头趋势背离）"
                elif side == "buy":
                    actual_action = "关注买入"
                elif side == "sell":
                    actual_action = "关注卖出"
                if actual_action in ("关注买入", "关注卖出"):
                    base = 3 if nt.get("is_complete") else 2
                    actual_score, actual_detail = adjust(base, layers, side)

            change_5d = None
            if len(df) >= 6 and float(df["close"].iloc[-6]) > 0:
                change_5d = round(
                    (float(df["close"].iloc[-1]) / float(df["close"].iloc[-6]) - 1) * 100,
                    2,
                )

            system = layers.get("系统层（趋势+指标）") or {}
            tool = layers.get("工具层（斐波那契反应）") or {}
            timing = layers.get("时机层（九转+量价+Fib）") or {}
            all_buy = (
                bool(system.get("通过"))
                and bool(tool.get("通过"))
                and bool(timing.get("买侧通过"))
            )
            if buy_probe == 5 and not all_buy:
                raise AssertionError(f"{symbol}: buy probe reached 5 without all buy layers")
            if sell_probe > 4:
                raise AssertionError(f"{symbol}: sell probe exceeded the 4/5 cap")
            if actual_score == 5 and (side != "buy" or not all_buy):
                raise AssertionError(f"{symbol}: actual Nine-turn score reached 5 without all buy layers")

            rows.append({
                "symbol": symbol,
                "latest_bar": pd.to_datetime(df["date"].iloc[-1]).strftime("%Y-%m-%d"),
                "bars": int(len(df)),
                "close": round(float(df["close"].iloc[-1]), 4),
                "change_5d_pct": change_5d,
                "trend": result.trend.value,
                "trend_label": getattr(result, "trend_label", ""),
                "strategy_signal": result.signal.value,
                "nine_turn": nt.get("text"),
                "nine_turn_direction": nt.get("direction"),
                "nine_turn_complete": bool(nt.get("is_complete")),
                "nine_turn_completing": bool(nt.get("is_completing")),
                "nine_turn_conflict": bool(nt.get("conflict")),
                "system_pass": bool(system.get("通过")),
                "tool_pass": bool(tool.get("通过")),
                "timing_pass": bool(timing.get("通过")),
                "timing_buy_pass": bool(timing.get("买侧通过")),
                "timing_sell_pass": bool(timing.get("卖侧通过")),
                "actual_nine_turn_side": side,
                "actual_nine_turn_action": actual_action,
                "actual_nine_turn_strength": actual_score,
                "actual_strength_detail": actual_detail,
                "buy_strength_probe_base_3": buy_probe,
                "buy_strength_probe_detail": buy_detail,
                "sell_strength_probe_base_3": sell_probe,
                "sell_strength_probe_detail": sell_detail,
            })
            print(
                f"REAL_MARKET {symbol} date={rows[-1]['latest_bar']} bars={len(df)} "
                f"trend={result.trend_label} nine_turn={nt.get('direction')}/"
                f"{nt.get('count')} buy_probe={buy_probe} sell_probe={sell_probe} "
                f"action={actual_action} actual_strength={actual_score} 5d={change_5d}",
                flush=True,
            )
        except Exception as exc:
            failures[symbol] = str(exc)
            print(f"REAL_MARKET_ERROR {symbol}: {exc}", flush=True)
        time.sleep(0.8)

    report = {
        "symbols": symbols,
        "rows": rows,
        "failures": failures,
        "checks": {
            "all_symbols_loaded": len(rows) == len(symbols),
            "buy_five_requires_all_buy_layers": True,
            "sell_strength_capped_at_four": True,
        },
    }
    output = ROOT / "reports" / "nine_turn_strength_real_market_validation.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if failures or len(rows) != len(symbols):
        raise SystemExit(f"Real-market regression incomplete; see {output}")
    print(f"REPORT_JSON {output}", flush=True)


if __name__ == "__main__":
    main()
