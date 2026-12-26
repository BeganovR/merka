from __future__ import annotations

import json
import math
import time
from uuid import uuid4

from .storage import Store, _json, _text

RETRY_DELAYS = (30, 120, 600)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
MAX_AGE_SECONDS = 24 * 60 * 60


def _time(value=None):
    value = time.time() if value is None else value
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError("Некорректное время повтора")
    return float(value)


def _limit(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 10000:
        raise ValueError("Некорректное число повторов")
    return value


def _job(row):
    return {**dict(row), "payload": json.loads(row["payload"])} if row else None


class RetryQueue:
    def __init__(self, store: Store):
        self.store = store

    def _terminal_state(self, event_key, status):
        if status == "cancelled":
            return "cancelled"
        if status == "logged" and not self.store.get_state("result:" + event_key):
            return "done"
        return None

    def enqueue(self, event_key: str, payload: dict, *, now=None, delay=0) -> dict:
        event_key = _text(event_key, "ключ ввода", 500)
        if not isinstance(payload, dict):
            raise ValueError("Данные повтора должны быть объектом")
        try:
            serialized = _json(payload)
        except (TypeError, ValueError) as error:
            raise ValueError("Некорректные данные повтора") from error
        if len(serialized) > 1_000_000:
            raise ValueError("Слишком большие данные повтора")
        now = _time(now)
        with self.store.transaction():
            entry = self.store.food_input(event_key)
            if entry is None:
                raise ValueError("Ввод еды не найден")
            state = self._terminal_state(event_key, entry["status"]) or "queued"
            self.store._db.execute(
                "INSERT OR IGNORE INTO retry_jobs(event_key,payload,state,next_attempt_at,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?)", (event_key, serialized, state, now + delay, now, now),
            )
            return self.get(event_key)

    def defer_unstarted(self, event_key: str, delay: float) -> bool:
        now = _time(None)
        with self.store.transaction():
            return bool(self.store._db.execute(
                "UPDATE retry_jobs SET next_attempt_at=?,updated_at=? "
                "WHERE event_key=? AND state='queued' AND attempts=0", (now + delay, now, event_key),
            ).rowcount)

    def get(self, event_key: str) -> dict | None:
        event_key = _text(event_key, "ключ ввода", 500)
        with self.store._lock:
            return _job(self.store._db.execute("SELECT * FROM retry_jobs WHERE event_key=?", (event_key,)).fetchone())

    def list_pending(self, *, limit=100) -> list[dict]:
        limit = _limit(limit)
        with self.store._lock:
            return [_job(row) for row in self.store._db.execute(
                "SELECT * FROM retry_jobs WHERE state IN ('queued','running') ORDER BY created_at,event_key LIMIT ?", (limit,),
            )]

    def latest_failure(self) -> dict | None:
        with self.store._lock:
            return _job(self.store._db.execute(
                "SELECT * FROM retry_jobs WHERE state IN ('queued','blocked') AND last_error != '' "
                "AND last_error NOT IN ('stale_draft','stale_edit','ambiguous_edit','input_limit') "
                "ORDER BY updated_at DESC,event_key DESC LIMIT 1",
            ).fetchone())

    def pending_count(self) -> int:
        with self.store._lock:
            return self.store._db.execute("SELECT COUNT(*) FROM retry_jobs WHERE state IN ('queued','running')").fetchone()[0]

    def readiness(self, *, now=None, failure_window=900) -> dict:
        now = _time(now)
        with self.store._lock:
            pending, oldest, overdue = self.store._db.execute(
                "SELECT COUNT(*),MIN(created_at),"
                "MIN(CASE WHEN state='queued' THEN next_attempt_at ELSE lease_until END) "
                "FROM retry_jobs WHERE state IN ('queued','running')",
            ).fetchone()
            failures = self.store._db.execute(
                "SELECT last_error,MAX(updated_at) FROM retry_jobs "
                "WHERE state IN ('queued','blocked') AND last_error!='' AND updated_at>=? GROUP BY last_error",
                (now - failure_window,),
            ).fetchall()
        return {"pending": pending, "oldest_age_seconds": None if oldest is None else max(0, int(now - oldest)),
                "overdue_seconds": None if overdue is None else max(0, int(now - overdue)),
                "recent_errors": dict(map(tuple, failures))}

    def recover_running(self, *, now=None) -> int:
        now = _time(now)
        with self.store.transaction():
            return self.store._db.execute(
                "UPDATE retry_jobs SET state='queued',next_attempt_at=?,lease_until=NULL,lease_token=NULL,updated_at=? "
                "WHERE state='running'", (now, now),
            ).rowcount

    def claim(self, event_key: str | None = None, *, now=None, lease_seconds=300) -> dict | None:
        event_key = _text(event_key, "ключ ввода", 500) if event_key is not None else None
        now = _time(now)
        lease_seconds = _time(lease_seconds)
        if not 0 < lease_seconds <= MAX_AGE_SECONDS:
            raise ValueError("Некорректный срок обработки повтора")
        with self.store.transaction():
            terminal = self.store._db.execute(
                "SELECT j.event_key,f.status FROM retry_jobs j JOIN food_inputs f ON f.event_key=j.event_key "
                "WHERE j.state IN ('queued','running') AND f.status IN ('logged','cancelled')",
            ).fetchall()
            for entry in terminal:
                state = self._terminal_state(entry["event_key"], entry["status"])
                if state:
                    self.store._db.execute(
                        "UPDATE retry_jobs SET state=?,lease_until=NULL,lease_token=NULL,updated_at=? WHERE event_key=?",
                        (state, now, entry["event_key"]),
                    )
            self.store._db.execute(
                "UPDATE retry_jobs SET state='blocked',last_error=CASE WHEN created_at<=? THEN 'retry_expired' "
                "ELSE 'attempts_exhausted' END,lease_until=NULL,lease_token=NULL,updated_at=? "
                "WHERE (state='queued' OR (state='running' AND lease_until<=?)) AND (created_at<=? OR attempts>=?)",
                (now - MAX_AGE_SECONDS, now, now, now - MAX_AGE_SECONDS, MAX_ATTEMPTS),
            )
            condition, parameters = (" AND event_key=?", (event_key,)) if event_key is not None else ("", ())
            row = self.store._db.execute(
                "SELECT * FROM retry_jobs WHERE ((state='queued' AND next_attempt_at<=?) "
                "OR (state='running' AND lease_until<=?))" + condition +
                " ORDER BY next_attempt_at,created_at,event_key LIMIT 1", (now, now, *parameters),
            ).fetchone()
            if row is None:
                return None
            token = uuid4().hex
            self.store._db.execute(
                "UPDATE retry_jobs SET state='running',attempts=attempts+1,lease_until=?,lease_token=?,updated_at=? "
                "WHERE event_key=?", (now + lease_seconds, token, now, row["event_key"]),
            )
            return self.get(row["event_key"])

    def succeed(self, event_key: str, lease_token: str) -> bool:
        event_key = _text(event_key, "ключ ввода", 500)
        lease_token = _text(lease_token, "аренда повтора", 100)
        with self.store.transaction():
            return self.store._db.execute(
                "UPDATE retry_jobs SET state='done',lease_until=NULL,lease_token=NULL,last_error='',updated_at=? "
                "WHERE event_key=? AND state='running' AND lease_token=?", (_time(), event_key, lease_token),
            ).rowcount == 1

    def release(self, event_key: str, lease_token: str) -> None:
        with self.store.transaction():
            self.store._db.execute(
                "UPDATE retry_jobs SET state='queued',attempts=attempts-1,lease_until=NULL,lease_token=NULL,updated_at=? "
                "WHERE event_key=? AND state='running' AND lease_token=?", (_time(), event_key, lease_token),
            )

    def fail(self, event_key: str, lease_token: str, *, error_type: str, retryable=True, now=None) -> dict | None:
        event_key = _text(event_key, "ключ ввода", 500)
        lease_token = _text(lease_token, "аренда повтора", 100)
        error_type = _text(error_type, "тип ошибки повтора", 200)
        if not isinstance(retryable, bool):
            raise ValueError("Некорректный признак повторяемости")
        now = _time(now)
        with self.store.transaction():
            row = self.get(event_key)
            if row is None or row["state"] != "running" or row["lease_token"] != lease_token:
                return None
            retryable &= row["attempts"] < MAX_ATTEMPTS and now - row["created_at"] < MAX_AGE_SECONDS
            delay = RETRY_DELAYS[row["attempts"] - 1] if retryable else 0
            self.store._db.execute(
                "UPDATE retry_jobs SET state=?,next_attempt_at=?,lease_until=NULL,lease_token=NULL,last_error=?,updated_at=? "
                "WHERE event_key=? AND state='running' AND lease_token=?",
                ("queued" if retryable else "blocked", now + delay, error_type, now, event_key, lease_token),
            )
            return self.get(event_key)

    def cancel(self, event_key: str) -> bool:
        event_key = _text(event_key, "ключ ввода", 500)
        with self.store.transaction():
            return self.store._db.execute(
                "UPDATE retry_jobs SET state='cancelled',lease_until=NULL,lease_token=NULL,updated_at=? "
                "WHERE event_key=? AND state IN ('queued','running','blocked')", (_time(), event_key),
            ).rowcount == 1

    def retry(self, event_key: str, *, now=None) -> dict | None:
        event_key = _text(event_key, "ключ ввода", 500)
        now = _time(now)
        with self.store.transaction():
            entry = self.store.food_input(event_key)
            if entry is None or self._terminal_state(event_key, entry["status"]):
                return None
            row = self.get(event_key)
            if row is None or row["state"] not in {"queued", "blocked"}:
                return None
            self.store._db.execute(
                "UPDATE retry_jobs SET state='queued',attempts=0,next_attempt_at=?,lease_until=NULL,lease_token=NULL,"
                "last_error='',created_at=?,updated_at=? WHERE event_key=?", (now, now, now, event_key),
            )
            return self.get(event_key)
