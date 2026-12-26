from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import tarfile
from contextlib import closing
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory

from foodbot.accounts import MEMBERS_STATE
from foodbot.safekeeping import publish_backup, restore_copy
from foodbot.storage import Store

SNAPSHOT_NAME = re.compile(r"foodbot-offsite-\d{4}-\d{2}-\d{2}\.(?:sqlite3|tar\.gz)$")


def guest_backup_files(database_copy: Path, data_dir: Path, scratch: Path):
    accounts = data_dir / "accounts"
    if accounts.is_symlink():
        raise ValueError("Каталог личных дневников не может быть ссылкой")
    if not accounts.is_dir():
        return

    with closing(sqlite3.connect(database_copy.resolve().as_uri() + "?mode=ro", uri=True)) as copy:
        registry = copy.execute("SELECT value FROM state WHERE key=?", (MEMBERS_STATE,)).fetchone()
    for user_id in dict.fromkeys(json.loads(registry[0]) if registry else []):
        if type(user_id) is not int or user_id <= 0:
            raise ValueError("Некорректный идентификатор личного дневника")
        folder = accounts / str(user_id)
        scale = folder / "scale"
        source = folder / "foodbot.sqlite3"
        sidecars = [source.with_name(source.name + suffix) for suffix in ("-wal", "-shm", "-journal")]
        if any(path.is_symlink() for path in (folder, scale, source, *sidecars)):
            raise ValueError("Личный дневник не может содержать ссылки на резервируемые файлы")
        if not source.exists():
            continue
        if not source.is_file() or any(path.exists() and not path.is_file() for path in sidecars):
            raise ValueError("Некорректный файл личного дневника")
        destination = scratch / f"{user_id}.sqlite3"
        destination.touch(mode=0o600)
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as reader:
            with closing(sqlite3.connect(destination)) as target:
                reader.backup(target)
                if target.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("Не удалось проверить снимок личного дневника")
        prefix = f"accounts/{user_id}/"
        yield destination, prefix + "foodbot.sqlite3"
        destination.unlink()
        yield scale / "xiaomi-cloud.json", prefix + "scale/xiaomi-cloud.json"


def verify_bundle(archive):

    seen = set()
    expected = {"foodbot.sqlite3"}
    with TemporaryDirectory(prefix=".restore-", dir=archive.parent) as scratch, tarfile.open(archive, "r:gz") as bundle:
        for member in bundle:
            if not member.isfile() or member.name in seen:
                raise ValueError("Повреждён состав архива")
            seen.add(member.name)
            if not member.name.endswith(".sqlite3"):
                continue
            if not re.fullmatch(r"(?:accounts/[1-9][0-9]*/)?foodbot\.sqlite3", member.name):
                raise ValueError("Неизвестный дневник в архиве")
            copy = Path(scratch) / "diary.sqlite3"
            with bundle.extractfile(member) as source, copy.open("xb") as target:
                shutil.copyfileobj(source, target)
            restore_copy(copy)
            if member.name == "foodbot.sqlite3":
                with closing(sqlite3.connect(copy.resolve().as_uri()+"?mode=ro",uri=True)) as db:
                    row = db.execute("SELECT value FROM state WHERE key=?", (MEMBERS_STATE,)).fetchone()
                    expected.update(f"accounts/{uid}/foodbot.sqlite3" for uid in (json.loads(row[0]) if row else []))
            copy.unlink()
    if expected != {name for name in seen if name.endswith(".sqlite3")}:
        raise ValueError("Список дневников в архиве не совпадает с зарегистрированными профилями")
    return len(expected)


