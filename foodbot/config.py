from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from dotenv import load_dotenv


def load_settings():
    load_dotenv(Path.cwd() / ".env", interpolate=False, override=False)


def number(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        raise ValueError(f"{name}: укажите целое число") from None


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    owner_id: int
    gemini_keys: tuple[str, ...] = field(repr=False)
    groq_key: str = field(default="", repr=False)
    gemini_proxy_primary: str = field(default="", repr=False)
    gemini_proxy_fallback: str = field(default="", repr=False)
    models: tuple[str, ...] = ("gemini-3.6-flash", "gemini-3-flash-preview", "gemini-3.8-flash")
    reasoning_models: tuple[str, ...] = ()
    groq_text_model: str = "openai/gpt-oss-120b"
    groq_vision_model: str = "qwen/qwen3.8-27b"
    prefer_groq: bool = False
    chatgpt_subscription_file: Path | None = field(default=None, repr=False)
    chatgpt_model: str = ""
    chatgpt_report_model: str = "gpt-6.2-sol"
    db_path: Path = Path("data/foodbot.sqlite3")
    timezone: str = "Europe/Moscow"
    ingest_host: str = "127.0.0.1"
    ingest_port: int = 8786
    ingest_token: str = field(default="", repr=False)
    scale_mac: str = ""
    scale_require_confirmation: bool = False
    telegram_proxy: str = field(default="", repr=False)
    public_url: str = ""
    auto_adjust: bool = False

    @property
    def mini_app_url(self):
        if self.public_url and self.ingest_token:
            return self.public_url + "/foodbot/app"
        return ""

    def device_url(self, name):
        if not self.mini_app_url:
            raise ValueError("Для подключения нужен публичный HTTPS-адрес и ключ импорта. См. инструкцию сервера.")
        return self.public_url + "/foodbot/ingest/" + name

    def __post_init__(self):
        if self.owner_id <= 0 or not self.token:
            raise ValueError("Заполните FOODBOT_OWNER_ID и FOODBOT_TG_TOKEN в .env")
        if not self.gemini_keys and not self.chatgpt_subscription_file:
            raise ValueError("Нужен GEMINI_KEY или FOODBOT_CHATGPT_SUBSCRIPTION_FILE")
        ZoneInfo(self.timezone)
        if self.public_url:
            try:
                url = urlsplit(self.public_url)
                valid = (url.scheme == "https" and url.hostname and url.username is None and not url.path
                         and not url.query and not url.fragment and (url.port is None or url.port > 0)
                         and not any(c.isspace() or c in "\\?#" for c in self.public_url))
            except ValueError:
                valid = False
            if not valid or not self.ingest_token:
                raise ValueError("Для Mini App нужны MERKA_PUBLIC_URL (HTTPS без пути) и FOODBOT_INGEST_TOKEN")
        if not 1 <= self.ingest_port <= 65535:
            raise ValueError("Недопустимый порт HTTP")
        if self.gemini_keys and not self.models:
            raise ValueError("Не указан ни один идентификатор модели Gemini")
        if self.ingest_token and self.ingest_token in (self.token, self.groq_key, *self.gemini_keys):
            raise ValueError("Создайте отдельный случайный ключ для импорта")
        if self.gemini_proxy_fallback and not self.gemini_proxy_primary:
            raise ValueError("Резервный маршрут Gemini требует основного маршрута")
        if self.ingest_token and not re.fullmatch(r"[A-Za-z0-9._~+/=-]{32,512}", self.ingest_token):
            raise ValueError("FOODBOT_INGEST_TOKEN нужен в формате URL-safe, от 32 до 512 символов")
        if self.ingest_host not in {"127.0.0.1", "::1"} and not self.ingest_token:
            raise ValueError("Внешний импорт требует ключ авторизации")

    @classmethod
    def from_env(cls):
        load_settings()
        keys = [os.getenv("GEMINI_KEY", ""), *os.getenv("GEMINI_KEYS", "").split(",")]
        ingest_token = os.getenv("FOODBOT_INGEST_TOKEN", "")
        token_file = os.getenv("FOODBOT_INGEST_TOKEN_FILE", "")
        if token_file:
            ingest_token = Path(token_file).read_text().strip()
        return cls(
            token=os.getenv("FOODBOT_TG_TOKEN", "").strip(),
            owner_id=number("FOODBOT_OWNER_ID", 0),
            public_url=os.getenv("MERKA_PUBLIC_URL", "").strip().rstrip("/"),
            auto_adjust=os.getenv("MERKA_AUTO_ADJUST", "false").casefold() == "true",
            gemini_keys=tuple(dict.fromkeys(k.strip() for k in keys if k.strip())),
            groq_key=os.getenv("GROQ_KEY", ""),
            gemini_proxy_primary=os.getenv("FOODBOT_GEMINI_PROXY_PRIMARY", "").strip(),
            gemini_proxy_fallback=os.getenv("FOODBOT_GEMINI_PROXY_FALLBACK", "").strip(),
            models=tuple(x.strip() for x in os.getenv("FOODBOT_MODELS", ",".join(cls.models)).split(",") if x.strip()),
            reasoning_models=tuple(x.strip() for x in os.getenv("FOODBOT_REASONING_MODELS", "").split(",") if x.strip()),
            groq_text_model=os.getenv("FOODBOT_GROQ_TEXT_MODEL", "openai/gpt-oss-120b"),
            groq_vision_model=os.getenv("FOODBOT_GROQ_VISION_MODEL", "qwen/qwen3.8-27b"),
            prefer_groq=os.getenv("FOODBOT_PREFER_GROQ", "false").lower() in {"1", "true"},
            chatgpt_subscription_file=(Path(os.environ["FOODBOT_CHATGPT_SUBSCRIPTION_FILE"])
                                      if os.getenv("FOODBOT_CHATGPT_SUBSCRIPTION_FILE") else None),
            chatgpt_model=os.getenv("FOODBOT_CHATGPT_MODEL", "").strip(),
            chatgpt_report_model=os.getenv("FOODBOT_CHATGPT_REPORT_MODEL", cls.chatgpt_report_model).strip(),
            db_path=Path(os.getenv("FOODBOT_DB", "data/foodbot.sqlite3")),
            timezone=os.getenv("FOODBOT_TIMEZONE", "Europe/Moscow"),
            ingest_host=os.getenv("FOODBOT_INGEST_HOST", "127.0.0.1"),
            ingest_port=number("FOODBOT_INGEST_PORT", 8786),
            ingest_token=ingest_token,
            scale_mac=os.getenv("FOODBOT_SCALE_MAC", "").upper(),
            scale_require_confirmation=os.getenv("FOODBOT_SCALE_REQUIRE_CONFIRMATION", "false").lower() in {"1", "true"},
            telegram_proxy=os.getenv("FOODBOT_TELEGRAM_PROXY", "").strip(),
        )
