from pathlib import Path


def test_watchlist_refresh_uses_business_api_without_health_preflight():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("async function _loadWatchlistBody(forceRefresh)")
    end = source.index("// 编辑某只自选备注", start)
    body = source[start:end]

    assert "Cloudflare 静态前端可先探测 Render" not in body
    assert "probeBackendAlive(!!forceRefresh)" not in body


def test_watchlist_refresh_does_not_auto_hard_purge_on_repeated_clicks():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("async function _loadWatchlistBody(forceRefresh)")
    end = source.index("// 编辑某只自选备注", start)
    body = source[start:end]

    assert "hardQ" not in body
    assert "hard=1" not in body


def test_watchlist_rate_limit_does_not_fall_back_to_snapshot():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("async function _loadWatchlistBody(forceRefresh)")
    end = source.index("// 编辑某只自选备注", start)
    body = source[start:end]

    rate_limit = body.index("限流是业务层明确拒绝")
    snapshot_fallback = body.index("业务接口报错不等于整个后端不可用")
    assert rate_limit < snapshot_fallback
    assert body.count("throw new Error('429: '") == 1
    assert "if (!res.ok)" in body
    assert "'HTTP ' + res.status" in body



def test_short_interest_lookup_is_nonblocking_for_watchlist():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("def _get_cached_short(code: str) -> dict:")
    end = source.index("\n\n_FINRA_TOKEN_CACHE", start)
    body = source[start:end]

    assert "_SHORT_EXECUTOR.submit(_refresh_short_cache, key)" in body
    assert "_fetch_us_short_interest(code)" not in body
    assert "_fetch_us_short_interest(key)" not in body


def test_watchlist_crowding_annotation_does_not_call_network_fallbacks():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("def _fill_crowding_if_missing(stocks: list) -> list:")
    end = source.index("\ndef _annotate_and_maybe_refresh_dates", start)
    body = source[start:end]

    assert "_fetch_volume_only" not in body
    assert "_get_cached_short(code)" in body


def test_watchlist_refresh_watchdog_handles_stalled_partial_progress():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    assert "if age > 180:" in source
    assert "pdata['stalled'] = True" in source
    assert "entry['ts'] = time.time()" in source


def test_dashboard_crowding_shows_raw_short_metrics_when_composite_is_unavailable():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("function renderWatchlist(stocks)")
    end = source.index("function rememberActionSnap(s)", start)
    body = source[start:end]

    assert "s.short_pct_float" in body
    assert "s.days_to_cover" in body
    assert "单项指标" not in body
    assert "回补 " in body
    assert "空头 " in body
    # A single raw metric must not be represented as a composite score.
    assert "复合评分缺失时直接展示" in body


def test_crowding_market_detection_handles_china_exchange_suffixes():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    assert "def _is_us_crowding_symbol(code: str, market: str = \"\") -> bool:" in source
    assert 'raw.endswith((".SH", ".SZ", ".BJ"))' in source
    assert 'raw.startswith(("SH", "SZ", "BJ"))' in source
    assert 'is_us = _is_us_crowding_symbol(code, status.market)' in source
    assert 'is_us = _is_us_crowding_symbol(code, s.get("market"))' in source



def test_a_share_crowding_is_computed_in_live_status_path():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("def get_stock_status(code: str, name: str, days: int = 1250) -> StockStatus:")
    end = source.index("def _status_to_dict", start)
    body = source[start:end]

    assert "_is_us_crowding_symbol(code, status.market)" in body
    assert "and 'volume' in df.columns" in body
    assert "status.crowding_pct = round(pct, 1)" in body
    assert 'status.crowding_source = "成交量历史分位"' in body
    assert "_fetch_volume_only" not in body


def test_a_share_crowding_dashboard_value_has_no_out_of_100_suffix():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("const pctText = hasPct")
    end = source.index("if (hasShortPct || hasDtc)", start)
    body = source[start:end]
    assert "s.market === '美股' ? '/100' : ''" in body
    assert "Number(pct).toFixed(1) + '/100'" not in body


