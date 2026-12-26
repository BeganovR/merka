from datetime import date, timedelta

import pytest

from foodbot.planning import effective_profile, snapshot_target
from foodbot.storage import Store
from foodbot.weekly_budget import reconcile_weekly_budget, weekly_budget

MONDAY = date(2026, 11, 16)


@pytest.fixture
def store():
    store = Store(":memory:")
    store.set_state("weekly_budget_enabled", True)
    yield store
    store.close()


def meal(store, day, kcal, key="meal"):
    return store.add_meal(key, day.isoformat(), "Еда", [{"name": "Еда", "grams": kcal,
        "per100": {"kcal": 100, "protein": 10, "fat": 4, "carbs": 6}, "source": "estimate"}])


def test_overage_is_distributed_evenly_and_reconciliation_is_idempotent(store):
    meal(store, MONDAY, 2300)
    today = MONDAY + timedelta(days=1)
    plan = reconcile_weekly_budget(store, today)
    assert plan["excess_kcal"] == 300
    assert plan["allocated_kcal"] == 300
    assert [r["target_kcal"] for r in plan["days"]] == [2000] + [1950] * 6
    assert reconcile_weekly_budget(store, today) == plan
    assert store.get_state("weekly_budget:current") == plan
    assert store.get_state(f"weekly_budget_revision:{MONDAY}:2") is None


def test_missing_or_explicitly_incomplete_days_never_grant_free_budget(store):
    meal(store, MONDAY, 500)
    store.mark_complete(MONDAY.isoformat(), "incomplete", complete=False)
    meal(store, MONDAY + timedelta(days=1), 2300, "second")
    plan = weekly_budget(store, MONDAY + timedelta(days=2))
    assert plan["unknown_days"] == [MONDAY.isoformat()]
    assert plan["excess_kcal"] == 300
    assert plan["allocated_kcal"] == 300
    assert plan["activity"]["credited_kcal"] == 0
    assert weekly_budget(store, MONDAY + timedelta(days=3))["unknown_days"] == [
        MONDAY.isoformat(), (MONDAY + timedelta(days=2)).isoformat()]


def test_automatic_savings_offset_previous_excess(store):
    meal(store, MONDAY, 1500)
    meal(store, MONDAY + timedelta(days=1), 2300, "second")
    plan = weekly_budget(store, MONDAY + timedelta(days=2))
    assert plan["excess_kcal"] == 0
    assert plan["savings_kcal"] == 200
    assert all(row["target_kcal"] == 2000 for row in plan["days"])


def test_today_overage_changes_future_targets_without_lowering_today(store):
    meal(store, MONDAY, 2300)
    plan = weekly_budget(store, MONDAY)
    assert plan["today_excess_kcal"] == 300
    assert plan["excess_kcal"] == 0
    assert plan["target_kcal"] == 2000
    assert plan["allocated_kcal"] == 300
    assert [row["target_kcal"] for row in plan["days"][1:]] == [1950] * 6


def test_live_overage_does_not_double_on_next_day(store):
    meal(store, MONDAY, 2300)
    first = reconcile_weekly_budget(store, MONDAY)
    assert reconcile_weekly_budget(store, MONDAY) == first
    next_day = reconcile_weekly_budget(store, MONDAY + timedelta(days=1))
    assert next_day["excess_kcal"] == 300
    assert next_day["today_excess_kcal"] == 0
    assert next_day["allocated_kcal"] == 300
    assert next_day["target_kcal"] == 1950


def test_current_and_past_excess_share_daily_capacity(store):
    meal(store, MONDAY, 2600)
    meal(store, MONDAY + timedelta(days=1), 2600, "tuesday")
    plan = weekly_budget(store, MONDAY + timedelta(days=1))
    assert plan["excess_kcal"] == plan["today_excess_kcal"] == 600
    assert plan["target_kcal"] == 2000
    assert plan["allocated_kcal"] == 750
    assert plan["unallocated_kcal"] == 450
    assert all(row["target_kcal"] == 1850 for row in plan["days"][2:])


