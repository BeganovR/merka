from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import suppress
from datetime import datetime

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, TelegramError

from foodbot.followups import is_followup, is_quick_followup
from foodbot.readiness import record_pipeline_success
from foodbot.retries import RetryQueue

log = logging.getLogger(__name__)
QUICK_FOLLOWUP_WINDOW = 120
BACKGROUND_RETRY_IDLE_SECONDS = 45
PHOTO_MENTION = re.compile(r"\b(?:фото[а-яё]*|фотк[а-яё]*|сним(?:ок|к[а-яё]*)|скрин[а-яё]*|этикетк[а-яё]*)\b", re.I)
FAILURE_MESSAGES = {
    "followup_waiting": "Сначала нужно обработать предыдущую запись.",
    "telegram_delivery": "Не удалось показать ответ в Telegram.",
    "transcription": "Не удалось расшифровать голосовое.",
    "media_download": "Не удалось скачать вложение из Telegram.",
    "media_or_transcription": "Не удалось прочитать вложение.",
    "model_response_invalid": "Не удалось проверить расчёт по ответу модели.",
    "provider_unavailable": "Сервис распознавания пока не ответил.",
    "invalid_input": "Не удалось разобрать данные записи.",
    "input_limit": "Вложение превышает допустимый размер или длительность.",
}


