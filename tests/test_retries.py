import json
import math
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from foodbot.retries import MAX_AGE_SECONDS, MAX_ATTEMPTS, RETRY_DELAYS, RetryQueue
from foodbot.storage import SCHEMA_VERSION, Store

DAY = "2026-11-15"
START = 1000.0


@pytest.fixture
def store(tmp_path):
    value = Store(tmp_path / "food.sqlite3")
    yield value
    value.close()


def enqueue(store, event="tg:1", now=START):
    store.record_food_input(event, DAY, "text", text="Омлет, фасоль и кофе с молоком", telegram_message_id=12)
    return RetryQueue(store).enqueue(event, {"update": {"message": {"text": "Омлет, фасоль и кофе с молоком"}},
                                           "routing": {"day": DAY}}, now=now)


def test_enqueue_is_idempotent_and_keeps_full_original_payload(store):
    text = "Фасоль, сосиска, сыр и кофе с молоком. " * 300
    store.record_food_input("tg:1", DAY, "text", text=text)
    queue = RetryQueue(store)
    payload = {"update": {"message": {"text": text}}, "routing": {"reply_day": DAY}}
    first = queue.enqueue("tg:1", payload, now=START)
    leased = queue.claim("tg:1", now=START)
    repeated = queue.enqueue("tg:1", {"update": "wrong replacement"}, now=START + 10)
    assert first["payload"] == payload and repeated == leased
    assert repeated["attempts"] == 1 and repeated["state"] == "running"
    repeated["payload"]["update"]["message"]["text"] = "Changed outside SQL"
    assert queue.get("tg:1")["payload"] == payload


def test_restart_recovers_expired_lease_without_duplicate_claim(store):
    enqueue(store)
    queue = RetryQueue(store)
    old = queue.claim("tg:1", now=START, lease_seconds=30)
    other = Store(store.path)
    try:
        recovered = RetryQueue(other)
        assert recovered.claim(now=START + 29) is None
        new = recovered.claim(now=START + 30)
        assert new["payload"] == old["payload"] and new["attempts"] == 2
        assert new["lease_token"] != old["lease_token"]
        assert not queue.succeed("tg:1", old["lease_token"])
        assert queue.fail("tg:1", old["lease_token"], error_type="ProviderError", now=START + 31) is None
        assert recovered.succeed("tg:1", new["lease_token"])
        assert queue.get("tg:1")["state"] == "done"
        assert queue.claim(now=START + 40) is None
    finally:
        other.close()


def test_queue_survives_close_reopen_and_sqlite_backup(store, tmp_path):
    enqueue(store)
    original = RetryQueue(store).claim(now=START)
    backup = tmp_path / "saved.sqlite3"
    store.backup(backup)
    restored = Store(backup)
    try:
        assert RetryQueue(restored).get("tg:1") == original
        assert RetryQueue(restored).claim(now=START + 301)["attempts"] == 2
        assert restored._db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        restored.close()


def test_parallel_claim_across_connections_has_one_winner(store):
    enqueue(store)
    other = Store(store.path)
    barrier = Barrier(2)

    def claim(connection):
        barrier.wait(timeout=5)
        return RetryQueue(connection).claim(now=START)

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(claim, (store, other)))
        assert sum(result is not None for result in results) == 1
        assert RetryQueue(store).get("tg:1")["attempts"] == 1
    finally:
        other.close()


def test_backoff_limits_automatic_attempts_and_no_early_claim(store):
    enqueue(store)
    queue = RetryQueue(store)
    now = START
    for attempt in range(1, MAX_ATTEMPTS + 1):
        job = queue.claim(now=now)
        assert job["attempts"] == attempt
        failed = queue.fail(job["event_key"], job["lease_token"], error_type="ProviderError", now=now)
        if attempt < MAX_ATTEMPTS:
            delay = RETRY_DELAYS[attempt - 1]
            assert failed["state"] == "queued" and failed["next_attempt_at"] == now + delay
            assert queue.claim(now=now + delay - 0.001) is None
            now += delay
        else:
            assert failed["state"] == "blocked"
    assert queue.claim(now=now + 10000) is None
    assert queue.pending_count() == 0


def test_repeated_crashes_exhaust_attempts_without_an_unbounded_fifth_claim(store):
    enqueue(store)
    queue = RetryQueue(store)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        job = queue.claim(now=START + 10 * (attempt - 1), lease_seconds=10)
        assert job["attempts"] == attempt
    assert queue.claim(now=START + 10 * MAX_ATTEMPTS) is None
    assert queue.get("tg:1")["last_error"] == "attempts_exhausted"


def test_hard_failure_waits_for_manual_retry_and_keeps_payload(store):
    enqueue(store)
    queue = RetryQueue(store)
    job = queue.claim(now=START)
    failed = queue.fail("tg:1", job["lease_token"], error_type="input_limit", retryable=False, now=START)
    assert failed["state"] == "blocked"
    assert queue.claim(now=START + 100) is None
    reset = queue.retry("tg:1", now=START + 100)
    assert reset["payload"] == job["payload"]
    assert reset["attempts"] == 0 and reset["last_error"] == ""
    assert queue.claim(now=START + 100)["attempts"] == 1


