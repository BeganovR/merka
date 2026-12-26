from __future__ import annotations

import asyncio
import random
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx


def retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        delay = float(value)
        if not 0 <= delay < float("inf"):
            return None
        return delay
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0, (retry_at - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


def retry_delay(response: httpx.Response) -> float | None:
    delay = retry_after_seconds(response.headers.get("Retry-After"))
    try:
        payload = response.json()
        error = payload.get("error") if isinstance(payload, dict) else None
        details = error.get("details", []) if isinstance(error, dict) else []
        for detail in details if isinstance(details, list) else []:
            if not isinstance(detail, dict) or detail.get("@type") != "type.googleapis.com/google.rpc.RetryInfo":
                continue
            duration = detail.get("retryDelay")
            if isinstance(duration, str) and duration.endswith("s"):
                seconds = retry_after_seconds(duration[:-1])
                if seconds is not None:
                    delay = max(delay or 0, seconds)
    except ValueError:
        pass
    return delay


class GeminiTransport:
    def __init__(self, client: httpx.AsyncClient, primary_proxy: str = "", fallback_proxy: str = ""):
        self._owned: list[httpx.AsyncClient] = []
        for proxy in (primary_proxy, fallback_proxy):
            if proxy:
                self._owned.append(httpx.AsyncClient(
                    proxy=proxy, trust_env=False,
                    limits=httpx.Limits(max_connections=3, max_keepalive_connections=3),
                ))
        self._clients = self._owned or [client]
        self._semaphore = asyncio.Semaphore(3)
        self._cooldowns = [0.0] * len(self._clients)
        self._probe_active = False

    async def aclose(self):
        await asyncio.gather(*(client.aclose() for client in self._owned))

    def _route_order(self) -> list[int]:
        if not self._owned:
            return [0]
        now = time.monotonic()
        order = [index for index, until in enumerate(self._cooldowns) if until <= now]
        if self._probe_active and self._cooldowns[0]:
            order = [index for index in order if index != 0]
        return order

    async def _request(self, url: str, *, headers: dict, json: dict, deadline: float,
                       timeout: float, retry_route: int | None = None):
        async with self._semaphore:
            order = self._route_order()
            if retry_route is not None:
                order = [retry_route, *(route for route in order if route != retry_route)]
            if not order:
                raise httpx.ConnectError("Gemini routes are cooling down")
            for position, route in enumerate(order):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise httpx.ReadTimeout("Gemini deadline exceeded")
                reserve = min(10, remaining * .25) if position + 1 < len(order) else 0
                attempt_budget = min(timeout, max(.01, remaining - reserve))
                probing = route == 0 and bool(self._cooldowns[0])
                if probing:
                    self._probe_active = True
                try:
                    async with asyncio.timeout(attempt_budget):
                        response = await self._clients[route].post(
                            url, headers=headers, json=json,
                            timeout=httpx.Timeout(attempt_budget, connect=min(5, attempt_budget)),
                        )
                    self._cooldowns[route] = 0
                    return response, route
                except (httpx.TransportError, TimeoutError) as error:
                    if self._owned:
                        self._cooldowns[route] = time.monotonic() + 60
                    if position + 1 == len(order):
                        if isinstance(error, TimeoutError):
                            raise httpx.ReadTimeout("Gemini request timed out") from None
                        raise
                finally:
                    if probing:
                        self._probe_active = False

    async def post(self, url: str, *, headers: dict, json: dict, deadline: float, timeout: float = 35):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise httpx.ReadTimeout("Gemini deadline exceeded")
        try:
            async with asyncio.timeout(remaining):
                retry_route = None
                for attempt in range(2):
                    response, retry_route = await self._request(
                        url, headers=headers, json=json, deadline=deadline, timeout=timeout, retry_route=retry_route,
                    )
                    if response.status_code not in {429, 503}:
                        return response
                    delay = retry_delay(response)
                    if attempt or delay is None:
                        backoff = random.uniform(.15, .35) if delay is None else 0
                        if backoff + .1 < deadline - time.monotonic():
                            await asyncio.sleep(backoff)
                        return response
                    if delay + .1 >= deadline - time.monotonic():
                        return response
                    await asyncio.sleep(delay)
                return response
        except TimeoutError:
            raise httpx.ReadTimeout("Gemini deadline exceeded") from None
