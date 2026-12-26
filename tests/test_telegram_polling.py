import asyncio
import socket
from unittest.mock import AsyncMock

import pytest
from telegram.error import TimedOut
from telegram.request import HTTPXRequest

from foodbot.telegram_polling import PollingRequest


async def test_watchdog_records_only_successful_polling(monkeypatch, tmp_path):
    path = str(tmp_path / "notify.sock")
    monkeypatch.setenv("NOTIFY_SOCKET", path)
    monkeypatch.setenv("WATCHDOG_USEC", "180000000")
    upstream = AsyncMock(side_effect=[(502, b""), (200, b"invalid"), (200, b'{"ok":true,"result":[]}')])
    monkeypatch.setattr(HTTPXRequest, "do_request", upstream)
    request = PollingRequest()
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as listener:
            listener.bind(path)
            listener.setblocking(False)
            for _ in range(2):
                await request.do_request("https://test.invalid", "POST")
                with pytest.raises(BlockingIOError):
                    listener.recv(64)
            await request.do_request("https://test.invalid", "POST")
            assert listener.recv(64) == b"WATCHDOG=1"
    finally:
        await request.shutdown()


async def test_stuck_polling_request_becomes_retryable_timeout(monkeypatch):
    async def hang(*args, **kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr(HTTPXRequest, "do_request", hang)
    monkeypatch.setattr("foodbot.telegram_polling.POLL_DEADLINE", 0.01)
    request = PollingRequest()
    try:
        with pytest.raises(TimedOut):
            await request.do_request("https://test.invalid", "POST")
    finally:
        await request.shutdown()