def test_watchlist_snapshot_fallback_requires_confirmed_backend_outage():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("async function _loadWatchlistBody(forceRefresh)")
    end = source.index("// 编辑某只自选备注", start)
    body = source[start:end]

    catch_start = body.index("// 业务接口报错不等于整个后端不可用")
    catch_end = body.index("let usedSnap = false;", catch_start)
    gate = body[catch_start:catch_end]
    assert "await confirmBackendUnavailable()" in gate
    assert "if (!backendUnavailable)" in gate
    assert gate.index("if (!backendUnavailable)") < gate.index("return;")
    assert "探测自身异常时采取保守策略，不切快照" in gate

    snapshot = body.index("const snap = await fetchWatchlistSnapshot();", catch_end)
    assert snapshot > catch_end


def test_dashboard_crowding_comment_does_not_trip_single_metric_assertion():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("function renderWatchlist(stocks)")
    end = source.index("function rememberActionSnap(s)", start)
    body = source[start:end]
    assert "单项指标" not in body


def test_snapshot_display_label_does_not_pollute_canonical_updated_at():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("function applyWatchlistSnapshot(json)")
    end = source.index("async function loadWatchlist", start)
    block = source[start:end]
    assert "_lastWatchUpdatedAt = asOf;" in block
    assert "updated_at: asOf ? (asOf + ' · ' + tag) : tag" in block


def test_successful_watchlist_api_response_exits_snapshot_mode_immediately():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("async function _loadWatchlistBody(forceRefresh)")
    end = source.index("// 编辑某只自选备注", start)
    block = source[start:end]
    api_request = block.index("apiWithTimeout('/api/watchlist'")
    response = block.index("const json = await res.json();", api_request)
    success = block.index("if (!json.success) throw new Error", response)
    mark_up = block.index("markBackendUp();", success)
    leave = block.index("leaveSnapshotMode();", mark_up)
    computing = block.index("if (json.computing)", leave)
    assert response < success < mark_up < leave < computing


def test_watchlist_shows_local_cache_before_waiting_for_live_api():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("async function _loadWatchlistBody(forceRefresh)")
    end = source.index("// 编辑某只自选备注", start)
    body = source[start:end]

    local_cache = body.index("const localSnapshot = loadWatchlistLocalCache();")
    apply_cache = body.index("applyWatchlistSnapshot(localSnapshot);", local_cache)
    live_request = body.index("apiWithTimeout('/api/watchlist'", apply_cache)
    assert local_cache < apply_cache < live_request
    assert "fetchWatchlistSnapshot().then(function (snapshot)" in body
    assert "_watchlistLiveRevision !== revisionAtStart" in body
    assert "_watchlistLiveRevision += 1;" in body


def test_late_snapshot_cannot_overwrite_successful_live_watchlist_response():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("async function _loadWatchlistBody(forceRefresh)")
    end = source.index("// 编辑某只自选备注", start)
    body = source[start:end]

    fallback = body.index("fetchWatchlistSnapshot().then(function (snapshot)")
    revision_guard = body.index("_watchlistLiveRevision !== revisionAtStart", fallback)
    live_success = body.index("_watchlistLiveRevision += 1;", body.index("apiWithTimeout('/api/watchlist'"))
    assert fallback < revision_guard < live_success


def test_local_snapshot_updates_initial_loading_state_before_overlay_decision():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("async function _loadWatchlistBody(forceRefresh)")
    end = source.index("// 编辑某只自选备注", start)
    body = source[start:end]

    restored = body.index("applyWatchlistSnapshot(localSnapshot);")
    refresh_state = body.index("hasRows = !!(_lastWatchRows && _lastWatchRows.length);", restored)
    loading_branch = body.index("if (hasRows)", refresh_state)
    assert restored < refresh_state < loading_branch


def test_watchlist_non_429_http_errors_preserve_status_and_backend_detail():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("async function _loadWatchlistBody(forceRefresh)")
    end = source.index("// 编辑某只自选备注", start)
    body = source[start:end]

    request = body.index("apiWithTimeout('/api/watchlist'")
    non_ok = body.index("if (!res.ok)", request)
    parse_error = body.index("const errBody = await res.json()", non_ok)
    status = body.index("'HTTP ' + res.status", parse_error)
    assert request < non_ok < parse_error < status
    assert "接口异常：' + apiErrorText" in body
    assert "（保留上次数据）" in body
    assert "已保留上次数据" in body



def test_watchlist_backend_resource_contention_uses_cooldown_instead_of_retry_thread_storm():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    assert "ent['retry_after'] = time.time() + 20" in source
    assert "out['refresh_deferred'] = True" in source
    assert "if retry_after > now and isinstance(cache.get('data'), dict):" in source
    # Force refresh must not block a worker thread waiting 45 seconds for the global semaphore.
    assert "_BG_SEM.acquire(timeout=45)" not in source


