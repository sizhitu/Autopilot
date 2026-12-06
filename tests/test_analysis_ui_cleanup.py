from __future__ import annotations

import importlib.util
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_analysis_page_removes_low_use_backtest_and_sample_ui():
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    panel_start = html.index("<!-- 分析结果面板")
    panel_end = html.index("<!-- /分析模式视图 -->", panel_start)
    panel = html[panel_start:panel_end]

    # Keep real-symbol analysis; remove CSV upload, synthetic/demo and backtest UI.
    assert 'onclick="runAnalysis()"' in html
    assert 'id="csvFile"' not in html
    assert 'accept=".csv"' not in html
    assert 'CSV<input' not in html
    assert 'onclick="loadSample()"' not in panel
    assert "模拟数据" not in panel
    for removed in (
        "viewBacktest", "backtestView", "btStats", "btEquityCanvas",
        "btDrawdownCanvas", "tradeTableBody", "runBacktest", "loadSample",
        "drawBacktest", "drawEquityChart", "drawDrawdownChart",
    ):
        assert removed not in html
    for removed_id in ("capital", "position", "entryPrice"):
        assert f'id="{removed_id}"' not in html
    assert "/api/backtest" not in html

    analysis_js = html[
        html.index("// === 真实标的分析 ==="):
        html.index("// 分析工具默认真实标的")
    ]
    assert "if (!currentSymbol)" in analysis_js
    assert "请先搜索并选择股票代码" in analysis_js
    assert "fetchQuote(currentSymbol, currentName, currentMarket)" in analysis_js
    assert "FormData" not in analysis_js
    assert "csvFile" not in analysis_js
    assert "CSV" not in analysis_js



def test_fibonacci_levels_are_already_saved_inside_analysis_history():
    web_app = (ROOT / "trading_tool/web_app.py").read_text(encoding="utf-8")
    assert '"fib_levels": [' in web_app
    assert '"data": payload["data"]' in web_app
    assert "analysis_store.add(user[\"id\"], req.symbol" in web_app


def test_analysis_history_archive_preserves_jsonb_payload():
    path = ROOT / "scripts/archive/archive_analysis_history.py"
    spec = importlib.util.spec_from_file_location("archive_analysis_history", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)

    frame = module._rows_to_frame([{
        "id": 1,
        "user_id": "user-1",
        "symbol": "NVDA",
        "name": "NVIDIA",
        "created_at": "2026-11-11T00:00:00Z",
        "result_json": {"data": {"fib_levels": [{"level": 0.618, "price": 100.0}]}},
    }])
    archived = frame.loc[0, "result_json"]
    assert isinstance(archived, str)
    assert json.loads(archived)["data"]["fib_levels"][0]["level"] == 0.618


def test_analysis_history_archive_reads_all_pages():
    source = (ROOT / "scripts/archive/archive_analysis_history.py").read_text(encoding="utf-8")
    assert ".range(start, start + page_size - 1)" in source
    assert "start += page_size" in source
    assert '.table("analysis_history")' in source
    assert '"result_json"' in source


def test_fibonacci_panel_keeps_signal_history_with_concise_fallback_dates():
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")

    assert "const fibUpdatedAt = String((meta && meta.end_date) || (meta && meta.updated_at) || (data && data.updated_at) || '').slice(0, 10);" in html
    assert "历史强信号" in html
    assert "loadFibSignalHistory();" in html
    assert "const date = String(fl.signal_date || '').slice(0,10);" in html
    assert "if (!date) continue;" in html
    history_loader = html[html.index("async function loadFibSignalHistory()"):html.index("function updateResults(data, meta, nineTurn)")]
    assert "const dataDate =" not in history_loader
    assert "fl.signal_date || dataDate" not in history_loader
    assert 'class="fib-history-head"' in html
    assert "记录于" not in html
    assert "旧记录未保存信号发生日" not in html
    assert "仅供参考 · 不构成投资建议" not in html
    assert "刷新</button>" not in html[html.index("历史强信号"):html.index("document.getElementById('chartMeta')")]


