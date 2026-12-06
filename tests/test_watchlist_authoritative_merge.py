from pathlib import Path


FRONTEND = (Path(__file__).resolve().parents[1] / "frontend" / "index.html").read_text(encoding="utf-8")


def test_successful_server_watchlist_is_authoritative_when_merging_rows():
    assert "function mergeWatchRows(incoming, previous, preserveMissing = true)" in FRONTEND
    assert "if (preserveMissing && !seen[code]) out.push(_lockFresherRow(s));" in FRONTEND
    assert FRONTEND.count("mergeWatchRows(stocks, _lastWatchRows, false)") == 2


def test_empty_supabase_watchlist_is_not_replaced_by_stale_local_symbols():
    assert "if (Array.isArray(sbItems)) return { items: sbItems, source: 'supabase' };" in FRONTEND


def test_fibonacci_history_retries_transient_gets_and_ignores_stale_symbol_responses():
    assert "async function _fetchFibHistoryWithRetry(path)" in FRONTEND
    assert "await apiJSON(path, {}, false, true)" in FRONTEND
    assert "requestSeq !== _fibHistoryRequestSeq || requestSymbol !== String(currentSymbol)" in FRONTEND