def test_watchlist_auth_pending_polling_is_bounded_with_backoff():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    assert "let _wlAuthPollCount = 0;" in source
    assert "const delays = [1000, 2000, 4000, 8000, 12000]" in source
    assert "scheduleWatchlistAuthRetry();" in source
    assert "}, 600);" not in source


def test_watchlist_resource_deferred_response_stops_frontend_polling_and_keeps_rows():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("async function _loadWatchlistBody(forceRefresh)")
    end = source.index("// 编辑某只自选备注", start)
    body = source[start:end]
    assert "if (json.refresh_deferred)" in body
    assert "mergeWatchRows(deferredStocks, _lastWatchRows)" in body
    assert "_watchWasComputing = false;" in body
    assert "后台计算资源繁忙，已保留现有行情" in body



def test_watchlist_navigation_abort_is_silent_and_does_not_probe_backend():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    assert "let _appPageLeaving = false;" in source
    assert "window.addEventListener('pagehide'" in source
    assert "window.addEventListener('pageshow'" in source
    assert "if (_appPageLeaving || (e && (e.code === 'API_ABORTED' || e.name === 'AbortError')))" in source
    assert "请求已取消" in source
    # Abort/cancel handling must happen before the ordinary business-error health probe.
    start = source.index("async function _loadWatchlistBody(forceRefresh)")
    end = source.index("// 编辑某只自选备注", start)
    body = source[start:end]
    catch_block = body.index("} catch(e) {")
    abort_branch = body.index("e.code === 'API_ABORTED'", catch_block)
    health_probe = body.index("await confirmBackendUnavailable()", catch_block)
    assert abort_branch < health_probe


def test_watchlist_timeout_is_not_misclassified_as_backend_outage():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    helper = source[source.index("async function apiWithTimeout"):source.index("// 登录态")]
    assert "timeoutError.code = 'API_TIMEOUT'" in helper
    assert "cancelled || (e && e.name === 'AbortError')" in helper
    assert "if (timedOut)" in helper
    assert "if (e && e.code === 'API_TIMEOUT')" in source
    assert "请求超时（保留上次数据）" in source


def test_fetch_abort_does_not_mark_backend_down():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("async function api(path")
    end = source.index("// 取 JSON（带容错）", start)
    body = source[start:end]
    assert "opts.signal.aborted" in body
    assert "if (!cancelled)" in body


def test_watchlist_local_cache_persists_all_dashboard_metric_columns():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("function persistWatchlistCache(stocks, meta)")
    end = source.index("function loadWatchlistLocalCache()", start)
    body = source[start:end]
    for field in (
        "high_low", "high_low_type", "role", "valuation", "valuation_detail",
        "nine_turn_daily", "nine_turn_monthly", "nine_turn_daily_state",
        "nine_turn_monthly_state", "crowding_pct", "crowding_level",
        "crowding_speed", "crowding_source", "short_pct_float", "days_to_cover",
    ):
        assert field + ":" in body
    assert "const complete = stocks.every" in body
    assert "stocks.length < expectedCount" in body


def test_watchlist_computing_partial_rows_never_overwrite_local_complete_cache():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("async function _loadWatchlistBody(forceRefresh)")
    end = source.index("// 编辑某只自选备注", start)
    body = source[start:end]
    computing_start = body.index("if (json.computing)")
    computing_end = body.index("_wlPollCount = 0;", computing_start)
    computing = body[computing_start:computing_end]
    assert "persistWatchlistCache(" not in computing
    # Only the fully completed response persists the full merged rows.
    assert "persistWatchlistCache(merged" in body


def test_watchlist_response_crowding_history_and_persistence_are_nonblocking():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("def _fill_crowding_if_missing(stocks: list) -> list:")
    end = source.index("\ndef _annotate_and_maybe_refresh_dates", start)
    body = source[start:end]
    assert "_cached_pos_advice_history(code)" in body
    assert "_persist_pos_advice_async(code, s)" in body
    assert "_cache.get_position_advice(" not in body
    assert "_cache.append_position_advice(" not in body
    assert "_POS_ADVICE_IO.submit(" in source
    assert "_POS_ADVICE_HISTORY_PENDING" in source
    assert "_POS_ADVICE_WRITE_PENDING" in source