def test_fibonacci_history_columns_date_last_and_confirmation_markers_restored():
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    assert 'grid-template-columns:minmax(0,1.35fr) 34px minmax(78px,1.05fr) minmax(68px,.9fr) minmax(58px,.75fr)' in html
    assert 'grid-template-columns:minmax(0,1.2fr) 28px minmax(70px,1.05fr) minmax(62px,.9fr) minmax(50px,.75fr)' in html
    assert 'fib-history-head span:nth-last-child(-n+2),.fib-history-date,.fib-history-performance { text-align:right; }' in html
    assert "const bearish = ev.side === 'bearish';" in html
    assert "fib-history-bullish" in html
    assert "fib-history-bearish" in html
    assert "fib-history-direction" in html
    assert "fib-history-star" in html
    assert "aria-label=\"强信号\"" in html
    assert "data.fib_signal_history" in html
    assert 'class="fib-history-date"' in html
    assert 'class="fib-star">★</span>' in html
    assert '.fib-history-bullish .fib-history-direction { color:var(--green); }' in html
    assert '.fib-history-bearish .fib-history-direction { color:var(--red); }' in html
    assert '.fib-history-row { padding:7px 0; border-bottom:1px solid var(--border); font-size:11px; }' in html
    assert 'border-radius:6px' not in html[html.index('.fib-history-row {'):html.index('/* 图表 */')]
    assert 'fl.reacted' in html
    assert 'fl.tested' in html
    assert 'fl.reaction_signal' in html
    assert 'fib-history-head,.fib-history-row' in html
    assert '@media (max-width:520px)' in html



def test_fibonacci_history_keeps_two_sections_and_shows_wave_range_under_price():
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    update_results = html[html.index("function updateResults(data, meta, nineTurn)"):]
    history_loader = html[html.index("async function loadFibSignalHistory()"):html.index("function updateResults(data, meta, nineTurn)")]

    # Fibonacci keeps only the existing current-level section and historical strong-signal section.
    assert 'id="fibSignalHistoryBody"' in update_results
    assert "历史强信号" in update_results
    assert 'id="fibAnalysisSnapshotsBody"' not in html
    assert "历史分析记录" not in update_results
    assert "const snapshotByDate" not in history_loader

    # New events retain the historical swing endpoints and render them beneath the signal price.
    assert "swing_start_price: ev.swing_start_price == null ? null : Number(ev.swing_start_price)" in history_loader
    assert "swing_end_price: ev.swing_end_price == null ? null : Number(ev.swing_end_price)" in history_loader
    assert "const hasWaveRange = Number.isFinite(ev.swing_start_price)" in history_loader
    assert "' + waveLow.toFixed(2) + '–' + waveHigh.toFixed(2)" in history_loader
    assert '<span>价格 / 波段区间</span>' in history_loader
    assert "esc(ev.price) + waveRangeHTML" in history_loader
    assert "_fetchFibHistoryWithRetry('/api/history?symbol=' + symbol + '&limit=5')" in history_loader
    assert "forward_5d_return_pct" in history_loader

    # Historical event payloads already carry the wave endpoints from the signal date.
    engine = (ROOT / "trading_tool/strategy_engine.py").read_text(encoding="utf-8")
    assert '"swing_start_price": round(float(swing["start_price"]), 4)' in engine
    assert '"swing_end_price": round(float(swing["end_price"]), 4)' in engine


def test_current_fibonacci_levels_show_their_own_wave_range():
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    update_results = html[html.index("function updateResults(data, meta, nineTurn)"):]
    renderer = html[html.index("const _renderFibGroup"):html.index("if (_fibBull.length)")]

    # Current levels use the same detected swing anchors as the backend Fib calculation.
    assert "const _fibSwing = (data && data.chart_data && data.chart_data.fib_swing) || null;" in update_results
    assert "_fibSwing.direction !== side" in update_results
    assert "start_price" in update_results and "end_price" in update_results
    assert "_currentFibWave('bullish')" in update_results
    assert "_currentFibWave('bearish')" in update_results

    # The renderer is declared before updateResults; validate the column header and numeric-only range there.
    assert "const rangeColumnLabel = '参考价 / ' + rangeLabel;" in renderer
    assert "rangeLabel = '波段区间'" in renderer
    assert "参考价 / 计算区间" not in renderer
    assert "waveRange.low.toFixed(2) + '–' + waveRange.high.toFixed(2)" in renderer
    assert "rangeLabel + ' ' + waveRange.low.toFixed(2)" not in renderer
    assert "rangeHTML}</span>" in renderer
    # Fallback levels are based on the analysis window, not a confirmed swing.
    assert "{ low: _low, high: _high }, '计算区间'" in update_results


