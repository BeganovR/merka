from __future__ import annotations

import json
from datetime import datetime

_ACK = "xiaomi_cloud:receipt_ack"


def _same_measurement(receipt, candidate, impedance):
    if abs(receipt["kg"] - candidate["kg"]) >= .005:
        return False
    drift = abs(int(datetime.fromisoformat(receipt["time"]).timestamp()) -
                int(datetime.fromisoformat(candidate["time"]).timestamp()))
    if impedance is not None and candidate.get("metrics", {}).get("impedance") is not None:
        return drift <= 12 and impedance == candidate["metrics"]["impedance"]
    fat, other_fat = receipt["body_fat_pct"], candidate.get("body_fat_pct")
    if fat is not None and other_fat is not None and abs(fat - other_fat) >= .05:
        return False
    return drift == 0


def _unread(store, day):
    profile_id = store.get_state("xiaomi_cloud:selected", {}).get("id")
    if profile_id is None:
        return []
    ack = store.get_state(_ACK, {})
    if ack.get("day") != day:
        ack = {}
    cursor = (ack.get("time", ""), ack.get("id", 0))
    seen = set(ack.get("seen", []))
    rows = store._db.execute("""
        SELECT w.id,w.kg,w.body_fat_pct,json_extract(s.value,'$.time') AS time,w.day
        FROM weights w JOIN state s ON s.key='xiaomi_history_record:' || w.external_id
        WHERE w.day=?
          AND w.active=1 AND w.source='xiaomi_s400'
          AND w.external_id GLOB 'xiaomi-cloud:*'
          AND json_extract(s.value,'$.weight_id')=w.id
          AND json_extract(s.value,'$.profile_id')=?
        ORDER BY time DESC,w.id DESC
    """, (day, str(profile_id))).fetchall()
    receipts = [{key: row[key] for key in ("id", "kg", "body_fat_pct", "time")}
                for row in rows if row["id"] not in seen and (row["time"], row["id"]) > cursor]
    if not receipts:
        return []
    candidates = [json.loads(row[0]) for row in store._db.execute("""
        SELECT value FROM state WHERE key GLOB 'scale_candidate:*'
          AND json_extract(value,'$.day') BETWEEN ? AND ?
          AND json_extract(value,'$.status') IN ('pending','accepted')
    """, (min(row["day"] for row in rows), day))]
    result = []
    for receipt in receipts:
        impedance = store.get_state(f"cloud_metrics:{receipt['id']}", {}).get("impedance")
        if not any(_same_measurement(receipt, candidate, impedance) for candidate in candidates):
            result.append(receipt)
    return result


def pending_cloud_receipt(store, today_iso):
    with store._lock:
        return next(iter(_unread(store, today_iso)), None)


def dismiss_cloud_receipt(store, weight_id, today_iso):
    with store.transaction():
        unread = _unread(store, today_iso)
        receipt = next((row for row in unread if row["id"] == weight_id), None)
        if receipt is None:
            return False
        ack = store.get_state(_ACK, {})
        seen = set(ack.get("seen", [])) if ack.get("day") == today_iso else set()
        seen.update(row["id"] for row in unread if (row["time"], row["id"]) <= (receipt["time"], weight_id))
        cursor = max((ack.get("time", ""), ack.get("id", 0)) if ack.get("day") == today_iso else ("", 0),
                     (receipt["time"], weight_id))
        store.set_state(_ACK, {"day": today_iso, "time": cursor[0], "id": cursor[1], "seen": sorted(seen)})
        return True