@pytest.mark.parametrize("phase", ["queued", "running", "blocked"])
def test_cancel_prevents_future_delivery_and_stale_completion(store, phase):
    enqueue(store)
    queue = RetryQueue(store)
    leased = queue.claim(now=START) if phase != "queued" else None
    if phase == "blocked":
        queue.fail("tg:1", leased["lease_token"], error_type="invalid", retryable=False, now=START)
    assert queue.cancel("tg:1")
    assert not queue.cancel("tg:1")
    assert queue.claim(now=START + 100) is None
    assert queue.retry("tg:1", now=START + 100) is None
    if leased:
        assert not queue.succeed("tg:1", leased["lease_token"])
        assert queue.fail("tg:1", leased["lease_token"], error_type="late", now=START + 101) is None


def test_completed_job_is_not_reopened_by_enqueue_or_manual_retry(store):
    enqueue(store)
    queue = RetryQueue(store)
    job = queue.claim(now=START)
    assert queue.succeed("tg:1", job["lease_token"])
    assert queue.enqueue("tg:1", {}, now=START + 1)["state"] == "done"
    assert queue.retry("tg:1", now=START + 1) is None
    assert not queue.cancel("tg:1")


@pytest.mark.parametrize("phase", ["queued", "expired_running"])
def test_older_than_24_hours_is_blocked_on_claim_until_explicit_manual_retry(store, phase):
    original = enqueue(store)
    queue = RetryQueue(store)
    if phase == "expired_running":
        queue.claim(now=START)
    now = START + MAX_AGE_SECONDS
    assert queue.claim(now=now) is None
    assert queue.get("tg:1")["state"] == "blocked"
    assert queue.get("tg:1")["last_error"] == "retry_expired"
    assert queue.claim(now=now + 1000) is None
    reset = queue.retry("tg:1", now=now + 1000)
    assert reset["created_at"] == now + 1000 and reset["payload"] == original["payload"]
    assert queue.claim(now=now + 1000)["attempts"] == 1


def test_failure_after_24_hours_is_blocked(store):
    enqueue(store)
    queue = RetryQueue(store)
    job = queue.claim(now=START)
    failed = queue.fail("tg:1", job["lease_token"], error_type="late", now=START + MAX_AGE_SECONDS)
    assert failed["state"] == "blocked"


@pytest.mark.parametrize("status", ["logged", "cancelled"])
def test_terminal_food_input_is_never_reprocessed(store, status):
    enqueue(store)
    queue = RetryQueue(store)
    store.update_food_input("tg:1", status=status)
    assert queue.claim(now=START) is None
    assert queue.get("tg:1")["state"] == ("done" if status == "logged" else "cancelled")
    assert queue.retry("tg:1", now=START + 1) is None


def test_draft_can_be_claimed_to_recover_cached_reply_without_reparsing(store):
    enqueue(store)
    store.update_food_input("tg:1", status="draft")
    job = RetryQueue(store).claim(now=START)
    assert job and job["event_key"] == "tg:1"


def test_logged_input_with_cached_result_retries_delivery_instead_of_discarding_job(store):
    enqueue(store)
    queue = RetryQueue(store)
    first = queue.claim(now=START)
    cached = {"text": "Записано", "meal_id": 17}
    store.set_state("result:tg:1", cached)
    store.update_food_input("tg:1", status="logged")
    queued = queue.fail("tg:1", first["lease_token"], error_type="TelegramError", now=START + 1)
    next_job = queue.claim(now=queued["next_attempt_at"])
    assert next_job and next_job["attempts"] == 2
    assert store.get_state("result:tg:1") == cached
    assert store.food_input("tg:1")["status"] == "logged"
    assert queue.succeed("tg:1", next_job["lease_token"])


def test_manual_retry_of_cached_logged_delivery_is_allowed_but_completed_is_not(store):
    enqueue(store)
    queue = RetryQueue(store)
    first = queue.claim(now=START)
    store.set_state("result:tg:1", {"text": "Записано", "meal_id": 17})
    store.update_food_input("tg:1", status="logged")
    queue.fail("tg:1", first["lease_token"], error_type="Forbidden", retryable=False, now=START)
    assert queue.retry("tg:1", now=START + 1)["attempts"] == 0
    current = queue.claim(now=START + 1)
    assert queue.succeed("tg:1", current["lease_token"])
    assert queue.retry("tg:1", now=START + 2) is None


def test_enqueue_logged_input_with_cached_result_can_recover_missing_delivery_job(store):
    store.record_food_input("tg:1", DAY, "text", text="Сыр")
    store.update_food_input("tg:1", status="logged")
    store.set_state("result:tg:1", {"text": "Записано", "meal_id": 17})
    queue = RetryQueue(store)
    assert queue.enqueue("tg:1", {}, now=START)["state"] == "queued"
    assert queue.claim(now=START)


