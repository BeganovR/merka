from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from threading import get_ident
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from foodbot.analytics import (
    ANALYTICS_PATHS,
    AnalyticsAuthError,
    analytics_data,
    setup_analytics_routes,
    validate_init_data,
)
from foodbot.config import Config
from foodbot.integrations import create_ingest_app
from foodbot.storage import Store

NOW = 1_794_480_000
TODAY = date(2026, 11, 12)


@pytest.fixture
def config():
    return Config(token="12345:dummy-bot-token", owner_id=123, gemini_keys=("dummy-key",),
                  ingest_token="dummy-ingest-token-must-never-be-returned")


@pytest.fixture
def store(tmp_path):
    value = Store(tmp_path / "analytics.sqlite3")
    yield value
    value.close()


@pytest.fixture(params=["", "/foodbot"])
def prefix(request):
    return request.param


def signed(config, **changes):
    data = {"auth_date": str(NOW), "user": json.dumps({"id": config.owner_id, "first_name": "Роман"}),
            "query_id": "test-query", **changes}
    check = "\n".join(f"{key}={value}" for key, value in sorted(data.items()))
    key = hmac.new(b"WebAppData", config.token.encode(), hashlib.sha256).digest()
    digest = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    return urlencode({**data, "hash": digest})


def meal(store, stamp, key, kcal=500, protein=30, fat=20, carbs=50):
    return store.add_meal(key, stamp, "private-meal-description", [{
        "name": "private-food-name", "grams": 100,
        "per100": {"kcal": kcal, "protein": protein, "fat": fat, "carbs": carbs},
        "source": "label", "source_ref": "private-label", "assumptions": [],
    }])


def test_valid_signature_owner_and_boundary_dates(config):
    for stamp in (NOW, NOW - 900, NOW + 30):
        validate_init_data(signed(config, auth_date=str(stamp)), config, now=NOW)
    validate_init_data(signed(config, signature="signed-third-party-field"), config, now=NOW)


@pytest.mark.parametrize("changes", [
    {"auth_date": str(NOW - 901)}, {"auth_date": str(NOW + 31)}, {"auth_date": "nan"},
    {"auth_date": "1.5"}, {"auth_date": "-1"}, {"user": '{"id":124}'},
    {"user": '{"id":"123"}'}, {"user": '{"id":true}'}, {"user": "null"},
    {"user": "[]"}, {"user": '{"id":124,"id":123}'}, {"user": "{"},
    {"query_id": "two\nlines"},
])
def test_invalid_signed_data_rejected(config, changes):
    with pytest.raises(AnalyticsAuthError):
        validate_init_data(signed(config, **changes), config, now=NOW)


@pytest.mark.parametrize("suffix", ["&user=%7B%22id%22%3A123%7D", "&%75ser=%7B%22id%22%3A123%7D",
                                     "&hash=" + "0" * 64, "&query_id=duplicate"])
def test_duplicates_rejected_after_url_decoding(config, suffix):
    with pytest.raises(AnalyticsAuthError):
        validate_init_data(signed(config) + suffix, config, now=NOW)


@pytest.mark.parametrize("raw", ["", "auth_date=1", "hash=" + "0" * 64, "x=%ZZ", "x=%FF", "a" * 8193])
def test_malformed_data_rejected_without_secret_errors(config, raw):
    with pytest.raises(AnalyticsAuthError) as error:
        validate_init_data(raw, config, now=NOW)
    assert config.token not in str(error.value)
    assert raw not in str(error.value) if raw else True


def test_modified_field_and_signature_cannot_be_removed(config):
    raw = signed(config, signature="signed-third-party-field")
    for altered in (raw.replace("signed-third-party-field", "changed"), raw.replace("query_id=test-query", "query_id=other")):
        with pytest.raises(AnalyticsAuthError):
            validate_init_data(altered, config, now=NOW)


def test_empty_days_are_unknown_and_read_only(store):
    before = store._db.total_changes
    data = analytics_data(store, days=7, today=TODAY)
    assert len(data["daily"]) == len(data["weights"]) == 7
    assert all(row["kcal"] is None and row["protein_g"] is None for row in data["daily"])
    assert all(row["raw_kg"] is None and row["ema_kg"] is None for row in data["weights"])
    week = data["summaries"]["week"]
    assert week["logged_kcal"] is week["difference_kcal"] is week["average_macros"]["fat_g"] is None
    assert week["planned_kcal"] == 14000
    assert week["unknown_days"] == 7
    assert store._db.total_changes == before


