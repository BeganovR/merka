import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from foodbot.bot import BotApp, health_settings
from foodbot.config import Config


def settings(**overrides):
    return Config(
        token="123:" + secrets.token_urlsafe(24), owner_id=123, gemini_keys=("example",), **overrides
    )


def test_template_does_not_provide_credentials():
    from dotenv import dotenv_values

    example = dotenv_values(Path(__file__).parents[1] / ".env.example", interpolate=False)
    for key in (
        "FOODBOT_TG_TOKEN",
        "FOODBOT_OWNER_ID",
        "GEMINI_KEY",
        "GROQ_KEY",
        "USDA_API_KEY",
        "PEREK_API_KEY",
        "MERKA_PUBLIC_URL",
        "FOODBOT_INGEST_TOKEN",
    ):
        assert example[key] == ""


def test_fresh_checkout_checks_env_without_network_or_database(tmp_path):
    cfg = settings()
    env = {k: os.environ[k] for k in ("LANG", "PATH") if k in os.environ}

    def run():
        return subprocess.run(
            [sys.executable, "-m", "foodbot", "--check"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    assert run().returncode != 0
    path = tmp_path / ".env"
    key = secrets.token_urlsafe(32)
    path.write_text(f"FOODBOT_TG_TOKEN={cfg.token}\nFOODBOT_OWNER_ID=123\nGEMINI_KEY={key}\n")
    result = run()
    assert result.returncode == 0 and "выключено" in result.stdout
    assert cfg.token not in result.stdout + result.stderr and key not in result.stdout + result.stderr
    assert not (tmp_path / "data").exists()
    env["FOODBOT_OWNER_ID"] = "bad"
    assert run().returncode != 0


@pytest.mark.parametrize(
    "bad",
    [
        "http://example.org",
        "https://user@localhost",
        "https://example.org/api",
        "https://example.org?a=b",
        "https://example.org#fragment",
        "https://example.org:0",
        "https://",
        "https://a b",
    ],
)
def test_reject_unsafe_destinations(bad):
    with pytest.raises(ValueError):
        settings(public_url=bad, ingest_token=secrets.token_urlsafe(32))


def test_device_exports_require_a_route_and_separate_key():
    with pytest.raises(ValueError):
        settings().device_url("health")
    with pytest.raises(ValueError):
        settings(public_url="https://example.org")
    token = secrets.token_urlsafe(32)
    cfg = settings(public_url="https://example.org", ingest_token=token)
    export = health_settings(token, cfg.device_url("health"))
    assert export["webhookConfigs"][0]["url"] == "https://example.org/foodbot/ingest/health"
    assert cfg.device_url("alarm") == "https://example.org/foodbot/ingest/alarm"
    assert token not in repr(cfg) and cfg.token not in repr(cfg)


@pytest.mark.parametrize("online", [True, False])
async def test_chat_and_new_profile_defaults(tmp_path, online):
    web = dict(public_url="https://example.org", ingest_token=secrets.token_urlsafe(32)) if online else {}
    bot = BotApp(settings(db_path=tmp_path / "test.sqlite3", timezone="UTC", **web))
    try:
        assert bot.store.profile()["timezone"] == "UTC"
        assert not any(bot.store.profile().get(k) for k in ("sex", "weight_kg", "height_cm", "age"))
        assert not bot.config.auto_adjust
        for day in (bot.today(), bot.today().replace(year=2025, month=1, day=1)):
            keys = bot.keyboard({"view_day": str(day)}).inline_keyboard
            assert all(keys)
            links = [button.web_app.url for row in keys for button in row if button.web_app]
            assert links == (["https://example.org/foodbot/app"] if online else [])
    finally:
        await bot.close()
