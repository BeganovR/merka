from __future__ import annotations

import asyncio
import codecs
import hashlib
import json
import logging
import re
import time
from typing import Literal, Protocol
from urllib.parse import urlsplit

import httpx

from foodbot.processing_trace import context_size, note_model

API_ROOT = "https://api.openai.com/v1"
MAX_WIRE_BYTES = 4 * 1024 * 1024
MAX_OUTPUT_BYTES = 256 * 1024
SUBSCRIPTION_DEADLINE_SECONDS = 120
SSE_READ_TIMEOUT_SECONDS = 75
_LIGHT_MODEL = re.compile(r"(?<![a-z])(?:mini|light|nano)(?![a-z])", re.I)
_GPT_VERSION = re.compile(r"^gpt-?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-|$)", re.I)
log = logging.getLogger(__name__)


class SubscriptionError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(f"ChatGPT subscription: {code}")


class Credentials(Protocol):
    async def access_token(self, client: httpx.AsyncClient) -> str: ...


def _http_error(status: int) -> SubscriptionError:
    code = {401: "authentication_required", 403: "access_denied", 429: "usage_limit_exceeded"}
    return SubscriptionError(code.get(status, "provider_unavailable" if status >= 500 else "request_rejected"))


async def _validation_error(response: httpx.Response) -> dict:
    if response.status_code not in {400, 422}:
        return {}
    body = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=8192):
        body.extend(chunk)
        if len(body) > 8192:
            return {}
    try:
        error = json.loads(body).get("error") or {}
    except (AttributeError, ValueError):
        return {}
    return error if isinstance(error, dict) else {}


def _sources(response: dict) -> list[dict]:
    found = {}
    output = response.get("output", [])
    if not isinstance(output, list):
        raise SubscriptionError("invalid_completion")
    for item in output:
        if not isinstance(item, dict):
            continue
        candidates = []
        content = item.get("content", [])
        for part in content if isinstance(content, list) else []:
            if isinstance(part, dict):
                annotations = part.get("annotations", [])
                if isinstance(annotations, list):
                    candidates.extend(annotations)
        action = item.get("action")
        if isinstance(action, dict):
            sources = action.get("sources", [])
            if isinstance(sources, list):
                candidates.extend(sources)
        for source in candidates:
            if not isinstance(source, dict):
                continue
            url = source.get("url")
            try:
                valid = isinstance(url, str) and urlsplit(url).scheme in {"http", "https"} and urlsplit(url).hostname
            except ValueError:
                valid = False
            if valid and url not in found:
                found[url] = {"uri": url, "title": str(source.get("title", ""))[:300]}
    return list(found.values())


async def _events(response: httpx.Response):
    decoder = codecs.getincrementaldecoder("utf-8")()
    buffer = ""
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > MAX_WIRE_BYTES:
            raise SubscriptionError("response_too_large")
        try:
            buffer += decoder.decode(chunk)
        except UnicodeDecodeError:
            raise SubscriptionError("invalid_stream") from None
        buffer = buffer.replace("\r\n", "\n")
        while "\n\n" in buffer:
            frame, buffer = buffer.split("\n\n", 1)
            data = "\n".join(line[5:].lstrip(" ") for line in frame.splitlines() if line.startswith("data:"))
            if not data or data == "[DONE]":
                continue
            try:
                event = json.loads(data)
            except ValueError:
                raise SubscriptionError("invalid_stream") from None
            if not isinstance(event, dict):
                raise SubscriptionError("invalid_stream")
            yield event
    try:
        buffer += decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        raise SubscriptionError("invalid_stream") from None
    if buffer.strip():
        raise SubscriptionError("interrupted_stream")


