from __future__ import annotations

from datetime import date
from math import isfinite


def _date(value):
    if isinstance(value, date):
        return date(value.year, value.month, value.day)
    if not isinstance(value, str):
        raise ValueError("Нужна дата")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("Нужна дата в формате ГГГГ-ММ-ДД")
    return parsed


def effective_profile(store, day, *, include_rebalance=True) -> dict:
    from foodbot.weekly_budget import weekly_budget_enabled

    stamp = _date(day).isoformat()
    profile = dict(store.profile())
    target = profile["target_kcal"]
    saved = store.get_state("target_snapshot:" + stamp)
    candidate = saved.get("kcal", saved.get("target_kcal")) if isinstance(saved, dict) else saved
    if isinstance(saved, dict) and not include_rebalance:
        candidate = saved.get("base_kcal", candidate)
    if isinstance(candidate, (int, float)) and not isinstance(candidate, bool) and isfinite(candidate) and 1600 <= candidate <= 4000:
        target = candidate
    if isinstance(saved, dict):
        for key, low, high in (("protein_g", 20, 300), ("fat_g", 30, 180), ("carbs_g", 0, 800)):
            value = saved.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and low <= value <= high:
                profile[key] = value
    budget_adjusted = False
    profile["target_kcal"] = target
    if include_rebalance and weekly_budget_enabled(store):
        plan = store.get_state("weekly_budget:current", {})
        if (plan.get("goal_revision") == store.get_state("profile_goal_revision", 0)
                and plan.get("as_of", "9999") <= stamp <= plan.get("week_end", "")):
            for row in plan.get("days", []):
                baseline = saved.get("base_kcal", target) if isinstance(saved, dict) else target
                if row["day"] == stamp and row["base_kcal"] == baseline:
                    profile["target_kcal"] = target = min(baseline, row["target_kcal"])
                    budget_adjusted = True
                    break
    if budget_adjusted or not include_rebalance or not isinstance(saved, dict) or "carbs_g" not in saved:
        profile["carbs_g"] = round(max(0, (target - profile["protein_g"] * 4 - profile["fat_g"] * 9) / 4))
    return profile


def snapshot_target(store, day, profile=None, *, overwrite=False) -> dict:
    from foodbot.weekly_budget import weekly_budget_enabled

    stamp = _date(day).isoformat()
    key = "target_snapshot:" + stamp
    with store.transaction():
        previous = store.get_state(key)
        if previous is not None and not overwrite:
            return previous
        current = profile or effective_profile(store, stamp)
        value = {"kcal": current["target_kcal"],
                 **{name: current[name] for name in ("protein_g", "fat_g", "carbs_g")}}
        if profile is None and weekly_budget_enabled(store):
            base = effective_profile(store, stamp, include_rebalance=False)["target_kcal"]
            if base != value["kcal"]:
                value["base_kcal"] = base
        store.set_state(key, value)
        return value




def report_target(store, summary):
    snapshot = store.get_state("target_snapshot:" + summary["day"])
    value = snapshot.get("kcal", snapshot.get("target_kcal")) if isinstance(snapshot, dict) else snapshot
    saved = type(value) in (int, float) and isfinite(value) and 1600 <= value <= 4000
    return float(summary["profile"]["target_kcal"]), saved


def daily_activity(store, day: str) -> dict:
    records = store.activities(day)
    result = {}
    for key in ("steps", "active_kcal", "minutes"):
        measured = [row[key] for row in records if row["source"] == "health_connect" and row[key] is not None]
        fallback = [row[key] for row in records if row[key] is not None]
        result[key] = max(measured or fallback) if measured or fallback else None
    return result
