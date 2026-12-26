from datetime import datetime, timedelta, timezone

import pytest

from foodbot.reminders import reminder_due
from foodbot.storage import Store


class ReminderStore:
    def __init__(self):
        self.state = {}
        self.summary = {"complete": False, "entries": []}
        self.days = []

    def profile(self):
        return {"timezone": "Europe/Moscow"}

    def get_state(self, key, default=None):
        return self.state.get(key, default)

    def day_summary(self, day):
        self.days.append(day)
        return self.summary


def local(hour, minute=0, day=12):
    return datetime(2026, 11, day, hour, minute, tzinfo=timezone(timedelta(hours=3)))


@pytest.mark.parametrize(("hour", "slot"), [(10, "breakfast"), (14, "lunch"), (20, "dinner")])
def test_reminder_has_local_slot_and_notification(hour, slot):
    store = ReminderStore()
    candidate = reminder_due(store, local(hour, 59).astimezone(timezone.utc))
    assert candidate["key"] == f"reminder:2026-11-12:{slot}"
    assert candidate["slot"] == slot
    assert candidate["notify"] is True
    assert "голосом или фото" in candidate["text"]
    assert store.days == ["2026-11-12"]
    assert store.state == {}


@pytest.mark.parametrize("hour", [0, 8, 9, 11, 13, 15, 19, 21, 22, 23])
def test_no_reminder_outside_window_or_backfill(hour):
    assert reminder_due(ReminderStore(), local(hour)) is None


def test_complete_recent_food_and_recent_contact_suppress_reminder():
    store = ReminderStore()
    store.summary["complete"] = True
    assert reminder_due(store, local(14)) is None
    store.summary["complete"] = False
    store.summary["entries"] = [{"created_at": local(11, 1).isoformat()}]
    assert reminder_due(store, local(14)) is None
    store.summary["entries"] = [{"created_at": local(11).isoformat()}]
    assert reminder_due(store, local(14)) is not None
    store.state["last_user_contact"] = local(13, 41).isoformat()
    assert reminder_due(store, local(14)) is None
    store.state["last_user_contact"] = local(13, 40).isoformat()
    assert reminder_due(store, local(14)) is not None


def test_claimed_slot_not_repeated_and_default_daily_limit_is_two():
    store = ReminderStore()
    store.state["claim:reminder:2026-11-12:breakfast"] = local(10).isoformat()
    assert reminder_due(store, local(10, 20)) is None
    assert reminder_due(store, local(14)) is not None
    store.state["claim:reminder:2026-11-12:lunch"] = local(14).isoformat()
    assert reminder_due(store, local(20)) is None
    assert reminder_due(store, local(10, day=13))["day"] == "2026-11-13"


def test_disabled_custom_hours_quiet_hours_and_daily_limit():
    store = ReminderStore()
    settings = {"enabled": False, "hours": {"breakfast": 11}, "quiet_start": 10, "quiet_end": 12, "max_per_day": 1}
    store.state["reminder_settings"] = settings
    assert reminder_due(store, local(14)) is None
    settings["enabled"] = True
    assert reminder_due(store, local(11)) is None
    settings["quiet_start"] = 22
    settings["quiet_end"] = 9
    assert reminder_due(store, local(10)) is None
    assert reminder_due(store, local(11))["slot"] == "breakfast"
    store.state["claim:reminder:2026-11-12:breakfast"] = local(11).isoformat()
    assert reminder_due(store, local(14)) is None


def test_custom_overlapping_slots_do_not_send_back_to_back():
    store = ReminderStore()
    store.state["reminder_settings"] = {"hours": {"breakfast": 14}}
    candidate = reminder_due(store, local(14))
    store.state[f"claim:{candidate['key']}"] = local(14).isoformat()
    assert reminder_due(store, local(14, 1)) is None


def test_malformed_settings_and_timestamps_fall_back_safely():
    store = ReminderStore()
    store.state["reminder_settings"] = {"hours": {"breakfast": "11"}, "quiet_start": None, "quiet_end": False, "max_per_day": 0}
    store.state["last_user_contact"] = "bad date"
    store.summary["entries"] = [{"created_at": None}, {"created_at": "bad date"}]
    assert reminder_due(store, local(10))["slot"] == "breakfast"
    store.state["reminder_settings"] = []
    assert reminder_due(store, local(14))["slot"] == "lunch"


def test_naive_local_clock_and_utc_storage_timestamp():
    store = ReminderStore()
    store.summary["entries"] = [{"created_at": "2026-11-12T10:00:00Z"}]
    assert reminder_due(store, datetime(2026, 11, 12, 14)) is None


def test_claim_survives_restart_with_sqlite(tmp_path):
    path = tmp_path / "reminders.sqlite3"
    store = Store(path)
    candidate = reminder_due(store, local(10))
    assert store.claim(candidate["key"])
    store.close()
    reopened = Store(path)
    assert reminder_due(reopened, local(10, 1)) is None
    reopened.close()