def test_calories_coverage_zero_food_historical_target_and_whitelist(store, config):
    meal(store, "2026-11-01", "outside-seven-days-first", 500)
    meal(store, "2026-11-01", "outside-seven-days-second", 500)
    meal(store, "2026-11-11", "normal", 500)
    meal(store, "2026-11-12", "zero", 0, 0, 0, 0)
    store.mark_complete("2026-11-11", "confirmed")
    store.set_state("target_snapshot:2026-11-11", {"target_kcal": 1800, "private": "private-snapshot"})
    store.set_state("private", {"token": config.token})
    before = store._db.total_changes
    data = analytics_data(store, days=7, today=TODAY)
    week, month = data["summaries"]["week"], data["summaries"]["month"]
    assert data["daily"][-1]["kcal"] == 0
    assert week["logged_days"] == 2 and week["unknown_days"] == 5 and week["confirmed_days"] == 1
    assert week["planned_kcal"] == 13800 and week["covered_plan_kcal"] == 3800
    assert week["logged_kcal"] == 500 and week["difference_kcal"] == -3300
    assert week["average_kcal"] == 250 and week["average_macros"]["protein_g"] == 15
    assert week["target_snapshot_days"] == 1
    assert month["logged_days"] == 3 and month["logged_kcal"] == 1500
    assert len(month["coverage"]) == 30
    assert next(row for row in month["coverage"] if row["day"] == "2026-11-01")["logged"] is True
    assert set(data["daily"][0]) == {"day", "target_kcal", "target_saved", "kcal", "protein_g", "fat_g", "carbs_g", "complete", "food_log"}
    serialized = json.dumps(data)
    assert "private-meal-description" in serialized
    assert "private-food-name" in serialized and "private-snapshot" not in serialized
    assert config.token not in serialized and config.ingest_token not in serialized
    assert store._db.total_changes == before


def test_weight_daily_median_gap_warmup_and_future_filter(store):
    store.add_weight("old", "2026-11-01", 86)
    store.add_weight("first", "2026-11-08", 84)
    store.add_weight("same-day", "2026-11-08", 82)
    store.add_weight("later", "2026-11-10", 82)
    store.add_weight("future", "2026-11-13", 90)
    data = analytics_data(store, days=7, today=TODAY)
    by_day = {row["day"]: row for row in data["weights"]}
    first_ema = 86 + (1 - .75 ** 7) * (83 - 86)
    last_ema = first_ema + (1 - .75 ** 2) * (82 - first_ema)
    assert by_day["2026-11-08"]["raw_kg"] == 83
    assert by_day["2026-11-08"]["ema_kg"] == pytest.approx(first_ema)
    assert by_day["2026-11-09"]["raw_kg"] is None
    assert by_day["2026-11-09"]["ema_kg"] is None
    assert by_day["2026-11-10"]["ema_kg"] == pytest.approx(last_ema)
    assert data["weight"]["latest_kg"] == 82 and data["weight"]["latest_day"] == "2026-11-10"
    assert data["weight"]["change_kg"] == pytest.approx(last_ema - first_ema)


def test_weight_measurements_use_actual_local_time_and_hide_private_ids(store):
    later = store.upsert_weight("cloud", "xiaomi-cloud:private-id", str(TODAY), 83, source="xiaomi_s400")
    earlier = store.upsert_weight("ble", "xiaomi-ble:private-id", str(TODAY), 84, source="xiaomi_s400")
    phone = store.upsert_weight("phone", "phone-private-id", str(TODAY), 85)
    manual = store.add_weight("manual", str(TODAY), 86)
    store.set_state(f"xiaomi_measurement_time:{later['id']}", "2026-11-12T18:00:00Z")
    store.set_state(f"xiaomi_measurement_time:{earlier['id']}", "2026-11-12T04:00:00Z")
    store.set_state(f"xiaomi_measurement_time:{manual['id']}", "2026-11-12T18:00:00Z")
    phone_key = hashlib.sha256(b'"phone-private-id"').hexdigest()
    store.set_state("ingest:health:weight:" + phone_key,
                    {"id": "phone-private-id", "time": "2026-11-12T12:00:00Z"})

    data = analytics_data(store, days=7, today=TODAY)
    rows = data["weight_measurements"]
    assert [(row["id"], row["measured_at"], row.get("method")) for row in rows] == [
        (later["id"], "2026-11-12T21:00:00+03:00", "cloud"),
        (phone["id"], "2026-11-12T15:00:00+03:00", None),
        (earlier["id"], "2026-11-12T07:00:00+03:00", "bluetooth"),
        (manual["id"], None, None),
    ]
    assert data["weight"]["latest_xiaomi_measurement"] == rows[0]
    assert "private-id" not in json.dumps(data)



