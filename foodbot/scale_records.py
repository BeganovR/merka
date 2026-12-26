from __future__ import annotations

import json
from datetime import datetime


def migrate_measurement_times(store):
    with store.transaction():
        if store.get_state("xiaomi_measurement_times_migrated"):
            return
        for event in store._db.execute("SELECT event_key,result FROM events WHERE event_key LIKE 'scale:%' AND undone=0"):
            result = json.loads(event["result"])
            if not isinstance(result, dict) or not result.get("id"):
                continue
            snapshot = store.get_state("ingest:" + event["event_key"])
            if not snapshot or not snapshot.get("time"):
                continue
            key = "xiaomi_measurement_time:" + str(result["id"])
            if not store.get_state(key):
                store.set_state(key, snapshot["time"])
        store.set_state("xiaomi_measurement_times_migrated", True)


def record_ble_weight(store, event_key, day, kg, body_fat_pct, measured_at, metrics=None):
    with store.transaction():
        candidates = []
        for row in store.weights_for_day(day):
            if (row["source"] != "xiaomi_s400"
                    or abs(row["kg"] - kg) > .005):
                continue
            stamp = store.get_state("xiaomi_measurement_time:" + str(row["id"]))
            if not stamp:
                continue
            external = row.get("external_id") or ""
            previous = datetime.fromisoformat(stamp).timestamp()
            current = datetime.fromisoformat(measured_at).timestamp()
            if external.startswith("xiaomi-ble:"):
                if row["body_fat_pct"] is not None or body_fat_pct is None or not 0 <= current - previous <= 2:
                    continue
            elif external.startswith("xiaomi-cloud:") and int(previous) != int(current):
                impedance = (metrics or {}).get("impedance")
                cloud = store.get_state(f"cloud_metrics:{row['id']}", {}).get("impedance")
                drift = abs(int(previous) - int(current))
                if drift > 12 or store.get_state(f"scale_metrics:{row['id']}"):
                    continue
                if not ((impedance is not None and impedance == cloud) or
                        (drift <= 5 and impedance is None and cloud is None and body_fat_pct is None
                         and row.get("body_fat_pct") is None)):
                    continue
            elif not external.startswith(("xiaomi-cloud:", "xiaomi-screenshot:")) or int(previous) != int(current):
                continue
            if (not external.startswith("xiaomi-cloud:") and row["body_fat_pct"] is not None
                    and body_fat_pct is not None and abs(row["body_fat_pct"] - body_fat_pct) > .05):
                continue
            candidates.append(row)
        match = candidates[0] if len(candidates) == 1 else None
        external = match["external_id"] if match else "xiaomi-ble:" + event_key
        fat = body_fat_pct if body_fat_pct is not None else (match or {}).get("body_fat_pct")
        if match and external.startswith("xiaomi-cloud:") and match.get("body_fat_pct") is not None:
            fat = match["body_fat_pct"]
        result = store.upsert_weight(event_key, external, day, kg, source="xiaomi_s400", body_fat_pct=fat)
        key = "xiaomi_measurement_time:" + str(result["id"])
        if not store.get_state(key):
            store.set_state(key, measured_at)
        if metrics:
            metric_key = "scale_metrics:" + str(result["id"])
            store.set_state(metric_key, {**store.get_state(metric_key, {}), **metrics})
        return result