def bundle_backup(database_copy: Path, data_dir: Path) -> Path:
    archive = database_copy.with_suffix(".tar.gz")
    temporary = archive.with_name("." + archive.name + ".tmp")
    names = ("xiaomi-pairing.json", "xiaomi-cloud.json", "bridge.env", "config.yaml", "compose.yaml")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            with (tarfile.open(fileobj=stream, mode="w:gz") as output,
                  TemporaryDirectory(prefix="foodbot-snapshot-", dir=archive.parent) as scratch):
                paths = [(database_copy, "foodbot.sqlite3")]
                paths.extend((data_dir / "scale" / name, "scale/" + name) for name in names)
                for path, name in chain(paths, guest_backup_files(database_copy, data_dir, Path(scratch))):
                    if path.is_symlink():
                        raise ValueError("Резервная копия не принимает ссылки вместо конфигурации")
                    if not path.exists():
                        continue
                    info = output.gettarinfo(str(path), arcname=name)
                    if not info.isfile():
                        raise ValueError("Резервируемая конфигурация должна быть файлом")
                    info.mode, info.uid, info.gid, info.uname, info.gname = 0o600, 0, 0, "", ""
                    with path.open("rb") as source:
                        output.addfile(info, source)
            stream.flush()
            os.fsync(stream.fileno())
        verify_bundle(temporary)
        os.replace(temporary, archive)
        os.chmod(archive, 0o600)
        return archive
    finally:
        temporary.unlink(missing_ok=True)


def prune_snapshots(folder: Path, keep=30):
    for suffix in (".sqlite3", ".tar.gz"):
        files = sorted(path for path in folder.glob("foodbot-offsite-*")
                       if path.is_file() and not path.is_symlink() and SNAPSHOT_NAME.fullmatch(path.name) and path.name.endswith(suffix))
        for path in files[:-keep]:
            path.unlink()


def main():
    os.umask(0o077)
    from foodbot.config import load_settings
    load_settings()
    database = Path(os.environ.get("FOODBOT_DB", "data/foodbot.sqlite3"))
    if not database.is_file():
        raise SystemExit("Database does not exist")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    destination = database.parent / "backups" / f"foodbot-offsite-{stamp}.sqlite3"
    store = Store(database)
    try:
        destination.parent.mkdir(exist_ok=True, mode=0o700)
        publish_backup(store, destination)
    finally:
        store.close()
    with sqlite3.connect(f"file:{destination}?mode=ro", uri=True) as copy:
        if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise SystemExit("Backup integrity check failed")
    bundle = bundle_backup(destination, database.parent)
    host = os.environ.get("FOODBOT_BACKUP_HOST", "")
    folder = os.environ.get("FOODBOT_BACKUP_FOLDER", "")
    if not host and not folder:
        prune_snapshots(destination.parent)
        print("Локальный архив создан и проверен. Отправка на другой сервер выключена.")
        return
    if not re.fullmatch(r"[A-Za-z0-9_.@:-]+", host) or host.startswith("-") or not folder.startswith("/") or "\n" in folder:
        raise SystemExit("Invalid backup destination")
    quoted = shlex.quote(folder)
    options = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    subprocess.run(["ssh", *options, host, f"umask 077; mkdir -p {quoted}; chmod 700 {quoted}"], check=True, timeout=30)
    for path in (destination, bundle):
        incoming = folder + "/.incoming-" + path.name
        subprocess.run(["scp", *options, str(path), f"{host}:{shlex.quote(incoming)}"], check=True, timeout=60)
        subprocess.run(["ssh", *options, host,
                        f"chmod 600 {shlex.quote(incoming)} && mv {shlex.quote(incoming)} {shlex.quote(folder + '/' + path.name)}"],
                       check=True, timeout=30)
    rotation = ("from pathlib import Path;import re,sys;p=Path(sys.argv[1]);"
                "pat=re.compile(r'foodbot-offsite-\\d{4}-\\d{2}-\\d{2}\\.(?:sqlite3|tar\\.gz)$');"
                "groups=[[x for x in sorted(p.iterdir()) if x.is_file() and not x.is_symlink() and pat.fullmatch(x.name) "
                "and x.name.endswith(s)] for s in ('.sqlite3','.tar.gz')];"
                "[x.unlink() for group in groups for x in group[:-30]]")
    subprocess.run(["ssh", *options, host, "python3 -c " + shlex.quote(rotation) + " " + quoted], check=True, timeout=30)
    prune_snapshots(destination.parent)
    print("SQLite and private scale configuration backed up; offsite retention checked")


if __name__ == "__main__":
    main()
