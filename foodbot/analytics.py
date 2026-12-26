from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import math
import re
import secrets
import time
from datetime import date, datetime, timedelta
from html import unescape
from pathlib import Path
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo

from aiohttp import web

from foodbot import insights, progress, walking
from foodbot.adaptive import ema_weight_series
from foodbot.app_settings import get_app_settings, update_app_settings
from foodbot.nutrition_display import estimated_mass, ingredient_provenance
from foodbot.planning import effective_profile, report_target
from foodbot.reports import observed_macros, period_report
from foodbot.storage import MealRevisionConflict
from foodbot.weekly_budget import current_weekly_budget, reconcile_weekly_budget, weekly_budget_enabled

AUTH_TTL = 15 * 60
ANALYTICS_PATHS = frozenset({
    "/foodbot/app", "/foodbot/app/analytics.css", "/foodbot/app/analytics.js", "/foodbot/api/analytics",
    "/app", "/app/analytics.css", "/app/analytics.js", "/api/analytics",
    "/api/settings", "/foodbot/api/settings",
    "/api/agent/undo", "/foodbot/api/agent/undo",
    "/api/day/status", "/foodbot/api/day/status",
    *(prefix + "/api/meals/" + action for prefix in ("", "/foodbot")
      for action in ("delete", "repeat", "portion")),
})
_STATIC = Path(__file__).with_name("static")
_PRIVATE_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache", "Vary": "Authorization",
                    "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}


class AnalyticsAuthError(ValueError):
    pass


def _unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise AnalyticsAuthError("Нужен свежий вход из Telegram")
        result[name] = value
    return result


def _signed_user_id(raw: str, token: str, *, now: float | None = None) -> int:
    try:
        if not isinstance(raw, str) or not 1 <= len(raw) <= 8192 or re.search(r"%(?![0-9a-fA-F]{2})", raw):
            raise ValueError
        fields = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=32,
                           encoding="utf-8", errors="strict")
        data = _unique_object(fields)
        if any(not re.fullmatch(r"[a-z_]+", key) or "\n" in value or "\r" in value for key, value in fields):
            raise ValueError
        received = data.pop("hash", "")
        if not re.fullmatch(r"[0-9a-f]{64}", received):
            raise ValueError
        check = "\n".join(f"{key}={data[key]}" for key in sorted(data))
        secret = hmac.digest(b"WebAppData", token.encode(), "sha256")
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received):
            raise ValueError
        stamp = data.get("auth_date", "")
        if not re.fullmatch(r"[0-9]{1,12}", stamp):
            raise ValueError
        age = (time.time() if now is None else now) - int(stamp)
        if not -30 <= age <= AUTH_TTL:
            raise ValueError
        user = json.loads(data.get("user", ""), object_pairs_hook=_unique_object)
        if not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] <= 0:
            raise ValueError
        return user["id"]
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise AnalyticsAuthError("Нужен свежий вход из Telegram") from None


def validate_init_data(raw: str, config, *, now: float | None = None) -> None:
    if _signed_user_id(raw, config.token, now=now) != config.owner_id:
        raise AnalyticsAuthError("Нужен свежий вход из Telegram")


def _portion_display(item):
    evidence = item.get("nutrition_evidence") or {}
    if evidence.get("nutrition_basis") == "serving":
        return {"servings": evidence.get("serving_units") or 1}
    if item.get("volume_ml") and not evidence.get("mass_measured"):
        return {"volume_ml": item["volume_ml"], "approximate": bool(evidence.get("volume_estimated"))}
    return {"approximate": True} if estimated_mass(item) else {}


def _day_status(summary):
    source = summary.get("complete_source")
    signature = [summary["day"], source, summary["complete"],
                 [(entry["id"], entry["updated_at"]) for entry in summary["entries"]]]
    return {"source": source, "revision": hashlib.sha256(json.dumps(signature).encode()).hexdigest()}