@pytest.mark.parametrize("kwargs", [{"days": 1}, {"days": True}, {"days": 366},
                                     {"end": TODAY + timedelta(days=1)}, {"end": TODAY - timedelta(days=366)}])
def test_data_range_bounded(store, kwargs):
    with pytest.raises(ValueError):
        analytics_data(store, today=TODAY, **kwargs)


@pytest.fixture
async def client(store, config, monkeypatch):
    monkeypatch.setattr("foodbot.analytics.time.time", lambda: NOW)
    app = web.Application()
    setup_analytics_routes(app, store, config)
    async with TestClient(TestServer(app)) as value:
        yield value


async def test_static_shell_is_public_but_has_no_private_data(client, config, prefix):
    for path in ("/app", "/app/analytics.js", "/app/analytics.css"):
        response = await client.get(prefix + path)
        assert response.status == 200
        assert config.token not in await response.text()
        assert response.headers["Cache-Control"] == "no-store"
    response = await client.get(prefix + "/app")
    assert "camera=()" in response.headers["Permissions-Policy"]
    assert "default-src 'none'" in response.headers["Content-Security-Policy"]
    for path in ("/app/storage.py", "/app/", "/app/analytics.js/extra", "/api/analytics/", "/api/analytics-other"):
        assert (await client.get(prefix + path)).status == 404


@pytest.mark.parametrize("kind", ["missing", "bearer", "wrong-owner", "expired", "duplicate-header", "tampered"])
async def test_api_rejects_missing_wrong_and_stale_telegram_auth(client, config, kind, prefix):
    headers = {"Authorization": "tma " + signed(config)}
    if kind == "missing":
        headers = {}
    elif kind == "bearer":
        headers = {"Authorization": "Bearer " + config.ingest_token}
    elif kind == "wrong-owner":
        headers = {"Authorization": "tma " + signed(config, user='{"id":999}')}
    elif kind == "expired":
        headers = {"Authorization": "tma " + signed(config, auth_date=str(NOW - 901))}
    elif kind == "duplicate-header":
        headers = [("Authorization", headers["Authorization"]), ("Authorization", headers["Authorization"])]
    else:
        headers = {"Authorization": "tma " + signed(config).replace("test-query", "other-query")}
    response = await client.get(prefix + "/api/analytics", headers=headers)
    assert response.status == 401
    assert config.token not in await response.text()
    assert response.headers["Cache-Control"] == "no-store"


async def test_api_authenticated_read_only_json(client, config, store, prefix):
    before = store._db.total_changes
    headers = {"Authorization": "tma " + signed(config)}
    response = await client.get(prefix + "/api/analytics?days=7", headers=headers)
    assert response.status == 200
    assert (await response.json())["range"]["days"] == 7
    assert response.headers["Vary"] == "Authorization"
    assert "Access-Control-Allow-Origin" not in response.headers
    assert (await client.post(prefix + "/api/analytics", json={"kcal": 1}, headers=headers)).status == 405
    assert store._db.total_changes == before


@pytest.mark.parametrize("query", ["days=1", "days=91", "days=nan", "days=7&days=30", "admin=1",
                                     "end=2099-01-01", "end=2000-01-01", "end=20261112", "end=wrong",
                                     "end=2026-11-12&end=2026-11-11"])
async def test_api_rejects_unbounded_or_ambiguous_queries(client, config, query, prefix):
    response = await client.get(prefix + "/api/analytics?" + query,
                                headers={"Authorization": "tma " + signed(config)})
    assert response.status == 400


