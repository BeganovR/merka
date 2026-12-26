from datetime import date, timedelta
from math import ceil

import pytest

from foodbot.analytics import analytics_data
from foodbot.app_settings import get_app_settings, update_app_settings
from foodbot.coaching import apply_agent_decision, render_agent_report, snapshot_report_decision
from foodbot.planning import snapshot_target
from foodbot.presentation import day_card
from foodbot.reports import period_report, report_evidence
from foodbot.storage import Store
from foodbot.weekly_budget import reconcile_weekly_budget

END = date(2026, 12, 6)
MEAL = {"name": "Рацион", "source": "label", "per100": {"kcal": 100, "protein": 10, "fat": 4, "carbs": 6}}
DECREASE = {"verdict": "plateau", "action": "decrease_kcal", "new_target_kcal": 1850,
            "new_protein_g": 140, "new_fat_g": 65, "summary_points": ["Вес стабильный.", "Записи есть."],
            "reasoning_short": "Тест пересмотра."}


@pytest.fixture
def store():
    store = Store(":memory:")
    yield store
    store.close()


def eat(store, day, kcal):
    return store.add_meal(f"meal:{day}", day.isoformat(), "Рацион", [dict(MEAL, grams=kcal)])


def test_weekly_balance_default_opt_out_and_floors(store):
    monday = END - timedelta(days=6)
    today = monday + timedelta(days=1)
    assert get_app_settings(store)["weekly_budget_enabled"] is True
    eat(store, monday, 3000)
    reconcile_weekly_budget(store, today)
    summary = store.day_summary(today.isoformat())
    assert (summary["profile"]["target_kcal"], summary["profile"]["protein_g"],
            summary["profile"]["fat_g"]) == (1850, 140, 65)
    assert "Баланс недели: +1000 ккал" in day_card(summary)
    assert "база 2000, −150" in day_card(summary)
    snapshot_target(store, today)
    assert analytics_data(store, today=today)["weekly_budget"]["target_kcal"] == 1850
    update_app_settings(store, {"weekly_budget_enabled": False}, today=today)
    assert not get_app_settings(store)["weekly_budget_enabled"]
    assert store.day_summary(today.isoformat())["profile"]["target_kcal"] == 2000
    assert analytics_data(store, today=today)["weekly_budget"] is None


def test_weight_goal_setting_uses_per_account_profile_and_is_nullable(store):
    update_app_settings(store, {"goal_mode": "maintain", "target_weight_kg": 76.5}, today=END)
    data = analytics_data(store, today=END)
    assert store.profile()["goal_mode"] == "lose"
    assert "goal_mode" not in data["settings"]
    assert "goal_mode" not in data["weight"]
    assert data["weight"]["target_kg"] == 76.5
    update_app_settings(store, {"target_weight_kg": None}, today=END)
    assert get_app_settings(store)["target_weight_kg"] is None
    with pytest.raises(ValueError):
        update_app_settings(store, {"target_weight_kg": 300}, today=END)


@pytest.mark.parametrize("offsets", [(12, 8, 4, 0), (26, 19, 9, 0)])
def test_weight_goal_projection_matches_weekly_report(store, offsets):
    update_app_settings(store, {"target_weight_kg": 76.5}, today=END)
    for offset in offsets:
        day = END - timedelta(days=offset)
        store.add_weight(f"weight:{day}", day.isoformat(), 82 + offset / 7)
    data = analytics_data(store, today=END)
    weight = data["weight"]
    eta = weight["goal_eta"]
    assert eta["target_kg"] == 76.5
    expected_weeks = (weight["latest_ema_kg"] - 76.5) / abs(eta["rate_kg_per_week"])
    assert eta["weeks"] == round(expected_weeks, 1)
    assert eta["date"] == (END + timedelta(days=ceil(expected_weeks * 7))).isoformat()
    report = period_report(store, END)
    assert report["metrics"]["weight"]["goal_eta"] == eta
    assert "До цели 76,5 кг" in report["text"]
    outcome = apply_agent_decision(store, report, snapshot_report_decision(report, store.profile()), END, apply=False)
    assert "До цели 76,5 кг" in render_agent_report(report, outcome)
    update_app_settings(store, {"target_weight_kg": 83.5}, today=END)
    assert analytics_data(store, today=END)["weight"]["goal_eta"] is None


def test_weight_chart_uses_each_days_target_and_previous_day_outside_range(store):
    start = END - timedelta(days=29)
    before = start - timedelta(days=1)
    store.set_state(f"target_snapshot:{before}", {"target_kcal": 2250})
    eat(store, before, 2770)
    eat(store, start, 2400)
    eat(store, END, 2300)
    rows = analytics_data(store, today=END)["weights"]
    assert rows[0]["surplus_kcal"] == 520
    assert rows[0]["surplus_today_kcal"] == 400
    assert rows[0]["surplus_previous_kcal"] == 520
    assert rows[1]["surplus_kcal"] == 400
    assert rows[1]["surplus_today_kcal"] == 0
    assert rows[1]["surplus_previous_kcal"] == 400
    assert rows[2]["surplus_kcal"] == rows[-1]["surplus_kcal"] == 0


@pytest.mark.parametrize("large_surplus", [False, True])
def test_ema_fallback_distinguishes_plateau_at_plan_from_surplus(store, large_surplus):
    store.update_profile({"goal_mode": "maintain"})
    offset_to_surplus = {1: 550, 4: 600} if large_surplus else {}
    for offset in range(14):
        day = END - timedelta(days=offset)
        eat(store, day, 2000 + offset_to_surplus.get(offset, 0))
        store.mark_complete(day.isoformat(), f"complete:{day}")
        if offset in (0, 3, 6, 12):
            store.add_weight(f"weight:{day}", day.isoformat(), 84)
    report = period_report(store, END)
    evidence = report_evidence(report["agent_context"])
    assert evidence["weight"]["week_over_week_kg"] is None
    assert evidence["weight"]["ema_trend_kg_per_week"] == 0
    assert evidence["goal_review"]["allow_decrease"] is not large_surplus
    outcome = apply_agent_decision(store, report, DECREASE, END + timedelta(days=1))
    assert outcome["applied"] is not large_surplus
    if large_surplus:
        assert evidence["intake"]["calories"]["surplus_kcal"] == 1150
        assert outcome["decision"]["action"] == "keep"
        assert "02.12, 05.12, всего +1150 ккал" in render_agent_report(report, outcome)
    else:
        assert store.profile()["target_kcal"] == 1850


def test_weekly_budget_cannot_adjust_below_1800_or_raise_base(store):
    store.update_profile({"target_kcal": 1850})
    monday = END - timedelta(days=6)
    eat(store, monday, 2850)
    tuesday = monday + timedelta(days=1)
    plan = reconcile_weekly_budget(store, tuesday)
    assert plan["target_kcal"] == 1800
    eat(store, tuesday, 800)
    plan = reconcile_weekly_budget(store, tuesday + timedelta(days=1))
    assert plan["target_kcal"] == 1800 and str(tuesday) in plan["unknown_days"]
    store.mark_complete(str(tuesday), "confirm-light-day")
    plan = reconcile_weekly_budget(store, tuesday + timedelta(days=1))
    assert plan["target_kcal"] == 1850
