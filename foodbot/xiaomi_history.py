from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from foodbot.xiaomi import XiaomiError

PROFILES_PATH = "/app/eco/scale/account/list"
HISTORY_PATH = "/app/eco/common/scale/getUserDataByPage"
# Wire fields: github.com/dolczykk/xiaomi-scale-mcp/tree/main/xiaomi-client/src/home


class HistoryError(XiaomiError):
    pass


def _identity(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)) or not 0 < len(str(value)) <= 200:
        raise HistoryError("Xiaomi вернул неверный идентификатор истории")
    return str(value)


def _number(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise HistoryError("Xiaomi вернул неверное значение измерения")
    try:
        result = float(value)
    except (ValueError, OverflowError):
        raise HistoryError("Xiaomi вернул неверное значение измерения") from None
    if not math.isfinite(result) or not low <= result <= high:
        raise HistoryError("Xiaomi вернул значение измерения вне диапазона")
    return result


def _utc(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise HistoryError("Истории нужен момент с часовым поясом")
    return value.astimezone(timezone.utc)


def _stamp(value):
    seconds = _number(value, 946684800, 4102444800000)
    if seconds >= 100000000000:
        seconds /= 1000
    if seconds > 4102444800:
        raise HistoryError("Xiaomi вернул неверное время измерения")
    try:
        return datetime.fromtimestamp(seconds, timezone.utc)
    except (ValueError, OverflowError, OSError):
        raise HistoryError("Xiaomi вернул неверное время измерения") from None


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


class XiaomiHistory:
    def __init__(self, pairing, *, timezone="Europe/Moscow"):
        self.pairing = pairing
        self.device = dict(pairing.history_device)
        self.zone = ZoneInfo(timezone)
        for field in ("uid", "did", "region", "model"):
            self.device[field] = _identity(self.device.get(field))

    async def profiles(self):
        response = await self.pairing._api(self.device["region"], PROFILES_PATH,
            {"uid": self.device["uid"], "deviceId": self.device["did"]}, model=self.device["model"])
        if not isinstance(response, list) or len(response) > 100:
            raise HistoryError("Xiaomi вернул неверный список профилей весов")
        profiles = []
        for row in response:
            if not isinstance(row, dict):
                raise HistoryError("Xiaomi вернул неверный профиль весов")
            if (_identity(row.get("uid")) != self.device["uid"]
                    or _identity(row.get("deviceId")) != self.device["did"]):
                continue
            identity = _identity(row.get("accountId"))
            if any(profile["id"] == identity for profile in profiles):
                raise HistoryError("Xiaomi вернул повторяющийся профиль весов")
            name, birth = row.get("name"), row.get("birth", "")
            if not isinstance(name, str) or not 0 < len(name) <= 200 or not isinstance(birth, str) or len(birth) > 80:
                raise HistoryError("Xiaomi вернул неверное описание профиля")
            profiles.append({"id": identity, "name": name, "birth": birth})
        return profiles

    def _record(self, row, profile_id):
        if not isinstance(row, dict):
            raise HistoryError("Xiaomi вернул неверную запись истории")
        data = row.get("data")
        if isinstance(data, str) and len(data) <= 65536:
            try:
                data = json.loads(data)
            except (ValueError, TypeError):
                raise HistoryError("Не удалось прочитать запись истории Xiaomi") from None
        if not isinstance(data, dict) or not isinstance(data.get("user"), dict):
            raise HistoryError("Xiaomi вернул запись без владельца")
        user = data["user"]
        if (_identity(row.get("accountId")) != profile_id or _identity(user.get("accountId")) != profile_id
                or _identity(row.get("did")) != self.device["did"]
                or _identity(row.get("uid")) != self.device["uid"]
                or _identity(user.get("uid")) != self.device["uid"]):
            raise HistoryError("Запись истории относится к другому профилю или весам")
        stamp = _stamp(data.get("time"))
        kg = _number(data.get("weight"), 20, 500)
        fat = data.get("bfp")
        if isinstance(fat, bool):
            raise HistoryError("Xiaomi вернул неверный процент жира")
        fat = None if fat is None or fat == "" or fat == 0 else _number(fat, 1, 75)
        identity = data.get("idx") or stamp.isoformat()
        external = "xiaomi-cloud:" + _digest([self.device["did"], profile_id, _identity(identity)])
        from foodbot.body_metrics import cloud_metrics
        return {"external_id": external, "time": stamp.isoformat(), "kg": kg,
                "metrics": cloud_metrics(data),
                "body_fat_pct": fat, "account_id": profile_id,
                "did": self.device["did"], "uid": self.device["uid"]}

    async def fetch(self, profile_id, *, since, until, page_size=100, max_pages=30):
        profile_id = _identity(profile_id)
        since, until = _utc(since), _utc(until)
        if since >= until or type(page_size) is not int or not 1 <= page_size <= 100:
            raise HistoryError("Неверный период или размер страницы истории")
        if type(max_pages) is not int or not 1 <= max_pages <= 100:
            raise HistoryError("Неверный предел страниц истории")
        cursor = int(until.timestamp() * 1000) + 1
        offset = int(until.astimezone(self.zone).utcoffset().total_seconds())
        records, rejected = {}, 0
        for _ in range(max_pages):
            response = await self.pairing._api(self.device["region"], HISTORY_PATH,
                {"model": self.device["model"], "uid": self.device["uid"], "did": self.device["did"],
                 "accountId": profile_id, "beginTime": cursor, "endTime": -offset, "pageSize": page_size},
                model=self.device["model"])
            if not isinstance(response, list) or len(response) > page_size:
                raise HistoryError("Xiaomi вернул неверную страницу истории")
            if not response:
                return {"records": list(records.values()), "rejected": rejected, "complete": not rejected}
            times = []
            for raw in response:
                try:
                    row = self._record(raw, profile_id)
                    stamp = datetime.fromisoformat(row["time"])
                    times.append(int(stamp.timestamp() * 1000))
                    if since <= stamp <= until:
                        records[row["external_id"]] = row
                except (HistoryError, TypeError, ValueError):
                    rejected += 1
            if not times:
                break
            oldest = min(times)
            if len(response) < page_size or oldest < int(since.timestamp() * 1000):
                return {"records": list(records.values()), "rejected": rejected, "complete": not rejected}
            if oldest >= cursor:
                break
            cursor = oldest
        return {"records": list(records.values()), "rejected": rejected, "complete": False}


def _existing_match(store, record, day):
    instant = datetime.fromisoformat(record["time"])
    second = int(instant.timestamp())
    matches = []
    for weight in store.weights_for_day(day):
        external = weight.get("external_id") or ""
        screenshot = external.startswith("xiaomi-screenshot:")
        if (weight["source"] != "xiaomi_s400"
                or not (screenshot or external.startswith("xiaomi-ble:") or weight.get("external_id") is None)):
            continue
        stamp = store.get_state("xiaomi_measurement_time:" + str(weight["id"]))
        try:
            previous = int(_utc(datetime.fromisoformat(stamp)).timestamp())
            same_time = previous // 60 == second // 60 if screenshot else previous == second
            if external.startswith("xiaomi-ble:"):
                linked = store.get_state(f"xiaomi_cloud_link:{weight['id']}")
                if linked and linked != record["external_id"]:
                    continue
                if not same_time and abs(previous - second) <= 12:
                    impedance = (record.get("metrics") or {}).get("impedance")
                    local = store.get_state(f"scale_metrics:{weight['id']}", {}).get("impedance")
                    same_time = (impedance is not None and local == impedance) or (
                        impedance is None and local is None and record.get("body_fat_pct") is None
                        and weight.get("body_fat_pct") is None and abs(previous - second) <= 5)
        except (ValueError, TypeError, OverflowError, OSError):
            continue
        fat = weight.get("body_fat_pct")
        if (same_time and abs(weight["kg"] - record["kg"]) < .005
                and (external.startswith("xiaomi-ble:") or fat is None or record["body_fat_pct"] is None
                     or abs(fat - record["body_fat_pct"]) < .05)):
            matches.append(weight)
    return matches[0] if len(matches) == 1 else None


def _archive_partial_readings(store, records, profile_id):
    complete, partial = [], []
    for record in records:
        meta = store.get_state("xiaomi_history_record:" + record["external_id"], {})
        if meta.get("profile_id") != profile_id or not meta.get("weight_id"):
            continue
        row = store.get_weight(meta["weight_id"])
        if not row:
            continue
        instant = datetime.fromisoformat(meta["time"]).timestamp()
        if record.get("body_fat_pct") is not None and row["body_fat_pct"] is not None:
            complete.append((instant, row, record.get("did")))
        elif (row["external_id"] == record["external_id"] and row["body_fat_pct"] is None
              and not store.get_state(f"scale_metrics:{row['id']}")
              and not set(store.get_state(f"cloud_metrics:{row['id']}", {})).difference({"bmi"})):
            partial.append((instant, row, record.get("did"), meta))
    for stamp, row, device, meta in partial:
        matches = {w["id"] for time, w, did in complete if device == did and w["day"] == row["day"]
                   and w["kg"] == row["kg"] and abs(time - stamp) <= 60}
        if len(matches) == 1:
            store.delete_external_weight(row["external_id"], f"xiaomi-partial:{row['id']}:{meta['revision']}",
                                         source="xiaomi_s400")
            store.set_state(f"xiaomi_partial_of:{row['id']}", matches.pop())


def import_records(store, records, *, profile_id, timezone="Europe/Moscow", received_day=None):
    profile_id = _identity(profile_id)
    zone = ZoneInfo(timezone)
    counts = {"imported": 0, "duplicates": 0, "merged": 0}
    with store.transaction():
        records = sorted(records, key=lambda row: row["time"])
        for record in records:
            if record["account_id"] != profile_id:
                raise HistoryError("Не выбран владелец записи истории")
            stamp = _utc(datetime.fromisoformat(record["time"]))
            kg = _number(record["kg"], 20, 500)
            fat = record.get("body_fat_pct")
            if fat is not None:
                fat = _number(fat, 1, 75)
            external = record["external_id"]
            if not isinstance(external, str) or not external.startswith("xiaomi-cloud:"):
                raise HistoryError("Неверный источник истории")
            day = stamp.astimezone(zone).date().isoformat()
            state_key = "xiaomi_history_record:" + external
            from foodbot.body_metrics import clean_metrics
            fields = clean_metrics(record.get("metrics", {}))
            digest = _digest({k: v for k, v in record.items() if k != "metrics"})
            previous = store.get_state(state_key, {})
            if previous.get("excluded") is True and previous.get("profile_id") == profile_id:
                continue
            previous_id = previous.get("weight_id")
            known = store.get_weight(previous_id) if type(previous_id) is int and previous_id > 0 else None
            restored = (known is None and previous_id and store.get_state(f"xiaomi_partial_of:{previous_id}")
                        and (fat is not None or set(fields).difference({"bmi"})))
            if not restored and previous.get("digest") == digest and (not known or (
                    known["kg"] == kg and known["day"] == day and (fat is None or known["body_fat_pct"] == fat))):
                if known and fields and store.get_state(f"cloud_metrics:{known['id']}") != fields:
                    store.set_state(f"cloud_metrics:{known['id']}", fields)
                if known and fat is not None and not store.get_state(f"cloud_fat:{known['id']}"):
                    store.set_state(f"cloud_fat:{known['id']}", True)
                counts["duplicates"] += 1
                continue
            match = _existing_match(store, record, day) if not previous else None
            external_id = previous.get("external_id") or (match.get("external_id") if match else None) or external
            if match and fat is None:
                fat = match.get("body_fat_pct")
            elif known and fat is None:
                fat = known.get("body_fat_pct")
            revision = previous.get("revision", 0) + 1
            row = store.upsert_weight("xiaomi-history:" + _digest([external, digest, revision]), external_id,
                day, kg, source="xiaomi_s400", body_fat_pct=fat, **({"match_id": match["id"]} if match else {}))
            store.set_state("xiaomi_measurement_time:" + str(row["id"]), stamp.isoformat())
            if previous_id and store.get_state(f"xiaomi_partial_of:{previous_id}"):
                store.delete_state(f"xiaomi_partial_of:{previous_id}")
            if external_id.startswith("xiaomi-ble:"):
                store.set_state(f"xiaomi_cloud_link:{row['id']}", external)
            if fields:
                store.set_state(f"cloud_metrics:{row['id']}", fields)
            elif known:
                store.delete_state(f"cloud_metrics:{row['id']}")
            if record.get("body_fat_pct") is not None:
                store.set_state("cloud_fat:" + str(row["id"]), True)
            metadata = {"revision": revision, "digest": digest, "weight_id": row["id"], "external_id": external_id,
                        "time": stamp.isoformat(), "profile_id": profile_id}
            if first_seen := previous.get("received_day") or (received_day if not previous and not match else None):
                metadata["received_day"] = first_seen
            store.set_state(state_key, metadata)
            counts["merged" if match else "imported"] += 1
        _archive_partial_readings(store, records, profile_id)
    return counts
