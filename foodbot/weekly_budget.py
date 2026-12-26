from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from math import ceil, floor
from statistics import median

from foodbot.core import calculate
from foodbot.planning import daily_activity, effective_profile
from foodbot.storage import AUTO_COMPLETE_MIN_KCAL


def weekly_budget_enabled(store) -> bool:
    return store.get_state("weekly_budget_enabled", True) is not False


def current_weekly_budget(store, day: str) -> dict | None:
    if not weekly_budget_enabled(store):
        return None
    plan = store.get_state("weekly_budget:current", {})
    fields = ("net_balance_kcal", "base_target_kcal", "target_kcal")
    if (isinstance(plan, dict) and plan.get("as_of") == day and plan.get("goal_revision") == store.goal_revision()
            and all(type(plan.get(key)) in (int, float) for key in fields)):
        return {**plan, "text": budget_text(*(plan[key] for key in fields))}
    return None


def budget_text(balance, base, target):
    if balance > 0:
        message = f"+{balance} ккал к плану"
    elif balance < 0:
        message = f"−{-balance} ккал в запасе"
    else:
        message = "по плану"
    text = "Баланс недели: " + message
    if target < base:
        text += f"\nЦель сегодня: {target} ккал (база {base}, −{base - target} на выравнивание)"
    return text


def _activity_context(store, start, today):
    history = [daily_activity(store, (start - timedelta(days=n)).isoformat()) for n in range(1, 29)]
    current = daily_activity(store, today.isoformat())
    baseline = {}
    extra = {}
    for key in ("steps", "active_kcal", "minutes"):
        values = [row[key] for row in history if row[key] is not None]
        baseline[key] = median(values) if len(values) >= 7 else None
        extra[key] = (max(0, current[key] - baseline[key])
                      if current[key] is not None and baseline[key] is not None else None)
    return {"baseline": baseline, "today": current, "above_baseline": extra,
            "baseline_window_start": (start - timedelta(days=28)).isoformat(),
            "baseline_window_end": (start - timedelta(days=1)).isoformat(),
            "credited_kcal": 0,
            "note": "Обычная активность уже входит в расход. Калории телефона не списывают избыток еды автоматически."}


def _allocate(rows, amount, *, after=None):
    remaining = amount
    candidates = [row for row in rows if row["capacity_kcal"] + row["delta_kcal"] > 0
                  and (after is None or row["day"] > after)]
    while remaining and candidates:
        for row in candidates:
            if remaining:
                row["delta_kcal"] -= 1
                remaining -= 1
        candidates = [row for row in candidates if row["capacity_kcal"] + row["delta_kcal"] > 0]
    return remaining


