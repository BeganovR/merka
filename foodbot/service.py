from __future__ import annotations

import asyncio
import json
import re
from contextlib import nullcontext
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from math import isclose
from urllib.parse import urlsplit
from uuid import uuid4

from foodbot import processing_trace
from foodbot.chat_ui import recipe_rate_text
from foodbot.core import (
    calculate,
    corrected_item_portion,
    portion,
    scale_items,
    validate_energy,
    validate_items,
)
from foodbot.followups import corrected_portion, is_followup, named_change
from foodbot.llm import (
    Action,
    Ingredient,
    InvalidModelResponse,
    ProviderError,
    declared_label,
    meal_context_fields,
    photo_barcodes,
)
from foodbot.memory import Memory, ranked
from foodbot.new_product import (
    catalog_card,
    catalog_declaration,
    catalog_photo_request,
    matching_label_items,
)
from foodbot.nutrition_display import estimated_mass, published_portion
from foodbot.planning import effective_profile, snapshot_target
from foodbot.presentation import daily_weights, day_card, macros, meal_card, weight_card
from foodbot.research import RESEARCH_BUDGET_SECONDS, needs_weight
from foodbot.sources import SOURCE_BUDGET_SECONDS
from foodbot.stated_label import stated_energy
from foodbot.web_search import public_url
from foodbot.weekly_budget import current_weekly_budget

DAY_COMPLETE = re.compile(
    r"\s*(?:если\s+что[,\s]+)?(?:(?P<day>сегодня|вчера|позавчера)[,\s]+)?"
    r"(?:день\s+полный|(?:я\s+)?(?:закрой|закрываю|закрыл[аи]?|заверши)\s+(?:пищевой\s+)?день|"
    r"вс[её]\s+записано|вся\s+еда\s+записана|"
    r"вся\s+еда\s+за\s+(?P<food_day>сегодня|вчера|позавчера)\s+записана)"
    r"(?:[,.;\s]+(?:я\s+)?просто\s+(?:мало\s+съел[аи]?|съел[аи]?\s+мало))?"
    r"(?:[,.;\s]+если\s+что)?[.!\s]*",
    re.IGNORECASE,
)
RECIPE_RATE_SOURCE = "КБЖУ домашнего блюда от пользователя"
_RECIPE_FINISHED = re.compile(r"[,;.(\s]+(?:он[ао]?\s+)?(?:кстати[,\s]+)?(?:уже\s+)?"
                              r"законч(?:ился|илась|илось|ились)[.!\s)]*$", re.I)
def _invalid_model_response(reason, message):
    processing_trace.note(validation_error=reason)
    return InvalidModelResponse(message)


def _has_stated_recipe_rate(recipe):
    items = recipe.get("items", [])
    return len(items) == 1 and items[0].get("source_ref") == RECIPE_RATE_SOURCE


def _recipe_matches_words(recipe, words):
    title = recipe["name"].casefold().replace("ё", "е")
    adjective_forms = {word[:-2] + ending for word in re.findall(r"\b[а-я]{3,}(?:ой|ый|ий)\b", title)
                       for ending in ("ого", "его", "ому", "ему")}
    short_noun_forms = {word + ending for word in re.findall(r"\b[а-я]{2}[бвгджзклмнпрстфхцчшщ]\b", title)
                        for ending in ("а", "у", "е", "ом")}
    return bool(words) and all(word.replace("ё", "е") in adjective_forms | short_noun_forms
                               or _meal_named_in_text({"description": title, "items": []}, word) for word in words)


def _recipe_words(title):
    title = re.sub(r"\bб[оа]л[оа]н{1,2}ь?[еи]?\s*[зж][аеуы]?\b", "болоньезе", title.casefold())
    return [word for word in re.findall(r"[а-яёa-z]{3,}", title) if word not in {
        "мой", "моего", "моё", "моей", "мою", "моя", "свой", "своей", "свою", "этот", "этого", "этой", "тот", "того",
        "готового", "недавно", "буквально", "приготовленного", "приготовленный", "своего",
    } and not word.startswith("домашн")]


def _recipe_rate_item(dish, *, grams=None, name=None):
    item = {
        "name": name or dish.name, "grams": grams or dish.cooked_yield_g or 100.0,
        "per100": dish.per100.model_dump(), "state": "cooked", "portion_estimated": False,
        "source": "recipe", "source_ref": RECIPE_RATE_SOURCE,
        "nutrition_evidence": {"kind": "recipe", "nutrition_basis": "per100g", "variant_exact": True},
    }
    if dish.alcohol_g_per100 is not None:
        item["alcohol_g_per100"] = dish.alcohol_g_per100
    return item


def _recipe_rates(dish, items):
    if _has_stated_recipe_rate({"items": items}):
        return items[0]["per100"], items[0].get("alcohol_g_per100", 0)
    totals = calculate(items)
    divisor = dish.cooked_yield_g or 100
    rates = {key: round(totals[key] / divisor * 100, 8) for key in ("kcal", "protein", "fat", "carbs")}
    alcohol = sum((item.get("alcohol_g_per100") or 0) * item["grams"] for item in items) / divisor
    return rates, alcohol


def confirms_draft(text, pending):
    phrase = " ".join(text.casefold().rstrip(".! ").replace(",", " ").split())
    if phrase in {"да", "верно", "запиши", "подтверждаю"}:
        return True
    intent = ((pending or {}).get("action") or {}).get("intent")
    if intent == "correct_meal" and phrase in {"сохрани правку", "да исправь", "сохрани исправление", "да сохрани правку"}:
        return True
    return intent in {"log_meal", "log_recipe", "correct_meal"} and phrase in {
        "да запиши", "запиши пожалуйста", "всё верно запиши", "все верно запиши", "да всё верно", "да все верно"}


def _recipe_item_match(items, name, alias):
    names = {name.casefold(), alias.casefold()}
    matches = [item for item in items if item.name.casefold() in names]
    if not matches:
        matches = [item for item in items if _recipe_matches_words({"name": name}, _recipe_words(item.name))]
    return matches[0] if len(matches) == 1 else None


def _stated_rate_matches(text, ingredient):
    rate_text = re.sub(r"(?<![\d])100\s*г\s+готового блюда\s+(?:выходит|получается)\s+", "на 100 г ", text, flags=re.I)
    label = stated_energy(rate_text.replace("|", ","))
    if label is None or label.basis_g != 100 or label.by_volume:
        return False
    per100 = ingredient.per100.model_dump()
    return isclose(label.kcal, per100["kcal"], abs_tol=.005) and all(
        key in label.macros and isclose(label.macros[key], per100[key], abs_tol=.005)
        and label.macro_bases.get(key, (100, False)) == (100, False)
        for key in ("protein", "fat", "carbs"))


def _old_item(ingredient, original):
    items = (original or {}).get("items", [])
    matches = [old for old in items if all(old.get(key) == getattr(ingredient, key, None)
                                         for key in ("brand", "venue", "barcode"))
               and old["name"].casefold() == ingredient.name.casefold()]
    return matches[0] if len(matches) == 1 else None


def _meal_named_in_text(meal: dict, text: str) -> bool:
    words = set(re.findall(r"[а-яa-z]{3,}", text.casefold().replace("ё", "е")))
    names = meal["description"] + " " + " ".join(item["name"] for item in meal["items"])
    for word in re.findall(r"[а-яa-z]{3,}", names.casefold().replace("ё", "е")):
        if re.fullmatch(r"(?:завтрак|обед|ужин|перекус)[ауеы]?", word):
            continue
        variants = {word}
        if re.fullmatch(r"[а-я]{3,}а", word):
            variants.update(word[:-1] + ending for ending in ("ы", "и", "е", "у", "ой", "ою", "ам", "ами", "ах"))
        elif re.fullmatch(r"[а-я]{3,}я", word):
            variants.update(word[:-1] + ending for ending in ("и", "е", "ю", "ей", "ею", "ям", "ями", "ях"))
        elif re.fullmatch(r"[а-я]{5,}[иы]", word):
            variants.update(word[:-1] + ending for ending in ("ов", "ей", "ам", "ям", "ами", "ями", "ах", "ях"))
        elif re.fullmatch(r"[а-я]{3,}[бвгджзклмнпрстфхцчшщ]", word):
            variants.update(word + ending for ending in ("а", "у", "е", "ом"))
        if words & variants:
            return True
    return False


def complete_label(stated, candidate):
    proof = stated.get("nutrition_evidence") or {}
    missing = proof.get("unknown_macros")
    if not missing or not candidate or proof.get("estimated_basis"):
        return stated
    extra = candidate.get("nutrition_evidence") or {}
    values = candidate.get("per100") or {}
    if (candidate.get("source") in (None, "estimate", "recipe") or extra.get("unknown_macros")
            or extra.get("kind") == "energy_only" or extra.get("nutrition_basis") in ("serving", "per100ml")
            or candidate.get("clarification") or proof.get("nutrition_basis") == "per100ml"
            or candidate.get("barcode") and stated.get("barcode") and candidate["barcode"] != stated["barcode"]):
        return stated
    current = stated["per100"]
    macros = ("protein", "fat", "carbs")
    if not all(type(values.get(k)) in (int, float) and 0 <= values[k] <= 100 for k in macros):
        return stated
    if not isinstance(values.get("kcal"), (int, float)) or not isclose(values["kcal"], current["kcal"], abs_tol=3, rel_tol=.03):
        return stated
    if any(not isclose(values[k], current[k], abs_tol=.5, rel_tol=.08) for k in macros if k not in missing):
        return stated
    merged = {**current, **{k: values[k] for k in missing}}
    energy = 4 * (merged["protein"] + merged["carbs"]) + 9 * merged["fat"]
    if sum(merged[k] for k in macros) > 100 or not isclose(energy, current["kcal"], abs_tol=5, rel_tol=.08):
        return stated
    evidence = {**proof, "supplemented_macros": missing, "macro_source": candidate["source"],
                "macro_reference": str(candidate.get("source_ref", ""))[:500]}
    evidence.pop("unknown_macros")
    return {**stated, "per100": merged, "nutrition_evidence": evidence, "needs_confirmation": True}


