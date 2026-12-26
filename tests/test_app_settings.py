from datetime import date

import pytest
from aiohttp.test_utils import TestClient, TestServer
from test_analytics import client as client
from test_analytics import config as config
from test_analytics import prefix as prefix
from test_analytics import signed
from test_analytics import store as store

from foodbot.app_settings import get_app_settings, update_app_settings
from foodbot.integrations import create_ingest_app
from foodbot.storage import Store

TODAY = date(2026, 11, 12)


def test_read_defaults_does_not_change_database(store):
    before = store._db.total_changes
    settings = get_app_settings(store)
    assert settings["schedule"] == {"weight_delay_minutes": 2, "weekly_weekday": 6, "weekly_time": "20:00", "monthly_time": "10:00"}
    assert settings["accuracy_mode"] == "balanced"
    assert settings["goals"]["kcal"] == 2000
    assert store._db.total_changes == before


def test_goal_change_is_explicit_consistent_and_clears_old_proposal(store):
    store.set_state("goal_proposal", {"target_kcal": 1800})
    settings = update_app_settings(store, {"goals": {"kcal": 2100, "protein_g": 150, "fat_g": 60}}, today=TODAY)
    assert settings["goals"] == {"kcal": 2100, "protein_g": 150, "fat_g": 60, "carbs_g": 240}
    assert store.get_state("goal_changed_day") == str(TODAY)
    assert store.get_state("target_snapshot:" + str(TODAY)) == {"kcal": 2100, "protein_g": 150, "fat_g": 60, "carbs_g": 240}
    assert store.get_state("goal_proposal") is None
    store.set_state("goal_changed_day", "2026-11-01")
    store.set_state("goal_proposal", {"target_kcal": 1900})
    revision = store.goal_revision()
    update_app_settings(store, {"goals": settings["goals"]}, today=TODAY)
    assert store.get_state("goal_changed_day") == str(TODAY)
    assert store.get_state("manual_goal_changed_day") == str(TODAY)
    assert store.goal_revision() == revision + 1
    assert store.get_state("goal_proposal") == {"target_kcal": 1900}


def test_partial_settings_preserve_existing_meal_schedule_and_profile(store):
    store.set_state("reminder_settings", {"enabled": True, "hours": {"lunch": 15}, "quiet_end": 10})
    settings = update_app_settings(store, {
        "accuracy_mode": "strict", "notifications": {"meal_enabled": False, "weight_enabled": False, "weekly_enabled": False},
        "schedule": {"weekly_weekday": 5, "weekly_time": "19:45", "weight_delay_minutes": 1},
    }, today=TODAY)
    assert settings["accuracy_mode"] == "strict" and settings["notifications"]["meal_enabled"] is False
    assert settings["schedule"]["monthly_time"] == "10:00"
    assert store.get_state("reminder_settings")["hours"] == {"lunch": 15}
    assert store.profile()["weekly_day"] == 5 and store.profile()["weekly_hour"] == 19
    assert store.profile()["target_kcal"] == 2000 and store.get_state("goal_changed_day") is None


@pytest.mark.parametrize("payload", [
    {}, [], {"token": "x"}, {"accuracy_mode": "guess"}, {"accuracy_mode": True},
    {"notifications": {}}, {"notifications": {"meal_enabled": 1}}, {"notifications": {"unknown": True}},
    {"schedule": {"weight_time": "10:30"}}, {"schedule": {"weekly_time": "9:30"}},
    {"schedule": {"weight_delay_minutes": 0}}, {"schedule": {"weight_delay_minutes": 3}},
    {"schedule": {"weight_delay_minutes": True}}, {"schedule": {"weight_delay_minutes": 1.0}},
    {"schedule": {"weight_delay_minutes": "2"}},
    {"schedule": {"monthly_time": "09:60"}}, {"schedule": {"weekly_weekday": True}},
    {"schedule": {"weekly_weekday": 7}}, {"schedule": {"unknown": 1}},
    {"goals": {"kcal": 2000}}, {"goals": {"kcal": 1799, "protein_g": 140, "fat_g": 65}},
    {"goals": {"kcal": True, "protein_g": 140, "fat_g": 65}},
    {"goals": {"kcal": float("nan"), "protein_g": 140, "fat_g": 65}},
    {"goals": {"kcal": 10 ** 1000, "protein_g": 140, "fat_g": 65}},
    {"goals": {"kcal": 2000, "protein_g": 140, "fat_g": 65, "carbs_g": 50}},
    {"goals": {"kcal": 2000, "protein_g": 140, "fat_g": 65, "carbs_g": 250}},
    {"goals": {"kcal": 1800, "protein_g": 220, "fat_g": 140}},
    {"goals": {"kcal": 2100, "protein_g": 140, "fat_g": 65}, "accuracy_mode": "invalid"},
    {"accuracy_mode": "strict", "notifications": {"weekly_enabled": False}, "schedule": {"weight_delay_minutes": "wrong"}},
])
def test_invalid_settings_are_atomic(store, payload):
    before = store.export_data()
    with pytest.raises(ValueError):
        update_app_settings(store, payload, today=TODAY)
    after = store.export_data()
    before.pop("exported_at")
    after.pop("exported_at")
    assert after == before