def _period(rows: list[dict]) -> dict:
    logged = [row for row in rows if row["kcal"] is not None]
    covered_target = sum(row["target_kcal"] for row in logged)
    actual = sum(row["kcal"] for row in logged) if logged else None
    return {
        "start": rows[0]["day"], "end": rows[-1]["day"], "days": len(rows),
        "logged_days": len(logged), "confirmed_days": sum(row["complete"] for row in rows),
        "unknown_days": len(rows) - len(logged),
        "planned_kcal": sum(row["target_kcal"] for row in rows), "logged_kcal": actual,
        "covered_plan_kcal": covered_target, "difference_kcal": actual - covered_target if logged else None,
        "average_kcal": actual / len(logged) if logged else None,
        "average_macros": {key: sum(values) / len(values) if (values := [
            row[key] for row in logged if row[key] is not None]) else None for key in ("protein_g", "fat_g", "carbs_g")},
        "target_snapshot_days": sum(row["target_saved"] for row in rows),
        "coverage": [{"day": row["day"], "logged": row["kcal"] is not None, "complete": row["complete"]}
                     for row in rows],
    }


def _meal_time(entry: dict, zone: ZoneInfo) -> str | None:
    try:
        stamp = datetime.fromisoformat(entry["created_at"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        local = stamp.astimezone(zone)
        return local.strftime("%H:%M") if local.date().isoformat() == entry["day"] else None
    except (KeyError, TypeError, ValueError):
        return None


def _aware_timestamp(raw) -> datetime | None:
    try:
        if not isinstance(raw, str) or len(raw) > 80:
            return None
        stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _sync_status(store, key: str, *, now: datetime) -> dict:
    stamp = _aware_timestamp(store.get_state(key))
    if stamp is None:
        return {"connected": False, "last_sync": None}
    return {"connected": None, "last_sync": stamp.isoformat(),
            "age_seconds": max(0, round((now - stamp).total_seconds()))}


def _xiaomi_cloud_status(store, *, now: datetime) -> dict:
    result = _sync_status(store, "xiaomi_cloud:last_success", now=now)
    state = store.get_state("xiaomi_cloud:status")
    if isinstance(state, dict):
        status = state.get("status")
        if status in ("ok", "partial", "auth_required", "unavailable"):
            result["status"] = status
        checked = _aware_timestamp(state.get("checked_at"))
        if checked is not None:
            result["last_checked"] = checked.isoformat()
        imported, merged = state.get("imported"), state.get("merged")
        if all(type(count) is int and 0 <= count <= 10000 for count in (imported, merged)):
            result["records_updated"] = imported + merged
    return result


def _weight_measurement(store, row: dict, zone: ZoneInfo) -> dict:
    result = {key: row[key] for key in ("id", "day", "kg", "body_fat_pct", "source")}
    raw_time = None
    external = row.get("external_id") or ""
    if row["source"] == "xiaomi_s400":
        from foodbot.body_metrics import readings
        raw_time = store.get_state(f"xiaomi_measurement_time:{row['id']}")
        values, original = readings(store, row)
        if values:
            result["metrics"] = values
            result["metrics_source"] = "cloud" if original else "bluetooth"
        if original and "heartRate" not in values:
            pulse = store.get_state(f"scale_metrics:{row['id']}", {}).get("heartRate")
            if type(pulse) in (int, float) and 25 <= pulse <= 240:
                result["ble_pulse"] = pulse
        if store.get_state(f"cloud_fat:{row['id']}"):
            result["cloud_fat"] = True
        for prefix, method in (("xiaomi-cloud:", "cloud"), ("xiaomi-ble:", "bluetooth"),
                               ("xiaomi-screenshot:", "screenshot")):
            if external.startswith(prefix):
                result["method"] = method
                break
    elif row["source"] == "health_connect" and external:
        digest = hashlib.sha256(json.dumps(external, ensure_ascii=False).encode()).hexdigest()
        state = store.get_state("ingest:health:weight:" + digest)
        if isinstance(state, dict) and state.get("id") == external:
            raw_time = state.get("time")
    stamp = _aware_timestamp(raw_time)
    local = stamp.astimezone(zone) if stamp is not None else None
    result["measured_at"] = local.isoformat() if local and local.date().isoformat() == row["day"] else None
    return result


def _measurement_order(row: dict) -> tuple:
    stamp = row["measured_at"]
    return row["day"], datetime.fromisoformat(stamp).timestamp() if stamp else float("-inf"), row["id"]


def _reports(store) -> list[dict]:
    archive = store.get_state("report_archive:v1", [])
    if not isinstance(archive, list):
        return []
    result = []
    for row in archive[-120:]:
        if not isinstance(row, dict) or row.get("period") not in {"week", "month"}:
            continue
        names = ("id", "period", "start", "end", "generated_at", "text", "summary")
        if any(not isinstance(row.get(key), str) for key in names):
            continue
        safe = {key: row[key][:12000 if key == "text" else 1200 if key == "summary" else 100] for key in names}
        for key in ("text", "summary"):
            safe[key] = unescape(re.sub(r"</?(?:b|i|u|s|strong|em|a|code|pre|blockquote|span)(?:\s[^>]*)?>", "", safe[key], flags=re.I))
        snapshot = row.get("snapshot") or {}
        days = snapshot.get("days", []) if isinstance(snapshot, dict) else []
        if isinstance(days, list) and days and all(isinstance(d, dict) for d in days):
            complete = [d["logged_kcal"] for d in days if d.get("complete") and type(d.get("logged_kcal")) in (int, float)]
            stats = {"full": len(complete), "days": len(days), "average": round(sum(complete)/len(complete)) if complete else None}
            trend = snapshot.get("weight_trend") or {}
            if isinstance(trend, dict):
                delta = trend.get("delta_kg")
                if type(delta) in (float, int) and math.isfinite(delta):
                    stats["kg"] = round(delta, 2)
                composition = trend.get("composition")
                fat = composition.get("fat") if isinstance(composition, dict) else None
                if isinstance(fat, dict) and all(type(fat.get(k)) in (float, int) for k in ("current_pct", "previous_pct")):
                    stats["fat"] = round(fat["current_pct"] - fat["previous_pct"], 1)
            safe["stats"] = stats
        outcome = row.get("agent_outcome")
        if isinstance(outcome, dict):
            safe["agent_outcome"] = {key: outcome.get(key) for key in (
                "decision", "applied", "event_key", "previous_profile", "profile", "blocked_reason")}
            if outcome.get("event_key"):
                safe["agent_outcome"]["undone"] = bool(store.get_state("agent_goal_undone:" + outcome["event_key"]))
                safe["agent_outcome"]["undo_available"] = bool(
                    outcome.get("applied") and not safe["agent_outcome"]["undone"]
                    and store.can_undo_goal(outcome["event_key"]))
        safe["revision_count"] = len(row.get("revisions", []))
        safe["revisions"] = [{"generated_at": revision.get("generated_at"), "summary": revision.get("summary"),
                              "agent_outcome": revision.get("agent_outcome")} for revision in row.get("revisions", [])]
        proposal = row.get("proposal")
        safe["proposal"] = None
        if isinstance(proposal, dict):
            value = proposal.get("target_kcal")
            if (type(value) in (int, float) and math.isfinite(value) and 1800 <= value <= 4000
                    and isinstance(proposal.get("day"), str) and proposal.get("period") in {"week", "month"}):
                safe["proposal"] = {"target_kcal": value, "day": proposal["day"][:10], "period": proposal["period"]}
        result.append(safe)
    return sorted(result, key=lambda row: (row["generated_at"], row["id"]), reverse=True)


def analytics_data(store, *, days: int = 30, end: date | None = None, today: date | None = None) -> dict:
    profile = store.profile()
    zone = ZoneInfo(profile["timezone"])
    today = today or datetime.now(zone).date()
    profile = effective_profile(store, today)
    end = end or today
    if type(days) is not int or days not in {7, 30, 90} or not today - timedelta(days=365) <= end <= today:
        raise ValueError("Выбери 7, 30 или 90 дней и дату в пределах прошедшего года")
    start = end - timedelta(days=days - 1)
    week_start, month_start = end - timedelta(days=6), end - timedelta(days=29)
    first = min(start - timedelta(days=1), week_start, month_start)
    all_days = []
    day_summaries = {}
    surplus_by_day = {}
    for index in range((end - first).days + 1):
        stamp = (first + timedelta(days=index)).isoformat()
        summary = store.effective_day_summary(stamp, today=today)
        day_summaries[stamp] = summary
        has_food = bool(summary["entries"])
        target, saved = report_target(store, summary)
        if has_food and (surplus := summary["totals"]["kcal"] - target) > 300:
            surplus_by_day[stamp] = round(surplus)
        all_days.append({"day": stamp, "target_kcal": target, "target_saved": saved,
                         "kcal": summary["totals"]["kcal"] if has_food else None,
                         **observed_macros(summary["totals"] if has_food else {}, summary.get("unknown_macros", ())),
                         "food_log": [{"id": entry["id"], "description": entry["description"],
                                       "kcal": entry["totals"]["kcal"],
                                       **observed_macros(entry["totals"], entry.get("unknown_macros", ())),
                                       "revision": entry["updated_at"],
                                       "items": [{"name": item["name"], "grams": item["grams"],
                                                  "kcal": item["grams"] * item["per100"]["kcal"] / 100,
                                                  **observed_macros(item["per100"], (item.get("nutrition_evidence") or {})
                                                                    .get("unknown_macros", ()), grams=item["grams"]),
                                                  "source": item.get("source"), **_portion_display(item),
                                                  "provenance": ingredient_provenance(item)} for item in entry["items"]],
                                       "time": _meal_time(entry, zone)} for entry in summary["entries"]],
                         "complete": bool(summary["complete"] and has_food)})
    all_weights = store.weights(limit=10000)
    raw_weights = [row for row in all_weights if row["day"] <= end.isoformat()]
    weight_measurements = [
        _weight_measurement(store, row, zone) for row in raw_weights if row["day"] >= start.isoformat()
    ]
    weight_measurements.sort(key=_measurement_order, reverse=True)
    latest_xiaomi = next((row for row in weight_measurements if row["source"] == "xiaomi_s400"), None)
    if latest_xiaomi is None:
        last_day = next((row["day"] for row in raw_weights if row["source"] == "xiaomi_s400"), None)
        if last_day is not None:
            latest_xiaomi = max((_weight_measurement(store, row, zone) for row in raw_weights
                                 if row["source"] == "xiaomi_s400" and row["day"] == last_day), key=_measurement_order)
    measurements_by_day = {}
    for measurement in weight_measurements:
        measurements_by_day.setdefault(measurement["day"], []).append(measurement)
    series = ema_weight_series(raw_weights)
    by_day = {row["day"]: row for row in series}
    weights = [{"day": (start + timedelta(days=index)).isoformat(), "raw_kg": None, "ema_kg": None,
                "measurement_count": 0, "body_fat_pct": None}
               for index in range(days)]
    for row in weights:
        surplus = surplus_by_day.get(row["day"], 0)
        prior_surplus = surplus_by_day.get((date.fromisoformat(row["day"]) - timedelta(days=1)).isoformat(), 0)
        row.update(surplus_kcal=max(surplus, prior_surplus),
                   surplus_today_kcal=surplus, surplus_previous_kcal=prior_surplus)
        measured = by_day.get(row["day"])
        if measured:
            row.update(raw_kg=measured["kg"], ema_kg=measured["ema_kg"])
        measurements = measurements_by_day.get(row["day"], [])
        row["measurement_count"] = len(measurements)
        if len(measurements) == 1:
            row["body_fat_pct"] = measurements[0]["body_fat_pct"]
    observed = [row for row in weights if row["raw_kg"] is not None]
    now = datetime.now(zone)
    sync = {name: _sync_status(store, key, now=now) for name, key in (
        ("health_connect", "ingest:health:last_success"), ("xiaomi", "ingest:scale:last_success"),
        ("alarm", "ingest:alarm:last_success"))}
    sync["xiaomi_cloud"] = _xiaomi_cloud_status(store, now=now)
    latest = series[-1] if series else None
    prior_7 = [row for row in series if (end - timedelta(days=14)).isoformat() <= row["day"] <= (end - timedelta(days=7)).isoformat()]
    anchor = prior_7[-1] if prior_7 else None
    change_7d = (latest["ema_kg"] - anchor["ema_kg"]
                 if latest and anchor and latest["day"] >= (end - timedelta(days=2)).isoformat() else None)
    prior_30 = [row for row in series if (end - timedelta(days=40)).isoformat() <= row["day"] <= (end - timedelta(days=30)).isoformat()]
    body_fat = [row for row in raw_weights if row.get("body_fat_pct") is not None]
    report = period_report(store, end, "week", raw_weights=all_weights, day_summaries=day_summaries)
    budget = current_weekly_budget(store, today.isoformat())
    quiet = None
    progress_view = progress.progress_data(store, today, day_summaries) if end == today else None
    if end == today:
        rate = progress_view.get("expenditure")
        quiet = insights.current(store, today, day_summaries, raw_weights, {**rate, "ready": True} if rate else None)
        quiet["sync"] = walking.sync_hint(store, now) if now.date() == today else ""
    activity_days = [{"day": row["day"], **{k: row[k] for k in ("steps", "active_kcal", "minutes")}} for row in report["days"]]
    return {
        "timezone": zone.key, "today": today.isoformat(),
        "range": {"start": start.isoformat(), "end": end.isoformat(), "days": days},
        "goals": {"kcal": profile["target_kcal"], "protein_g": profile["protein_g"],
                  "fat_g": profile["fat_g"], "carbs_g": profile["carbs_g"]},
        "daily": [row for row in all_days if row["day"] >= start.isoformat()], "weights": weights,
        "day_status": {stamp: _day_status(summary) for stamp, summary in day_summaries.items()
                       if start.isoformat() <= stamp <= end.isoformat()},
        "weight_measurements": weight_measurements,
        "weight": {"observed_days": len(observed), "latest_kg": raw_weights[0]["kg"] if raw_weights else None,
                   "latest_xiaomi_measurement": latest_xiaomi,
                   "latest_source": raw_weights[0]["source"] if raw_weights else None,
                   "latest_day": series[-1]["day"] if series else None,
                   "latest_ema_kg": latest["ema_kg"] if latest else None, "change_7d_kg": change_7d,
                   "target_kg": profile["target_weight_kg"],
                   "ema_trend_kg_per_week": report["metrics"]["weight"]["ema_trend_kg_per_week"],
                   "goal_eta": report["metrics"]["weight"]["goal_eta"],
                   "change_30d_kg": (latest["ema_kg"] - prior_30[-1]["ema_kg"]
                                     if latest and prior_30 and latest["day"] >= (end - timedelta(days=2)).isoformat()
                                     else None),
                   "body_fat_pct": body_fat[0]["body_fat_pct"] if body_fat else None,
                   "body_fat_day": body_fat[0]["day"] if body_fat else None,
                   "change_kg": observed[-1]["ema_kg"] - observed[0]["ema_kg"] if len(observed) >= 2 else None},
        "summaries": {"week": _period([row for row in all_days if row["day"] >= week_start.isoformat()]),
                      "month": _period([row for row in all_days if row["day"] >= month_start.isoformat()])},
        "activity": {"walk": walking.tracker(store, now) if end == today == now.date() else None, "today": activity_days[-1], "summary": report.get("activity", {}),
                     "daily": activity_days,
                     "last_sync": sync["health_connect"]["last_sync"]},
        "sync": sync, "insights": quiet, "reports": _reports(store), "settings": get_app_settings(store),
        "adaptive_tdee": report.get("adaptive_tdee"),
        "weekly_budget": budget,
        "progress": progress_view,
        "daily_review": (store.get_state("daily_review:" + today.isoformat())
                         or store.get_state("daily_review:" + (today - timedelta(days=1)).isoformat())),
    }


def _weight_history(store):
    with store.read_snapshot() as snapshot:
        zone = ZoneInfo(snapshot.profile()["timezone"])
        today = datetime.now(zone).date().isoformat()
        rows = [dict(row) for row in snapshot._db.execute(
            "SELECT id,day,kg,body_fat_pct,source,external_id FROM weights WHERE active=1 AND day BETWEEN ? AND ?",
            (progress.history_start(snapshot), today))]
        measurements = sorted((_weight_measurement(snapshot, row, zone) for row in rows),
                              key=_measurement_order, reverse=True)
    grouped = {}
    for measurement in measurements:
        grouped.setdefault(measurement["day"], []).append(measurement)
    series = []
    for point in ema_weight_series(rows):
        samples = grouped[point["day"]]
        series.append({"day": point["day"], "raw_kg": point["kg"], "ema_kg": point["ema_kg"],
                       "measurement_count": len(samples),
                       "body_fat_pct": samples[0]["body_fat_pct"] if len(samples) == 1 else None})
    return {"weights": series, "weight_measurements": measurements}


def _analytics_snapshot(store, days, end):
    with store.read_snapshot() as snapshot:
        return analytics_data(snapshot, days=days, end=end)


def setup_analytics_routes(app: web.Application, store, config, *, user_lookup=None) -> None:
    async def shell(request):
        headers = {**_PRIVATE_HEADERS,
                   "Content-Security-Policy": "default-src 'none'; script-src 'self' https://telegram.org; "
                   "style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; "
                   "form-action 'none'; frame-ancestors 'self' https://web.telegram.org https://*.telegram.org",
                   "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()"}
        return web.Response(body=(_STATIC / "analytics.html").read_bytes(), content_type="text/html", headers=headers)

    async def asset(request):
        name = request.match_info["name"]
        if name not in {"analytics.js", "analytics.css"}:
            raise web.HTTPNotFound()
        return web.Response(body=(_STATIC / name).read_bytes(), headers=_PRIVATE_HEADERS,
                            content_type="text/javascript" if name.endswith(".js") else "text/css")

    def account(request):
        try:
            values = request.headers.getall("Authorization", [])
            if len(values) != 1 or not values[0].startswith("tma "):
                raise AnalyticsAuthError()
            user_id = _signed_user_id(values[0][4:], config.token)
        except AnalyticsAuthError:
            return None
        if user_id == config.owner_id:
            return store, config
        member = user_lookup(user_id) if user_lookup else None
        if member is not None and member.config.owner_id == user_id:
            return member.store, member.config
        return None

    def expired():
        return web.json_response({"error": "Открой аналитику заново из Telegram-бота"},
                                 status=401, headers=_PRIVATE_HEADERS)

    async def notify_change(store, *, refresh_budget=True):
        if refresh_budget and weekly_budget_enabled(store):
            today = datetime.now(ZoneInfo(store.profile()["timezone"])).date()
            await asyncio.to_thread(reconcile_weekly_budget, store, today)
        callback = getattr(store, "analytics_change_callback", None)
        if callback:
            await callback()

    async def mutation_payload(request):
        origins = request.headers.getall("Origin", [])
        if (len(origins) > 1 or origins and origins[0] not in {f"{request.scheme}://{request.host}", f"https://{request.host}"}
                or request.headers.get("Sec-Fetch-Site") == "cross-site"):
            return web.json_response({"error": "Открой Аналитику из Telegram"}, status=403, headers=_PRIVATE_HEADERS)
        if request.query:
            return web.json_response({"error": "Параметры URL не поддерживаются"}, status=400, headers=_PRIVATE_HEADERS)
        if request.content_type != "application/json":
            return web.json_response({"error": "Нужен application/json"}, status=415, headers=_PRIVATE_HEADERS)
        raw = bytearray()
        async for chunk in request.content.iter_chunked(4096):
            raw.extend(chunk)
            if len(raw) > 8192:
                return web.json_response({"error": "Слишком большой запрос"}, status=413, headers=_PRIVATE_HEADERS)
        def invalid_constant(_):
            raise ValueError("Некорректное число")
        try:
            payload = json.loads(raw.decode(), object_pairs_hook=_unique_object, parse_constant=invalid_constant)
        except (ValueError, UnicodeError, RecursionError):
            return web.json_response({"error": "Некорректный JSON"}, status=400, headers=_PRIVATE_HEADERS)
        if not isinstance(payload, dict):
            return web.json_response({"error": "Нужен JSON-объект"}, status=400, headers=_PRIVATE_HEADERS)
        return payload

    async def day_status(request):
        selected = account(request)
        if selected is None:
            return expired()
        store, _ = selected
        payload = await mutation_payload(request)
        if isinstance(payload, web.Response):
            return payload
        today = datetime.now(ZoneInfo(store.profile()["timezone"])).date()
        if (set(payload) != {"day", "complete", "revision", "request_id"}
                or type(payload["complete"]) is not bool
                or not isinstance(payload["revision"], str) or not re.fullmatch(r"[a-f0-9]{64}", payload["revision"])
                or not isinstance(payload["request_id"], str) or not re.fullmatch(r"[a-zA-Z0-9-]{16,64}", payload["request_id"])
                or not isinstance(payload["day"], str) or payload["day"] not in {
                    str(today - timedelta(days=i)) for i in range(30)}):
            return web.json_response({"error": "Проверь дату и статус дня"}, status=422, headers=_PRIVATE_HEADERS)
        stamp, complete = payload["day"], payload["complete"]
        with store.transaction():
            summary = store.effective_day_summary(stamp, today=today)
            if complete and not summary["entries"]:
                return web.json_response({"error": "Нельзя закрыть день без записей"}, status=422, headers=_PRIVATE_HEADERS)
            if summary.get("complete_source") != ("manual" if complete else "manual_incomplete"):
                if _day_status(summary)["revision"] != payload["revision"]:
                    return web.json_response({"error": "День уже изменился. Проверь записи ещё раз."}, status=409,
                                             headers=_PRIVATE_HEADERS)
                store.mark_complete(stamp, f"app:coverage:{stamp}:{int(complete)}:{payload['request_id']}", complete=complete)
                question = store.get_state("evening:question")
                if isinstance(question, dict) and question.get("day") == stamp:
                    store.delete_state("evening:question")
        await notify_change(store)
        return web.json_response({"day": stamp, "complete": complete}, headers=_PRIVATE_HEADERS)

    async def delete_meal(request):
        selected = account(request)
        if selected is None:
            return expired()
        store, _ = selected
        payload = await mutation_payload(request)
        if isinstance(payload, web.Response):
            return payload
        if (set(payload) - {"meal_id", "request_id", "revision"} or type(payload.get("meal_id")) is not int
                or not 1 <= payload["meal_id"] <= 2**63 - 1 or ("revision" in payload and
                (not isinstance(payload["revision"], str) or not 1 <= len(payload["revision"]) <= 64))):
            return web.json_response({"error": "Укажи существующий приём пищи"}, status=422, headers=_PRIVATE_HEADERS)
        request_id = payload.get("request_id", secrets.token_hex(16))
        if not isinstance(request_id, str) or not re.fullmatch(r"[a-zA-Z0-9-]{16,64}", request_id):
            return web.json_response({"error": "Некорректный ID запроса"}, status=422, headers=_PRIVATE_HEADERS)
        with store.transaction():
            meal = store.get_meal(payload["meal_id"])
            if not meal:
                return web.json_response({"error": "Запись не найдена"}, status=404, headers=_PRIVATE_HEADERS)
            if not meal.get("deleted"):
                if "revision" in payload and meal["updated_at"] != payload["revision"]:
                    return web.json_response({"error": "Запись изменилась. Проверь её перед удалением."},
                                             status=409, headers=_PRIVATE_HEADERS)
                store.delete_meal(meal["id"], f"app:delete:{meal['id']}:{request_id}")
        await notify_change(store)
        return web.json_response({"deleted": meal["id"]}, headers=_PRIVATE_HEADERS)

    async def change_meal(request):
        selected = account(request)
        if selected is None:
            return expired()
        store, _ = selected
        payload = await mutation_payload(request)
        if isinstance(payload, web.Response):
            return payload
        adjusting = request.path.endswith("/portion")
        allowed = {"meal_id", "request_id"}
        if adjusting:
            amount_key = "volume_ml" if "volume_ml" in payload else "grams"
            allowed.update(("item_index", amount_key, "revision"))
        elif "revision" in payload:
            allowed.add("revision")
        request_id, meal_id = payload.get("request_id"), payload.get("meal_id")
        if (set(payload) != allowed or type(meal_id) is not int or not 1 <= meal_id <= 2**63 - 1
                or not isinstance(request_id, str) or not re.fullmatch(r"[a-zA-Z0-9-]{16,64}", request_id)):
            return web.json_response({"error": "Проверь данные приёма пищи"}, status=422, headers=_PRIVATE_HEADERS)
        try:
            revision = payload.get("revision")
            if "revision" in payload and (not isinstance(revision, str) or not 1 <= len(revision) <= 64):
                raise ValueError("Обнови дневник и попробуй снова")
            if adjusting:
                result = await asyncio.to_thread(store.revise_meal_portion, meal_id, f"app:portion:{meal_id}:{request_id}",
                                                 payload["item_index"], payload[amount_key], revision,
                                                 unit="мл" if amount_key == "volume_ml" else "г")
            else:
                zone = ZoneInfo(store.profile()["timezone"])
                today = datetime.now(zone).date().isoformat()
                result = await asyncio.to_thread(store.repeat_meal, meal_id, f"app:repeat:{meal_id}:{request_id}",
                                                 today, expected_revision=revision)
        except LookupError as error:
            return web.json_response({"error": str(error)}, status=404, headers=_PRIVATE_HEADERS)
        except MealRevisionConflict as error:
            return web.json_response({"error": str(error)}, status=409, headers=_PRIVATE_HEADERS)
        except ValueError as error:
            return web.json_response({"error": str(error)[:300]}, status=422, headers=_PRIVATE_HEADERS)
        await notify_change(store)
        return web.json_response({"meal_id": result["id"], "day": result["day"]}, headers=_PRIVATE_HEADERS)

    async def undo_agent(request):
        selected = account(request)
        if selected is None:
            return expired()
        store, _ = selected
        payload = await mutation_payload(request)
        if isinstance(payload, web.Response):
            return payload
        if set(payload) != {"event_key"}:
            return web.json_response({"error": "Укажи изменение нормы"}, status=422, headers=_PRIVATE_HEADERS)
        from foodbot.coaching import undo_agent_change
        try:
            result = undo_agent_change(store, payload["event_key"])
        except ValueError as error:
            return web.json_response({"error": str(error)[:300]}, status=422, headers=_PRIVATE_HEADERS)
        await notify_change(store)
        return web.json_response({"undone": True, "result": result}, headers=_PRIVATE_HEADERS)

    async def api(request):
        selected = account(request)
        if selected is None:
            return expired()
        store, _ = selected
        if list(request.query.items()) == [("weights", "all")]:
            history = await asyncio.to_thread(_weight_history, store)
            return web.json_response(history, headers=_PRIVATE_HEADERS)
        try:
            if set(request.query) - {"days", "end"} or any(len(request.query.getall(key)) > 1 for key in request.query):
                raise ValueError
            days = int(request.query.get("days", "30"))
            raw_end = request.query.get("end")
            end = date.fromisoformat(raw_end) if raw_end else None
            if raw_end and end.isoformat() != raw_end:
                raise ValueError
            data = await asyncio.to_thread(_analytics_snapshot, store, days, end)
        except (ValueError, OverflowError):
            return web.json_response({"error": "Выбери 7, 30 или 90 дней и дату в пределах прошедшего года"},
                                     status=400, headers=_PRIVATE_HEADERS)
        return web.json_response(data, headers=_PRIVATE_HEADERS)

    async def settings(request):
        selected = account(request)
        if selected is None:
            return expired()
        store, config = selected
        if request.query:
            return web.json_response({"error": "Параметры URL не поддерживаются"}, status=400, headers=_PRIVATE_HEADERS)
        if request.method == "GET":
            return web.json_response(get_app_settings(store, config), headers=_PRIVATE_HEADERS)
        payload = await mutation_payload(request)
        if isinstance(payload, web.Response):
            return payload
        try:
            updated = await asyncio.to_thread(update_app_settings, store, payload)
        except (ValueError, OverflowError) as error:
            return web.json_response({"error": str(error)[:300]}, status=422, headers=_PRIVATE_HEADERS)
        if set(payload) != {"theme"}:
            await notify_change(store, refresh_budget=False)
        return web.json_response(updated, headers=_PRIVATE_HEADERS)

    for prefix in ("", "/foodbot"):
        app.router.add_get(prefix + "/app", shell)
        app.router.add_get(prefix + "/app/{name:analytics\\.(?:js|css)}", asset)
        app.router.add_get(prefix + "/api/analytics", api)
        app.router.add_get(prefix + "/api/settings", settings)
        app.router.add_post(prefix + "/api/settings", settings)
        app.router.add_post(prefix + "/api/day/status", day_status)
        app.router.add_post(prefix + "/api/meals/delete", delete_meal)
        app.router.add_post(prefix + "/api/meals/repeat", change_meal)
        app.router.add_post(prefix + "/api/meals/portion", change_meal)
        app.router.add_post(prefix + "/api/agent/undo", undo_agent)