def test_closed_today_is_not_reduced_and_its_confirmed_savings_are_counted(store):
    meal(store, MONDAY, 2300)
    tuesday = MONDAY + timedelta(days=1)
    meal(store, tuesday, 1900, "tuesday")
    store.mark_complete(tuesday.isoformat(), "closed")
    plan = reconcile_weekly_budget(store, tuesday)
    assert plan["target_kcal"] == 2000
    assert plan["excess_kcal"] == 200
    assert [row["target_kcal"] for row in plan["days"][2:]] == [1960] * 5
    following = reconcile_weekly_budget(store, tuesday + timedelta(days=1))
    assert following["excess_kcal"] == 200


def test_current_target_does_not_fall_below_already_logged_calories(store):
    meal(store, MONDAY, 2300)
    meal(store, MONDAY + timedelta(days=1), 1990, "tuesday")
    plan = weekly_budget(store, MONDAY + timedelta(days=1))
    assert plan["target_kcal"] == 1990
    assert plan["allocated_kcal"] == 300
    assert [row["target_kcal"] for row in plan["days"][2:]] == [1942] * 5


def test_budget_text_is_a_numeric_summary_without_strategy_prose(store):
    meal(store, MONDAY, 2300)
    plan = weekly_budget(store, MONDAY + timedelta(days=1))
    assert plan["text"] == "Баланс недели: +300 ккал к плану\nЦель сегодня: 1950 ккал (база 2000, −50 на выравнивание)"
    assert plan["logged_kcal"] == 2300


def test_correcting_live_food_releases_future_reduction(store):
    saved = meal(store, MONDAY, 2300)
    first = reconcile_weekly_budget(store, MONDAY)
    assert first["allocated_kcal"] == 300
    store.revise_meal(saved["id"], "fix-current", [dict(saved["items"][0], grams=1900)])
    after = reconcile_weekly_budget(store, MONDAY)
    assert after["allocated_kcal"] == after["today_excess_kcal"] == 0
    assert all(row["target_kcal"] == 2000 for row in after["days"])


def test_sunday_live_excess_is_not_reduced_on_the_same_day_or_carried_forward(store):
    sunday = MONDAY + timedelta(days=6)
    meal(store, sunday, 2300)
    plan = reconcile_weekly_budget(store, sunday)
    assert plan["target_kcal"] == 2000
    assert plan["allocated_kcal"] == 0
    assert plan["unallocated_kcal"] == plan["today_excess_kcal"] == 300
    following = reconcile_weekly_budget(store, sunday + timedelta(days=1))
    assert following["total_excess_kcal"] == following["unallocated_kcal"] == 0


def test_confirmed_savings_leave_remaining_days_at_baseline(store):
    meal(store, MONDAY, 1534)
    store.mark_complete(MONDAY.isoformat(), "confirmed")
    today = MONDAY + timedelta(days=2)
    plan = reconcile_weekly_budget(store, today)
    assert plan["savings_kcal"] == 466
    assert [row["target_kcal"] for row in plan["days"][2:]] == [2000] * 5
    assert all(row["base_kcal"] == 2000 for row in plan["days"])
    assert plan["weekly_base_kcal"] == 14000
    assert reconcile_weekly_budget(store, today) == plan


def test_unclosed_low_intake_never_creates_a_bonus(store):
    today = MONDAY
    meal(store, today, 1006)
    plan = reconcile_weekly_budget(store, today)
    assert plan["savings_kcal"] == 0
    assert all(row["target_kcal"] == 2000 for row in plan["days"])


def test_past_day_credits_savings_automatically_after_midnight(store):
    meal(store, MONDAY, 1534)
    plan = reconcile_weekly_budget(store, MONDAY + timedelta(days=1))
    assert plan["days"][0]["complete"] is True
    assert plan["savings_kcal"] == 466
    assert all(row["target_kcal"] == 2000 for row in plan["days"])