def test_watchlist_crowding_history_loader_deduplicates_remote_reads():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("def _load_pos_advice_history_async")
    end = source.index("\ndef _cached_pos_advice_history", start)
    body = source[start:end]
    assert "if key in _POS_ADVICE_HISTORY_PENDING" in body
    assert "_cache.get_position_advice(key)" in body
    assert "_POS_ADVICE_HISTORY_PENDING.discard(key)" in body


def test_watchlist_crowding_persistence_deduplicates_same_symbol_day():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("def _persist_pos_advice_async")
    end = source.index("\ndef _fill_crowding_if_missing", start)
    body = source[start:end]
    assert "marker = (key, day)" in body
    assert "marker in _POS_ADVICE_WRITE_PENDING" in body
    assert "_cache.append_position_advice(key, payload)" in body
    assert "_POS_ADVICE_WRITE_RETRY" in body


def test_watchlist_cold_start_does_not_read_persisted_status_serially_in_request_path():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("    # 无可用缓存：骨架 + 后台计算", source.index("def get_watchlist_status"))
    end = source.index("            all_fresh = bool(seeded)", start)
    cold_seed = source[start:end]
    assert "_load_persisted_status(" not in cold_seed
    assert "冷启动 API 响应不能逐只同步读取远端状态缓存" in cold_seed
    # Persistent rows are still recovered inside background compute workers.
    compute_start = source.index("def _compute_watchlist")
    compute_end = source.index("\nif __name__ == \"__main__\"", compute_start)
    compute = source[compute_start:compute_end]
    assert "persisted = _load_persisted_status(cu)" in compute


def test_watchlist_strategy_skips_full_fibonacci_history_replay():
    strategy_source = Path("trading_tool/strategy_engine.py").read_text(encoding="utf-8")
    watchlist_source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")

    assert "include_fib_history: bool = True" in strategy_source
    assert "if include_fib_history and not _lite else []" in strategy_source
    assert watchlist_source.count("strategy.analyze(df, include_fib_history=False)") == 2


def test_watchlist_user_rows_are_loaded_once_and_offloaded_from_event_loop():
    source = Path("trading_tool/web_app.py").read_text(encoding="utf-8")
    start = source.index('@app.get("/api/watchlist")')
    end = source.index('\n\n@app.', start + 1)
    body = source[start:end]

    assert "await asyncio.to_thread(_read_watchlist_items)" in body
    assert 'user_list_worker_queue_wait' in body
    assert "return watchlist_store.get_all(user_id, token or None)" in body
    assert "watchlist_items=items" in body
    assert body.count("watchlist_store.get_all(") == 1



def test_watchlist_background_task_exception_is_logged_and_not_marked_complete():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("def _background_refresh(")
    end = source.index("\n\ndef get_watchlist_status", start)
    body = source[start:end]

    assert "logger.exception(" in body
    assert "data['refresh_failed'] = True" in body
    assert "data['progress'] = {'done': done, 'total': total}" in body
    assert "data['progress'] = {'done': total, 'total': total}" in body
    assert body.index("if refresh_exception is not None:") < body.index(
        "data['progress'] = {'done': total, 'total': total}"
    )


def test_watchlist_frontend_stops_polling_and_preserves_rows_on_task_failure():
    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("async function _loadWatchlistBody(forceRefresh)")
    end = source.index("// 编辑某只自选备注", start)
    body = source[start:end]

    failed = body.index("if (json.refresh_failed)")
    computing = body.index("if (json.computing)", failed)
    assert failed < computing
    failure_branch = body[failed:computing]
    assert "mergeWatchRows(json.stocks, _lastWatchRows)" in failure_branch
    assert "_watchWasComputing = false;" in failure_branch
    assert "后台刷新失败（保留上次数据）" in failure_branch
    assert "return;" in failure_branch



def test_watchlist_force_refresh_reuses_an_active_background_task():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("        if need_refresh:")
    end = source.index("        else:\n            out['computing'] = bool(cache.get('refreshing'))", start)
    body = source[start:end]

    assert "if c2 and c2.get('refreshing'):" in body
    assert "out['computing'] = True" in body
    assert "if start_refresh:" in body
    assert "stuck = bool(c2 and c2.get('refreshing') and force)" not in body
    assert "c2['refreshing'] = False" not in body



