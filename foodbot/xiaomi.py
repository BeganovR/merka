from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
from Crypto.Cipher import ARC4

# Xiaomi wire protocol adapted from Xiaomi-cloud-tokens-extractor.
# Copyright (c) 2020 Piotr Machowski
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

MODELS = frozenset({"yunmai.scales.ms103", "yunmai.scales.ms104", "yunmai.scales.ms107"})
REGIONS = ("ru", "de", "cn", "us", "tw", "sg", "in", "i2")
ACCOUNT_HOSTS = frozenset(
    prefix + "account.xiaomi.com"
    for prefix in ("", "lp.", "ru.", "ru.lp.", "eu.", "eu.lp.", "us.", "us.lp.", "sg.", "sg.lp.", "in.", "in.lp.")
)
STS_HOSTS = frozenset({"sts.api.io.mi.com"})
_PRIVATE_REQUEST = contextvars.ContextVar("xiaomi_private_request", default=False)


class _PrivateLogFilter(logging.Filter):
    def filter(self, record):
        return not _PRIVATE_REQUEST.get()


# HTTPX logs whole request URLs; httpcore DEBUG includes Set-Cookie headers.
_LOG_FILTER = _PrivateLogFilter()
for _logger_name in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2",
                     "httpcore.proxy", "httpcore.socks", "httpcore.pool"):
    logging.getLogger(_logger_name).addFilter(_LOG_FILTER)


class XiaomiError(ValueError):
    pass


class XiaomiAuthError(XiaomiError):
    pass


@dataclass(frozen=True)
class QrLogin:
    image: bytes = field(repr=False)
    auth_url: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True)
class XiaomiDevice:
    id: str
    name: str
    model: str


@dataclass(frozen=True)
class PairingStatus:
    status: str
    devices: tuple[XiaomiDevice, ...] = ()


def _trusted_url(value: str, hosts: frozenset[str]) -> str:
    if not isinstance(value, str) or len(value) > 8192:
        raise XiaomiError("Xiaomi вернул недопустимый адрес")
    try:
        url = urlsplit(value)
        valid = (url.scheme == "https" and url.hostname in hosts and url.port in (None, 443)
                 and not url.username and not url.password and not url.fragment
                 and not any(ord(char) < 33 or char == "\\" for char in value))
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise XiaomiError("Xiaomi вернул недопустимый адрес")
    return value


def _json(content: bytes) -> dict:
    try:
        value = json.loads(content.removeprefix(b"&&&START&&&"))
        if isinstance(value, dict):
            return value
    except (ValueError, UnicodeError):
        pass
    raise XiaomiError("Не удалось прочитать ответ Xiaomi")


def _rc4(key: bytes, value: bytes) -> bytes:
    return ARC4.new(key, drop=1024).encrypt(value)


def _signature(path: str, fields: dict[str, str], signed_nonce: str) -> str:
    pieces = ["POST", path.removeprefix("/app")]
    pieces.extend(f"{key}={value}" for key, value in fields.items())
    pieces.append(signed_nonce)
    return base64.b64encode(hashlib.sha1("&".join(pieces).encode()).digest()).decode()


