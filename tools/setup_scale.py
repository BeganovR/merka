from __future__ import annotations

import argparse
import getpass
import grp
import json
import math
import os
import re
import shutil
import sys
from datetime import date, datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from foodbot.scale_bridge import atomic_json  # noqa: E402

IMAGE = ("ghcr.io/kristianp26/ble-scale-sync:1.40.0@sha256:"
         "108a23cf9926a90234f0903bb7c58fa436c594ea25d9868e8a63e99d9cfc7ae6")


def prepare(data_dir: Path, *, mac: str, bind_key: str, owner_id: int, birth_date: str,
            height_cm: int, gender: str, minimum: float, maximum: float, personal: bool, archive_root: Path | None = None):
    if gender not in {"male", "female"} or not 100 <= height_cm <= 230:
        raise ValueError("Проверьте данные профиля весов")
    data_dir = data_dir.absolute()
    if not data_dir.is_dir() or data_dir.resolve() != data_dir:
        raise ValueError("Нужен существующий нессылочный каталог services/foodbot/data")
    if tuple(data_dir.parts[-3:]) != ("services", "foodbot", "data"):
        raise ValueError("Разрешён только services/foodbot/data")
    mac = mac.upper().strip()
    if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", mac):
        raise ValueError("Неверный формат MAC")
    if not re.fullmatch(r"[0-9a-fA-F]{32}", bind_key):
        raise ValueError("Bind key должен содержать 32 hex-символа")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", birth_date):
        raise ValueError("Дата рождения должна быть YYYY-MM-DD")
    born = date.fromisoformat(birth_date)
    if not 1900 <= born.year or born >= date.today() or owner_id <= 0:
        raise ValueError("Проверь дату рождения и ID владельца")
    if not all(math.isfinite(x) for x in (minimum, maximum)) or not 20 <= minimum < maximum <= 500:
        raise ValueError("Неверный личный диапазон веса")
    if type(personal) is not bool:
        raise ValueError("Укажи, используются ли весы только владельцем")
    target = data_dir / "scale"
    if target.is_symlink():
        raise ValueError("Каталог scale не должен быть ссылкой")
    target.mkdir(mode=0o700, exist_ok=True)
    names = ["config.yaml", "compose.yaml", "bridge.env"]
    for name in [*names, "measurements.jsonl", "cursor.json"]:
        if (target / name).is_symlink():
            raise ValueError("Файлы scale не должны быть ссылками")
    existing = [target / name for name in names if (target / name).exists()]
    if existing:
        archive = archive_root or data_dir / "backups" / "scale"
        archive = archive / (date.today().isoformat() + "-foodbot-scale")
        archive.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = datetime.now(timezone.utc).strftime("%H%M%S-%f")
        for path in existing:
            backup = archive / (stamp + "-" + path.name)
            shutil.copy2(path, backup)
            backup.chmod(0o600)
    config = {"version": 1, "ble": {"scale_mac": mac, "bind_key": bind_key.lower(),
                                     "adapter": "hci0", "preemptive_adapter_reset": False},
              "unknown_user": "log", "out_of_range": "skip", "update_check": False,
              "users": [{"name": str(owner_id), "slug": "owner-" + str(owner_id), "height": height_cm,
                         "birth_date": birth_date, "gender": gender, "is_athlete": False,
                         "weight_range": {"min": minimum, "max": maximum}, "last_known_weight": None,
                         "estimate_body_composition": False}],
              "global_exporters": [{"type": "file", "file_path": "/app/data/measurements.jsonl",
                                    "format": "jsonl"}],
              "runtime": {"continuous_mode": True, "scan_cooldown": 30,
                          "retry_failed_exports": True, "debug": False}}
    service = {"image": IMAGE, "network_mode": "host", "restart": "unless-stopped",
               "user": f"{os.getuid()}:{os.getgid()}",
               "entrypoint": ["tini", "--", "node", "dist/index.js"],
               "volumes": ["./:/app/data", "./config.yaml:/app/config.yaml",
                           "/var/run/dbus:/var/run/dbus:ro"],
               "security_opt": ["no-new-privileges:true"], "cap_drop": ["ALL"],
               "logging": {"driver": "local", "options": {"max-size": "5m", "max-file": "2"}}}
    try:
        service["group_add"] = [str(grp.getgrnam("bluetooth").gr_gid)]
    except KeyError:
        pass
    pulse = data_dir.parent / "tools" / "scale-pulse.mjs"
    if pulse.is_file() and not pulse.is_symlink():
        service["volumes"].append("../../tools/scale-pulse.mjs:/app/scale-pulse.mjs:ro")
        service["entrypoint"][3:3] = ["--import", "/app/scale-pulse.mjs"]
    atomic_json(target / "config.yaml", config)
    atomic_json(target / "compose.yaml", {"services": {"scale": service}})
    env = {"FOODBOT_SCALE_MAC": mac, "FOODBOT_SCALE_JSONL": str(target / "measurements.jsonl"),
           "FOODBOT_SCALE_CURSOR": str(target / "cursor.json"),
           "FOODBOT_SCALE_REQUIRE_CONFIRMATION": "false" if personal else "true"}
    env_path = target / "bridge.env"
    fd = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        for key, value in env.items():
            stream.write(key + "=" + json.dumps(value) + "\n")
    os.chmod(target, 0o700)
    return target


def main():
    parser = argparse.ArgumentParser(description="Закрытая подготовка Xiaomi S400; ничего не запускает")
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        if not sys.stdin.isatty():
            raise ValueError("Запускай интерактивно в терминале; не передавай ключ через pipe")
        mac = getpass.getpass("MAC S400: ").strip()
        key = getpass.getpass("Bind key (32 hex, ввод скрыт): ").strip()
        owner = int(input("Telegram OWNER_ID: "))
        born = input("Дата рождения YYYY-MM-DD: ").strip()
        personal = input("Этими весами пользуешься только ты? Введи ДА: ").strip().upper() == "ДА"
        height = int(input("Рост, см: "))
        gender = input("Пол для профиля весов (male/female): ").strip()
        default_low, default_high = (20, 250)
        low = float(input(f"Минимальный вес для импорта, кг [{default_low}]: ") or str(default_low))
        high = float(input(f"Максимальный вес для импорта, кг [{default_high}]: ") or str(default_high))
        prepare(args.data_dir, mac=mac, bind_key=key, owner_id=owner, birth_date=born,
                height_cm=height, gender=gender, minimum=low, maximum=high, personal=personal)
        print("Закрытые файлы подготовлены. Bluetooth и контейнер не запущены.")
        if not personal:
            print("Общие весы: каждое измерение нужно подтвердить в боте перед записью в твой прогресс.")
        return 0
    except (ValueError, OSError, EOFError):
        print("Подготовка не выполнена: проверь каталог, поля и режим использования весов.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
