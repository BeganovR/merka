from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone

QUEUE = "scale_candidate_queue"


def _key(candidate_id):
    if not isinstance(candidate_id, str) or not re.fullmatch(r"[0-9a-f]{24}", candidate_id):
        raise ValueError("Неизвестное измерение")
    return "scale_candidate:" + candidate_id


def enqueue(store, event_key, measurement, day):
    candidate_id = hashlib.sha256(event_key.encode()).hexdigest()[:24]
    key = _key(candidate_id)
    with store.transaction():
        existing = store.get_state(key)
        if existing:
            return existing
        candidate = {"id": candidate_id, "event_key": event_key, "time": measurement["time"],
                     "day": day, "kg": measurement["kg"], "status": "pending"}
        if measurement.get("metrics"):
            candidate["metrics"] = measurement["metrics"]
        if measurement.get("body_fat_pct") is not None:
            candidate["body_fat_pct"] = measurement["body_fat_pct"]
        store.set_state(key, candidate)
        queue = store.get_state(QUEUE, [])
        if candidate_id not in queue:
            store.set_state(QUEUE, [*queue, candidate_id])
        return candidate


def pending(store, now=None):
    now = now or datetime.now(timezone.utc)
    result = []
    with store.transaction():
        for candidate_id in store.get_state(QUEUE, []):
            candidate = store.get_state(_key(candidate_id))
            if not candidate or candidate["status"] != "pending":
                continue
            if not candidate.get("assigned_to") and datetime.fromisoformat(candidate["time"]) < now - timedelta(hours=24):
                candidate["status"] = "expired"
                store.set_state(_key(candidate_id), candidate)
                if candidate.get("message_id"):
                    from foodbot.chat_ui import ChatCleanup
                    ChatCleanup(store, 0).track(candidate["message_id"], seconds=0, kind="scale_weight")
            else:
                result.append(candidate)
        store.set_state(QUEUE, [candidate["id"] for candidate in result])
    return result


def mark_message(store, candidate_id, message_id):
    key = _key(candidate_id)
    with store.transaction():
        candidate = store.get_state(key)
        if candidate and candidate["status"] == "pending":
            candidate["message_id"] = message_id
            store.set_state(key, candidate)


def resolve(store, candidate_id, accept, *, recipient_id=None, recipients=(), weight_store=None, day=None):
    if not isinstance(accept, bool):
        raise ValueError("Некорректное подтверждение")
    key = _key(candidate_id)
    with store.transaction():
        candidate = store.get_state(key)
        if not candidate:
            raise ValueError("Измерение не найдено")
        if candidate["status"] != "pending":
            return candidate
        assigned = candidate.get("assigned_to")
        if assigned is not None and (assigned != recipient_id or not accept):
            return candidate
        if assigned is None and datetime.fromisoformat(candidate["time"]) < datetime.now(timezone.utc) - timedelta(hours=24):
            candidate["status"] = "expired"
        elif not accept and recipient_id is not None:
            declined = set(candidate.get("declined_by", ()))
            declined.add(recipient_id)
            candidate["declined_by"] = sorted(declined)
            if declined.issuperset(recipients):
                candidate["status"] = "rejected"
        elif accept and recipient_id is not None:
            if recipient_id in candidate.get("declined_by", ()):
                return candidate
            if assigned is None:
                candidate["assigned_to"] = recipient_id
                candidate["assigned_day"] = day or candidate["day"]
        elif accept:
            from foodbot.scale_records import record_ble_weight
            record_ble_weight(store, candidate["event_key"], candidate["day"], candidate["kg"],
                              candidate.get("body_fat_pct"), candidate["time"], candidate.get("metrics"))
            candidate["status"] = "accepted"
        else:
            candidate["status"] = "rejected"
        store.set_state(key, candidate)
        if candidate["status"] != "pending":
            store.set_state(QUEUE, [value for value in store.get_state(QUEUE, []) if value != candidate_id])
    if accept and recipient_id is not None and candidate.get("assigned_to") == recipient_id and candidate["status"] == "pending":
        # Persist the assignee first so a restart can retry the same write, in the same diary.
        from foodbot.scale_records import record_ble_weight
        same_profile = weight_store is store
        metrics = candidate.get("metrics", {})
        if not same_profile:
            metrics = {k: v for k, v in metrics.items() if k in {"impedance", "heartRate"}}
        record_ble_weight(weight_store, candidate["event_key"], candidate["assigned_day"], candidate["kg"],
                          candidate.get("body_fat_pct") if same_profile else None, candidate["time"], metrics)
        with store.transaction():
            candidate["status"] = "accepted"
            store.set_state(key, candidate)
            store.set_state(QUEUE, [value for value in store.get_state(QUEUE, []) if value != candidate_id])
    return candidate
