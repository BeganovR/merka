from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


def refresh_presets(store, now: datetime) -> list[dict]:
    zone = ZoneInfo(store.profile().get("timezone", "Europe/Moscow"))
    local = now.astimezone(zone)
    week = (local.date() - timedelta(days=local.weekday())).isoformat()
    cached = store.get_state("meal_presets:v1", {})
    if cached.get("week") == week and (cached["items"] or cached.get("meal_count") == len(store.recent_meals(limit=1000))):
        return cached["items"]
    groups = {}
    history = store.recent_meals(limit=1000)
    for meal in history:
        if not local.date() - timedelta(days=42) <= datetime.fromisoformat(meal["day"]).date() <= local.date():
            continue
        if not meal["items"] or any(i["source"] not in {"label", "off", "reference"} or
                i.get("grams_min", i["grams"]) != i["grams"] or i.get("grams_max", i["grams"]) != i["grams"] for i in meal["items"]):
            continue
        created = datetime.fromisoformat(meal["created_at"]).astimezone(zone)
        if created.date().isoformat() != meal["day"]:
            continue
        identity = [{k: i[k] for k in ("name", "grams", "per100", "source_ref")} for i in meal["items"]]
        slot = "утром" if created.hour < 12 else "днём" if created.hour < 17 else "вечером"
        key = hashlib.sha256(json.dumps([identity, slot], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:12]
        group = groups.setdefault(key, {"id": key, "entry_id": meal["id"], "description": meal["description"],
            "kcal": meal["totals"]["kcal"], "slot": slot, "days": []})
        if meal["day"] not in group["days"]:
            group["days"].append(meal["day"])
    items = sorted((g for g in groups.values() if len(g["days"]) >= 3), key=lambda g: len(g["days"]), reverse=True)[:6]
    store.set_state("meal_presets:v1", {"week": week, "items": items, "meal_count": len(history)})
    return items


def available_presets(store, now: datetime) -> list[dict]:
    local = now.astimezone(ZoneInfo(store.profile().get("timezone", "Europe/Moscow")))
    slot = "утром" if local.hour < 12 else "днём" if local.hour < 17 else "вечером"
    return [p for p in refresh_presets(store, now) if p["slot"] == slot and
            not store.get_state(f"preset_used:{local.date()}:{p['id']}")][:2]
