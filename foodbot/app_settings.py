from __future__ import annotations

import math
import re
import secrets
from datetime import date, datetime
from zoneinfo import ZoneInfo

from foodbot.planning import effective_profile, snapshot_target
from foodbot.walking import step_goal
from foodbot.weekly_budget import reconcile_weekly_budget, weekly_budget_enabled

DEFAULT_SCHEDULE = {"weight_delay_minutes": 2, "weekly_weekday": 6, "weekly_time": "20:00", "monthly_time": "10:00"}
THEMES = ("ios-light", "calm-dark", "eco-sage", "telegram")


def _object(value, allowed, name):
    if not isinstance(value, dict) or not value or set(value) - allowed:
        raise ValueError(f"{name}: неизвестные или отсутствующие параметры")
    return value


def _number(value, name, minimum, maximum):
    if type(value) not in (int, float) or not minimum <= value <= maximum or not math.isfinite(value):
        raise ValueError(f"{name}: допустимо от {minimum} до {maximum}")
    return value


def get_app_settings(store, config=None) -> dict:
    profile = store.profile()
    reminder = store.get_state("reminder_settings", {})
    weight = store.get_state("weight_reminder_settings", {})
    schedule = store.get_state("notification_schedule", {})
    schedule = schedule if isinstance(schedule, dict) else {}
    theme = store.get_state("app_theme", "ios-light")
    return {
        "theme": theme if theme in THEMES else "ios-light",
        "goals": {"kcal": profile["target_kcal"], "protein_g": profile["protein_g"],
                  "fat_g": profile["fat_g"], "carbs_g": profile["carbs_g"]},
        "weekly_budget_enabled": weekly_budget_enabled(store),
        "target_weight_kg": profile["target_weight_kg"],
        "accuracy_mode": "strict" if store.get_state("accuracy_mode") == "strict" else "balanced",
        "notifications": {
            "meal_enabled": not isinstance(reminder, dict) or reminder.get("enabled") is not False,
            **({"walk_enabled": store.get_state("walking:enabled", not isinstance(reminder, dict)
                or reminder.get("enabled") is not False) is not False} if step_goal(store) else {}),
            "weight_enabled": not isinstance(weight, dict) or weight.get("enabled") is not False,
            "weekly_enabled": bool(profile["weekly_enabled"]),
            "monthly_enabled": store.get_state("monthly_enabled", True) is not False,
        },
        "schedule": {key: schedule.get(key, value) for key, value in DEFAULT_SCHEDULE.items()},
    }