@pytest.mark.parametrize("delay", [1, 2])
def test_alarm_delay_replaces_clock_fallback_without_deleting_old_configuration(store, delay):
    store.set_state("notification_schedule", {"weight_time": "10:30", "custom": "preserve"})
    assert get_app_settings(store)["schedule"]["weight_delay_minutes"] == 2
    updated = update_app_settings(store, {"schedule": {"weight_delay_minutes": delay}}, today=TODAY)
    assert updated["schedule"]["weight_delay_minutes"] == delay
    assert "weight_time" not in updated["schedule"]
    stored = store.get_state("notification_schedule")
    assert stored["weight_time"] == "10:30" and stored["custom"] == "preserve"


def test_settings_survive_real_sqlite_backup_and_reopen(store, tmp_path):
    expected = update_app_settings(store, {"accuracy_mode": "strict",
        "notifications": {"weight_enabled": False, "monthly_enabled": False},
        "schedule": {"weekly_weekday": 2, "weekly_time": "19:45"},
        "goals": {"kcal": 2100, "protein_g": 150, "fat_g": 60}}, today=TODAY)
    destination = tmp_path / "restored.sqlite3"
    store.backup(destination)
    restored = Store(destination)
    try:
        assert get_app_settings(restored) == expected
        assert restored._db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        restored.close()


async def test_settings_routes_require_owner_auth_and_refuse_cross_origin(client, config, prefix):
    path = prefix + "/api/settings"
    assert (await client.get(path)).status == 401
    assert (await client.post(path, json={"accuracy_mode": "strict"})).status == 401
    headers = {"Authorization": "tma " + signed(config)}
    assert (await client.get(path, headers=headers)).status == 200
    assert (await client.get(path, headers={"Authorization": "tma " + signed(config, user='{"id":999}')})).status == 401
    response = await client.post(path, json={"accuracy_mode": "strict"}, headers={**headers, "Origin": "https://evil.example"})
    assert response.status == 403
    response = await client.post(path, json={"accuracy_mode": "strict"}, headers={**headers, "Sec-Fetch-Site": "cross-site"})
    assert response.status == 403
    origin = str(client.make_url("/")).rstrip("/")
    response = await client.post(path, json={"accuracy_mode": "strict"}, headers={**headers, "Origin": origin})
    assert response.status == 200
    assert (await response.json())["accuracy_mode"] == "strict"
    assert response.headers["Cache-Control"] == "no-store"
    assert "Access-Control-Allow-Origin" not in response.headers


@pytest.mark.parametrize("raw,status", [
    ('{"accuracy_mode":"strict","accuracy_mode":"balanced"}', 400),
    ('{"schedule":{"weekly_time":"20:00","weekly_time":"21:00"}}', 400),
    ('{"goals":{"kcal":NaN}}', 400), ('[1,2,3]', 400), ('{', 400),
    ('{"accuracy_mode":"unknown"}', 422), ('{"x":"' + 'a' * 8200 + '"}', 413),
])
async def test_settings_http_validation_does_not_write(client, config, store, prefix, raw, status):
    before = store._db.total_changes
    response = await client.post(prefix + "/api/settings", data=raw,
                                headers={"Authorization": "tma " + signed(config), "Content-Type": "application/json"})
    assert response.status == status
    assert store._db.total_changes == before


async def test_settings_refuses_form_and_url_parameters(client, config, prefix):
    headers = {"Authorization": "tma " + signed(config)}
    assert (await client.post(prefix + "/api/settings", data={"accuracy_mode": "strict"}, headers=headers)).status == 415
    assert (await client.get(prefix + "/api/settings?admin=1", headers=headers)).status == 400


async def test_settings_aliases_bypass_ingest_token_but_require_telegram_owner(store, config, prefix, monkeypatch):
    monkeypatch.setattr("foodbot.analytics.time.time", lambda: 1_794_480_000)
    async with TestClient(TestServer(create_ingest_app(config, store))) as client:
        path = prefix + "/api/settings"
        assert (await client.get(path)).status == 401
        assert (await client.post(path, json={"accuracy_mode": "strict"},
                                  headers={"Authorization": "Bearer " + config.ingest_token})).status == 401
        response = await client.post(path, json={"accuracy_mode": "strict"},
                                     headers={"Authorization": "tma " + signed(config)})
        assert response.status == 200
        assert store.get_state("accuracy_mode") == "strict"
        assert (await client.get(path + "/", headers={"Authorization": "tma " + signed(config)})).status == 401