class XiaomiPairing:
    def __init__(self, data_dir: Path, *, transport: httpx.AsyncBaseTransport | None = None):
        self._data_dir = Path(data_dir)
        self._client = httpx.AsyncClient(
            transport=transport, trust_env=False, follow_redirects=False, timeout=15,
            headers={"User-Agent": "Foodbot APP/com.xiaomi.mihome APPV/10.5.201"},
        )
        self._lock = asyncio.Lock()
        self._deadline = 0.0
        self._poll_url = ""
        self._security = ""
        self._user_id = ""
        self._token = ""
        self._devices: dict[str, dict] = {}
        self._ready = False
        self.history_device = None

    @classmethod
    def from_history_session(cls, data_dir, *, transport=None):
        root = Path(data_dir) / "scale"
        path = root / "xiaomi-cloud.json"
        if root.is_symlink() or path.is_symlink():
            raise XiaomiError("Недопустимый путь сессии Xiaomi")
        try:
            if path.stat().st_mode & 0o077 or path.stat().st_size > 16384:
                raise ValueError
            data = json.loads(path.read_text())
            device = data["device"]
            binding = json.loads((root / "xiaomi-pairing.json").read_text())
            if (device["region"] not in REGIONS or device["model"] not in MODELS
                    or device["mac"] != binding["mac"]
                    or not re.fullmatch(r"[0-9]+", data["uid"])
                    or not re.fullmatch(r"[A-Za-z0-9._~+/%=-]{1,2048}", data["token"])
                    or len(base64.b64decode(data["security"], validate=True)) != 16
                    or not isinstance(device["did"], str) or not 0 < len(device["did"]) <= 200):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError):
            raise XiaomiError("Нет доступной сохранённой сессии истории Xiaomi") from None
        instance = cls(data_dir, transport=transport)
        instance._user_id, instance._token, instance._security = data["uid"], data["token"], data["security"]
        instance.history_device = {**device, "uid": data["uid"]}
        return instance

    async def save_history_session(self, device_id, *, expected_mac):
        async with self._lock:
            if not self._ready or time.monotonic() >= self._deadline:
                raise XiaomiError("Вход Xiaomi истёк")
            item = self._devices.get(device_id)
            if not item or (expected_mac is not None and item["mac"] != expected_mac):
                raise XiaomiError("Для истории выбери ранее подключённые весы")
            from foodbot.scale_bridge import atomic_json
            root = self._data_dir / "scale"
            path = root / "xiaomi-cloud.json"
            if root.is_symlink() or path.is_symlink():
                raise XiaomiError("Недопустимый путь сессии Xiaomi")
            if path.exists():
                archive = Path.home() / "Archive" / "configs" / (datetime.now().strftime("%Y-%m-%d") + "-foodbot-xiaomi")
                archive.mkdir(parents=True, exist_ok=True, mode=0o700)
                backup = archive / (datetime.now().strftime("%H%M%S-%f") + "-cloud.json")
                shutil.copy2(path, backup)
                backup.chmod(0o600)
            device = {key: item[key] for key in ("region", "did", "model", "mac")}
            atomic_json(path, {"schema_version": 1, "device": device, "uid": self._user_id,
                               "token": self._token, "security": self._security,
                               "saved_at": datetime.now(timezone.utc).isoformat()})
            self._clear()
            return path

    def _clear(self):
        self._client.cookies.clear()
        self._poll_url = self._security = self._user_id = self._token = ""
        self._devices.clear()
        self._ready = False
        self._deadline = 0.0

    async def aclose(self):
        async with self._lock:
            self._clear()
            await self._client.aclose()

    async def _request(self, method: str, url: str, *, hosts: frozenset[str], **kwargs) -> httpx.Response:
        _trusted_url(url, hosts)
        token = _PRIVATE_REQUEST.set(True)
        try:
            # Redirect targets are validated before any subsequent network request.
            for _ in range(4):
                async with self._client.stream(method, url, **kwargs) as response:
                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > 2 * 1024 * 1024:
                            raise XiaomiError("Ответ Xiaomi слишком большой")
                        chunks.append(chunk)
                    content = b"".join(chunks)
                    if response.is_redirect:
                        url = _trusted_url(urljoin(url, response.headers.get("location", "")), hosts)
                        kwargs.pop("params", None)
                        continue
                    headers = [(name, value) for name, value in response.headers.multi_items()
                               if name.lower() not in {"content-encoding", "content-length", "transfer-encoding"}]
                    return httpx.Response(response.status_code, headers=headers,
                                          content=content, request=response.request)
            raise XiaomiError("Слишком много перенаправлений Xiaomi")
        except httpx.TimeoutException:
            raise
        except httpx.HTTPError:
            raise XiaomiError("Не удалось соединиться с Xiaomi") from None
        finally:
            _PRIVATE_REQUEST.reset(token)

    async def begin(self) -> QrLogin:
        async with self._lock:
            self._clear()
            try:
                response = await self._request(
                    "GET", "https://account.xiaomi.com/longPolling/loginUrl", hosts=ACCOUNT_HOSTS,
                    params={"_qrsize": "480", "qs": "%3Fsid%3Dxiaomiio%26_json%3Dtrue",
                            "callback": "https://sts.api.io.mi.com/sts", "_hasLogo": "false",
                            "sid": "xiaomiio", "serviceParam": "", "_locale": "en_GB",
                            "_dc": str(int(time.time() * 1000))},
                )
                if response.status_code != 200:
                    raise XiaomiError("Xiaomi пока не выдал QR. Попробуй позже")
                data = _json(response.content)
                qr_url = _trusted_url(data.get("qr", ""), ACCOUNT_HOSTS)
                auth_url = _trusted_url(data.get("loginUrl", ""), ACCOUNT_HOSTS)
                poll_url = _trusted_url(data.get("lp", ""), ACCOUNT_HOSTS)
                lifetime = data.get("timeout")
                if type(lifetime) not in (int, float) or not 0 < lifetime <= 600:
                    raise XiaomiError("Xiaomi вернул неверный срок действия QR")
                self._deadline = time.monotonic() + lifetime
                expires_at = datetime.now(timezone.utc) + timedelta(seconds=lifetime)
                image = await self._request("GET", qr_url, hosts=ACCOUNT_HOSTS)
                if image.status_code != 200 or not image.content.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")):
                    raise XiaomiError("Xiaomi не выдал изображение QR")
                self._poll_url = poll_url
                return QrLogin(image.content, auth_url, expires_at)
            except httpx.TimeoutException:
                self._clear()
                raise XiaomiError("Xiaomi не ответил вовремя. Попробуй ещё раз") from None
            except XiaomiError:
                self._clear()
                raise

    def _status(self) -> PairingStatus:
        return PairingStatus("ready", tuple(
            XiaomiDevice(device_id, item["name"], item["model"]) for device_id, item in self._devices.items()
        ))

    async def poll(self) -> PairingStatus:
        async with self._lock:
            if time.monotonic() >= self._deadline:
                self._clear()
                return PairingStatus("expired")
            if self._ready:
                return self._status()
            try:
                if not self._token:
                    response = await self._request("GET", self._poll_url, hosts=ACCOUNT_HOSTS,
                                                   timeout=min(10, max(0.1, self._deadline - time.monotonic())))
                    if response.status_code in (204, 408):
                        return PairingStatus("waiting")
                    if response.status_code in (400, 401, 403, 410):
                        self._clear()
                        return PairingStatus("expired")
                    if response.status_code != 200:
                        raise XiaomiError("Не удалось проверить подтверждение Xiaomi")
                    data = _json(response.content)
                    location = _trusted_url(data.get("location", ""), STS_HOSTS)
                    security, user_id = data.get("ssecurity"), str(data.get("userId", ""))
                    try:
                        valid_security = isinstance(security, str) and len(base64.b64decode(security, validate=True)) == 16
                    except ValueError:
                        valid_security = False
                    if not valid_security or not re.fullmatch(r"[0-9]{1,32}", user_id):
                        raise XiaomiError("Xiaomi не подтвердил вход")
                    response = await self._request("GET", location, hosts=STS_HOSTS)
                    token_domains = {"sts.api.io.mi.com", "api.io.mi.com", "io.mi.com", "mi.com"}
                    tokens = [cookie.value for cookie in self._client.cookies.jar
                              if cookie.name == "serviceToken" and cookie.domain.lstrip(".") in token_domains]
                    if (response.status_code != 200 or len(set(tokens)) != 1
                            or not re.fullmatch(r"[A-Za-z0-9._~+/%=-]{1,2048}", tokens[0])):
                        raise XiaomiError("Xiaomi не подтвердил доступ к устройствам")
                    self._security, self._user_id, self._token = security, user_id, tokens[0]
                    self._poll_url = ""
                    self._deadline = time.monotonic() + 600
                await self._discover()
                self._ready = True
                return self._status()
            except httpx.TimeoutException:
                return PairingStatus("waiting")

    async def _api(self, region: str, path: str, payload: dict, *, model=None) -> dict | list:
        host = ("" if region == "cn" else region + ".") + "api.io.mi.com"
        nonce = base64.b64encode(os.urandom(8) + (int(time.time() / 60)).to_bytes(4, "big")).decode()
        key = hashlib.sha256(base64.b64decode(self._security) + base64.b64decode(nonce)).digest()
        signed = base64.b64encode(key).decode()
        fields = {"data": json.dumps(payload, separators=(",", ":"))}
        fields["rc4_hash__"] = _signature(path, fields, signed)
        fields = {name: base64.b64encode(_rc4(key, value.encode())).decode() for name, value in fields.items()}
        fields.update(signature=_signature(path, fields, signed), ssecurity=self._security, _nonce=nonce)
        cookies = {"userId": self._user_id, "yetAnotherServiceToken": self._token, "serviceToken": self._token,
                   "locale": "en_GB", "timezone": "GMT+03:00", "channel": "MI_APP_STORE"}
        response = await self._request(
            "POST", f"https://{host}{path}", hosts=frozenset({host}), data=fields,
            headers={"Accept-Encoding": "identity", "Content-Type": "application/x-www-form-urlencoded",
                     "x-xiaomi-protocal-flag-cli": "PROTOCAL-HTTP2", "MIOT-ENCRYPT-ALGORITHM": "ENCRYPT-RC4",
                     "Cookie": "; ".join(f"{name}={value}" for name, value in cookies.items()),
                     **({"miot-request-page": "none", "miot-request-model": model} if model else {})},
        )
        if response.status_code in {401, 403}:
            raise XiaomiAuthError("Нужно повторно подтвердить вход Xiaomi")
        if response.status_code != 200:
            raise XiaomiError("Xiaomi не выдал данные устройств")
        if response.content.lstrip().startswith(b"{"):
            if _json(response.content).get("code") == 3:
                raise XiaomiAuthError("Нужно повторно подтвердить вход Xiaomi")
        try:
            data = _json(_rc4(key, base64.b64decode(response.content, validate=True)))
        except ValueError:
            raise XiaomiError("Не удалось прочитать данные устройств Xiaomi") from None
        if data.get("code") == 3:
            raise XiaomiAuthError("Нужно повторно подтвердить вход Xiaomi")
        if data.get("code", 0) != 0 or not isinstance(data.get("result"), (dict, list)):
            raise XiaomiError("Xiaomi не разрешил запрос устройств")
        return data["result"]

    async def _discover(self):
        successful = 0
        for region in REGIONS:
            try:
                homes = await self._api(region, "/app/v2/homeroom/gethome", {
                    "fg": True, "fetch_share": False, "fetch_share_dev": False, "limit": 300, "app_ver": 7,
                })
                homelist = homes.get("homelist", [])
                if not isinstance(homelist, list) or len(homelist) > 300:
                    raise XiaomiError("Xiaomi вернул неверный список домов")
                for home in homelist:
                    if not isinstance(home, dict) or "id" not in home:
                        continue
                    if str(home.get("uid", self._user_id)) != self._user_id:
                        continue
                    result = await self._api(region, "/app/v2/home/home_device_list", {
                        "home_owner": int(self._user_id), "home_id": home["id"], "limit": 200,
                        "get_split_device": True, "support_smart_home": True,
                    })
                    devices = result.get("device_info", [])
                    if not isinstance(devices, list):
                        raise XiaomiError("Xiaomi вернул неверный список устройств")
                    for item in devices:
                        if not isinstance(item, dict) or item.get("model") not in MODELS:
                            continue
                        mac, did = str(item.get("mac", "")).upper(), str(item.get("did", ""))
                        if not re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", mac) or not 0 < len(did) <= 200:
                            continue
                        if any(device["mac"] == mac for device in self._devices.values()):
                            continue
                        device_id = secrets.token_hex(6)
                        name = " ".join(str(item.get("name", "Весы S400")).split())[:80]
                        self._devices[device_id] = {"name": name, "model": item["model"],
                                                    "region": region, "did": did, "mac": mac}
                successful += 1
            except (XiaomiError, httpx.TimeoutException):
                continue
            if self._devices:
                return
        if not successful:
            raise XiaomiError("Xiaomi пока не выдал список устройств. Попробуй ещё раз")

    async def save_device(self, device_id: str) -> Path:
        async with self._lock:
            if not self._ready or time.monotonic() >= self._deadline:
                self._clear()
                raise XiaomiError("Подключение истекло. Открой новый QR")
            item = self._devices.get(device_id)
            if item is None:
                raise XiaomiError("Выбери весы из списка S400")
            try:
                result = await self._api(item["region"], "/app/v2/device/blt_get_beaconkey", {
                    "did": item["did"], "pdid": 1,
                })
            except httpx.TimeoutException:
                raise XiaomiError("Xiaomi не ответил вовремя. Попробуй ещё раз") from None
            key = result.get("beaconkey", "")
            if not isinstance(key, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", key):
                raise XiaomiError("Xiaomi не выдал Bluetooth-ключ выбранных весов")
            path = self._save({"schema_version": 1, "model": item["model"], "mac": item["mac"],
                               "bind_key": key.lower(), "paired_at": datetime.now(timezone.utc).isoformat()})
            self._clear()
            return path

    def _save(self, data: dict) -> Path:
        directory = self._data_dir / "scale"
        if directory.is_symlink():
            raise XiaomiError("Каталог весов не должен быть символической ссылкой")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / "xiaomi-pairing.json"
        temporary = ".xiaomi-" + secrets.token_hex(8) + ".tmp"
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory_fd)
            with os.fdopen(fd, "w") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(data, stream, ensure_ascii=False, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, path.name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd,
                    follow_symlinks=False)
            os.fsync(directory_fd)
        except FileExistsError:
            raise XiaomiError("Весы уже подключены. Существующий ключ сохранён") from None
        except OSError:
            raise XiaomiError("Не удалось сохранить подключение весов") from None
        finally:
            try:
                os.unlink(temporary, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
            os.close(directory_fd)
        return path
