from datetime import UTC, datetime

from foodbot.retries import RetryQueue
from foodbot.safekeeping import backup_health, resources

_FAILURE_WINDOW = 900
_QUEUE_GRACE = 30
_STAGE_ERRORS = {
    "transcription": frozenset({"transcription", "media_or_transcription"}),
    "model": frozenset({"provider_unavailable", "model_response_invalid"}),
    "telegram_delivery": frozenset({"telegram_delivery", "media_download"}),
}
_SYNC_KEYS = {
    "health_connect": "ingest:health:last_success",
    "xiaomi_ble": "ingest:scale:last_success",
    "xiaomi_cloud": "xiaomi_cloud:last_success",
    "alarm": "ingest:alarm:last_success",
}


def record_pipeline_success(store, stage):
    store.set_state(f"ops:{stage}:last_success", datetime.now(UTC).isoformat())


def _timestamp(value):
    if not isinstance(value, str) or len(value) > 80:
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp.astimezone(UTC) if stamp.tzinfo is not None else None


def readiness_snapshot(store, *, worker_running=None, now=None):
    now = now or datetime.now(UTC)
    queue = RetryQueue(store).readiness(now=now.timestamp(), failure_window=_FAILURE_WINDOW)
    recent_errors = queue.pop("recent_errors")
    stages = {}
    for stage, errors in _STAGE_ERRORS.items():
        success = _timestamp(store.get_state(f"ops:{stage}:last_success"))
        failed = max((recent_errors[error] for error in errors if error in recent_errors), default=None)
        failed = datetime.fromtimestamp(failed, UTC) if failed is not None else None
        if failed is not None and (success is None or failed > success):
            status = "failed_recently"
        else:
            status = "observed" if success is not None else "unobserved"
        stages[stage] = {"status": status, "last_success": success.isoformat() if success is not None else None}
    sync = {}
    for name, key in _SYNC_KEYS.items():
        stamp = _timestamp(store.get_state(key))
        sync[name] = {"last_sync": stamp.isoformat() if stamp is not None else None,
                      "age_seconds": max(0, int((now - stamp).total_seconds())) if stamp is not None else None}
    host = resources(store)
    backup = backup_health(store, now)
    degraded = (worker_running is False or backup["status"] in {"failed", "stale"}
                or "disk" in host["alerts"] or (queue["overdue_seconds"] or 0) >= _QUEUE_GRACE
                or any(stage["status"] == "failed_recently" for stage in stages.values()))
    return {"status": "degraded" if degraded else "ready", "worker_running": worker_running,
            "queue": queue, "stages": stages, "sync": sync, "backup": backup, "host": host}