def test_fibonacci_panel_renders_bullish_and_bearish_current_levels():
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    update_results = html[html.index("function updateResults(data, meta, nineTurn)"):]

    assert "const _fibBull = Array.isArray(data && data.fib_levels) ? data.fib_levels : [];" in update_results
    assert "const _fibBear = Array.isArray(data && data.fib_bearish_levels) ? data.fib_bearish_levels : [];" in update_results
    assert "_renderFibGroup('↑ 上涨波段 · 回撤支撑位', _fibBull, 'bullish', _currentFibWave('bullish'))" in update_results
    assert "_renderFibGroup('↓ 下跌波段 · 反弹阻力位', _fibBear, 'bearish', _currentFibWave('bearish'))" in update_results
    assert "近期强信号按交易日时效筛选；波段归属单独展示" in update_results
    assert "if (ev.is_recent_20d !== true) return false;" in update_results
    assert "const hasSignal = !!event;" in update_results
    assert "不使用 fib_levels.reacted 兜底" in update_results
    assert "const _latestFibEvent = (level, side) =>" in update_results
    assert "if (side && ev.side !== side) return false;" in update_results
    assert "matches.sort((a, b) => String(b.signal_date).localeCompare(String(a.signal_date)));" in update_results
    assert "const _chartData = (data && data.chart_data) || {};" in update_results
    assert "const _fallbackLevels = [" in update_results
    assert "'参考区间 · Fib 回撤位'" in update_results
    assert "当前没有达到确认条件的有效 Fib 波段" not in update_results

def _fibonacci_test_bars(lows, volumes):
    import pandas as pd

    dates = pd.date_range("2026-08-01", periods=len(lows), freq="D")
    rows = []
    for i, (low, volume) in enumerate(zip(lows, volumes)):
        rows.append({
            "date": dates[i],
            "open": 86.0,
            "high": 86.7 if 84.0 <= low < 90.0 else 100.0,
            "low": float(low),
            "close": (86.3 + (i - 1) * 0.1) if 84.0 <= low < 90.0 else (90.0 if i == 0 else 96.0),
            "volume": float(volume),
        })
    rows[0]["low"] = 80.0
    rows[0]["close"] = 90.0
    return pd.DataFrame(rows)


def _get_fibonacci_0786(frame):
    from trading_tool.strategy_engine import FujimotoStrategy

    strategy = FujimotoStrategy()
    # Isolate touch-episode behavior from the separately tested swing detector.
    strategy._detect_valid_fib_swing = lambda df, lookback=120: {
        "direction": "bullish", "start_idx": 0, "end_idx": 0,
        "start_price": 80.0, "end_price": 100.0,
            "confirmation_idx": 0,
    }
    levels, *_ = strategy._calc_fibonacci(frame, lookback=60)
    return next(level for level in levels if level.level == 0.786)


def test_fibonacci_confirmation_is_emitted_once_per_continuous_touch_episode():
    frame = _fibonacci_test_bars(
        lows=[80, 84.2, 84.2, 84.2, 95],
        volumes=[100, 100, 130, 200, 100],
    )

    level = _get_fibonacci_0786(frame)

    assert level.reacted is True
    assert level.signal_date == "2026-08-04"
    assert level.reaction_signal == "放量止跌"


def test_fibonacci_can_emit_a_new_confirmation_after_price_leaves_and_retests():
    frame = _fibonacci_test_bars(
        lows=[80, 84.2, 84.2, 95, 84.2, 84.2, 84.2],
        volumes=[100, 100, 130, 100, 100, 150, 300],
    )

    level = _get_fibonacci_0786(frame)

    assert level.reacted is True
    assert level.signal_date == "2026-08-06"
    assert level.reaction_signal == "放量止跌"