class FoodService:
    def __init__(self, store, interpreter, sources, research=None):
        self.store = store
        self.interpreter = interpreter
        self.sources = sources
        self.research = research
        self.memory = Memory(store)

    def _personal_recipe(self, title, *, recent=False, short_name=False):
        words = _recipe_words(title)
        if not words:
            return None
        recipes = self.store.recipes()
        exact = [recipe for recipe in recipes if words == _recipe_words(recipe["name"])]
        matches = exact or [recipe for recipe in recipes
                            if len(words) == len(_recipe_words(recipe["name"])) and _recipe_matches_words(recipe, words)]
        if len(matches) == 1:
            return matches[0]
        if recent:
            if not matches:
                matches = [recipe for recipe in recipes if _recipe_matches_words(recipe, words)]
            active = [recipe for recipe in matches if not self.store.get_state(f"recipe_finished:{recipe['id']}")]
            return max(active, key=lambda recipe: recipe["id"], default=None)
        if short_name and not matches and len(words) == 1 and len(words[0]) >= 5:
            matches = [recipe for recipe in recipes
                       if (name_words := _recipe_words(recipe["name"]))
                       and _recipe_matches_words({"name": name_words[0]}, words)
                       and not self.store.get_state(f"recipe_finished:{recipe['id']}")]
            if len(matches) == 1:
                return matches[0]
        return None

    def context(self, today: date, reply_entry_id: int | None = None, text: str = "", *,
                reply_day: date | None = None, reply_dashboard: bool = False, food_only: bool = False) -> dict:
        recipes = self.store.recipes()
        products = getattr(self.sources.catalog, "products", None)
        pending = self.store.get_state("pending")
        pending_name = (pending or {}).get("action", {}).get("recipe_name")
        pending_name = pending_name or ((pending or {}).get("action", {}).get("remember_dish") or {}).get("name")
        selected = [r for r in recipes if r["name"].casefold() in text.casefold() or r["name"] == pending_name]
        latest = sorted(recipes, key=lambda r: r["id"], reverse=True)
        referenced_recipes = list({r["id"]: r for r in [*selected[:25], *latest[:15]]}.values())
        selected_day = reply_day or today
        summary = self.store.day_summary(selected_day.isoformat())
        compact_recipes = []
        for recipe in list({r["id"]: r for r in [*selected[:25], *latest]}.values())[:100]:
            ready = recipe.get("yield_g")
            stated = _has_stated_recipe_rate(recipe)
            rate = recipe["items"][0]["per100"] if stated else (
                {key: recipe["totals"][key] * 100 / ready for key in ("kcal", "protein", "fat", "carbs")} if ready else None)
            compact_recipes.append({"id": recipe["id"], "name": recipe["name"], "yield_g": ready,
                "per100": rate, "total_kcal": None if stated and ready is None else recipe["totals"]["kcal"]})
        optional = meal_context_fields(text) if food_only else {
            "recent_days", "weight_trend", "activity_today", "reminder_settings", "weekly_budget"}
        def history(meal):
            items = [
                {**item, "history_estimate": True}
                if item.get("source") == "estimate" or item.get("portion_estimated") else item
                for item in meal["items"]
            ]
            return {**meal, "items": items, "total_grams": sum(item["grams"] for item in items)}

        context = {
            "today": today.isoformat(), "profile": effective_profile(self.store, today),
            "selected_day": selected_day.isoformat(), "reply_dashboard": reply_dashboard,
            "today_meals": [history(meal) for meal in self.store.meals(selected_day.isoformat())],
            "today_remaining": summary["remaining"],
            "recent_meals": [history(meal) for meal in self.store.recent_meals(limit=25)], "recipes": compact_recipes,
            "pending": pending, "reply_entry_id": reply_entry_id,
            "reply_entry": self.store.get_meal(reply_entry_id) if reply_entry_id else None,
            "referenced_recipes": referenced_recipes,
            "today_totals": summary["totals"],
            "personal_foods": ranked([item for item in self.sources.catalog.list() if item.get("source") != "reference"
                and (item.get("source") == "recipe" or not (item.get("brand") or item.get("venue")))],
                text + " " + (pending_name or ""), 60) if self.sources.catalog else [],
            "products": products.relevant(text) if products else [],
            "memory": self.memory.context(text, today, fact_budget=24000),
            "accuracy_mode": self.store.get_state("accuracy_mode", "balanced"),
        }
        if "recent_days" in optional:
            context["recent_days"] = [{"day": day, "totals": row["totals"], "complete": row["complete"]}
                                      for offset in range(7)
                                      if (day := (today - timedelta(days=offset)).isoformat())
                                      and (row := self.store.day_summary(day))]
        if "weight_trend" in optional:
            context["weight_trend"] = daily_weights(self.store.weights(limit=90))[-28:]
        if "activity_today" in optional:
            context["activity_today"] = self.store.activities(today.isoformat())
        if "reminder_settings" in optional:
            context["reminder_settings"] = self.store.get_state("reminder_settings", {})
        if "weekly_budget" in optional:
            context["weekly_budget"] = current_weekly_budget(self.store, today.isoformat())
        return context

    @staticmethod
    def pending_inputs(pending: dict) -> list[str]:
        return pending.get("input_events") or ([pending["event_key"]] if pending.get("event_key") else [])

    def queue_pending(self, pending: dict | None):
        if not pending or not pending.get("token"):
            return
        queue = self.store.get_state("pending_queue", [])
        if not any(item.get("token") == pending.get("token") for item in queue):
            self.store.set_state("pending_queue", [*queue, pending])

    def advance_pending(self):
        queue = self.store.get_state("pending_queue", [])
        self.store.delete_state("pending")
        if queue:
            self.store.set_state("pending", queue.pop(0))
        self.store.set_state("pending_queue", queue)

    def pending_result(self) -> dict | None:
        pending = self.store.get_state("pending")
        if not pending:
            return None
        action = Action.model_validate(pending.get("action", {"intent": "clarify"}))
        if action.intent == "meal_changes":
            from foodbot.meal_changes import preview
            return preview(pending)
        items = pending.get("items", [])
        text = pending.get("prompt") or action.clarification or "Уточни состав и примерную порцию."
        if pending.get("catalog_only"):
            photo = pending.get("catalog_photo", False)
            return {"text": catalog_card(items, photo=photo), "draft": pending["token"], "ready": True,
                    "can_half": False, "confirm_label": "Сохранить в базу" if photo else "Сохранить продукт"}
        if action.intent == "move_meal" and pending.get("ready"):
            from foodbot.meal_changes import move_title
            before = pending["before_meal"]
            text = f"{move_title(before, pending['day'])}\n{calculate(before['items'])['kcal']:.0f} ккал сохраняются"
            return {"text": text, "draft": pending["token"], "ready": True,
                    "can_half": False, "confirm_label": "Перенести"}
        recipe = action.intent == "create_recipe"
        recipe_and_meal = recipe and (action.fraction is not None or action.portion_g is not None)
        if pending.get("ready"):
            title = ("Сохранить рецепт и записать порцию" if recipe_and_meal else
                     "Сохранить рецепт (в рацион не запишется)" if recipe else "Проверь перед записью")
            rate = ""
            stated = recipe and _has_stated_recipe_rate({"items": items})
            if recipe and items:
                rate = "\n" + recipe_rate_text(items, action.yield_g, stated=stated)
                if action.yield_g:
                    rate += f"\nГотовый выход: {action.yield_g:g} г"
            if recipe_and_meal:
                items = self.recipe_portion(action, {"items": items, "yield_g": action.yield_g})
            text = title + "\n" + (action.recipe_name or action.description or "Приём пищи") + rate
            if not (recipe and items and stated and not action.yield_g and not recipe_and_meal):
                text += "\n" + "\n".join(f"• {item['name']} — {item['grams']:g} г" for item in items)
                text += self.draft_nutrition(action, items)
        if pending.get("estimate_warning"):
            text += "\n" + pending["estimate_warning"]
        return {"text": text, "draft": pending["token"], "ready": pending.get("ready", False),
                **({"can_half": False} if pending.get("label_change") or action.intent == "create_recipe" else {}),
                "confirm_label": "Сохранить и записать" if recipe_and_meal else "Сохранить рецепт" if recipe else
                    "Сохранить правку" if action.intent == "correct_meal" else (
                    "Записать оценку" if pending.get("estimate_warning") else "Записать")}

    def cancel_pending(self, token: str | None = None) -> dict:
        pending = self.store.get_state("pending")
        if not pending or token is not None and pending.get("token") != token:
            return {"text": "Этот черновик уже закрыт.", "quiet": True}
        keys = self.pending_inputs(pending)
        result = {"text": "Черновик закрыт.", "quiet": True, "completed_inputs": keys}
        with self.store.transaction():
            for key in keys:
                if self.store.food_input(key):
                    self.store.update_food_input(key, status="cancelled")
                self.store.set_state("result:" + key, result)
            self.store.set_state("cancelled:" + pending.get("token", "legacy"), pending)
            self.advance_pending()
        return result

    async def handle(self, text: str, event_key: str, today: date, *, reply_entry_id=None, reply_day: date | None = None, reply_dashboard: bool = False, image=None, force_confirmation=False, kind="text", require_food_confirmation=False, food_only=False, edit_draft=False, followup=False, should_commit=None, prior_input=None, include_draft_inputs=False, draft_image_count=0, commit_lock=None) -> dict:
        has_new_image = isinstance(image, bytes) or len(image or ()) > draft_image_count
        self.expire_pending(today)
        previous = self.store.get_state("result:" + event_key)
        if previous:
            return previous
        prepared = None
        declaration = catalog_declaration(text) if food_only else None
        catalog_photo = food_only and has_new_image and catalog_photo_request(text)
        current = self.store.get_state("pending") or {}
        if food_only and reply_entry_id and not has_new_image and not prior_input:
            if correction := corrected_portion(text):
                prepared = self._prepare_portion_correction(correction, None, reply_day or today, reply_entry_id)
        if (food_only and not any((has_new_image, current, prior_input, edit_draft, force_confirmation,
                                    self.store.get_state("transcription_meta:" + event_key, {}).get("numeric_uncertainty")))
                and (change := named_change(text))):
            name, old, new = change
            words = name.split()
            meals = [self.store.get_meal(reply_entry_id)] if reply_entry_id else self.store.meals((reply_day or today).isoformat())
            hits = [(meal, i) for meal in meals if meal and not meal.get("deleted")
                    for i in matching_label_items(words, meal["items"])]
            if len(hits) == 1:
                meal, idx = hits[0]
                if isclose(meal["items"][idx]["grams"], old, abs_tol=.01):
                    prepared = self._prepare_portion_correction((new, "г", name, None), None, today, meal["id"])
                else:
                    prepared = Action(intent="clarify", clarification="Исходный вес не совпал. Уточни блюдо и новую массу."), [], []
            elif hits:
                prepared = Action(intent="clarify", clarification="Нашёл несколько порций. Какой приём пищи исправить?"), [], []
        previous_draft = current if edit_draft else {}
        catalog_only = bool(catalog_photo or declaration or previous_draft.get("catalog_only"))
        try:
            if catalog_photo:
                from foodbot.label_correction import read_catalog_labels

                frames = image if isinstance(image, bytes) else image[draft_image_count:]
                with processing_trace.stage("llm"):
                    try:
                        photos = await read_catalog_labels(self.interpreter, text, frames)
                    except ValueError:
                        photos = []
                prepared = Action(intent="log_meal"), photos, []
            if not prepared:
                prepared = await self._prepare(declaration or text, event_key, today, image=image, catalog_only=catalog_only,
                    reply_entry_id=None if declaration else reply_entry_id,
                    reply_day=None if declaration else reply_day,
                    reply_dashboard=reply_dashboard and not declaration,
                    force_confirmation=force_confirmation, require_food_confirmation=require_food_confirmation,
                    food_only=food_only, edit_draft=edit_draft, followup=followup, prior_input=prior_input,
                    include_draft_inputs=include_draft_inputs, draft_image_count=draft_image_count)
            if prepared:
                processing_trace.note_action(prepared[0], prepared[1])
            async with (commit_lock if commit_lock is not None else nullcontext()):
                if should_commit is not None and not should_commit(prepared[0] if prepared else None):
                    return {"text": "Обработка отменена.", "quiet": True, "superseded": True}
                with self.store.transaction():
                    return self._commit_handle(text, event_key, today, reply_entry_id=reply_entry_id, image=image,
                        force_confirmation=force_confirmation, kind=kind, require_food_confirmation=require_food_confirmation,
                        food_only=food_only, edit_draft=edit_draft, followup=followup, prepared=prepared, catalog_only=catalog_only,
                        catalog_photo=catalog_photo)
        except Exception as error:
            if food_only or require_food_confirmation:
                self.store.record_food_input(event_key, today.isoformat(), kind, text=text)
                self.store.update_food_input(event_key, status="failed", metadata={"error_type": type(error).__name__})
            raise

    def _prepare_portion_correction(self, correction, pending, day, reply_entry_id):
        amount, unit, name, slot = correction
        words = re.findall(r"[а-яёa-z]+|\d+", name.casefold()) if name else []
        action = None
        if (pending and not slot and not words and unit == "г"
                and pending["action"]["intent"] == "log_recipe"):
            candidate = Action.model_validate(pending["action"])
            recipe = self.store.get_recipe(candidate.recipe_name or candidate.description)
            if recipe and (recipe.get("yield_g") or _has_stated_recipe_rate(recipe)):
                candidate = candidate.model_copy(update={"portion_g": amount, "fraction": None,
                    "portion_ml": None, "share_fraction": None, "draft_mode": "replace", "needs_confirmation": True})
                if not self.preflight(candidate):
                    return candidate, self.recipe_portion(candidate, recipe), []
        if pending and not slot and pending["action"]["intent"] in {"log_meal", "correct_meal"}:
            candidate = Action.model_validate(pending["action"])
            previous_items = pending["items"]
            matches = matching_label_items(words, previous_items)
            if len(matches) == 1 and not (candidate.recipe_name or candidate.remember_dish):
                action, index = candidate, matches[0]
                action.draft_mode = "replace"
        if action is None and (reply_entry_id or slot and words):
            meals = [self.store.get_meal(reply_entry_id)] if reply_entry_id else self.store.meals(day.isoformat())
            matches = [(meal, index) for meal in meals if meal and not meal.get("deleted")
                       and (not slot or re.search(rf"\b{slot.casefold()[:-1]}[ауе]?\b", meal["description"], re.I))
                       for index in matching_label_items(words, meal["items"])]
            if len(matches) > 1:
                return Action(intent="clarify", draft_mode="new", clarification_kind="other",
                              clarification="Нашёл несколько подходящих позиций. Укажи время или уточни название."), [], []
            if len(matches) == 1:
                (meal, index), = matches
                if not meal.get("recipe_id"):
                    previous_items = meal["items"]
                    action = Action(intent="correct_meal", day=meal["day"], description=meal["description"],
                                    target_entry_id=meal["id"], draft_mode="new")
        if action is None:
            return None
        items = list(previous_items)
        if (items[index].get("nutrition_evidence") or {}).get("nutrition_basis") == "serving":
            return Action(intent="clarify", draft_mode="replace", clarification_kind="other",
                          clarification="В меню указан КБЖУ за порцию. Укажи количество штук или порций."), [], []
        try:
            items[index] = corrected_item_portion(items[index], amount, unit)
        except ValueError:
            return None
        action.items = [Ingredient.model_validate({k: v for k, v in value.items() if k in Ingredient.model_fields})
                        for value in items]
        action.portion_g = action.portion_ml = action.fraction = action.share_fraction = None
        action.needs_confirmation = True
        return action, items, []

    async def _barcode_draft(self, code, correction):
        explicit = bool(correction and not correction[2] and not correction[3])
        amount, unit = correction[:2] if explicit else (None, None)
        products = getattr(self.sources.catalog, "products", None)
        if unit == "мл":
            base = {"barcode": code, "grams": amount, "volume_ml": amount, "portion_estimated": True}
        else:
            base = {"barcode": code, "grams": amount or 100, "portion_estimated": False}
        item = products.lookup(base) if products and amount else None
        if not item:
            lookup = getattr(self.sources, "barcode", None)
            if lookup is None:
                return None
            try:
                item = await asyncio.wait_for(lookup(code), timeout=3)
            except TimeoutError:
                return None
            if not item or item.get("preparation") == "prepared":
                return None
            amount = amount or item.get("package_grams")
            unit = unit or "г"
            if not amount or not 0 < amount <= 20000:
                return None
            item = {**item, "grams": amount, "portion_estimated": unit == "мл"}
            item["brand"] = item.get("brand") or str(item.get("brands") or "").split(",")[0].strip()
            if unit == "мл":
                if item.get("package_volume_ml") and item.get("package_grams"):
                    item.update(grams=amount * item["package_grams"] / item["package_volume_ml"],
                                portion_estimated=False)
                item["volume_ml"] = amount
        if unit == "мл" and item.get("portion_estimated"):
            item["assumptions"] = [*item.get("assumptions", []), "Масса напитка оценена по объёму: около 1 г/мл."]
        try:
            item, = validate_items([item])
            ingredient = Ingredient.model_validate({key: value for key, value in item.items() if key in Ingredient.model_fields})
        except ValueError:
            return None
        return (Action(intent="log_meal", description=item["name"], items=[ingredient],
                       needs_confirmation=True, draft_mode="new"), [item], [])

    def _commit_handle(self, text: str, event_key: str, today: date, *, reply_entry_id=None, image=None, force_confirmation=False, kind="text", require_food_confirmation=False, food_only=False, edit_draft=False, followup=False, prepared=None, catalog_only=False, catalog_photo=False) -> dict:
        self.expire_pending(today)
        before = deepcopy(self.store.get_state("pending"))
        if food_only or require_food_confirmation:
            self.store.record_food_input(event_key, today.isoformat(), kind, text=text)
        if catalog_only and prepared is not None:
            action, items, _ = prepared
            products = getattr(self.sources.catalog, "products", None)
            valid = (action.intent == "log_meal" and not action.remember_dish and products and items
                     and all(products.can_remember(item) for item in items))
            if not catalog_photo:
                valid = valid and len(items) == 1
            if not valid:
                result = {"text": ("Для базы нужны читаемые название, калории и БЖУ каждого товара. "
                                   "Пришли этикетки и лицевую сторону упаковок крупнее." if catalog_photo else
                                   "Для каталога нужны один продукт, марка или штрихкод и калорийность с этикетки.")}
                self.store.update_food_input(event_key, status="failed")
                self.store.set_state("result:" + event_key, result)
                return result
            token = uuid4().hex[:12]
            self.store.set_state("pending", {"catalog_only": True, "catalog_photo": catalog_photo, "token": token, "text": text,
                "action": action.model_dump(exclude_none=True), "items": items, "ready": True})
            self.store.set_state("plan:" + event_key, action.model_dump(exclude_none=True))
            result = self.pending_result()
        else:
            result = self._handle(text, event_key, today, reply_entry_id=reply_entry_id, image=image,
                                  force_confirmation=force_confirmation, require_food_confirmation=require_food_confirmation,
                                  food_only=food_only, edit_draft=edit_draft, prepared=prepared)
        pending = self.store.get_state("pending")
        if food_only and result.get("draft") and pending and pending.get("token") == result["draft"] and (not before or before.get("token") != pending["token"]):
            action = Action.model_validate(pending["action"])
            append = action.draft_mode == "append"
            replace = action.draft_mode == "replace" or (
                action.draft_mode is None and (edit_draft or bool(
                    before and not before.get("ready")
                    and (before.get("created_day") or before.get("day")) == today.isoformat()
                ))
            )
            if before and before.get("ready") and (
                action.intent != before.get("action", {}).get("intent") or
                action.target_entry_id != before.get("action", {}).get("target_entry_id")
            ):
                replace = False
            if before and (catalog_only or before.get("catalog_only")):
                append = False
                replace = bool(edit_draft and catalog_only and before.get("catalog_only"))
            keys = [event_key]
            old_action = Action.model_validate(before.get("action", {"intent": "clarify"})) if before and before.get("ready") else None
            merged_facts = {fact.key: fact for fact in [*(old_action.facts if old_action else []), *action.facts]}
            memory_compatible = not (old_action and old_action.remember_dish and action.remember_dish and
                                     old_action.remember_dish != action.remember_dish) and len(merged_facts) <= 20
            if before and append and not replace and memory_compatible and before.get("day") == pending.get("day", today.isoformat()) and before.get("ready") and pending.get("ready") and len(before.get("items", [])) + len(pending.get("items", [])) <= 50 and action.intent == before.get("action", {}).get("intent") == "log_meal":
                pending["items"] = [*before["items"], *pending["items"]]
                action.items = [*old_action.items, *action.items]
                action.facts = list(merged_facts.values())
                if old_action.remember_dish:
                    action.remember_dish = old_action.remember_dish.model_copy(deep=True)
                    pending["remembered_items"] = deepcopy(before.get("remembered_items", []))
                action.description = ", ".join(item["name"] for item in pending["items"])[:500]
                pending["action"] = action.model_dump(exclude_none=True)
                pending["text"] = before.get("text", "") + "\n" + text
                keys = [*self.pending_inputs(before), event_key]
                replace = True
            if before and replace:
                keys = list(dict.fromkeys([*self.pending_inputs(before), *keys]))
                if not append and before.get("items") and pending.get("items") and not pending.get("before_meal"):
                    pending["before_draft"] = {"items": before["items"], "totals": calculate(before["items"])}
                if followup:
                    pending["text"] = (before.get("text", "") + "\n" + text)[-28000:]
                if action.day is None and before.get("day"):
                    pending["day"] = before["day"]
            elif before:
                self.queue_pending(before)
            pending.update(input_events=keys, event_key=event_key, day=pending.get("day", today.isoformat()), prompt=result["text"])
            self.store.set_state("pending", pending)
            result = self.pending_result()
            pending["prompt"] = result["text"]
            self.store.set_state("pending", pending)
            for key in keys:
                if self.store.food_input(key):
                    self.store.update_food_input(key, status="draft")
                self.store.set_state("result:" + key, result)
        if result.get("lookup_only"):
            self.store.update_food_input(event_key, status="logged", metadata={"lookup_only": True})
        if result.get("meal_id") and self.store.food_input(event_key):
            self.store.update_food_input(event_key, status="logged", meal_id=result["meal_id"])
        if not result.get("draft") and self.store.food_input(event_key) and not result.get("label_error"):
            self.store.update_food_input(event_key, status="logged")
        if pending and "created_day" not in pending:
            self.store.set_state("pending", {**pending, "created_day": today.isoformat()})
        if text:
            self.memory.record(event_key, "user", text, today.isoformat(), kind=kind)
        self.memory.record(event_key, "assistant", result["text"], today.isoformat(), kind="response")
        return result

    def expire_pending(self, today: date):
        expired_tokens, completed_inputs = [], []
        with self.store.transaction():
            cooking = self.store.get_state("cooking:v1")
            if cooking and cooking.get("created_day", today.isoformat()) < today.isoformat():
                self.store.delete_state("cooking:v1")
            elif cooking and not cooking.get("created_day"):
                self.store.set_state("cooking:v1", {**cooking, "created_day": today.isoformat()})
            pending = self.store.get_state("pending")
            queue = self.store.get_state("pending_queue", [])
            retained = []
            for draft in ([pending] if pending else []) + queue:
                created = draft.get("created_day") or draft.get("day")
                if created and created < today.isoformat() and (not draft.get("ready") or not draft.get("input_events")):
                    token = str(draft.get("token", created))
                    expired_tokens.append(token)
                    keys = self.pending_inputs(draft)
                    completed_inputs.extend(keys)
                    result = {"text": "Вчерашнее уточнение закрыто.", "quiet": True, "completed_inputs": keys}
                    self.store.set_state("cancelled:" + token, draft)
                    self.store.set_state("pending_archived:" + token, draft)
                    for key in keys:
                        if self.store.food_input(key):
                            self.store.update_food_input(key, status="cancelled")
                        self.store.set_state("result:" + key, result)
                else:
                    retained.append({**draft, "created_day": created or today.isoformat()})
            self.store.delete_state("pending")
            if retained:
                self.store.set_state("pending", retained[0])
            self.store.set_state("pending_queue", retained[1:])
        return {"expired_tokens": expired_tokens, "completed_inputs": completed_inputs}

    def _recover_recipe(self, pending, action):
        before = pending.get("before_meal") or {}
        dish = action.remember_dish
        if (action.intent != "correct_meal" or not dish or dish.items or dish.per100.kcal
                or pending.get("remembered_items") or len(action.items) != 1 or len(before.get("items", [])) != 1
                or before.get("id") != action.target_entry_id or not before.get("recipe_id")
                or before != self.store.get_meal(action.target_entry_id)
                or any((action.fraction, action.share_fraction, action.portion_g, action.portion_ml, action.facts))):
            return False
        item = action.items[0]
        recipe = self.store.get_recipe(before["recipe_id"])
        if (not recipe or not item.per100 or not item.per100.kcal or not _old_item(item, before)
                or not _recipe_matches_words(recipe, _recipe_words(dish.name))
                or not _stated_rate_matches(pending.get("text", ""), item)):
            return False
        dish.name = recipe["name"]
        dish.per100 = item.per100.model_copy()
        validate_energy(dish.per100.model_dump(), dish.alcohol_g_per100 or 0)
        return True

    async def _prepare(self, text, event_key, today, *, reply_entry_id=None, image=None,
                       force_confirmation=False, require_food_confirmation=False, food_only=False, edit_draft=False,
                       reply_day=None, reply_dashboard=False, proposed_action=None, followup=False, catalog_only=False,
                       prior_input=None, include_draft_inputs=False, draft_image_count=0):
        has_new_image = isinstance(image, bytes) or len(image or ()) > draft_image_count
        pending = self.store.get_state("pending") if proposed_action is None else None
        if self.store.get_state("confirmation_event:" + event_key) or (
            confirms_draft(text, pending) and pending and pending.get("ready")):
            return None
        saved = self.store.get_state("plan:" + event_key)
        if pending and not any((image, saved, reply_entry_id, reply_dashboard, force_confirmation, catalog_only)):
            correction = corrected_portion(text)
            if correction and correction[1] == "г" and not any(correction[2:]):
                candidate = Action.model_validate(pending["action"])
                if self._recover_recipe(pending, candidate):
                    dish = candidate.remember_dish
                    serving = _recipe_rate_item(dish, grams=correction[0])
                    candidate.items = [Ingredient.model_validate({k: v for k, v in serving.items()
                                                                  if k in Ingredient.model_fields})]
                    candidate.draft_mode = "replace"
                    candidate.needs_confirmation = True
                    return candidate, [serving], [_recipe_rate_item(dish)]
        codes = None
        images = (image,) if isinstance(image, bytes) else (image or ())
        if (food_only and len(images) == 1 and not draft_image_count and not pending
                and not any((saved, proposed_action, catalog_only, edit_draft, followup,
                             reply_entry_id, reply_dashboard, prior_input))):
            correction = corrected_portion(text)
            if not text.strip() or (correction and not correction[2] and not correction[3]):
                codes = await asyncio.to_thread(photo_barcodes, images)
                if len(codes) == 1:
                    result = await self._barcode_draft(codes[0], correction)
                    if result:
                        return result
        transcript = self.store.get_state("transcription_meta:" + event_key, {}) if food_only else {}
        if not any((image, saved, proposed_action, force_confirmation, catalog_only, pending, reply_entry_id,
                    reply_dashboard, edit_draft, followup, prior_input, transcript.get("numeric_uncertainty"))):
            if re.fullmatch(r"\s*\d{2,3}(?:[.,]\d{1,2})?\s*", text):
                weight = float(text.strip().replace(",", "."))
                if 40 <= weight <= 180:
                    return Action(intent="log_weight", weight_kg=weight), [], []
        editing_entry = None
        if food_only and reply_entry_id and (followup or is_followup(text)):
            entry = self.store.get_meal(reply_entry_id)
            if entry and not entry.get("deleted"):
                editing_entry = entry
                reply_day = date.fromisoformat(entry["day"])
        if food_only and pending and not editing_entry and (edit_draft or not pending.get("ready")):
            pending_action = pending.get("action", {})
            if pending_action.get("intent") == "correct_meal" and pending_action.get("target_entry_id"):
                entry = self.store.get_meal(pending_action["target_entry_id"])
                if entry and not entry.get("deleted"):
                    editing_entry = entry
                    reply_entry_id = entry["id"]
                    reply_day = date.fromisoformat(entry["day"])
        context = self.context(today, reply_entry_id, text, reply_day=reply_day,
                               reply_dashboard=reply_dashboard, food_only=food_only)
        draft_inputs = []
        if (include_draft_inputs and pending
                and (pending.get("created_day") or pending.get("day")) == today.isoformat()):
            entries = {}
            for key in self.pending_inputs(pending):
                if key != event_key and (entry := self.store.food_input(key)):
                    entries[entry["metadata"].get("edited_origin") or key] = entry
            draft_inputs = [{"kind": entry["kind"], "text": (
                "" if entry["kind"] == "photo" and entry["text"].startswith("Всё на фото уже съедено. Распознай ")
                else entry["text"])} for entry in entries.values()]
            context["draft_inputs"] = draft_inputs
        if images:
            from foodbot.photo_tools import calibration, hints
            if stats := calibration(self.store):
                context["photo_calibration"] = stats
            context["tableware"] = self.store.get_state("tableware:v1", {})
            context["portion_examples"] = hints(self.store)
        if draft_image_count:
            context["draft_image_count"] = draft_image_count
        if codes is not None:
            context["photo_barcodes"] = codes
        if food_only:
            context.update(input_mode="food_log", edit_draft=edit_draft)
            context["meal_examples"] = self.store.meal_examples(
                "\n".join([text, *(entry["text"] for entry in draft_inputs)]), today)
            if prior_input:
                context["unresolved_input"] = prior_input
            if transcript.get("audio_gaps"):
                context["audio_gaps"] = transcript["audio_gaps"][:3]
            if transcript.get("numeric_uncertainty"):
                context["numeric_transcription_uncertainty"] = True
                if transcript.get("numeric_conflicts"):
                    context["numeric_conflicts"] = transcript["numeric_conflicts"]
        if catalog_only:
            context["pending"] = None
        if processing_trace.active():
            processing_trace.note_context(len(json.dumps(context, ensure_ascii=False, separators=(",", ":"))),
                                          context.get("products", []))
        action = proposed_action or (Action.model_validate(saved) if saved else None)
        if action is None:
            action = await self.interpreter.interpret(text, context, image)
        if catalog_only:
            if action.intent != "log_meal" or action.remember_dish or len(action.items) != 1:
                return action, [], []
            pending = None
            editing_entry = None
        correcting_child = pending and action.intent in {"correct_meal", "delete_meal", "move_meal"} and any(
            child["action"].get("target_entry_id") == action.target_entry_id
            for child in pending.get("changes", []) if action.target_entry_id)
        if pending and pending.get("action", {}).get("intent") == "meal_changes" and (edit_draft or not pending.get("ready") or correcting_child) and action.intent != "meal_changes" and action.draft_mode != "new":
            candidates = [i for i, child in enumerate(pending["changes"]) if not child.get("ready")]
            if action.target_entry_id:
                matching = [i for i, child in enumerate(pending["changes"])
                            if child["action"].get("target_entry_id") == action.target_entry_id]
                if matching:
                    candidates = matching
            if len(candidates) != 1 or action.intent not in {"log_meal", "log_recipe", "correct_meal", "delete_meal", "move_meal", "clarify"}:
                raise ValueError("Уточни, какое из изменений поправить. Остальные изменения сохранены в черновике.")
            from foodbot.llm import MealChange
            changes = [MealChange.model_validate({key: value for key, value in child["action"].items()
                       if key in MealChange.model_fields}) for child in pending["changes"]]
            changes[candidates[0]] = MealChange.model_validate({key: value for key, value in action.model_dump().items()
                                                               if key in MealChange.model_fields})
            action = Action(intent="meal_changes", changes=changes, draft_mode="replace")
        if action.intent == "meal_changes":
            semaphore = asyncio.Semaphore(3)
            async def prepare_change(index, change):
                async with semaphore:
                    child = Action.model_validate({**change.model_dump(exclude_none=True, exclude={"source_text"}),
                                                   "needs_confirmation": True})
                    source = change.source_text
                    quoted = bool(source and source in text)
                    return await self._prepare(
                        source if quoted else change.description, f"{event_key}:op:{index}", today,
                        require_food_confirmation=True, food_only=True, proposed_action=child,
                        reply_day=reply_day, reply_dashboard=reply_dashboard)
            prepared_changes = await asyncio.gather(*(prepare_change(index, change)
                                                      for index, change in enumerate(action.changes)))
            return action, [], prepared_changes
        if action.intent == "move_meal":
            if not action.day:
                return Action(intent="clarify", clarification="На какую дату перенести запись?"), [], []
            destination = action.local_day(today)
            entry = self.store.get_meal(action.target_entry_id) if action.target_entry_id else None
            if entry and action.source_day and entry["day"] != action.source_day:
                entry = None
            if not entry or entry["deleted"]:
                return Action(intent="clarify", clarification="Какую запись перенести? Назови блюдо и исходную дату."), [], []
            if entry["day"] == destination:
                return Action(intent="clarify", clarification="Запись уже на указанной дате. Уточни, куда её перенести."), [], []
            return Action(intent="move_meal", day=destination, source_day=entry["day"], target_entry_id=entry["id"],
                          description=entry["description"], needs_confirmation=True, draft_mode=action.draft_mode), [], []
        if reply_dashboard and not action.day:
            action.day = context["selected_day"]
        if action.intent in {"correct_meal", "delete_meal"}:
            visible = context["today_meals"] if reply_dashboard else [*context["today_meals"], *context["recent_meals"]]
            allowed = {meal["id"]: meal for meal in visible if not meal.get("deleted")}
            reply_entry = context["reply_entry"]
            if reply_entry_id and not reply_dashboard and reply_entry and not reply_entry.get("deleted"):
                allowed[reply_entry_id] = reply_entry
                action.target_entry_id = reply_entry_id
            if target := allowed.get(action.target_entry_id):
                action.day = target["day"]
                action.needs_confirmation |= reply_dashboard
            else:
                action = Action(intent="clarify", clarification="Какую запись исправить? Назови блюдо и приём пищи из выбранного дня.")
        if action.intent == "create_recipe" and not action.clarification and (dish := action.remember_dish):
            action.recipe_name = action.recipe_name or dish.name
            action.yield_g = action.yield_g or dish.cooked_yield_g
            action.remember_dish = None
            action.needs_confirmation = True
            if not action.items and not dish.items:
                item = _recipe_rate_item(dish, grams=action.yield_g, name=action.recipe_name)
                action.items = [Ingredient.model_validate({k: v for k, v in item.items() if k in Ingredient.model_fields})]
                return action, [item], []
            if not action.items:
                action.items = dish.items
        if action.intent not in {"log_meal", "correct_meal", "create_recipe", "preferences"}:
            action.facts = []
            action.remember_dish = None
        if action.facts or action.remember_dish:
            action.needs_confirmation = True
        if force_confirmation or (has_new_image and (action.intent in {"log_weight", "log_activity"} or
                                  any(not item.user_label for item in action.items))):
            action.needs_confirmation = True
        if action.remember_dish and not action.items and action.intent == "log_meal":
            action.items = [item.model_copy(deep=True) for item in action.remember_dish.items]
        original = self.store.get_meal(action.target_entry_id) if action.intent == "correct_meal" and action.target_entry_id else None
        if food_only and action.intent == "log_recipe" and action.recipe_name:
            if recipe := self._personal_recipe(action.recipe_name):
                action.recipe_name = recipe["name"]
        if (action.intent in {"log_meal", "correct_meal"} and not action.remember_dish
                and (action.portion_g is not None or action.fraction is not None)):
            recipe = self.store.get_recipe(action.recipe_name) if action.recipe_name else None
            if not recipe and action.intent == "correct_meal" and not action.recipe_name and action.target_entry_id:
                original = self.store.get_meal(action.target_entry_id)
                if original and original.get("recipe_id"):
                    recipe = self.store.get_recipe(original["recipe_id"])
            known_composition = recipe and self._same_recipe_composition(action.items, recipe["items"])
            if known_composition:
                action.recipe_name = recipe["name"]
                action.yield_g = None
            recipe_action = action.model_copy(update={"intent": "log_recipe"}, deep=True)
            if known_composition and not self.preflight(recipe_action):
                if action.intent == "log_meal":
                    action.intent = "log_recipe"
                else:
                    action.items = [Ingredient.model_validate({key: value for key, value in item.items()
                                    if key in Ingredient.model_fields})
                                    for item in self.recipe_portion(recipe_action, recipe)]
                    action.fraction = action.portion_g = action.portion_ml = action.share_fraction = None
        dish = action.remember_dish
        explicit_full = None
        dish_serving = None
        if dish and action.intent in {"log_meal", "correct_meal"}:
            alias = dish.name
            linked = self.store.get_recipe(original["recipe_id"]) if original and original.get("recipe_id") else None
            existing = self._personal_recipe(alias, short_name=True)
            if not existing and linked and _recipe_matches_words(linked, _recipe_words(alias)):
                existing = self.store.get_recipe(linked["name"]) or linked
            if not existing:
                matches = [recipe for recipe in self.store.recipes()
                           if _recipe_matches_words(recipe, _recipe_words(alias))]
                if len(matches) > 1:
                    return Action(intent="clarify", clarification="Какой рецепт исправить: " + " или ".join(
                        recipe["name"][:60] for recipe in matches[:3]) + "?"), [], []
                existing = matches[0] if matches else None
            if existing:
                dish.name = existing["name"]
            dish_serving = _recipe_item_match(action.items, dish.name, alias)
            if not dish.items:
                explicit_full = _recipe_rate_item(dish)
                if action.fraction is not None and dish.cooked_yield_g is None:
                    return Action(intent="clarify", clarification="Сколько граммов ты съел? Для доли нужен вес всего блюда."), [], []
                if not dish_serving and action.items:
                    return Action(intent="clarify", clarification="Какая из порций относится к обновлённому рецепту?"), [], []
                old = (original or {}).get("items", [])
                grams = (action.portion_g or (dish.cooked_yield_g if action.fraction is not None else None)
                         or (dish_serving.grams if dish_serving else None) or (old[0]["grams"] if len(old) == 1 and
                         _recipe_matches_words({"name": old[0]["name"]}, _recipe_words(dish.name)) else None))
                if grams is None:
                    return Action(intent="clarify", clarification="Укажи массу съеденной порции готового блюда.",
                                  clarification_kind="portion"), [], []
                if dish.cooked_yield_g is not None and grams > dish.cooked_yield_g:
                    raise ValueError("Вес порции больше выхода всего блюда.")
                rate_item = _recipe_rate_item(dish, grams=grams)
                if dish_serving:
                    serving = dish_serving.model_copy(update={
                        "name": dish.name, "grams": grams, "per100": dish.per100, "state": "cooked",
                        "portion_estimated": action.portion_g is None and dish_serving.portion_estimated,
                        "grams_min": dish_serving.grams_min if grams == dish_serving.grams else None,
                        "grams_max": dish_serving.grams_max if grams == dish_serving.grams else None,
                    })
                    action.items = [serving if item is dish_serving else item for item in action.items]
                else:
                    serving = Ingredient.model_validate({k: v for k, v in rate_item.items() if k in Ingredient.model_fields})
                    action.items = [serving]
                dish_serving = serving
                action.portion_g = None
        has_fraction = action.fraction is not None or action.share_fraction is not None
        if action.portion_g is not None or action.portion_ml is not None:
            for ingredient in [*action.items, *(action.remember_dish.items if action.remember_dish else [])]:
                ingredient.portion_estimated = False
        action = self._normalise_action(action, food_only, require_food_confirmation)
        semaphore = asyncio.Semaphore(3)
        resolved_cache = {}
        def identity_for(item):
            import json
            omitted = {"assumptions"}
            if not any(item.get(key) for key in ("brand", "venue", "lookup_query")):
                omitted.update({"grams", "grams_min", "grams_max"})
            if not item.get("user_label"):
                omitted.add("per100")
            return json.dumps({k: v for k, v in item.items() if k not in omitted}, ensure_ascii=False, sort_keys=True)
        meal_ingredients = action.items
        remembered_ingredients = (action.remember_dish.items
                                  if action.remember_dish and explicit_full is None else [])
        retained_corrections = {}
        if action.intent == "correct_meal" and action.target_entry_id:
            for ingredient in meal_ingredients:
                if ingredient.user_label:
                    continue
                item = ingredient.model_dump(exclude_none=True)
                matches = [old for old in (original or {}).get("items", [])
                           if all(old.get(key) == item.get(key) for key in ("name", "brand", "venue", "barcode"))
                           and old.get("state", "unknown") == item.get("state", "unknown")
                           and old.get("per100") == item.get("per100")]
                if len(matches) == 1:
                    old = matches[0]
                    retained = deepcopy(old)
                    for key in ("grams", "grams_min", "grams_max"):
                        if key in item:
                            retained[key] = item[key]
                        elif key != "grams" and item["grams"] != old["grams"]:
                            retained.pop(key, None)
                    if item.get("volume_ml") is not None:
                        retained["volume_ml"] = item["volume_ml"]
                    elif item["grams"] != old["grams"]:
                        retained.pop("volume_ml", None)
                    if item.get("assumptions"):
                        retained["assumptions"] = item["assumptions"]
                    if item["grams"] != old["grams"]:
                        retained["portion_estimated"] = ingredient.portion_estimated
                        retained.pop("unit_count", None)
                        retained.pop("unit_weight_evidence", None)
                        retained.pop("portion_refined", None)
                    if ingredient.unit_count is not None:
                        retained["unit_count"] = ingredient.unit_count
                    retained_corrections[id(ingredient)] = retained
        stated_results = {}
        if dish_serving is not None:
            retained_corrections.pop(id(dish_serving), None)
            if explicit_full is not None:
                stated_results[id(dish_serving)] = {**dish_serving.model_dump(exclude_none=True), **explicit_full,
                    "grams": dish_serving.grams, "portion_estimated": dish_serving.portion_estimated}
        for ingredient in [*remembered_ingredients, *meal_ingredients]:
            if id(ingredient) in stated_results or ingredient is dish_serving:
                continue
            try:
                stated = declared_label(ingredient)
            except ValueError as error:
                raise _invalid_model_response("items.label_macros: " + str(error),
                                              "Не удалось согласовать единицы порции и калорийности.") from error
            if stated is not None:
                if (action.intent == "log_meal" and ingredient.remember_recipe_rate
                        and stated["source"] == "label" and ingredient.label_basis_unit == "g"):
                    stated.update(source="recipe", source_ref=RECIPE_RATE_SOURCE, state="cooked")
                    stated["nutrition_evidence"]["kind"] = "recipe_declaration"
                stated["nutrition_evidence"]["verified_at"] = datetime.now(UTC).isoformat()
                stated_results[id(ingredient)] = stated
                continue
            if (action.intent == "correct_meal" and ingredient in meal_ingredients and ingredient.per100 is not None
                    and (ingredient.user_label or (len(meal_ingredients) == 1 and _stated_rate_matches(text, ingredient)))):
                raw = ingredient.model_dump(exclude_none=True)
                validate_energy(raw["per100"], ingredient.alcohol_g_per100 or 0)
                retained_corrections.pop(id(ingredient), None)
                stated_results[id(ingredient)] = {**raw, "source": "label", "source_ref": "Этикетка пользователя",
                    "nutrition_evidence": {"kind": "label", "nutrition_basis": "per100g", "variant_exact": True}}
                continue
            if (food_only and not catalog_only and not action.remember_dish and action.intent == "log_meal"
                    and id(ingredient) not in stated_results and not any(
                        (ingredient.brand, ingredient.venue, ingredient.barcode, ingredient.user_label))):
                recipe = self._personal_recipe(ingredient.name)
                if recipe and (_has_stated_recipe_rate(recipe) or recipe.get("yield_g")):
                    raw = ingredient.model_dump(exclude_none=True)
                    probe = Action(intent="log_recipe", portion_g=ingredient.grams, recipe_name=recipe["name"])
                    if not self.preflight(probe):
                        saved_items = self.recipe_portion(probe, recipe)
                        totals = calculate(saved_items)
                        if all(totals[key] is not None for key in ("kcal", "protein", "fat", "carbs")):
                            ratio = 100 / ingredient.grams
                            alcohol = sum(i["grams"] * (i.get("alcohol_g_per100") or 0) for i in saved_items) / ingredient.grams
                            per100 = (saved_items[0]["per100"] if _has_stated_recipe_rate(recipe) else
                                      {key: round(totals[key] * ratio, 8) for key in ("kcal", "protein", "fat", "carbs")})
                            try:
                                validate_energy(per100, alcohol)
                            except ValueError:
                                continue
                            stated_results[id(ingredient)] = {
                                **raw, "name": recipe["name"], "per100": per100, "state": "cooked",
                                "alcohol_g_per100": alcohol, "source": "recipe", "source_ref": f"recipe:{recipe['id']}",
                                "assumptions": [], "nutrition_evidence": {"kind": "recipe"},
                            }
        products = getattr(self.sources.catalog, "products", None)
        stored_nutrition = {}
        if products and not catalog_only:
            for ingredient in meal_ingredients:
                if id(ingredient) in stated_results or id(ingredient) in retained_corrections:
                    continue
                saved_product = products.lookup(ingredient.model_dump(exclude_none=True))
                if saved_product is not None:
                    processing_trace.note_source(ingredient.name, "product_memory", "hit")
                    if self.research and needs_weight(ingredient.model_dump(exclude_none=True), saved_product):
                        stored_nutrition[id(ingredient)] = saved_product
                    else:
                        retained_corrections[id(ingredient)] = saved_product
        candidates = {}
        supplement = set()
        for ingredient in [*meal_ingredients, *remembered_ingredients]:
            if id(ingredient) in retained_corrections or ingredient is dish_serving:
                continue
            item = ingredient.model_dump(exclude_none=True)
            stated = stated_results.get(id(ingredient))
            proof = (stated or {}).get("nutrition_evidence", {})
            if (proof.get("unknown_macros") and not catalog_only and not item.get("volume_ml")
                    and not proof.get("estimated_basis") and (item.get("brand") or item.get("barcode"))):
                clean = {k: v for k, v in item.items() if not k.startswith("label_") and k not in ("per100", "user_label")}
                exact = getattr(products, "lookup_exact", None)
                match = exact(clean) if callable(exact) and not item.get("barcode") else None
                updated = complete_label(stated, match)
                if updated is not stated:
                    stated_results[id(ingredient)] = updated
                elif getattr(self.sources, "client", None) is not None:
                    supplement.add(identity_for(item))
                    candidates.setdefault(identity_for(item), (ingredient, {**clean, "assumptions": []}))
                continue
            if stated and not (
                self.research and not catalog_only and stated.get("source_ref") == "Этикетка пользователя"
                and item.get("unit_count") and needs_weight(item, stated)
            ):
                continue
            lookup_item = {**item, "assumptions": []}
            candidates.setdefault(identity_for(item), (ingredient, lookup_item))

        base_results = {key: {**item, "source": "estimate", "needs_confirmation": True,
                             "assumptions": ["Каталоги не ответили вовремя."]}
                        for key, (_, item) in candidates.items()}

        async def initial_lookup(key, ingredient, item):
            cached = stated_results.get(id(ingredient)) or stored_nutrition.get(id(ingredient))
            if cached and key not in supplement:
                base_results[key] = cached
                return
            async with semaphore:
                try:
                    base_results[key] = await self.sources.resolve(item)
                except (ValueError, ProviderError):
                    if item.get("user_label"):
                        raise
                    base_results[key] = {**item, "per100": None, "source": "estimate"}

        if candidates:
            try:
                with processing_trace.stage("sources"):
                    async with asyncio.timeout(SOURCE_BUDGET_SECONDS):
                        await asyncio.gather(*(initial_lookup(key, *args) for key, args in candidates.items()))
            except TimeoutError:
                pass
        research_items = {}
        for key, (ingredient, item) in candidates.items():
            base = base_results[key]
            identity_fields = ("brand", "barcode", "venue", "lookup_query")
            identity = {field: base.get(field) or item[field] for field in identity_fields
                        if base.get(field) or item.get(field)}
            candidate = {**item, **identity}
            need_weight = needs_weight(candidate, base)
            need_nutrition = (not base.get("per100") or base.get("source") == "estimate") and id(ingredient) not in stated_results
            if key in supplement:
                need_weight = False
                need_nutrition = complete_label(stated_results[id(ingredient)], base) is stated_results[id(ingredient)]
            if need_weight or need_nutrition and identity:
                research_items[key] = {**candidate, "need_nutrition": need_nutrition,
                                       "need_weight": need_weight}
                if not need_nutrition:
                    research_items[key].update(per100=base.get("per100"), source=base.get("source"),
                                               source_ref=base.get("source_ref"),
                                               nutrition_evidence=base.get("nutrition_evidence") or {})

        researched = {}
        batch_resolver = getattr(self.research, "resolve_many", None)
        if self.research and research_items:
            if products is not None:
                context = {**context, "menu_urls": products.recent_venues()}
                for item in research_items.values():
                    if (venue := item.get("venue")) and (menu := products.menu_url(venue)):
                        item["menu_url"] = menu
            try:
                with processing_trace.stage("web"):
                    async with asyncio.timeout(RESEARCH_BUDGET_SECONDS):
                        if callable(batch_resolver):
                            values = await batch_resolver(list(research_items.values()), text, context=context)
                        else:
                            values = await asyncio.gather(*(self.research.resolve(i, text, context=context)
                                                            for i in research_items.values()))
                if isinstance(values, list) and len(values) == len(research_items):
                    researched = {key: value for key, value in zip(research_items, values, strict=True)
                                  if isinstance(value, dict)}
            except (TimeoutError, ProviderError, ValueError):
                pass

        def with_verified_weight(value, web):
            if web and web.get("portion_refined") and web.get("unit_weight_evidence"):
                return {**value, **{field: web[field] for field in
                    ("grams", "grams_min", "grams_max", "portion_refined", "unit_weight_evidence",
                     "portion_estimated", "assumptions") if field in web}}
            return value

        async def resolve(ingredient):
            if id(ingredient) in retained_corrections:
                return deepcopy(retained_corrections[id(ingredient)])
            item = ingredient.model_dump(exclude_none=True)
            identity = identity_for(item)
            web = researched.get(identity)
            if stated := stated_results.get(id(ingredient)):
                if identity in supplement:
                    return complete_label(complete_label(stated, base_results.get(identity)), web)
                return with_verified_weight(stated, web)
            async def lookup(item):
                async with semaphore:
                    value = base_results[identity]
                    if web is not None:
                        if value.get("source") == "estimate" and web.get("per100") and not web.get("clarification"):
                            value = web
                        else:
                            value = with_verified_weight(value, web)
                    if value.get("clarification") or not value.get("per100"):
                        if id(ingredient) in stored_nutrition:
                            return {**item, **value}
                        from foodbot.llm import Macros
                        estimate = item.get("per100")
                        if estimate is not None:
                            try:
                                validate_energy(estimate, item.get("alcohol_g_per100") or 0)
                                if sum(estimate[key] for key in ("protein", "fat", "carbs")) > 105:
                                    raise ValueError("БЖУ превышают массу")
                            except ValueError:
                                estimate = None
                        estimator = getattr(self.interpreter, "estimate_nutrition", None)
                        if estimate is None and estimator:
                            try:
                                estimate = await estimator(item, context=context)
                            except TimeoutError:
                                estimate = None
                        if estimate is None:
                            if food_only and item.get("product_category"):
                                raise _invalid_model_response(
                                    "items.per100: источник и модель не вернули пищевую ценность",
                                    "Не удалось рассчитать пищевую ценность продукта.")
                            return {"clarification": f"Что это за продукт «{ingredient.name}»? Достаточно назвать вид блюда."}
                        estimate = Macros.model_validate(estimate).model_dump()
                        validate_energy(estimate, item.get("alcohol_g_per100") or 0)
                        value = {**item, "per100": estimate,
                                 "source": "estimate", "source_ref": "Оценка по типичному продукту; КБЖУ бренда не подтверждены",
                                 "needs_confirmation": True,
                                 "assumptions": [*item.get("assumptions", []),
                                     "Точная карточка продукта не найдена; КБЖУ оценены по типичному аналогу, порция приблизительная."]}
                    if (value.get("source") == "estimate"
                            and (value.get("nutrition_evidence") or {}).get("kind") != "grounding_unfetched"
                            and any(item.get(k) for k in ("brand", "barcode", "venue"))):
                        note = "Точная карточка продукта не найдена; КБЖУ оценены по типичному аналогу."
                        value = {**value, "needs_confirmation": True,
                                 "assumptions": list(dict.fromkeys([*value.get("assumptions", []), note]))}
                    return value
            if identity not in resolved_cache:
                resolved_cache[identity] = asyncio.create_task(lookup({**item, "assumptions": []}))
            value = deepcopy(await resolved_cache[identity])
            cached = stated_results.get(id(ingredient)) or stored_nutrition.get(id(ingredient))
            if cached:
                if value.get("unit_weight_evidence") and value.get("portion_refined"):
                    return {**cached, **{key: value[key] for key in
                            ("grams", "grams_min", "grams_max", "unit_weight_evidence") if key in value},
                            "nutrition_evidence": {**cached["nutrition_evidence"], "new_unit_weight": datetime.now(UTC).isoformat()},
                            "portion_estimated": value.get("portion_estimated", False),
                            "assumptions": value.get("assumptions", [])}
                return cached
            if value.get("clarification"):
                return value
            value.pop("clarification", None)
            menu_portion = published_portion(value)
            if not menu_portion:
                value["assumptions"] = list(dict.fromkeys([*item.get("assumptions", []), *value.get("assumptions", [])]))
            if (unit := value.get("unit_weight_evidence")) and value.get("portion_refined"):
                lower, upper = unit.get("grams_min"), unit.get("grams_max")
                mass = f"{lower:g}–{upper:g}" if lower is not None and upper is not None else f"{unit['grams']:g}"
                value["assumptions"] = [f"Масса одной штуки по источнику: {mass} г."]
            value["source_ref"] = value.get("source_ref") or "Оценка; проверяемая карточка продукта не найдена"
            refined = value.pop("portion_refined", False)
            if has_fraction and refined and not value.get("unit_weight_evidence"):
                value["assumptions"] = list(item.get("assumptions", []))
                refined = False
            if not refined and (value.get("nutrition_evidence") or {}).get("nutrition_basis") != "serving":
                for key in ("grams", "grams_min", "grams_max"):
                    value.pop(key, None)
                    if key in item and (not menu_portion or key == "grams"):
                        value[key] = item[key]
            if (value.get("user_label") or value.get("source") in {"reference", "off"}
                    or (value.get("nutrition_evidence") or {}).get("kind") == "energy_only"):
                value.setdefault("nutrition_evidence", {}).setdefault("verified_at", datetime.now(UTC).isoformat())
            return value
        remembered = [explicit_full] if explicit_full is not None else await asyncio.gather(
            *(resolve(item) for item in remembered_ingredients))
        if dish_serving is not None and explicit_full is None:
            if not all(item.get("per100") for item in remembered):
                return Action(intent="clarify", clarification="Уточни состав домашнего блюда."), [], []
            rates, alcohol = _recipe_rates(dish, remembered)
            validate_energy(rates, alcohol)
            stated_results[id(dish_serving)] = {**dish_serving.model_dump(exclude_none=True),
                **_recipe_rate_item(dish, grams=dish_serving.grams), "per100": rates,
                "portion_estimated": dish_serving.portion_estimated, "alcohol_g_per100": alcohol}
        items = await asyncio.gather(*(resolve(item) for item in meal_ingredients))
        if action.intent == "correct_meal":
            for ingredient, item in zip(meal_ingredients, items, strict=True):
                old = _old_item(ingredient, original)
                if old and item.get("grams") is not None and isclose(item["grams"], old["grams"], rel_tol=0, abs_tol=.01):
                    for field in ("portion_estimated", "grams_min", "grams_max", "unit_count", "unit_weight_evidence"):
                        item.pop(field, None)
                        if field in old:
                            item[field] = deepcopy(old[field])
        return action, items, remembered

    @staticmethod
    def _same_recipe_composition(items, recipe_items):
        if not items:
            return True
        if len(items) != len(recipe_items):
            return False
        known = {item["name"].casefold(): item for item in recipe_items}
        if len(known) != len(recipe_items) or len({item.name.casefold() for item in items}) != len(items):
            return False
        ratios = []
        for item in items:
            reference = known.get(item.name.casefold())
            if not reference or item.per100 is None or item.per100.model_dump() != reference.get("per100"):
                return False
            ratios.append(item.grams / reference["grams"])
        return max(ratios) - min(ratios) <= max(ratios) * 0.001

    @staticmethod
    def _normalise_action(action, food_only, require_food_confirmation):
        if action.intent == "estimate_food":
            return action
        if food_only:
            if action.intent not in {"log_meal", "correct_meal", "log_recipe", "create_recipe", "delete_meal", "move_meal",
                                     "clarify", "cancel", "complete_day", "estimate_food",
                                       "log_weight", "log_activity", "summary", "question", "preferences"}:
                action = Action(intent="clarify", clarification="Какие продукты и примерно сколько учесть? Можно назвать штуки, ложки или долю порции.")
        if (food_only or require_food_confirmation) and action.intent in {"log_meal", "correct_meal", "log_recipe", "create_recipe"}:
            action.needs_confirmation = True
        if action.intent in {"log_meal", "correct_meal"} and action.items:
            ratio = (action.fraction or 1) * (action.share_fraction or 1)
            if (action.portion_ml is not None and len(action.items) == 1
                    and (action.items[0].volume_ml or action.items[0].grams) == action.portion_ml
                    and all(value is None for value in (
                        action.remember_dish, action.recipe_name, action.batch_id, action.purchase_id,
                        action.yield_g, action.yield_ml, action.fraction, action.share_fraction))):
                item = action.items[0]
                if item.volume_ml is None:
                    item.volume_ml = action.portion_ml
                    item.portion_estimated = True
                    item.assumptions = ["Масса напитка оценена по объёму с приблизительной плотностью 1 г/мл.",
                                        *item.assumptions][:8]
                action.portion_ml = None
                action.needs_confirmation = True
            if action.portion_ml is not None:
                if action.yield_ml is None:
                    action.intent = "clarify"
                    action.clarification = "Какой объём всего блюда? Или назови свою долю; миллилитры не равны граммам автоматически."
                    return action
                if action.portion_ml > action.yield_ml:
                    raise ValueError("Порция больше указанного блюда. Уточни общий объём или свою долю.")
                ratio *= action.portion_ml / action.yield_ml
            elif action.portion_g is not None:
                total = action.remember_dish.cooked_yield_g if action.remember_dish else action.yield_g
                if total is None:
                    if any(item.state == "raw" for item in action.items):
                        action.intent = "clarify"
                        action.clarification = "Какой получился общий вес готового блюда? Состав сохранён; масса сырых ингредиентов не равна готовому выходу."
                        return action
                    total = sum(item.grams for item in action.items)
                if action.portion_g > total:
                    raise ValueError("Порция больше указанного блюда. Уточни общий вес или свою долю.")
                ratio *= action.portion_g / total
            if ratio != 1:
                for item in action.items:
                    item.scale_portion(ratio)
                    item.assumptions = [*item.assumptions, f"Учтена съеденная доля: {ratio:.0%} указанного состава."][:8]
                action.needs_confirmation = True
            action.fraction = action.portion_g = action.portion_ml = action.share_fraction = None
        return action

    def _handle(self, text: str, event_key: str, today: date, *, reply_entry_id=None, image=None, force_confirmation=False, require_food_confirmation=False, food_only=False, edit_draft=False, prepared=None) -> dict:
        previous = self.store.get_state("result:" + event_key)
        if previous:
            return previous
        if self.store.get_state("input:" + event_key) is None:
            self.store.set_state("input:" + event_key, {"text": text[:14000], "today": today.isoformat(), "reply_entry_id": reply_entry_id})
        pending = self.store.get_state("pending")
        confirmation_token = self.store.get_state("confirmation_event:" + event_key)
        if force_confirmation and not confirmation_token and confirms_draft(text, pending) and pending and pending.get("ready"):
            result = {"text": "Голосовое распознано неуверенно. Нажми кнопку подтверждения или уточни текстом.",
                      "draft": pending["token"], "ready": True, "confirm_label": "Подтвердить"}
            self.store.set_state("result:" + event_key, result)
            return result
        if confirmation_token or (confirms_draft(text, pending) and pending and pending.get("ready")):
            token = confirmation_token or pending["token"]
            self.store.set_state("confirmation_event:" + event_key, token)
            result = self.confirm(token, today)
            self.store.set_state("result:" + event_key, result)
            return result
        action, resolved_items, remembered_items = prepared
        if action.intent == "complete_day":
            day = action.local_day(today)
            drafts = [pending, *self.store.get_state("pending_queue", [])]
            if any(draft and (draft.get("day") or today.isoformat()) == day for draft in drafts):
                result = {"text": "Сначала запиши или отмени открытые карточки еды за этот день."}
                self.store.set_state("result:" + event_key, result)
                return result
            if not action.needs_confirmation:
                result = self.execute(action, [], event_key, day)
                if result.get("is_day"):
                    self.store.update_food_input(event_key, status="logged", metadata={"day_completed": day})
                self.store.set_state("result:" + event_key, result)
                return result
        self.store.set_state("plan:" + event_key, action.model_dump(exclude_none=True))
        if action.intent == "estimate_food":
            available = resolved_items and all(item.get("per100") and not item.get("clarification") for item in resolved_items)
            result = {"text": action.clarification or "Для расчёта не хватило данных о продукте.",
                      "lookup_only": True, "completed_inputs": [event_key]}
            if available:
                result.update(self._estimate_preview(action, resolved_items, event_key, today))
            result["text"] += "\nВ дневник не записано."
            self.store.set_state("result:" + event_key, result)
            return result
        if action.intent == "meal_changes":
            from foodbot.meal_changes import stage
            return stage(self, action, remembered_items, text, event_key, today)
        if action.intent == "correct_meal" and is_followup(text) and not action.facts and not action.remember_dish:
            entry = self.store.get_meal(action.target_entry_id)
            def nutrition(items):
                return sorted((item["name"].casefold().strip(), round(item["grams"], 6),
                               tuple(round(item["per100"][key], 6) for key in ("kcal", "protein", "fat", "carbs")))
                              for item in items)
            if entry and not entry.get("deleted") and nutrition(entry["items"]) == nutrition(resolved_items):
                result = {"text": "Уточнение уже учтено в сохранённой порции.", "quiet": True,
                          "meal_id": entry["id"], "completed_inputs": [event_key], "view_day": entry["day"]}
                self.store.set_state("result:" + event_key, result)
                return result
        if pending and pending.get("ready") and action.intent == "log_meal":
            action.needs_confirmation = True
        day = action.local_day(today)
        if action.intent == "cancel":
            result = self.cancel_pending()
        elif action.intent == "clarify" or action.clarification:
            token = uuid4().hex[:12]
            original_text = (pending.get("text", "") + "\nУточнение: " + text) if pending and not pending.get("ready") else text
            self.store.set_state("pending", {"token": token, "text": original_text[:14000], "action": action.model_dump(exclude_none=True), "ready": False})
            clarification = action.clarification or "Уточни продукт и вес порции."
            clarification_text = (action.answer + "\n\n" + clarification
                                  if action.answer and action.answer != clarification else clarification)
            result = {"text": clarification_text, "draft": token, "ready": False}
        else:
            items = []
            if action.items:
                for ingredient, value in zip(action.items, resolved_items, strict=True):
                    if value.get("clarification"):
                        token = uuid4().hex[:12]
                        self.store.set_state("pending", {"token": token, "text": text, "action": action.model_dump(exclude_none=True), "ready": False})
                        result = {"text": value["clarification"], "draft": token, "ready": False}
                        self.store.set_state("result:" + event_key, result)
                        return result
                    if value.get("source") == "estimate" and not value.get("source_ref"):
                        value["source_ref"] = "Оценка; проверяемая карточка продукта не найдена"
                    action.needs_confirmation |= bool(value.get("needs_confirmation"))
                    if not value or not value.get("per100"):
                        if action.intent == "question":
                            result = {"text": (action.answer or f"Для «{ingredient.name}» не хватает данных для расчёта.") + "\nВ дневник не записано."}
                            self.store.set_state("result:" + event_key, result)
                            return result
                        index = len(items)
                        raise _invalid_model_response(f"items.{index}.per100: отсутствует итоговый расчёт",
                                                      f"В ответе отсутствует расчёт для «{ingredient.name}».")
                    items.append(value)
            if action.intent == "log_recipe" and not self.preflight(action):
                recipe = self.store.get_recipe(action.recipe_name or action.description)
                items = self.recipe_portion(action, recipe)
            calculate(validate_items(items)) if items else None
            if action.remember_dish:
                missing = next((item for item in remembered_items if item.get("clarification") or not item.get("per100")), None)
                if missing:
                    token = uuid4().hex[:12]
                    question = missing.get("clarification") or "Уточни состав домашнего блюда, чтобы сохранить полный расчёт."
                    self.store.set_state("pending", {"token": token, "text": text, "action": action.model_dump(exclude_none=True), "ready": False})
                    result = {"text": question, "draft": token, "ready": False}
                    self.store.set_state("result:" + event_key, result)
                    return result
                from foodbot.llm import Macros
                dish = action.remember_dish
                remembered_items = remembered_items or ([_recipe_rate_item(dish)] if not dish.items else [])
                computed, alcohol = _recipe_rates(dish, remembered_items)
                validate_energy(computed, alcohol)
                dish.per100 = Macros.model_validate(computed)
                dish.alcohol_g_per100 = alcohol
                self.store.set_state("plan:" + event_key, action.model_dump(exclude_none=True))
            estimate_warning = ""
            if self.store.get_state("accuracy_mode") == "strict" and action.intent in {"log_meal", "correct_meal", "create_recipe", "log_recipe"}:
                uncertain = [i for i in items if i.get("source") == "estimate" or i.get("grams_min", i["grams"]) != i.get("grams_max", i["grams"])]
                if uncertain:
                    action.needs_confirmation = True
                    estimate_warning = "Оценка с погрешностью: " + ", ".join(i["name"] for i in uncertain)[:400] + ". Можно записать оценку или уточнить состав и массу."
            question = self.preflight(action, items=items)
            if question:
                if action.intent == "create_recipe" and not items:
                    action = action.model_copy(update={"intent": "clarify", "clarification": question})
                token = uuid4().hex[:12]
                self.store.set_state("pending", {"token": token, "text": text, "action": action.model_dump(exclude_none=True), "ready": False})
                result = {"text": question, "draft": token, "ready": False}
            elif (action.needs_confirmation or any(published_portion(i) or i.get("grams_min", i["grams"]) < i["grams"]
                    or i.get("grams_max", i["grams"]) > i["grams"] for i in items)) and action.intent in {"log_meal", "create_recipe", "correct_meal", "log_recipe", "log_weight", "log_activity", "preferences", "delete_meal", "move_meal", "complete_day"}:
                token = uuid4().hex[:12]
                self.store.set_state("pending", {"token": token, "text": text, "action": action.model_dump(exclude_none=True),
                    "items": items, "remembered_items": remembered_items, "estimate_warning": estimate_warning,
                    "event_key": event_key, "day": day, "ready": True,
                    **({"before_meal": self.store.get_meal(action.target_entry_id)} if action.intent in {"correct_meal", "move_meal"} else {})})
                estimate = self.draft_nutrition(action, items)
                assumptions = "; ".join(a for i in items for a in i.get("assumptions", []))
                names = "\n".join(f"• {i['name']} — {i['grams']:g} г" for i in items)
                sharing = f"\nИз общей порции списывается всё указанное; тебе учтено {action.share_fraction:.0%}." if action.share_fraction is not None else ""
                result = {"text": f"Проверь перед записью: {action.description or text[:250]}\n{names}{estimate}{sharing}\n{assumptions[:500]}\n{estimate_warning}",
                          "draft": token, "ready": True, "confirm_label": "Записать оценку" if estimate_warning else "Записать"}
                if action.intent in {"create_recipe", "move_meal"}:
                    result = self.pending_result()
            else:
                result = self.execute(action, items, event_key, day, remembered_items=remembered_items)
                if action.intent not in {"question", "summary", "log_weight", "log_activity", "preferences"}:
                    self.store.delete_state("pending")
        self.store.set_state("result:" + event_key, result)
        return result

    @staticmethod
    def recipe_portion(action, recipe):
        if _has_stated_recipe_rate(recipe) and action.portion_g is not None:
            return [{**recipe["items"][0], "grams": action.portion_g * (action.share_fraction or 1)}]
        items = portion(recipe["items"], fraction=action.fraction, portion_g=action.portion_g,
                        yield_g=action.yield_g or recipe.get("yield_g"))
        return portion(items, fraction=action.share_fraction or 1)

    @staticmethod
    def draft_nutrition(action, items):
        if not items:
            return ""
        return "\nИтого: " + macros(calculate(items)) if items else ""

    def preflight(self, action: Action, *, items=()) -> str | None:
        if action.intent in {"log_meal", "correct_meal"} and not action.items:
            return "Не удалось определить продукты. Назови состав и примерное количество, чтобы ничего не пропустить."
        if action.intent == "log_weight" and action.weight_kg is None:
            return "Какой вес в килограммах?"
        if action.intent == "log_activity" and all(value is None for value in (action.steps, action.minutes, action.active_kcal)):
            return "Сколько было шагов, минут или активных калорий?"
        if action.intent == "preferences" and any(not 9 <= slot.hour <= 21 for slot in action.meal_times):
            return "Напоминания сейчас работают с 09:00 до 21:59, ночью молчат. Назови удобный час от 9 до 21."
        if action.intent not in {"create_recipe", "log_recipe"}:
            return None
        if action.intent == "create_recipe" and not (items or action.items):
            return "Пришли КБЖУ готового блюда на 100 г или перечисли ингредиенты с граммовками."
        name = action.recipe_name or action.description
        if not name:
            return "Как назовём этот рецепт?"
        recipe = self.store.get_recipe(name) if action.intent == "log_recipe" else None
        if action.intent == "log_recipe" and not recipe:
            return f"Рецепт «{name}» ещё не сохранён. Пришли состав и граммовки."
        known_yield = action.yield_g or (recipe or {}).get("yield_g")
        stated_rate = _has_stated_recipe_rate(recipe or {"items": items})
        if stated_rate and known_yield is None:
            if action.portion_g is not None:
                return None
            if action.fraction is not None:
                return "КБЖУ на 100 г сохранены. Сколько граммов ты съел? Для расчёта доли нужен вес всего блюда."
        if action.portion_g is not None and known_yield is None:
            return "Сколько весит всё готовое блюдо? Нужен готовый выход, чтобы посчитать порцию в граммах. Можно вместо этого указать долю блюда."
        if action.portion_g is not None and action.portion_g > known_yield:
            return "Вес порции больше выхода всего блюда. Уточни вес порции или готовый выход."
        if action.intent == "log_recipe" and action.portion_g is None and action.fraction is None:
            return "Какую часть блюда ты съел: долю или граммы?"
        return None

    def _estimate_preview(self, action, resolved_items, event_key, today):
        items = validate_items(resolved_items)
        totals = calculate(items)
        day = today.isoformat()
        summary = self.store.day_summary(day)
        kcal_left = summary["remaining"]["kcal"] - totals["kcal"]
        protein_left = summary["remaining"]["protein"] - totals["protein"]
        protein_unknown = ("protein" in summary.get("unknown_macros", []) or any(
            "protein" in (item.get("nutrition_evidence") or {}).get("unknown_macros", []) for item in items))
        energy = f"останется {kcal_left:.0f} ккал" if kcal_left >= 0 else f"превышение на {-kcal_left:.0f} ккал"
        protein = ("остаток белка неизвестен" if protein_unknown else f"до цели по белку {protein_left:.0f} г"
                   if protein_left > 0 else "цель по белку будет закрыта")
        source_labels = {"reference": "справочник", "off": "Open Food Facts", "label": "этикетка", "recipe": "рецепт"}
        sources = {}
        estimated = False
        for item in items:
            source = item["source"]
            if source == "estimate":
                estimated = True
                continue
            ref = item["source_ref"]
            host = urlsplit(ref).hostname if public_url(ref) else None
            label = host if host and re.fullmatch(r"[\w.:-]{1,253}", host) else source_labels[source]
            sources[label] = None
        lines = [f"Оценка порции: {macros(totals)}", f"После неё: {energy} · {protein}."]
        if sources:
            remaining = f" и ещё {len(sources) - 5}" if len(sources) > 5 else ""
            lines.append(f"По источнику: {', '.join(list(sources)[:5])}{remaining}.")
        if estimated:
            part = " для части позиций" if sources else ""
            lines.append(f"Примерная оценка{part} (точное меню/карточка не найдены).")
        token = uuid4().hex[:12]
        self.store.set_state("food_estimate:" + token, {
            "day": day, "description": action.description, "items": items, "event_key": event_key,
            "expires": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        })
        return {"text": "\n".join(lines), "estimate_token": token}

    def _confirm_estimate(self, token, today):
        key = "food_estimate:" + token
        with self.store.transaction():
            saved = self.store.get_state("confirmed:" + token)
            if saved:
                return saved
            draft = self.store.get_state(key)
            if not draft or draft["day"] != today.isoformat() or datetime.fromisoformat(draft["expires"]) <= datetime.now(UTC):
                return {"text": "Примерка устарела. Спроси ещё раз, чтобы пересчитать остаток."}
            action = Action(intent="log_meal", description=draft["description"])
            result = {**self.execute(action, draft["items"], draft["event_key"], draft["day"]),
                      "completed_inputs": [draft["event_key"]], "quiet": True}
            if (products := getattr(self.sources.catalog, "products", None)) is not None:
                for item in draft["items"]:
                    products.remember_menu(item)
                    if item.get("unit_weight_evidence") or (item.get("nutrition_evidence") or {}).get("nutrition_basis") == "serving":
                        products.remember(item, user_confirmed=True)
                products.record_use(draft["items"])
            self.store.update_food_input(draft["event_key"], status="logged", meal_id=result["meal_id"])
            self.store.set_state("result:" + draft["event_key"], result)
            self.store.set_state("confirmed:" + token, result)
            self.store.delete_state(key)
            return result

    def confirm(self, token: str, today: date, *, estimate=False) -> dict:
        if estimate:
            return self._confirm_estimate(token, today)
        self.expire_pending(today)
        previous = self.store.get_state("confirmed:" + token)
        if previous:
            return previous
        pending = self.store.get_state("pending")
        if not pending or pending.get("token") != token or not pending.get("ready"):
            return {"text": "Этот черновик уже закрыт. Можно отправить новую запись."}
        action = Action.model_validate(pending["action"])
        if (action.remember_dish and not action.remember_dish.items and not pending.get("remembered_items")
                and not action.remember_dish.per100.kcal and any(
                    item.get("per100", {}).get("kcal") for item in pending.get("items", []))):
            if self._recover_recipe(pending, action):
                old = pending["before_meal"]["items"][0]["grams"]
                return {"text": f"В дневнике {old:g} г, в черновике {action.items[0].grams:g} г. "
                        f"КБЖУ восстановлены из сообщения. Сколько съел? Ответь в граммах, например «{old:g} г»."}
            raise ValueError("В черновике не сохранились КБЖУ рецепта. Отмени его и отправь правку заново.")
        products = getattr(getattr(self.sources, "catalog", None), "products", None)
        with self.store.transaction():
            if products is not None and not pending.get("catalog_only"):
                products.import_history()
            if pending.get("before_meal") and self.store.get_meal(action.target_entry_id) != pending["before_meal"]:
                raise ValueError("Запись уже изменилась после расчёта. Отмени черновик и отправь правку заново.")
            if pending.get("catalog_only"):
                if not all(products.remember(item) for item in pending["items"]):
                    raise ValueError("Не удалось сохранить продукт. Проверь название, марку и этикетку.")
                count = len(pending["items"])
                result = {"text": f"В базе сохранено: {count}." if pending.get("catalog_photo") else
                          "Продукт сохранён в каталоге.", "catalog_saved": True, "quiet": True}
            elif action.intent == "meal_changes":
                from foodbot.meal_changes import commit
                result = commit(self, pending)
            else:
                result = self.execute(action, pending["items"], pending["event_key"], pending["day"],
                                      remembered_items=pending.get("remembered_items"))
                if action.intent == "log_recipe" and _RECIPE_FINISHED.search(pending["text"]):
                    meal = self.store.get_meal(result["meal_id"])
                    self.store.set_state(f"recipe_finished:{meal['recipe_id']}", pending["day"])
            if products is not None and not pending.get("catalog_only"):
                confirmed_items = [*pending.get("items", []), *pending.get("remembered_items", [])]
                for change in pending.get("changes", []):
                    confirmed_items.extend(change.get("items", []))
                    confirmed_items.extend(change.get("remembered_items", []))
                for item in confirmed_items:
                    products.remember_menu(item)
                    evidence = item.get("nutrition_evidence") or {}
                    if (item.get("unit_weight_evidence") or evidence.get("kind") == "grounding_unfetched"
                            or evidence.get("nutrition_basis") == "serving"):
                        products.remember(item, user_confirmed=True)
                if action.intent not in {"correct_meal", "move_meal", "delete_meal", "meal_changes"}:
                    for meal_id in result.get("meal_ids") or [result.get("meal_id")]:
                        if meal_id and (meal := self.store.get_meal(meal_id)):
                            products.record_use(meal["items"])
            keys = self.pending_inputs(pending)
            if result.get("meal_id") and any((self.store.food_input(k) or {}).get("kind")=="photo" for k in keys):
                from foodbot.photo_tools import learn
                learn(self.store, pending)
            if keys:
                result = {**result, "completed_inputs": keys}
            for key in keys:
                if self.store.food_input(key):
                    self.store.update_food_input(key, status="logged", meal_id=result.get("meal_id"),
                                                 metadata={"meal_ids": result["meal_ids"]} if "meal_ids" in result else None)
                self.store.set_state("result:" + key, result)
            self.store.set_state("confirmed:" + token, result)
            self.store.set_state("result:" + pending["event_key"], result)
            self.advance_pending()
        return result

    def half_pending(self, token: str, event_key: str, today: date) -> dict:
        return self.scale_pending(token, event_key, today, factor=0.5)

    def can_adjust_estimate(self, pending: dict) -> bool:
        items = pending.get("items") or []
        if (not pending.get("ready") or pending.get("catalog_only") or pending.get("label_change")
                or pending.get("action", {}).get("intent") not in {"log_meal", "correct_meal"}
                or not items or not all(estimated_mass(item) for item in items)):
            return False
        return len(items) == 1 or any((self.store.food_input(key) or {}).get("kind") == "photo"
                                      for key in self.pending_inputs(pending))

    def scale_pending(self, token: str, event_key: str, today: date, *, factor: float) -> dict:
        saved = self.store.get_state("result:" + event_key)
        if saved:
            return saved
        self.expire_pending(today)
        pending = self.store.get_state("pending")
        if not pending or pending.get("token") != token or not pending.get("ready"):
            raise ValueError("Этот черновик уже изменён или закрыт.")
        if pending.get("catalog_only"):
            raise ValueError("В каталоге сохраняются значения с этикетки на 100 г или мл.")
        if pending.get("label_change"):
            raise ValueError("В этой правке сохраняется исходная порция.")
        action = Action.model_validate(pending["action"])
        if action.intent not in {"log_meal", "correct_meal", "log_recipe"}:
            raise ValueError("Половина доступна для съеденной порции. Состав всей кастрюли не меняю.")
        if factor != 0.5 and (factor not in (0.8, 1.2) or not self.can_adjust_estimate(pending)):
            raise ValueError("Быстрая корректировка доступна для примерной порции.")
        items = scale_items(pending["items"], factor)
        if action.intent == "log_recipe":
            if action.portion_g is not None:
                action.portion_g *= factor
            elif action.portion_ml is not None:
                action.portion_ml *= factor
            else:
                action.fraction = (action.fraction or 1) * factor
        else:
            for item in action.items:
                item.scale_portion(factor)
        if factor == 0.5:
            action.description = (action.description or "Порция")[:450] + " · половина"
        else:
            action.description = action.description or "Порция"
        new_token = uuid4().hex[:12]
        self.store.set_state("pending", {**pending, "token": new_token, "action": action.model_dump(exclude_none=True), "items": items})
        result = {"text": action.description + "\n" + "\n".join(f"• {i['name']} — {i['grams']:g} г" for i in items) + self.draft_nutrition(action, items),
                  "draft": new_token, "ready": True, "confirm_label": "Записать"}
        self.store.set_state("result:" + event_key, result)
        return result

    def prepare_repeat(self, entry_id: int, event_key: str, today: date, *, fraction: float = 1) -> dict:
        previous = self.store.get_state("result:" + event_key)
        if previous:
            return previous
        entry = self.store.get_meal(entry_id)
        if not entry or entry.get("deleted"):
            raise ValueError("Эта запись отменена. Назови другое блюдо из дневника.")
        items = entry["items"] if fraction == 1 else portion(entry["items"], fraction=fraction)
        amount = "такую же порцию" if fraction == 1 else f"{fraction:.0%} порции"
        token = uuid4().hex[:12]
        action = Action(intent="log_meal", description=entry["description"])
        self.queue_pending(self.store.get_state("pending"))
        self.store.set_state("pending", {"token": token, "text": "Повторить " + entry["description"],
            "action": action.model_dump(exclude_none=True), "items": items,
            "event_key": event_key, "day": today.isoformat(), "ready": True})
        result = {"text": f"Повторить сегодня {amount}?\n{entry['description']}\n{macros(calculate(items))}",
                  "draft": token, "ready": True, "confirm_label": "Да, съел эту порцию"}
        self.store.set_state("result:" + event_key, result)
        return result

    def execute(self, action: Action, items: list[dict], event_key: str, day: str, *, remembered_items=None) -> dict:
        with self.store.transaction():
            items = list(items)
            recipe_events = []
            for index, item in enumerate(items):
                evidence = item.get("nutrition_evidence") or {}
                if item.get("source") != "recipe" or evidence.get("kind") != "recipe_declaration":
                    continue
                item = {**item, "nutrition_evidence": {**evidence, "kind": "recipe"}}
                items[index] = item
                saved = {**item, "grams": 100, "portion_estimated": False}
                for key in ("grams_min", "grams_max", "unit_count"):
                    saved.pop(key, None)
                recipe_event = f"{event_key}:recipe-rate:{index}"
                self.store.save_recipe(recipe_event, item["name"], [saved])
                recipe_events.append(recipe_event)
            if action.remember_dish:
                dish = action.remember_dish
                full_items = remembered_items or [{**item.model_dump(exclude_none=True), "source": "estimate",
                                                   "source_ref": "Состав домашнего блюда"} for item in dish.items]
                full_items = full_items or [_recipe_rate_item(dish)]
                per100, alcohol = _recipe_rates(dish, full_items)
                from foodbot.llm import Macros
                Macros.model_validate(per100)
                validate_energy(per100, alcohol)
                recipe = self.store.save_recipe(event_key + ":remember_dish", dish.name, full_items, dish.cooked_yield_g)
                self.store.save_memory_fact("dish:" + dish.name[:175], {"recipe_id": recipe["id"], "name": dish.name,
                    "yield_g": dish.cooked_yield_g, "per100": per100}, event_key=event_key + ":remember_fact")
                if self.sources.catalog:
                    self.sources.catalog.remember([{"name": dish.name, "grams": 100, "per100": per100,
                        "source": "recipe", "source_ref": f"recipe:{recipe['id']}", "state": "cooked",
                        "recipe_id": recipe["id"], "yield_g": dish.cooked_yield_g, "alcohol_g_per100": alcohol}])
            for fact in action.facts:
                self.memory.save_fact(fact.key, fact.value)
            result = self._execute(action, items, event_key, day)
            if action.remember_dish:
                recipe_events.extend([event_key + ":remember_dish", event_key + ":remember_fact"])
            if recipe_events and result.get("meal_id"):
                self.store.group_meal_events(event_key + ":remember_group", [*recipe_events, event_key])
            elif action.intent == "create_recipe" and result.get("meal_id"):
                self.store.group_meal_events(event_key + ":recipe_group", [event_key + ":recipe", event_key])
            if result.get("meal_id") and self.store.get_state("target_snapshot:" + day) is None:
                snapshot_target(self.store, day)
            if self.sources.catalog and action.intent in {"log_meal", "correct_meal", "create_recipe"}:
                self.sources.catalog.remember(items)
            return result

    def _execute(self, action: Action, items: list[dict], event_key: str, day: str) -> dict:
        intent = action.intent
        if intent == "move_meal":
            original = self.store.get_meal(action.target_entry_id)
            if not original or original["deleted"] or original["day"] != action.source_day:
                raise ValueError("Запись уже изменилась. Укажи актуальную дату и блюдо.")
            meal = self.store.move_meal(action.target_entry_id, event_key, day)
            return {"text": "Запись перенесена.", "quiet": True, "meal_id": meal["id"], "view_day": day}
        if intent in {"log_meal", "correct_meal"}:
            if not items:
                raise ValueError("Нужно указать продукты и порции")
            if intent == "correct_meal":
                if not action.target_entry_id or not self.store.get_meal(action.target_entry_id):
                    raise ValueError("Не нашёл запись для исправления. Ответь на сообщение с нужным блюдом.")
                recipe = self.store.get_recipe(action.remember_dish.name) if action.remember_dish else None
                before = self.store.get_meal(action.target_entry_id)
                replaced = not any(_old_item(item, before) for item in action.items)
                description = action.description or before["description"]
                if replaced and description == before["description"]:
                    description = ", ".join(item["name"] for item in items)
                meal = self.store.revise_meal(action.target_entry_id, event_key, items, description,
                                              recipe_id=recipe["id"] if recipe else None, detach_recipe=replaced and not recipe)
            else:
                recipe = self.store.get_recipe(action.remember_dish.name) if action.remember_dish else None
                meal = self.store.add_meal(event_key, day, action.description or ", ".join(i["name"] for i in items), items,
                                           recipe_id=recipe["id"] if recipe else None)
            result = {"text": meal_card(meal, self.store.day_summary(meal["day"]), revised=intent == "correct_meal"), "meal_id": meal["id"]}
            if intent == "correct_meal":
                result["view_day"] = meal["day"]
            return result
        if intent in {"create_recipe", "log_recipe"}:
            name = action.recipe_name or action.description
            if not name:
                raise ValueError("Нужно название рецепта")
            if intent == "create_recipe":
                if not items:
                    raise ValueError("Для рецепта нужен состав с граммовками")
                recipe = self.store.save_recipe(event_key + ":recipe", name, items, action.yield_g)
                if action.fraction is None and action.portion_g is None:
                    stated = _has_stated_recipe_rate(recipe)
                    ready = recipe["yield_g"]
                    text = f"Рецепт «{recipe['name']}» сохранён.\n" + recipe_rate_text(items, ready, stated=stated)
                    if ready:
                        text += f"\nГотовый выход: {ready:g} г · {macros(recipe['totals'])}"
                    return {"text": text, "recipe_id": recipe["id"]}
            else:
                recipe = self.store.get_recipe(name)
                if not recipe:
                    raise ValueError(f"Рецепт «{name}» ещё не сохранён. Пришли состав.")
                if action.yield_g is not None and action.yield_g != recipe.get("yield_g"):
                    whole = ([{**recipe["items"][0], "grams": action.yield_g}]
                             if _has_stated_recipe_rate(recipe) else recipe["items"])
                    recipe = self.store.save_recipe(event_key + ":yield", recipe["name"], whole, action.yield_g)
            if action.fraction is None and action.portion_g is None:
                raise ValueError("Какую часть блюда ты съел: долю или граммы?")
            scaled = items if intent == "log_recipe" and items else self.recipe_portion(action, recipe)
            description = f"{recipe['name']} · " + (f"{action.portion_g:g} г" if action.portion_g else f"{action.fraction:g} блюда")
            meal = self.store.add_meal(event_key, day, description, scaled, recipe_id=recipe["id"])
            return {"text": meal_card(meal, self.store.day_summary(day)), "meal_id": meal["id"]}
        if intent == "delete_meal":
            if not action.target_entry_id:
                raise ValueError("Ответь на сообщение с записью, которую нужно отменить")
            meal = self.store.delete_meal(action.target_entry_id, event_key)
            return {"text": "Запись отменена.\n" + remaining_for(self.store, meal["day"])}
        if intent == "log_weight":
            if action.weight_kg is None:
                raise ValueError("Укажи вес в килограммах")
            self.store.add_weight(event_key, day, action.weight_kg, action.body_fat_pct)
            return {"text": weight_card(self.store.weights())}
        if intent == "log_activity":
            if all(x is None for x in (action.steps, action.active_kcal, action.minutes)):
                raise ValueError("Нужны шаги, длительность или активные калории")
            existing = next((a for a in self.store.activities(day) if a["source"] == "manual"), {})
            updates = {}
            for name in ("steps", "active_kcal", "minutes"):
                value = getattr(action, name)
                updates[name] = existing.get(name) if value is None else value + ((existing.get(name) or 0) if action.activity_mode == "add" else 0)
            self.store.add_activity(event_key, day, source="manual", **updates)
            return {"text": "Активность записана. Пищевой ориентир остаётся прежним; расход часов и телефона может быть неточным."}
        if intent == "complete_day":
            if not self.store.meals(day):
                return {"text": "За этот день пока нет записей еды. Добавь их перед закрытием дня; пустой дневник не считаем нулевым потреблением."}
            self.store.mark_complete(day, event_key)
            return {"text": day_card(self.store.day_summary(day)), "is_day": True, "view_day": day}
        if intent == "summary":
            return {"text": day_card(self.store.day_summary(day)), "is_day": True, "view_day": day}
        if intent == "preferences":
            for fact in action.facts:
                self.memory.save_fact(fact.key, fact.value)
            settings = self.store.get_state("reminder_settings", {})
            if action.reminders_enabled is not None:
                settings["enabled"] = action.reminders_enabled
            if action.meal_times:
                settings["hours"] = {**settings.get("hours", {}), **{slot.name: slot.hour for slot in action.meal_times}}
            if action.quiet_start is not None:
                settings["quiet_start"] = action.quiet_start
            self.store.set_state("reminder_settings", settings)
            if action.quiet_start is not None and not action.answer:
                return {"text": f"Вечерние напоминания отключены с {action.quiet_start:02d}:00."}
            return {"text": action.answer or "Запомнил предпочтения. Настройки напоминаний обновлены."}
        if intent == "question":
            estimate = "\n\nОценка порции: " + macros(calculate(items)) if items else ""
            return {"text": (action.answer or "Можно уточнить продукт, порцию или рецепт.") + estimate + ("\nВ дневник не записано." if items else "")}
        return {"text": action.answer or "Расскажи, что съел и примерно сколько, или пришли фото."}


def remaining_for(store, day):
    from foodbot.presentation import remaining
    return remaining(store.day_summary(day))