def test_closed_today_savings_are_counted_without_raising_targets(store):
    meal(store, MONDAY, 1534)
    store.mark_complete(MONDAY.isoformat(), "confirmed")
    plan = reconcile_weekly_budget(store, MONDAY)
    assert plan["target_kcal"] == 2000
    assert plan["savings_kcal"] == 466
    assert all(row["target_kcal"] == 2000 for row in plan["days"])


def test_excess_reduces_savings_from_actual_intake_without_compounding(store):
    meal(store, MONDAY, 1534)
    store.mark_complete(MONDAY.isoformat(), "confirmed")
    tuesday = MONDAY + timedelta(days=1)
    reconcile_weekly_budget(store, tuesday)
    snapshot_target(store, tuesday)
    meal(store, tuesday, 2078, "tuesday")
    live = reconcile_weekly_budget(store, tuesday)
    assert live["savings_kcal"] == 388
    assert live["target_kcal"] == 2000
    assert all(row["delta_kcal"] == 0 for row in live["days"])
    store.mark_complete(tuesday.isoformat(), "confirmed-tuesday")
    following = reconcile_weekly_budget(store, tuesday + timedelta(days=1))
    assert following["savings_kcal"] == 388
    assert following["base_target_kcal"] == 2000
    assert all(row["delta_kcal"] == 0 for row in following["days"])
    assert reconcile_weekly_budget(store, tuesday + timedelta(days=1)) == following


def test_today_excess_uses_confirmed_savings_before_creating_reductions(store):
    meal(store, MONDAY, 1534)
    store.mark_complete(MONDAY.isoformat(), "confirmed")
    today = MONDAY + timedelta(days=1)
    meal(store, today, 2500, "today")
    plan = reconcile_weekly_budget(store, today)
    assert plan["savings_kcal"] == 0
    assert plan["total_excess_kcal"] == plan["allocated_kcal"] == 34
    assert plan["target_kcal"] == 2000
    assert sum(row["delta_kcal"] for row in plan["days"][2:]) == -34


@pytest.mark.parametrize("consumed, debt", [(2100, 0), (2150, 50)])
def test_fully_used_savings_never_raise_current_target(store, consumed, debt):
    meal(store, MONDAY, 1900)
    store.mark_complete(MONDAY.isoformat(), "confirmed")
    today = MONDAY + timedelta(days=1)
    meal(store, today, consumed, "today")
    plan = reconcile_weekly_budget(store, today)
    assert plan["savings_kcal"] == 0
    assert plan["target_kcal"] == 2000
    assert plan["allocated_kcal"] == plan["total_excess_kcal"] == debt
    assert sum(row["delta_kcal"] for row in plan["days"][2:]) == -debt
    assert reconcile_weekly_budget(store, today) == plan
    following = reconcile_weekly_budget(store, today + timedelta(days=1))
    assert following["total_excess_kcal"] == debt


def test_savings_reset_at_new_week(store):
    meal(store, MONDAY + timedelta(days=5), 1500)
    store.mark_complete((MONDAY + timedelta(days=5)).isoformat(), "confirmed")
    sunday = MONDAY + timedelta(days=6)
    plan = reconcile_weekly_budget(store, sunday)
    assert plan["savings_kcal"] == 500
    assert plan["target_kcal"] == 2000
    following = reconcile_weekly_budget(store, sunday + timedelta(days=1))
    assert following["savings_kcal"] == 0
    assert following["target_kcal"] == 2000


def test_large_excess_is_bounded_by_macro_and_calorie_floors(store):
    store.update_profile({"target_kcal": 1850})
    meal(store, MONDAY, 3500)
    plan = weekly_budget(store, MONDAY + timedelta(days=1))
    assert plan["unallocated_kcal"] > 0
    assert all(row["target_kcal"] >= 1800 for row in plan["days"])
    assert all(row["delta_kcal"] >= -150 for row in plan["days"])
    assert all(row["profile"]["carbs_g"] >= 80 for row in plan["days"] if row["delta_kcal"])
    assert all(row["profile"]["protein_g"] == 140 for row in plan["days"])


