from __future__ import annotations

import hashlib
import heapq
import hmac
import json
import math
import re
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiohttp import web

from foodbot.readiness import readiness_snapshot
from foodbot.wakeup import AlarmConflict, ingest_alarm

MAX_BODY = 2 * 1024 * 1024
MAX_RECORDS = 10000
ROOT_METADATA = {"timestamp", "app_version", "timezone"}
HEALTH_TYPES = {
    "steps", "sleep", "heart_rate", "heart_rate_variability", "distance", "active_calories",
    "total_calories", "weight", "height", "blood_pressure", "blood_glucose", "oxygen_saturation",
    "body_temperature", "skin_temperature", "respiratory_rate", "resting_heart_rate", "exercise",
    "hydration", "nutrition", "basal_metabolic_rate", "body_fat", "lean_body_mass", "vo2_max",
    "bone_mass", "menstruation_flow", "menstruation_period", "intermenstrual_bleeding", "ovulation_test",
    "cervical_mucus", "sexual_activity", "basal_body_temperature", "mindfulness", "deleted",
}


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def _number(value, name: str, minimum: float, maximum: float, *, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or (isinstance(value, float) and not math.isfinite(value)):
        raise ValueError(f"{name}: требуется конечное число")
    if not minimum <= value <= maximum or (integer and int(value) != value):
        raise ValueError(f"{name}: значение вне допустимого диапазона")
    return int(value) if integer else float(value)


def _string(value, name: str, maximum=200) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{name}: требуется непустая строка")
    return value


def _instant(value, name: str, *, now=None) -> datetime:
    raw = _string(value, name, 80)
    try:
        result = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name}: нужна дата ISO 8601 с часовым поясом") from exc
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError(f"{name}: нужен часовой пояс")
    result = result.astimezone(timezone.utc)
    if result.year < 2000 or result > (now or datetime.now(timezone.utc)) + timedelta(minutes=10):
        raise ValueError(f"{name}: дата вне допустимого диапазона")
    return result


