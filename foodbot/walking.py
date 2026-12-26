from datetime import datetime, timedelta
from math import ceil

from foodbot.planning import daily_activity
from foodbot.reminders import is_quiet

MINIMUM = 7000


def step_goal(store):
    value = store.get_state("walking:goal")
    return value if type(value) is int and MINIMUM < value <= 150000 else None


def tracker(store, now):
    goal = step_goal(store)
    if not goal:
        return None
    monday = now.date() - timedelta(days=now.weekday())
    days = [
        daily_activity(store, str(monday + timedelta(days=i)))["steps"] if i <= now.weekday() else None
        for i in range(7)
    ]
    steps = days[now.weekday()]
    record = store.get_state(f"ingest:health:{now.date()}:steps")
    pace = store.get_state("walking:pace")
    if type(pace) is not int or not 40 <= pace <= 180:
        pace = None
    sync = None
    if steps is not None and isinstance(record, dict) and record.get("value") == steps:
        try:
            stamp = datetime.fromisoformat(record.get("timestamp"))
            if stamp.tzinfo is not None and now.tzinfo is not None:
                sync = stamp.astimezone(now.tzinfo)
        except (TypeError, ValueError, OverflowError):
            pass
    return {
        "days": days,
        "goal": goal,
        "minimum": MINIMUM,
        "index": now.weekday(),
        "pace": pace,
        "minutes": ceil(max(0, goal - steps) / (pace or 100)) if steps is not None else None,
        "fresh": bool(sync and sync.date() == now.date() and 0 <= (now - sync).total_seconds() <= 3600),
        "sync": sync.strftime("%H:%M") if sync and sync.date() == now.date() else "—",
    }


def prompt(store, now):
    settings = store.get_state("reminder_settings", {})
    if (
        not 19 <= now.hour < 21
        or not isinstance(settings, dict)
        or store.get_state("walking:enabled", settings.get("enabled", True)) is False
        or is_quiet(settings, now.hour)
    ):
        return None
    if (
        store.get_state("pending")
        or store.get_state("cooking:v1")
        or store.get_state("walking:asked") == str(now.date())
    ):
        return None
    day = str(now.date())
    for key, minutes in [
        ("last_user_contact", 20),
        ("last_report_sent", 60),
        ("last_weight_reminder", 60),
        (f"claim:reminder:{day}:dinner", 60),
        (f"claim:reminder:{day}:macros", 60),
    ]:
        stamp = store.get_state(key)
        if stamp:
            try:
                if timedelta(0) <= now - datetime.fromisoformat(stamp) < timedelta(minutes=minutes):
                    return None
            except (TypeError, ValueError):
                continue
    t = tracker(store, now)
    if not t or not t["fresh"] or t["minutes"] is None or t["goal"] - t["days"][t["index"]] <= 3000:
        return None
    recorded = [value for value in t["days"] if value is not None]
    if sum(recorded) >= t["goal"] * (t["index"] + 1):
        return None
    return f"Сегодня {t['days'][t['index']]} из {t['goal']} шагов. Если удобно, можно прогуляться 15–20 минут. Добирать всё сегодня не обязательно."


def phone_status(store, now):
    try:
        stamp = datetime.fromisoformat(store.get_state("ingest:health:last_success"))
        if stamp.tzinfo is None:
            raise ValueError
        delivery = stamp.astimezone(now.tzinfo).strftime("%d.%m в %H:%M")
    except (TypeError, ValueError, OverflowError):
        delivery = "данные пока не приходили"
    lines = ["Телефон · " + delivery]
    walk = tracker(store, now)
    if walk:
        value = walk["days"][walk["index"]]
        if value is None:
            lines.append("За сегодня шагов пока нет в дневнике.")
        else:
            lines.append(
                f"Шаги: {value} из {walk['goal']}" + (f" · на {walk['sync']}" if walk["sync"] != "—" else "")
            )
        if not walk["fresh"]:
            lines.append("Нет свежих данных о шагах. В HC Webhook нажми Sync now и подтверди отправку.")
    elif delivery == "данные пока не приходили":
        lines.append("После выдачи разрешений нажми Sync now в HC Webhook.")
    return "\n".join(lines)


def sync_hint(store, now):
    if not step_goal(store) or not 11 <= now.hour < 22:
        return ""
    today = store.get_state(f"ingest:health:{now.date()}:steps")
    try:
        last = datetime.fromisoformat(store.get_state("ingest:health:last_success"))
        if last.tzinfo is None:
            return ""
        if now - last >= timedelta(hours=3):
            return "Телефон не передавал данные 3 ч или дольше. Проверь HC Webhook → Sync now."
        if isinstance(today, dict):
            measured = datetime.fromisoformat(today["timestamp"])
            if measured.tzinfo and now - measured >= timedelta(hours=3):
                return "Телефон на связи, но итог шагов не обновлялся 3 ч. Проверь шаги в Health Connect."
    except (TypeError, KeyError, ValueError, OverflowError):
        return ""
    return ""
