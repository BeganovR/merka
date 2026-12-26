from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DELAY = timedelta(minutes=2)
DELIVERY_WINDOW = timedelta(minutes=30)


class AlarmConflict(ValueError):
    pass


def _stamp(value) -> datetime:
    try:
        if type(value) is int:
            result = datetime.fromtimestamp(value, timezone.utc)
        elif isinstance(value, str) and len(value) <= 80:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        else:
            raise ValueError
        if result.tzinfo is None or result.utcoffset() is None:
            raise ValueError
        return result.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        raise ValueError("timestamp: нужна ISO 8601 с часовым поясом или Unix seconds") from None


def _zone(store) -> ZoneInfo:
    return ZoneInfo(store.profile().get("timezone", "Europe/Moscow"))


def _weighed(store, day: str) -> bool:
    return store.has_weight_on_day(day)


def _enabled(store) -> bool:
    settings = store.get_state("weight_reminder_settings", {})
    return not isinstance(settings, dict) or settings.get("enabled") is not False


def ingest_alarm(store, payload: dict, now: datetime | None = None) -> dict:
    if (not isinstance(payload, dict)
            or set(payload) != {"event_id", "event", "timestamp", "timezone"}):
        raise ValueError("Нужны event_id, event, timestamp и timezone")
    event_id = payload["event_id"]
    if not isinstance(event_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,119}", event_id):
        raise ValueError("event_id: нужны 1–120 латинских букв, цифр, точек, дефисов или двоеточий")
    if payload["event"] not in {"alarm_dismissed", "alarm_started"}:
        raise ValueError("Нужно реальное начало alarm_started или отключение alarm_dismissed, не snooze")
    zone = _zone(store)
    try:
        incoming = payload["timezone"]
        if not isinstance(incoming, str) or len(incoming) > 100:
            raise ValueError
        if ZoneInfo(incoming).key != zone.key:
            raise ValueError
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("timezone должен совпадать с часовым поясом профиля бота") from None
    stamp = _stamp(payload["timestamp"])
    now = _stamp(now.isoformat()) if now is not None else datetime.now(timezone.utc)
    if stamp < now - timedelta(minutes=10) or stamp > now + timedelta(seconds=30):
        raise ValueError("Событие будильника устарело или находится в будущем")
    day = stamp.astimezone(zone).date().isoformat()
    if day != now.astimezone(zone).date().isoformat():
        raise ValueError("Событие должно относиться к сегодняшнему дню профиля")
    event_key = "ingest:alarm:" + hashlib.sha256(event_id.encode()).hexdigest()
    record = {"timestamp": stamp.isoformat(), "timezone": zone.key, "event": payload["event"]}
    day_key = "wakeup:" + day
    with store.transaction():
        previous = store.get_state(event_key)
        if previous is not None:
            if previous != record:
                raise AlarmConflict("event_id уже использован другим событием будильника")
            return {"status": "ok", "duplicate": True, "scheduled": False}
        store.set_state(event_key, record)
        if store.get_state(day_key) is not None:
            return {"status": "ok", "duplicate": False, "scheduled": False, "reason": "already_seen_today"}
        schedule = store.get_state("notification_schedule", {})
        minutes = schedule.get("weight_delay_minutes", 2) if isinstance(schedule, dict) else 2
        delay = timedelta(minutes=minutes) if type(minutes) is int and minutes in {1, 2} else DELAY
        due = stamp + delay
        reason = ("disabled" if not _enabled(store) else "already_weighed" if _weighed(store, day)
                  else "outside_morning" if not 5 <= due.astimezone(zone).hour < 12 else None)
        state = {"timestamp": stamp.isoformat(), "due_at": due.isoformat(), "timezone": zone.key}
        if reason:
            state["cancelled"] = reason
        if reason != "outside_morning":
            store.set_state(day_key, state)
        store.set_state("ingest:alarm:last_success", now.isoformat())
        return {"status": "ok", "duplicate": False, "scheduled": reason is None,
                **({"reason": reason} if reason else {"due_at": due.isoformat()})}


def weight_reminder_due(store, now: datetime) -> dict | None:
    zone = _zone(store)
    now = _stamp(now.isoformat())
    local = now.astimezone(zone)
    day = local.date().isoformat()
    state = store.get_state("wakeup:" + day)
    key = "weight-reminder:" + day
    if (not isinstance(state, dict) or state.get("cancelled")
            or store.get_state("claim:" + key) is not None
            or store.get_state("claim:dashboard:" + key) is not None):
        return None
    if state.get("timezone") != zone.key:
        return None
    try:
        due = _stamp(state.get("due_at"))
    except ValueError:
        return None
    reason = ("already_weighed" if _weighed(store, day) else "expired" if now > due + DELIVERY_WINDOW else None)
    if reason:
        store.set_state("wakeup:" + day, {**state, "cancelled": reason})
        return None
    if now < due or not _enabled(store) or not 5 <= local.hour < 12:
        return None
    return {"key": key, "day": day, "notify": True,
            "text": "Доброе утро. Если удобно, взвесься после туалета, до завтрака — в одинаковых условиях. "
                    "Сегодняшнего измерения пока нет в дневнике."}
