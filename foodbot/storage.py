from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from copy import copy
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import RLock
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .core import NUTRIENTS, calculate, corrected_item_portion, number, validate_items

DEFAULT_PROFILE = {
    "age": None, "height_cm": None, "weight_kg": None, "sex": None,
    "target_kcal": 2000, "protein_g": 140, "fat_g": 65, "carbs_g": 214,
    "timezone": "Europe/Moscow", "weekly_enabled": True,
    "weekly_day": 0, "weekly_hour": 10,
    "breakfast_kcal": 325,
    "goal_mode": "lose", "target_weight_kg": None,
}
GOAL_KEYS = ("target_kcal", "protein_g", "fat_g", "carbs_g")
SCHEMA_VERSION = 6
EXTERNAL_EVENT_PREFIXES = ("hc:", "scale:", "import:", "ingest:")
FOOD_INPUT_STATUSES = frozenset({"received", "transcribed", "draft", "logged", "cancelled", "failed"})
AUTO_COMPLETE_MIN_KCAL = 1300


class MealRevisionConflict(ValueError):
    pass


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _day(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Дата должна иметь формат ГГГГ-ММ-ДД")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError("Дата должна иметь формат ГГГГ-ММ-ДД") from None
    if parsed.isoformat() != value:
        raise ValueError("Дата должна иметь формат ГГГГ-ММ-ДД")
    return value


def _text(value, field: str, limit: int = 4000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"Некорректное поле: {field}")
    return value.strip()


def _id(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("Некорректный номер записи")
    return value


def _private_file(path: Path):
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(descriptor)
    os.chmod(path, 0o600)
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(path) + suffix)
        if sidecar.exists():
            os.chmod(sidecar, 0o600)


class Store:
    def __init__(self, path: str | Path, *, profile_defaults: dict | None = None):
        self.path = str(path)
        self.profile_defaults = dict(DEFAULT_PROFILE if profile_defaults is None else profile_defaults)
        if self.path != ":memory:":
            parent = Path(self.path).expanduser().resolve().parent
            parent.mkdir(parents=True, exist_ok=True)
            self.path = str(Path(self.path).expanduser().resolve())
            _private_file(Path(self.path))
        self._lock = RLock()
        self._savepoint_seq = 0
        self._db = sqlite3.connect(self.path, isolation_level=None, timeout=15, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.create_function("foodbot_casefold", 1, lambda value: value.casefold(), deterministic=True)
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA busy_timeout=15000")
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            self.close()
            raise ValueError("База создана более новой версией приложения")
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS state (
                key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                event_key TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
                result TEXT NOT NULL, inverse TEXT, undone INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS recipes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                name_key TEXT NOT NULL, items TEXT NOT NULL, yield_g REAL,
                active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS recipes_name ON recipes(name_key, id);
            CREATE TABLE IF NOT EXISTS meals (
                id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL,
                description TEXT NOT NULL, items TEXT NOT NULL,
                recipe_id INTEGER REFERENCES recipes(id), deleted INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS meals_day ON meals(day, id);
            CREATE TABLE IF NOT EXISTS meal_revisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, meal_id INTEGER NOT NULL REFERENCES meals(id),
                event_key TEXT NOT NULL, before TEXT, after TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS weights (
                id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, kg REAL NOT NULL,
                body_fat_pct REAL, source TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL, external_id TEXT, updated_at TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS weights_day ON weights(day, id);
            CREATE TABLE IF NOT EXISTS weight_revisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                weight_id INTEGER NOT NULL REFERENCES weights(id), event_key TEXT NOT NULL,
                before TEXT, after TEXT NOT NULL, created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS activities (
                id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, steps INTEGER,
                active_kcal REAL, minutes REAL, source TEXT NOT NULL,
                active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, UNIQUE(day, source)
            );
            CREATE TABLE IF NOT EXISTS days (
                day TEXT PRIMARY KEY, complete INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
        """)
        with self._transaction():
            columns = {row["name"] for row in self._db.execute("PRAGMA table_info(weights)")}
            if "external_id" not in columns:
                self._db.execute("ALTER TABLE weights ADD COLUMN external_id TEXT")
            if "updated_at" not in columns:
                self._db.execute("ALTER TABLE weights ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''")
            self._db.execute("UPDATE weights SET updated_at=created_at WHERE updated_at=''")
            self._db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS weights_external "
                "ON weights(source,external_id) WHERE external_id IS NOT NULL"
            )
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS conversation (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('user','assistant')), text TEXT NOT NULL,
                    day TEXT NOT NULL, kind TEXT NOT NULL, created_at TEXT NOT NULL,
                    UNIQUE(event_key,role)
                )
            """)
            self._db.execute("CREATE INDEX IF NOT EXISTS conversation_day ON conversation(day,id)")
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS memory_facts (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL
                )
            """)
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS memory_fact_revisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL,
                    before_value TEXT, after_value TEXT NOT NULL, created_at TEXT NOT NULL
                )
            """)
            if version < 3:
                self._import_conversation_states()
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS food_inputs (
                    event_key TEXT PRIMARY KEY, day TEXT NOT NULL, kind TEXT NOT NULL,
                    text TEXT NOT NULL DEFAULT '', telegram_message_id INTEGER,
                    file_id TEXT, file_unique_id TEXT, metadata TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'received'
                        CHECK(status IN ('received','transcribed','draft','logged','cancelled','failed')),
                    meal_id INTEGER REFERENCES meals(id), created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                )
            """)
            self._db.execute("CREATE INDEX IF NOT EXISTS food_inputs_status ON food_inputs(status,updated_at)")
            self._db.execute("""
                CREATE TABLE IF NOT EXISTS retry_jobs (
                    event_key TEXT PRIMARY KEY REFERENCES food_inputs(event_key) ON DELETE CASCADE,
                    payload TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts>=0),
                    state TEXT NOT NULL DEFAULT 'queued'
                        CHECK(state IN ('queued','running','done','blocked','cancelled')),
                    next_attempt_at REAL NOT NULL, lease_until REAL, lease_token TEXT,
                    last_error TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL
                )
            """)
            self._db.execute("CREATE INDEX IF NOT EXISTS retry_jobs_due ON retry_jobs(state,next_attempt_at,lease_until)")
            self._db.execute("""
                CREATE VIEW IF NOT EXISTS meal_items AS
                SELECT m.id AS meal_id, CAST(j.key AS INTEGER) AS item_index, m.day,
                    json_extract(j.value,'$.name') AS name,
                    json_extract(j.value,'$.brand') AS brand,
                    json_extract(j.value,'$.state') AS state,
                    json_extract(j.value,'$.barcode') AS barcode,
                    json_extract(j.value,'$.venue') AS venue,
                    CAST(json_extract(j.value,'$.grams') AS REAL) AS grams,
                    CAST(json_extract(j.value,'$.grams') AS REAL) * json_extract(j.value,'$.per100.kcal') / 100.0 AS kcal,
                    CAST(json_extract(j.value,'$.grams') AS REAL) * json_extract(j.value,'$.per100.protein') / 100.0 AS protein,
                    CAST(json_extract(j.value,'$.grams') AS REAL) * json_extract(j.value,'$.per100.fat') / 100.0 AS fat,
                    CAST(json_extract(j.value,'$.grams') AS REAL) * json_extract(j.value,'$.per100.carbs') / 100.0 AS carbs,
                    json_extract(j.value,'$.source') AS source,
                    json_extract(j.value,'$.source_ref') AS source_ref
                FROM meals m, json_each(m.items) j WHERE m.deleted=0
            """)
            if "updated_at" not in {row[1] for row in self._db.execute("PRAGMA table_info(state)")}:
                self._db.execute("ALTER TABLE state ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''")
            self._setup_conversation_search()
            self._db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        if self.path != ":memory:":
            os.chmod(self.path, 0o600)

    @contextmanager
    def _transaction(self):
        with self._lock:
            nested = self._db.in_transaction
            self._savepoint_seq += 1
            savepoint = f"foodbot_{self._savepoint_seq}"
            self._db.execute(f"SAVEPOINT {savepoint}" if nested else "BEGIN IMMEDIATE")
            try:
                yield
                if nested:
                    self._db.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    self._db.commit()
            except BaseException:
                if nested:
                    self._db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    self._db.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    self._db.rollback()
                raise

    @contextmanager
    def transaction(self):
        with self._transaction():
            yield self

    def _read_connection(self):
        uri = Path(self.path).as_uri() + "?mode=ro"
        return sqlite3.connect(uri, uri=True, isolation_level=None, timeout=15)

    @contextmanager
    def read_snapshot(self):
        if self.path == ":memory:":
            with self._lock:
                yield self
            return
        snapshot = copy(self)
        snapshot._lock = RLock()
        snapshot._db = self._read_connection()
        try:
            snapshot._db.row_factory = sqlite3.Row
            snapshot._db.create_function("foodbot_casefold", 1, str.casefold, deterministic=True)
            snapshot._db.execute("BEGIN")
            yield snapshot
        finally:
            snapshot.close()

    def close(self):
        with self._lock:
            self._db.close()

    @staticmethod
    def _food_input(row) -> dict | None:
        if row is None:
            return None
        result = dict(row)
        result["metadata"] = json.loads(result["metadata"])
        return result

    @staticmethod
    def _input_metadata(value) -> dict:
        if not isinstance(value, dict):
            raise ValueError("Метаданные ввода должны быть объектом")
        try:
            serialized = _json(value)
        except (ValueError, TypeError) as error:
            raise ValueError("Некорректные метаданные ввода") from error
        if len(serialized) > 100000:
            raise ValueError("Слишком большие метаданные ввода")
        return json.loads(serialized)

    @staticmethod
    def _input_text(value) -> str:
        if not isinstance(value, str) or len(value) > 1000000:
            raise ValueError("Некорректный текст ввода")
        return value

    def record_food_input(self, event_key: str, day: str, kind: str, *, text: str = "",
                          telegram_message_id=None, file_id=None, file_unique_id=None, metadata=None) -> dict:
        event_key = _text(event_key, "ключ ввода", 500)
        day, kind, text = _day(day), _text(kind, "тип ввода", 50), self._input_text(text)
        if telegram_message_id is not None:
            telegram_message_id = _id(telegram_message_id)
        if file_id is not None:
            file_id = _text(file_id, "файл Telegram", 3000)
        if file_unique_id is not None:
            file_unique_id = _text(file_unique_id, "идентификатор файла", 300)
        metadata = self._input_metadata(metadata if metadata is not None else {})
        with self._transaction():
            previous = self.food_input(event_key)
            if previous:
                merged = dict(previous["metadata"])
                for key, value in metadata.items():
                    if key not in merged or merged[key] is None or merged[key] == "":
                        merged[key] = value
                values = (previous["text"] or text, previous["telegram_message_id"] or telegram_message_id,
                          previous["file_id"] or file_id, previous["file_unique_id"] or file_unique_id,
                          self._input_metadata(merged))
                old_values = (previous["text"], previous["telegram_message_id"], previous["file_id"],
                              previous["file_unique_id"], previous["metadata"])
                if values != old_values:
                    self._db.execute(
                        "UPDATE food_inputs SET text=?,telegram_message_id=?,file_id=?,file_unique_id=?,metadata=?,updated_at=? "
                        "WHERE event_key=?", (*values[:4], _json(values[4]), _now(), event_key),
                    )
            else:
                now = _now()
                self._db.execute(
                    "INSERT INTO food_inputs(event_key,day,kind,text,telegram_message_id,file_id,file_unique_id,metadata,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (event_key, day, kind, text, telegram_message_id, file_id, file_unique_id, _json(metadata), now, now),
                )
            return self.food_input(event_key)

    def food_input(self, event_key: str) -> dict | None:
        event_key = _text(event_key, "ключ ввода", 500)
        with self._lock:
            return self._food_input(self._db.execute("SELECT * FROM food_inputs WHERE event_key=?", (event_key,)).fetchone())

    def update_food_input(self, event_key: str, *, status=None, text=None, meal_id=None, metadata=None) -> dict:
        event_key = _text(event_key, "ключ ввода", 500)
        if status is not None and (not isinstance(status, str) or status not in FOOD_INPUT_STATUSES):
            raise ValueError("Неизвестный статус ввода еды")
        if text is not None:
            text = self._input_text(text)
        if meal_id is not None:
            meal_id = _id(meal_id)
        patch = self._input_metadata(metadata) if metadata is not None else {}
        with self._transaction():
            previous = self.food_input(event_key)
            if previous is None:
                raise ValueError("Ввод еды не найден")
            merged = self._input_metadata({**previous["metadata"], **patch})
            values = (status if status is not None else previous["status"],
                      text if text is not None else previous["text"],
                      meal_id if meal_id is not None else previous["meal_id"], merged)
            if values != (previous["status"], previous["text"], previous["meal_id"], previous["metadata"]):
                self._db.execute(
                    "UPDATE food_inputs SET status=?,text=?,meal_id=?,metadata=?,updated_at=? WHERE event_key=?",
                    (*values[:3], _json(merged), _now(), event_key),
                )
            return self.food_input(event_key)

    def food_inputs(self, *, status=None, limit: int = 100, meal_id: int | None = None) -> list[dict]:
        if status is not None and (not isinstance(status, str) or status not in FOOD_INPUT_STATUSES):
            raise ValueError("Неизвестный статус ввода еды")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000:
            raise ValueError("Некорректное число записей ввода")
        conditions = [(column, value) for column, value in (("status", status), ("meal_id", meal_id))
                      if value is not None]
        where = " WHERE " + " AND ".join(f"{column}=?" for column, _ in conditions) if conditions else ""
        parameters = (*[value for _, value in conditions], limit)
        with self._lock:
            return [self._food_input(row) for row in self._db.execute(
                "SELECT * FROM food_inputs" + where + " ORDER BY created_at DESC,event_key DESC LIMIT ?", parameters,
            )]

    def _import_conversation_states(self):
        for row in self._db.execute("SELECT key,value FROM state WHERE key LIKE 'input:%' ORDER BY rowid"):
            try:
                value = json.loads(row["value"])
                day = _day(value["today"])
                text = value["text"]
                _text(text, "сообщение", 1_000_000)
            except (ValueError, TypeError, KeyError):
                continue
            event_key = row["key"][6:]
            transcript = self._db.execute("SELECT 1 FROM state WHERE key=?", ("transcript:" + event_key,)).fetchone()
            self._db.execute(
                "INSERT OR IGNORE INTO conversation(event_key,role,text,day,kind,created_at) VALUES(?,?,?,?,?,?)",
                (event_key, "user", text, day, "voice" if transcript else "text", _now()),
            )
            result = self._db.execute("SELECT value FROM state WHERE key=?", ("result:" + event_key,)).fetchone()
            if result:
                try:
                    answer = json.loads(result["value"])["text"]
                    _text(answer, "ответ", 1_000_000)
                except (ValueError, TypeError, KeyError):
                    continue
                self._db.execute(
                    "INSERT OR IGNORE INTO conversation(event_key,role,text,day,kind,created_at) VALUES(?,?,?,?,?,?)",
                    (event_key, "assistant", answer, day, "text", _now()),
                )

    def _setup_conversation_search(self):
        try:
            self._db.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS conversation_fts
                USING fts5(text,content='conversation',content_rowid='id',tokenize='unicode61')
            """)
        except sqlite3.OperationalError as error:
            if "no such module: fts5" not in str(error).lower():
                raise
            self._conversation_fts = False
            return
        self._conversation_fts = True
        trigger = self._db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='conversation_fts_insert'"
        ).fetchone()
        if not trigger:
            self._db.execute("""
                CREATE TRIGGER conversation_fts_insert AFTER INSERT ON conversation BEGIN
                    INSERT INTO conversation_fts(rowid,text) VALUES(new.id,new.text);
                END
            """)
            self._db.execute("INSERT INTO conversation_fts(conversation_fts) VALUES('rebuild')")

    def record_message(self, event_key: str, role: str, text: str, day: str, kind: str = "text") -> dict:
        event_key = _text(event_key, "ключ сообщения", 500)
        if role not in {"user", "assistant"}:
            raise ValueError("Неизвестная роль сообщения")
        _text(text, "сообщение", 1_000_000)
        day = _day(day)
        kind = _text(kind, "тип сообщения", 50)
        with self._transaction():
            self._db.execute(
                "INSERT OR IGNORE INTO conversation(event_key,role,text,day,kind,created_at) VALUES(?,?,?,?,?,?)",
                (event_key, role, text, day, kind, _now()),
            )
            return dict(self._db.execute(
                "SELECT * FROM conversation WHERE event_key=? AND role=?", (event_key, role)
            ).fetchone())

    def recent_messages(self, limit: int = 40, max_day: str | None = None, *, successful_inputs_only=False) -> list[dict]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("Некорректное число сообщений")
        day = _day(max_day) if max_day is not None else "9999-12-31"
        eligibility = self._conversation_eligibility(successful_inputs_only)
        with self._lock:
            rows = self._db.execute(
                "SELECT c.* FROM conversation c WHERE c.day<=?" + eligibility + " ORDER BY c.id DESC LIMIT ?", (day, limit)
            ).fetchall()
            return [dict(row) for row in reversed(rows)]

    @staticmethod
    def _conversation_eligibility(successful_inputs_only):
        return (" AND NOT EXISTS (SELECT 1 FROM food_inputs f WHERE f.event_key=c.event_key "
                "AND f.status NOT IN ('draft','logged'))") if successful_inputs_only else ""

    def search_messages(self, query: str, limit: int = 40, max_day: str | None = None, *, successful_inputs_only=False) -> list[dict]:
        if not isinstance(query, str):
            raise ValueError("Поиск должен быть текстом")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("Некорректное число результатов")
        day = _day(max_day) if max_day is not None else "9999-12-31"
        words = list(dict.fromkeys(word.casefold() for word in re.findall(r"[^\W_]+", query[:4000]) if len(word) >= 3))[:16]
        if not words:
            return []
        eligibility = self._conversation_eligibility(successful_inputs_only)
        with self._lock:
            if self._conversation_fts:
                expression = " OR ".join('"' + word.replace('"', '""') + '"*' for word in words)
                rows = self._db.execute(
                    "SELECT c.* FROM conversation_fts JOIN conversation c ON c.id=conversation_fts.rowid "
                    "WHERE conversation_fts MATCH ? AND c.day<=?" + eligibility
                    + " ORDER BY bm25(conversation_fts),c.id DESC LIMIT ?",
                    (expression, day, limit),
                ).fetchall()
            else:
                conditions = " OR ".join("foodbot_casefold(text) LIKE ? ESCAPE '\\'" for _ in words)
                patterns = ["%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for word in words]
                rows = self._db.execute(
                    f"SELECT c.* FROM conversation c WHERE c.day<=? AND ({conditions})" + eligibility
                    + " ORDER BY c.id DESC LIMIT ?",
                    (day, *patterns, limit),
                ).fetchall()
            return [dict(row) for row in rows]

    def message_count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM conversation").fetchone()[0]

    def save_memory_fact(self, key: str, value, *, event_key=None) -> dict:
        key = _text(key, "название факта", 180)
        if event_key is not None:
            def apply():
                before = self._db.execute("SELECT * FROM memory_facts WHERE key=?", (key,)).fetchone()
                result = self.save_memory_fact(key, value)
                return result, {"table": "memory_facts", "key": key, "before": dict(before) if before else None}
            return self._event(event_key, "save_memory_fact", apply)
        serialized = _json(value)
        if len(serialized) > 10000:
            raise ValueError("Слишком длинное значение факта")
        with self._transaction():
            before = self._db.execute("SELECT value FROM memory_facts WHERE key=?", (key,)).fetchone()
            if before and before["value"] == serialized:
                row = self._db.execute("SELECT * FROM memory_facts WHERE key=?", (key,)).fetchone()
                return {**dict(row), "value": json.loads(row["value"])}
            timestamp = _now()
            self._db.execute(
                "INSERT INTO memory_facts(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (key, serialized, timestamp),
            )
            self._db.execute(
                "INSERT INTO memory_fact_revisions(key,before_value,after_value,created_at) VALUES(?,?,?,?)",
                (key, before["value"] if before else None, serialized, timestamp),
            )
            return {"key": key, "value": value, "updated_at": timestamp}

    def memory_facts(self, limit: int | None = 50) -> list[dict]:
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 10000):
            raise ValueError("Некорректное число фактов")
        with self._lock:
            rows = self._db.execute("SELECT * FROM memory_facts ORDER BY updated_at DESC,key" +
                                    (" LIMIT ?" if limit is not None else ""), (() if limit is None else (limit,))).fetchall()
            return [{**dict(row), "value": json.loads(row["value"])} for row in rows]

    def _event(self, event_key: str, kind: str, apply: Callable) -> dict:
        event_key = _text(event_key, "ключ события", 500)
        with self._transaction():
            row = self._db.execute(
                "SELECT kind,result FROM events WHERE event_key=?", (event_key,)
            ).fetchone()
            if row:
                if row["kind"] != kind:
                    raise ValueError("Ключ события уже использован другой операцией")
                return json.loads(row["result"])
            result, inverse = apply()
            self._db.execute(
                "INSERT INTO events(event_key,kind,result,inverse,created_at) VALUES(?,?,?,?,?)",
                (event_key, kind, _json(result), _json(inverse) if inverse else None, _now()),
            )
            return result

    def get_state(self, key: str, default=None):
        key = _text(key, "ключ состояния", 500)
        with self._lock:
            row = self._db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set_state(self, key: str, value):
        key = _text(key, "ключ состояния", 500)
        serialized = _json(value)
        with self._transaction():
            goal_write = key == "profile" and (
                isinstance(value, dict) and bool(set(value) & set(GOAL_KEYS)) or
                key == "profile" and any(self.profile()[name] != DEFAULT_PROFILE[name] for name in GOAL_KEYS)
            )
            self._db.execute(
                "INSERT INTO state(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (key, serialized, _now()),
            )
            if goal_write:
                self.set_state("profile_goal_revision", self.goal_revision() + 1)

    def delete_state(self, key: str):
        key = _text(key, "ключ состояния", 500)
        with self._transaction():
            goal_write = key == "profile" and self.get_state("profile") is not None
            self._db.execute("DELETE FROM state WHERE key=?", (key,))
            if goal_write:
                self.set_state("profile_goal_revision", self.goal_revision() + 1)

    def claim(self, key: str) -> bool:
        key = "claim:" + _text(key, "ключ задачи", 480)
        with self._transaction():
            cursor = self._db.execute(
                "INSERT OR IGNORE INTO state(key,value,updated_at) VALUES(?,?,?)", (key, _json(_now()), _now())
            )
            return cursor.rowcount == 1

    def release(self, key: str):
        self.delete_state("claim:" + _text(key, "ключ задачи", 480))

    def prune_ephemeral_state(self, retention_days=30, *, now=None) -> int:
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 1:
            raise ValueError("Некорректный срок хранения технического состояния")
        instant = now or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("Нужен часовой пояс времени очистки")
        cutoff = (instant - timedelta(days=retention_days)).astimezone(timezone.utc).isoformat(timespec="microseconds")
        input_prefixes = ("input:", "plan:", "result:", "transcript:", "transcription_meta:",
                          "transcript_review:", "input_message:", "dashboard_delivery:")
        prefixes = (*input_prefixes, "input_origin:", "confirmed:", "cancelled:", "message_draft:", "weight_ack:",
                    "claim:reminder:", "claim:weight-reminder:", "claim:scale_weight_delivery:",
                    "claim:subscription_notice:", "food_estimate:")
        with self.transaction():
            pending = [self.get_state("pending"), *self.get_state("pending_queue", [])]
            protected = set()
            tokens = set()
            input_events = {row[0] for row in self._db.execute(
                "SELECT event_key FROM food_inputs WHERE status IN ('received','transcribed','draft')")}
            for draft in pending:
                if not isinstance(draft, dict):
                    continue
                if isinstance(draft.get("token"), str):
                    tokens.add(draft["token"])
                for event in [draft.get("event_key"), *draft.get("input_events", [])]:
                    if isinstance(event, str):
                        input_events.add(event)
                if draft.get("message_id"):
                    protected.add("message_draft:" + str(draft["message_id"]))
            draft_message = self.get_state("draft_message", {})
            if isinstance(draft_message, dict) and draft_message.get("token") in tokens:
                protected.add("message_draft:" + str(draft_message.get("message_id")))
            protected.update(prefix + token for token in tokens for prefix in ("confirmed:", "cancelled:"))
            protected.update(prefix + event for event in input_events for prefix in input_prefixes)
            for event in input_events:
                entry = self.food_input(event) or {}
                message_id = entry.get("telegram_message_id") or self.get_state("input_message:" + event)
                if message_id:
                    protected.add("input_origin:" + str(message_id))
            dashboard = self.get_state("dashboard", {})
            active_messages = {self.get_state("dashboard_pinned")}
            if isinstance(dashboard, dict):
                active_messages.add(dashboard.get("message_id"))
            active_messages.discard(None)
            removed = 0
            rows = self._db.execute("SELECT key,value FROM state WHERE updated_at<>'' AND updated_at<?", (cutoff,)).fetchall()
            for row in rows:
                key = row["key"]
                if not key.startswith(prefixes) or key in protected:
                    continue
                if key.startswith("message_draft:"):
                    token = json.loads(row["value"])
                    if isinstance(token, str) and token in tokens:
                        continue
                if key.startswith("dashboard_delivery:"):
                    delivery = json.loads(row["value"])
                    if isinstance(delivery, dict) and delivery.get("message_id") in active_messages:
                        continue
                self._db.execute("DELETE FROM state WHERE key=?", (key,))
                removed += 1
            retired = self._db.execute(
                "DELETE FROM retry_jobs WHERE state IN ('done','cancelled','blocked') AND updated_at < ?",
                ((instant - timedelta(days=retention_days)).timestamp(),),
            )
            return removed + retired.rowcount

    def maintain_database(self):
        with self._lock:
            self._db.execute("PRAGMA optimize").fetchall()
            self._db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()

    def profile(self) -> dict:
        return {**self.profile_defaults, **self.get_state("profile", {})}

    def goal_revision(self) -> int:
        return self.get_state("profile_goal_revision", 0)

    def update_profile(self, changes: dict) -> dict:
        if not isinstance(changes, dict) or set(changes) - set(DEFAULT_PROFILE):
            raise ValueError("Неизвестная настройка профиля")
        limits = {
            "age": (18, 100), "height_cm": (100, 230), "weight_kg": (30, 350),
            "target_kcal": (1600, 4000), "protein_g": (20, 300),
            "fat_g": (30, 180), "carbs_g": (0, 800),
            "weekly_day": (0, 6), "weekly_hour": (0, 23),
            "breakfast_kcal": (250, 400), "target_weight_kg": (40, 200),
        }
        clean = dict(changes)
        for key, value in clean.items():
            if key == "target_weight_kg" and value is None:
                continue
            if key in limits:
                clean[key] = number(value, key, *limits[key])
                if key in {"age", "weekly_day", "weekly_hour"}:
                    if not clean[key].is_integer():
                        raise ValueError(f"{key}: требуется целое число")
                    clean[key] = int(clean[key])
            elif key == "weekly_enabled":
                if not isinstance(value, bool):
                    raise ValueError("weekly_enabled: требуется true или false")
            elif key == "goal_mode":
                if value not in ("lose", "maintain"):
                    raise ValueError("Цель веса: выбери снижение или поддержание")
            elif key == "sex":
                if not isinstance(value, str) or value not in {"male", "female"}:
                    raise ValueError("Некорректное значение пола")
            elif key == "timezone":
                if not isinstance(value, str):
                    raise ValueError("Некорректный часовой пояс")
                try:
                    ZoneInfo(value)
                except (ZoneInfoNotFoundError, ValueError):
                    raise ValueError("Неизвестный часовой пояс") from None
        with self._transaction():
            result = {**self.profile(), **clean}
            self._db.execute(
                "INSERT INTO state(key,value,updated_at) VALUES('profile',?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (_json(result), _now()),
            )
            if set(clean) & set(GOAL_KEYS):
                self.set_state("profile_goal_revision", self.goal_revision() + 1)
            return result

    @staticmethod
    def _meal(row) -> dict | None:
        if row is None:
            return None
        result = dict(row)
        result["items"] = json.loads(result["items"])
        missing = sorted({key for item in result["items"] for key in
                          (item.get("nutrition_evidence") or {}).get("unknown_macros", [])})
        if missing:
            result["unknown_macros"] = missing
        result["deleted"] = bool(result["deleted"])
        result["totals"] = calculate(result["items"])
        return result

    @staticmethod
    def _recipe(row) -> dict | None:
        if row is None:
            return None
        result = dict(row)
        result["items"] = json.loads(result["items"])
        result["totals"] = calculate(result["items"])
        result["active"] = bool(result["active"])
        if result.get("yield_g"):
            result["per100"] = {key: round(value * 100 / result["yield_g"], 6) for key, value in result["totals"].items()}
        result.pop("name_key", None)
        return result

    def get_meal(self, entry_id: int) -> dict | None:
        entry_id = _id(entry_id)
        with self._lock:
            return self._meal(self._db.execute("SELECT * FROM meals WHERE id=?", (entry_id,)).fetchone())

    def _revision(self, entry_id: int, event_key: str, before, after):
        self._db.execute(
            "INSERT INTO meal_revisions(meal_id,event_key,before,after,created_at) VALUES(?,?,?,?,?)",
            (entry_id, event_key, _json(before) if before is not None else None, _json(after), _now()),
        )

    def add_meal(self, event_key, day, description, items, recipe_id=None) -> dict:
        def apply():
            clean = validate_items(items)
            valid_day = _day(day)
            title = _text(description, "описание")
            if recipe_id is not None:
                recipe = self.get_recipe(_id(recipe_id))
                if recipe is None:
                    raise ValueError("Рецепт не найден")
            return self._insert_meal(event_key, valid_day, title, clean, recipe_id)
        return self._event(event_key, "add_meal", apply)

    def _insert_meal(self, event_key, day, description, items, recipe_id):
        now = _now()
        cursor = self._db.execute(
            "INSERT INTO meals(day,description,items,recipe_id,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (day, description, _json(items), recipe_id, now, now),
        )
        result = self.get_meal(cursor.lastrowid)
        self._revision(result["id"], event_key, None, result)
        return result, {"table": "meals", "id": result["id"], "before": None}

    def repeat_meal(self, entry_id, event_key, day, *, expected_revision=None) -> dict:
        def apply():
            meal = self.get_meal(entry_id)
            if not meal or meal["deleted"]:
                raise LookupError("Активная запись не найдена")
            if expected_revision is not None and meal["updated_at"] != expected_revision:
                raise MealRevisionConflict("Запись уже изменилась. Обнови дневник и проверь состав.")
            return self._insert_meal(event_key, _day(day), meal["description"], meal["items"], meal["recipe_id"])
        return self._event(event_key, "add_meal", apply)

    def _write_meal_revision(self, before, event_key, items, description, *, recipe_id=None, detach_recipe=False):
        entry_id = before["id"]
        clean = validate_items(items)
        self._db.execute(
            "UPDATE meals SET description=?,items=?,recipe_id=?,updated_at=? WHERE id=?",
            (description, _json(clean), before["recipe_id"] if recipe_id is None and not detach_recipe else recipe_id, _now(), entry_id),
        )
        result = self.get_meal(entry_id)
        self._revision(entry_id, event_key, before, result)
        self.delete_state("meal_presets:v1")
        return result, {"table": "meals", "id": entry_id, "before": before}

    def revise_meal(self, entry_id, event_key, items, description=None, *, recipe_id=None, detach_recipe=False) -> dict:
        def apply():
            before = self.get_meal(entry_id)
            if not before or before["deleted"]:
                raise ValueError("Активная запись не найдена")
            title = before["description"] if description is None else _text(description, "описание")
            return self._write_meal_revision(before, event_key, items, title, recipe_id=recipe_id, detach_recipe=detach_recipe)
        return self._event(event_key, "revise_meal", apply)

    def revise_meal_portion(self, entry_id, event_key, item_index, grams, expected_revision, *, unit="г") -> dict:
        def apply():
            before = self.get_meal(entry_id)
            if not before or before["deleted"]:
                raise LookupError("Активная запись не найдена")
            if before["updated_at"] != expected_revision:
                raise MealRevisionConflict("Запись уже изменилась. Обнови дневник и попробуй снова.")
            if type(item_index) is not int or not 0 <= item_index < len(before["items"]):
                raise ValueError("Выбери продукт в этой записи")
            items = before["items"].copy()
            items[item_index] = corrected_item_portion(items[item_index], grams, unit)
            return self._write_meal_revision(before, event_key, items, before["description"])
        return self._event(event_key, "revise_meal", apply)

    def move_meal(self, entry_id, event_key, day) -> dict:
        def apply():
            before = self.get_meal(_id(entry_id))
            if not before or before["deleted"]:
                raise ValueError("Активная запись не найдена")
            destination = _day(day)
            if before["day"] == destination:
                return before, None
            self._db.execute("UPDATE meals SET day=?,updated_at=? WHERE id=?", (destination, _now(), entry_id))
            result = self.get_meal(entry_id)
            self._revision(entry_id, event_key, before, result)
            self.delete_state("meal_presets:v1")
            return result, {"table": "meals", "id": entry_id, "before": before}
        return self._event(event_key, "move_meal", apply)

    def delete_meal(self, entry_id, event_key) -> dict:
        def apply():
            before = self.get_meal(_id(entry_id))
            if before is None:
                raise ValueError("Запись не найдена")
            if before["deleted"]:
                return before, None
            self._db.execute("UPDATE meals SET deleted=1,updated_at=? WHERE id=?", (_now(), entry_id))
            result = self.get_meal(entry_id)
            self.delete_state("meal_presets:v1")
            self._revision(entry_id, event_key, before, result)
            return result, {"table": "meals", "id": entry_id, "before": before}
        return self._event(event_key, "delete_meal", apply)

    def meals(self, day) -> list[dict]:
        day = _day(day)
        with self._lock:
            return [self._meal(row) for row in self._db.execute(
                "SELECT * FROM meals WHERE day=? AND deleted=0 ORDER BY id", (day,)
            )]

    def recent_meals(self, limit=10) -> list[dict]:
        limit = int(number(limit, "лимит", 1, 1000))
        with self._lock:
            return [self._meal(row) for row in self._db.execute(
                "SELECT * FROM meals WHERE deleted=0 ORDER BY day DESC,id DESC LIMIT ?", (limit,)
            )]

    def meal_examples(self, query: str, through: date, limit=8, *, volume_labels_only=False) -> list[dict]:
        def terms(text):
            return {word[:5] for word in re.findall(r"[^\W\d_]+\d\w*|[^\W\d_]{4,}",
                                                    text.casefold().replace("ё", "е"))}

        wanted = terms(query) - terms("посчитай рассчитай скажи сегодня вчера добавь завтрак перекус ужин обед "
                                     "граммы калории похожее обычно этикетка блюдо готовое фото упаковка порция")
        if not wanted:
            return []
        fields = ("name", "brand", "venue", "state", "grams", "volume_ml", "per100", "source", "portion_estimated")
        if volume_labels_only:
            fields += ("source_ref", "nutrition_evidence")
        examples: list[tuple[int, dict]] = []
        seen = set()
        with self._lock:
            rows = self._db.execute("SELECT id,day,items FROM meals WHERE deleted=0 AND day<=? "
                                    "ORDER BY day DESC,id DESC LIMIT 400", (through.isoformat(),))
            for row in rows:
                for item in json.loads(row["items"]):
                    if item.get("source") not in {"label", "reference", "off", "recipe"} or item.get("portion_estimated"):
                        continue
                    if volume_labels_only:
                        evidence = item.get("nutrition_evidence") or {}
                        if (not item.get("volume_ml") or evidence.get("nutrition_basis") != "per100ml"
                                or not evidence.get("variant_exact")
                                or item.get("source_ref") not in {"Этикетка пользователя", "Фото этикетки"}):
                            continue
                    identity = tuple(str(item.get(key) or "").casefold() for key in ("name", "brand", "venue", "state", "barcode"))
                    matched = wanted & terms(" ".join(identity[:3]))
                    if identity in seen or not matched:
                        continue
                    seen.add(identity)
                    examples.append((len(matched), {"meal_id": row["id"], "day": row["day"],
                                                     **{key: item[key] for key in fields if key in item}}))
                    examples.sort(key=lambda example: example[0], reverse=True)
                    del examples[limit:]
        return [item for _, item in examples]

    def day_summary(self, day) -> dict:
        day = _day(day)
        with self._lock:
            entries = self.meals(day)
            row = self._db.execute("SELECT complete FROM days WHERE day=?", (day,)).fetchone()
            totals = calculate([item for entry in entries for item in entry["items"]])
            from foodbot.planning import effective_profile
            from foodbot.weekly_budget import current_weekly_budget
            profile = effective_profile(self, day)
            plan = current_weekly_budget(self, day)
            targets = {"kcal": profile["target_kcal"], "protein": profile["protein_g"],
                       "fat": profile["fat_g"], "carbs": profile["carbs_g"]}
            missing = sorted({key for meal in entries for key in meal.get("unknown_macros", [])})
            return {"day": day, "entries": entries, "totals": totals,
                    **({"weekly_budget_text": plan["text"]} if plan else {}),
                    **({"unknown_macros": missing} if missing else {}),
                    "complete": bool(row and row[0]), "profile": profile,
                    "complete_source": self.get_state("day_complete_source:" + day, "manual" if row and row[0] else None),
                    "remaining": {k: round(targets[k] - totals[k], 4) for k in NUTRIENTS}}

    def list_days(self, start, end) -> list[dict]:
        first, last = date.fromisoformat(_day(start)), date.fromisoformat(_day(end))
        if last < first or (last - first).days > 1095:
            raise ValueError("Некорректный диапазон дат")
        return [self.day_summary((first + timedelta(days=n)).isoformat())
                for n in range((last - first).days + 1)]

    def effective_day_summary(self, day, *, today) -> dict:
        stamp = _day(day.isoformat() if isinstance(day, date) else day)
        cutoff = _day(today.isoformat() if isinstance(today, date) else today)
        summary = self.day_summary(stamp)
        if stamp < cutoff and summary["complete_source"] not in {"manual", "manual_incomplete"}:
            enough = summary["totals"]["kcal"] >= AUTO_COMPLETE_MIN_KCAL
            summary.update(complete=enough, complete_source="automatic_threshold" if enough else None)
        return summary

    def mark_complete(self, day, event_key, *, complete=True) -> dict:
        if not isinstance(complete, bool):
            raise ValueError("Нужен признак полноты дневника")
        def apply():
            valid_day = _day(day)
            row = self._db.execute("SELECT * FROM days WHERE day=?", (valid_day,)).fetchone()
            before = dict(row) if row else None
            before_source = self.get_state("day_complete_source:" + valid_day)
            self._db.execute(
                "INSERT INTO days(day,complete,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(day) DO UPDATE SET complete=excluded.complete,updated_at=excluded.updated_at", (valid_day, int(complete), _now()),
            )
            self.set_state("day_complete_source:" + valid_day, "manual" if complete else "manual_incomplete")
            result = self.day_summary(valid_day)
            return result, {"table": "days", "day": valid_day, "before": before, "complete_source": before_source}
        return self._event(event_key, "mark_complete" if complete else "mark_incomplete", apply)

    def auto_complete_days(self, today) -> int:
        stamp = _day(today.isoformat() if isinstance(today, date) else today)
        changed = 0
        with self.transaction():
            days = [row[0] for row in self._db.execute(
                "SELECT DISTINCT day FROM meals WHERE day<? UNION "
                "SELECT day FROM days WHERE day<? ORDER BY day", (stamp, stamp))]
            for day in days:
                summary = self.day_summary(day)
                effective = self.effective_day_summary(day, today=stamp)
                if effective["complete"] != summary["complete"]:
                    self._db.execute(
                        "INSERT INTO days(day,complete,updated_at) VALUES(?,?,?) "
                        "ON CONFLICT(day) DO UPDATE SET complete=excluded.complete,updated_at=excluded.updated_at",
                        (day, int(effective["complete"]), _now()))
                    self.set_state("day_complete_source:" + day, effective["complete_source"])
                    changed += 1
            return changed

    def save_recipe(self, event_key, name, items, yield_g=None) -> dict:
        def apply():
            clean = validate_items(items)
            title = _text(name, "название рецепта", 300)
            ready = None if yield_g is None else number(yield_g, "готовый выход", 0.000001)
            cursor = self._db.execute(
                "INSERT INTO recipes(name,name_key,items,yield_g,created_at) VALUES(?,?,?,?,?)",
                (title, title.casefold(), _json(clean), ready, _now()),
            )
            result = self.get_recipe(cursor.lastrowid)
            return result, {"table": "recipes", "id": result["id"], "before": None}
        return self._event(event_key, "save_recipe", apply)

    def recipes(self) -> list[dict]:
        with self._lock:
            return [self._recipe(row) for row in self._db.execute(
                "SELECT * FROM recipes WHERE id IN "
                "(SELECT MAX(id) FROM recipes WHERE active=1 GROUP BY name_key) ORDER BY name_key"
            )]

    def get_recipe(self, id_or_name) -> dict | None:
        with self._lock:
            if isinstance(id_or_name, int) and not isinstance(id_or_name, bool):
                row = self._db.execute("SELECT * FROM recipes WHERE id=? AND active=1", (_id(id_or_name),)).fetchone()
            else:
                name = _text(id_or_name, "название рецепта", 300).casefold()
                row = self._db.execute(
                    "SELECT * FROM recipes WHERE name_key=? AND active=1 ORDER BY id DESC LIMIT 1", (name,)
                ).fetchone()
            return self._recipe(row)

    def add_weight(self, event_key, day, kg, body_fat_pct=None, source="manual") -> dict:
        def apply():
            valid_day = _day(day)
            weight = number(kg, "вес", 20, 500)
            fat = None if body_fat_pct is None else number(body_fat_pct, "процент жира", 1, 75)
            origin = _text(source, "источник", 200)
            now = _now()
            cursor = self._db.execute(
                "INSERT INTO weights(day,kg,body_fat_pct,source,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                (valid_day, weight, fat, origin, now, now),
            )
            result = dict(self._db.execute("SELECT * FROM weights WHERE id=?", (cursor.lastrowid,)).fetchone())
            self._weight_revision(result["id"], event_key, None, result)
            return result, {"table": "weights", "id": result["id"], "before": None}
        return self._event(event_key, "add_weight", apply)

    def _weight_revision(self, entry_id, event_key, before, after):
        self._db.execute(
            "INSERT INTO weight_revisions(weight_id,event_key,before,after,created_at) VALUES(?,?,?,?,?)",
            (entry_id, event_key, _json(before) if before is not None else None, _json(after), _now()),
        )

    def upsert_weight(
        self, event_key, external_id, day, kg, source="health_connect", body_fat_pct=None, *, match_id=None,
    ) -> dict:
        def apply():
            valid_day = _day(day)
            external = _text(external_id, "внешний номер измерения", 500)
            origin = _text(source, "источник", 200)
            weight = number(kg, "вес", 20, 500)
            fat = None if body_fat_pct is None else number(body_fat_pct, "процент жира", 1, 75)
            row = self._db.execute(
                "SELECT * FROM weights WHERE source=? AND external_id=?", (origin, external)
            ).fetchone()
            if match_id is not None:
                matched = self._db.execute("SELECT * FROM weights WHERE id=?", (match_id,)).fetchone()
                if (not matched or not matched["active"] or matched["source"] != origin
                        or matched["external_id"] not in {None, external}
                        or (row and row["id"] != match_id)):
                    raise ValueError("Нельзя объединить разные измерения веса")
                row = matched
            before = dict(row) if row else None
            now = _now()
            if before:
                entry_id = before["id"]
                self._db.execute(
                    "UPDATE weights SET day=?,kg=?,body_fat_pct=?,external_id=?,active=1,updated_at=? WHERE id=?",
                    (valid_day, weight, fat, external, now, entry_id),
                )
            else:
                cursor = self._db.execute(
                    "INSERT INTO weights(day,kg,body_fat_pct,source,external_id,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?)", (valid_day, weight, fat, origin, external, now, now),
                )
                entry_id = cursor.lastrowid
            result = dict(self._db.execute("SELECT * FROM weights WHERE id=?", (entry_id,)).fetchone())
            self._weight_revision(entry_id, event_key, before, result)
            return result, {"table": "weights", "id": entry_id, "before": before}
        return self._event(event_key, "upsert_weight", apply)

    def delete_external_weight(self, external_id, event_key, source="health_connect") -> dict:
        def apply():
            external = _text(external_id, "внешний номер измерения", 500)
            origin = _text(source, "источник", 200)
            row = self._db.execute(
                "SELECT * FROM weights WHERE source=? AND external_id=?", (origin, external)
            ).fetchone()
            if row is None:
                return {"id": None, "external_id": external, "source": origin,
                        "deleted": True, "active": 0}, None
            before = dict(row)
            if not before["active"]:
                return {**before, "deleted": True}, None
            self._db.execute("UPDATE weights SET active=0,updated_at=? WHERE id=?", (_now(), before["id"]))
            after = dict(self._db.execute("SELECT * FROM weights WHERE id=?", (before["id"],)).fetchone())
            self._weight_revision(before["id"], event_key, before, after)
            return {**after, "deleted": True}, {"table": "weights", "id": before["id"], "before": before}
        return self._event(event_key, "delete_external_weight", apply)

    def has_weight_on_day(self, day: date | str) -> bool:
        stamp = _day(day.isoformat() if isinstance(day, date) else day)
        with self._lock:
            return self._db.execute(
                "SELECT 1 FROM weights WHERE day=? AND active=1 LIMIT 1", (stamp,)
            ).fetchone() is not None

    def weights_for_day(self, day: date | str) -> list[dict]:
        stamp = _day(day.isoformat() if isinstance(day, date) else day)
        with self._lock:
            return [dict(row) for row in self._db.execute(
                "SELECT * FROM weights WHERE day=? AND active=1 ORDER BY id DESC", (stamp,)
            )]

    def get_weight(self, weight_id: int) -> dict | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM weights WHERE id=? AND active=1", (_id(weight_id),)).fetchone()
            return dict(row) if row else None

    def weights(self, limit=90) -> list[dict]:
        limit = int(number(limit, "лимит", 1, 10000))
        with self._lock:
            return [dict(row) for row in self._db.execute(
                "SELECT * FROM weights WHERE active=1 ORDER BY day DESC,id DESC LIMIT ?", (limit,)
            )]

    def add_activity(self, event_key, day, steps=None, active_kcal=None, minutes=None, source="manual") -> dict:
        def apply():
            valid_day = _day(day)
            origin = _text(source, "источник", 200)
            if steps is None and active_kcal is None and minutes is None:
                raise ValueError("Укажите шаги, активные калории или длительность")
            count = None if steps is None else number(steps, "шаги", 0, 150000)
            if count is not None:
                if not count.is_integer():
                    raise ValueError("Количество шагов должно быть целым")
                count = int(count)
            energy = None if active_kcal is None else number(active_kcal, "активные калории", 0, 20000)
            duration = None if minutes is None else number(minutes, "длительность", 0, 1440)
            row = self._db.execute("SELECT * FROM activities WHERE day=? AND source=?", (valid_day, origin)).fetchone()
            before = dict(row) if row else None
            if before:
                if before["active"]:
                    count = before["steps"] if steps is None else count
                    energy = before["active_kcal"] if active_kcal is None else energy
                    duration = before["minutes"] if minutes is None else duration
                self._db.execute(
                    "UPDATE activities SET steps=?,active_kcal=?,minutes=?,active=1,updated_at=? WHERE id=?",
                    (count, energy, duration, _now(), before["id"]),
                )
                entry_id = before["id"]
            else:
                now = _now()
                cursor = self._db.execute(
                    "INSERT INTO activities(day,steps,active_kcal,minutes,source,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                    (valid_day, count, energy, duration, origin, now, now),
                )
                entry_id = cursor.lastrowid
            result = dict(self._db.execute("SELECT * FROM activities WHERE id=?", (entry_id,)).fetchone())
            return result, {"table": "activities", "id": entry_id, "before": before}
        return self._event(event_key, "add_activity", apply)

    def activities(self, day) -> list[dict]:
        day = _day(day)
        with self._lock:
            return [dict(row) for row in self._db.execute(
                "SELECT * FROM activities WHERE day=? AND active=1 ORDER BY id", (day,)
            )]

    def change_goal(self, event_key, changes, day, *, manual=True) -> dict:
        if not isinstance(manual, bool):
            raise ValueError("manual: требуется true или false")
        def apply():
            stamp = _day(day.isoformat() if isinstance(day, date) else day)
            keys = GOAL_KEYS
            before = {key: self.profile()[key] for key in keys}
            previous_goal_revision = self.goal_revision()
            snapshot = self.get_state("target_snapshot:" + stamp)
            changed_day = self.get_state("goal_changed_day")
            profile = self.update_profile({key: changes[key] for key in keys})
            from foodbot.planning import snapshot_target
            snapshot_target(self, stamp, profile, overwrite=True)
            self.set_state("goal_changed_day", stamp)
            if manual:
                self.set_state("manual_goal_changed_day", stamp)
            result = {"profile": profile, "previous_profile": before, "event_key": event_key, "day": stamp}
            inverse = {"table": "profile", "before": before, "after": {key: profile[key] for key in keys},
                       "goal_revision": self.get_state("profile_goal_revision"), "day": stamp,
                       "previous_goal_revision": previous_goal_revision,
                       "snapshot": snapshot, "changed_day": changed_day}
            return result, inverse
        return self._event(event_key, "manual_goal" if manual else "agent_goal", apply)

    def can_undo_goal(self, event_key: str) -> bool:
        if not isinstance(event_key, str) or not event_key.strip() or len(event_key) > 500:
            return False
        with self._lock:
            row = self._db.execute(
                "SELECT inverse FROM events WHERE event_key=? AND undone=0 AND inverse IS NOT NULL",
                (event_key.strip(),),
            ).fetchone()
            if row is None:
                return False
            inverse = json.loads(row["inverse"])
            if inverse["table"] != "profile":
                return False
            return (self.goal_revision() == inverse.get("undo_goal_revision", inverse["goal_revision"])
                    and all(self.profile()[key] == value for key, value in inverse["after"].items()))

    def group_meal_events(self, event_key, child_keys):
        def apply():
            if not child_keys or len(set(child_keys)) != len(child_keys):
                raise ValueError("Нужен непустой список разных событий")
            for key in child_keys:
                row = self._db.execute("SELECT undone,inverse FROM events WHERE event_key=?", (key,)).fetchone()
                if not row or row["undone"] or not row["inverse"] or self.get_state("event_group:" + key):
                    raise ValueError("Событие нельзя включить в группу")
                self.set_state("event_group:" + key, event_key)
            return {"kind": "meal_changes", "children": child_keys}, {
                "table": "meal_changes", "before": None, "children": child_keys}
        return self._event(event_key, "meal_changes", apply)

    def undo(self, event_key, user_only=True, *, target_event_key=None) -> dict:
        def apply():
            if not isinstance(user_only, bool):
                raise ValueError("user_only: требуется true или false")
            restrictions = ""
            parameters = []
            if user_only:
                restrictions = " AND kind NOT IN ('upsert_weight','delete_external_weight')"
                restrictions += " AND " + " AND ".join(
                    "event_key NOT GLOB ?" for _ in EXTERNAL_EVENT_PREFIXES
                )
                parameters = [prefix + "*" for prefix in EXTERNAL_EVENT_PREFIXES]
            if target_event_key is not None:
                restrictions += " AND event_key=?"
                parameters.append(_text(target_event_key, "ключ отменяемого события", 500))
            else:
                restrictions += " AND NOT EXISTS (SELECT 1 FROM state WHERE key='event_group:' || events.event_key)"
            row = self._db.execute(
                "SELECT * FROM events WHERE undone=0 AND inverse IS NOT NULL"
                + restrictions + " ORDER BY seq DESC LIMIT 1", parameters,
            ).fetchone()
            if row is None:
                return {"kind": "undo", "action": None, "message": "Нечего отменять."}, None
            inverse = json.loads(row["inverse"])
            table, before = inverse["table"], inverse["before"]
            result = {"kind": "undo", "action": row["kind"], "event_key": row["event_key"]}
            if table == "meal_changes":
                result["changes"] = [self.undo(f"{event_key}:op:{index}", user_only=False, target_event_key=key)
                                     for index, key in enumerate(reversed(inverse["children"]))]
            elif table == "memory_facts":
                if before is None:
                    self._db.execute("DELETE FROM memory_facts WHERE key=?", (inverse["key"],))
                else:
                    self._db.execute("UPDATE memory_facts SET value=?,updated_at=? WHERE key=?",
                                     (before["value"], _now(), inverse["key"]))
            elif table == "meals":
                entry_id = inverse["id"]
                current = self.get_meal(entry_id)
                if before is None:
                    self._db.execute("UPDATE meals SET deleted=1,updated_at=? WHERE id=?", (_now(), entry_id))
                else:
                    self._db.execute(
                        "UPDATE meals SET day=?,description=?,items=?,recipe_id=?,deleted=?,updated_at=? WHERE id=?",
                        (before["day"], before["description"], _json(before["items"]), before["recipe_id"],
                         int(before["deleted"]), _now(), entry_id),
                    )
                result["entry"] = self.get_meal(entry_id)
                result["entry_id"] = entry_id
                self.delete_state("meal_presets:v1")
                self._revision(entry_id, event_key, current, result["entry"])
            elif table in {"recipes", "weights", "activities"}:
                entry_id = inverse["id"]
                current_weight = None
                if table == "weights":
                    current_weight = dict(self._db.execute("SELECT * FROM weights WHERE id=?", (entry_id,)).fetchone())
                if before is None:
                    self._db.execute(f"UPDATE {table} SET active=0 WHERE id=?", (entry_id,))
                elif table == "weights":
                    self._db.execute(
                        "UPDATE weights SET day=?,kg=?,body_fat_pct=?,active=?,updated_at=? WHERE id=?",
                        (before["day"], before["kg"], before["body_fat_pct"], before["active"], _now(), entry_id),
                    )
                elif table == "activities":
                    self._db.execute(
                        "UPDATE activities SET steps=?,active_kcal=?,minutes=?,active=?,updated_at=? WHERE id=?",
                        (before["steps"], before["active_kcal"], before["minutes"], before["active"], _now(), entry_id),
                    )
                if table == "weights":
                    after = dict(self._db.execute("SELECT * FROM weights WHERE id=?", (entry_id,)).fetchone())
                    self._weight_revision(entry_id, event_key, current_weight, after)
                result["entry_id"] = entry_id
            elif table == "days":
                complete = before["complete"] if before else 0
                self._db.execute("UPDATE days SET complete=?,updated_at=? WHERE day=?", (complete, _now(), inverse["day"]))
                if inverse.get("complete_source") is None:
                    self.delete_state("day_complete_source:" + inverse["day"])
                else:
                    self.set_state("day_complete_source:" + inverse["day"], inverse["complete_source"])
                result["day"] = inverse["day"]
            elif table == "profile":
                if (self.goal_revision() != inverse.get("undo_goal_revision", inverse["goal_revision"]) or
                        any(self.profile()[key] != value for key, value in inverse["after"].items())):
                    raise ValueError("Норма уже менялась после этого отчёта; старый откат не применяется")
                result["profile"] = self.update_profile(before)
                previous = self._db.execute(
                    "SELECT seq,inverse FROM events WHERE seq<? AND undone=0 "
                    "AND kind IN ('manual_goal','agent_goal') AND inverse IS NOT NULL ORDER BY seq DESC LIMIT 1",
                    (row["seq"],),
                ).fetchone()
                if previous:
                    previous_inverse = json.loads(previous["inverse"])
                    previous_revision = previous_inverse.get("undo_goal_revision", previous_inverse["goal_revision"])
                    if (previous_revision == inverse.get("previous_goal_revision", inverse["goal_revision"] - 1)
                            and previous_inverse["after"] == before):
                        previous_inverse["undo_goal_revision"] = self.goal_revision()
                        self._db.execute("UPDATE events SET inverse=? WHERE seq=?",
                                         (_json(previous_inverse), previous["seq"]))
                self.set_state("manual_goal_changed_day", datetime.now(ZoneInfo(self.profile()["timezone"])).date().isoformat())
                stamp = inverse["day"]
                if inverse["snapshot"] is None:
                    self.delete_state("target_snapshot:" + stamp)
                else:
                    self.set_state("target_snapshot:" + stamp, inverse["snapshot"])
                if inverse["changed_day"] is None:
                    self.delete_state("goal_changed_day")
                else:
                    self.set_state("goal_changed_day", inverse["changed_day"])
                undone_at = _now()
                self.set_state("agent_goal_undone:" + row["event_key"], undone_at)
                outcome_key = "agent_goal_outcome:" + row["event_key"]
                outcome = self.get_state(outcome_key)
                if outcome:
                    self.set_state(outcome_key, {**outcome, "undone_at": undone_at})
                archive = self.get_state("report_archive:v1", [])
                for report in archive:
                    outcome = report.get("agent_outcome", {})
                    if outcome.get("event_key") == row["event_key"]:
                        outcome["undone_at"] = undone_at
                if archive:
                    self.set_state("report_archive:v1", archive)
            else:
                raise ValueError("Неизвестный тип операции отмены")
            self._db.execute("UPDATE events SET undone=1 WHERE seq=?", (row["seq"],))
            return result, None
        return self._event(event_key, "undo", apply)

    def export_data(self) -> dict:
        from foodbot.app_settings import get_app_settings
        from foodbot.product_memory import ProductMemory
        with self._transaction():
            recipes = [self._recipe(row) for row in self._db.execute("SELECT * FROM recipes ORDER BY id")]
            meals = [self._meal(row) for row in self._db.execute("SELECT * FROM meals ORDER BY id")]
            revisions = []
            for row in self._db.execute("SELECT * FROM meal_revisions ORDER BY id"):
                item = dict(row)
                item["before"] = json.loads(item["before"]) if item["before"] else None
                item["after"] = json.loads(item["after"])
                revisions.append(item)
            weight_revisions = []
            for row in self._db.execute("SELECT * FROM weight_revisions ORDER BY id"):
                item = dict(row)
                item["before"] = json.loads(item["before"]) if item["before"] else None
                item["after"] = json.loads(item["after"])
                weight_revisions.append(item)
            return {
                "schema_version": SCHEMA_VERSION, "exported_at": _now(), "profile": self.profile(),
                "home_batches": self.get_state("home_batches:v1", {
                    "version": 1, "next_id": 1, "batches": {}, "consumptions": {}, "events": {},
                }),
                "calorie_banks": [self.get_state(f"bank_plan:{plan_id}")
                                  for plan_id in self.get_state("bank_plans", [])],
                "verified_products": ProductMemory(self).export(),
                "purchases": self.get_state("purchases:v1", []), "meal_presets": self.get_state("meal_presets:v1", {}),
                "pending": self.get_state("pending"),
                "pending_queue": self.get_state("pending_queue", []),
                "reports": self.get_state("report_archive:v1", []),
                "app_settings": get_app_settings(self),
                "weekly_budget_state": {row["key"]: json.loads(row["value"]) for row in
                                        self._db.execute("SELECT key,value FROM state WHERE key LIKE 'weekly_budget:%' OR key LIKE 'weekly_budget_revision:%' OR key LIKE 'daily_review:%' OR key LIKE 'coaching_plan:%' OR key LIKE 'coaching_plan_revision:%' OR key LIKE 'coaching_progress:%' OR key LIKE 'meal_suggestions:%' ORDER BY key")},
                "meals": meals, "meal_revisions": revisions, "recipes": recipes,
                "food_inputs": [self._food_input(row) for row in self._db.execute("SELECT * FROM food_inputs ORDER BY created_at,event_key")],
                "retry_jobs": [{**dict(row), "payload": json.loads(row["payload"])} for row in
                               self._db.execute("SELECT * FROM retry_jobs ORDER BY created_at,event_key")],
                "weights": [dict(row) for row in self._db.execute("SELECT * FROM weights WHERE active=1 ORDER BY id")],
                "weight_revisions": weight_revisions,
                "activities": [dict(row) for row in self._db.execute("SELECT * FROM activities ORDER BY id")],
                "days": [dict(row) for row in self._db.execute("SELECT * FROM days ORDER BY day")],
                "daily_targets": {row["key"].removeprefix("target_snapshot:"): json.loads(row["value"]) for row in
                                  self._db.execute("SELECT key,value FROM state WHERE key LIKE 'target_snapshot:%' ORDER BY key")},
                "conversation": [dict(row) for row in self._db.execute("SELECT * FROM conversation ORDER BY id")],
                "memory_facts": [{**dict(row), "value": json.loads(row["value"])} for row in self._db.execute("SELECT * FROM memory_facts ORDER BY key")],
                "memory_fact_revisions": [{**dict(row), "before_value": json.loads(row["before_value"]) if row["before_value"] is not None else None,
                                           "after_value": json.loads(row["after_value"])} for row in self._db.execute("SELECT * FROM memory_fact_revisions ORDER BY id")],
            }

    def backup(self, path: str | Path):
        destination = Path(path).expanduser().resolve()
        if self.path != ":memory:" and destination == Path(self.path):
            raise ValueError("Резервная копия должна находиться в другом файле")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if self._db.in_transaction:
                raise ValueError("Нельзя создавать резервную копию внутри незавершённой транзакции")
            _private_file(destination)
            if self.path == ":memory:":
                with closing(sqlite3.connect(destination)) as target:
                    self._db.backup(target)
                return
        with closing(self._read_connection()) as source, closing(sqlite3.connect(destination)) as target:
            source.backup(target, pages=128)