class SubscriptionTransport:
    def __init__(self, client: httpx.AsyncClient, credentials: Credentials, model: str = ""):
        self.client = client
        self.credentials = credentials
        self.model = model
        self.last_model = ""
        self.fallback_models: dict[str, str] = {}
        self._semaphore = asyncio.Semaphore(2)
        self._catalog_lock = asyncio.Lock()
        self._catalog: list[dict] = []
        self._catalog_until = 0.0
        self._catalog_identity = ""

    async def available_models(self) -> list[dict]:
        token = await self.credentials.access_token(self.client)
        try:
            return await self._models(token)
        except httpx.HTTPError:
            raise SubscriptionError("provider_unavailable") from None

    async def _models(self, token: str) -> list[dict]:
        identity = hashlib.sha256(token.encode()).hexdigest()
        async with self._catalog_lock:
            if self._catalog_until > time.monotonic() and identity == self._catalog_identity:
                return [dict(model) for model in self._catalog]
            response = await self.client.get(
                f"{API_ROOT}/models", headers={"Authorization": f"Bearer {token}"}, timeout=15,
            )
            if response.status_code != 200:
                raise _http_error(response.status_code)
            try:
                payload = response.json()
                models = payload.get("models") if isinstance(payload, dict) else None
                if not isinstance(models, list):
                    raise ValueError
                self._catalog = [
                    {"slug": item["slug"], "display_name": item.get("display_name", item["slug"])}
                    for item in models if isinstance(item, dict) and item.get("visibility") == "list"
                    and isinstance(item.get("slug"), str) and item["slug"].strip()
                ]
            except ValueError:
                raise SubscriptionError("invalid_model_catalog") from None
            self._catalog_identity = identity
            self._catalog_until = time.monotonic() + 300
            return [dict(model) for model in self._catalog]

    def _select(self, models: list[dict], preferred_model: str = "") -> str:
        requested = preferred_model or self.model
        available = {model["slug"] for model in models}
        if requested in available:
            self.fallback_models.pop(requested, None)
            return requested
        candidates = [model["slug"] for model in models
                      if not _LIGHT_MODEL.search(f"{model['slug']} {model['display_name']}")]
        if not candidates:
            raise SubscriptionError("model_unavailable" if requested else "model_selection_required")

        def rank(slug):
            version = _GPT_VERSION.match(slug)
            return tuple(int(part or 0) for part in version.groups()) if version else (0, 0, 0)

        chosen = max(candidates, key=rank)
        if requested and self.fallback_models.get(requested) != chosen:
            log.warning("Configured subscription model unavailable: %s; selected %s", requested, chosen)
            self.fallback_models[requested] = chosen
        return chosen

    async def generate(self, parts: list[dict], *, system: str, schema: dict | None = None,
                       search: bool = False, reasoning_effort: Literal["low", "medium", "high"] = "low",
                       preferred_model: str = "", budget_seconds: float = SUBSCRIPTION_DEADLINE_SECONDS) -> dict:
        try:
            async with asyncio.timeout(budget_seconds), self._semaphore:
                options = {"system": system, "schema": schema, "search": search,
                           "reasoning_effort": reasoning_effort, "preferred_model": preferred_model}
                for delay in (.6, 1.2):
                    try:
                        return await self._generate(parts, **options)
                    except SubscriptionError as error:
                        if error.code not in {"provider_unavailable", "interrupted_stream", "generation_failed"}:
                            raise
                    except (httpx.ConnectError, httpx.RemoteProtocolError):
                        pass
                    await asyncio.sleep(delay)
                return await self._generate(parts, **options)
        except (TimeoutError, httpx.ReadTimeout):
            raise SubscriptionError("response_timeout") from None
        except httpx.HTTPError:
            raise SubscriptionError("provider_unavailable") from None

    async def _generate(self, parts: list[dict], *, system: str, schema: dict | None, search: bool,
                        reasoning_effort: Literal["low", "medium", "high"], preferred_model: str) -> dict:
        token = await self.credentials.access_token(self.client)
        models = await self._models(token)
        model = self._select(models, preferred_model)
        note_model("chatgpt", model, context_size(parts))
        log.info("ChatGPT subscription model=%s search=%s structured=%s", model, search, schema is not None)
        content = []
        for part in parts:
            if not isinstance(part, dict):
                raise SubscriptionError("unsupported_input")
            if isinstance(part.get("text"), str):
                content.append({"type": "input_text", "text": part["text"]})
            elif isinstance(part.get("inlineData"), dict):
                image = part["inlineData"]
                if image.get("mimeType") not in {"image/jpeg", "image/png", "image/webp", "image/gif"}:
                    raise SubscriptionError("unsupported_input")
                if not isinstance(image.get("data"), str):
                    raise SubscriptionError("unsupported_input")
                content.append({"type": "input_image", "image_url": f"data:{image['mimeType']};base64,{image['data']}"})
            else:
                raise SubscriptionError("unsupported_input")
        if not content:
            raise SubscriptionError("empty_input")
        payload = {"model": model, "instructions": system, "input": [{"role": "user", "content": content}],
                   "store": False, "stream": True, "reasoning": {"effort": reasoning_effort}}
        if search:
            payload["tools"] = [{"type": "web_search"}]
            payload["tool_choice"] = "required"
            payload["include"] = ["web_search_call.action.sources"]
        if schema is not None:
            payload["text"] = {"format": {"type": "json_schema", "name": "foodbot_response", "schema": schema,
                                          "strict": False}}
        while True:
            try:
                result = await self._read_response(token, payload, schema=schema, search=search)
                break
            except SubscriptionError as error:
                if error.code == "reasoning_effort_unsupported" and payload["reasoning"]["effort"] == "high":
                    log.info("ChatGPT subscription model=%s rejected high reasoning effort", model)
                    payload["reasoning"]["effort"] = "medium"
                elif error.code == "search_location_unsupported" and search and "user_location" in payload["tools"][0]:
                    log.info("ChatGPT subscription model=%s rejected search location", model)
                    payload["tools"] = [{"type": "web_search"}]
                elif error.code == "structured_output_unsupported" and schema is not None and "text" in payload:
                    log.info("ChatGPT subscription model=%s rejected structured output format", model)
                    payload.pop("text")
                    payload["instructions"] += (
                        "\nReturn exactly one JSON object matching this JSON Schema, without Markdown or commentary:\n"
                        + json.dumps(schema, ensure_ascii=False, separators=(",", ":")))
                else:
                    raise
        self.last_model = model
        return result

    async def _read_response(self, token: str, payload: dict, *, schema: dict | None, search: bool) -> dict:
        text = []
        text_size = 0
        done_items = {}
        annotations = []
        completed = None
        async with self.client.stream(
            "POST", f"{API_ROOT}/responses", headers={"Authorization": f"Bearer {token}"},
            json=payload, timeout=httpx.Timeout(connect=20, read=SSE_READ_TIMEOUT_SECONDS, write=65, pool=20),
        ) as response:
            if response.status_code != 200:
                error = await _validation_error(response)
                param = str(error.get("param") or "")
                message = str(error.get("message") or "").casefold()
                if (response.status_code in {400, 422} and payload["reasoning"]["effort"] == "high"
                        and ("reasoning" in param or "reasoning" in message and "effort" in message)):
                    raise SubscriptionError("reasoning_effort_unsupported")
                if search and "user_location" in payload["tools"][0] and (
                    "user_location" in param or "user_location" in message
                ):
                    raise SubscriptionError("search_location_unsupported")
                if "text" in payload and (error.get("code") == "invalid_json_schema"
                                           or param == "text" or param.startswith("text.format")):
                    raise SubscriptionError("structured_output_unsupported")
                raise _http_error(response.status_code)
            async for event in _events(response):
                kind = event.get("type")
                if kind in {"response.failed", "error"}:
                    failed = event.get("response")
                    error = failed.get("error") if kind == "response.failed" and isinstance(failed, dict) else event
                    code = error.get("code") if isinstance(error, dict) else ""
                    if code in {"subscription_sharing_usage_limit_exceeded", "subscription_sharing_usage_unavailable"}:
                        raise SubscriptionError(code)
                    if code in {"invalid_prompt", "content_filter"}:
                        raise SubscriptionError("request_rejected")
                    raise SubscriptionError("generation_failed")
                if kind == "response.incomplete":
                    raise SubscriptionError("incomplete_response")
                if kind == "response.output_item.done":
                    item = event.get("item")
                    index = event.get("output_index")
                    if not isinstance(item, dict) or not isinstance(index, int) or index < 0:
                        raise SubscriptionError("invalid_stream")
                    done_items[index] = item
                elif kind == "response.output_text.annotation.added":
                    annotation = event.get("annotation")
                    if isinstance(annotation, dict):
                        annotations.append(annotation)
                elif kind == "response.output_text.delta":
                    delta = event.get("delta")
                    if not isinstance(delta, str):
                        raise SubscriptionError("invalid_stream")
                    text_size += len(delta.encode())
                    if text_size > MAX_OUTPUT_BYTES:
                        raise SubscriptionError("response_too_large")
                    text.append(delta)
                elif kind == "response.completed":
                    completed = event.get("response")
                    if not isinstance(completed, dict) or completed.get("status") != "completed":
                        raise SubscriptionError("invalid_completion")
                    break
        if completed is None:
            raise SubscriptionError("interrupted_stream")
        final_items = completed.get("output", [])
        if not isinstance(final_items, list):
            raise SubscriptionError("invalid_completion")
        stream_items = [done_items[index] for index in sorted(done_items)]
        refs = _sources({"output": [
            {"content": [{"annotations": annotations}]}, *final_items, *stream_items,
        ]})
        output = "".join(text)
        if not output:
            final = []
            for item in final_items or stream_items:
                if not isinstance(item, dict):
                    continue
                content = item.get("content", [])
                for part in content if isinstance(content, list) else []:
                    if isinstance(part, dict) and part.get("type") == "output_text" and isinstance(part.get("text"), str):
                        final.append(part["text"])
            output = "".join(final)
        if not output.strip():
            raise SubscriptionError("empty_response")
        if len(output.encode()) > MAX_OUTPUT_BYTES:
            raise SubscriptionError("response_too_large")
        if schema is not None:
            try:
                fenced = re.fullmatch(r"\s*```(?:json)?\s+(.+?)\s*```\s*", output, re.IGNORECASE | re.DOTALL)
                result = json.loads(fenced.group(1) if fenced else output)
                if not isinstance(result, dict):
                    raise ValueError
            except ValueError:
                raise SubscriptionError("invalid_json_response") from None
            if search:
                result["_grounding_sources"] = refs
        else:
            result = {"text": output, "sources": refs[:12]}
        return result
