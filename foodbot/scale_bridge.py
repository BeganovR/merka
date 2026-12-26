from __future__ import annotations

import argparse
import asyncio
import base64
import fcntl
import hashlib
import json
import logging
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .config import Config, load_settings

LOG = logging.getLogger(__name__)
MAX_LINE = 65536


class BridgeError(ValueError):
    pass


def atomic_json(path: Path, data: dict):
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, ensure_ascii=False, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


class ScaleBridge:
    def __init__(self, config: Config, source: Path, cursor: Path):
        if config.ingest_host not in {"127.0.0.1", "::1"}:
            raise BridgeError("Мост отправляет данные только на loopback")
        if not config.ingest_token:
            raise BridgeError("Ключ импорта не настроен")
        if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", config.scale_mac.upper()):
            raise BridgeError("Нужен закреплённый MAC личных весов")
        self.config, self.source, self.cursor = config, source, cursor
        self.quarantine = source.parent / "quarantine.jsonl"
        host = "[::1]" if config.ingest_host == "::1" else "127.0.0.1"
        self.url = f"http://{host}:{config.ingest_port}/ingest/scale"
        self.state = json.loads(cursor.read_text()) if cursor.exists() else None
        if self.state is not None and not isinstance(self.state, dict):
            raise BridgeError("Курсор повреждён; восстанови резервную копию")
        if self.state is not None and self.state.get("source") != str(source.resolve()):
            raise BridgeError("Курсор относится к другому JSONL")
        if self.state is not None:
            expected = {"mac": config.scale_mac.upper(), "owner": config.owner_id}
            if self.state.get("identity") != expected:
                raise BridgeError("Курсор относится к другим весам или владельцу")
            if any(type(self.state.get(key)) is not int or self.state[key] < 0
                   for key in ("dev", "ino", "offset")):
                raise BridgeError("Курсор повреждён; восстанови резервную копию")
            if not re.fullmatch(r"[0-9a-f]{64}", str(self.state.get("anchor", ""))):
                raise BridgeError("Курсор повреждён; восстанови резервную копию")
            completed = self.state.get("completed")
            if not isinstance(completed, list) or any(
                    not isinstance(item, list) or len(item) != 2
                    or any(type(x) is not int or x < 0 for x in item) for item in completed):
                raise BridgeError("Курсор повреждён; восстанови резервную копию")

    def _save(self, stat, offset: int, anchor: str):
        completed = self.state.get("completed", []) if self.state else []
        self.state = {"source": str(self.source.resolve()), "dev": stat.st_dev,
                      "ino": stat.st_ino, "offset": offset, "anchor": anchor, "completed": completed,
                      "identity": {"mac": self.config.scale_mac.upper(), "owner": self.config.owner_id}}
        atomic_json(self.cursor, self.state)

    def _segments(self):
        found = []
        for path in [self.source, *self.source.parent.glob(self.source.name + ".*")]:
            try:
                if path.is_file() and not path.is_symlink():
                    found.append((path.stat().st_mtime_ns, path))
            except FileNotFoundError:
                continue
        return [path for _, path in sorted(found)]

    def _locate(self):
        if not self.state:
            segments = self._segments()
            return segments[0] if segments else None
        for path in self._segments():
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue
            if (stat.st_dev, stat.st_ino) == (self.state["dev"], self.state["ino"]):
                return path
        raise BridgeError("Файл с неподтверждённым курсором исчез; восстанови архив ротации")

    @staticmethod
    def _anchor(stream, offset):
        stream.seek(max(0, offset - 128))
        return hashlib.sha256(stream.read(min(offset, 128))).hexdigest()

    def _payload(self, line: bytes):
        try:
            row = json.loads(line, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            if not isinstance(row, dict):
                raise ValueError
            if not isinstance(row.get("user"), str):
                raise ValueError
            if row["user"] != str(self.config.owner_id):
                return None
            stamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
            kg = row["weight"]
            if (stamp.tzinfo is None or stamp.year < 2000
                    or isinstance(kg, bool) or not isinstance(kg, (float, int))):
                raise ValueError
            if not math.isfinite(kg) or not 20 <= kg <= 500:
                raise ValueError
            fat = row.get("body_fat_pct", row.get("bodyFatPercent"))
            if fat is not None and (isinstance(fat, bool) or not isinstance(fat, (int, float)) or
                                    not math.isfinite(fat) or not 1 <= fat <= 75):
                raise ValueError
            stamp = stamp.astimezone(timezone.utc).isoformat()
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
            raise BridgeError("Некорректная строка JSONL; курсор сохранён до неё") from None
        mac = self.config.scale_mac.upper()
        identity = json.dumps([stamp, mac, float(kg)] + ([float(fat)] if fat is not None else []), separators=(",", ":"))
        payload = {"event_id": hashlib.sha256(identity.encode()).hexdigest(), "timestamp": stamp,
                   "weight": float(kg), "mac": mac, "user": str(self.config.owner_id)}
        if fat is not None:
            payload["body_fat_pct"] = float(fat)
        from .body_metrics import clean_metrics
        if metrics := clean_metrics(row):
            payload["metrics"] = metrics
        return payload

    def _quarantine(self, line, reason, path, offset):
        record = {"source": path.name, "offset": offset, "reason": reason,
                  "timestamp": datetime.now(timezone.utc).isoformat(),
                  "sha256": hashlib.sha256(line).hexdigest(), "raw_base64": base64.b64encode(line).decode("ascii")}
        data = (json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n").encode()
        fd = os.open(self.quarantine, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "ab") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(self.quarantine.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _quarantine_oversized(self, stream, first, path, offset):
        digest = hashlib.sha256(first)
        block = first
        while not block.endswith(b"\n"):
            block = stream.readline(MAX_LINE)
            if not block:
                return None
            digest.update(block)
        end = stream.tell()
        record = {"source": path.name, "offset": offset, "reason": "oversized_line",
                  "timestamp": datetime.now(timezone.utc).isoformat(), "sha256": digest.hexdigest()}
        prefix = (json.dumps(record, ensure_ascii=False)[:-1] + ',"raw_base64":"').encode()
        fd = os.open(self.quarantine, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "ab") as target:
            os.fchmod(target.fileno(), 0o600)
            target.write(prefix)
            stream.seek(offset)
            remaining = end - offset
            while remaining:
                block = stream.read(min(49152, remaining))
                if not block:
                    raise BridgeError("JSONL изменился во время карантина; курсор сохранён")
                target.write(base64.b64encode(block))
                remaining -= len(block)
            target.write(b'"}\n')
            target.flush()
            os.fsync(target.fileno())
        directory = os.open(self.quarantine.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return end

    async def run_once(self, client: httpx.AsyncClient, limit=1000):
        sent = 0
        for _ in range(limit):
            path = self._locate()
            if path is None:
                return sent
            with path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                offset = self.state["offset"] if self.state else 0
                if stat.st_size < offset or (self.state and self._anchor(stream, offset) != self.state["anchor"]):
                    raise BridgeError("Обнаружено обрезание JSONL; copytruncate не поддерживается")
                if self.state is None:
                    self._save(stat, 0, self._anchor(stream, 0))
                stream.seek(offset)
                line = stream.readline(MAX_LINE + 1)
                if len(line) > MAX_LINE:
                    end = self._quarantine_oversized(stream, line, path, offset)
                    if end is None:
                        return sent
                    self._save(stat, end, self._anchor(stream, end))
                    continue
                if not line:
                    try:
                        current = self.source.stat()
                    except FileNotFoundError:
                        return sent
                    if (current.st_dev, current.st_ino) != (stat.st_dev, stat.st_ino):
                        self.state["completed"].append([stat.st_dev, stat.st_ino])
                        pending = [p for p in self._segments()
                                   if [p.stat().st_dev, p.stat().st_ino] not in self.state["completed"]]
                        if not pending:
                            return sent
                        with pending[0].open("rb") as new:
                            self._save(os.fstat(new.fileno()), 0, self._anchor(new, 0))
                        continue
                    return sent
                if not line.endswith(b"\n"):
                    return sent
                try:
                    payload = self._payload(line) if line.strip() else None
                except BridgeError:
                    self._quarantine(line, "invalid_json_or_measurement", path, offset)
                    offset += len(line)
                    self._save(stat, offset, self._anchor(stream, offset))
                    continue
                if payload is not None:
                    response = await client.post(self.url, json=payload,
                                                 follow_redirects=False,
                                                 headers={"Authorization": "Bearer " + self.config.ingest_token})
                    if response.status_code in {400, 422}:
                        self._quarantine(line, f"ingest_http_{response.status_code}", path, offset)
                        offset += len(line)
                        self._save(stat, offset, self._anchor(stream, offset))
                        continue
                    if not 200 <= response.status_code < 300:
                        raise BridgeError(f"Импорт отклонён HTTP {response.status_code}; строка сохранена")
                    sent += 1
                offset += len(line)
                self._save(stat, offset, self._anchor(stream, offset))
        return sent

    async def run(self, once=False):
        backoff = 2
        async with httpx.AsyncClient(timeout=20, trust_env=False, follow_redirects=False) as client:
            while True:
                try:
                    await self.run_once(client)
                    backoff = 2
                except (BridgeError, httpx.HTTPError, OSError):
                    LOG.warning("Импорт весов приостановлен; неподтверждённые строки сохранены")
                    if once:
                        return 1
                    backoff = min(backoff * 2, 60)
                if once:
                    return 0
                await asyncio.sleep(backoff)


def main():
    load_settings()
    parser = argparse.ArgumentParser(description="Локальный JSONL-мост S400")
    parser.add_argument("--input", type=Path, default=os.environ.get("FOODBOT_SCALE_JSONL"))
    parser.add_argument("--cursor", type=Path, default=os.environ.get("FOODBOT_SCALE_CURSOR"))
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.input is None or args.cursor is None:
        parser.error("Нужны --input и --cursor либо FOODBOT_SCALE_JSONL/CURSOR")
    logging.basicConfig(level=logging.WARNING)
    try:
        bridge = ScaleBridge(Config.from_env(), args.input, args.cursor)
        lock_path = args.cursor.with_name(args.cursor.name + ".lock")
        fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as lock:
            os.fchmod(lock.fileno(), 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return asyncio.run(bridge.run(args.once))
    except (ValueError, OSError):
        LOG.error("Проверь закрытую конфигурацию моста; запуск не выполнен")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
