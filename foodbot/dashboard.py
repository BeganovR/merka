from __future__ import annotations

import asyncio

import httpx
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError

from foodbot.chat_ui import ChatCleanup


class Dashboard:
    def __init__(self, store, owner_id: int):
        self.store, self.owner_id = store, owner_id
        self._lock = asyncio.Lock()

    @staticmethod
    def markup(keyboard):
        return keyboard.to_dict() if keyboard is not None else None

    async def pin(self, bot):
        state = self.store.get_state("dashboard")
        if not state or not state.get("text", "").startswith(("🗓 <b>", "<b>")):
            return
        if self.store.get_state("dashboard_pinned") == state["message_id"] or not hasattr(bot, "pin_chat_message"):
            return
        try:
            await bot.pin_chat_message(self.owner_id, state["message_id"], disable_notification=True)
        except TelegramError:
            return
        self.store.set_state("dashboard_pinned", state["message_id"])

    async def cleanup(self, bot):
        message_id = self.store.get_state("dashboard_cleanup")
        cleanup = ChatCleanup(self.store, self.owner_id)
        if type(message_id) is int:
            cleanup.track(message_id, seconds=0, kind="dashboard")
            self.store.delete_state("dashboard_cleanup")
        await cleanup.run(bot, kinds={"dashboard"})

    async def publish(self, bot, text: str, keyboard, *, event_key: str, notify=False, meal_id=None, view=None):
        async with self._lock:
            return await self._publish_locked(bot, text, keyboard, event_key=event_key, notify=notify,
                                              meal_id=meal_id, view=view)

    async def _publish_locked(self, bot, text: str, keyboard, *, event_key: str, notify=False, meal_id=None, view=None):
        delivered = self.store.get_state("dashboard_delivery:" + event_key)
        if delivered:
            return delivered["message_id"]
        claim = "dashboard:" + event_key
        if not self.store.claim(claim):
            return None
        old = self.store.get_state("dashboard")
        try:
            message = await bot.send_message(self.owner_id, text, reply_markup=keyboard,
                                             disable_notification=not notify, disable_web_page_preview=True, parse_mode="HTML")
        except (BadRequest, Forbidden, RetryAfter):
            self.store.release(claim)
            raise
        except NetworkError as error:
            if isinstance(error.__cause__, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                self.store.release(claim)
            else:
                self.store.set_state("dashboard_delivery_unknown", {"event": event_key})
            raise
        state = {"message_id": message.message_id, "text": text, "keyboard": self.markup(keyboard)}
        self.store.set_state("dashboard", state)
        if view is not None:
            self.store.set_state("dashboard_view", view)
        self.store.set_state("dashboard_delivery:" + event_key, state)
        if meal_id:
            self.store.set_state(f"message_meal:{message.message_id}", meal_id)
        if old and old["message_id"] != message.message_id:
            await self.cleanup(bot)
            self.store.delete_state(f"message_meal:{old['message_id']}")
            ChatCleanup(self.store, self.owner_id).track(old["message_id"], seconds=0, kind="dashboard")
            await self.cleanup(bot)
        await self.pin(bot)
        return message.message_id

    async def refresh(self, bot, text: str, keyboard):
        async with self._lock:
            return await self._refresh_locked(bot, text, keyboard)

    async def refresh_view(self, bot, render, *, event_key=None):
        async with self._lock:
            view = self.store.get_state("dashboard_view", {"kind": "day"})
            if view.get("kind") != "day":
                return
            text, keyboard = render(view)
            if event_key is not None:
                return await self._navigate_locked(bot, text, keyboard, event_key=event_key, view=view)
            return await self._refresh_locked(bot, text, keyboard)

    async def _refresh_locked(self, bot, text: str, keyboard, *, force=False, view=None):
        await self.cleanup(bot)
        old = self.store.get_state("dashboard")
        if not old or (not force and old.get("text") == text and old.get("keyboard") == self.markup(keyboard)):
            return
        try:
            await bot.edit_message_text(text, chat_id=self.owner_id, message_id=old["message_id"],
                                        reply_markup=keyboard, disable_web_page_preview=True, parse_mode="HTML")
        except BadRequest as error:
            if "not found" in str(error).lower() or "can't be edited" in str(error).lower():
                self.store.delete_state("dashboard")
                return
            if "not modified" not in str(error).lower():
                raise
        self.store.set_state("dashboard", {**old, "text": text, "keyboard": self.markup(keyboard)})
        if view is not None:
            self.store.set_state("dashboard_view", view)

    async def navigate(self, bot, text: str, keyboard, *, event_key: str, meal_id=None, view=None):
        async with self._lock:
            return await self._navigate_locked(bot, text, keyboard, event_key=event_key, meal_id=meal_id, view=view)

    async def _navigate_locked(self, bot, text: str, keyboard, *, event_key: str, meal_id=None, view=None):
        previous = self.store.get_state("dashboard")
        await self._refresh_locked(bot, text, keyboard, force=True, view=view)
        old = self.store.get_state("dashboard")
        if not old:
            message_id = await self._publish_locked(bot, text, keyboard, event_key=event_key, meal_id=meal_id, view=view)
            if message_id and previous and previous["message_id"] != message_id:
                self.store.delete_state(f"message_meal:{previous['message_id']}")
            return message_id
        if meal_id:
            self.store.set_state(f"message_meal:{old['message_id']}", meal_id)
        await self.pin(bot)
        return old["message_id"]
