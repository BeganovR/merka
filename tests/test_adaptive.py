from copy import deepcopy
from datetime import date, timedelta

import pytest

from foodbot.adaptive import adaptive_tdee, ema_weight_series
from foodbot.coaching import analyse_report
from foodbot.reports import period_report
from foodbot.storage import Store

END = date(2026, 11, 12)


def history(days=28, *, change=0, kcal=2000):
    return [{"day": (END - timedelta(days=days - n - 1)).isoformat(), "logged_kcal": kcal,
             "complete": True, "weight_kg": 84 + change * n / 7,
             "protein_g": 140, "target_kcal": 2000} for n in range(days)]


def test_ema_is_daily_median_sorted_and_never_invents_missing_days():
    rows = [{"day": "2026-11-12", "kg": 82}, {"day": "2026-11-10", "kg": 84},
            {"day": "2026-11-10", "kg": 86}]
    series = ema_weight_series(rows)
    assert [row["day"] for row in series] == ["2026-11-10", "2026-11-12"]
    assert series[0]["kg"] == series[0]["ema_kg"] == 85
    assert series[1]["ema_kg"] == pytest.approx(85 + (1 - .75 ** 2) * (82 - 85))
    assert rows[0]["kg"] == 82


@pytest.mark.parametrize("alpha", [0, 1.1, True, float("nan")])
def test_ema_rejects_invalid_alpha(alpha):
    with pytest.raises(ValueError):
        ema_weight_series([], alpha=alpha)


@pytest.mark.parametrize("value", [0, -1, True, float("nan"), float("inf")])
def test_ema_rejects_invalid_weights(value):
    with pytest.raises(ValueError):
        ema_weight_series([{"day": END.isoformat(), "kg": value}])


@pytest.mark.parametrize("size,confidence", [(14, "low"), (28, "moderate")])
def test_stable_full_logs_give_approximate_range_not_new_goal(size, confidence):
    result = adaptive_tdee(history(size), END, window_days=size)
    assert result["ready"]
    assert result["estimate_kcal"] == 2000
    assert result["range_kcal"][0] < 2000 < result["range_kcal"][1]
    assert result["confidence"] == confidence
    assert result["ema_trend_kg_per_week"] == 0
    assert "7700" in result["caution"] and "не статистический" in result["caution"]
    assert "target_kcal" not in result
    assert all("niddk.nih.gov" in source for source in result["sources"])


def test_steady_loss_increases_estimated_expenditure_but_is_not_exact_7700_truth():
    result = adaptive_tdee(history(change=-.4), END)
    assert result["ready"]
    assert 2300 <= result["estimate_kcal"] <= 2500
    assert -.45 < result["ema_trend_kg_per_week"] < -.3
    assert result["range_kcal"][1] - result["range_kcal"][0] >= 600


@pytest.mark.parametrize("missing", ["absent", "unconfirmed", "none", "no_weight"])
def test_missing_data_never_becomes_zero_or_an_accepted_estimate(missing):
    rows = history()
    if missing == "absent":
        del rows[10]
    elif missing == "unconfirmed":
        rows[10]["complete"] = False
    elif missing == "none":
        rows[10]["logged_kcal"] = None
    else:
        for row in rows:
            row["weight_kg"] = None
    result = adaptive_tdee(rows, END)
    assert not result["ready"]
    assert result["estimate_kcal"] is None and result["range_kcal"] is None
    if missing != "no_weight":
        assert result["average_logged_kcal"] == 2000


def test_fourteen_complete_days_do_not_pretend_to_be_twenty_eight():
    rows = history(14)
    assert not adaptive_tdee(rows, END)["ready"]
    assert adaptive_tdee(rows, END, window_days=14)["ready"]


@pytest.mark.parametrize("condition", ["sparse", "gap", "endpoint", "abrupt", "rapid", "implausible_intake"])
def test_estimation_guardrails_block_bad_or_water_sensitive_windows(condition):
    rows = history()
    if condition == "sparse":
        for n, row in enumerate(rows):
            if n % 2:
                row["weight_kg"] = None
    elif condition == "gap":
        for row in rows[8:12]:
            row["weight_kg"] = None
    elif condition == "endpoint":
        for row in rows[-3:]:
            row["weight_kg"] = None
    elif condition == "abrupt":
        rows[12]["weight_kg"] = 80
    elif condition == "rapid":
        rows = history(change=-1.2)
    else:
        rows[0]["logged_kcal"] = 7000
    result = adaptive_tdee(rows, END)
    assert not result["ready"]
    assert result["blockers"]
    assert result["estimate_kcal"] is None


def test_future_data_ignored_and_duplicate_days_cannot_inflate_completeness():
    rows = history()
    expected = adaptive_tdee(rows, END)
    future = {**rows[-1], "day": (END + timedelta(days=1)).isoformat(), "weight_kg": 40}
    assert adaptive_tdee([*rows, future], END) == expected
    with pytest.raises(ValueError, match="Дубли"):
        adaptive_tdee([*rows, deepcopy(rows[0])], END)


def test_report_and_coaching_expose_ema_and_fallback_to_fourteen_complete_days():
    store = Store(":memory:")
    try:
        for row in history(14):
            day = row["day"]
            store.add_meal("m:" + day, day, "Еда", [{"name": "Рацион", "grams": 1000, "source": "label",
                           "per100": {"kcal": 200, "protein": 14, "fat": 6.5, "carbs": 21.4}}])
            store.mark_complete(day, "c:" + day)
            store.add_weight("w:" + day, day, row["weight_kg"])
        report = period_report(store, END)
        assert report["adaptive_tdee"]["ready"]
        assert report["adaptive_tdee"]["window_days"] == 14
        assert not report["adaptive_windows"]["28"]["ready"]
        assert all(row["ema_weight_kg"] == 84 for row in report["days"])
        assert "приблизительно 2000 ккал/сут" in report["text"]
        analysis = analyse_report(report)
        assert analysis["metrics"]["weight"]["ema_latest_kg"] == 84
        assert analysis["metrics"]["adaptive_tdee"]["window_days"] == 14
        assert "tdee_estimate" in {item["id"] for item in analysis["observations"]}
        assert report["proposal"] is None
        assert store.profile()["target_kcal"] == 2000
    finally:
        store.close()
