from __future__ import annotations

import hashlib
import os
from pathlib import Path

APK_URL = "https://github.com/mcnaveen/health-connect-webhook/releases/download/v1.9.32/app-foss-release.apk"
APK_SHA256 = "022076edf1dbe23359c84e268c37c7e9749bae6de2ed16416b99f2f63090b1d9"


async def android_installer(client, data_dir: Path) -> Path:
    folder = data_dir / "installers"
    if folder.is_symlink():
        raise ValueError("Недопустимый каталог установщика")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = folder / "health-connect-webhook-1.9.32.apk"
    if target.is_symlink():
        raise ValueError("Недопустимый путь установщика")
    if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() == APK_SHA256:
        return target
    async with client.stream("GET", APK_URL, follow_redirects=True, timeout=40) as response:
        response.raise_for_status()
        content = bytearray()
        async for chunk in response.aiter_bytes():
            content.extend(chunk)
            if len(content) > 8 * 1024 * 1024:
                raise ValueError("Установщик превышает ожидаемый размер")
    if hashlib.sha256(content).hexdigest() != APK_SHA256:
        raise ValueError("Контрольная сумма установщика не совпала с официальной")
    temporary = folder / ".android-download"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
    os.replace(temporary, target)
    return target
