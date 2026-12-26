from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import secrets
from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta
from html import escape
from time import monotonic
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
    WebAppInfo,
)
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)
from telegram.helpers import create_deep_linked_url

from foodbot import body_metrics, insights, personal, processing_trace, progress, walking
from foodbot.accounts import Accounts
from foodbot.catalog import PersonalFoods
from foodbot.chat_ui import ChatCleanup, clip_text, draft_card, plain_ui
from foodbot.cloud_receipts import dismiss_cloud_receipt, pending_cloud_receipt
from foodbot.coaching import (
    apply_agent_decision,
    render_agent_report,
    snapshot_report_decision,
    undo_agent_change,
)
from foodbot.config import Config
from foodbot.dashboard import Dashboard
from foodbot.followups import corrected_portion, is_followup, is_quick_followup
from foodbot.importers import parse_csv
from foodbot.input_recovery import FAILURE_MESSAGES, PHOTO_MENTION, InputRecovery
from foodbot.integrations import start_ingest
from foodbot.label_correction import correct_from_label
from foodbot.llm import AGENT_REPORT_SYSTEM, Action, Interpreter, ProviderError, clean_query
from foodbot.new_product import catalog_photo_request
from foodbot.phone import APK_URL, android_installer
from foodbot.presentation import day_card, macros
from foodbot.product_memory import compatible_names
from foodbot.readiness import record_pipeline_success
from foodbot.reminders import evening_text, reminder_due
from foodbot.report_history import due_reports, save_report
from foodbot.reports import period_report, report_evidence
from foodbot.research import NutritionResearch
from foodbot.safekeeping import local_backup, resources
from foodbot.scale_candidates import mark_message
from foodbot.scale_candidates import pending as pending_scale_weights
from foodbot.scale_candidates import resolve as resolve_scale_weight
from foodbot.service import DAY_COMPLETE, FoodService, confirms_draft
from foodbot.sources import FoodSources
from foodbot.storage import DEFAULT_PROFILE, Store
from foodbot.telegram_polling import PollingRequest
from foodbot.wakeup import weight_reminder_due
from foodbot.web_search import WebSearch
from foodbot.weekly_budget import current_weekly_budget, reconcile_weekly_budget, weekly_budget_enabled
from foodbot.xiaomi import XiaomiPairing

log = logging.getLogger(__name__)


HOME = InlineKeyboardMarkup([[InlineKeyboardButton("‹ Назад к рациону", callback_data="day:today")]])
ALBUM_SETTLE_SECONDS = 3.5
TEXT_ONLY_INPUT = re.compile(
    r"^\s*(?:(?:сегодня|вчера|сейчас|с\s+утра|утром|вечером)[,\s]+)*"
    r"(?:(?:вес|вешу|взвесил[а-яё]*)\b|\d{2,3}(?:[.,]\d{1,2})?\s*кг\b|\d{2,3}[.,]\d{1,2}[.!\s]*$|"
    r"(?:прош[её]л[а]?\s+)?\d[\d\s]*\s+шаг[а-яё]*\b|шаги\b|"
    r"(?:скажи\s*[:,]?\s*)?(?:сколько|что\s+я|какой\s+у\s+меня)\b)", re.I,
)
NEW_MEAL_INPUT = re.compile(
    r"^\s*(?:(?:сегодня|вчера)\s+)?(?:(?:на\s+)?(?:завтрак|обед|ужин|перекус)\b|"
    r"(?:съел[аи]?|выпил[аи]?|поел[аи]?)\s+(?!вс[её]-таки\b))", re.I,
)
PHOTO_PORTION_FOLLOWUP = re.compile(
    r"^\s*(?:(?:эта|моя)\s+)?порци[яию]\s+(?:был[аи]|оказал[а-яё]*|меньше|больше|примерно)\b", re.I,
)
COOK_FINISH = re.compile(r"\b(?:готов(?:о|ый выход)|выход|съел[аи]?|сохрани\s+рецепт)\b", re.I)
COOK_REMOVE = re.compile(r"(?:убери|убрать|исключи)\s+([а-яёa-z][а-яёa-z -]{1,60})[.!]?", re.I)
COOK_AMOUNT = re.compile(r"(?P<mass>\d+(?:[.,]\d+)?\s*(?:г|грамм(?:а|ов)?))\b", re.I)
COOK_CORRECTION = re.compile(r"([а-яёa-z][а-яёa-z -]{1,60})\s+было\s+(.+)", re.I)
COOK_NOUN_ENDING = re.compile(r"\b([а-яё]{3,}[бвгджзклмнпрстфхцчшщ])[аоуы]\b", re.I)
COOK_START = re.compile(r"начинаю\s+готовить(?:\s*:\s*|\s+)([^\n:,.!?]{1,160}?)\s*[.!]*", re.I)
COOK_CANCEL = re.compile(r"отмени(?:ть)?\s+готовку[.!]*", re.I)
CHAT_UNDO = re.compile(r"(?:отмени(?:ть)?\s+последнюю\s+запись|откати(?:ть)?\s+последнее)[.!]*", re.I)
CHAT_REPEAT = re.compile(r"повтори(?:\s+(?:пожалуйста[, ]+)?([^\n;!?]{1,160}?))?[.!\s]*", re.I)


def cooking_ingredients(parts):
    ingredients = []
    for text in parts:
        clean = text.strip().rstrip(".!")
        removal = COOK_REMOVE.fullmatch(clean)
        change = COOK_CORRECTION.fullmatch(clean)
        amount = COOK_AMOUNT.fullmatch(change[2]) if change else None
        if removal or amount:
            target = (removal or change)[1]
            matches = []
            for index, ingredient in enumerate(ingredients):
                old_mass = COOK_AMOUNT.search(ingredient)
                name = COOK_AMOUNT.sub("", ingredient, count=1).strip()
                if old_mass and (compatible_names(name, target) or
                                 COOK_NOUN_ENDING.sub(r"\1", name.casefold()) ==
                                 COOK_NOUN_ENDING.sub(r"\1", target.casefold())):
                    matches.append((index, old_mass))
            if len(matches) == 1:
                index, old_mass = matches[0]
                if removal:
                    ingredients.pop(index)
                else:
                    original = ingredients[index]
                    ingredients[index] = original[:old_mass.start()] + amount[0] + original[old_mass.end():]
                continue
        ingredients.append(text)
    return "\n".join(ingredients)


def draft_needs_photos(pending, text, *, editing=False):
    if corrected_portion(text) or DAY_COMPLETE.fullmatch(text) or TEXT_ONLY_INPUT.match(text):
        return False
    if editing or PHOTO_MENTION.search(text):
        return True
    if NEW_MEAL_INPUT.match(text):
        return False
    return bool(not pending.get("ready") or is_followup(text) or is_quick_followup(text)
                or PHOTO_PORTION_FOLLOWUP.match(text))

HELP = """Дневник питания

Напиши или скажи голосом, например:
• «Съел 200 г варёной гречки и 150 г курицы»
• «Съел йогурт [бренд], 180 г»
• Фото тарелки или упаковки с подписью о порции
• «Моя тарелка 26 см», «Что мне съесть?», «Проверь историю Xiaomi»
• «Мои замеры», «Как делать замеры», «Талия 83, бёдра 98»
• «Не 200, а 150 г» — лучше ответом на нужную запись
• «Повтори последнюю запись» или «Повтори творог» — создать карточку из дневника
• «78,4» — текущий вес
• «Вчера день полный» — отметить, что вся еда за вчера записана
• «Приготовил гуляш с курицей, на 100 г 150 ккал, Б 18, Ж 5, У 8» — сохранить рецепт
• «Начинаю готовить запеканку» — собрать рецепт по шагам
• «Отмени последнюю запись» — отменить последнее изменение

Можно прислать фото блюда, этикетки или CSV веса и активности.
Чтобы записать съеденную еду, подтверди карточку.
Чтобы уточнить состав, ответь на карточку или дополни описание. Оценки отмечаю отдельно.
Для пересчёта по упаковке ответь на карточку фотографией таблицы КБЖУ. Для исправления сохранённой еды напиши или скажи, какое блюдо и что поменять.
Нажми «Отмена» на карточке, чтобы закрыть черновик. Для пошагового рецепта можно написать «Отмени готовку».
«На остаток» — варианты еды по запросу. Недельный баланс автоматически учитывается в дневном ориентире, без отдельных планов и ежедневных разборов в чате.

Ярлыки в меню бота:
/today — рацион и остаток
/week — обзор и тенденция
/month — месяц и план
/weight — вес
/recipes — сохранённые блюда
/recent — повторить привычное блюдо
/foods — мой каталог продуктов
/search продукт — найти пищевую ценность с источниками
/settings — ориентиры и уведомления
/connect — подключение телефона и весов
/export — выгрузка всех записей

Отчёты — по воскресеньям в 20:00 и первого числа в 10:00. Расписание меняется в Аналитике.
Норма, точность и расписание — во вкладке «Агент и Настройки» в Аналитике.
"""


def allowed(update: Update, owner_id: int) -> bool:
    return bool(owner_id > 0 and update.effective_user and update.effective_user.id == owner_id
                and update.effective_chat and update.effective_chat.type == "private"
                and update.effective_chat.id == owner_id)