def weekly_budget(store, today: date) -> dict:
    start = today - timedelta(days=today.weekday())
    rows = []
    excess = 0.0
    unknown = []
    with store.transaction():
        previous = store.get_state("weekly_budget:" + start.isoformat(), {})
        previous_rows = {row["day"]: row for row in previous.get("days", [])}
        for offset in range(7):
            day = start + timedelta(days=offset)
            stamp = day.isoformat()
            profile = effective_profile(store, stamp, include_rebalance=False)
            base = round(profile["target_kcal"])
            meals = store.meals(stamp)
            totals = calculate([item for meal in meals for item in meal["items"]])
            saved = store._db.execute("SELECT complete FROM days WHERE day=?", (stamp,)).fetchone()
            source = store.get_state("day_complete_source:" + stamp, "manual" if saved and saved[0] else None)
            complete = bool(saved and saved[0])
            if day < today and source not in {"manual", "manual_incomplete"}:
                complete = totals["kcal"] >= AUTO_COMPLETE_MIN_KCAL
            previous_target = previous_rows.get(stamp, {}).get("target_kcal", base)
            snapshot = store.get_state("target_snapshot:" + stamp)
            if isinstance(snapshot, dict) and snapshot.get("base_kcal") is not None:
                previous_target = min(previous_target, snapshot.get("kcal", base))
            if day < today:
                if meals and complete and source != "manual_incomplete":
                    excess += totals["kcal"] - base
                else:
                    unknown.append(stamp)
                    excess += max(0, totals["kcal"] - base)
            macro_floor = max(1800, ceil(4 * profile["protein_g"] + 9 * profile["fat_g"] + 4 * 80))
            capacity = max(0, min(150, floor(.075 * base), base - macro_floor)) if day >= today else 0
            if day == today:
                capacity = 0 if complete else min(capacity, max(0, base - ceil(totals["kcal"])))
                if complete and meals and source == "manual" and totals["kcal"] < base:
                    excess -= base - totals["kcal"]
            rows.append({"day": stamp, "base_kcal": base,
                         "target_kcal": previous_target if day < today else base,
                         "delta_kcal": 0, "profile": profile,
                         "logged_kcal": round(totals["kcal"], 2) if meals else None,
                         "totals": totals, "complete": complete, "capacity_kcal": capacity})
        past_balance = round(excess)
        excess = max(0, past_balance)
        current = rows[today.weekday()]
        provisional = max(0, round((current["logged_kcal"] or 0) - current["base_kcal"]))
        savings = max(0, -past_balance)
        today_debt = max(0, provisional - savings)
        savings = max(0, savings - provisional)
        past_unallocated = _allocate(rows, excess)
        today_unallocated = _allocate(rows, today_debt, after=today.isoformat())
        remaining = past_unallocated + today_unallocated
        allocated = excess + today_debt - remaining
        for row in rows:
            row["target_kcal"] += row["delta_kcal"]
            row["profile"] = dict(row["profile"], target_kcal=row["target_kcal"])
            if row["target_kcal"] != row["base_kcal"]:
                row["profile"]["carbs_g"] = round((row["target_kcal"] - 4 * row["profile"]["protein_g"]
                                                     - 9 * row["profile"]["fat_g"]) / 4)
        logged = round(sum(row["logged_kcal"] or 0 for row in rows))
        weekly_base = sum(row["base_kcal"] for row in rows)
        text = budget_text(past_balance + provisional, current["base_kcal"], current["target_kcal"])
        return {"week_start": start.isoformat(), "week_end": rows[-1]["day"], "day": today.isoformat(),
                "as_of": today.isoformat(), "enabled": weekly_budget_enabled(store),
                "weekly_base_kcal": weekly_base, "logged_kcal": logged,
                "base_target_kcal": current["base_kcal"], "target_kcal": current["target_kcal"],
                "days": rows, "excess_kcal": excess, "allocated_kcal": allocated,
                "unallocated_kcal": remaining, "today_excess_kcal": provisional,
                "total_excess_kcal": excess + today_debt,
                "past_balance_kcal": past_balance, "net_balance_kcal": past_balance + provisional,
                "savings_kcal": savings,
                "unknown_days": unknown, "activity": _activity_context(store, start, today),
                "coaching_plan": None,
                "goal_revision": store.get_state("profile_goal_revision", 0), "text": text}


def reconcile_weekly_budget(store, today: date) -> dict:
    with store.transaction():
        plan = weekly_budget(store, today)
        identity = {key: value for key, value in plan.items() if key != "activity"}
        fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        key = "weekly_budget:" + plan["week_start"]
        previous = store.get_state(key, {})
        revision = previous.get("revision", 0) + (previous.get("fingerprint") != fingerprint)
        plan.update(revision=revision, fingerprint=fingerprint)
        if previous.get("fingerprint") != fingerprint:
            store.set_state(f"weekly_budget_revision:{plan['week_start']}:{revision}", plan)
        if plan != previous:
            store.set_state(key, plan)
        if store.get_state("weekly_budget:current") != plan:
            store.set_state("weekly_budget:current", plan)
        return plan
