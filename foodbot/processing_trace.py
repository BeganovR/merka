from __future__ import annotations

import json
import logging
import re
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic
from urllib.parse import urlsplit

TRACE_KEY = "debug:food_processing"
log = logging.getLogger(__name__)
_current = ContextVar("food_processing_trace", default=None)
_URL = re.compile(r"https?://[^\s<>]+", re.I)
_SECRET = re.compile(
    r"(?i)\b\d{6,12}:[a-z0-9_-]{20,}\b|"
    r"\b(?:sk-|gsk_|ya29\.|AIza)[a-z0-9_.-]{15,}|"
    r"\b(?:bearer|api[ _-]?key|token|password|токен|пароль)\s*[:=]?\s*\S+"
)


def _url_origin(match):
    try:
        url = urlsplit(match[0])
        host = url.hostname
    except ValueError:
        return "[скрыто]"
    if not host or not re.fullmatch(r"[\w.-]+", host):
        return "[скрыто]"
    return f"{url.scheme}://{host}/…"


def clean(value, limit=200):
    return _SECRET.sub("[скрыто]", _URL.sub(_url_origin, str(value)))[:limit]


def active():
    return _current.get() is not None


def note(**values):
    if (entry := _current.get()) is not None:
        entry.update(values)


@contextmanager
def stage(name):
    entry = _current.get()
    if entry is None:
        yield
        return
    started = monotonic()
    try:
        yield
    finally:
        entry.setdefault("_intervals", {}).setdefault(name, []).append((started, monotonic()))


def _elapsed(intervals):
    duration = 0.0
    end = 0.0
    for start, stop in sorted(intervals):
        duration += max(0, stop - max(start, end))
        end = max(end, stop)
    return round(duration, 3)


def note_model(provider, model, context_chars=None):
    if (entry := _current.get()) is not None:
        models = entry.setdefault("models", [])
        model = clean(f"{provider}/{model}", 90)
        if model and model not in models and len(models) < 8:
            models.append(model)
        if context_chars is not None:
            entry.setdefault("sent_context_chars", {})[clean(provider, 30)] = context_chars


def context_size(parts):
    if active():
        for part in parts:
            text = part.get("text")
            if not isinstance(text, str) or not text.startswith("{"):
                continue
            try:
                payload = json.loads(text)
            except ValueError:
                continue
            if (isinstance(payload, dict) and "message" in payload
                    and isinstance(context := payload.get("context"), dict)):
                return len(json.dumps(context, ensure_ascii=False, separators=(",", ":")))
    return None


def note_source(name, stage, outcome):
    if (entry := _current.get()) is not None:
        checks = entry.setdefault("source_checks", [])
        row = [clean(name, 120), clean(stage, 40), clean(outcome, 120)]
        if len(checks) < 30 and row not in checks:
            checks.append(row)


def note_context(size, products):
    if active():
        note(context_chars=size, products=[
            clean(" ".join(str(product[key]) for key in ("name", "brand") if product.get(key)))
            for product in products[:12]
        ])


def _source_proof(item):
    evidence = item.get("nutrition_evidence") or {}
    kind = evidence.get("kind")
    source = evidence.get("source_url") or item.get("source_ref")
    track = evidence.get("search_track")
    return clean(" · ".join(value for value in (track, kind, source) if value))


def note_action(action, items):
    if active():
        note(action={key: value for key, value in {
            "intent": action.intent, "mode": action.draft_mode, "target": action.target_entry_id,
        }.items() if value is not None}, sources=[
            {
                "name": clean(item.get("name", "")), "type": item.get("source"),
                "proof": _source_proof(item),
                "outcome": "нет подтверждённого источника" if item.get("source") == "estimate"
                           and not (item.get("nutrition_evidence") or {}).get("kind") else None,
            }
            for item in items[:20]
        ])


@contextmanager
def capture(store, event_key, kind, transcript=None, *, save_if=None):
    entry = {"input": clean(event_key, 120), "kind": kind}
    if transcript:
        entry["transcript"] = clean(transcript, 900)
    if kind == "voice":
        meta = store.get_state("transcription_meta:" + event_key, {})
        if isinstance(meta.get("asr_s"), (int, float)):
            entry["asr_s"] = meta["asr_s"]
        if transcript and meta.get("asr_error"):
            entry["asr_error"] = clean(meta["asr_error"], 40)
    token = _current.set(entry)
    started = monotonic()
    try:
        yield entry
    except Exception as error:
        entry["error"] = clean(getattr(error, "error_type", type(error).__name__), 150)
        raise
    finally:
        entry["seconds"] = round(monotonic() - started, 3)
        entry["total_s"] = round(entry["seconds"] + entry.get("asr_s", 0), 3)
        for name, intervals in entry.pop("_intervals", {}).items():
            entry[f"{name}_s"] = _elapsed(intervals)
        _current.reset(token)
        if "error" in entry or save_if is None or save_if():
            try:
                with store.transaction():
                    entries = store.get_state(TRACE_KEY, [])
                    store.set_state(TRACE_KEY, [*entries[-49:], entry])
            except sqlite3.Error as error:
                log.warning("Could not save processing trace (%s)", type(error).__name__)