def test_sunday_limit_and_monday_reset(store):
    meal(store, MONDAY + timedelta(days=5), 2600)
    plan = weekly_budget(store, MONDAY + timedelta(days=6))
    assert plan["allocated_kcal"] == 150
    assert plan["unallocated_kcal"] == 450
    following = weekly_budget(store, MONDAY + timedelta(days=7))
    assert following["excess_kcal"] == 0
    assert following["target_kcal"] == 2000


def test_editing_old_food_recalculates_instead_of_repaying_same_excess_twice(store):
    saved = meal(store, MONDAY, 2300)
    before = reconcile_weekly_budget(store, MONDAY + timedelta(days=1))
    item = dict(saved["items"][0], grams=2100)
    store.revise_meal(saved["id"], "correction", [item])
    after = reconcile_weekly_budget(store, MONDAY + timedelta(days=1))
    assert before["allocated_kcal"] == 300
    assert after["allocated_kcal"] == 100
    assert after["revision"] == 2


def test_following_reduced_schedule_progressively_resolves_excess(store):
    meal(store, MONDAY, 2300)
    reconcile_weekly_budget(store, MONDAY + timedelta(days=1))
    meal(store, MONDAY + timedelta(days=1), 1950, "tuesday")
    result = reconcile_weekly_budget(store, MONDAY + timedelta(days=2))
    assert result["excess_kcal"] == 250
    meal(store, MONDAY + timedelta(days=2), 1950, "wednesday")
    result = reconcile_weekly_budget(store, MONDAY + timedelta(days=3))
    assert result["excess_kcal"] == 200
    assert result["target_kcal"] == 1950


def test_activity_uses_personal_baseline_without_energy_credit(store):
    for offset in range(1, 8):
        store.add_activity(f"activity:{offset}", (MONDAY - timedelta(days=offset)).isoformat(),
                           steps=5000, active_kcal=300, source="health_connect")
    store.add_activity("today", MONDAY.isoformat(), steps=7000, active_kcal=500, source="health_connect")
    activity = weekly_budget(store, MONDAY)["activity"]
    assert activity["baseline"]["steps"] == 5000
    assert activity["above_baseline"]["steps"] == 2000
    assert activity["above_baseline"]["active_kcal"] == 200
    assert activity["credited_kcal"] == 0


def test_historical_goal_snapshot_is_preserved(store):
    snapshot_target(store, MONDAY)
    store.update_profile({"target_kcal": 2100})
    meal(store, MONDAY, 2300)
    result = weekly_budget(store, MONDAY + timedelta(days=1))
    assert result["days"][0]["base_kcal"] == 2000
    assert result["days"][1]["base_kcal"] == 2100
    assert result["excess_kcal"] == 300


def test_reduced_snapshot_never_becomes_new_baseline_or_blocks_correction(store):
    saved = meal(store, MONDAY, 2300)
    tuesday = MONDAY + timedelta(days=1)
    reconcile_weekly_budget(store, tuesday)
    snapshot = snapshot_target(store, tuesday)
    assert snapshot["kcal"] == 1950
    assert snapshot["base_kcal"] == 2000
    store.revise_meal(saved["id"], "edit", [dict(saved["items"][0], grams=2100)])
    updated = reconcile_weekly_budget(store, tuesday)
    assert updated["base_target_kcal"] == 2000
    assert updated["target_kcal"] == 1983
    assert effective_profile(store, tuesday)["target_kcal"] == 1983


def test_read_only_calculation_does_not_write_any_state(store):
    before = store._db.total_changes
    weekly_budget(store, MONDAY)
    assert store._db.total_changes == before