def update_app_settings(store, payload, *, today: date | None = None) -> dict:
    payload = _object(payload, {"goals", "accuracy_mode", "notifications", "schedule", "theme",
                                "weekly_budget_enabled", "goal_mode", "target_weight_kg"}, "Настройки")
    current = get_app_settings(store)
    today = today or datetime.now(ZoneInfo(store.profile()["timezone"])).date()
    profile_changes = {}
    if "theme" in payload and payload["theme"] not in THEMES:
        raise ValueError("Тема: выбери ios-light, calm-dark, eco-sage или telegram")
    if "weekly_budget_enabled" in payload and type(payload["weekly_budget_enabled"]) is not bool:
        raise ValueError("Выравнивание недели: нужно true или false")
    if "goal_mode" in payload and payload["goal_mode"] not in ("lose", "maintain"):
        raise ValueError("Режим: доступно снижение веса")
    if "target_weight_kg" in payload:
        value = payload["target_weight_kg"]
        profile_changes["target_weight_kg"] = None if value is None else _number(value, "Целевой вес", 40, 200)
    if "goals" in payload:
        goals = _object(payload["goals"], {"kcal", "protein_g", "fat_g", "carbs_g"}, "Цели")
        if not {"kcal", "protein_g", "fat_g"} <= set(goals):
            raise ValueError("Нужны калории, белки и жиры; углеводы рассчитываются по остатку")
        kcal = _number(goals["kcal"], "Калории", 1800, 4000)
        protein = _number(goals["protein_g"], "Белки", 90, 220)
        fat = _number(goals["fat_g"], "Жиры", 45, 140)
        carbs = round((kcal - protein * 4 - fat * 9) / 4)
        _number(carbs, "Углеводы", 80, 800)
        if "carbs_g" in goals:
            entered = _number(goals["carbs_g"], "Углеводы", 80, 800)
            if abs(entered - carbs) > 1:
                raise ValueError("Углеводы не согласованы с калориями, белками и жирами")
            carbs = entered
        updated = {"kcal": kcal, "protein_g": protein, "fat_g": fat, "carbs_g": carbs}
    if "accuracy_mode" in payload and payload["accuracy_mode"] not in ("balanced", "strict"):
        raise ValueError("Точность: выбери balanced или strict")
    notifications = payload.get("notifications", {})
    if "notifications" in payload:
        _object(notifications, set(current["notifications"]), "Уведомления")
        if any(type(value) is not bool for value in notifications.values()):
            raise ValueError("Уведомления: нужны true или false")
        if "weekly_enabled" in notifications:
            profile_changes["weekly_enabled"] = notifications["weekly_enabled"]
    schedule = payload.get("schedule", {})
    if "schedule" in payload:
        _object(schedule, set(DEFAULT_SCHEDULE), "Расписание")
        for key, value in schedule.items():
            if key == "weight_delay_minutes":
                if type(value) is not int or value not in (1, 2):
                    raise ValueError("Вес после будильника: выбери 1 или 2 минуты")
            elif key == "weekly_weekday":
                if type(value) is not int or not 0 <= value <= 6:
                    raise ValueError("День недели: нужно целое число от 0 до 6")
                profile_changes["weekly_day"] = value
            elif not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
                raise ValueError("Время: нужен формат ЧЧ:ММ")
        if "weekly_time" in schedule:
            profile_changes["weekly_hour"] = int(schedule["weekly_time"][:2])
    with store.transaction():
        goals_changed = "goals" in payload and updated != get_app_settings(store)["goals"]
        if profile_changes:
            store.update_profile(profile_changes)
        if "goals" in payload:
            store.change_goal("app:goal:" + secrets.token_hex(16), {
                "target_kcal": kcal, "protein_g": protein, "fat_g": fat, "carbs_g": carbs}, today)
            if goals_changed:
                store.delete_state("goal_proposal")
        if "weekly_budget_enabled" in payload:
            store.set_state("weekly_budget_enabled", payload["weekly_budget_enabled"])
            snapshot = store.get_state("target_snapshot:" + today.isoformat())
            if not payload["weekly_budget_enabled"] and isinstance(snapshot, dict) and "base_kcal" in snapshot:
                snapshot_target(store, today, effective_profile(store, today, include_rebalance=False), overwrite=True)
        if weekly_budget_enabled(store) and ({"goals", "weekly_budget_enabled"} & payload.keys()):
            reconcile_weekly_budget(store, today)
        if "accuracy_mode" in payload:
            store.set_state("accuracy_mode", payload["accuracy_mode"])
        if "theme" in payload:
            store.set_state("app_theme", payload["theme"])
        for name, key in (("meal_enabled", "reminder_settings"), ("weight_enabled", "weight_reminder_settings")):
            if name in notifications:
                previous = store.get_state(key, {})
                previous = previous if isinstance(previous, dict) else {}
                store.set_state(key, {**previous, "enabled": notifications[name]})
        if "walk_enabled" in current["notifications"] and ("meal_enabled" in notifications or "walk_enabled" in notifications):
            store.set_state("walking:enabled", notifications.get("walk_enabled", current["notifications"]["walk_enabled"]))
        if "monthly_enabled" in notifications:
            store.set_state("monthly_enabled", notifications["monthly_enabled"])
        if schedule:
            previous = store.get_state("notification_schedule", {})
            previous = previous if isinstance(previous, dict) else {}
            store.set_state("notification_schedule", {**previous, **current["schedule"], **schedule})
    return get_app_settings(store)