def test_current_fibonacci_levels_show_confirmation_date_as_a_separate_column():
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    update_results = html[html.index("function updateResults(data, meta, nineTurn)"):]
    renderer = update_results[update_results.index("const _renderFibGroup"):update_results.index("if (_fibBull.length)")]

    assert '<span>最近确认</span>' in renderer
    assert '<span>信号日期</span><span>所属波段</span>' in renderer
    assert "波段最近确认" not in renderer
    assert "class=\"fib-table-head\"" in renderer
    assert "grid-template-columns:30px minmax(100px,1.1fr) minmax(140px,1.4fr) minmax(72px,.75fr) minmax(52px,.55fr)" in html
    assert "grid-template-columns:24px minmax(64px,1fr) minmax(76px,1.2fr) minmax(44px,.7fr) minmax(36px,.55fr)" in html
    assert "column-gap:0;" in html
    assert ".fib-table-head > span:nth-child(2),.fib-row > span:nth-child(2) { margin-left:10px; }" in html
    assert ".fib-table-head > span:nth-child(n+3),.fib-row > span:nth-child(n+3) { margin-left:4px; }" in html
    assert ".fib-table-head > span:nth-child(n+3),.fib-row > span:nth-child(n+3) { margin-left:3px; }" in html
    assert "@media (max-width:520px)" in html
    assert ".fib-table-head > span:nth-child(4) { text-align:right; }" in html
    assert ".fib-table-head > span,.fib-row > span { min-width:0; }" in html
    assert "white-space:normal;overflow-wrap:anywhere;" in html



def test_current_fibonacci_reference_rows_restore_recent_history_signals_and_wave_status():
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    update_results = html[html.index("function updateResults(data, meta, nineTurn)"):]
    renderer = update_results[update_results.index("const _fibHistory"):update_results.index("if (_fibBull.length)")]

    assert "const _fibHistory = Array.isArray(data && data.fib_signal_history)" in renderer
    assert "Math.abs(Number(ev.level) - Number(level)) < 0.0005" in renderer
    assert "if (side && ev.side !== side) return false;" in renderer
    assert "matches.sort((a, b) => String(b.signal_date).localeCompare(String(a.signal_date)));" in renderer
    assert "if (ev.is_recent_20d !== true) return false;" in renderer
    assert "const hasSignal = !!event;" in renderer
    assert "fallbackSignal" not in renderer
    assert "ev.swing_confirmation_date" in renderer
    assert "if ((asOfAt - confirmedAt) / 86400000 > 90) return '已过期';" in renderer
    assert "if (ev.is_current_wave === true) return '当前波段';" in renderer
    assert "if (ev.is_current_wave === false) return '前波段';" in renderer
    assert "const statusClass = status === '当前波段' ? 'fib-wave-valid' : (status === '已过期' ? 'fib-wave-expired' : (status === '前波段' ? 'fib-wave-previous' : 'fib-wave-unknown'));" in renderer
    assert "const rangeColumnLabel = '参考价 / ' + rangeLabel;" in renderer
    assert '<span>最近确认</span><span>信号日期</span><span>所属波段</span>' in renderer
    assert "_renderFibGroup('↑ 上涨波段 · 回撤支撑位', _fibBull, 'bullish', _currentFibWave('bullish'))" in update_results
    assert "_renderFibGroup('↓ 下跌波段 · 反弹阻力位', _fibBear, 'bearish', _currentFibWave('bearish'))" in update_results
    assert "_renderFibGroup('参考区间 · Fib 回撤位', _fallbackLevels, null," in update_results
    assert "fib-wave-expired" in html
    # Recent prior-wave confirmations remain visible with their wave status; expired events stay historical.
    assert "const event = _latestFibEvent(fl.level, side);" in renderer
    assert "ev.is_recent_20d !== true" in renderer
    assert "ev.is_current_wave === false" in renderer
    assert "最近20个交易日内的强信号；所属波段单独标记" in renderer
    assert "const hasSignal = !!event;" in renderer


def test_fibonacci_history_displays_each_signal_five_day_performance():
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    loader = html[html.index("async function loadFibSignalHistory()"):html.index("function updateResults(data, meta, nineTurn)")]
    assert '<span>5日表现</span>' in loader
    assert "forward_5d_return_pct: ev.forward_5d_return_pct == null ? null : Number(ev.forward_5d_return_pct)" in loader
    assert "forward_5d_status: ev.forward_5d_status || null" in loader
    assert "(ev.forward_5d_return_pct > 0 ? '+' : '') + ev.forward_5d_return_pct.toFixed(2)" in loader
    assert "ev.forward_5d_return_pct > 0 ? 'positive'" in loader
    assert "ev.forward_5d_return_pct < 0 ? 'negative'" in loader
    assert ".fib-history-performance.positive { color:var(--green); }" in html
    assert ".fib-history-performance.negative { color:var(--red); }" in html
    assert "信号触发日收盘价至第5个交易日收盘价的方向收益" in loader
    assert "待观察" in loader
    assert "暂无数据" in loader
    assert "forward_5d_win_rate" not in loader[loader.index("box.innerHTML ="):]
    assert "forward_5d_sample_size" not in loader[loader.index("box.innerHTML ="):]