def _assert_finite(value, depth=0):
    if depth > 30:
        raise ValueError("Слишком глубокая структура JSON")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("JSON содержит неконечное число")
    if isinstance(value, dict):
        for item in value.values():
            _assert_finite(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _assert_finite(item, depth + 1)


def _metadata(record) -> dict:
    value = record.get("metadata", {})
    if not isinstance(value, dict):
        raise ValueError("metadata должна быть объектом")
    if "id" in value:
        _string(value["id"], "metadata.id", 400)
    if "last_modified_time" in value:
        _instant(value["last_modified_time"], "metadata.last_modified_time")
    return value


def _daily(record, generated: datetime, zone: ZoneInfo) -> tuple[str, bool]:
    if not isinstance(record, dict):
        raise ValueError("Запись активности должна быть объектом")
    start = _instant(record.get("start_time"), "start_time")
    end = _instant(record.get("end_time"), "end_time", now=generated + timedelta(days=1))
    local_start, local_end = start.astimezone(zone), end.astimezone(zone)
    if start >= end:
        raise ValueError("start_time должен предшествовать end_time")
    if end > generated + timedelta(minutes=1):
        raise ValueError("Интервал активности заканчивается позже времени синхронизации")
    midnight = datetime.combine(local_start.date(), time.min, zone)
    next_midnight = datetime.combine(local_start.date() + timedelta(days=1), time.min, zone)
    if local_start != midnight:
        raise ValueError("Для шагов и активных калорий выбери Daily: интервал должен начинаться в полночь")
    full = local_end == next_midnight
    current = local_start.date() == generated.astimezone(zone).date()
    day_to_date = current and end <= generated + timedelta(minutes=1) and abs((generated - end).total_seconds()) <= 300
    if not full and not day_to_date:
        raise ValueError("Для шагов и активных калорий выбери Daily, а не Full или интервальные записи")
    if local_start.date() > generated.astimezone(zone).date():
        raise ValueError("Активность не может относиться к будущему дню")
    return local_start.date().isoformat(), full


def _parse_health(payload: dict, zone: ZoneInfo) -> dict:
    if not isinstance(payload, dict) or set(payload) - ROOT_METADATA - HEALTH_TYPES:
        raise ValueError("Неподдерживаемая структура HC Webhook JSON")
    _assert_finite(payload)
    generated = _instant(payload.get("timestamp"), "timestamp")
    if "timezone" in payload:
        try:
            ZoneInfo(_string(payload["timezone"], "timezone", 100))
        except ZoneInfoNotFoundError as exc:
            raise ValueError("Неизвестный часовой пояс") from exc
    if "app_version" in payload:
        _string(payload["app_version"], "app_version", 100)
    count = 0
    for key in set(payload) - ROOT_METADATA:
        if not isinstance(payload[key], list):
            raise ValueError(f"{key}: требуется массив")
        count += len(payload[key])
        if any(not isinstance(record, dict) for record in payload[key]):
            raise ValueError(f"{key}: записи должны быть объектами")
    if count > MAX_RECORDS:
        raise ValueError("Не больше 10000 записей за один запрос")
    daily, partial = {}, []
    for name, field, target, maximum, integer in (
        ("steps", "count", "steps", 150000, True),
        ("active_calories", "calories", "active_kcal", 20000, False),
    ):
        seen = set()
        records = payload.get(name, [])
        oldest = min((_instant(r.get("start_time"), "start_time") for r in records), default=None)
        partial_for_type = []
        for record in records:
            if _metadata(record):
                raise ValueError(f"{name}: выбери Daily; сырые записи с metadata не поддерживаются")
            value = _number(record.get(field), field, 0, maximum, integer=integer)
            start = _instant(record.get("start_time"), "start_time")
            end = _instant(record.get("end_time"), "end_time", now=generated + timedelta(days=1))
            local = start.astimezone(zone)
            boundary = datetime.combine(local.date() + timedelta(days=1), time.min, zone)
            if (start == oldest and local.time().replace(tzinfo=None) != time.min
                    and local.date() < generated.astimezone(zone).date() and end == boundary):
                partial_for_type.append({"day": local.date().isoformat(), "metric": target})
                continue
            day, _ = _daily(record, generated, zone)
            if day in seen:
                raise ValueError(f"{name}: несколько перекрывающихся записей дня; выбери Daily")
            seen.add(day)
            daily.setdefault(day, {})[target] = value
        if partial_for_type and not seen:
            raise ValueError(f"{name}: получен только неполный интервал; выбери Daily и синхронизируй полный день")
        partial.extend(partial_for_type)
    weights, weight_ids = [], set()
    for record in payload.get("weight", []):
        stamp = _instant(record.get("time"), "weight.time", now=generated)
        metadata = _metadata(record)
        identity = metadata.get("id") or _digest({"time": stamp.isoformat(), "origin": metadata.get("data_origin", "")})
        if identity in weight_ids:
            raise ValueError("Повтор metadata.id у измерений веса")
        weight_ids.add(identity)
        weights.append({"id": identity, "day": stamp.astimezone(zone).date().isoformat(),
                        "kg": _number(record.get("kilograms"), "kilograms", 20, 500),
                        "time": stamp.isoformat(), "modified": _instant(
                            metadata.get("last_modified_time", generated.isoformat()), "weight.modified", now=generated
                        ).isoformat()})
    exercises, exercise_ids = [], set()
    for record in payload.get("exercise", []):
        start = _instant(record.get("start_time"), "exercise.start_time", now=generated)
        end = _instant(record.get("end_time"), "exercise.end_time", now=generated)
        if end <= start or end - start > timedelta(days=1):
            raise ValueError("Тренировка должна длиться от 1 секунды до суток")
        duration = _number(record.get("duration_seconds"), "duration_seconds", 1, 86400, integer=True)
        if duration > (end - start).total_seconds() + 1:
            raise ValueError("Длительность тренировки превышает её интервал")
        kind = _string(record.get("type"), "exercise.type", 150)
        metadata = _metadata(record)
        identity = metadata.get("id") or _digest({"start": start.isoformat(), "end": end.isoformat(), "type": kind})
        if identity in exercise_ids:
            raise ValueError("Повтор metadata.id у тренировок")
        exercise_ids.add(identity)
        exercises.append({"id": identity, "start": start.isoformat(), "end": end.isoformat(),
                          "seconds": duration, "type": kind,
                          "modified": _instant(metadata.get("last_modified_time", generated.isoformat()),
                                               "exercise.modified", now=generated).isoformat()})
    deletions = []
    for record in payload.get("deleted", []):
        kind = _string(record.get("type"), "deleted.type", 100)
        if kind not in HEALTH_TYPES - {"deleted"}:
            raise ValueError("Неизвестный тип удалённой записи")
        deletions.append({"type": kind, "id": _string(record.get("id"), "deleted.id", 400)})
    return {"generated": generated.isoformat(), "daily": daily, "partial": partial, "weights": weights,
            "exercises": exercises, "deleted": deletions}


def _exercise_minutes(records: dict, zone: ZoneInfo) -> dict[str, float]:
    intervals: dict[str, list[tuple[float, float, float]]] = {}
    for record in records.values():
        start = datetime.fromisoformat(record["start"])
        end = datetime.fromisoformat(record["end"])
        ratio = record["seconds"] / (end - start).total_seconds()
        cursor = start
        while cursor < end:
            local = cursor.astimezone(zone)
            boundary = datetime.combine(local.date() + timedelta(days=1), time.min, zone).astimezone(timezone.utc)
            stop = min(boundary, end)
            intervals.setdefault(local.date().isoformat(), []).append((cursor.timestamp(), stop.timestamp(), ratio))
            cursor = stop
    result = {}
    for day, spans in intervals.items():
        events = sorted((point, kind, index, ratio) for index, (start, end, ratio) in enumerate(spans)
                        for point, kind in ((start, 1), (end, 0)))
        active, heap = set(), []
        previous, seconds = events[0][0], 0
        for point, kind, index, ratio in events:
            while heap and heap[0][1] not in active:
                heapq.heappop(heap)
            seconds += (point - previous) * (-heap[0][0] if heap else 0)
            if kind:
                active.add(index)
                heapq.heappush(heap, (-ratio, index))
            else:
                active.discard(index)
            previous = point
        result[day] = min(1440, seconds / 60)
    return result


def _apply_health(store, parsed: dict, zone: ZoneInfo) -> dict:
    generated = parsed["generated"]
    stamp = datetime.fromisoformat(generated)
    imported, skipped, warnings = 0, 0, []
    if parsed["partial"]:
        skipped += len(parsed["partial"])
        warnings.append("Старейший неполный день пропущен; его дневной итог не изменён")
        store.set_state("import_health_stale", {"timestamp": generated, "reason": "partial_day",
                                               "records": parsed["partial"]})
    for day, values in parsed["daily"].items():
        updates = {}
        for metric, value in values.items():
            key = f"ingest:health:{day}:{metric}"
            latest = store.get_state(key)
            if latest and datetime.fromisoformat(latest["timestamp"]) == stamp and latest["value"] != value:
                raise ValueError("Одинаковая версия синхронизации содержит разные дневные значения")
            if latest and datetime.fromisoformat(latest["timestamp"]) >= stamp:
                skipped += 1
                continue
            updates[metric] = value
        if updates:
            event = "hc:daily:" + _digest({"day": day, "timestamp": generated, "values": updates})
            store.add_activity(event, day, source="health_connect", **updates)
            for metric, value in updates.items():
                store.set_state(f"ingest:health:{day}:{metric}", {"timestamp": generated, "value": value})
            imported += 1
    for record in parsed["weights"]:
        key = "ingest:health:weight:" + _digest(record["id"])
        latest = store.get_state(key)
        if latest and datetime.fromisoformat(latest["modified"]) >= datetime.fromisoformat(record["modified"]):
            skipped += 1
            continue
        store.upsert_weight("hc:weight:" + _digest(record), record["id"], record["day"], record["kg"],
                            source="health_connect")
        store.set_state(key, record)
        imported += 1
    exercises = store.get_state("ingest:health:exercises", {})
    tombstones = store.get_state("ingest:health:exercise_tombstones", {})
    before_minutes = _exercise_minutes(exercises, zone)
    changed = False
    for record in parsed["exercises"]:
        key = _digest(record["id"])
        if key in tombstones and datetime.fromisoformat(tombstones[key]) >= datetime.fromisoformat(record["modified"]):
            skipped += 1
            continue
        latest = exercises.get(key)
        if latest and datetime.fromisoformat(latest["modified"]) >= datetime.fromisoformat(record["modified"]):
            skipped += 1
            continue
        exercises[key] = record
        changed = True
        imported += 1
    for deletion in parsed["deleted"]:
        if deletion["type"] == "exercise":
            key = _digest(deletion["id"])
            if key in tombstones and datetime.fromisoformat(tombstones[key]) >= stamp:
                skipped += 1
                continue
            latest = exercises.get(key)
            if not latest or datetime.fromisoformat(latest["modified"]) <= stamp:
                changed = exercises.pop(key, None) is not None or changed
                tombstones[key] = generated
        elif deletion["type"] == "weight":
            key = "ingest:health:weight:" + _digest(deletion["id"])
            latest = store.get_state(key)
            if not latest or datetime.fromisoformat(latest["modified"]) <= stamp:
                store.delete_external_weight(deletion["id"], "hc:weight:delete:" + _digest({"record": deletion, "timestamp": generated}),
                                             source="health_connect")
                store.set_state(key, {"modified": generated, "deleted": True})
        else:
            store.set_state("import_health_stale", {"timestamp": generated, "reason": "deleted_records"})
            warnings.append("В Health Connect удалены записи; перечитай затронутый период целиком, чтобы обновить дневные итоги")
    if changed:
        after_minutes = _exercise_minutes(exercises, zone)
        for day in sorted(before_minutes.keys() | after_minutes.keys()):
            minutes = after_minutes.get(day, 0)
            if before_minutes.get(day) == minutes:
                continue
            store.add_activity("hc:exercise:" + _digest({"day": day, "timestamp": generated, "minutes": minutes}),
                               day, minutes=minutes, source="health_connect")
        store.set_state("ingest:health:exercises", exercises)
    store.set_state("ingest:health:exercise_tombstones", tombstones)
    latest_success = store.get_state("ingest:health:last_success")
    if not latest_success or datetime.fromisoformat(latest_success) < stamp:
        store.set_state("ingest:health:last_success", generated)
    return {"status": "ok", "imported": imported, "skipped": skipped, "warnings": list(dict.fromkeys(warnings))}


def create_ingest_app(config, store, *, user_lookup=None, ingest_lookup=None,
                      worker_running=None) -> web.Application:
    zone = ZoneInfo(config.timezone)
    token = config.ingest_token
    phone_paths = {prefix + path for prefix in ("", "/foodbot") for path in ("/ingest/health", "/ingest/alarm", "/ingest/widget")}

    @web.middleware
    async def auth(request: web.Request, handler):
        from foodbot.analytics import ANALYTICS_PATHS
        if request.path in ANALYTICS_PATHS:
            return await handler(request)
        if request.path in {"/healthz", "/foodbot/healthz"}:
            return await handler(request)
        values = request.headers.getall("Authorization", [])
        if len(values) != 1 or not values[0].startswith("Bearer "):
            return web.json_response({"error": "Требуется авторизация"}, status=401)
        supplied = values[0][7:]
        if token and hmac.compare_digest(supplied.encode(), token.encode()):
            request["ingest_account"] = (store, zone)
        elif ingest_lookup and supplied and request.method == "POST" and request.path in phone_paths:
            member = ingest_lookup(supplied)
            if (member is not None and member.config.owner_id != config.owner_id
                    and member.config.ingest_token
                    and hmac.compare_digest(supplied.encode(), member.config.ingest_token.encode())):
                request["ingest_account"] = (member.store, ZoneInfo(member.config.timezone))
        if "ingest_account" not in request:
            return web.json_response({"error": "Требуется авторизация"}, status=401)
        try:
            return await handler(request)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=422)

    async def body(request):
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="Нужен application/json")
        raw = await request.read()
        try:
            value = json.loads(raw, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("Некорректное число JSON")))
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            raise ValueError("Не удалось разобрать JSON") from exc
        if not isinstance(value, dict):
            raise ValueError("Корень JSON должен быть объектом")
        _assert_finite(value)
        return value

    async def health(request):
        store, zone = request["ingest_account"]
        parsed = _parse_health(await body(request), zone)
        with store.transaction():
            result = _apply_health(store, parsed, zone)
        return web.json_response(result)

    async def scale(request):
        payload = await body(request)
        allowed = {"event_id", "timestamp", "weight", "body_fat_pct", "mac", "user", "metrics"}
        if set(payload) - allowed:
            raise ValueError("Неподдерживаемые поля измерения весов")
        if not config.scale_mac:
            return web.json_response({"error": "Сначала настрой MAC личных весов"}, status=409)
        mac = _string(payload.get("mac"), "mac", 17).upper()
        if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", mac) or mac != config.scale_mac.upper():
            return web.json_response({"error": "Измерение других весов отклонено"}, status=403)
        event_id = _string(payload.get("event_id"), "event_id", 400)
        stamp = _instant(payload.get("timestamp"), "timestamp")
        kg = _number(payload.get("weight"), "weight", 20, 500)
        fat = _number(payload["body_fat_pct"], "body_fat_pct", 1, 75) if "body_fat_pct" in payload else None
        if _string(payload.get("user"), "user", 100) != str(config.owner_id):
            return web.json_response({"error": "Измерение другого пользователя отклонено"}, status=403)
        event_key = "scale:" + _digest({"mac": mac, "id": event_id})
        snapshot_key = "ingest:" + event_key
        existing = store.get_state(snapshot_key)
        measurement = {"time": stamp.isoformat(), "kg": kg}
        if fat is not None:
            measurement["body_fat_pct"] = fat
        if "metrics" in payload:
            from foodbot.body_metrics import clean_metrics
            extra = payload["metrics"]
            if not isinstance(extra, dict) or len(clean_metrics(extra)) != len(extra):
                raise ValueError("Некорректные показатели весов")
            if extra:
                measurement["metrics"] = extra
        if existing and "metrics" not in existing:
            measurement.pop("metrics", None)
        if existing and existing != measurement:
            return web.json_response({"error": "event_id уже использован другим измерением"}, status=409)
        with store.transaction():
            day = stamp.astimezone(zone).date().isoformat()
            if config.scale_require_confirmation:
                if not existing:
                    from foodbot.scale_candidates import enqueue
                    enqueue(store, event_key, measurement, day)
            else:
                from foodbot.scale_records import record_ble_weight
                record_ble_weight(store, event_key, day, kg, fat, stamp.isoformat(), measurement.get("metrics"))
            store.set_state(snapshot_key, measurement)
            store.set_state("ingest:scale:last_success", stamp.isoformat())
        return web.json_response({"status": "pending_confirmation" if config.scale_require_confirmation else "ok", "duplicate": bool(existing),
                                  "note": "Процент жира сохраняется как измерение весов; дневная цель не увеличивается от активности"})

    async def healthz(request):
        return web.json_response({"status": "ok"})

    async def readyz(request):
        result = readiness_snapshot(store, worker_running=worker_running() if worker_running else None)
        return web.json_response(result, status=200 if result["status"] == "ready" else 503,
                                 headers={"Cache-Control": "no-store"})

    async def widget(request):
        account, account_zone = request["ingest_account"]
        now = datetime.now(account_zone)
        day = now.date().isoformat()
        summary = account.day_summary(day)
        profile = summary["profile"]
        keys = ("kcal", "protein", "fat", "carbs")
        from foodbot.walking import tracker

        walk = tracker(account, now) if request.headers.get("X-Foodbot-Walk") == "1" else None
        return web.json_response({
            **({"walk": walk} if walk else {}),
            "day": day, "timezone": account_zone.key, "time": now.strftime("%H:%M"),
            "used": [round(summary["totals"][k]) for k in keys],
            "goal": [round(profile[k]) for k in ("target_kcal", "protein_g", "fat_g", "carbs_g")],
            "partial": [k in summary.get("unknown_macros", ()) for k in keys],
        }, headers={"Cache-Control": "private, no-store"})

    async def alarm(request):
        store, _ = request["ingest_account"]
        try:
            result = ingest_alarm(store, await body(request))
        except AlarmConflict as exc:
            return web.json_response({"error": str(exc)}, status=409)
        return web.json_response(result)

    app = web.Application(client_max_size=MAX_BODY, middlewares=[auth])
    from foodbot.analytics import setup_analytics_routes
    setup_analytics_routes(app, store, config, user_lookup=user_lookup)
    for prefix in ("", "/foodbot"):
        app.router.add_get(prefix + "/healthz", healthz)
        app.router.add_get(prefix + "/readyz", readyz)
        app.router.add_post(prefix + "/ingest/health", health)
        app.router.add_post(prefix + "/ingest/scale", scale)
        app.router.add_post(prefix + "/ingest/alarm", alarm)
        app.router.add_post(prefix + "/ingest/widget", widget)
    return app


async def start_ingest(config, store, *, user_lookup=None, ingest_lookup=None,
                       worker_running=None) -> web.AppRunner | None:
    if not config.ingest_token:
        return None
    app = create_ingest_app(config, store, user_lookup=user_lookup, ingest_lookup=ingest_lookup,
                            worker_running=worker_running)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, config.ingest_host, config.ingest_port).start()
    except BaseException:
        await runner.cleanup()
        raise
    return runner
