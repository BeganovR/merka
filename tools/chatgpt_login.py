from __future__ import annotations

import argparse
import asyncio
import secrets
import webbrowser
from pathlib import Path

import httpx
from aiohttp import web

from foodbot.subscription_auth import (
    AuthError,
    CredentialStore,
    complete_authorization,
    prepare_authorization,
)


async def login(args):
    store = CredentialStore(args.credentials)
    result = asyncio.get_running_loop().create_future()
    attempt = None

    async def callback(request):
        params = dict(request.query)
        if attempt is None or not secrets.compare_digest(params.get("state", ""), attempt.state):
            return web.Response(text="Invalid authorization state", status=400)
        if result.done():
            return web.Response(text="Authorization already received", status=409)
        result.set_result(params)
        return web.Response(text="Return to the terminal to finish connecting Merka.",
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    app = web.Application()
    app.router.add_get("/auth/callback", callback)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", args.port)
        await site.start()
        port = runner.addresses[0][1]
        attempt = prepare_authorization(store, port)
        print("Continue with ChatGPT: открывается браузер для входа в Merka.", flush=True)
        print("В ChatGPT Settings → Usage сохраните для Merka лимит ниже 100% (например, 10%), "
              "чтобы запретить использование credits.", flush=True)
        opened = await asyncio.to_thread(webbrowser.open, attempt.authorize_url)
        if not opened:
            raise AuthError("browser_unavailable")
        params = await asyncio.wait_for(result, min(args.timeout, 600))
        async with httpx.AsyncClient(trust_env=False) as client:
            await complete_authorization(store, attempt, params, client)
        print("Подписка подключена. Учётные данные сохранены в защищённом файле.")
    finally:
        await runner.cleanup()


def main():
    parser = argparse.ArgumentParser(description="Подключение личной подписки ChatGPT к Merka")
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--timeout", type=int, default=600)
    args = parser.parse_args()
    try:
        asyncio.run(login(args))
    except AuthError as exc:
        print(f"Не удалось подключить подписку: {exc.code}")
        raise SystemExit(1) from None
    except (TimeoutError, KeyboardInterrupt):
        print("Авторизация не завершена; действующие учётные данные сохранены.")
        raise SystemExit(1) from None
    except (OSError, webbrowser.Error):
        print("Не удалось открыть браузер или защищённое хранилище авторизации.")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