def test_position_page_keeps_ladder_reference_but_removes_change_calculator():
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    ladder_view = html[html.index('id="ladderView"'):html.index('<!-- 分析模式视图 -->')]

    assert "藤本茂阶梯参考" in ladder_view
    assert 'id="buyLadderTable"' in ladder_view
    assert 'id="sellLadderTable"' in ladder_view
    assert "涨跌幅计算器" not in ladder_view
    assert 'id="calcChange"' not in html
    assert 'id="calcResult"' not in html
    assert "calcLadder" not in html



def test_watchlist_shows_analysis_final_advice_without_replacing_original_action():
    watchlist = (ROOT / "trading_tool/watchlist.py").read_text(encoding="utf-8")
    html = (ROOT / "frontend/index.html").read_text(encoding="utf-8")

    # Reuse the strategy analysis already run for each watchlist row.
    assert "result = strategy.analyze(df, include_fib_history=False)" in watchlist
    assert "status.strategy_signal = nt_signal" in watchlist
    assert 'status.strategy_action = str(result.action or "")' in watchlist
    assert "dict(result.layers_consistent)" in watchlist
    assert "status.strategy_nine_turn = dict(nt)" in watchlist
    status_start = watchlist.index("def get_stock_status(")
    status_end = watchlist.find("\ndef ", status_start + 5)
    if status_end < 0:
        status_end = len(watchlist)
    assert "status.strategy_signal = nt_signal" in watchlist[status_start:status_end]

    # The same strategy inputs are serialized and passed to the same decision function as analysis detail.
    for field in ("strategy_signal", "strategy_action", "strategy_layers", "strategy_nine_turn"):
        assert f"'{field}':" in watchlist
        assert f"s.{field}" in html
    assert "synthesizeDecision(actionText, s.strategy_signal, s.strategy_action, s.strategy_layers, actStr, s.strategy_nine_turn)" in html
    assert "synthesizeDecision(boardAct, data.signal, data.action, data.layers, boardMeta.strength, nineTurn)" in html

    # Original board action and strength remain visible as the first line.
    assert "const actionText = s.action || s.signal || '观望';" in html
    assert "const actStr = Number(s.action_strength || 0);" in html
    assert "const strengthHtml = (actionText !== '观望' && actStr >= 1)" in html
    assert "const strategyStrengthText = strategySyn && strategySyn.strength >= 1" in html
    assert "最终：${strategyLabel}" in html
    assert 'wl-head-primary">信号校验' in html
    assert '<span class="wl-board-signal"><span>' in html
    assert html.index('<span class="wl-board-signal">') < html.index("${strategyAdviceHtml}</td>")
    assert "#watchlistTable td:nth-child(7) .wl-strategy-advice" in html
    signal_css_start = html.index("#watchlistTable td:nth-child(7) .wl-board-signal {")
    signal_css_end = html.index("#watchlistTable td:nth-child(7) .wl-act-str {", signal_css_start)
    assert "color:var(--text-dim);" in html[signal_css_start:signal_css_end]
    assert "font-size:9px" in html[html.index("#watchlistTable td:nth-child(7) .wl-board-signal"):html.index("#watchlistTable td:nth-child(7) .wl-act-str {")]
    assert "font-size:12px" in html[html.index("#watchlistTable td:nth-child(7) .wl-strategy-advice"):html.index("#watchlistTable td:nth-child(7) .wl-act-str {")]
    assert "font-weight:750" in html[html.index("#watchlistTable td:nth-child(7) .wl-strategy-advice"):html.index("#watchlistTable td:nth-child(7) .wl-act-str {")]
    assert '<span class="wl-board-signal"><span>' in html


def test_legacy_watchlist_cache_is_recomputed_until_strategy_advice_exists():
    watchlist = (ROOT / "trading_tool/watchlist.py").read_text(encoding="utf-8")
    assert 'str(cached_row.get("strategy_signal") or "").strip()' in watchlist
    assert '"strategy_signal")' in watchlist[watchlist.index("def _row_richness"):watchlist.index("def _row_fresher")]