class InputRecovery:
    def __init__(self, app):
        self.app = app
        self.store = app.store
        self.queue = RetryQueue(self.store)
        self.active = set()
        self.background = set()
        self.leases = {}
        self.progress_tasks = {}
        self.recognition_tasks = {}
        self.completions = {}
        self.status_lock = asyncio.Lock()

    def capture(self, update, event_key, *, edited_origin=None, delay=0):
        entry = self.store.food_input(event_key)
        if not entry:
            return None
        message = update.effective_message
        pending = self.store.get_state("pending") or {}
        route = {"day": entry["day"], "edited_origin": edited_origin, "kind": entry["kind"],
                 "received_pending": pending.get("token")}
        prior = next((row for row in self.store.food_inputs(limit=20)
                      if row["event_key"] != event_key and row["day"] == entry["day"]
                      and not row["metadata"].get("lookup_only")), None)
        reply = message.reply_to_message
        if prior:
            route["followup_input"] = prior["event_key"]
            prior_job = self.queue.get(prior["event_key"])
            if (not edited_origin and not reply and
                    0 <= time.time() - datetime.fromisoformat(prior["created_at"]).timestamp()
                    <= QUICK_FOLLOWUP_WINDOW and
                    (prior["kind"] == "photo" or entry["kind"] == "photo" and not entry["text"]) and
                    (prior["event_key"] in self.active or prior["status"] in {"received", "transcribed", "draft"})):
                route["photo_predecessor"] = prior["event_key"]
            if (not delay and not edited_origin and not reply and prior_job
                    and (prior["event_key"] in self.active
                         or (prior_job["state"] == "queued"
                             and 0 <= time.time() - prior_job["created_at"] <= QUICK_FOLLOWUP_WINDOW)
                         or (prior["event_key"] in self.app.service.pending_inputs(pending)
                             and 0 <= time.time() - prior_job["updated_at"] <= QUICK_FOLLOWUP_WINDOW))):
                route["quick_followup_input"] = prior["event_key"]
        if reply:
            route["reply_entry_id"] = self.store.get_state(f"message_meal:{reply.message_id}")
            route["expected_draft"] = self.store.get_state(f"message_draft:{reply.message_id}")
            if reply.message_id == self.store.get_state("dashboard", {}).get("message_id"):
                route.update(reply_dashboard=True, reply_entry_id=None,
                             reply_day=self.store.get_state("dashboard_view", {}).get("day", entry["day"]))
                if entry["kind"] == "photo" and self.store.get_state("dashboard_view", {}).get("kind", "day") == "day":
                    route["label_meals"] = [meal["id"] for meal in self.store.meals(route["reply_day"])]
        if edited_origin:
            route["expected_draft"] = pending.get("token")
        payload = {"update": json.loads(update.to_json()), "routing": route}
        self.queue.enqueue(event_key, payload, delay=delay)
        if delay or event_key in self.active:
            return None
        job = self.queue.claim(event_key)
        if job:
            self.start(job, update.get_bot())
        return job

    def start(self, job, bot, *, background=False):
        key = job["event_key"]
        self.active.add(key)
        if background:
            self.background.add(key)
        self.completions[key] = asyncio.Event()
        self.leases[key] = job["lease_token"]
        self.progress_tasks[key] = asyncio.create_task(self.delayed_progress(bot, key))

    async def delayed_progress(self, bot, event_key):
        await asyncio.sleep(2)
        if (not self.is_current(event_key)
                or event_key in self.background and not self.ready_for_background_retry(event_key=event_key)):
            return
        await self.status(bot, event_key, "Сообщение сохранено. Считаю состав и калории.", cancellable=True)
        await asyncio.sleep(30)
        if (self.is_current(event_key)
                and (event_key not in self.background or self.ready_for_background_retry(event_key=event_key))):
            await self.status(bot, event_key, "Расчёт ещё идёт. Пришлю карточку, когда она будет готова.",
                              cancellable=True, existing_only=True)

    async def recognize(self, event_key, operation):
        task = asyncio.create_task(operation)
        self.recognition_tasks[event_key] = task
        try:
            return await task
        except asyncio.CancelledError:
            job = self.queue.get(event_key)
            if job and job["state"] == "cancelled":
                return {"superseded": True}
            raise
        finally:
            self.recognition_tasks.pop(event_key, None)

    async def stop_progress(self, event_key):
        task = self.progress_tasks.pop(event_key, None)
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self.active.discard(event_key)
        self.background.discard(event_key)
        self.leases.pop(event_key, None)
        completion = self.completions.pop(event_key, None)
        if completion:
            completion.set()

    @staticmethod
    def followup_predecessor(route, text, *, automatic_photos=True):
        if is_followup(text) or (route.get("kind") == "photo" and re.search(
                r"\b(?:поправь|исправь|пересчитай|уточни)\b", text, re.I) and re.search(
                r"\b(?:кбжу|ккал|калори\w*|этикетк\w*)\b", text, re.I)):
            return route.get("followup_input")
        if is_quick_followup(text) and route.get("quick_followup_input"):
            return route["quick_followup_input"]
        if automatic_photos and (route.get("kind") == "photo" or PHOTO_MENTION.search(text)):
            return route.get("photo_predecessor")
        return None

    async def wait_for_previous(self, event_key, prior):
        completion = self.completions.get(prior)
        if completion and prior != event_key and prior not in self.background:
            await completion.wait()

    async def status(self, bot, event_key, text, *, retry=False, cancellable=False, existing_only=False):
        keyboard = None
        if retry:
            buttons = [InlineKeyboardButton("Повторить", callback_data="retry_input:" + event_key)]
            if (self.store.food_input(event_key) or {}).get("status") not in {"draft", "logged"}:
                buttons.append(InlineKeyboardButton("Отмена", callback_data="retry_cancel:" + event_key))
            keyboard = InlineKeyboardMarkup([buttons])
        elif cancellable:
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Отмена", callback_data="retry_cancel:" + event_key)]])
        async with self.status_lock:
            state = self.store.get_state("input_progress", {})
            if existing_only and state.get("event_key") != event_key:
                return
            options = {"reply_markup": keyboard, "read_timeout": 3, "write_timeout": 3,
                       "connect_timeout": 3, "pool_timeout": 3}
            if state.get("message_id"):
                try:
                    await bot.edit_message_text(text, chat_id=self.app.config.owner_id,
                                                message_id=state["message_id"], **options)
                    self.store.set_state("input_progress", {**state, "event_key": event_key})
                    return
                except BadRequest as error:
                    if "not modified" in str(error).lower():
                        self.store.set_state("input_progress", {**state, "event_key": event_key})
                        return
                    if not any(value in str(error).lower() for value in ("not found", "can't be edited")):
                        return
                    self.store.delete_state("input_progress")
                except TelegramError:
                    return
            try:
                await self.app.chat_cleanup.run(bot, kinds={"notice", "view", "error"})
                sent = await bot.send_message(self.app.config.owner_id, text, disable_notification=True, **options)
            except TelegramError:
                log.warning("Input saved; progress delivery unavailable")
                return
            self.store.set_state("input_progress", {"message_id": sent.message_id, "event_key": event_key})
            self.store.set_state("ui_notice", sent.message_id)

    async def clear_status(self, bot, event_key):
        async with self.status_lock:
            state = self.store.get_state("input_progress", {})
            if state.get("event_key") != event_key:
                return
            self.store.delete_state("input_progress")
            if state.get("message_id"):
                await self.app.chat_cleanup.remove(bot, [state["message_id"]])

    async def succeeded(self, bot, event_key):
        job = self.queue.get(event_key)
        if job and job["state"] == "running" and self.queue.succeed(event_key, self.leases.get(event_key, "")):
            record_pipeline_success(self.store, "telegram_delivery")
        await self.stop_progress(event_key)
        await self.clear_status(bot, event_key)

    async def failed(self, bot, event_key, *, error_type, retryable=True, detail=None):
        job = self.queue.get(event_key)
        if not job:
            return False
        if job["state"] == "running":
            job = self.queue.fail(event_key, self.leases.get(event_key, ""), error_type=error_type, retryable=retryable)
        await self.stop_progress(event_key)
        if not job or job["state"] in {"done", "cancelled"}:
            return True
        stale = error_type in {"stale_draft", "stale_edit", "ambiguous_edit"}
        if stale:
            text = "Карточка уже закрыта или изменена. Сообщение сохранено. Пришли исправление новым сообщением."
        else:
            reason = detail or FAILURE_MESSAGES.get(error_type, "Не удалось завершить обработку.")
            text = f"{reason} Сообщение сохранено."
            if retryable:
                retry_hint = "Повторю автоматически." if job["state"] == "queued" else "Можно нажать «Повторить»."
                text += f" {retry_hint}"
        await self.status(bot, event_key, text, retry=retryable and not stale, cancellable=not retryable and not stale)
        return True

    def ready_for_background_retry(self, *, event_key=None):
        if (self.active.difference((event_key,)) or self.app.asr_lock.locked()
                or (event_key is None and self.app.processing_lock.locked())
                or self.store.get_state("pending")):
            return False
        last_contact = self.store.get_state("last_user_contact")
        if isinstance(last_contact, str):
            try:
                contact = datetime.fromisoformat(last_contact)
            except ValueError:
                return True
            now = self.app.now()
            contact = contact if contact.tzinfo else contact.replace(tzinfo=now.tzinfo)
            return (now - contact).total_seconds() >= BACKGROUND_RETRY_IDLE_SECONDS
        return True

    async def run(self, context, *, event_key=None, manual=False):
        if event_key and event_key in self.active:
            return
        if manual and event_key:
            self.queue.retry(event_key)
        background = event_key is None
        if event_key:
            job = self.queue.claim(event_key)
        else:
            if not self.ready_for_background_retry():
                return
            job = None
            for candidate in self.queue.list_pending():
                if candidate["event_key"] not in self.active:
                    job = self.queue.claim(candidate["event_key"])
                    if job:
                        break
        if not job:
            return
        key = job["event_key"]
        self.start(job, context.bot, background=background)
        try:
            update = Update.de_json(job["payload"]["update"], context.bot)
            await self.app.retry(update, context, event_key=key, claimed_job=job, background=background, manual=manual)
        except (ValueError, KeyError, TypeError):
            await self.failed(context.bot, key, error_type="invalid_recovery_payload", retryable=False)
        except TelegramError:
            await self.failed(context.bot, key, error_type="telegram_delivery")
        except Exception as error:
            log.error("Input retry failed error_type=%s", type(error).__name__)
            await self.failed(context.bot, key, error_type=type(error).__name__)
        finally:
            await self.stop_progress(key)

    async def cancel(self, bot, event_key, *, remove_input=True):
        entry = self.store.food_input(event_key)
        if entry and entry["status"] in {"logged", "draft"}:
            return
        with self.store.transaction():
            if not self.queue.cancel(event_key) and not (entry and entry["status"] == "cancelled"):
                return
            if entry:
                self.store.update_food_input(event_key, status="cancelled")
        task = self.recognition_tasks.get(event_key)
        if task:
            task.cancel()
        await self.stop_progress(event_key)
        await self.clear_status(bot, event_key)
        if remove_input:
            await self.app.chat_cleanup.remove(bot, self.app.input_message_ids([event_key]))

    async def cancel_draft_followups(self, bot, pending):
        inputs = set(self.app.service.pending_inputs(pending))
        for job in self.queue.list_pending():
            key = job["event_key"]
            route = job["payload"].get("routing", {})
            entry = self.store.food_input(key) or {}
            if key not in inputs and (
                route.get("expected_draft") == pending["token"]
                or self.followup_predecessor(route, entry.get("text") or "", automatic_photos=False) in inputs
            ):
                await self.cancel(bot, key)

    async def close(self):
        for key in list(self.progress_tasks):
            await self.stop_progress(key)

    def is_current(self, event_key, *, lease_token=None):
        job = self.queue.get(event_key)
        return bool(job and job["state"] == "running" and event_key in self.active
                    and job["lease_token"] == self.leases.get(event_key)
                    and (lease_token is None or job["lease_token"] == lease_token))

    def can_commit(self, event_key, action, *, pending_token=None, predecessor=None, manual_retry=False,
                   lease_token=None):
        if not self.is_current(event_key, lease_token=lease_token):
            return False
        job = self.queue.get(event_key)
        route = job["payload"].get("routing", {})
        pending = self.store.get_state("pending") or {}
        current = pending.get("token")
        if predecessor:
            if current != pending_token:
                return False
            if predecessor in self.app.service.pending_inputs(pending):
                return True
        if route.get("expected_draft") and route["expected_draft"] != current:
            return False
        relative = action is None or action.intent == "cancel" or action.draft_mode in {"append", "replace"}
        if relative and (job["attempts"] > 1 or manual_retry):
            return current == route.get("received_pending") == pending_token
        return not relative or pending_token == current
