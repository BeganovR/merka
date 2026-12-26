from datetime import datetime, timedelta, timezone

import pytest
from aiohttp.test_utils import TestClient, TestServer

from foodbot.config import Config
from foodbot.integrations import create_ingest_app
from foodbot.storage import Store
from foodbot.wakeup import AlarmConflict, ingest_alarm, weight_reminder_due

LOCAL = timezone(timedelta(hours=3))
NOW = datetime(2026, 11, 12, 7, tzinfo=LOCAL)
AUTH = {"Authorization": "Bearer " + "x" * 48}


@pytest.fixture
def store(tmp_path):
    result = Store(tmp_path / "wakeup.sqlite")
    yield result
    result.close()


def event(stamp=NOW, event_id="phone-123", **extra):
    return {"event_id": event_id, "event": "alarm_dismissed", "timestamp": stamp.isoformat(),
            "timezone": "Europe/Moscow", **extra}


def test_two_minute_delay_and_once_per_day(store):
    response = ingest_alarm(store, event(), NOW)
    assert response["scheduled"] and not response["duplicate"]
    assert weight_reminder_due(store, NOW + timedelta(minutes=1, seconds=59)) is None
    candidate = weight_reminder_due(store, NOW + timedelta(minutes=2))
    assert candidate["key"] == "weight-reminder:2026-11-12" and candidate["notify"]
    assert ingest_alarm(store, event(), NOW)["duplicate"]
    assert not ingest_alarm(store, event(event_id="after-snooze"), NOW)["scheduled"]
    store.claim(candidate["key"])
    assert weight_reminder_due(store, NOW + timedelta(minutes=4)) is None
    tomorrow = NOW + timedelta(days=1)
    assert ingest_alarm(store, event(tomorrow, "tomorrow"), tomorrow)["scheduled"]
    assert weight_reminder_due(store, tomorrow + timedelta(minutes=3))


def test_real_alarm_start_uses_same_first_alarm_timer(store):
    started = event(event="alarm_started")
    assert ingest_alarm(store, started, NOW)["scheduled"]
    later = NOW + timedelta(seconds=20)
    assert not ingest_alarm(store, event(later, "dismissed"), later)["scheduled"]
    assert weight_reminder_due(store, NOW + timedelta(minutes=1, seconds=59)) is None
    assert weight_reminder_due(store, NOW + timedelta(minutes=2))


def test_duplicate_id_conflict_and_day_not_rescheduled(store):
    ingest_alarm(store, event(), NOW)
    with pytest.raises(AlarmConflict):
        ingest_alarm(store, event(NOW + timedelta(seconds=1)), NOW)
    later = NOW + timedelta(minutes=5)
    response = ingest_alarm(store, event(later, "new-alarm"), later)
    assert response["reason"] == "already_seen_today"
    assert store.get_state("wakeup:2026-11-12")["due_at"] == (NOW + timedelta(minutes=2)).astimezone(timezone.utc).isoformat()


@pytest.mark.parametrize("change", [
    {"timestamp": (NOW - timedelta(minutes=10, seconds=1)).isoformat()},
    {"timestamp": (NOW + timedelta(seconds=31)).isoformat()},
    {"timestamp": "2026-11-12T07:00:00"}, {"timestamp": True}, {"timestamp": 10**30},
    {"timestamp": 1.2}, {"event": "alarm_snoozed"}, {"timezone": "America/New_York"},
    {"timezone": "fake/zone"}, {"timezone": None}, {"event_id": ""}, {"event_id": "%TIMEMS"},
    {"event_id": "x" * 121}, {"unexpected": "value"},
])
def test_invalid_future_old_and_ambiguous_events_rejected(store, change):
    with pytest.raises(ValueError):
        ingest_alarm(store, event(**change), NOW)
    assert store.get_state("wakeup:2026-11-12") is None