def test_watchlist_refresh_batch_telemetry_is_aggregate_and_redacted():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("def _compute_watchlist(")
    end = source.index("\ndef _background_refresh", start)
    body = source[start:end]

    assert "watchlist_refresh_batch " in body
    assert "print(" in body
    assert "flush=True" in body
    assert "worker_ms_median" in body
    assert "worker_ms_p90" in body
    assert "worker_ms_max" in body
    assert "queue_wait_ms_p90" in body
    assert "sources={_source_counts}" in body
    assert "logger.info(" not in body
    assert "_worker_timings.append((_elapsed_ms, _queue_wait_ms))" in body
    assert "logger.exception(\"[watchlist] 单只股票计算失败\")" in body
    assert "单只股票计算失败: %s" not in body

    background_start = source.index("def _background_refresh(")
    background_end = source.index("\ndef get_watchlist_status", background_start)
    background = source[background_start:background_end]
    assert "后台看板刷新任务失败 symbols=%s" in background
    assert "key=%s" not in background


def test_verify_fresh_skips_redundant_price_fetch_for_current_bar_date():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("def verify_and_refresh_symbols(")
    end = source.index("\ndef _tag_stocks_date_freshness", start)
    body = source[start:end]

    # Preserve the existing strict official-close and complete-row requirement.
    assert "if before and _row_is_official_close(before, code) and not _row_incomplete(before):" in body
    assert "watchlist_verify_fresh " in body
    assert "flush=True" in body
    assert "_patch_row_price_date(base, code, name)" in body


def test_watchlist_repeated_force_refresh_does_not_purge_during_active_refresh():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("def get_watchlist_status(")
    end = source.index("\ndef _warm_default_watchlist(", start)
    body = source[start:end]

    assert 'refresh_in_progress = bool(cache and cache.get("refreshing"))' in body
    assert "and not refresh_in_progress" in body
    assert "elif hard and not refresh_in_progress:" in body
    assert "if c2 and c2.get('refreshing'):" in body

def test_append_action_log_skips_watch_actions_before_remote_history_read():
    source = Path("trading_tool/cache.py").read_text(encoding="utf-8")
    start = source.index("def append_action_log(")
    end = source.index("\n\n# ---------------------------------------------------------------------------", start)
    body = source[start:end]

    watch_guard = body.index("if _is_watch_action(row.get(\"action\")):")
    history_read = body.index("get_action_log(symbol)")
    assert watch_guard < history_read



def test_manual_refresh_reuses_fresh_official_status_without_persisted_read():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("def _compute_watchlist(")
    end = source.index("\ndef _background_refresh", start)
    body = source[start:end]

    seed = body.index('bust_status_cache and not fl and prev')
    official_close = body.index("_row_is_official_close(prev, cu)", seed)
    cache_seed = body.index('_STATUS_CACHE[cu] = {"ts": time.time(), "data": dict(prev)}', seed)
    cached_lookup = body.index("return _status_dict_cached(code, name, 300, force_live=fl)", cache_seed)

    # Only complete, official-close rows that passed the existing stale check are seeded.
    assert seed < official_close < cache_seed < cached_lookup
    assert "if bust_status_cache:" in body
    assert "fl = _row_close_is_stale(prev, cu)" in body
    assert "and not _row_incomplete(prev)" in body


def test_manual_refresh_does_not_seed_stale_or_incomplete_status_rows():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    start = source.index("def _compute_watchlist(")
    end = source.index("\ndef _background_refresh", start)
    body = source[start:end]
    seed_start = body.index("if (\n                    bust_status_cache and not fl and prev")
    seed_end = body.index("return _status_dict_cached", seed_start)
    seed_block = body[seed_start:seed_end]

    assert "not _row_incomplete(prev)" in seed_block
    assert "_row_is_official_close(prev, cu)" in seed_block
    assert "not fl" in seed_block



def test_append_action_log_skips_identical_same_day_persistence(monkeypatch):
    import sys

    sys.path.insert(0, str(Path("trading_tool").resolve()))
    try:
        import cache as cache_module
    finally:
        sys.path.pop(0)

    existing = [{
        "date": "2026-12-04",
        "action": "关注买入",
        "strength": 2,
        "side": "buy",
        "timing": "回踩",
        "trend": "多头",
        "price": 12.5,
        "reason": "same reason",
    }]
    writes = {"cache": 0, "db": 0}
    monkeypatch.setattr(cache_module, "get_action_log", lambda symbol: existing)
    monkeypatch.setattr(cache_module, "set_json", lambda *args, **kwargs: writes.__setitem__("cache", writes["cache"] + 1))
    monkeypatch.setattr(cache_module, "_action_log_upsert_db", lambda *args, **kwargs: writes.__setitem__("db", writes["db"] + 1))

    cache_module.append_action_log("TEST", {
        "date": "2026-12-04",
        "action": "关注买入",
        "strength": 2,
        "side": "buy",
        "timing": "回踩",
        "trend": "多头",
        "price": 12.5,
        "reason": "same reason",
    })

    assert writes == {"cache": 0, "db": 0}


