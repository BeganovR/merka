from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from foodbot.config import Config
from foodbot.input_recovery import InputRecovery
from foodbot.integrations import create_ingest_app
from foodbot.llm import Interpreter
from foodbot.readiness import readiness_snapshot, record_pipeline_success
from foodbot.retries import RetryQueue
from foodbot.storage import Store


@pytest.fixture
def store():
    database = Store(":memory:")
    yield database
    database.close()


def config():
    return Config(token="testing", owner_id=123, gemini_keys=("testing",), ingest_token="x" * 48)


async def test_readiness_requires_owner_token_and_omits_user_inputs(store):
    now = datetime.now(UTC)
    store.record_food_input("private-event", now.date().isoformat(), "voice", text="private input")
    queue = RetryQueue(store)
    queue.enqueue("private-event", {"audio": "private file"}, now=now.timestamp() - 90)
    store.set_state("ingest:health:last_success", (now - timedelta(minutes=2)).isoformat())
    store.set_state("xiaomi_cloud:last_success", (now - timedelta(minutes=5)).isoformat())
    app = create_ingest_app(config(), store, worker_running=lambda: True)
    async with TestClient(TestServer(app)) as client:
        assert (await client.get("/readyz")).status == 401
        assert await (await client.get("/healthz")).json() == {"status": "ok"}
        reply = await client.get("/foodbot/readyz", headers={"Authorization": "Bearer " + "x" * 48})
        assert reply.status == 503
        assert reply.headers["Cache-Control"] == "no-store"
        result = await reply.json()
        assert result["status"] == "degraded" and result["worker_running"]
        assert result["queue"]["pending"] == 1 and result["queue"]["oldest_age_seconds"] >= 90
        assert result["queue"]["overdue_seconds"] >= 90
        assert result["sync"]["health_connect"]["age_seconds"] >= 120
        assert result["sync"]["xiaomi_cloud"]["age_seconds"] >= 300
        assert result["sync"]["xiaomi_ble"] == {"last_sync": None, "age_seconds": None}
        assert "private" not in await reply.text()


def test_readiness_differentiates_active_lease_and_recent_provider_failure(store):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store.record_food_input("tg:test", now.date().isoformat(), "text")
    queue = RetryQueue(store)
    queue.enqueue("tg:test", {}, now=now.timestamp() - 100)
    lease = queue.claim("tg:test", now=now.timestamp() - 100)["lease_token"]
    active = readiness_snapshot(store, now=now)
    assert active["status"] == "ready"
    assert active["queue"] == {"pending": 1, "oldest_age_seconds": 100, "overdue_seconds": 0}
    assert active["stages"]["model"] == {"status": "unobserved", "last_success": None}
    queue.fail("tg:test", lease, error_type="provider_unavailable", now=now.timestamp() - 1)
    blocked = readiness_snapshot(store, now=now)
    assert blocked["status"] == "degraded"
    assert blocked["stages"]["model"]["status"] == "failed_recently"
    store.set_state("ops:model:last_success", now.isoformat())
    restored = readiness_snapshot(store, now=now)
    assert restored["status"] == "ready" and restored["stages"]["model"]["status"] == "observed"
    assert readiness_snapshot(store, now=now, worker_running=False)["status"] == "degraded"


async def test_model_readiness_records_only_successful_interpretation(store):
    async with httpx.AsyncClient() as client:
        interpreter = Interpreter(config(), client,
                                  record_success=lambda stage: record_pipeline_success(store, stage))
        interpreter._generate = AsyncMock(return_value={"intent": "log_meal", "items": [{"name": "Морс", "grams": 250}]})
        try:
            await interpreter.interpret("выпил морс", context={"input_mode": "food_log"})
        finally:
            await interpreter.aclose()
    assert readiness_snapshot(store)["stages"]["model"]["status"] == "observed"


async def test_delivery_success_requires_matching_job_lease(store):
    store.record_food_input("tg:delivery", "2026-01-01", "text")
    recovery = InputRecovery(SimpleNamespace(store=store))
    recovery.queue.enqueue("tg:delivery", {})
    lease = recovery.queue.claim("tg:delivery")["lease_token"]
    recovery.leases["tg:delivery"] = "wrong-lease"
    await recovery.succeeded(None, "tg:delivery")
    assert readiness_snapshot(store)["stages"]["telegram_delivery"]["status"] == "unobserved"
    recovery.leases["tg:delivery"] = lease
    await recovery.succeeded(None, "tg:delivery")
    assert readiness_snapshot(store)["stages"]["telegram_delivery"]["status"] == "observed"
