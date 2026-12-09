from trading_tool.strategy_engine import TrendType, classify_trend_label


def test_four_character_trend_labels():
    assert classify_trend_label(TrendType.BEAR, "", {}, 100) == "空头趋势"
    assert classify_trend_label(TrendType.RANGE, "", {}, 100) == "区间震荡"
    assert classify_trend_label(TrendType.BULL, "强多头排列", {5: 105, 10: 103}, 106) == "强势多头"
    assert classify_trend_label(TrendType.BULL, "多头排列", {5: 102, 10: 100}, 103) == "震荡多头"
    assert classify_trend_label(TrendType.BULL, "多头排列", {5: 99, 10: 101}, 98) == "多头回调"


def test_trend_labels_are_four_characters():
    labels = [
        classify_trend_label(TrendType.BULL, "强多头排列", {5: 105, 10: 103}, 106),
        classify_trend_label(TrendType.BULL, "多头排列", {5: 99, 10: 101}, 98),
        classify_trend_label(TrendType.RANGE, "", {}, 100),
        classify_trend_label(TrendType.BEAR, "", {}, 100),
    ]
    assert all(len(label) == 4 for label in labels)
