from datetime import date, timedelta

import pytest

from foodbot.reports import period_report, report_evidence
from foodbot.storage import Store

END = date(2026, 11, 12)
FOOD = {"name": "Рацион", "grams": 1000, "per100": {"kcal": 200, "protein": 14, "fat": 6.5, "carbs": 21.4}, "source": "label"}


@pytest.fixture
def store():
    result = Store(":memory:")
    yield result
    result.close()


def meal(store, day, kcal=2000, *, complete=False):
    stamp = day.isoformat()
    store.add_meal("food:" + stamp, stamp, "Еда", [{**FOOD, "grams": kcal / 2}])
    if complete:
        store.mark_complete(stamp, "complete:" + stamp)


def test_empty_week_is_unknown_consumption_not_a_fourteen_thousand_deficit(store):
    report = period_report(store, END)
    assert report["planned_kcal"] == 14000
    assert report["logged_kcal"] == 0
    assert report["difference_kcal"] is None
    assert all(day["logged_kcal"] is None for day in report["days"])
    assert "7 дней без еды в дневнике" in report["text"]
    assert "-14000" not in report["text"]
    assert report["proposal"] is None


def test_incomplete_days_are_reported_without_requiring_day_close(store):
    meal(store, END, 1500)
    meal(store, END - timedelta(days=1), 2500)
    report = period_report(store, END)
    assert report["planned_kcal"] == 14000
    assert report["logged_kcal"] == 4000
    assert report["covered_plan_kcal"] == 4000
    assert report["difference_kcal"] == 0
    assert report["logged_days"] == 2
    assert report["missing_days"] == 5
    assert report["confirmed_days"] == 2
    assert report["automatic_complete_days"] == 2
    assert "не означает дефицит" in report["text"]
    assert "закрывай" not in report["text"]


def test_over_budget_and_exact_daily_comparison(store):
    meal(store, END, 3000)
    report = period_report(store, END)
    assert report["difference_kcal"] == 1000
    assert "+1000 ккал" in report["text"]
    assert "не означает дефицит" in report["text"]


def test_report_evidence_has_unique_dates_previous_coverage_and_no_archived_opinions(store):
    meal(store, END, 1200, complete=True)
    meal(store, END - timedelta(days=7), 2000, complete=True)
    report = period_report(store, END)
    evidence = report_evidence(report["agent_context"])
    stamps = [row["day"] for row in evidence["daily"]]
    assert len(stamps) == 28
    assert stamps == sorted(set(stamps))
    assert evidence["previous_period"]["summary"]["logged_kcal"] == {"average": 2000, "days": 1}
    assert evidence["previous_period"]["summary"]["weight_kg"] == {"average": None, "days": 0}
    assert evidence["current_period"]["coverage"]["manual_complete_days"] == 1
    assert "previous_decisions" not in evidence
    assert len(evidence["current_meals_by_day"][END.isoformat()]) == 1


def test_snapshots_preserve_old_targets_and_current_fallback_is_explicit(store):
    yesterday = END - timedelta(days=1)
    store.set_state("target_snapshot:" + yesterday.isoformat(), {"target_kcal": 2000})
    store.update_profile({"target_kcal": 2300})
    meal(store, yesterday)
    meal(store, END)
    report = period_report(store, END)
    assert report["planned_kcal"] == 15800
    assert report["covered_plan_kcal"] == 4300
    assert report["target_snapshots"] == 1
    assert "текущему ориентиру 2300" in report["text"]


@pytest.mark.parametrize("end,expected", [(date(2024, 2, 29), 29), (date(2025, 2, 28), 28),
                                         (date(2026, 11, 12), 12), (date(2026, 12, 31), 31)])
def test_month_bounds_include_exact_calendar_days(store, end, expected):
    report = period_report(store, end, "month")
    assert report["start"] == end.replace(day=1).isoformat()
    assert report["end"] == end.isoformat()
    assert len(report["days"]) == expected
    assert report["planned_kcal"] == expected * 2000


def test_weight_comparison_uses_daily_median_and_sufficient_distinct_days(store):
    for offset in (0, 1, 2):
        day = END - timedelta(days=offset)
        store.add_weight("now:" + str(offset), day.isoformat(), 83)
        store.add_weight("prior:" + str(offset), (day - timedelta(days=7)).isoformat(), 84)
    store.add_weight("extra-today", END.isoformat(), 84)
    store.add_weight("outlier-today", END.isoformat(), 100)
    report = period_report(store, END)
    assert report["days"][-1]["weight_kg"] == 84
    assert report["weight_change_kg"] == pytest.approx(-2 / 3)
    assert "к прошлой неделе" in report["text"]
    assert report["days"][0]["weight_kg"] is None
    assert report["days"][0]["weight_trend_kg"] is None


def test_repeated_same_day_weights_cannot_create_fake_weight_comparison(store):
    for n in range(5):
        store.add_weight("now:" + str(n), END.isoformat(), 83)
        store.add_weight("prior:" + str(n), (END - timedelta(days=7)).isoformat(), 84)
    report = period_report(store, END)
    assert report["weight_change_kg"] is None
    assert report["weight_days"] == 1


def test_month_comparison_uses_previous_calendar_month(store):
    for n in range(3):
        store.add_weight("now:" + str(n), date(2026, 11, n + 1).isoformat(), 83)
        store.add_weight("prior:" + str(n), date(2026, 10, n + 1).isoformat(), 84)
    report = period_report(store, date(2026, 11, 30), "month")
    assert report["weight_change_kg"] == -1
    assert "к прошлому месяцу" in report["text"]


def test_future_measurements_and_food_do_not_leak_into_report(store):
    meal(store, END + timedelta(days=1), 4000)
    store.add_weight("future", (END + timedelta(days=1)).isoformat(), 50)
    report = period_report(store, END)
    assert report["logged_days"] == 0
    assert report["weight_days"] == 0


def test_protein_focus_uses_observations_without_cutting_calories(store):
    meal(store, END, 500)
    report = period_report(store, END)
    assert "белка мало" in report["text"]
    assert "учтена ли вся еда" in report["text"]
    assert report["proposal"] is None
    assert store.profile()["target_kcal"] == 2000


def test_calorie_change_is_only_a_proposal_from_sufficient_confirmed_history(store):
    for offset in range(28):
        day = END - timedelta(days=offset)
        meal(store, day, complete=True)
        store.add_weight("weight:" + str(offset), day.isoformat(), 84)
    report = period_report(store, END)
    assert report["proposal"]["target_kcal"] == 1900
    assert "твоего подтверждения" in report["text"]
    assert store.profile()["target_kcal"] == 2000


def test_changed_historical_targets_remove_unsafe_proposal_from_text_and_buttons(store):
    for offset in range(28):
        day = END - timedelta(days=offset)
        meal(store, day, complete=True)
        store.add_weight("weight:" + str(offset), day.isoformat(), 84)
    store.set_state("target_snapshot:" + (END - timedelta(days=20)).isoformat(), {"target_kcal": 2200})
    report = period_report(store, END)
    assert report["proposal"] is None
    assert "Предложение: 1900" not in report["text"]
    assert "Сохраняем текущие ориентиры" in report["text"]
    assert store.profile()["target_kcal"] == 2000


def test_user_facing_dates_and_telegram_lengths(store):
    report = period_report(store, END)
    assert "ноября 2026" in report["text"]
    assert "2026-11-12" not in report["text"]
    assert len(report["text"]) <= 3000
    assert len(report["caption"]) <= 1000
    with pytest.raises(ValueError):
        period_report(store, END, "year")
