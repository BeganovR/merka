from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

SLOTS = {"breakfast": (10, "завтрак"), "lunch": (14, "обед"), "dinner": (20, "ужин")}


def _timestamp(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo is not None else result.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def is_quiet(settings: dict, hour: int) -> bool:
    start, end = settings.get("quiet_start", 22), settings.get("quiet_end", 9)
    if type(start) is not int or not 0 <= start <= 23:
        start = 22
    if type(end) is not int or not 0 <= end <= 23:
        end = 9
    return start <= hour < end if start < end else hour >= start or hour < end if start > end else False


def reminder_due(store, now: datetime) -> dict | None:
    zone = ZoneInfo(store.profile().get("timezone", "Europe/Moscow"))
    local = now.astimezone(zone) if now.tzinfo is not None else now.replace(tzinfo=zone)
    settings = store.get_state("reminder_settings", {})
    if not isinstance(settings, dict):
        settings = {}
    if settings.get("enabled") is False:
        return None
    if is_quiet(settings, local.hour):
        return None
    day = local.date().isoformat()
    summary = store.day_summary(day)
    if summary.get("complete") or summary.get("complete_source") == "manual_incomplete":
        return None
    contact = _timestamp(store.get_state("last_user_contact"))
    if contact and timedelta(0) <= local - contact < timedelta(minutes=20):
        return None
    maximum = settings.get("max_per_day", 2)
    if type(maximum) is not int or not 1 <= maximum <= 3:
        maximum = 2
    claims = {slot: store.get_state(f"claim:reminder:{day}:{slot}") for slot in (*SLOTS, "macros", "morning")}
    claimed = {slot for slot, value in claims.items() if value is not None}
    if len(claimed) >= maximum:
        return None
    for value in claims.values():
        sent = _timestamp(value)
        if sent and timedelta(0) <= local - sent < timedelta(hours=3):
            return None
    if local.hour == 20 and local.minute >= 30 and "macros" not in claimed and summary.get("entries"):
        p, t = summary["profile"], summary["totals"]
        if p["target_kcal"] - t["kcal"] > 250 or p["protein_g"] - t["protein"] > 30:
            return {"key": f"reminder:{day}:macros", "day": day, "slot": "macros", "text": "Вечерний подбор", "notify": True}
    for meal in summary.get("entries", []):
        created = _timestamp(meal.get("created_at"))
        if created and timedelta(0) <= local - created < timedelta(hours=3):
            return None
    hours = settings.get("hours", {})
    if not isinstance(hours, dict):
        hours = {}
    for slot, (default_hour, name) in SLOTS.items():
        hour = hours.get(slot, default_hour)
        if type(hour) is not int or not 9 <= hour <= 21:
            hour = default_hour
        if slot == "dinner" and hour == 20 and local.minute < 30:
            continue
        if slot not in claimed and local.hour == hour:
            return {"key": f"reminder:{day}:{slot}", "day": day, "slot": slot,
                    "text": f"Если уже был {name}, расскажи, что съел — можно голосом или фото. Если ещё не ел, ничего отмечать не нужно.",
                    "notify": True}
    return None


def evening_text(store, now, summary):
    from collections import Counter
    from statistics import median

    kcal = summary["totals"]["kcal"]
    prompt = f"За сегодня записано {kcal:.0f} ккал. Это всё за день? Если нет — просто пришли остальное."
    days = []
    familiar = Counter()
    current = {i["name"].casefold() for m in summary["entries"] for i in m["items"]}
    boundary = store.get_state("analytics:start_day", "0001-01-01")
    for i in range(1, 22):
        stamp = str(now.date() - timedelta(days=i))
        if stamp < boundary:
            break
        day = store.effective_day_summary(stamp, today=now.date())
        if not day["complete"] or not day["entries"]:
            continue
        meals = []
        for meal in day["entries"]:
            created = _timestamp(meal["created_at"])
            local = created.astimezone(now.tzinfo) if created else None
            if local and str(local.date()) == stamp and local.time() <= now.time():
                meals.append(meal)
        if meals:
            days.append(sum(m["totals"]["kcal"] for m in meals))
            familiar.update(
                {i["name"].casefold() for m in meals for i in m["items"] if i["per100"]["kcal"] > 0}
            )
    if len(days) < 7 or kcal > min(median(days) * 0.7, median(days) - 400):
        return prompt
    note = " Меньше, чем обычно к этому времени."
    for name, count in familiar.most_common():
        if (
            count >= max(5, len(days) * 0.5)
            and name not in current
            and not any(name in n or n in name for n in current)
        ):
            note += f" Проверь «{name[:50]}», только если сегодня это было."
            break
    return f"За сегодня записано {kcal:.0f} ккал." + note + " Это всё за день?"