def test_append_action_log_persists_changed_same_day_action(monkeypatch):
    import sys

    sys.path.insert(0, str(Path("trading_tool").resolve()))
    try:
        import cache as cache_module
    finally:
        sys.path.pop(0)

    existing = [{
        "date": "2026-12-04",
        "action": "关注买入",
        "strength": 2,
        "side": "buy",
        "timing": "回踩",
        "trend": "多头",
        "price": 12.5,
        "reason": "old reason",
    }]
    writes = {"cache": 0, "db": 0}
    monkeypatch.setattr(cache_module, "get_action_log", lambda symbol: existing)
    monkeypatch.setattr(cache_module, "set_json", lambda *args, **kwargs: writes.__setitem__("cache", writes["cache"] + 1))
    monkeypatch.setattr(cache_module, "_action_log_upsert_db", lambda *args, **kwargs: writes.__setitem__("db", writes["db"] + 1))

    cache_module.append_action_log("TEST", {
        "date": "2026-12-04",
        "action": "关注买入",
        "strength": 2,
        "side": "buy",
        "timing": "回踩",
        "trend": "多头",
        "price": 12.5,
        "reason": "updated reason",
    })

    assert writes == {"cache": 1, "db": 1}


def test_action_timeline_exposes_exact_date_close_on_quote_payload():
    api = Path("trading_tool/web_app.py").read_text(encoding="utf-8")
    helper_start = api.index("def _action_log_payload(")
    helper_end = api.index("\n\ndef _rate_check", helper_start)
    helper = api[helper_start:helper_end]
    assert "_cache.get_action_log(symbol)" in helper
    assert "_cache.get_daily_cache(symbol)" in helper
    assert 'bar.get("trade_date") or bar.get("date")' in helper
    assert '"close_price": close_by_date.get' in helper
    assert '"price":' not in helper  # persisted signal-time price is never rewritten

    # Both quote-cache hits and freshly calculated quote responses use this helper.
    assert 'cached_hit["action_log"] = _action_log_payload(req.symbol)' in api
    assert '"action_log": action_log_payload' in api

    source = Path("frontend/index.html").read_text(encoding="utf-8")
    start = source.index("function renderActionLogList(")
    end = source.index("// === 方案D", start)
    body = source[start:end]
    assert "信号价" in body
    # The API still carries exact-date close data, but the compact timeline intentionally shows only signal price.
    assert "收盘价" not in body
    assert "r.close_price" not in body
    assert "Number(r.close_price).toFixed(2)" not in body


def _load_nine_turn_strength_adjuster():
    import ast
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_adjust_nine_turn_strength")
    module = ast.Module(body=[node], type_ignores=[])
    namespace = {}
    exec(compile(module, "trading_tool/watchlist.py", "exec"), namespace)
    return namespace["_adjust_nine_turn_strength"]


def test_nine_turn_strength_requires_all_buy_layers_for_five_of_five():
    adjust = _load_nine_turn_strength_adjuster()
    layers = {
        "系统层（趋势+指标）": {"通过": True, "状态": "趋势=多头趋势"},
        "工具层（斐波那契反应）": {"通过": True, "状态": "买点确认=True"},
        "时机层（九转+量价+Fib）": {"通过": True, "买侧通过": True, "卖侧通过": False, "状态": "买侧确认：上涨九转9 + 量价支持"},
    }
    assert adjust(3, layers, "buy")[0] == 5


def test_nine_turn_signal_remains_visible_but_strength_is_downgraded_on_layer_conflict():
    adjust = _load_nine_turn_strength_adjuster()
    layers = {
        "系统层（趋势+指标）": {"通过": False, "状态": "趋势识别=多头回调"},
        "工具层（斐波那契反应）": {"通过": False, "状态": "无有效斐波那契买点"},
        "时机层（九转+量价+Fib）": {"通过": True, "买侧通过": True, "卖侧通过": False, "状态": "买侧确认：上涨九转9 + 量价支持"},
    }
    strength, detail = adjust(3, layers, "buy")
    assert strength == 3
    assert "系统层" in detail
    assert "时机层同向通过" in detail