def test_numeric_epoch_for_tasker_and_utc_conversion(store):
    response = ingest_alarm(store, event(timestamp=int(NOW.timestamp())), NOW.astimezone(timezone.utc))
    assert response["scheduled"]
    assert weight_reminder_due(store, (NOW + timedelta(minutes=3)).astimezone(timezone.utc))


@pytest.mark.parametrize("before_alarm", [True, False])
def test_today_weight_cancels_pending_reminder(store, before_alarm):
    if not before_alarm:
        ingest_alarm(store, event(), NOW)
    store.add_weight("morning-weight", "2026-11-12", 83.7)
    if before_alarm:
        assert not ingest_alarm(store, event(), NOW)["scheduled"]
    assert weight_reminder_due(store, NOW + timedelta(minutes=3)) is None
    assert store.get_state("wakeup:2026-11-12")["cancelled"] == "already_weighed"


def test_yesterday_weight_does_not_cancel_and_ambiguous_send_does_not_repeat(store):
    store.add_weight("yesterday", "2026-11-11", 83.8)
    ingest_alarm(store, event(), NOW)
    candidate = weight_reminder_due(store, NOW + timedelta(minutes=3))
    store.claim("dashboard:" + candidate["key"])
    assert weight_reminder_due(store, NOW + timedelta(minutes=4)) is None


def test_expired_event_does_not_backfill_after_restart(store):
    ingest_alarm(store, event(), NOW)
    assert weight_reminder_due(store, NOW + timedelta(minutes=34)) is None
    assert store.get_state("wakeup:2026-11-12")["cancelled"] == "expired"


def test_night_alarm_is_quiet_and_does_not_consume_morning(store):
    night = NOW.replace(hour=2)
    assert ingest_alarm(store, event(night, "night"), night)["reason"] == "outside_morning"
    assert weight_reminder_due(store, night + timedelta(minutes=3)) is None
    assert ingest_alarm(store, event(), NOW)["scheduled"]
    # Утренний будильник разрешён до обычных тихих часов еды (09:00).
    assert weight_reminder_due(store, NOW + timedelta(minutes=3))


def test_disable_and_timezone_change_suppress_delivery(store):
    ingest_alarm(store, event(), NOW)
    store.set_state("weight_reminder_settings", {"enabled": False})
    assert weight_reminder_due(store, NOW + timedelta(minutes=3)) is None
    store.set_state("weight_reminder_settings", {"enabled": True})
    store.update_profile({"timezone": "Europe/Berlin"})
    assert weight_reminder_due(store, NOW + timedelta(minutes=3)) is None


def test_pending_survives_store_restart(store):
    ingest_alarm(store, event(), NOW)
    other = Store(store.path)
    try:
        assert weight_reminder_due(other, NOW + timedelta(minutes=3))
    finally:
        other.close()


async def test_alarm_endpoint_auth_prefixes_replay_and_conflict(store):
    config = Config(token="test", owner_id=123, gemini_keys=("test",), ingest_token="x" * 48)
    stamp = datetime.now(timezone.utc)
    payload = event(stamp)
    async with TestClient(TestServer(create_ingest_app(config, store))) as client:
        assert (await client.post("/ingest/alarm", json=payload)).status == 401
        assert (await client.post("/ingest/alarm", json=payload, headers={"Authorization": "Bearer wrong"})).status == 401
        response = await client.post("/ingest/alarm", json=payload, headers=AUTH)
        assert response.status == 200
        duplicate = await client.post("/foodbot/ingest/alarm", json=payload, headers=AUTH)
        assert duplicate.status == 200 and (await duplicate.json())["duplicate"]
        conflict = await client.post("/ingest/alarm", json=event(stamp + timedelta(seconds=1)), headers=AUTH)
        assert conflict.status == 409
        assert (await client.post("/ingest/alarm", json=event(stamp, "snooze", event="alarm_snoozed"), headers=AUTH)).status == 422
        assert (await client.post("/ingest/alarm", data="bad", headers=AUTH)).status == 415