@pytest.mark.parametrize("result", [None, {}, False, ""])
def test_logged_input_without_truthy_cached_result_stays_terminal(store, result):
    enqueue(store)
    store.update_food_input("tg:1", status="logged")
    store.set_state("result:tg:1", result)
    queue = RetryQueue(store)
    assert queue.claim(now=START) is None
    assert queue.get("tg:1")["state"] == "done"


def test_startup_recovery_releases_previous_process_lease_without_waiting_for_expiration(store):
    enqueue(store)
    queue = RetryQueue(store)
    previous = queue.claim(now=START, lease_seconds=300)
    before_input = store.food_input("tg:1")
    assert queue.recover_running(now=START + 1) == 1
    pending = queue.get("tg:1")
    assert pending["state"] == "queued" and pending["next_attempt_at"] == START + 1
    assert pending["attempts"] == 1 and pending["lease_token"] is None and pending["lease_until"] is None
    assert store.food_input("tg:1") == before_input
    assert not queue.succeed("tg:1", previous["lease_token"])
    assert queue.fail("tg:1", previous["lease_token"], error_type="LateWorker", now=START + 1) is None
    assert queue.recover_running(now=START + 1) == 0
    next_job = queue.claim(now=START + 1)
    assert next_job["attempts"] == 2 and next_job["lease_token"] != previous["lease_token"]


def test_startup_recovery_keeps_attempt_and_age_limits(store):
    enqueue(store, "exhausted")
    enqueue(store, "old")
    queue = RetryQueue(store)
    for attempt in range(1, MAX_ATTEMPTS + 1):
        assert queue.claim("exhausted", now=START + 10 * (attempt - 1), lease_seconds=10)
    assert queue.claim("old", now=START)
    assert queue.recover_running(now=START + MAX_AGE_SECONDS) == 2
    assert queue.claim(now=START + MAX_AGE_SECONDS) is None
    assert queue.get("exhausted")["state"] == "blocked" and queue.get("exhausted")["attempts"] == MAX_ATTEMPTS
    assert queue.get("old")["state"] == "blocked" and queue.get("old")["last_error"] == "retry_expired"


def test_due_claims_and_pending_list_have_stable_order(store):
    enqueue(store, "later", START + 1)
    enqueue(store, "first", START)
    enqueue(store, "future", START + 100)
    queue = RetryQueue(store)
    assert [job["event_key"] for job in queue.list_pending(limit=2)] == ["first", "later"]
    assert queue.pending_count() == 3
    assert queue.claim(now=START)["event_key"] == "first"
    assert queue.claim(now=START) is None
    assert queue.claim("future", now=START + 1) is None
    assert queue.claim(now=START + 1)["event_key"] == "later"


def test_queue_transaction_rolls_back_with_food_input_creation(store):
    with pytest.raises(RuntimeError), store.transaction():
        enqueue(store)
        raise RuntimeError("rollback")
    assert store.food_inputs() == [] and RetryQueue(store).get("tg:1") is None


def test_queue_foreign_key_cascade_and_export_are_complete(store):
    job = enqueue(store)
    exported = store.export_data()
    assert exported["retry_jobs"] == [job]
    assert exported["schema_version"] == SCHEMA_VERSION == 6
    json.dumps(exported, ensure_ascii=False)
    with store.transaction():
        store._db.execute("DELETE FROM food_inputs WHERE event_key=?", ("tg:1",))
    assert RetryQueue(store).get("tg:1") is None


def test_schema_upgrade_keeps_existing_input_and_adds_queue(tmp_path):
    path = tmp_path / "old.sqlite3"
    original = Store(path)
    original.record_food_input("legacy", DAY, "voice", text="Сыр", file_id="preserved-file")
    original._db.executescript("DROP TABLE retry_jobs; PRAGMA user_version=5;")
    original.close()
    migrated = Store(path)
    try:
        assert migrated.food_input("legacy")["file_id"] == "preserved-file"
        assert migrated._db.execute("PRAGMA user_version").fetchone()[0] == 6
        assert RetryQueue(migrated).enqueue("legacy", {}, now=START)["state"] == "queued"
        assert not migrated._db.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        migrated.close()


@pytest.mark.parametrize("changes", [{"payload": []}, {"payload": {"n": math.nan}},
    {"now": True}, {"now": math.inf}, {"now": -1}, {"event_key": ""}])
def test_invalid_enqueue_never_mutates_queue(store, changes):
    store.record_food_input("tg:1", DAY, "text", text="Сыр")
    args = {"event_key": "tg:1", "payload": {}, "now": START, **changes}
    with pytest.raises(ValueError):
        RetryQueue(store).enqueue(**args)
    assert store.export_data()["retry_jobs"] == []


def test_missing_food_input_is_rejected(store):
    with pytest.raises(ValueError):
        RetryQueue(store).enqueue("missing", {}, now=START)
    assert store._db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError), store.transaction():
        store._db.execute("INSERT INTO retry_jobs(event_key,payload,next_attempt_at,created_at,updated_at) "
                          "VALUES('missing','{}',0,0,0)")
