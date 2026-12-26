import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path


def resources(store):
    signals = []
    pressure = {}
    for name, kind, limit in [("memory", "full", 5), ("io", "full", 35), ("cpu", "some", 90)]:
        try:
            line = next(
                row
                for row in Path("/proc/pressure", name).read_text().splitlines()
                if row.startswith(kind + " ")
            )
            pressure[name] = float(line.split("avg10=")[1].split()[0])
            if pressure[name] >= limit:
                signals.append(name)
        except (OSError, ValueError, StopIteration, IndexError):
            continue
    if store.path != ":memory:":
        try:
            if shutil.disk_usage(Path(store.path).parent).free < max(
                512 * 1024**2, 4 * Path(store.path).stat().st_size
            ):
                signals.append("disk")
        except OSError:
            signals.append("disk_unknown")
    return {"pressure_10s": pressure, "alerts": signals}


def check_restored(db):
    if (
        db.execute("pragma quick_check").fetchall() != [("ok",)]
        or db.execute("pragma foreign_key_check").fetchone()
    ):
        raise ValueError("Нарушена целостность резервного дневника")
    for query in (
        "SELECT key,value FROM state",
        "SELECT event_key,result FROM events",
        "SELECT day,items FROM meals",
        "SELECT kg,day FROM weights",
        "SELECT state,event_key FROM retry_jobs",
    ):
        db.execute(query + " LIMIT 1").fetchone()
    for row in db.execute("SELECT items FROM meals"):
        if not isinstance(json.loads(row[0]), list):
            raise ValueError("Недоступен состав записи")


def restore_copy(path):
    with (
        closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as src,
        closing(sqlite3.connect(":memory:")) as restored,
    ):
        src.backup(restored, pages=128)
        check_restored(restored)


def publish_backup(store, destination):
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".verify-") as scratch:
        copy = Path(scratch) / "snapshot.sqlite3"
        store.backup(copy)
        os.chmod(copy, 0o600)
        restore_copy(copy)
        with copy.open("rb") as file:
            os.fsync(file.fileno())
        os.replace(copy, destination)
        fd = os.open(destination.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def backup_health(store, now):
    info = store.get_state("ops:backup", {})
    stamp = info.get("last_verified")
    age = max(0, int((now - datetime.fromisoformat(stamp)).total_seconds())) if stamp else None
    status = "unobserved" if age is None else "stale" if age > 12 * 3600 else "verified"
    if info.get("failures"):
        status = "failed"
    return {"status": status, "age_seconds": age, "failures": info.get("failures", 0)}


def local_backup(store, day, folder):
    destination = folder / f"foodbot-{day}.sqlite3"
    try:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        publish_backup(store, destination)
    except (OSError, sqlite3.Error, ValueError):
        previous = store.get_state("ops:backup", {})
        previous["failures"] = previous.get("failures", 0) + 1
        store.set_state("ops:backup", previous)
        raise
    store.set_state("ops:backup", {"last_verified": datetime.now(UTC).isoformat(), "failures": 0})
    for old in sorted(folder.glob("foodbot-????-??-??.sqlite3"))[:-30]:
        old.unlink()