async def test_proxy_aliases_pass_only_exact_ingest_middleware_exceptions(store, config, monkeypatch, prefix):
    monkeypatch.setattr("foodbot.analytics.time.time", lambda: NOW)
    assert ANALYTICS_PATHS == {
        "/app", "/app/analytics.js", "/app/analytics.css", "/api/analytics",
        "/foodbot/app", "/foodbot/app/analytics.js", "/foodbot/app/analytics.css", "/foodbot/api/analytics",
        "/api/settings", "/foodbot/api/settings",
        "/api/day/status", "/foodbot/api/day/status",
        "/api/meals/delete", "/foodbot/api/meals/delete", "/api/agent/undo", "/foodbot/api/agent/undo",
        "/api/meals/repeat", "/foodbot/api/meals/repeat", "/api/meals/portion", "/foodbot/api/meals/portion",
    }
    before = store._db.total_changes
    async with TestClient(TestServer(create_ingest_app(config, store))) as client:
        for path in ("/app", "/app/analytics.js", "/app/analytics.css"):
            response = await client.get(prefix + path)
            assert response.status == 200
        assert (await client.get(prefix + "/api/analytics")).status == 401
        response = await client.get(prefix + "/api/analytics?days=7",
                                    headers={"Authorization": "tma " + signed(config)})
        assert response.status == 200
        assert (await response.json())["range"]["days"] == 7
        assert (await client.post(prefix + "/api/analytics",
                                  headers={"Authorization": "tma " + signed(config)})).status == 405
        for path in ("/app/", "/app/analytics.js/extra", "/app/private.css", "/api/analytics/", "/api/analytics-other"):
            assert (await client.get(prefix + path)).status == 401
            assert (await client.get(prefix + path, headers={"Authorization": "Bearer " + config.ingest_token})).status == 404
    assert store._db.total_changes == before


async def test_api_computes_analytics_on_a_read_only_worker_snapshot(client, config, store, monkeypatch):
    calling_thread = get_ident()
    observed_thread = []

    def observe(snapshot, **kwargs):
        assert snapshot is not store
        observed_thread.append(get_ident())
        assert snapshot.profile()["target_kcal"] == store.profile()["target_kcal"]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            snapshot._db.execute("DELETE FROM meals WHERE id=-1")
        return analytics_data(snapshot, **kwargs)

    monkeypatch.setattr("foodbot.analytics.analytics_data", observe)
    headers = {"Authorization": "tma " + signed(config)}
    response = await client.get("/api/analytics?days=7", headers=headers)
    assert response.status == 200
    assert len(observed_thread) == 1 and observed_thread[0] != calling_thread


def test_food_log_has_owner_details_but_no_invented_backfill_time(store):
    logged = meal(store, "2026-11-11", "backfill")
    store._db.execute("UPDATE meals SET created_at=? WHERE id=?", ("2026-11-12T09:30:00+03:00", logged["id"]))
    second = meal(store, "2026-11-12", "today")
    store._db.execute("UPDATE meals SET created_at=? WHERE id=?", ("2026-11-12T06:30:00+00:00", second["id"]))
    data = analytics_data(store, days=7, today=TODAY)
    assert data["daily"][-2]["food_log"][0]["time"] is None
    row = data["daily"][-1]["food_log"][0]
    assert row["time"] == "09:30"
    assert row["description"] == "private-meal-description" and row["kcal"] == 500
    assert set(row) == {"id", "description", "revision", "time", "kcal", "protein_g", "fat_g", "carbs_g", "items"}
    assert row["revision"] == second["updated_at"]
    assert row["items"][0]["name"] == "private-food-name"


def test_activity_prefers_health_connect_without_summing_duplicate_sources(store):
    store.add_activity("manual", str(TODAY), steps=15000, active_kcal=500, minutes=40)
    store.add_activity("phone", str(TODAY), steps=10000, active_kcal=350, minutes=0, source="health_connect")
    data = analytics_data(store, days=7, today=TODAY)
    assert data["activity"]["today"] == {"day": str(TODAY), "steps": 10000, "active_kcal": 350, "minutes": 0}
    assert len(data["activity"]["daily"]) == 7
    assert data["activity"]["daily"][0]["steps"] is None
    assert data["activity"]["daily"][-1]["steps"] == 10000


