from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from datetime import datetime
from pathlib import PurePath

MAX_BYTES = 2_000_000
MAX_ROWS = 10_000
_HEADERS = {
    "date": "day", "day": "day", "дата": "day",
    "weight_kg": "kg", "weight": "kg", "вес": "kg", "вес_кг": "kg", "weight_(kg)": "kg",
    "body_fat_pct": "body_fat_pct", "body_fat": "body_fat_pct", "жир": "body_fat_pct", "жир_%": "body_fat_pct",
    "steps": "steps", "шаги": "steps", "step_count": "steps",
    "active_kcal": "active_kcal", "active_calories": "active_kcal", "активные_ккал": "active_kcal",
    "minutes": "minutes", "active_minutes": "minutes", "минуты": "minutes",
    "source": "source", "источник": "source",
}


def _header(value: str) -> str:
    return re.sub(r"\s+", "_", value.strip().lower().replace("ё", "е"))


def _day(value: str) -> str:
    value = value.strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            result = datetime.strptime(value, fmt).date()
            if not 1970 <= result.year <= 2100:
                break
            return result.isoformat()
        except ValueError:
            pass
    raise ValueError("Дата должна быть в формате ГГГГ-ММ-ДД или ДД.ММ.ГГГГ")


def _optional(value, minimum: float, maximum: float, *, integer: bool = False):
    if value is None or str(value).strip() == "":
        return None
    if isinstance(value, bool):
        raise ValueError("В числовом поле указано логическое значение")
    try:
        result = float(str(value).strip().replace("\u00a0", "").replace(" ", "").replace(",", "."))
    except (TypeError, ValueError) as exc:
        raise ValueError("Некорректное число") from exc
    if not math.isfinite(result) or not minimum <= result <= maximum or integer and not result.is_integer():
        raise ValueError("Число вне допустимого диапазона")
    return int(result) if integer else result


def _event(kind: str, record: dict) -> dict:
    encoded = json.dumps({"kind": kind, **record}, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return {**record, "event_key": "import:" + hashlib.sha256(encoded).hexdigest()}


def _records(row: dict, default_source: str) -> tuple[dict | None, dict | None]:
    day = _day(str(row.get("day", "")))
    source = str(row.get("source") or default_source).strip()
    if len(source) > 100 or not source or any(ord(c) < 32 for c in source):
        raise ValueError("Некорректный источник")
    kg = _optional(row.get("kg"), 20, 350)
    fat = _optional(row.get("body_fat_pct"), 1, 75)
    steps = _optional(row.get("steps"), 0, 150_000, integer=True)
    active = _optional(row.get("active_kcal"), 0, 10_000)
    minutes = _optional(row.get("minutes"), 0, 1440)
    if fat is not None and kg is None:
        raise ValueError("Процент жира требует веса в той же строке")
    weight = _event("weight", {"day": day, "kg": kg, "body_fat_pct": fat, "source": source}) if kg is not None else None
    activity = _event("activity", {"day": day, "steps": steps, "active_kcal": active, "minutes": minutes, "source": source}) if any(x is not None for x in (steps, active, minutes)) else None
    if weight is None and activity is None:
        raise ValueError("В строке нет веса или активности; общий расход не считается активными калориями")
    return weight, activity


def _append_unique(result: dict, seen: set, weight: dict | None, activity: dict | None):
    for key, item in (("weights", weight), ("activities", activity)):
        if item is not None and item["event_key"] not in seen:
            seen.add(item["event_key"])
            result[key].append(item)


def parse_csv(data: bytes) -> dict[str, list[dict]]:
    if not isinstance(data, bytes) or not data or len(data) > MAX_BYTES:
        raise ValueError("CSV должен быть непустым и не больше 2 МБ")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("Сохрани CSV в кодировке UTF-8") from exc
    if "\x00" in text:
        raise ValueError("В CSV обнаружены недопустимые символы")
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t")
    except csv.Error:
        first_line = text.splitlines()[0] if text.splitlines() else ""
        dialect = csv.excel_tab if "\t" in first_line else csv.excel
        if ";" in first_line:
            dialect = csv.excel()
            dialect.delimiter = ";"
    result: dict[str, list[dict]] = {"weights": [], "activities": []}
    seen: set[str] = set()
    try:
        reader = csv.reader(io.StringIO(text, newline=""), dialect=dialect, strict=True)
        headers = next(reader, [])
        if not headers or len(headers) > 100:
            raise ValueError("Нет заголовка CSV")
        mapped = [_HEADERS.get(_header(h)) for h in headers]
        present = [h for h in mapped if h is not None]
        if "day" not in present or not any(h in present for h in ("kg", "steps", "active_kcal", "minutes")):
            raise ValueError("Нужны столбец date и вес или активность")
        if len(present) != len(set(present)):
            raise ValueError("В CSV повторяются столбцы с одинаковым назначением")
        count = 0
        for cells in reader:
            if not cells or not any(c.strip() for c in cells):
                continue
            count += 1
            if count > MAX_ROWS:
                raise ValueError("В CSV больше 10000 строк")
            if len(cells) != len(headers):
                raise ValueError(f"Строка {reader.line_num}: число полей отличается от заголовка")
            row = {key: value for key, value in zip(mapped, cells) if key is not None}
            try:
                weight, activity = _records(row, "csv")
            except ValueError as exc:
                raise ValueError(f"Строка {reader.line_num}: {exc}") from exc
            _append_unique(result, seen, weight, activity)
        if count == 0:
            raise ValueError("В CSV нет записей")
    except csv.Error as exc:
        raise ValueError("CSV повреждён: проверь кавычки и разделитель") from exc
    return result


def parse_health_export(data: bytes, filename: str) -> dict[str, list[dict]]:
    suffix = PurePath(filename).suffix.lower()
    if suffix in (".csv", ".tsv"):
        return parse_csv(data)
    if suffix != ".json":
        raise ValueError("Поддерживаются CSV, TSV и JSON с полями weights/activities")
    if not isinstance(data, bytes) or not data or len(data) > MAX_BYTES:
        raise ValueError("Экспорт должен быть непустым и не больше 2 МБ")
    try:
        payload = json.loads(data.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Не удалось прочитать JSON в UTF-8") from exc
    if not isinstance(payload, dict) or not set(payload).issubset({"weights", "activities"}) or not payload:
        raise ValueError("JSON должен содержать только списки weights и activities")
    result: dict[str, list[dict]] = {"weights": [], "activities": []}
    seen: set[str] = set()
    count = 0
    for kind in ("weights", "activities"):
        records = payload.get(kind, [])
        if not isinstance(records, list):
            raise ValueError(f"Поле {kind} должно быть списком")
        for record in records:
            count += 1
            if count > MAX_ROWS or not isinstance(record, dict):
                raise ValueError("Некорректная запись или больше 10000 строк")
            allowed = {"day", "date", "source", "event_key", "id", "created_at", "kg", "weight_kg", "body_fat_pct"} if kind == "weights" else {"day", "date", "source", "event_key", "id", "created_at", "steps", "active_kcal", "minutes"}
            if set(record) - allowed:
                raise ValueError(f"Неизвестные поля в {kind}")
            row = {**record, "day": record.get("day", record.get("date", ""))}
            if "weight_kg" in record:
                row["kg"] = record["weight_kg"]
            weight, activity = _records(row, "json")
            if kind == "weights" and weight is None or kind == "activities" and activity is None:
                raise ValueError(f"Не хватает значений в {kind}")
            _append_unique(result, seen, weight, activity)
    if not count:
        raise ValueError("В экспорте нет записей")
    return result