def test_nine_turn_strength_does_not_award_buy_five_when_any_layer_fails():
    adjust = _load_nine_turn_strength_adjuster()
    layers = {
        "系统层（趋势+指标）": {"通过": True, "状态": "趋势=多头趋势"},
        "工具层（斐波那契反应）": {"通过": False, "状态": "未确认"},
        "时机层（九转+量价+Fib）": {"通过": True, "买侧通过": True, "卖侧通过": False, "状态": "买侧确认：上涨九转9 + 量价支持"},
    }
    assert adjust(3, layers, "buy")[0] == 4


def test_sell_strength_does_not_treat_buy_only_fibonacci_layer_as_sell_confirmation():
    adjust = _load_nine_turn_strength_adjuster()
    layers = {
        "系统层（趋势+指标）": {"通过": True, "状态": "趋势=空头趋势"},
        "工具层（斐波那契反应）": {"通过": True, "状态": "买侧确认"},
        "时机层（九转+量价+Fib）": {"通过": True, "买侧通过": False, "卖侧通过": True, "状态": "卖侧确认：下跌九转9 + 量价支持"},
    }
    strength, detail = adjust(3, layers, "sell")
    assert strength == 4
    assert "卖侧暂不计分" in detail


def test_buy_strength_does_not_borrow_sell_side_timing_confirmation():
    adjust = _load_nine_turn_strength_adjuster()
    layers = {
        "系统层（趋势+指标）": {"通过": True, "状态": "趋势=多头趋势"},
        "工具层（斐波那契反应）": {"通过": True, "状态": "买点确认=True"},
        "时机层（九转+量价+Fib）": {"通过": True, "买侧通过": False, "卖侧通过": True, "状态": "卖侧确认：上涨九转9 + 量价支持"},
    }
    strength, detail = adjust(3, layers, "buy")
    assert strength == 4
    assert "时机层方向不符" in detail


def test_sell_strength_does_not_borrow_buy_side_timing_confirmation():
    adjust = _load_nine_turn_strength_adjuster()
    layers = {
        "系统层（趋势+指标）": {"通过": True, "状态": "趋势=空头趋势"},
        "工具层（斐波那契反应）": {"通过": False, "状态": "买点未确认"},
        "时机层（九转+量价+Fib）": {"通过": True, "买侧通过": True, "卖侧通过": False, "状态": "买侧确认：下跌九转9 + 量价支持"},
    }
    strength, detail = adjust(3, layers, "sell")
    assert strength == 3
    assert "时机层方向不符" in detail


def test_sell_strength_uses_sell_flag_when_both_timing_sides_pass():
    adjust = _load_nine_turn_strength_adjuster()
    layers = {
        "系统层（趋势+指标）": {"通过": True, "状态": "趋势=空头趋势"},
        "工具层（斐波那契反应）": {"通过": False, "状态": "无卖侧Fib"},
        # StrategyResult.status 文案优先显示买侧，但两侧布尔值都应保留。
        "时机层（九转+量价+Fib）": {
            "通过": True, "买侧通过": True, "卖侧通过": True,
            "状态": "买侧确认：下跌九转9 + 量价支持",
        },
    }
    strength, detail = adjust(3, layers, "sell")
    assert strength == 4
    assert "时机层同向通过" in detail


def test_every_nine_turn_action_branch_uses_three_layer_strength_adjustment():
    source = Path("trading_tool/watchlist.py").read_text(encoding="utf-8")
    compute_start = source.index("def compute_stock_status_from_df(")
    compute_end = source.index("\\ndef get_stock_status(", compute_start)
    compute_body = source[compute_start:compute_end]
    status_start = source.index("def get_stock_status(")
    status_end = source.index("\\ndef _warm_default_watchlist(", status_start)
    status_body = source[status_start:status_end]

    # The watchlist has separate dataframe and cached-status calculation paths.
    # Every Nine-turn branch in both paths must use the same layer-aware adjuster.
    assert compute_body.count("_adjust_nine_turn_strength(") == 5
    assert status_body.count("_adjust_nine_turn_strength(") == 4
    assert "status.action_strength = 5 if nt_complete" not in compute_body + status_body
    assert "status.action_strength = 4 if nt_complete" not in compute_body + status_body