@pytest.mark.parametrize("hour,minute", [(7, 0), (9, 45), (10, 30), (10, 59), (11, 15), (18, 20)])
def test_no_scheduled_fallback_without_alarm_event(store, hour, minute):
    store.set_state("notification_schedule", {"weight_time": "10:30"})
    assert weight_reminder_due(store, NOW.replace(hour=hour, minute=minute)) is None


@pytest.mark.parametrize("minutes", [1, 2])
def test_alarm_delay_is_configurable_and_persisted_when_event_arrives(store, minutes):
    store.set_state("notification_schedule", {"weight_delay_minutes": minutes})
    response = ingest_alarm(store, event(), NOW)
    due = NOW + timedelta(minutes=minutes)
    assert response["due_at"] == due.astimezone(timezone.utc).isoformat()
    store.set_state("notification_schedule", {"weight_delay_minutes": 3 - minutes})
    assert weight_reminder_due(store, due - timedelta(seconds=1)) is None
    assert weight_reminder_due(store, due.astimezone(timezone.utc))


@pytest.mark.parametrize("schedule", [None, [], {}, {"weight_delay_minutes": "1"}, {"weight_delay_minutes": True},
                                     {"weight_delay_minutes": 0}, {"weight_delay_minutes": 3}])
def test_invalid_delay_uses_two_minute_default(store, schedule):
    store.set_state("notification_schedule", schedule)
    ingest_alarm(store, event(), NOW)
    assert weight_reminder_due(store, NOW + timedelta(minutes=1, seconds=59)) is None
    assert weight_reminder_due(store, NOW + timedelta(minutes=2))


def test_existing_today_weight_suppresses_alarm_but_yesterday_does_not(store):
    ingest_alarm(store, event(), NOW)
    due = NOW + timedelta(minutes=2)
    store.add_weight("yesterday", "2026-11-11", 84)
    assert weight_reminder_due(store, due)
    store.add_weight("today", "2026-11-12", 83.8)
    assert weight_reminder_due(store, due) is None


@pytest.mark.parametrize("claim", ["weight-reminder:", "dashboard:weight-reminder:"])
def test_delivery_claim_prevents_alarm_repeat(store, claim):
    ingest_alarm(store, event(), NOW)
    assert weight_reminder_due(store, NOW + timedelta(minutes=3))
    store.claim(claim + "2026-11-12")
    assert weight_reminder_due(store, NOW.replace(hour=10, minute=30)) is None


def test_missed_alarm_has_no_later_scheduled_fallback(store):
    ingest_alarm(store, event(), NOW)
    assert weight_reminder_due(store, NOW + timedelta(minutes=34)) is None
    assert weight_reminder_due(store, NOW.replace(hour=10, minute=30)) is None


def test_weight_reminder_can_be_disabled_before_alarm(store):
    store.set_state("weight_reminder_settings", {"enabled": False})
    assert ingest_alarm(store, event(), NOW)["reason"] == "disabled"
    assert weight_reminder_due(store, NOW + timedelta(minutes=2)) is None


def test_food_reminders_off_and_quiet_hours_do_not_disable_weight_alarm(store):
    store.set_state("reminder_settings", {"enabled": False, "quiet_start": 22, "quiet_end": 11})
    ingest_alarm(store, event(), NOW)
    assert weight_reminder_due(store, NOW + timedelta(minutes=2))


def test_alarm_delivery_window_expires_after_thirty_minutes(store):
    ingest_alarm(store, event(), NOW)
    due = NOW + timedelta(minutes=2)
    assert weight_reminder_due(store, due + timedelta(minutes=30))
    assert weight_reminder_due(store, due + timedelta(minutes=30, seconds=1)) is None
    assert store.get_state("wakeup:2026-11-12")["cancelled"] == "expired"