class BotApp:
    def __init__(self, config: Config, *, is_guest=False):
        self.config = config
        self.is_guest = is_guest
        defaults = {key: value for key, value in DEFAULT_PROFILE.items()
                    if key not in {"age", "height_cm", "weight_kg", "sex"}} if is_guest else None
        defaults = {**(defaults or DEFAULT_PROFILE), "timezone": config.timezone}
        defaults.update(protein_g=100, fat_g=68, carbs_g=247)
        self.store = Store(config.db_path, profile_defaults=defaults)
        if is_guest:
            token = self.store.get_state("account:ingest_token")
            if not token:
                token = secrets.token_urlsafe(32)
                self.store.set_state("account:ingest_token", token)
            self.config = config = replace(config, ingest_token=token)
        self.accounts = Accounts(self.store) if not is_guest else None
        self.members: dict[int, BotApp] = {}
        self.scale_owner = self
        self.scale_lock = asyncio.Lock()
        self.client = httpx.AsyncClient(timeout=20, follow_redirects=False, limits=httpx.Limits(max_connections=8))
        self.interpreter = Interpreter(
            config, self.client, record_success=lambda stage: record_pipeline_success(self.store, stage))
        self.web_search = WebSearch()
        self.service = FoodService(self.store, self.interpreter, FoodSources(self.client, PersonalFoods(self.store)),
                                   NutritionResearch(self.interpreter, self.web_search))
        self.dashboard = Dashboard(self.store, config.owner_id)
        self.chat_cleanup = ChatCleanup(self.store, config.owner_id)
        self.ingest_runner = None
        self.lock = asyncio.Lock()
        self.processing_lock = asyncio.Lock()
        self.asr_lock = asyncio.Lock()
        self.report_lock = asyncio.Lock()
        self.suggestion_lock = asyncio.Lock()
        self.recovery = InputRecovery(self)
        self.store.analytics_change_callback = self.analytics_changed
        self.xiaomi = None
        self.xiaomi_devices = ()
        self.xiaomi_nonce = ""
        self.xiaomi_message = None
        self.xiaomi_history_login = False
        from foodbot.xiaomi_sync import XiaomiHistorySync
        self.xiaomi_history = XiaomiHistorySync(self.store, self.config.db_path.parent)

    def member(self, user_id):
        return self.members.get(user_id)

    def scale_recipients(self):
        owner = self.scale_owner
        members = owner.store.get_state("scale:shared_members", [])
        return (owner, *(owner.members[user_id] for user_id in members if user_id in owner.members))

    def member_by_token(self, token):
        return next((member for member in self.members.values()
                     if secrets.compare_digest(token.encode(), member.config.ingest_token.encode())), None)

    def open_member(self, user_id):
        if existing := self.member(user_id):
            return existing
        folder = self.config.db_path.parent / "accounts" / str(user_id)
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        member = BotApp(replace(self.config, owner_id=user_id, db_path=folder / "foodbot.sqlite3",
                                ingest_token="", scale_mac="", scale_require_confirmation=False), is_guest=True)
        member.scale_owner = self
        self.members[user_id] = member
        return member

    def dispatch(self, method):
        async def handle(update, context):
            chat, user = update.effective_chat, update.effective_user
            if not chat or chat.type != "private" or (method != "pinned_service" and (not user or user.id != chat.id)):
                return
            if chat.id == self.config.owner_id:
                target = self
            else:
                target = self.member(chat.id)
                if target is None and method == "start":
                    args = context.args or []
                    if chat.id not in self.accounts.ids():
                        if len(args) != 1 or not args[0].startswith("join_") or not self.accounts.redeem(args[0][5:], chat.id):
                            await update.effective_message.reply_text("Нужна действующая ссылка-приглашение от владельца.")
                            return
                    target = self.open_member(chat.id)
                    target.start_jobs(context.application)
                if target is None:
                    return
            await getattr(target, method)(update, context)
        return handle

    async def invite(self, update, context):
        if self.is_guest or not allowed(update, self.config.owner_id):
            return
        if context.args == ["cancel"]:
            self.accounts.revoke_invite()
            await self.notice(update, "Неиспользованная ссылка отключена.", seconds=60)
            return
        url = create_deep_linked_url(context.bot.username, "join_" + self.accounts.issue())
        sent = await update.effective_message.reply_text(
            f"Отправь ей эту ссылку:\n{url}\n\nОна действует 24 часа и открывает один личный дневник.",
            disable_web_page_preview=True,
        )
        self.chat_cleanup.track(sent.message_id, seconds=86400, kind="secret")

    def today(self):
        return datetime.now(ZoneInfo(self.store.profile().get("timezone", self.config.timezone))).date()

    def now(self):
        return datetime.now(ZoneInfo(self.store.profile().get("timezone", self.config.timezone)))

    def day_text(self, selected=None):
        today = self.today()
        day = selected or today
        if day == today and weekly_budget_enabled(self.store) and current_weekly_budget(self.store, str(day)) is None:
            reconcile_weekly_budget(self.store, day)
        summary = self.store.day_summary(day.isoformat())
        card = day_card(summary, now=self.now() if day == today else None)
        if day == today and (hint := walking.sync_hint(self.store, self.now())) and len(card) + len(hint) < 3890:
            card += "\n\n" + escape(hint)
        return card

    async def refresh_dashboard(self, bot, *, event_key=None):
        def render(view):
            view.setdefault("day", self.today().isoformat())
            selected = date.fromisoformat(view["day"])
            return self.day_text(selected), self.keyboard({"view_day": selected.isoformat()})

        return await self.dashboard.refresh_view(bot, render, event_key=event_key)

    async def analytics_changed(self):
        if not getattr(self, "telegram_bot", None):
            return
        async with self.lock:
            try:
                await self.refresh_dashboard(self.telegram_bot)
            except TelegramError:
                log.warning("Analytics saved; dashboard refresh will be retried")

    async def panel(self, update, text, keyboard=None, *, view="day", selected=None, meal_id=None):
        selected = selected or self.today()
        if view != "day":
            return await self.notice(update, text, keyboard or HOME, seconds=180, kind="view")
        if update.message:
            self.chat_cleanup.track(update.message.message_id, seconds=0, kind="input")
        result = await self.dashboard.navigate(update.get_bot(), text, keyboard or self.keyboard({"view_day": selected.isoformat()}),
                                              event_key=f"panel:{update.update_id}", meal_id=meal_id,
                                              view={"kind": view, "day": selected.isoformat()})
        if selected == self.today():
            self.store.set_state("dashboard_active_day", selected.isoformat())
            await self.chat_cleanup.run(update.get_bot(), kinds={"notice", "view", "error"})
        await self.chat_cleanup.run(update.get_bot())
        return result

    async def notice(self, update, text, keyboard=None, *, seconds=60, kind="notice", notify=False):
        bot = update.get_bot()
        mid = await self.push_notice(bot, text, keyboard, seconds=seconds, kind=kind, notify=notify)
        if update.message and kind != "error":
            self.chat_cleanup.track(update.message.message_id, seconds=seconds, kind="input")
        return mid

    async def push_notice(self, bot, text, keyboard=None, *, seconds=60, kind="notice", notify=False):
        if kind in {"notice", "view", "error", "reminder", "weight", "report"}:
            rows = list(keyboard.inline_keyboard) if isinstance(keyboard, InlineKeyboardMarkup) else []
            rows.append([InlineKeyboardButton("Понятно", callback_data="notice:dismiss")])
            keyboard = InlineKeyboardMarkup(rows)
        if kind in {"notice", "view", "error"}:
            await self.chat_cleanup.run(bot, kinds={"notice", "view", "error"})
        if kind == "pairing":
            await self.chat_cleanup.run(bot, kinds={"notice", "view", "error"})
            previous = self.store.get_state("ui_pairing_card")
            if previous:
                try:
                    await bot.edit_message_text(plain_ui(text), chat_id=self.config.owner_id, message_id=previous,
                        reply_markup=keyboard, parse_mode="HTML", disable_web_page_preview=True)
                except BadRequest as error:
                    if "not modified" not in str(error).lower():
                        previous = None
                if previous:
                    self.chat_cleanup.track(previous, seconds=seconds, kind=kind)
                    await self.cleanup_pairing(bot, keep=previous)
                    return previous
        sent = await bot.send_message(self.config.owner_id, plain_ui(text), reply_markup=keyboard,
                                      parse_mode="HTML", disable_notification=not notify, disable_web_page_preview=True)
        self.chat_cleanup.track(sent.message_id, seconds=seconds, kind=kind)
        self.store.set_state("ui_notice", sent.message_id)
        if kind == "pairing":
            self.store.set_state("ui_pairing_card", sent.message_id)
            await self.cleanup_pairing(bot, keep=sent.message_id)
        return sent.message_id

    async def cleanup_pairing(self, bot, *, keep=None):
        records = self.store.get_state("ui_cleanup:v1", {})
        await self.chat_cleanup.remove(bot, [int(mid) for mid, row in records.items()
                                             if row.get("kind") == "pairing" and int(mid) != keep])
        if keep is None:
            self.store.delete_state("ui_pairing_card")

    async def return_to_day(self, bot):
        await self.chat_cleanup.run(bot, kinds={"notice", "view", "error"})
        day = self.today().isoformat()
        await self.dashboard.navigate(bot, self.day_text(), self.keyboard({"view_day": day}),
            event_key="return-to-day:" + secrets.token_hex(8), view={"kind": "day", "day": day})

    async def touch(self, update, context):
        if allowed(update, self.config.owner_id):
            self.store.set_state("last_user_contact", self.now().isoformat())
            if update.callback_query:
                self.service.memory.record(f"callback:{update.update_id}", "user", "Нажата кнопка: " + (update.callback_query.data or ""),
                                           self.today().isoformat(), kind="button")
            elif update.message and (update.message.text or "").startswith("/"):
                text = update.message.text
                if re.match(r"^/start(?:@\w+)?\s+join_", text):
                    text = "/start"
                self.service.memory.record(f"command:{update.update_id}", "user", text,
                                           self.today().isoformat(), kind="command")

    async def pinned_service(self, update, context):
        message = update.effective_message
        if not message or not update.effective_chat or update.effective_chat.id != self.config.owner_id:
            return
        pinned = message.pinned_message
        async with self.lock:
            if not pinned or pinned.message_id != self.store.get_state("dashboard", {}).get("message_id"):
                return
            self.chat_cleanup.track(message.message_id, seconds=0, kind="service")
            await self.chat_cleanup.run(context.bot)

    def keyboard(self, result: dict):
        selected = date.fromisoformat(result.get("view_day", self.today().isoformat()))
        actions = []
        if url := self.config.mini_app_url:
            actions.append(InlineKeyboardButton("Аналитика", web_app=WebAppInfo(url)))
        if selected == self.today():
            actions.append(InlineKeyboardButton("На остаток", callback_data=f"advice:{selected}"))
        return InlineKeyboardMarkup([*([actions] if actions else []),
            [InlineKeyboardButton("< День", callback_data=f"day:prev:{selected}"),
             InlineKeyboardButton("Сегодня", callback_data="day:today"),
             InlineKeyboardButton("День >", callback_data=f"day:next:{selected}")],
        ])

    async def reply_result(self, update, result):
        if result.get("plain_insight"):
            if result.get("refresh_after_insight"):
                await self.refresh_dashboard(update.get_bot())
            await self.push_notice(update.get_bot(), escape(clip_text(result["text"])), seconds=240, kind="insight")
            await self.chat_cleanup.remove(update.get_bot(), self.input_message_ids(result["completed_inputs"]))
            return
        if result.get("lookup_only"):
            token = result.get("estimate_token")
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Записать это", callback_data="estimate:" + token)]]) if token else None
            await self.push_notice(update.get_bot(), escape(clip_text(result["text"])), keyboard, seconds=300 if token else 120)
            await self.chat_cleanup.remove(update.get_bot(), self.input_message_ids(result["completed_inputs"]))
            return
        if result.get("label_error"):
            await self.notice(update, escape(result["text"]), seconds=60, kind="notice")
            return
        if weekly_budget_enabled(self.store) and not result.get("draft"):
            reconcile_weekly_budget(self.store, self.today())
        if update.callback_query:
            self.service.memory.record(f"callback:{update.update_id}", "assistant", result["text"], self.today().isoformat(), kind="response")
        selected = date.fromisoformat(result.get("view_day", self.today().isoformat()))
        await self.chat_cleanup.run(update.get_bot(), kinds={"notice", "view", "error", "reminder"})
        pending = self.store.get_state("pending")
        if result.get("draft") and (not pending or pending.get("token") != result["draft"]):
            await self.notice(update, "Этот черновик уже изменён или закрыт.", seconds=15)
            return
        if selected == self.today():
            self.store.set_state("dashboard_active_day", selected.isoformat())
        try:
            await self.dashboard.navigate(update.get_bot(), self.day_text(selected), self.keyboard({"view_day": selected.isoformat()}),
                                          event_key=f"reply-dashboard:{update.update_id}", meal_id=result.get("meal_id"),
                                          view={"kind": "day", "day": selected.isoformat()})
        except TelegramError:
            if not result.get("draft"):
                raise
            log.warning("Dashboard unavailable; delivering food draft separately")
        completed_ids = self.input_message_ids(result.get("completed_inputs", []))
        await self.chat_cleanup.remove(update.get_bot(), [mid for mid in completed_ids if type(mid) is int])
        if result.get("draft"):
            ids = self.store.get_state("draft_input_ids", [])
            if update.message and update.message.message_id not in ids:
                ids.append(update.message.message_id)
                self.store.set_state("draft_input_ids", ids)
            await self.show_draft(update.get_bot(), result, notify=not update.callback_query)
            return
        if not pending:
            await self.clear_draft(update.get_bot())
        elif result.get("completed_inputs"):
            await self.show_draft(update.get_bot(), self.service.pending_result())
        if result.get("quiet") or result.get("meal_id") or result.get("is_day") or result["text"].startswith(("🗓 <b>", "<b>Рацион</b>")):
            if update.message:
                await self.chat_cleanup.remove(update.get_bot(), [update.message.message_id])
            return
        await self.notice(update, escape(clip_text(result["text"])), seconds=120)

    async def clear_draft(self, bot):
        state = self.store.get_state("draft_message", {})
        ids = []
        if state.get("message_id"):
            ids.append(state["message_id"])
        self.store.delete_state("draft_message")
        self.store.delete_state("draft_input_ids")
        await self.chat_cleanup.remove(bot, ids)

    async def show_draft(self, bot, result, *, notify=False, expanded=False):
        token = result["draft"]
        pending = self.store.get_state("pending", {})
        catalog_only = pending.get("catalog_only")
        row = []
        if result.get("ready"):
            intent = pending.get("action", {}).get("intent")
            label = result.get("confirm_label", "Записать")
            if not catalog_only and intent in {"log_meal", "log_recipe"}:
                label = "Записать оценку" if pending.get("estimate_warning") else "Записать"
            row.append(InlineKeyboardButton(label, callback_data="confirm:" + token))
            if not catalog_only and intent != "create_recipe" and result.get("can_half", True):
                row.append(InlineKeyboardButton("Половина", callback_data="half:" + token))
        row.append(InlineKeyboardButton("Отмена", callback_data="cancel:" + token))
        rows = [row]
        items = pending.get("items", [])
        collapsible = (result.get("ready") and not catalog_only and len(items) >= 4
                       and pending.get("action", {}).get("intent") == "log_meal"
                       and not any(pending.get(k) for k in ("label_change", "before_draft", "before_meal"))
                       and not any((item.get("nutrition_evidence") or {}).get("unknown_macros") for item in items))
        if collapsible:
            switch = ("Свернуть", "short:") if expanded else ("Подробнее", "more:")
            rows = [[row[0], InlineKeyboardButton("Изменить", callback_data="revise:" + token)],
                    [InlineKeyboardButton(switch[0], callback_data=switch[1] + token), *row[1:]]]
        if self.service.can_adjust_estimate(pending):
            rows.append([InlineKeyboardButton("−20%", callback_data=f"adjust:down:{token}"),
                         InlineKeyboardButton("+20%", callback_data=f"adjust:up:{token}")])
        keyboard = InlineKeyboardMarkup(rows)
        queued = len(self.store.get_state("pending_queue", []))
        footer = ""
        if event_key := pending.get("event_key"):
            review = self.store.get_state("transcription_meta:" + event_key, {}).get("nutrition_review", [])
            labels = {"portion": "размер порции", "energy": "калорийность", "protein": "белки",
                      "fat": "жиры", "carbs": "углеводы"}
            uncertain = [label for key, label in labels.items() if key in review]
            if uncertain:
                footer = "\n\nПроверь по голосовому: " + ", ".join(uncertain) + "."
        if queued:
            footer += f"\n\nЕщё не подтверждено: {queued}. Покажу после этой карточки."
        transcript = next((value for key in reversed(self.service.pending_inputs(pending))
                           if (value := self.store.get_state("transcript:" + key))), "")
        text = draft_card(pending, result, footer=footer, transcript=transcript, compact=collapsible and not expanded)
        state = self.store.get_state("draft_message")
        replace = notify and (not state or (not result.get("ready") and state.get("token") != token))
        if state and not replace:
            try:
                await bot.edit_message_text(text, chat_id=self.config.owner_id, message_id=state["message_id"],
                                            reply_markup=keyboard, parse_mode="HTML", disable_web_page_preview=True)
            except BadRequest as error:
                detail = str(error).lower()
                if "not modified" not in detail:
                    if "not found" not in detail and "can't be edited" not in detail:
                        raise
                    replace = True
        if not state or replace:
            sent = await bot.send_message(self.config.owner_id, text, reply_markup=keyboard,
                                          disable_notification=not notify, parse_mode="HTML",
                                          disable_web_page_preview=True)
            message_id = sent.message_id
        else:
            message_id = state["message_id"]
        with self.store.transaction():
            self.store.set_state("draft_message", {"message_id": message_id, "token": token})
            self.store.set_state(f"message_draft:{message_id}", token)
            if replace and state:
                self.chat_cleanup.track(state["message_id"], seconds=0)
        await self.chat_cleanup.run(bot)

    async def start(self, update: Update, context):
        if not allowed(update, self.config.owner_id):
            return
        await self.remove_legacy_keyboard(context.bot)
        await self.show(update, "today")
        if self.is_guest and not self.store.get_state("account:welcomed"):
            await self.notice(update, "Твой дневник готов. Отправь описание еды, фото или голосовое. "
                "Вес можно отправить числом с запятой. Свои цели выбери в «Аналитика → Отчёты → Настройки»; "
                "пока в рационе показаны стартовые ориентиры приложения.", seconds=1800)
            self.store.set_state("account:welcomed", True)

    async def remove_legacy_keyboard(self, bot):
        if self.store.get_state("ui_v6_keyboard_removed"):
            return
        sent = await bot.send_message(self.config.owner_id, "Интерфейс обновлён.", reply_markup=ReplyKeyboardRemove(), disable_notification=True)
        self.chat_cleanup.track(sent.message_id, seconds=0)
        self.store.set_state("ui_v6_keyboard_removed", True)
        await self.chat_cleanup.run(bot)

    async def help(self, update, context):
        if allowed(update, self.config.owner_id):
            await self.panel(update, escape(HELP), view="help")

    async def show(self, update, kind: str, selected=None):
        selected = selected or self.today()
        if kind in {"week", "month", "weight", "activity", "accuracy"}:
            tab = {"week": "week", "month": "month", "weight": "weight", "activity": "weight", "accuracy": "agent"}[kind]
            title = {"week": "Неделя", "month": "Месяц", "weight": "Вес и шаги", "activity": "Вес и шаги", "accuracy": "Настройки и точность"}[kind]
            if not self.config.mini_app_url:
                if kind in {"week", "month", "activity"}:
                    period = "month" if kind == "month" else "week"
                    text = period_report(self.store, selected, period)["text"]
                elif kind == "weight":
                    from foodbot.presentation import weight_card
                    text = weight_card(self.store.weights(limit=180))
                else:
                    text = insights.answer(self.store, selected, "quality")
                await self.notice(update, escape(text), seconds=240)
                return
            rows = [[InlineKeyboardButton("Открыть Аналитику", web_app=WebAppInfo(self.config.mini_app_url + "#" + tab))]]
            if kind == "week":
                rows.append([InlineKeyboardButton("Обновить ИИ-разбор", callback_data=f"report_chart:week:{selected}")])
            await self.notice(update, title, InlineKeyboardMarkup(rows), seconds=60)
            return
        if kind == "today":
            text = self.day_text(selected)
            await self.panel(update, text, self.keyboard({"view_day": selected.isoformat()}), selected=selected)
            return
        elif kind in {"stocks", "protein_options"}:
            await self.show(update, "today", selected)
            return
        elif kind == "recipes":
            recipes = self.store.recipes()
            text = "Сохранённые рецепты\n\n" + ("\n".join(f"• {r['name']} · всё блюдо {r['totals']['kcal']:.0f} ккал" for r in recipes[:30])
                if recipes else "Пришли название блюда, состав и граммовки. Если знаешь, добавь вес готового блюда.")
            text += "\n\nЧтобы учесть порцию: «Съел 1/3 [название]»."
            keyboard = HOME
        elif kind == "recent":
            meals = self.store.recent_meals(limit=60)
            local = self.now().astimezone(ZoneInfo(self.store.profile()["timezone"]))
            def slot(hour):
                return 0 if hour < 12 else 1 if hour < 17 else 2

            usual = Counter()
            names = {}
            for meal in meals:
                if not meal["items"]:
                    continue
                names_in_meal = tuple(sorted(item["name"].casefold() for item in meal["items"]))
                names.setdefault(names_in_meal, meal)
                logged_at = datetime.fromisoformat(meal["created_at"]).astimezone(local.tzinfo)
                if str(logged_at.date()) == meal["day"] and slot(logged_at.hour) == slot(local.hour):
                    usual[names_in_meal] += 1
            unique = sorted(names, key=lambda key: -usual[key])[:6]
            rows = []
            for index, key in enumerate(unique):
                meal = names[key]
                row = [InlineKeyboardButton(f"{meal['description'][:45]} · {meal['totals']['kcal']:.0f} ккал",
                                            callback_data=f"repeat:{meal['id']}")]
                if index < 2:
                    row.append(InlineKeyboardButton("½ порции", callback_data=f"repeat:{meal['id']}:half"))
                rows.append(row)
            text = ("Повтор привычного блюда\n\nВыбери порцию. Запись появится после подтверждения."
                    if rows else "Сначала запиши блюдо, чтобы здесь появились порции для повтора.")
            keyboard = InlineKeyboardMarkup(rows) if rows else HOME
        elif kind == "foods":
            from foodbot.new_product import product_listing
            catalog = self.service.sources.catalog
            text = product_listing(catalog.products.list(limit=20))
            keyboard = HOME
        else:
            records = self.store.activities(self.today().isoformat())
            text = "Активность сегодня\n\n" + ("\n".join(f"• {a['source']}: {a.get('steps') if a.get('steps') is not None else '—'} шагов, "
                f"{a.get('active_kcal') if a.get('active_kcal') is not None else '—'} активных ккал, "
                f"{a.get('minutes') if a.get('minutes') is not None else '—'} мин" for a in records)
                if records else "Данных пока нет. Можно написать число шагов или «Подключи телефон».")
            text += "\n\nАктивность не увеличивает пищевой бюджет автоматически."
            keyboard = HOME
        text = text[:3500]
        while len(escape(text)) > 3900:
            text = text[:max(0, len(text) * 3900 // len(escape(text)) - 1)]
        await self.panel(update, escape(text), keyboard, view=kind, selected=selected)

    async def show_edit_meals(self, update, selected: date, page=0):
        meals = self.store.meals(selected.isoformat())
        page = min(max(0, page), max(0, (len(meals) - 1) // 10))
        rows = [[InlineKeyboardButton(
            f"{meal['description'][:45]} · {meal['totals']['kcal']:.0f} ккал",
            callback_data=f"edit:{meal['id']}")] for meal in meals[page * 10:(page + 1) * 10]]
        navigation = []
        if page:
            navigation.append(InlineKeyboardButton("< Назад", callback_data=f"view:edit_meals:{selected}:{page - 1}"))
        if (page + 1) * 10 < len(meals):
            navigation.append(InlineKeyboardButton("Далее >", callback_data=f"view:edit_meals:{selected}:{page + 1}"))
        if navigation:
            rows.append(navigation)
        rows.append([InlineKeyboardButton("< К рациону", callback_data=f"day:view:{selected}")])
        text = "<b>Изменить запись</b>\n\n" + ("Выбери приём пищи." if meals else "За этот день нет записей.")
        await self.dashboard.navigate(update.get_bot(), text, InlineKeyboardMarkup(rows),
                                      event_key=f"edit-meals:{update.update_id}",
                                      view={"kind": "edit_meals", "day": selected.isoformat()})

    async def enrich_report(self, report, *, apply=False):
        expected_rev = self.store.goal_revision()
        context = report.get("agent_context", report)
        payload = (self.config.chatgpt_report_model, AGENT_REPORT_SYSTEM, report_evidence(context))
        fingerprint = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()
        key = f"agent_review:{report['period']}:{report['end']}"
        cached = self.store.get_state(key, {})
        decision = cached.get("decision") if cached.get("fingerprint") == fingerprint and cached.get("goal_revision") == expected_rev else None
        if decision is None:
            try:
                async with asyncio.timeout(90):
                    decision = await self.interpreter.review_report(context)
            except (ProviderError, ValueError, httpx.HTTPError, TimeoutError) as error:
                log.warning("Report agent unavailable; preserving current targets")
                if bot := getattr(self, "telegram_bot", None):
                    await self.subscription_notice(bot, error)
                decision = snapshot_report_decision(report, self.store.profile())
            else:
                self.store.set_state(key, {"fingerprint": fingerprint, "decision": decision, "goal_revision": expected_rev})
                if bot := getattr(self, "telegram_bot", None):
                    await self.subscription_notice(bot)
        weights = report["metrics"]["weight"]
        if decision["verdict"] == "insufficient_data" and any(
                weights.get(key) is not None for key in ("week_over_week_kg", "ema_trend_kg_per_week")):
            decision = snapshot_report_decision(report, self.store.profile())
        outcome = apply_agent_decision(self.store, report, decision, self.today(), apply=apply, expected_rev=expected_rev)
        report["agent_html"] = render_agent_report(report, outcome)
        if report["period"] == "week":
            summary = body_metrics.body_report(self.store, date.fromisoformat(report["end"]), weekly=True)
            if summary and len(report["agent_html"]) + len(summary) < 3900:
                report["agent_html"] += "\n\n" + escape(summary)
        from html import unescape
        report["text"] = unescape(re.sub(r"<[^>]+>", "", report["agent_html"]))
        report["caption"] = report["text"][:1000]
        report["proposal"] = None
        save_report(self.store, report, self.now())
        return report

    async def command_view(self, update, context):
        if allowed(update, self.config.owner_id):
            await self.show(update, update.effective_message.text.split()[0].split("@")[0][1:])

    async def settings(self, update, context):
        if not allowed(update, self.config.owner_id):
            return
        if not self.config.mini_app_url:
            await self.notice(update, "Ориентиры: /goal ккал белки жиры. Для Mini App настройте HTTPS и ключ импорта в .env.", seconds=120)
            return
        await self.notice(update, "Настройки и точность", InlineKeyboardMarkup([
            [InlineKeyboardButton("Открыть настройки", web_app=WebAppInfo(self.config.mini_app_url + "#agent"))],
        ]), seconds=60)

    async def goal(self, update, context):
        if not allowed(update, self.config.owner_id):
            return
        try:
            values = [float(a.replace(",", ".")) for a in context.args]
            if len(values) != 3:
                raise ValueError("Формат: /goal 2000 140 65")
            kcal, protein, fat = values
            if not (1800 <= kcal <= 4000 and 90 <= protein <= 220 and 45 <= fat <= 140):
                raise ValueError("Диапазоны: 1800–4000 ккал, 90–220 г белка, 45–140 г жиров")
            carbs = (kcal - protein * 4 - fat * 9) / 4
            if carbs < 80:
                raise ValueError("При таком сочетании слишком мало энергии остаётся на углеводы")
            async with self.lock:
                self.store.change_goal(f"goal-command:{update.update_id}",
                    {"target_kcal": kcal, "protein_g": protein, "fat_g": fat, "carbs_g": round(carbs)}, self.today())
                self.store.delete_state("goal_proposal")
                await self.reply_result(update, {"text": "Ориентиры обновлены."})
        except (ValueError, OverflowError) as error:
            await self.notice(update, escape(clip_text(str(error)[:500])), seconds=120)

    async def weekly(self, update, context):
        if not allowed(update, self.config.owner_id):
            return
        if context.args and context.args[0] in {"on", "off"}:
            enabled = context.args[0] == "on"
            async with self.lock:
                self.store.update_profile({"weekly_enabled": enabled})
                await self.notice(update, "Недельный отчёт включён." if enabled else
                                  "Недельная рассылка выключена. Отчёты доступны в аналитике.", seconds=120)
        else:
            await self.notice(update, "Открой «Настройки» и измени параметр «Недельный отчёт».", seconds=120)


    async def undo(self, update, context):
        if not allowed(update, self.config.owner_id):
            return
        async with self.processing_lock, self.lock:
            try:
                await self.reply_result(update, self.undo_result(f"undo:{update.update_id}"))
            except ValueError as error:
                await self.notice(update, escape(clip_text(str(error)[:500])), seconds=120)

    def undo_result(self, event_key):
        result = self.store.undo(event_key)
        return {"text": "Нечего отменять." if result.get("action") is None else "Последнее изменение отменено."}

    async def cancel(self, update, context):
        if allowed(update, self.config.owner_id):
            async with self.processing_lock, self.lock:
                if self.store.get_state("cooking:v1"):
                    self.store.delete_state("cooking:v1")
                    await self.notice(update, "Сбор рецепта отменён.", seconds=30)
                else:
                    await self.cancel_draft(update)

    async def cook(self, update, context):
        if not allowed(update, self.config.owner_id):
            return
        name = " ".join(context.args).strip()
        async with self.processing_lock, self.lock:
            self.service.expire_pending(self.today())
            if not name or len(name) > 160:
                await self.notice(update, "Чтобы начать рецепт, напиши «Начинаю готовить запеканку».")
            elif self.store.get_state("pending") or self.store.get_state("cooking:v1"):
                await self.notice(update, "Сначала закончи текущую карточку или нажми «Отмена». "
                    "Если уже собираешь рецепт, можно написать «Отмени готовку».")
            else:
                await self.notice(update, escape(self.start_cooking(name)))

    def start_cooking(self, name):
        self.store.set_state("cooking:v1", {"name": name, "parts": {}, "created_day": self.today().isoformat(),
                                            "token": secrets.token_hex(6)})
        return (f"Готовлю: {name}\nПришли ингредиенты отдельными сообщениями. "
            "Можно написать «убери масло» или «творога было 350 г». В конце — «выход 580 г, съел 1/3» "
            "или «сохрани рецепт». Чтобы прервать сбор, напиши «Отмени готовку».")

    def natural_chat_action(self, text, event_key, kind):
        phrase = text.strip()
        story = re.fullmatch(r"(?:приготовил[а]?|готовлю)\s+([^.,!?\n]{2,100})[.,]\s*(.{3,1500}?)"
                             r"(?:сейчас|счас)\s+взвешу(?:[, ]+сколько получилось)?[.! ]*", phrase, re.I)
        start = COOK_START.fullmatch(phrase) or story
        stop = COOK_CANCEL.fullmatch(phrase)
        undo = CHAT_UNDO.fullmatch(phrase)
        repeat = CHAT_REPEAT.fullmatch(phrase)
        tape = body_metrics.tape_request(phrase)
        extra = progress.progress_command(self.store, self.today(), phrase)
        if not (start or stop or undo or repeat or tape or extra):
            return None
        meta = self.store.get_state("transcription_meta:" + event_key, {}) if kind == "voice" else {}
        with self.store.transaction():
            cached = self.store.get_state("result:" + event_key)
            if cached:
                return cached
            completed = [event_key]
            if meta.get("numeric_uncertainty") or meta.get("needs_confirmation"):
                result = {"text": "Не уверен, что правильно распознал команду. Напиши её текстом."}
            elif extra and extra[0] == "macro_fill" and kind != "text":
                result = {"text": "Для правки истории пришли подтверждение текстом. Ничего не менял.", "plain_insight": True}
            elif extra and extra[0] in {"pace", "maintenance"} and kind == "voice" and (
                    self.store.get_state("transcript_review:" + event_key) or meta.get("numeric_conflicts") or meta.get("audio_gaps")):
                result = {"text": "Не уверен, что правильно услышал. Настройки не менял.", "plain_insight": True}
            elif extra:
                result = {"text": progress.respond(self.store, self.today(), extra, event_key), "lookup_only": extra[0] != "done"}
                if extra[0] in {"insight", "pace", "maintenance", "macro_fill", "macro_review", "food", "personal"}:
                    result["plain_insight"] = True
                    if extra[0] == "macro_fill":
                        result["refresh_after_insight"] = True
            elif tape:
                result = {"text": body_metrics.apply_request(self.store, self.today(), tape), "lookup_only": True}
            elif undo:
                result = self.undo_result("undo-input:" + event_key)
            elif repeat:
                target = (repeat[1] or "").strip().strip('«»"').strip()
                if target.casefold() in {"", "последнюю запись", "последний приём пищи", "последний прием пищи", "последнее блюдо"}:
                    meals = self.store.recent_meals(limit=1)
                else:
                    meals = [meal for meal in self.store.recent_meals(limit=100)
                             if compatible_names(meal["description"], target)
                             or (len(meal["items"]) == 1 and compatible_names(meal["items"][0]["name"], target))]
                if meals:
                    result = self.service.prepare_repeat(meals[0]["id"], event_key, self.today())
                    completed = []
                else:
                    result = {"text": "Не нашёл эту запись в дневнике. Для повтора назови блюдо как в рационе."}
            else:
                completed.extend(self.service.expire_pending(self.today())["completed_inputs"])
                if stop:
                    was_cooking = self.store.get_state("cooking:v1")
                    self.store.delete_state("cooking:v1")
                    result = {"text": "Сбор рецепта отменён." if was_cooking else "Сейчас нет рецепта в работе."}
                elif self.store.get_state("pending"):
                    result = {"text": "Сначала закончи текущую карточку или нажми «Отмена»."}
                elif self.store.get_state("cooking:v1"):
                    result = {"text": "Закончи текущий рецепт или напиши «Отмени готовку»."}
                else:
                    name = start[1].strip().strip('«»"').strip()
                    result = {"text": self.start_cooking(name) if name else "Укажи название блюда."}
                    if name and story:
                        cooking = self.store.get_state("cooking:v1")
                        cooking["parts"][event_key] = story[2].strip()
                        cooking["awaiting"] = "yield"
                        self.store.set_state("cooking:v1", cooking)
                        result = {"text": "Запомнил состав. Сколько граммов получилось без посуды?"}
            result["completed_inputs"] = completed
            if self.store.food_input(event_key):
                self.store.update_food_input(event_key, status="draft" if result.get("draft") else "logged")
            self.store.set_state("result:" + event_key, result)
            return result

    async def subscription_notice(self, bot, error=None):
        subscription = getattr(self.interpreter, "subscription", None)
        code = getattr(getattr(error, "__cause__", None), "code", None)
        if code in {"login_required", "authentication_required"}:
            category = "auth"
            message = "Вход Мерки в ChatGPT истёк. На сервере нужно снова выполнить tools/chatgpt_login.py."
        elif code in {"plan_permission_required", "access_denied"}:
            category = "auth"
            message = "Подписка ChatGPT не дала Мерке доступ. Проверь подписку и разрешение приложения, затем обнови вход."
        elif replacements := getattr(subscription, "fallback_models", None):
            category = "model"
            changes = ", ".join(f"{old} → {new}" for old, new in replacements.items())
            message = f"Настроенная модель ChatGPT отсутствует в каталоге. Мерка переключился: {changes}."
        else:
            return
        owner = self.scale_owner
        stamp = f"subscription_notice:{category}:{owner.today()}"
        if not owner.store.claim(stamp):
            return
        try:
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Понятно", callback_data="notice:dismiss")]])
            await owner.push_notice(bot, escape(clip_text(message, 600)), keyboard, seconds=86400, kind="service")
        except TelegramError:
            owner.store.release(stamp)
            log.info("Could not deliver subscription status")

    async def debug(self, update, context):
        if self.is_guest or not allowed(update, self.config.owner_id):
            return
        history = self.store.get_state(processing_trace.TRACE_KEY, [])
        args = getattr(context, "args", None) or []
        index = int(args[0]) if args and re.fullmatch(r"[1-9]\d?", args[0]) else 1
        if index > len(history):
            await self.notice(update, "Такой обработки пока нет. /debug 1 показывает последнюю.", seconds=60)
            return
        entry = history[-index]
        lines = [f"Обработка {index} из {len(history)} · {entry['input']} · {entry['kind']}"]
        if entry.get("total_s") is not None:
            parts = [f"{label} {entry[key]:.2f}" for key, label in (
                ("asr_s", "ASR"), ("llm_s", "LLM"), ("sources_s", "источники"), ("web_s", "веб"),
            ) if entry.get(key) is not None]
            lines.append(f"Время: {entry['total_s']:.2f} с" + (f" ({' · '.join(parts)})" if parts else ""))
        elif entry.get("seconds") is not None:
            lines.append(f"Анализ: {entry['seconds']:.2f} с")
        tracks = ("menu_memory", "openai_grounding", "gemini_grounding", "local_search",
                  "restaurant_directory", "document_extract", "local_article", "product_memory")
        durations = [f"{track} {entry[track + '_s']:.2f} с" for track in tracks if track + "_s" in entry]
        if durations:
            lines.append("Поиск: " + " · ".join(durations))
        models = ", ".join(entry.get("models", []))
        if models:
            lines.append(f"Модели: {models}")
        sizes = ", ".join(f"{provider} {chars}" for provider, chars in entry.get("sent_context_chars", {}).items())
        if entry.get("context_chars") is not None:
            lines.append(f"Контекст, символов: {entry['context_chars']}" + (f" · отправлено {sizes}" if sizes else ""))
        if entry.get("error"):
            provider_error = entry.get("provider_error")
            lines.append(f"Сбой: {entry['error']}" + (f" · {provider_error}" if provider_error else ""))
        if validation_error := entry.get("validation_error"):
            lines.append("Проверка ответа модели: " + processing_trace.clean(validation_error, 900))
        if asr_error := entry.get("asr_error"):
            lines.append(f"Сбой распознавания голоса: {asr_error}")
        if action := entry.get("action"):
            lines.append("Действие: " + " · ".join(str(value) for value in action.values()))
        if entry.get("products"):
            lines.append("Из памяти: " + ", ".join(entry["products"])[:450])
        if entry.get("transcript"):
            lines.append("Голос: " + entry["transcript"][:500])
        for source in entry.get("sources", [])[:10]:
            lines.append(" · ".join(str(source[key]) for key in ("name", "type", "proof", "outcome") if source.get(key)))
        for reason in entry.get("source_checks", [])[:6]:
            lines.append(" · ".join(reason))
        await self.notice(update, escape(clip_text("\n".join(lines), 2500)), seconds=180)

    async def cancel_draft(self, update, token=None):
        pending = self.store.get_state("pending")
        result = self.service.cancel_pending(token)
        bot = update.get_bot()
        if pending and (token is None or token == pending["token"]):
            await self.recovery.cancel_draft_followups(bot, pending)
            await self.chat_cleanup.remove(bot, self.input_message_ids(result.pop("completed_inputs")))
            await self.clear_draft(bot)
            if self.store.get_state("pending"):
                await self.show_draft(bot, self.service.pending_result())
            if (not self.store.get_state("dashboard")
                    or self.store.get_state("dashboard_view", {}).get("kind") != "day"):
                await self.return_to_day(bot)
        if update.message:
            await self.chat_cleanup.remove(bot, [update.message.message_id])

    async def connect(self, update, context):
        if not allowed(update, self.config.owner_id):
            return
        if not self.config.mini_app_url:
            await self.notice(update, "Для устройств включите HTTPS и ключ импорта в .env. Вес и активность можно вводить в чат.", seconds=90)
            return
        scale_text = ("Общие весы S400 уже подключены к серверу. Карточка замера приходит в оба чата. "
                      "Нажми «Мой вес», чтобы сохранить свой замер, или «Не мой», чтобы убрать карточку у себя. "
                      "Для восстановления пропущенных замеров подключи свой профиль через «История Xiaomi Home»."
                      if self.is_guest and self in self.scale_recipients() and self.scale_owner.config.scale_require_confirmation
                      and self.scale_owner.config.scale_mac
                      else "S400 подключаются через Xiaomi Home. Не присылай пароль Xiaomi в чат.")
        text = ("Android и весы\n\n"
                "Для активности: Health Connect Webhook. Если Play Market его не показывает, "
                "нажми «Скачать приложение»: пришлю официальный APK с проверенной контрольной суммой.\n\n"
                "В Health Connect разреши чтение шагов и фоновую работу. В HC Webhook выбери Steps → Daily; "
                "Active calories → Daily, если такие данные есть.\n\n"
                "Готовые настройки получишь файлом по кнопке ниже. Импортируй его в HC Webhook через Settings → Backup/Restore. "
                "Если уже пользовался HC Webhook, сначала экспортируй его настройки: импорт заменяет их. "
                "Выдай разрешения, включи синхронизацию и нажми Sync Now. Результат появится на вкладке «Вес» в Аналитике.\n\n"
                f"{scale_text}\n\n"
                "Будильник: напоминание через 2 минуты после первого утреннего звонка (1–2 минуты в настройках). "
                "Для этого нужна однократная настройка события на Android; обычный импорт Health Connect её не включает.\n\n"
                "CSV: date,weight_kg,body_fat_pct,steps,active_kcal\n"
                "Например: 2025-02-01,72.4,22.5,5000,230")
        await self.panel(update, escape(text), InlineKeyboardMarkup([
            [InlineKeyboardButton("Скачать приложение", callback_data="connect_apk"),
             InlineKeyboardButton("Официальный APK", url=APK_URL)],
            [InlineKeyboardButton("Файл настройки Android", callback_data="connect_config")],
            [InlineKeyboardButton("Проверить синхронизацию", callback_data="sync_status")],
            *([[InlineKeyboardButton("Подключить S400", callback_data="scale_pair")]] if not self.is_guest else []),
            [InlineKeyboardButton("История Xiaomi Home", callback_data="scale_history_connect"),
             InlineKeyboardButton("Проверить историю", callback_data="cloud_check")],
            [InlineKeyboardButton("Подключение будильника", callback_data="connect_alarm")],
            *HOME.inline_keyboard,
        ]), view="connect")

    async def export(self, update, context):
        if not allowed(update, self.config.owner_id):
            return
        with self.store.transaction():
            exported = self.store.export_data()
            exported["personal_foods"] = self.service.sources.catalog.list()
        data = json.dumps(exported, ensure_ascii=False, indent=2).encode()
        await update.effective_message.reply_document(io.BytesIO(data), filename=f"foodbot-{self.today()}.json", caption="Все записи и история исправлений. Храни файл как личные данные.")

    async def search(self, update, context):
        if not allowed(update, self.config.owner_id):
            return
        query = clean_query(" ".join(context.args))
        if not query:
            await self.notice(update, escape(clip_text("Например: /search творог Простоквашино 5%")), seconds=120)
            return
        await update.effective_chat.send_action("typing")
        try:
            products = await self.service.sources.search(query)
            if products:
                cards = [f"{p['name']}\n{macros(p['per100'])} на 100 г\n{p['source_ref']}" for p in products[:3]]
                await self.notice(update, escape(clip_text(("Open Food Facts\n\n" + "\n\n".join(cards)
                    + "\n\nДанные сообщества: сверь с упаковкой. В дневник не записано.")[:4000])), seconds=120)
                return
            pages = await self.web_search.search(query)
            if pages:
                cards = [f"{p['title']}\n{p['body']}\n{p['uri']}" for p in pages]
                await self.notice(update, escape(clip_text(("Результаты веб-поиска\n\n" + "\n\n".join(cards)
                    + "\n\nВ найденных фрагментах нет подтверждённых КБЖУ. В дневник не записано.")[:4000])), seconds=120)
                return
            found = await self.interpreter.search_food(query)
            refs = "\n".join(f"• {x.get('title', 'Источник')}\n{x['uri']}" for x in found.get("sources", []) if x.get("uri", "").startswith("https://"))
            await self.notice(update, escape(clip_text((found["text"][:2700] + ("\n\nИсточники:\n" + refs[:1000] if refs else "\n\nПоиск не вернул подтверждённых ссылок; это нельзя считать проверенной карточкой.")
                + "\n\nВ дневник не записано.")[:4000])), seconds=120)
        except ProviderError as error:
            await self.notice(update, escape(clip_text(str(error))), seconds=120)

    async def retry(self, update, context, *, event_key=None, claimed_job=None, background=False, manual=False):
        if not allowed(update, self.config.owner_id):
            return
        if event_key is None and (job := self.recovery.queue.latest_failure()):
            event_key = job["event_key"]
        if event_key and claimed_job is None and self.recovery.queue.get(event_key):
            await self.recovery.run(context, event_key=event_key, manual=True)
            if update.message and (update.message.text or "").startswith("/retry"):
                await self.chat_cleanup.remove(context.bot, [update.message.message_id])
            return
        failed = self.store.get_state("last_failed") if event_key is None else None
        entry = self.store.food_input(event_key or (failed or {}).get("event_key", "")) if event_key or failed else None
        if not entry and not failed:
            candidates = self.store.food_inputs(status="failed", limit=1)
            entry = candidates[0] if candidates else None
        if entry and (entry["status"] == "cancelled" or entry["status"] == "logged"
                      and not self.store.get_state("result:" + entry["event_key"])):
            await self.notice(update, "Это сообщение уже обработано.", seconds=15)
            return
        if entry:
            failed = {"text": entry["text"], "event_key": entry["event_key"], "day": entry["day"], "kind": entry["kind"], **(failed or {})}
        if not failed:
            await self.notice(update, "Нет сообщений для повтора.", seconds=30)
            return
        if claimed_job is None and self.recovery.queue.get(failed["event_key"]):
            await self.recovery.run(context, event_key=failed["event_key"], manual=True)
            if update.message and (update.message.text or "").startswith("/retry"):
                await self.chat_cleanup.remove(context.bot, [update.message.message_id])
            return
        cached = self.store.get_state("result:" + failed["event_key"])
        if cached:
            try:
                async with self.lock:
                    await self.reply_result(update, cached)
                await self.recovery.succeeded(context.bot, failed["event_key"])
            except TelegramError:
                await self.recovery.failed(context.bot, failed["event_key"], error_type="telegram_delivery")
            return
        image = None
        transcript = self.store.get_state("transcript:" + failed["event_key"])
        if entry and entry["kind"] == "voice" and transcript:
            failed["text"] = transcript
            failed["force_confirmation"] = True
        album = (entry or {}).get("metadata", {}).get("album_parts")
        if entry and (album or entry.get("file_id")) and (entry["kind"] == "photo" or not transcript):
            key, kind = entry["event_key"], entry["kind"]
            try:
                file_ids = [frame["file_id"] for frame in album] if album else [entry["file_id"]]
                frames = []
                total_size = 0
                limit = (10 if kind == "photo" else 20) * 1024 * 1024
                for file_id in file_ids:
                    file = await context.bot.get_file(file_id)
                    media = bytes(await file.download_as_bytearray())
                    total_size += len(media)
                    if len(media) > limit or total_size > 20 * 1024 * 1024:
                        break
                    frames.append(media)
            except TelegramError as error:
                await self.media_download_failed(update, key, kind, error, require_current=claimed_job is not None)
                return
            if len(frames) != len(file_ids) or kind == "voice" and entry.get("metadata", {}).get("duration", 0) > 600:
                self.store.update_food_input(key, status="failed", metadata={"error_type": "input_limit"})
                await self.recovery.failed(context.bot, key, error_type="input_limit", retryable=False)
                await self.notice(update, "Файл превышает допустимый размер или длительность. Пришли сообщение короче.", kind="error")
                return
            if kind == "photo":
                image = tuple(frames) if album else frames[0]
            elif kind == "voice":
                text = self.store.get_state("transcript:" + key)
                if not text:
                    text = await self.transcribe_input(update, key, frames[0], require_current=claimed_job is not None)
                if text is None:
                    return
                failed["text"] = text
                failed["force_confirmation"] = True
        if entry and entry.get("telegram_message_id"):
            self.store.set_state("input_message:" + entry["event_key"], entry["telegram_message_id"])
        await self.process(update, failed["text"], failed["event_key"], day=date.fromisoformat(failed["day"]),
                           reply_entry_id=failed.get("reply_entry_id"), force_confirmation=failed.get("force_confirmation", False),
                           kind=failed.get("kind", "text"), image=image, background_retry=background, manual_retry=manual,
                           edited_origin=failed.get("edited_origin") or (entry or {}).get("metadata", {}).get("edited_origin"))
        if update.message and (update.message.text or "").startswith("/retry"):
            await self.chat_cleanup.remove(context.bot, [update.message.message_id])

    def edited_draft_text(self, pending, edited_origin, text):
        latest = {}
        for key in self.service.pending_inputs(pending):
            entry = self.store.food_input(key)
            if not entry:
                return None
            origin = entry.get("metadata", {}).get("edited_origin") or key
            latest[origin] = entry
        if edited_origin not in latest:
            return None
        if len(latest) == 1:
            return text
        if (pending.get("action", {}).get("intent") != "log_meal"
                or any(entry["kind"] not in {"text", "voice"} or not entry["text"] for entry in latest.values())
                or pending.get("text") != "\n".join(entry["text"] for entry in latest.values())):
            return None
        rebuilt = "\n".join(text if origin == edited_origin else entry["text"] for origin, entry in latest.items())
        return rebuilt if len(rebuilt) <= 14000 else None

    async def process(self, update, text: str, event_key: str, *, image=None, day=None, reply_entry_id=None, force_confirmation=False, kind="text", edited_origin=None, background_retry=False, manual_retry=False):
        message = update.effective_message
        original_mid = self.store.get_state("input_message:" + event_key)
        if original_mid is None and update.message:
            original_mid = update.message.message_id
            self.store.set_state("input_message:" + event_key, original_mid)
        today = day or self.today()
        if edited_origin and not self.recovery.queue.get(event_key):
            pending = self.store.get_state("pending")
            if not pending or edited_origin not in self.service.pending_inputs(pending):
                await self.notice(update, "Это сообщение уже закрыто или его черновик находится в очереди. Исправь нужную карточку ответом.", seconds=30)
                return
            if self.edited_draft_text(pending, edited_origin, text) is None:
                await self.notice(update, "В этой карточке несколько сообщений или уточнений. Ответь на карточку и укажи полный исправленный состав, чтобы сохранить все продукты.", seconds=45)
                return
            with self.store.transaction():
                self.store.record_food_input(event_key, today.isoformat(), kind, text=text,
                    telegram_message_id=original_mid or message.message_id, metadata={"edited_origin": edited_origin})
                self.recovery.capture(update, event_key, edited_origin=edited_origin)
        job = self.recovery.queue.get(event_key)
        route = job["payload"].get("routing", {}) if job else {}
        catalog_photo = bool(image and kind == "photo" and catalog_photo_request(text))
        if route.get("day"):
            today = date.fromisoformat(route["day"])
        predecessor = None
        if not edited_origin and not message.reply_to_message and not catalog_photo:
            predecessor = self.recovery.followup_predecessor({**route, "kind": kind}, text)
        auto_photo = bool(predecessor and route.get("photo_predecessor") == predecessor
                          and not self.recovery.followup_predecessor(route, text, automatic_photos=False))
        # A later text input can reach this point before the preceding voice or photo.
        await self.recovery.wait_for_previous(event_key, route.get("followup_input"))
        lease_token = job["lease_token"] if job else None
        async with self.processing_lock:
            if job and not self.recovery.is_current(event_key, lease_token=lease_token):
                await self.recovery.stop_progress(event_key)
                return
            if background_retry and not self.recovery.ready_for_background_retry(event_key=event_key):
                self.recovery.queue.release(event_key, lease_token)
                return
            if not edited_origin and isinstance(image, bytes) and kind == "photo" and text.casefold().startswith("запомни"):
                from foodbot.photo_tools import describe_vessel, tableware
                if isinstance(vessel := tableware(text), tuple):
                    result = self.store.get_state("result:" + event_key)
                    if not result:
                        try:
                            description = await describe_vessel(self.interpreter, image)
                        except (ProviderError, ValueError, TimeoutError, httpx.HTTPError):
                            description = ""
                        if job and not self.recovery.is_current(event_key, lease_token=lease_token):
                            return
                        with self.store.transaction():
                            value = vessel[1] + (" · " + description if description else "")
                            answer = progress.respond(self.store, today, ("dish", (vessel[0], value)), event_key)
                            if not description:
                                answer += "\nСохранил только размер, внешний вид не удалось определить."
                            result = {"text":answer, "lookup_only":True, "completed_inputs":[event_key]}
                            self.store.set_state("result:" + event_key, result)
                            if self.store.food_input(event_key):
                                self.store.update_food_input(event_key, status="logged")
                    await self.reply_result(update, result)
                    await self.recovery.succeeded(update.get_bot(), event_key)
                    return
            if not edited_origin and image is None:
                try:
                    if (not self.is_guest and text.casefold().strip(" .!?") in {"проверь историю xiaomi", "проверь историю сяоми", "обнови весы"}
                            and not self.store.get_state("transcript_review:" + event_key)):
                        if not self.store.get_state("result:" + event_key):
                            await self.cloud_history_job(context=SimpleNamespace(bot=update.get_bot()), force=True)
                            self.store.set_state("result:" + event_key, {"text": "История запрошена.", "quiet": True})
                            if self.store.food_input(event_key):
                                self.store.update_food_input(event_key, status="logged")
                        await self.recovery.succeeded(update.get_bot(), event_key)
                        return
                    natural = self.natural_chat_action(text, event_key, kind)
                    if natural:
                        async with self.lock:
                            await self.reply_result(update, natural)
                        await self.recovery.succeeded(update.get_bot(), event_key)
                        return
                except (ValueError, TelegramError) as error:
                    invalid = isinstance(error, ValueError)
                    detail = processing_trace.clean(error, 700) if invalid else None
                    if not await self.recovery.failed(update.get_bot(), event_key,
                            error_type="invalid_input" if invalid else "telegram_delivery",
                            retryable=not invalid, detail=detail):
                        raise
                    return
            reply_entry = reply_entry_id
            edit_draft = False
            reply_day = None
            reply_dashboard = False
            parse_text = text
            expected_draft = route.get("expected_draft") if not catalog_photo or edited_origin else None
            pending = self.store.get_state("pending") or {}
            cooking = self.store.get_state("cooking:v1") if not edited_origin and not pending and image is None else None
            if cooking and cooking.get("created_day", self.today().isoformat()) < self.today().isoformat():
                self.store.delete_state("cooking:v1")
                cooking = None
            if cooking and cooking.get("awaiting"):
                answer = re.fullmatch(r"\s*(\d{1,5}(?:[.,]\d+)?)\s*(?:г|грамм(?:а|ов)?)?([.,!]\s*.*)?", text, re.I)
                if answer and 0 < float(answer[1].replace(",", ".")) <= 20000:
                    if cooking["awaiting"] == "yield":
                        cooking.update(awaiting="portion", output=answer[1], output_key=event_key)
                        if answer[2] and answer[2].strip(" .! ,"):
                            cooking["parts"][event_key] = answer[2].strip(" .! ,")
                    elif cooking.get("output_key") != event_key:
                        text = f"Съел {answer[1]} г{answer[2] or ''}"
                if cooking.get("output_key") == event_key:
                    self.store.set_state("cooking:v1", cooking)
                    if self.store.food_input(event_key):
                        self.store.update_food_input(event_key, status="logged")
                    await self.notice(update, f"Выход {cooking['output']} г. Сколько граммов съел? Можно сказать «сохрани рецепт» без порции.")
                    await self.recovery.succeeded(update.get_bot(), event_key)
                    return
            finishing_recipe = bool(cooking and COOK_FINISH.search(text))
            if cooking and text.strip() and not finishing_recipe:
                parts = cooking["parts"]
                if event_key not in parts and (len(parts) >= 30 or sum(map(len, parts.values())) + len(text) > 10000):
                    await self.recovery.failed(update.get_bot(), event_key, error_type="cooking_limit", retryable=False,
                        detail="Список ингредиентов заполнен. Укажи готовый выход или напиши «сохрани рецепт».")
                    return
                with self.store.transaction():
                    parts[event_key] = text
                    self.store.set_state("cooking:v1", cooking)
                    if self.store.food_input(event_key):
                        self.store.update_food_input(event_key, status="logged")
                async with self.lock:
                    await self.notice(update, f"<b>Готовлю: {escape(cooking['name'])}</b>\n"
                        f"Добавлено сообщений с составом: {len(parts)}. Последнее: {escape(clip_text(text, 220))}")
                await self.recovery.succeeded(update.get_bot(), event_key)
                return
            if finishing_recipe:
                ingredients = cooking_ingredients(cooking["parts"].values())
                if cooking.get("output"):
                    ingredients += f"\nВыход готового блюда {cooking['output']} г. Поздние дополнения к составу относятся ко всему блюду."
                parse_text = (f"Сохрани рецепт «{cooking['name']}».\nСообщения о составе в порядке отправки. "
                              f"Примени последующие исправления массы и удаления к исходным ингредиентам:\n{ingredients}\n{text}")
                if not re.search(r"\bсъел[аи]?\b", text, re.I):
                    parse_text += "\nСохрани только рецепт. Ничего не записывай в рацион без явно съеденной порции."
                predecessor = None
            replaces_predecessor = predecessor is not None and predecessor in self.service.pending_inputs(pending)
            if auto_photo and not replaces_predecessor:
                predecessor = None
            if (expected_draft and pending.get("token") != expected_draft and not replaces_predecessor
                    and not self.store.get_state("result:" + event_key)):
                await self.recovery.failed(update.get_bot(), event_key, error_type="stale_draft", retryable=False)
                return
            if edited_origin:
                pending = self.store.get_state("pending") or {}
                if not pending or edited_origin not in self.service.pending_inputs(pending):
                    await self.recovery.failed(update.get_bot(), event_key, error_type="stale_edit", retryable=False)
                    await self.notice(update, "Это сообщение уже закрыто или его черновик находится в очереди. Исправь нужную карточку ответом.", seconds=30)
                    return
                parse_text = self.edited_draft_text(pending, edited_origin, text)
                if parse_text is None:
                    await self.recovery.failed(update.get_bot(), event_key, error_type="ambiguous_edit", retryable=False)
                    await self.notice(update, "В этой карточке несколько сообщений или уточнений. Ответь на карточку и укажи полный исправленный состав, чтобы сохранить все продукты.", seconds=45)
                    return
                edit_draft = True
                today = date.fromisoformat(pending["day"])
                original_mid = original_mid or (self.store.food_input(edited_origin) or {}).get("telegram_message_id") or message.message_id
                media = message.photo[-1] if message.photo else None
                self.store.record_food_input(event_key, today.isoformat(), kind, text=text,
                    telegram_message_id=original_mid, file_id=getattr(media, "file_id", None),
                    file_unique_id=getattr(media, "file_unique_id", None), metadata={"edited_origin": edited_origin})
                self.store.set_state("input_message:" + event_key, original_mid)
            elif catalog_photo:
                reply_entry = None
            elif route:
                reply_entry = route.get("reply_entry_id", reply_entry)
                reply_dashboard = bool(route.get("reply_dashboard"))
                reply_day = date.fromisoformat(route["reply_day"]) if route.get("reply_day") else None
                edit_draft = bool(expected_draft)
            elif message.reply_to_message:
                reply_mid = message.reply_to_message.message_id
                reply_entry = self.store.get_state(f"message_meal:{reply_mid}")
                draft_token = self.store.get_state(f"message_draft:{reply_mid}")
                pending = self.store.get_state("pending") or {}
                if draft_token and (not pending or pending.get("token") != draft_token):
                    await self.notice(update, "Эта карточка уже закрыта. Назови блюдо и новую порцию.", seconds=30)
                    return
                edit_draft = bool(draft_token)
                reply_dashboard = reply_mid == self.store.get_state("dashboard", {}).get("message_id")
                if reply_dashboard:
                    reply_day = date.fromisoformat(self.store.get_state("dashboard_view", {}).get("day", today.isoformat()))
                    reply_entry = None
            unresolved_prior = None
            if predecessor:
                prior = self.store.food_input(predecessor)
                if replaces_predecessor:
                    edit_draft = True
                elif prior and prior.get("meal_id"):
                    reply_entry = prior["meal_id"]
                elif prior and prior.get("status") == "logged" and "meal_ids" in prior.get("metadata", {}):
                    reply_dashboard = True
                    reply_day = date.fromisoformat(prior["day"])
                elif prior and prior["status"] != "cancelled":
                    if is_followup(parse_text):
                        await self.recovery.failed(update.get_bot(), event_key, error_type="followup_waiting",
                                                   retryable=prior["status"] != "draft")
                        return
                    unresolved_prior = prior
            pending_token = (self.store.get_state("pending") or {}).get("token")
        try:
            reply_context = {"reply_day": reply_day, "reply_dashboard": True} if reply_dashboard else {}
            if predecessor and (replaces_predecessor or reply_entry or reply_dashboard):
                reply_context["followup"] = True
            if unresolved_prior:
                reply_context["prior_input"] = {key: unresolved_prior[key] for key in ("day", "kind", "status", "text")}
            needs_prior = deferred = False

            def should_commit(action):
                nonlocal needs_prior, deferred
                needs_prior = bool(unresolved_prior and action and action.draft_mode in {"append", "replace"})
                deferred = background_retry and not self.recovery.ready_for_background_retry(event_key=event_key)
                if needs_prior or deferred or (finishing_recipe and self.store.get_state("cooking:v1") != cooking):
                    return False
                if not job:
                    return not edit_draft or (self.store.get_state("pending") or {}).get("token") == pending_token
                if catalog_photo and not edited_origin:
                    return self.recovery.is_current(event_key, lease_token=lease_token)
                return self.recovery.can_commit(event_key, action, pending_token=pending_token,
                    predecessor=predecessor, manual_retry=manual_retry, lease_token=lease_token)

            reply_context.update(should_commit=should_commit, commit_lock=self.processing_lock)
            result = None
            if isinstance(image, bytes) and kind == "photo" and not edited_origin and not catalog_photo:
                label_token = expected_draft if edit_draft and message.reply_to_message else None
                if (not message.reply_to_message and not pending.get("ready")
                        and pending.get("action", {}).get("intent") == "correct_meal"):
                    label_token = pending.get("token")
                meal_ids = [reply_entry] if reply_entry else route.get("label_meals")
                if label_token or meal_ids:
                    operation = correct_from_label(self.service, image=image, caption=message.caption or "",
                        event_key=event_key, today=today, draft_token=label_token,
                        meal_ids=None if label_token else meal_ids, should_commit=should_commit,
                        commit_lock=self.processing_lock)
                    with processing_trace.capture(self.store, event_key, kind, save_if=lambda: result is not None):
                        result = await self.recovery.recognize(event_key, operation)
                        if result.get("not_label") and not re.search(r"этикетк|таблиц|кбжу", message.caption or "", re.I):
                            result = None
                        processing_trace.note(action={"intent": "label_correction"},
                                              outcome="draft" if result and result.get("draft") else "answer")
                    if result and result.get("label_error"):
                        async with self.processing_lock:
                            if should_commit(None):
                                with self.store.transaction():
                                    self.store.update_food_input(event_key, status="cancelled")
                                    self.store.set_state("result:" + event_key, result)
                            else:
                                result = {"superseded": True}
            if result is None:
                if (not edited_origin and not catalog_photo and pending and (pending.get("created_day") or pending.get("day")) == self.today().isoformat()
                        and (edit_draft or not pending.get("ready") or self.recent_draft(pending))
                        and not reply_entry and not reply_dashboard
                        and not confirms_draft(parse_text, pending)):
                    prior_frames = []
                    seen_files = set()
                    use_previous_photos = draft_needs_photos(pending, parse_text, editing=edit_draft)
                    current_frames = (image,) if isinstance(image, bytes) else image or ()
                    remaining_bytes = 20 * 1024 * 1024 - sum(map(len, current_frames))
                    for key in self.service.pending_inputs(pending) if use_previous_photos else ():
                        if key == event_key:
                            continue
                        previous_input = self.store.food_input(key)
                        if not previous_input or previous_input["kind"] != "photo":
                            continue
                        photos = previous_input["metadata"].get("album_parts") or [previous_input]
                        for photo in photos:
                            file_id = photo.get("file_id")
                            if not file_id or file_id in seen_files:
                                continue
                            seen_files.add(file_id)
                            if len(prior_frames) + len(current_frames) >= 10 or remaining_bytes <= 0:
                                break
                            try:
                                async with asyncio.timeout(8):
                                    file = await update.get_bot().get_file(file_id)
                                    if (getattr(file, "file_size", None) or 0) > min(remaining_bytes, 10 * 1024 * 1024):
                                        continue
                                    data = bytes(await file.download_as_bytearray())
                            except (TelegramError, OSError, TimeoutError):
                                log.info("Could not reload a photo attached to a draft")
                                continue
                            if data not in prior_frames and len(data) <= min(remaining_bytes, 10 * 1024 * 1024):
                                prior_frames.append(data)
                                remaining_bytes -= len(data)
                    if prior_frames:
                        reply_context["draft_image_count"] = len(prior_frames)
                        image = (*prior_frames, *current_frames)
                    reply_context["include_draft_inputs"] = True
                operation = self.service.handle(parse_text, event_key, today, reply_entry_id=reply_entry, image=image,
                    force_confirmation=force_confirmation, kind=kind, require_food_confirmation=True,
                    food_only=True, edit_draft=edit_draft, **reply_context)
                with processing_trace.capture(self.store, event_key, kind, text if kind == "voice" else None):
                    result = await self.recovery.recognize(event_key, operation)
                    processing_trace.note(outcome="draft" if result.get("draft") else
                                          "superseded" if result.get("superseded") else "answer")
            if result.get("superseded"):
                if deferred:
                    self.recovery.queue.release(event_key, lease_token)
                    await self.recovery.stop_progress(event_key)
                elif self.recovery.is_current(event_key, lease_token=lease_token):
                    await self.recovery.failed(update.get_bot(), event_key,
                        error_type="followup_waiting" if needs_prior else "stale_draft",
                        retryable=bool(needs_prior and unresolved_prior["status"] != "draft"))
                else:
                    await self.recovery.stop_progress(event_key)
                return
            async with self.processing_lock:
                if result.get("draft") and (self.store.get_state("pending") or {}).get("token") == result["draft"]:
                    if finishing_recipe and self.store.get_state("cooking:v1") == cooking:
                        self.store.delete_state("cooking:v1")
                    ids = self.store.get_state("draft_input_ids", [])
                    self.store.set_state("draft_input_ids", list(dict.fromkeys([
                        *ids, *self.input_message_ids([event_key]),
                    ])))
            async with self.lock:
                await self.reply_result(update, result)
            if (self.store.get_state("last_failed") or {}).get("event_key") == event_key:
                self.store.delete_state("last_failed")
            await self.recovery.succeeded(update.get_bot(), event_key)
            await self.subscription_notice(update.get_bot())
        except (ProviderError, TimeoutError) as error:
            await self.subscription_notice(update.get_bot(), error)
            self.store.set_state("last_failed", {"text": text, "event_key": event_key, "day": today.isoformat(),
                                                "reply_entry_id": reply_entry, "force_confirmation": force_confirmation,
                                                "kind": kind, "edited_origin": edited_origin})
            error_type = error.error_type if isinstance(error, ProviderError) else "provider_unavailable"
            if await self.recovery.failed(update.get_bot(), event_key, error_type=error_type):
                return
            await self.notice(update, "Не удалось разобрать состав. Исходное сообщение сохранено, можно повторить.",
                InlineKeyboardMarkup([[InlineKeyboardButton("Повторить", callback_data="retry_input:" + event_key)]]), seconds=120, kind="error")
        except ValueError as error:
            detail = processing_trace.clean(error, 700)
            if await self.recovery.failed(update.get_bot(), event_key, error_type="invalid_input",
                                          retryable=False, detail=detail):
                return
            await self.notice(update, escape(detail), seconds=60, kind="error")
        except TelegramError:
            if not await self.recovery.failed(update.get_bot(), event_key, error_type="telegram_delivery"):
                raise

    async def transcribe(self, audio):
        return await self.interpreter.transcribe(audio, vocabulary=[])

    def recent_draft(self, pending):
        key = pending.get("event_key")
        original = self.store.food_input(key) if key else None
        return bool(original and timedelta(0) <= self.now() - datetime.fromisoformat(original["created_at"])
                    <= timedelta(minutes=10))

    async def reject_oversized_input(self, update, event_key, *, downloaded=None):
        message = update.effective_message
        error = None
        if len(message.text or message.caption or "") > 14000:
            error = "Раздели описание на сообщения до 14 000 символов."
        elif message.voice and (message.voice.duration > 600 or (message.voice.file_size or 0) > 20 * 1024 * 1024
                                or downloaded is not None and len(downloaded) > 20 * 1024 * 1024):
            error = "Поддерживаются голосовые до 10 минут и 20 МБ."
        elif message.photo and ((message.photo[-1].file_size or 0) > 10 * 1024 * 1024
                                or downloaded is not None and len(downloaded) > 10 * 1024 * 1024):
            error = "Фото должно быть меньше 10 МБ."
        if error:
            if self.store.food_input(event_key):
                self.store.update_food_input(event_key, status="failed", metadata={"error_type": "input_limit"})
                await self.recovery.failed(update.get_bot(), event_key, error_type="input_limit", retryable=False)
            await self.notice(update, error, kind="error")
        return bool(error)

    async def attachment_failed(self, update, key, error_type):
        self.store.update_food_input(key, status="failed", metadata={"error_type": error_type})
        if not await self.recovery.failed(update.get_bot(), key, error_type=error_type):
            await self.notice(update, FAILURE_MESSAGES[error_type] + " Исходное сообщение сохранено.",
                InlineKeyboardMarkup([[InlineKeyboardButton("Повторить", callback_data="retry_input:" + key)]]), kind="error")

    async def media_download_failed(self, update, key, kind, error, *, require_current=True):
        if require_current and not self.recovery.is_current(key):
            return
        with processing_trace.capture(self.store, key, kind):
            processing_trace.note(error="media_download", provider_error=type(error).__name__, outcome="media_download_failed")
        await self.attachment_failed(update, key, "media_download")

    async def transcribe_input(self, update, key, audio, *, require_current=True):
        async with self.asr_lock:
            with processing_trace.capture(self.store, key, "voice", save_if=lambda: False) as trace:
                started = monotonic()
                try:
                    with processing_trace.stage("asr"):
                        text = await self.transcribe(audio)
                except (ProviderError, ValueError) as error:
                    if require_current and not self.recovery.is_current(key):
                        return None
                    processing_trace.note(error="transcription", provider_error=getattr(error, "error_type", type(error).__name__),
                                          outcome="transcription_failed")
                else:
                    if require_current and not self.recovery.is_current(key):
                        return None
                    self.save_transcription(key, text, asr_s=monotonic() - started, asr_error=trace.get("asr_error"))
                    return text
        await self.attachment_failed(update, key, "transcription")
        return None

    def save_transcription(self, key, text, *, asr_s=None, asr_error=None):
        metadata = dict(getattr(self.interpreter, "last_transcription", {}))
        if asr_s is not None:
            metadata["asr_s"] = round(asr_s, 3)
        if asr_error:
            metadata["asr_error"] = asr_error
        with self.store.transaction():
            self.store.set_state("transcript:" + key, text)
            self.store.set_state("transcription_meta:" + key, metadata)
            self.store.set_state("transcript_review:" + key, bool(metadata.get("needs_confirmation")))
            self.store.update_food_input(key, status="transcribed", text=text, metadata={"transcription": metadata})
            record_pipeline_success(self.store, "transcription")

    def input_message_ids(self, event_keys):
        ids = []
        for event_key in event_keys:
            entry = self.store.food_input(event_key) or {}
            album = entry.get("metadata", {}).get("album_parts")
            if album:
                ids.extend(frame["message_id"] for frame in album)
            else:
                message_id = self.store.get_state("input_message:" + event_key, entry.get("telegram_message_id"))
                if type(message_id) is int:
                    ids.append(message_id)
        return list(dict.fromkeys(ids))

    async def process_album_job(self, context):
        await self.recovery.run(context, event_key=context.job.data)

    async def collect_album(self, update, context):
        message = update.effective_message
        media = message.photo[-1]
        origin = self.store.get_state(f"input_origin:{message.message_id}")
        event_key = origin or f"album:{message.media_group_id}"
        frame = {"message_id": message.message_id, "file_id": media.file_id, "caption": message.caption or ""}
        with self.store.transaction():
            entry = self.store.food_input(event_key)
            parts = list((entry or {}).get("metadata", {}).get("album_parts", []))
            previous = next((part for part in parts if part["message_id"] == message.message_id), None)
            if previous and (not update.edited_message or previous == frame):
                return
            if entry and not self.recovery.queue.defer_unstarted(event_key, ALBUM_SETTLE_SECONDS):
                entry = None
                event_key = f"tg:{update.update_id}"
                parts = []
            if not update.edited_message or entry and previous:
                parts = sorted([part for part in parts if part != previous] + [frame],
                               key=lambda part: part["message_id"])
                caption = "\n".join(dict.fromkeys(part["caption"] for part in parts if part["caption"]))
                metadata = {"album_parts": parts}
                if entry:
                    self.store.update_food_input(event_key, text=caption, metadata=metadata)
                else:
                    self.store.record_food_input(event_key, self.today().isoformat(), "photo", text=caption,
                        telegram_message_id=message.message_id, file_id=media.file_id,
                        file_unique_id=media.file_unique_id, metadata=metadata)
                    self.recovery.capture(update, event_key, delay=ALBUM_SETTLE_SECONDS)
                self.store.set_state(f"input_origin:{message.message_id}", event_key)
                if context.job_queue:
                    context.job_queue.run_once(self.process_album_job, ALBUM_SETTLE_SECONDS, data=event_key)
                return
        await self.notice(update, "Альбом уже обрабатывается или сохранён. Пришли уточнение ответом на карточку.", seconds=30)

    async def message(self, update, context):
        if not allowed(update, self.config.owner_id):
            return
        message = update.effective_message
        key = f"tg:{update.update_id}"
        if await self.reject_oversized_input(update, key):
            return
        if message.photo and message.media_group_id:
            await self.collect_album(update, context)
            return
        if update.edited_message:
            origin = self.store.get_state(f"input_origin:{message.message_id}")
            if not origin:
                pending = self.store.get_state("pending")
                origin = next((key for key in self.service.pending_inputs(pending or {})
                    if self.store.get_state("input_message:" + key) == message.message_id
                    or (self.store.food_input(key) or {}).get("telegram_message_id") == message.message_id), None)
            if not origin or message.voice or not (message.text or message.caption):
                await self.notice(update, "Это сообщение уже закрыто. Исправь нужную карточку ответом.", seconds=30)
                return
            previous = self.store.food_input(origin)
            previous_job = self.recovery.queue.get(origin)
            if previous and previous["status"] not in {"draft", "logged", "cancelled"} and previous_job:
                await self.recovery.cancel(context.bot, origin, remove_input=False)
                media = message.photo[-1] if message.photo else None
                with self.store.transaction():
                    self.store.record_food_input(key, previous["day"], "photo" if media else "text",
                        text=message.text or message.caption, telegram_message_id=message.message_id,
                        file_id=getattr(media, "file_id", None), file_unique_id=getattr(media, "file_unique_id", None))
                    self.store.set_state("input_message:" + key, message.message_id)
                    self.store.set_state(f"input_origin:{message.message_id}", key)
                    claimed = self.recovery.capture(update, key)
                if claimed:
                    await self.retry(update, context, event_key=key, claimed_job=claimed)
                return
            image = None
            if message.photo:
                try:
                    image = bytes(await (await message.photo[-1].get_file()).download_as_bytearray())
                except TelegramError:
                    await self.notice(update, "Не удалось загрузить фото для исправления.", kind="error")
                    return
                if await self.reject_oversized_input(update, key, downloaded=image):
                    return
            await self.process(update, message.text or message.caption, key, image=image,
                               kind="photo" if message.photo else "text", edited_origin=origin)
            return
        raw_weight = message.text.strip() if message.text else ""
        decimal_weight = bool(re.fullmatch(r"\d{2,3}[.,]\d{1,2}", raw_weight))
        whole_weight = not self.store.get_state("pending") and bool(re.fullmatch(r"\d{2,3}", raw_weight))
        if (decimal_weight or whole_weight) and 40 <= float(raw_weight.replace(",", ".")) <= 180:
            async with self.lock:
                kg = float(message.text.strip().replace(",", "."))
                try:
                    weight = self.store.add_weight(f"tg:{update.update_id}:weight", self.today().isoformat(), kg)
                except ValueError as error:
                    await self.notice(update, escape(str(error)), seconds=45, kind="error")
                    return
                self.service.memory.record(f"tg:{update.update_id}:weight", "user", message.text, self.today().isoformat(), kind="text")
                await self.clear_weight_reminder(context.bot)
                await self.chat_cleanup.remove(context.bot, [message.message_id])
                await self.refresh_dashboard(context.bot, event_key=f"weight:{update.update_id}")
                if not self.store.get_state(f"weight_ack:{update.update_id}"):
                    await self.notice(update, f"Вес {weight['kg']:g} кг сохранён", seconds=3)
                    self.store.set_state(f"weight_ack:{update.update_id}", True)
                    if context.job_queue:
                        context.job_queue.run_once(self.cleanup_job, 3)
            return
        if message.text and message.text.casefold().strip().rstrip(".! ") in {"подключить телефон", "подключи телефон", "подключить весы"}:
            await self.connect(update, context)
            return
        key = f"tg:{update.update_id}"
        media = message.voice or (message.photo[-1] if message.photo else None)
        kind = "voice" if message.voice else "photo" if message.photo else "text"
        claimed = None
        if message.voice or message.photo or message.text:
            with self.store.transaction():
                self.store.record_food_input(key, self.today().isoformat(), kind,
                    text=message.text or message.caption or "", telegram_message_id=message.message_id,
                    file_id=getattr(media, "file_id", None), file_unique_id=getattr(media, "file_unique_id", None),
                    metadata={"duration": message.voice.duration} if message.voice else {})
                self.store.set_state("input_message:" + key, message.message_id)
                self.store.set_state(f"input_origin:{message.message_id}", key)
                claimed = self.recovery.capture(update, key)
            if not claimed:
                return
            if context.application.running:
                context.application.create_task(self.process_message_input(update, context, key, claimed),
                                                update=update, name=f"food-input:{key}")
                return
        await self.process_message_input(update, context, key, claimed)

    async def process_message_input(self, update, context, key, claimed):
        message = update.effective_message
        if claimed:
            prior = claimed["payload"]["routing"].get("followup_input")
            await self.recovery.wait_for_previous(key, prior)
            if not self.recovery.is_current(key):
                return
        try:
            await update.effective_chat.send_action("typing", read_timeout=3, write_timeout=3, connect_timeout=3, pool_timeout=3)
        except TelegramError:
            pass
        cached = self.store.get_state("result:" + key)
        if cached:
            await self.reply_result(update, cached)
            await self.recovery.succeeded(context.bot, key)
            return
        if message.voice:
            text = self.store.get_state("transcript:" + key)
            if not text:
                try:
                    file = await message.voice.get_file()
                    audio = bytes(await file.download_as_bytearray())
                except TelegramError as error:
                    await self.media_download_failed(update, key, "voice", error)
                    return
                if await self.reject_oversized_input(update, key, downloaded=audio):
                    return
                text = await self.transcribe_input(update, key, audio)
                if text is None:
                    return
            await self.process(update, text, key,
                               force_confirmation=self.store.get_state("transcript_review:" + key, False), kind="voice")
        elif message.photo:
            try:
                file = await message.photo[-1].get_file()
                image = bytes(await file.download_as_bytearray())
                if await self.reject_oversized_input(update, key, downloaded=image):
                    return
            except TelegramError as error:
                await self.media_download_failed(update, key, "photo", error)
                return
            await self.process(update, message.caption or "", key, image=image, kind="photo")
        elif message.document:
            await self.import_document(update)
        elif message.text:
            if message.text.casefold().strip().rstrip(".! ") in {"подключить телефон", "подключи телефон", "подключить весы"}:
                await self.connect(update, context)
                return
            await self.process(update, message.text, key)

    async def import_document(self, update):
        document = update.effective_message.document
        if not (document.file_name or "").lower().endswith(".csv"):
            await self.notice(update, escape(clip_text("Для импорта поддерживается CSV. Рецепт пришли текстом или фото.")), seconds=120)
            return
        if (document.file_size or 0) > 2 * 1024 * 1024:
            await self.notice(update, escape(clip_text("CSV должен быть меньше 2 МБ.")), seconds=120)
            return
        data = bytes(await (await document.get_file()).download_as_bytearray())
        try:
            parsed = parse_csv(data)
            weights = parsed.get("weights", [])
            activities = parsed.get("activities", [])
            async with self.lock:
                with self.store.transaction():
                    for row in weights:
                        self.store.add_weight(row["event_key"], row["day"], row["kg"], row.get("body_fat_pct"), source=row.get("source", "csv"))
                    for row in activities:
                        self.store.add_activity(row["event_key"], row["day"], steps=row.get("steps"), active_kcal=row.get("active_kcal"), minutes=row.get("minutes"), source=row.get("source", "csv"))
            await self.notice(update, escape(clip_text(f"CSV обработан: {len(weights)} измерений веса, {len(activities)} записей активности. Повторный импорт не создаёт дублей.")), HOME, seconds=120)
        except (ValueError, UnicodeError) as error:
            await self.notice(update, escape(clip_text("Не удалось импортировать CSV: " + str(error)[:500])), seconds=120)

    async def show_advice(self, update):
        from foodbot.meal_suggestions import get_meal_suggestions
        from foodbot.presets import available_presets
        contact = self.store.get_state("last_user_contact")
        async with self.suggestion_lock:
            suggestions = await get_meal_suggestions(self.store, self.interpreter, self.today())
        async with self.lock:
            if suggestions.get("status") == "stale" or self.store.get_state("last_user_contact") != contact:
                return
            rows = []
            for preset in available_presets(self.store, self.now()):
                rows.append([InlineKeyboardButton(f"{preset['description'][:30]} · {preset['kcal']:.0f} ккал",
                    callback_data=f"preset:{self.today()}:{preset['id']}")])
            rows.append([InlineKeyboardButton("Назад к рациону", callback_data="day:today")])
            await self.dashboard.navigate(update.get_bot(), suggestions["text"], InlineKeyboardMarkup(rows),
                                          event_key=f"advice:{update.update_id}",
                                          view={"kind": "advice", "day": self.today().isoformat()})

    async def show_coaching_plan(self, update):
        await self.return_to_day(update.get_bot())

    async def callback(self, update, context):
        if not allowed(update, self.config.owner_id):
            return
        query = update.callback_query
        await self.touch(update, context)
        if (query.data or "").startswith("scale_weight:"):
            await self.scale_weight_callback(query, context)
            return
        data = query.data or ""
        if data.startswith(("more:", "short:", "revise:")):
            method, token = data.split(":", 1)
            async with self.lock:
                card = self.store.get_state("draft_message", {})
                pending = self.store.get_state("pending") or {}
                if (not query.message or query.message.message_id != card.get("message_id")
                        or token != card.get("token") or token != pending.get("token")):
                    await query.answer("Карточка уже изменилась.")
                    return
                if method == "revise":
                    await query.answer("Напиши или скажи, что исправить. Например: «Риса было 120 г, а масло убери». Запись пока не сохранена.", show_alert=True)
                    return
                await query.answer()
                if result := self.service.pending_result():
                    await self.show_draft(context.bot, result, expanded=method == "more")
            return
        if data.startswith("confirm:"):
            await self.confirm_callback(update, data.removeprefix("confirm:"))
            return
        if data.startswith("estimate:"):
            await self.confirm_callback(update, data.removeprefix("estimate:"), estimate=True)
            return
        if data == "cloud_check":
            if self.xiaomi:
                await query.answer("Сначала заверши подключение Xiaomi.", show_alert=True)
                return
            await query.answer("Проверяю Xiaomi…")
        else:
            await query.answer()
        if data.startswith("cloud_weight:seen:"):
            async with self.lock:
                card = self.store.get_state("cloud_weight_card", {})
                if (query.message and card.get("message_id") == query.message.message_id
                        and data == f"cloud_weight:seen:{card.get('weight_id')}"):
                    with self.store.transaction():
                        dismiss_cloud_receipt(self.store, card["weight_id"], card["day"])
                        self.store.delete_state("cloud_weight_card")
                    await self.chat_cleanup.remove(context.bot, [card["message_id"]])
            return
        if data == "evening:done":
            async with self.lock:
                asked = self.store.get_state("evening:question", {})
                if not query.message or asked.get("mid") != query.message.message_id:
                    return
                today = self.today()
                summary = self.store.day_summary(str(today))
                if (progress.progress_command(self.store, today, "Да, всё") and not summary["complete"]
                        and summary.get("complete_source") != "manual_incomplete"):
                    result = progress.respond(self.store, today, ("done", None), f"button:{today}:{asked['mid']}")
                    if weekly_budget_enabled(self.store):
                        reconcile_weekly_budget(self.store, today)
                else:
                    result = "Дневник изменился или день уже закрыт. Ничего не менял."
                self.store.delete_state("evening:question")
                await self.chat_cleanup.remove(context.bot, [asked["mid"]])
                await self.push_notice(context.bot, result)
            return
        if data == "notice:dismiss":
            mid = query.message.message_id if query.message else None
            record = self.store.get_state("ui_cleanup:v1", {}).get(str(mid), {})
            if record.get("kind") in {"notice", "view", "error", "reminder", "weight", "report", "daily_review", "weekly_walk", "tape", "sync_hint"}:
                async with self.lock:
                    if self.store.get_state("evening:question", {}).get("mid") == mid:
                        self.store.delete_state("evening:question")
                    await self.chat_cleanup.remove(context.bot, [mid])
            return
        if data.startswith("cloud_profile:") or data == "cloud_check":
            try:
                if data.startswith("cloud_profile:"):
                    _, nonce, raw_index = data.split(":")
                    profile = self.xiaomi_history.select_profile(nonce, int(raw_index))
                    await self.notice(update, "Загружаю историю профиля " + escape(profile["name"]) + ".", seconds=60, kind="pairing")
                await self.cloud_history_job(context, force=True)
            except ValueError as exc:
                await self.notice(update, escape(str(exc)), seconds=30)
            return
        if data.startswith("advice:") or data in {"protein_options", "action:recalc_remaining"}:
            await self.show_advice(update)
            return
        if data.startswith("coach:"):
            async with self.lock:
                if query.message:
                    await self.chat_cleanup.remove(context.bot, [query.message.message_id])
                await self.show_coaching_plan(update)
            return
        if data.startswith("retry_input:"):
            await self.retry(update, context, event_key=data.removeprefix("retry_input:"))
            return
        if data.startswith("retry_cancel:"):
            await self.recovery.cancel(context.bot, data.removeprefix("retry_cancel:"))
            return
        if data.startswith(("purchase_eat:", "bank_apply:", "bank_cancel:")):
            await self.notice(update, "Эта старая карточка закрыта. Отправь съеденное обычным сообщением.", seconds=30)
            return
        if data.startswith("report_chart:"):
            try:
                _, period, end = data.split(":")
                if period not in {"week", "month"}:
                    raise ValueError("Неизвестный период")
                report = period_report(self.store, date.fromisoformat(end), period)
                await self.enrich_report(report)
                async with self.lock:
                    if not self.config.mini_app_url:
                        await self.notice(update, report["agent_html"], seconds=240)
                        return
                    await self.notice(update, "Полный разбор сохранён в аналитике.", InlineKeyboardMarkup([
                        [InlineKeyboardButton("Открыть разбор", web_app=WebAppInfo(self.config.mini_app_url + "#agent"))],
                    ]), seconds=60)
            except ValueError as error:
                await self.notice(update, escape(str(error)), seconds=30)
            return
        if data.startswith(("cancel:", "half:", "adjust:", "edit:", "delete:", "repeat:", "draft_edit:", "preset:")):
            async with self.processing_lock:
                await self.callback_action(update, context, data)
        else:
            await self.callback_action(update, context, data)

    async def confirm_callback(self, update, token, *, estimate=False):
        query = update.callback_query
        acknowledged = self.processing_lock.locked()
        if acknowledged:
            try:
                await query.answer("Идёт обработка. Проверяю актуальность карточки.", read_timeout=3)
            except TelegramError:
                pass
        async with self.processing_lock, self.lock:
            saved = self.store.get_state("confirmed:" + token)
            try:
                result = (self.service.confirm(token, self.today(), estimate=True) if estimate else
                          self.service.confirm(token, self.today()))
            except ValueError as error:
                result = {"text": str(error)}
            confirmed = saved or self.store.get_state("confirmed:" + token)
            text = ("Уже сохранено." if saved else "Сохранено.") if confirmed else result["text"]
            if not saved and confirmed and result.get("catalog_saved"):
                from foodbot.macro_review import scan
                if scan(self.store, self.today())[1]:
                    text += " Можно уточнить прошлые записи. Скажи «Проверь БЖУ»."
            try:
                if not acknowledged:
                    await query.answer(clip_text(text, 180), show_alert=not confirmed, read_timeout=3,
                                       write_timeout=3, connect_timeout=3, pool_timeout=3)
                elif not confirmed:
                    await self.notice(update, escape(text), seconds=8)
            except TelegramError:
                log.warning("Telegram could not acknowledge food confirmation")
            try:
                visible_draft = self.store.get_state("draft_message") or {}
                if confirmed and (not saved or visible_draft.get("token") == token):
                    await self.reply_result(update, result)
                elif not confirmed and not self.store.get_state("dashboard"):
                    await self.return_to_day(update.get_bot())
            except TelegramError:
                log.warning("Chat refresh after food confirmation could not be delivered")

    async def callback_action(self, update, context, data):
        query = update.callback_query
        async with self.lock:
            try:
                if data in {"today", "week", "month", "weight", "recipes", "activity", "recent", "foods", "protein_options", "accuracy", "stocks"}:
                    await self.show(update, data)
                elif data.startswith("view:edit_meals:"):
                    parts = data.split(":")
                    if len(parts) not in {3, 4}:
                        raise ValueError("Неизвестный переход")
                    selected = date.fromisoformat(parts[2])
                    if abs((selected - self.today()).days) > 366:
                        raise ValueError("Выбери дату в пределах года")
                    page = int(parts[3]) if len(parts) == 4 else 0
                    await self.show_edit_meals(update, selected, page)
                elif data.startswith("view:stocks_plans:"):
                    selected = date.fromisoformat(data.rsplit(":", 1)[1])
                    if abs((selected - self.today()).days) > 366:
                        raise ValueError("Выбери дату в пределах года")
                    await self.show(update, "stocks", selected)
                elif data == "action:recalc_remaining":
                    selected = date.fromisoformat(self.store.get_state("dashboard_view", {}).get("day", self.today().isoformat()))
                    await self.show(update, "protein_options", selected)
                elif data.startswith("day:"):
                    parts = data.split(":")
                    if data == "day:today":
                        selected = self.today()
                    elif len(parts) == 3 and parts[1] in {"prev", "next", "view"}:
                        selected = date.fromisoformat(parts[2])
                        selected += timedelta(days={"prev": -1, "next": 1, "view": 0}[parts[1]])
                    elif len(parts) == 2:
                        selected = date.fromisoformat(parts[1])
                    else:
                        raise ValueError("Неизвестный переход")
                    if abs((selected - self.today()).days) > 366:
                        raise ValueError("Выбери дату в пределах года")
                    await self.show(update, "today", selected)
                elif data == "settings":
                    await self.settings(update, context)
                elif data.startswith("toggle:"):
                    setting = data.split(":", 1)[1]
                    if setting == "reminders":
                        settings = self.store.get_state("reminder_settings", {})
                        settings["enabled"] = not settings.get("enabled", True)
                        self.store.set_state("reminder_settings", settings)
                    elif setting == "weekly":
                        self.store.update_profile({"weekly_enabled": not self.store.profile().get("weekly_enabled", True)})
                    elif setting == "monthly":
                        self.store.set_state("monthly_enabled", not self.store.get_state("monthly_enabled", True))
                    elif setting == "weight_reminders":
                        settings = self.store.get_state("weight_reminder_settings", {})
                        settings["enabled"] = not settings.get("enabled", True)
                        self.store.set_state("weight_reminder_settings", settings)
                    await self.settings(update, context)
                elif data.startswith("coverage:"):
                    _, period, raw_end, answer = data.split(":")
                    end = date.fromisoformat(raw_end)
                    if period not in {"week", "month"} or end > self.today() or (self.today() - end).days > 40:
                        raise ValueError("Обзор устарел. Открой свежий отчёт")
                    report = period_report(self.store, end, period)
                    if answer not in {"yes", "no"}:
                        raise ValueError("Неизвестный ответ")
                    self.store.set_state(f"coverage:{period}:{end}", answer)
                    self.store.delete_state("goal_proposal")
                    with self.store.transaction():
                        for item in report["days"]:
                            if item["logged_kcal"] is not None:
                                self.store.mark_complete(item["day"], f"coverage:{query.id}:{item['day']}", complete=answer == "yes")
                    if query.message.photo:
                        report = period_report(self.store, end, period)
                        await query.edit_message_caption(caption=report["caption"], reply_markup=InlineKeyboardMarkup([
                            [InlineKeyboardButton("Вся еда учтена (выбрано)" if answer == "yes" else "Вся еда учтена", callback_data=f"coverage:{period}:{end}:yes"),
                             InlineKeyboardButton("Есть пропуски (выбрано)" if answer == "no" else "Есть пропуски", callback_data=f"coverage:{period}:{end}:no")],
                            [InlineKeyboardButton("Открыть обзор", callback_data=period)],
                        ]))
                    else:
                        await self.show(update, period, end)
                elif data == "connect_apk":
                    path = await android_installer(self.client, self.config.db_path.parent)
                    with path.open("rb") as stream:
                        sent = await query.message.reply_document(stream, filename=path.name,
                            caption="Официальный Health Connect Webhook v1.9.32 (FOSS), контрольная сумма проверена. Открой APK и разреши установку из Telegram. Затем вернись в «Телефон» за файлом настройки.")
                    self.chat_cleanup.track(sent.message_id, seconds=3600, kind="document")
                elif data == "connect_alarm":
                    text = ("Будильник → напоминание взвеситься\n\n"
                            "После первого утреннего будильника — одно уведомление через 2 минуты (1–2 минуты в настройках). "
                            "Если сегодняшний вес уже пришёл, сообщение не отправляется. Работает через интернет.\n\n"
                            "Системные часы Xiaomi подключаются через «Мерку» для Android с доступом к уведомлениям. "
                            "Health Connect сам событие будильника не передаёт. Android-"
                            "мост отправляет событие на ваш HTTPS-сервер.\n\n"
                            "Последнее событие с телефона: " + (self.store.get_state("ingest:alarm:last_success") or "пока не поступало") + ".\n\n"
                            "Открой файл из кнопки ниже в приложении «Мерка» и сверь адрес. Не пересылай файл: он содержит личный ключ.")
                    await self.panel(update, escape(text), InlineKeyboardMarkup([
                        [InlineKeyboardButton("Параметры будильника", callback_data="connect_alarm_config")],
                        [InlineKeyboardButton("Назад к подключениям", callback_data="connect")],
                        *HOME.inline_keyboard,
                    ]), view="connect")
                elif data == "connect_alarm_config":
                    if not self.config.ingest_token:
                        raise ValueError("Импорт на сервере пока не настроен")
                    payload = {"method": "POST", "url": self.config.device_url("alarm"),
                               "headers": {"Authorization": "Bearer " + self.config.ingest_token, "Content-Type": "application/json"},
                               "body": {"event_id": "alarm-%TIMES", "event": "alarm_dismissed", "timestamp": "%TIMES",
                                        "timezone": self.store.profile().get("timezone", "Europe/Moscow")},
                               "note": "timestamp: замените %TIMES целым Unix seconds без кавычек. Нужен реальный trigger отключения, не snooze."}
                    sent = await query.message.reply_document(io.BytesIO(json.dumps(payload, ensure_ascii=False, indent=2).encode()),
                        filename="merka-private.json", caption="Выбери этот файл в приложении «Мерка». Сверь адрес сервера и удали файл после импорта. Не пересылай: содержит ключ доступа. Удалится из чата через 10 минут.")
                    self.chat_cleanup.track(sent.message_id, seconds=600, kind="secret")
                elif data in {"scale_pair", "scale_history_connect"}:
                    if self.is_guest and data == "scale_pair":
                        raise ValueError("Для личного дневника выбери «История Xiaomi Home» и подключи свой профиль.")
                    if data == "scale_pair" and (self.config.db_path.parent / "scale/xiaomi-pairing.json").exists():
                        await self.panel(update, "Доступ к выбранным весам уже сохранён. Для запуска автоматических измерений осталось подтвердить личный профиль и Bluetooth-связь с сервером. Повторный вход не требуется.", view="connect")
                        return
                    await self.close_pairing(context.bot)
                    self.xiaomi_history_login = data == "scale_history_connect"
                    self.xiaomi = XiaomiPairing(self.config.db_path.parent)
                    try:
                        login = await self.xiaomi.begin()
                        self.xiaomi_nonce = secrets.token_hex(4)
                        sent = await context.bot.send_photo(self.config.owner_id, io.BytesIO(login.image),
                            caption=("Подключение истории Xiaomi Home. Сервер сохранит закрытую сессию для фоновой загрузки пропущенных взвешиваний. " if self.xiaomi_history_login else "Подключение личных S400. ") + "Открой вход Xiaomi кнопкой ниже на этом телефоне или отсканируй QR другим устройством. Подтверди доступ в своём аккаунте. Пароль вводится только у Xiaomi. QR действует около пяти минут.",
                            reply_markup=InlineKeyboardMarkup([
                                [InlineKeyboardButton("Открыть вход Xiaomi", url=login.auth_url)],
                                [InlineKeyboardButton("Отмена подключения", callback_data="scale_cancel:" + self.xiaomi_nonce)],
                            ]))
                        self.xiaomi_message = sent.message_id
                        self.chat_cleanup.track(sent.message_id, seconds=300, kind="pairing")
                        await self.cleanup_pairing(context.bot, keep=sent.message_id)
                    except Exception:
                        await self.close_pairing(context.bot)
                        raise
                elif data.startswith("scale_cancel:"):
                    if data.split(":", 1)[1] == self.xiaomi_nonce:
                        await self.close_pairing(context.bot)
                        await self.return_to_day(context.bot)
                elif data.startswith("scale_device:"):
                    _, nonce, raw_index = data.split(":")
                    if nonce != self.xiaomi_nonce or not self.xiaomi:
                        raise ValueError("Выбор устарел. Открой «Телефон → Подключить S400»")
                    index = int(raw_index)
                    if not 0 <= index < len(self.xiaomi_devices):
                        raise ValueError("Неизвестные весы")
                    if self.xiaomi_history_login:
                        expected_mac = None
                        if not self.is_guest:
                            binding = json.loads((self.config.db_path.parent / "scale/xiaomi-pairing.json").read_text())
                            expected_mac = binding["mac"]
                        await self.xiaomi.save_history_session(self.xiaomi_devices[index].id, expected_mac=expected_mac)
                        self.store.delete_state("xiaomi_cloud:retry_at")
                        await self.close_pairing(context.bot)
                        await self.push_notice(context.bot, "Получаю профили Xiaomi Home…", kind="pairing", seconds=120)
                        return
                    await self.xiaomi.save_device(self.xiaomi_devices[index].id)
                    await self.close_pairing(context.bot)
                    await self.return_to_day(context.bot)
                elif data == "weight_chart":
                    await self.show(update, "weight")
                elif data == "connect":
                    await self.connect(update, context)
                elif data == "complete" or data.startswith("complete:"):
                    if data.startswith("complete:") and data != f"complete:{self.today()}":
                        raise ValueError("Этот день уже прошёл. Измени его статус в аналитике.")
                    await self.reply_result(update, self.service.execute(Action(intent="complete_day"), [], f"complete:{query.id}", self.today().isoformat()))
                elif data.startswith("half:"):
                    await self.reply_result(update, self.service.half_pending(data.split(":", 1)[1], "half:" + query.id, self.today()))
                elif data.startswith("adjust:"):
                    _, direction, token = data.split(":", 2)
                    factor = {"down": 0.8, "up": 1.2}.get(direction)
                    if factor is None:
                        raise ValueError("Неизвестная корректировка порции.")
                    await self.reply_result(update, self.service.scale_pending(token, "adjust:" + query.id,
                                                                              self.today(), factor=factor))
                elif data.startswith("draft_edit:"):
                    pending = self.store.get_state("pending")
                    if not pending or pending.get("token") != data.split(":", 1)[1]:
                        raise ValueError("Черновик уже закрыт.")
                    await self.show_draft(context.bot, {"draft": pending["token"], "ready": pending.get("ready", False),
                        "text": "Ответь на эту карточку или просто напиши уточнение: «не 700, а 500 грамм». Дневник пока не изменён."})
                elif data.startswith("preset:"):
                    _, day, preset_id = data.split(":")
                    if day != self.today().isoformat():
                        raise ValueError("Эта кнопка от другого дня. Открой свежий рацион.")
                    from foodbot.presets import refresh_presets
                    preset = next((p for p in refresh_presets(self.store, self.now()) if p["id"] == preset_id), None)
                    if not preset:
                        raise ValueError("Привычная порция изменилась. Открой рацион.")
                    key = f"preset_used:{day}:{preset_id}"
                    if self.store.get_state("result:" + key) or self.store.get_state(key):
                        result = {"text": "Эта порция уже обрабатывалась сегодня. Для ещё одной скажи «повтори».", "quiet": True}
                    else:
                        meal = self.store.get_meal(preset["entry_id"])
                        if not meal or meal["deleted"]:
                            raise ValueError("Исходная порция отменена. Запиши новую обычным сообщением.")
                        result = self.service.prepare_repeat(meal["id"], key, self.today())
                    await self.reply_result(update, result)
                elif data.startswith("repeat:"):
                    _, raw_id, *mode = data.split(":")
                    if mode not in ([], ["half"]):
                        raise ValueError("Неизвестный размер порции")
                    result = self.service.prepare_repeat(int(raw_id), f"repeat:{query.id}", self.today(),
                                                         fraction=0.5 if mode else 1)
                    await self.reply_result(update, result)
                elif data.startswith("shop:"):
                    recipe = self.store.get_recipe(int(data.split(":", 1)[1]))
                    if not recipe:
                        raise ValueError("Рецепт не найден. Список можно открыть через «Сохранённые рецепты» в меню.")
                    rows = [f"• {i['name']} — {i['grams']:g} г" for i in recipe["items"]]
                    await self.notice(update, escape(clip_text((f"Покупки для «{recipe['name']}»\nНа весь рецепт:\n" + "\n".join(rows) + "\n\nСверь с запасами дома. Это состав рецепта; готовые компоненты могут требовать отдельных ингредиентов. В дневник не записано.")[:3900])), seconds=120)
                elif data.startswith("cancel:"):
                    await self.cancel_draft(update, data.split(":", 1)[1])
                elif data.startswith("delete:"):
                    entry_id = int(data.split(":")[1])
                    entry = self.store.get_meal(entry_id)
                    if not entry:
                        raise ValueError("Запись не найдена")
                    self.store.delete_meal(entry_id, f"button-delete:{query.id}")
                    await self.reply_result(update, {"text": "Запись отменена."})
                elif data.startswith("edit:"):
                    entry_id = int(data.split(":")[1])
                    entry = self.store.get_meal(entry_id)
                    if not entry or entry.get("deleted"):
                        raise ValueError("Запись уже отменена")
                    current = self.store.get_state("pending")
                    if (current and current.get("action", {}).get("target_entry_id") == entry_id
                            and current.get("action", {}).get("intent") == "correct_meal"):
                        await self.reply_result(update, {**self.service.pending_result(), "view_day": entry["day"]})
                        return
                    token = secrets.token_hex(8)
                    composition = "; ".join(f"{item['name']} — {item['grams']:g} г" for item in entry["items"])
                    prompt = (f"Изменение «{entry['description'][:180]}»\n{composition[:1600]}\n\n"
                              "Что исправить? Напиши новую порцию или пришли фото этикетки.")
                    with self.store.transaction():
                        self.service.queue_pending(self.store.get_state("pending"))
                        self.store.set_state("pending", {"ready": False, "token": token, "day": entry["day"],
                            "created_day": self.today().isoformat(), "text": f"Исправить запись #{entry_id}",
                            "target_entry_id": entry_id, "items": entry["items"], "prompt": prompt,
                            "action": {"intent": "correct_meal", "target_entry_id": entry_id,
                                       "description": entry["description"]}, "input_events": []})
                    await self.reply_result(update, {"text": prompt,
                                                     "draft": token, "ready": False, "view_day": entry["day"]})
                elif data.startswith("agent_undo:"):
                    undo_agent_change(self.store, data.removeprefix("agent_undo:"))
                    await self.reply_result(update, {"text": "Изменение нормы отменено."})
                elif data.startswith("goal:"):
                    if insights.maintenance(self.store):
                        raise ValueError("В режиме поддержания старые предложения недоступны.")
                    _, value, proposal_day = data.split(":")
                    proposal = self.store.get_state("goal_proposal")
                    if not proposal or proposal.get("target_kcal") != int(value) or proposal.get("day") != proposal_day or (self.today() - date.fromisoformat(proposal_day)).days > 7:
                        raise ValueError("Предложение устарело. Открой недельный обзор в Аналитике.")
                    current = period_report(self.store, self.today(), "week")
                    fresh = current["metrics"]["readiness"]["proposal"]
                    if not fresh or fresh["target_kcal"] != int(value):
                        self.store.delete_state("goal_proposal")
                        raise ValueError("Данные изменились. Открой свежий обзор перед изменением калорий")
                    p = self.store.profile()
                    carbs = (int(value) - p["protein_g"] * 4 - p["fat_g"] * 9) / 4
                    self.store.change_goal("goal-button:" + query.id,
                        {"target_kcal": int(value), "protein_g": p["protein_g"], "fat_g": p["fat_g"],
                         "carbs_g": round(carbs)}, self.today())
                    self.store.delete_state("goal_proposal")
                    await self.reply_result(update, {"text": f"Ориентир изменён на {value} ккал."})
                elif data in {"connect_secret", "connect_config"}:
                    if not self.config.ingest_token:
                        raise ValueError("Импорт на сервере пока не настроен")
                    settings = health_settings(self.config.ingest_token, self.config.device_url("health"))
                    secret_message = await query.message.reply_document(
                        io.BytesIO(json.dumps(settings, ensure_ascii=False, indent=2).encode()),
                        filename="hc-webhook-foodbot.json",
                        caption="Личные настройки для новой установки HC Webhook. Импорт заменяет настройки приложения: если они уже есть, сначала сделай их экспорт. Файл удалится из чата через 10 минут; сохрани на телефон для импорта и затем удали.")
                    self.chat_cleanup.track(secret_message.message_id, seconds=600, kind="secret")
                elif data == "sync_status":
                    await self.panel(update, escape(walking.phone_status(self.store, self.now())), view="connect")
            except (ValueError, KeyError) as error:
                await self.panel(update, escape(str(error)[:600]), view="error")

    async def close_pairing(self, bot=None):
        pairing, message_id = self.xiaomi, self.xiaomi_message
        self.xiaomi = None
        self.xiaomi_devices = ()
        self.xiaomi_nonce = ""
        self.xiaomi_message = None
        self.xiaomi_history_login = False
        if pairing:
            await pairing.aclose()
        if bot and message_id:
            try:
                await bot.delete_message(self.config.owner_id, message_id)
            except TelegramError:
                pass
        if bot:
            await self.cleanup_pairing(bot)
            await self.chat_cleanup.run(bot, kinds={"notice", "view", "error"})

    async def scale_job(self, context):
        pairing = self.xiaomi
        if not pairing:
            return
        try:
            status = await pairing.poll()
        except (ValueError, httpx.HTTPError):
            status = None
        async with self.lock:
            if self.xiaomi is not pairing:
                return
            try:
                if status is None:
                    raise ValueError("Xiaomi pairing failed")
                if status.status == "waiting":
                    return
                if status.status == "expired" or not status.devices:
                    text = ("Срок входа Xiaomi истёк. Можно начать заново: Телефон → Подключить S400."
                            if status.status == "expired" else "В аккаунте Xiaomi не найдены собственные S400. Проверь аккаунт и регион в Xiaomi Home.")
                    await self.close_pairing(context.bot)
                    await self.return_to_day(context.bot)
                    await self.push_notice(context.bot, text, HOME, seconds=15, kind="error")
                elif not self.xiaomi_devices:
                    self.xiaomi_devices = status.devices
                    if self.xiaomi_message:
                        try:
                            await context.bot.delete_message(self.config.owner_id, self.xiaomi_message)
                        except TelegramError:
                            pass
                        self.xiaomi_message = None
                    rows = [[InlineKeyboardButton(device.name[:48], callback_data=f"scale_device:{self.xiaomi_nonce}:{i}")]
                            for i, device in enumerate(status.devices)]
                    rows.append([InlineKeyboardButton("Отмена", callback_data="scale_cancel:" + self.xiaomi_nonce)])
                    await self.push_notice(context.bot, "Xiaomi подтвердил вход. Выбери свои S400:",
                        InlineKeyboardMarkup(rows), seconds=180, kind="pairing")
            except (ValueError, httpx.HTTPError):
                await self.close_pairing(context.bot)
                log.warning("Xiaomi pairing did not complete")
                await self.return_to_day(context.bot)
                await self.push_notice(context.bot, "Xiaomi не завершил подключение. Напиши «Подключи телефон» и нажми «Подключить S400».", HOME,
                    seconds=15, kind="error")

    async def show_cloud_weight(self, bot):
        today = self.today().isoformat()
        card = self.store.get_state("cloud_weight_card", {})
        latest = pending_cloud_receipt(self.store, today)
        if latest:
            age = self.now().timestamp() - datetime.fromisoformat(latest["time"]).timestamp()
            if not -30 <= age <= 1800:
                latest = None
        if latest and card.get("weight_id") == latest["id"]:
            return
        if not latest:
            if card:
                await self.chat_cleanup.remove(bot, [card["message_id"]])
                self.store.delete_state("cloud_weight_card")
            return
        stamp = datetime.fromisoformat(latest["time"]).astimezone(self.now().tzinfo)
        kg = f"{latest['kg']:g}".replace(".", ",")
        when = stamp.strftime("%H:%M" if stamp.date().isoformat() == today else "%d.%m · %H:%M")
        text = f"Вес из Xiaomi Home · {when}\n<b>{kg} кг</b>"
        if latest.get("body_fat_pct") is not None:
            fat = f"{latest['body_fat_pct']:g}".replace(".", ",")
            text += f" · жир {fat}%"
        text += "\nЗамер сохранён в твоём дневнике."
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Всё верно", callback_data=f"cloud_weight:seen:{latest['id']}")]])
        mid = await self.push_notice(bot, text, keyboard, seconds=86400, kind="cloud_weight", notify=True)
        self.store.set_state("cloud_weight_card", {"message_id": mid, "weight_id": latest["id"], "day": today})
        if card:
            await self.chat_cleanup.remove(bot, [card["message_id"]])

    @staticmethod
    def sync_keyboard():
        return InlineKeyboardMarkup([[InlineKeyboardButton("Проверить Xiaomi", callback_data="cloud_check"),
                                      InlineKeyboardButton("Понятно", callback_data="notice:dismiss")]])

    async def scale_sync_hint(self, bot, *, force=False, partial=False):
        if self.is_guest or not self.store.get_state("xiaomi_cloud:selected"):
            return True
        now = self.now()
        day = str(now.date())
        hint = self.store.get_state("scale:hint", {})
        pending = []
        for row in self.store.weights_for_day(day):
            if not (row.get("external_id") or "").startswith("xiaomi-ble:"):
                continue
            wid = row["id"]
            if self.store.get_state(f"xiaomi_cloud_link:{wid}") or self.store.get_state(f"cloud_fat:{wid}"):
                continue
            stamp = self.store.get_state(f"xiaomi_measurement_time:{wid}")
            if stamp:
                pending.append((datetime.fromisoformat(stamp).timestamp(), row["kg"]))
        if not pending or hint.get("day") != day:
            mid = hint.get("mid")
            if str(mid) in self.store.get_state("ui_cleanup:v1", {}):
                await self.chat_cleanup.remove(bot, [mid])
                self.store.set_state("scale:hint", {"day": hint.get("day")})
        if not pending:
            return True
        stamp, kg = max(pending)
        if not force and (hint.get("day") == day or not 8 <= now.hour < 22 or now.timestamp() - stamp < 1200):
            return False
        weight = f"{kg:g}".replace(".", ",")
        when = datetime.fromtimestamp(stamp, now.tzinfo).strftime("%H:%M")
        status = "История загружена частично." if partial else "В твоём профиле Xiaomi Home этого замера пока нет."
        heading = f"Проверено в {now:%H:%M:%S}. " if force else ""
        text = (f"{heading}{weight} кг в {when} уже сохранены по Bluetooth. {status}\n\n"
                "Открой Xiaomi Home → S400. Если замер не появился, проверь «Неподтверждённые данные». "
                "Выбери только свой замер → «Присвоить» → свой профиль.\n\n"
                "Повторно взвешиваться не нужно. Проверю снова автоматически.")
        mid = hint.get("mid") if hint.get("day") == day else None
        if mid and self.store.get_state("ui_cleanup:v1", {}).get(str(mid), {}).get("kind") == "sync_hint":
            try:
                await bot.edit_message_text(text, chat_id=self.config.owner_id, message_id=mid,
                                            reply_markup=self.sync_keyboard())
                return False
            except BadRequest as error:
                if "not modified" in str(error).lower():
                    return False
                if "not found" not in str(error).lower() and "can't be edited" not in str(error).lower():
                    raise
        mid = await self.push_notice(bot, text, self.sync_keyboard(), kind="sync_hint", seconds=21600)
        self.store.set_state("scale:hint", {"day": day, "mid": mid})
        return False

    async def cloud_history_job(self, context, *, force=False):
        result = await self.xiaomi_history.run(force=force)
        status = result["status"]
        async with self.lock:
            if status in {"ok", "partial", "waiting"}:
                await self.show_cloud_weight(context.bot)
            if self.xiaomi:
                return
            if status == "needs_profile":
                key = "xiaomi_cloud:profile_notice:" + result["nonce"]
                if str(self.store.get_state(key)) not in self.store.get_state("ui_cleanup:v1", {}):
                    rows = [[InlineKeyboardButton((p["name"] + (" · " + p["birth"] if p.get("birth") else ""))[:60],
                             callback_data=f"cloud_profile:{result['nonce']}:{i}")]
                            for i, p in enumerate(result["profiles"])]
                    if not rows:
                        mid = await self.push_notice(context.bot, "В истории Xiaomi пока нет доступных профилей. Проверь свой профиль в Xiaomi Home.", kind="pairing", seconds=900)
                    else:
                        mid = await self.push_notice(context.bot, "Выбери свой профиль Xiaomi Home для автоматической загрузки истории:",
                                               InlineKeyboardMarkup(rows), kind="pairing", seconds=86400)
                    self.store.set_state(key, mid)
            elif status in {"ok", "partial"}:
                await self.clear_weight_reminder(context.bot)
                active = any(row.get("kind") == "pairing" for row in self.store.get_state("ui_cleanup:v1", {}).values())
                synced = await self.scale_sync_hint(context.bot, force=force, partial=status == "partial")
                if not synced and not active:
                    return
                if not self.xiaomi and (force or active):
                    await self.cleanup_pairing(context.bot)
                    await self.return_to_day(context.bot)
                    if force and status == "ok" and synced:
                        message = progress.cloud_info(self.store, self.today()) or "Проверил историю Xiaomi Home. Доступные записи синхронизированы."
                        await self.push_notice(context.bot, message, seconds=180, kind="notice")
                    if status == "partial":
                        await self.push_notice(context.bot, "Часть истории пока не прочитана; повторю синхронизацию автоматически.", seconds=15)
            elif force and status == "unavailable":
                await self.push_notice(context.bot, "Xiaomi Home не ответил. Сохранённые замеры на месте. Повторю автоматически.",
                                       InlineKeyboardMarkup([[InlineKeyboardButton("Повторить", callback_data="cloud_check")]]), seconds=180)
            elif force or ((status == "auth_required" or (status == "unavailable" and self.store.get_state("xiaomi_cloud:failures", 0) >= 6))
                            and not self.store.get_state("xiaomi_cloud:auth_notice:" + str(self.today()))):
                text = ("Нужно подтвердить доступ к истории Xiaomi Home. USB не нужен: открой вход Xiaomi кнопкой ниже."
                        if status in {"not_configured", "auth_required"} else "История Xiaomi пока недоступна. Замеры сохранены; повторю синхронизацию позже.")
                await self.push_notice(context.bot, text, InlineKeyboardMarkup([
                    [InlineKeyboardButton("Подключить историю Xiaomi", callback_data="scale_history_connect")]]), kind="pairing", seconds=86400)
                if status in {"auth_required", "unavailable"}:
                    self.store.set_state("xiaomi_cloud:auth_notice:" + str(self.today()), True)

    async def delete_secret(self, context):
        try:
            await context.bot.delete_message(**context.job.data)
        except TelegramError:
            pass

    async def weekly_job(self, context):
        if resources(self.store)["alerts"]:
            return
        async with self.report_lock:
            try:
                await asyncio.to_thread(personal.tick, self.store, self.today())
            except (OSError, ValueError, ArithmeticError):
                log.warning("Weight forecast unavailable")
            await self.reports_job(context)

    async def tape_job(self, context):
        async with self.lock:
            now = self.now()
            if (not self.store.get_state("tape:enabled", not self.is_guest)
                    or not body_metrics.reminder_due(self.store, now)):
                return
            key = "tape:reminder:" + now.date().isoformat()
            if not self.store.claim(key):
                return
            try:
                keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("Пропустить на этой неделе", callback_data="notice:dismiss")]])
                await self.push_notice(context.bot, escape(body_metrics.GUIDE.split("Чтобы выключить:")[0].strip().replace("Можно сказать:", "Пример:")), keyboard, seconds=6 * 3600,
                                       kind="tape", notify=True)
            except (BadRequest, Forbidden, RetryAfter):
                log.warning("Tape reminder rejected")
                return
            except TelegramError:
                log.warning("Tape reminder delivery uncertain")
            self.store.set_state("tape:reminded", now.date().isoformat())

    async def reports_job(self, context):
        now = self.now()
        for period, end in due_reports(self.store, now):
            key = f"report:{period}:{end}"
            if self.store.get_state("claim:" + key):
                continue
            report = period_report(self.store, end, period)
            if period == "week" and any(r["missing_kcal"] for r in report["days"]):
                from foodbot.macro_review import hint, scan
                if tip := hint(*scan(self.store, end)):
                    report["food_gaps"] = [tip, *[m for m in report.get("food_gaps", []) if not m.startswith("Точность:")]]
            if not report["logged_days"] and not report["weight_days"]:
                continue
            try:
                await self.enrich_report(report, apply=self.config.auto_adjust and not self.is_guest and self.store.goal_revision() > 0)
                rows = []
                if url := self.config.mini_app_url:
                    rows.append([InlineKeyboardButton("Аналитика", web_app=WebAppInfo(url + "#agent"))])
                outcome = report.get("agent_outcome", {})
                if outcome.get("applied") and outcome.get("event_key"):
                    rows.append([InlineKeyboardButton("Отменить изменение нормы", callback_data="agent_undo:" + outcome["event_key"])])
                if not self.store.claim(key):
                    continue
                await self.chat_cleanup.run(context.bot, kinds={"report"})
                await self.push_notice(context.bot, report["agent_html"], InlineKeyboardMarkup(rows) if rows else None,
                                       seconds=6 * 3600, kind="report", notify=True)
                self.store.set_state("last_report_sent", now.isoformat())
                self.service.memory.record(key, "assistant", report["text"], now.date().isoformat(), kind="report")
                async with self.lock:
                    await self.refresh_dashboard(context.bot)
            except (BadRequest, Forbidden, RetryAfter):
                self.store.release(key)
                log.warning("Report notification was rejected")
            except TelegramError:
                log.warning("Report delivery could not be confirmed")
            except (OSError, RuntimeError, ValueError):
                log.warning("Report rendering failed")

    async def morning_dashboard(self, context, now):
        day = now.date().isoformat()
        has_weight = self.store.has_weight_on_day(day)
        if self.store.get_state("dashboard_active_day") == day or not (9 <= now.hour < 12 or (5 <= now.hour < 9 and has_weight)):
            return False
        if self.store.get_state("pending"):
            return False
        key = f"reminder:{day}:morning"
        if not self.store.claim(key):
            return False
        self.store.set_state("claim:" + key, now.isoformat())
        from foodbot.reminders import is_quiet
        settings = self.store.get_state("reminder_settings", {})
        if not isinstance(settings, dict):
            settings = {}
        notify = 9 <= now.hour < 12 and settings.get("enabled", True) and not is_quiet(settings, now.hour)
        for state in ("last_user_contact", "last_report_sent", "last_weight_reminder"):
            stamp = self.store.get_state(state)
            if stamp:
                try:
                    if 0 <= (now - datetime.fromisoformat(stamp)).total_seconds() < 3600:
                        notify = False
                except ValueError:
                    pass
        try:
            text = self.day_text()
            message_id = await self.dashboard.publish(context.bot, text, self.keyboard({}), event_key=key, notify=notify,
                                                       view={"kind": "day", "day": day})
        except (BadRequest, Forbidden, RetryAfter):
            self.store.release(key)
            raise
        if message_id:
            self.store.set_state("dashboard_active_day", day)
        return True

    async def dashboard_job(self, context):
        async with self.processing_lock:
            await self.dashboard_update(context)

    async def maybe_suggest_walk(self, bot, now, plan):
        from foodbot.reminders import is_quiet

        if walking.step_goal(self.store):
            return
        kcal = plan["total_excess_kcal"]
        if kcal < 300:
            await self.chat_cleanup.run(bot, kinds={"weekly_walk"})
            return
        settings = self.store.get_state("reminder_settings", {})
        if not isinstance(settings, dict):
            settings = {}
        if settings.get("enabled") is False or is_quiet(settings, now.hour) or not 12 <= now.hour < 19:
            return
        weights = self.store.weights(limit=1)
        kg = weights[0]["kg"] if weights else self.store.profile().get("weight_kg")
        if not kg:
            return
        net_walk_met = 3.8 - 1
        minutes = min(120, 5 * round(60 * kcal / (net_walk_met * kg) / 5))
        distance = f"{minutes / 60 * 4.8:.1f}".replace(".", ",")
        estimated = round(net_walk_met * kg * minutes / 60 / 10) * 10
        key = "weekly-walk:" + plan["week_start"]
        if not self.store.claim(key):
            return
        try:
            await self.push_notice(bot,
                f"Недельный баланс: +{kcal} ккал. Если хочется прогуляться, {minutes} мин умеренным шагом "
                f"(≈{distance} км) — примерно {estimated} активных ккал.",
                InlineKeyboardMarkup([[InlineKeyboardButton("Ясно", callback_data="notice:dismiss")]]),
                seconds=3600, kind="weekly_walk", notify=True)
        except (BadRequest, Forbidden, RetryAfter):
            self.store.release(key)
            raise

    async def dashboard_update(self, context):
        async with self.lock:
            now = self.now()
            plan = None
            if weekly_budget_enabled(self.store):
                plan = reconcile_weekly_budget(self.store, now.date())
            expired = self.service.expire_pending(now.date())
            if expired.get("expired_tokens"):
                await self.chat_cleanup.remove(context.bot, self.input_message_ids(expired.get("completed_inputs", [])))
                if not self.store.get_state("pending"):
                    await self.clear_draft(context.bot)
            try:
                pending = self.store.get_state("pending")
                draft = self.store.get_state("draft_message", {})
                if (pending and (draft or self.service.pending_inputs(pending))
                        and draft.get("token") != pending.get("token")):
                    await self.show_draft(context.bot, self.service.pending_result())
                    self.store.set_state("draft_input_ids", self.input_message_ids(self.service.pending_inputs(pending)))
                if await self.morning_dashboard(context, now):
                    return
            except TelegramError:
                log.warning("Dashboard delivery could not be confirmed")
                return
            candidate = reminder_due(self.store, now)
            if candidate and candidate.get("slot") == "macros":
                summary = self.store.day_summary(str(now.date()))
                if (self.is_guest or self.store.get_state("cooking:v1") or summary["remaining"]["kcal"] < 350
                        or summary.get("complete_source") == "manual_incomplete"):
                    candidate = None
                else:
                    candidate["text"] = evening_text(self.store, now, summary)
            report_sent = self.store.get_state("last_report_sent")
            if report_sent and (now - datetime.fromisoformat(report_sent)).total_seconds() < 3600:
                candidate = None
            weight_reminder_sent = self.store.get_state("last_weight_reminder")
            if weight_reminder_sent and (now - datetime.fromisoformat(weight_reminder_sent)).total_seconds() < 3600:
                candidate = None
            try:
                if not self.store.get_state("pending"):
                    await self.clear_draft(context.bot)
                if candidate and not self.store.get_state("pending") and self.store.claim(candidate["key"]):
                    try:
                        await self.chat_cleanup.run(context.bot, kinds={"reminder"})
                        keyboard = (InlineKeyboardMarkup([[InlineKeyboardButton("Всё записано", callback_data="evening:done")]])
                                    if candidate.get("slot") == "macros" else None)
                        mid = await self.push_notice(context.bot, escape(clip_text(candidate["text"])), keyboard, seconds=1800, kind="reminder", notify=True)
                        if candidate.get("slot") == "macros":
                            self.store.set_state("evening:question", {"mid": mid, "day": str(now.date()),
                                "entries": progress.meal_signature(self.store, now.date())})
                    except (BadRequest, Forbidden, RetryAfter):
                        self.store.release(candidate["key"])
                        raise
                elif not self.store.get_state("pending") and 9 <= now.hour < 22:
                    if plan is not None and not candidate:
                        await self.maybe_suggest_walk(context.bot, now, plan)
                    if not candidate and not self.is_guest and now.hour >= 19:
                        if walk := walking.prompt(self.store, now):
                            self.store.set_state("walking:asked", str(now.date()))
                            try:
                                await self.push_notice(context.bot, walk, InlineKeyboardMarkup([[
                                    InlineKeyboardButton("Пропустить", callback_data="notice:dismiss")]]),
                                    seconds=3600, kind="weekly_walk", notify=True)
                            except RetryAfter:
                                self.store.delete_state("walking:asked")
                                raise
                    view = self.store.get_state("dashboard_view", {"kind": "day"})
                    if view.get("kind") != "day" or view.get("day", self.today().isoformat()) != self.today().isoformat():
                        return
                    contact = self.store.get_state("last_user_contact")
                    if contact and (now - datetime.fromisoformat(contact)).total_seconds() < 1200:
                        return
                    await self.refresh_dashboard(context.bot)
            except TelegramError:
                log.warning("Dashboard delivery could not be confirmed")

    async def cleanup_daily_reviews(self, context):
        await self.chat_cleanup.run(context.bot, kinds={"daily_review"})

    async def weight_reminder_job(self, context):
        async with self.lock:
            await self.clear_weight_reminder(context.bot)
            candidate = weight_reminder_due(self.store, self.now())
            if not candidate or not self.store.claim(candidate["key"]):
                return
            try:
                await self.chat_cleanup.run(context.bot, kinds={"weight"})
                mid = await self.push_notice(context.bot, escape(candidate["text"]), seconds=90 * 60, kind="weight", notify=True)
                self.store.set_state("weight_reminder_message", {"message_id": mid, "day": self.today().isoformat()})
                self.store.set_state("last_weight_reminder", self.now().isoformat())
            except (BadRequest, Forbidden, RetryAfter):
                self.store.release(candidate["key"])
                log.warning("Weight reminder was rejected")
            except TelegramError:
                log.warning("Weight reminder delivery could not be confirmed")

    async def clear_weight_reminder(self, bot):
        reminder = self.store.get_state("weight_reminder_message")
        if not reminder:
            return
        if reminder.get("day") != self.today().isoformat() or self.store.has_weight_on_day(self.today()):
            await self.chat_cleanup.remove(bot, [reminder["message_id"]])

    async def scale_weight_callback(self, query, context):
        match = re.fullmatch(r"scale_weight:(yes|no):([0-9a-f]{24})", query.data or "")
        if not match:
            await query.answer("Кнопка недействительна.")
            return
        owner = self.scale_owner
        user_id = self.config.owner_id
        async with self.lock, owner.scale_lock:
            candidate = next((item for item in pending_scale_weights(owner.store) if item["id"] == match[2]), None)
            card = self.store.get_state("scale_weight_card", {})
            delivered = (card.get("candidate_id") == match[2] and card.get("message_id") == query.message.message_id) or (
                self is owner and candidate and candidate.get("message_id") == query.message.message_id)
            if (self not in self.scale_recipients() or not candidate or not delivered
                    or candidate.get("assigned_to") not in {None, user_id}):
                await query.answer("Этот замер уже обработан или устарел.")
                return
            accept = match[1] == "yes"
            resolved = self.resolve_shared_weight(candidate, accept)
            if resolved["status"] == "accepted":
                await self.clear_weight_reminder(context.bot)
            text = {"accepted": "Вес сохранён", "expired": "Замер устарел"}.get(resolved["status"], "Замер скрыт")
            await query.answer(text)
            targets = self.scale_recipients() if resolved["status"] != "pending" else (self,)
            for target in targets:
                await target.clear_scale_weight_card(context.bot, candidate)
            try:
                await self.return_to_day(context.bot)
            except TelegramError:
                log.warning("Dashboard refresh could not be confirmed")

    def resolve_shared_weight(self, candidate, accept):
        owner = self.scale_owner
        day = candidate["day"] if self is owner else (
            datetime.fromisoformat(candidate["time"]).astimezone(self.now().tzinfo).date().isoformat())
        return resolve_scale_weight(owner.store, candidate["id"], accept, recipient_id=self.config.owner_id,
                                    recipients=tuple(target.config.owner_id for target in self.scale_recipients()),
                                    weight_store=self.store, day=day)

    async def clear_scale_weight_card(self, bot, candidate=None):
        card = self.store.get_state("scale_weight_card", {})
        if card and (candidate is None or card["candidate_id"] == candidate["id"]):
            await self.chat_cleanup.remove(bot, [card["message_id"]])
            self.store.delete_state("scale_weight_card")
        elif self is self.scale_owner and candidate and candidate.get("message_id"):
            await self.chat_cleanup.remove(bot, [candidate["message_id"]])

    async def scale_weight_notifications(self, context):
        if self not in self.scale_recipients():
            await self.clear_scale_weight_card(context.bot)
            return
        owner = self.scale_owner
        async with owner.scale_lock:
            await self.deliver_scale_weight(context.bot)

    async def deliver_scale_weight(self, bot):
        owner = self.scale_owner
        user_id = self.config.owner_id
        visible = []
        for candidate in pending_scale_weights(owner.store):
            if candidate.get("assigned_to") == user_id:
                self.resolve_shared_weight(candidate, True)
                await self.clear_weight_reminder(bot)
            elif not candidate.get("assigned_to") and user_id not in candidate.get("declined_by", ()):
                visible.append(candidate)
        card = self.store.get_state("scale_weight_card", {})
        if card:
            if any(item["id"] == card["candidate_id"] for item in visible):
                return
            await self.clear_scale_weight_card(bot)
        if not visible:
            return
        legacy = next((item for item in visible if item.get("message_id")), None) if self is owner else None
        if legacy:
            self.store.set_state("scale_weight_card", {"candidate_id": legacy["id"], "message_id": legacy["message_id"]})
            return
        candidate = visible[0]
        key = "scale_weight_delivery:" + candidate["id"]
        if not self.store.claim(key):
            stamp = self.store.get_state("claim:" + key)
            if not stamp or datetime.now(ZoneInfo("UTC")) - datetime.fromisoformat(stamp) < timedelta(minutes=2):
                return
            self.store.set_state("claim:" + key, datetime.now(ZoneInfo("UTC")).isoformat())
        try:
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("Мой вес", callback_data="scale_weight:yes:" + candidate["id"]),
                InlineKeyboardButton("Не мой", callback_data="scale_weight:no:" + candidate["id"]),
            ]])
            mid = await self.push_notice(bot,
                f"Весы передали <b>{candidate['kg']:g} кг</b>.\nЭто твой замер?", keyboard,
                seconds=86400, kind="scale_weight", notify=True)
            self.store.set_state("scale_weight_card", {"candidate_id": candidate["id"], "message_id": mid})
            if self is owner:
                mark_message(owner.store, candidate["id"], mid)
        except (BadRequest, Forbidden, RetryAfter):
            self.store.release(key)
            log.warning("Scale confirmation was rejected")
        except TelegramError:
            log.warning("Scale confirmation delivery could not be confirmed")

    async def cleanup_job(self, context):
        async with self.lock:
            await self.chat_cleanup.run(context.bot)
            draft = self.store.get_state("draft_message") or {}
            confirmed = self.store.get_state("confirmed:" + draft["token"]) if draft.get("token") else None
            if confirmed:
                try:
                    await self.chat_cleanup.remove(context.bot, self.input_message_ids(confirmed.get("completed_inputs", [])))
                    pending = self.service.pending_result()
                    if pending:
                        await self.show_draft(context.bot, pending)
                    else:
                        await self.clear_draft(context.bot)
                except TelegramError:
                    log.warning("Confirmed draft card could not be refreshed")
            await self.clear_weight_reminder(context.bot)
            await self.scale_weight_notifications(context)
            view = self.store.get_state("dashboard_view", {})
            if view.get("kind") == "day":
                try:
                    await self.refresh_dashboard(context.bot)
                except TelegramError:
                    log.warning("Dashboard refresh could not be confirmed")

    async def backup_job(self, context):
        import sqlite3
        try:
            await asyncio.to_thread(self.backup_account, self.today())
        except (OSError, sqlite3.Error, ValueError):
            log.error("Daily backup or maintenance failed")
            failures = self.store.get_state("ops:backup", {}).get("failures", 0)
            if failures == 1:
                context.job_queue.run_once(self.backup_job, when=900)
            if failures >= 2 and not self.is_guest and self.store.claim("backup-alert:" + str(self.today())):
                await self.push_notice(context.bot, "Не удалось проверить резервную копию. Дневник не заменён. Проверь сервер.",
                                       seconds=6*3600, kind="notice", notify=False)

    def backup_account(self, today):
        local_backup(self.store, today, self.config.db_path.parent / "backups")
        self.store.auto_complete_days(today)
        if not resources(self.store)["alerts"]:
            self.store.prune_ephemeral_state(retention_days=30)
            self.store.maintain_database()

    async def post_init(self, app):
        self.telegram_bot = app.bot
        for user_id in self.accounts.ids():
            self.open_member(user_id).start_jobs(app)
        self.ingest_runner = await start_ingest(
            self.config, self.store, user_lookup=self.member, ingest_lookup=self.member_by_token,
            worker_running=lambda: bool(app.running and app.updater and app.updater.running
                                        and app.job_queue and app.job_queue.scheduler.running))
        commands = [("today", "Рацион и остаток"), ("week", "Недельный обзор"), ("month", "Месячный обзор"), ("weight", "Вес и тенденция"),
                    ("recipes", "Сохранённые рецепты"), ("cook", "Собрать домашнее блюдо"), ("recent", "Повторить привычное блюдо"), ("foods", "Мои продукты"), ("activity", "Шаги и тренировки"), ("undo", "Отменить изменение"),
                    ("search", "Найти продукт"), ("connect", "Подключить телефон и весы"), ("settings", "Ориентиры и уведомления"),
                    ("export", "Выгрузить дневник"), ("help", "Как пользоваться")]
        await app.bot.set_my_commands([BotCommand(k, v) for k, v in commands])
        await self.remove_legacy_keyboard(app.bot)
        await self.cleanup_daily_reviews(app)
        if not self.store.get_state("ui_v6_migrated"):
            await self.dashboard.publish(app.bot, self.day_text(), self.keyboard({}), event_key="ui:v6:migration",
                                         view={"kind": "day", "day": self.today().isoformat()})
            self.store.set_state("dashboard_active_day", self.today().isoformat())
            self.store.set_state("ui_v6_migrated", True)
        self.start_jobs(app)
        log.info("Foodbot started")

    def start_jobs(self, app):
        self.telegram_bot = app.bot
        self.recovery.queue.recover_running()
        app.job_queue.run_repeating(self.weekly_job, interval=600, first=30)
        app.job_queue.run_repeating(self.tape_job, interval=600, first=90)
        app.job_queue.run_repeating(self.backup_job, interval=21600, first=60)
        app.job_queue.run_repeating(self.dashboard_job, interval=300, first=90)
        app.job_queue.run_repeating(self.scale_job, interval=15, first=15)
        app.job_queue.run_repeating(self.cloud_history_job, interval=60, first=10,
                                    job_kwargs={"max_instances": 1, "coalesce": True})
        app.job_queue.run_repeating(self.weight_reminder_job, interval=30, first=20)
        app.job_queue.run_repeating(self.cleanup_job, interval=10, first=5)
        app.job_queue.run_repeating(self.recovery.run, interval=10, first=5,
                                    job_kwargs={"max_instances": 1, "coalesce": True})

    async def post_shutdown(self, app):
        if self.ingest_runner:
            await self.ingest_runner.cleanup()
        for member in self.members.values():
            await member.close()
        await self.close()

    async def close(self):
        await self.recovery.close()
        await self.close_pairing()
        for mid, row in self.store.get_state("ui_cleanup:v1", {}).items():
            if row.get("kind") == "pairing":
                self.chat_cleanup.track(int(mid), seconds=0, kind="pairing")
        self.store.delete_state("ui_pairing_card")
        await self.interpreter.aclose()
        await self.web_search.close()
        await self.client.aclose()
        self.store.close()

    async def error(self, update, context):
        log.error("Update failed error_type=%s", type(context.error).__name__)
        if isinstance(update, Update) and update.effective_user:
            member = self.member(update.effective_user.id)
            if member:
                await member.error(update, context)
                return
        if isinstance(update, Update) and allowed(update, self.config.owner_id):
            try:
                key = f"tg:{update.update_id}"
                if await self.recovery.failed(update.get_bot(), key, error_type=type(context.error).__name__):
                    return
                await self.notice(update, escape(clip_text("Не удалось завершить обработку. Проверь /today; повтор того же запроса через /retry не создаст дубль.")), seconds=120)
            except TelegramError:
                pass

    def build(self, request=None):
        polling = PollingRequest(proxy=self.config.telegram_proxy or None, read_timeout=35)
        builder = (Application.builder().token(self.config.token).concurrent_updates(8)
                   .post_init(self.post_init).post_shutdown(self.post_shutdown).get_updates_request(polling))
        if request is not None:
            builder = builder.request(request)
        else:
            builder = builder.connect_timeout(20).read_timeout(25)
            if self.config.telegram_proxy:
                builder = builder.proxy(self.config.telegram_proxy)
        application = builder.build()
        handlers = {name: name for name in ("start", "help", "settings", "goal", "weekly", "undo", "cancel",
                                            "connect", "export", "search", "retry", "invite", "debug", "cook")}
        for command in ("today", "week", "month", "weight", "recipes", "activity", "recent", "foods"):
            handlers[command] = "command_view"
        for command, method in handlers.items():
            application.add_handler(CommandHandler(command, self.dispatch(method), filters=~filters.UpdateType.EDITED_MESSAGE))
        application.add_handler(MessageHandler(filters.ALL, self.dispatch("touch")), group=-1)
        application.add_handler(MessageHandler(filters.StatusUpdate.PINNED_MESSAGE, self.dispatch("pinned_service")))
        application.add_handler(CallbackQueryHandler(self.dispatch("callback")))
        application.add_handler(MessageHandler((filters.TEXT & ~filters.COMMAND) | filters.VOICE | filters.PHOTO | filters.Document.ALL, self.dispatch("message")))
        application.add_error_handler(self.error)
        return application


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for name in ("httpx", "httpcore", "telegram", "apscheduler", "aiohttp.access"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    import argparse
    from zoneinfo import ZoneInfoNotFoundError

    parser = argparse.ArgumentParser(prog="merka", description="Мерка · Telegram-дневник питания")
    parser.add_argument("--check", action="store_true", help="проверить настройки локально, без запросов к API")
    args = parser.parse_args()
    try:
        config = Config.from_env()
        if not re.fullmatch(r"[1-9][0-9]+:[A-Za-z0-9_-]{20,}", config.token):
            raise ValueError("Проверьте формат FOODBOT_TG_TOKEN")
        if config.chatgpt_subscription_file and not config.chatgpt_subscription_file.is_file():
            raise ValueError("Файл авторизации не найден")
    except (OSError, ZoneInfoNotFoundError) as error:
        parser.error("Не удалось прочитать файл настроек или часовой пояс: " + type(error).__name__)
    except ValueError as error:
        parser.error(str(error) if type(error) is ValueError else "Проверьте формат .env")
    if args.check:
        print("Мерка: настройки прочитаны. Mini App: " + ("включено" if config.mini_app_url else "выключено"))
        return
    bot = BotApp(config)
    bot.build().run_polling(allowed_updates=["message", "edited_message", "callback_query"], drop_pending_updates=False)


def health_settings(token: str, url: str) -> dict:
    return {
        "appVersion": 1,
        "webhookConfigs": [{"url": url,
            "name": "Дневник питания", "headers": {"Authorization": "Bearer " + token},
            "isEnabled": True, "deliveryFormat": "JSON"}],
        "enabledDataTypes": ["STEPS", "ACTIVE_CALORIES", "EXERCISE", "WEIGHT"],
        "syncMode": "INTERVAL", "syncIntervalMinutes": 15,
        "scheduledSyncs": [],
        "localTcpEnabled": False, "localTcpPort": 8787,
        "dataTypeResolutions": {"STEPS": -1, "ACTIVE_CALORIES": -1, "EXERCISE": 0, "WEIGHT": 0},
        "stepsResolutionMinutes": -1, "timestampStyle": "LOCAL", "bucketDedup": True,
    }