def test_sync_status_requires_recent_delivery_not_configuration(store):
    now = datetime.now(timezone.utc)
    store.set_state("ingest:health:last_success", now.isoformat())
    store.set_state("ingest:scale:last_success", (now - timedelta(days=3)).isoformat())
    store.set_state("ingest:alarm:last_success", {"secret": "not-a-timestamp"})
    data = analytics_data(store, days=7, today=TODAY)
    assert data["sync"]["health_connect"]["age_seconds"] < 5
    assert data["sync"]["xiaomi"]["age_seconds"] >= 3 * 24 * 3600
    assert data["sync"]["health_connect"]["connected"] is None
    assert data["sync"]["xiaomi"]["connected"] is None
    assert data["sync"]["xiaomi"]["last_sync"] is not None
    assert data["sync"]["alarm"] == {"connected": False, "last_sync": None}
    assert data["activity"]["last_sync"] == now.isoformat()


@pytest.mark.parametrize("status", ["ok", "partial", "auth_required", "unavailable"])
def test_xiaomi_cloud_status_is_separate_and_exposes_no_profile(store, status):
    now = datetime.now(timezone.utc)
    last_ble = (now - timedelta(hours=8)).isoformat()
    last_success = (now - timedelta(minutes=5)).isoformat()
    store.set_state("ingest:scale:last_success", last_ble)
    store.set_state("xiaomi_cloud:last_success", last_success)
    result = {"status": status, "checked_at": now.isoformat(), "profile": "hidden-profile", "uid": "hidden-id"}
    if status in {"ok", "partial"}:
        result.update(imported=2, merged=1, duplicates=10)
    store.set_state("xiaomi_cloud:status", result)

    data = analytics_data(store, days=7, today=TODAY)
    assert data["sync"]["xiaomi"]["last_sync"] == last_ble
    cloud = data["sync"]["xiaomi_cloud"]
    assert cloud["status"] == status
    assert cloud["last_sync"] == last_success
    assert cloud["last_checked"] == now.isoformat()
    assert cloud.get("records_updated") == (3 if status in {"ok", "partial"} else None)
    assert "hidden-" not in json.dumps(data)



def test_reports_are_read_only_whitelist_and_weight_change_requires_anchor(store):
    store.set_state("report_archive:v1", [{
        "id": "week-2026-11-12", "period": "week", "start": "2026-11-06", "end": "2026-11-12",
        "generated_at": "2026-11-12T20:00:00+03:00", "text": "Разбор недели", "summary": "Без изменений",
        "proposal": {"target_kcal": 1900, "day": "2026-11-12", "period": "week", "private": "hidden"},
        "private": "hidden", "token": "hidden",
    }])
    store.add_weight("anchor", "2026-11-05", 84)
    store.add_weight("latest", "2026-11-12", 83)
    before = store._db.total_changes
    data = analytics_data(store, days=7, today=TODAY)
    assert "hidden" not in json.dumps(data)
    assert data["reports"][0]["proposal"] == {"target_kcal": 1900, "day": "2026-11-12", "period": "week"}
    assert data["weight"]["latest_ema_kg"] is not None
    assert data["weight"]["change_7d_kg"] == pytest.approx(data["weight"]["latest_ema_kg"] - 84)
    assert store._db.total_changes == before


async def test_all_time_weights_only(client, config, store, prefix):
    headers = {"Authorization": "tma " + signed(config)}
    store.add_weight("first", "2022-01-03", 85)
    store.add_weight("second", "2022-01-03", 83)
    store.add_weight("recent", "2026-01-03", 78)
    meal(store, "2022-01-03", "breakfast")
    url = prefix + "/api/analytics?weights=all"
    assert (await client.get(url)).status == 401
    assert (await client.get(url + "&days=7", headers=headers)).status == 400
    assert (await client.get(url + "&weights=all", headers=headers)).status == 400
    response = await client.get(url, headers=headers)
    assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
    data = await response.json()
    assert set(data) == {"weights", "weight_measurements"}
    assert [row["kg"] for row in data["weight_measurements"]] == [78, 83, 85]
    assert [row["raw_kg"] for row in data["weights"]] == [84, 78]
    assert data["weights"][0]["measurement_count"] == 2
    assert "private-food-name" not in json.dumps(data)
