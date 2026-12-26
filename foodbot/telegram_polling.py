import asyncio
import json
import logging
import os
import socket

from telegram.error import TimedOut
from telegram.request import HTTPXRequest

log = logging.getLogger(__name__)
POLL_DEADLINE = 60


class PollingRequest(HTTPXRequest):
    async def do_request(self, url, method, request_data=None, **kwargs):
        try:
            async with asyncio.timeout(POLL_DEADLINE):
                status, payload = await super().do_request(url, method, request_data, **kwargs)
        except TimeoutError:
            raise TimedOut("Telegram polling exceeded its deadline") from None
        if status == 200:
            try:
                response = json.loads(payload)
            except (UnicodeError, ValueError):
                pass
            else:
                if isinstance(response, dict) and response.get("ok") is True and isinstance(response.get("result"), list):
                    self.notify_watchdog()
        return status, payload

    @staticmethod
    def notify_watchdog():
        address = os.getenv("NOTIFY_SOCKET")
        if not address or not os.getenv("WATCHDOG_USEC"):
            return
        if address.startswith("@"):
            address = "\0" + address[1:]
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
                channel.setblocking(False)
                channel.sendto(b"WATCHDOG=1", address)
        except OSError as error:
            log.warning("Could not signal Telegram polling watchdog: %s", type(error).__name__)
