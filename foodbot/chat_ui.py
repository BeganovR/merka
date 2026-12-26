from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from html import escape
from math import isclose

from telegram.error import BadRequest, RetryAfter, TelegramError

from foodbot.nutrition_display import calculated_pack_mass as _calculated_pack_mass
from foodbot.nutrition_display import estimated_mass as _estimated_mass
from foodbot.nutrition_display import ingredient_provenance, published_portion
from foodbot.nutrition_display import number_text as _number_text


def clip_text(text: str, limit: int = 3700) -> str:
    return text.encode("utf-16-le")[:limit * 2].decode("utf-16-le", errors="ignore")


def plain_ui(text: str) -> str:
    return re.sub("[\\U0001f000-\\U0001ffff\\u2600-\\u27bf\\ufe0f\\u200d]", "", text)


class ChatCleanup:
    def __init__(self, store, owner_id):
        self.store, self.owner_id = store, owner_id

    def track(self, message_id: int, *, seconds: int = 60, kind: str = "notice", now=None):
        now = now or datetime.now(timezone.utc)
        records = self.store.get_state("ui_cleanup:v1", {})
        records[str(message_id)] = {**records.get(str(message_id), {}), "delete_at": (now + timedelta(seconds=seconds)).isoformat(),
                                    "kind": kind}
        self.store.set_state("ui_cleanup:v1", records)

    def _update(self, key, value=None):
        records = self.store.get_state("ui_cleanup:v1", {})
        if value is None:
            records.pop(key, None)
        else:
            records[key] = value
        self.store.set_state("ui_cleanup:v1", records)

    async def remove(self, bot, message_ids, *, now=None):
        now = now or datetime.now(timezone.utc)
        for mid in dict.fromkeys(message_ids):
            if type(mid) is not int or mid == self.store.get_state("dashboard", {}).get("message_id"):
                continue
            self.track(mid, seconds=0, now=now)
        await self.run(bot, now=now)

    async def run(self, bot, *, now=None, kinds=None):
        now = now or datetime.now(timezone.utc)
        records = self.store.get_state("ui_cleanup:v1", {})
        for raw_mid, record in list(records.items()):
            if kinds is not None and record.get("kind") not in kinds:
                continue
            try:
                due = datetime.fromisoformat(record["delete_at"])
                retry_at = datetime.fromisoformat(record.get("retry_at", record["delete_at"]))
            except (KeyError, ValueError, TypeError):
                self._update(raw_mid)
                continue
            if kinds is None and due > now:
                continue
            if record.get("retry_at") and retry_at > now:
                continue
            mid = int(raw_mid)
            if mid == self.store.get_state("dashboard", {}).get("message_id"):
                self._update(raw_mid)
                continue
            try:
                await bot.delete_message(self.owner_id, mid)
            except BadRequest as error:
                if not any(term in str(error).lower() for term in ("not found", "can't be deleted", "cannot be deleted", "too old")):
                    record["delete_at"] = (now + timedelta(seconds=30)).isoformat()
                    record["retry_at"] = record["delete_at"]
                    self._update(raw_mid, record)
                    continue
            except RetryAfter as error:
                delay = error.retry_after
                seconds = delay.total_seconds() if isinstance(delay, timedelta) else float(delay)
                record["delete_at"] = (now + timedelta(seconds=max(1, seconds))).isoformat()
                record["retry_at"] = record["delete_at"]
                self._update(raw_mid, record)
                continue
            except TelegramError:
                record["delete_at"] = (now + timedelta(seconds=30)).isoformat()
                record["retry_at"] = record["delete_at"]
                self._update(raw_mid, record)
                continue
            self._update(raw_mid)
            if self.store.get_state("ui_notice") == mid:
                self.store.delete_state("ui_notice")
            reminder = self.store.get_state("weight_reminder_message", {})
            if reminder.get("message_id") == mid:
                self.store.delete_state("weight_reminder_message")


def _draft_mass_label(pending: dict) -> str:
    action = pending.get("action", {})
    items = pending["items"]
    label = f"Масса ингредиентов: ~{sum(item['grams'] for item in items):.0f} г"
    dish = action.get("remember_dish") or {}
    remembered = pending.get("remembered_items") or dish.get("items", [])
    cooked = None
    if dish.get("cooked_yield_g") and len(items) == len(remembered):
        ratios = []
        for item, full in zip(items, remembered, strict=True):
            if not full.get("grams") or any(item.get(key) != full.get(key) for key in
                    ("name", "per100", "brand", "state", "barcode", "alcohol_g_per100")):
                break
            ratios.append(item["grams"] / full["grams"])
        if len(ratios) == len(items) and all(isclose(ratio, ratios[0], rel_tol=1e-6) for ratio in ratios):
            cooked = dish["cooked_yield_g"] * ratios[0]
    elif action.get("intent") == "log_recipe" and action.get("portion_g") is not None:
        cooked = action["portion_g"] * (action.get("share_fraction") or 1)
    elif action.get("intent") == "log_recipe" and action.get("fraction") and action.get("yield_g"):
        cooked = action["yield_g"] * action["fraction"] * (action.get("share_fraction") or 1)
    if cooked is not None:
        label = f"Готовая порция: ~{cooked:.0f} г\n" + label
    return label


def _item_mass(item: dict) -> str:
    if published_portion(item) and item["nutrition_evidence"]["nutrition_basis"] == "serving":
        count = _number_text(item.get("unit_count") or 1)
        unit = "шт." if item["nutrition_evidence"].get("serving_units", 1) != 1 else "порц."
        return f"{count} {unit}"
    evidence = item.get("nutrition_evidence") or {}
    if evidence.get("mass_measured") and (not item.get("volume_ml") or evidence.get("volume_estimated")):
        return f"{_number_text(item['grams'])} г"
    approx = "≈" if _estimated_mass(item) else ""
    if item.get("volume_ml"):
        volume_prefix = "≈" if evidence.get("volume_estimated") else ""
        return f"{volume_prefix}{_number_text(item['volume_ml'])} мл"
    grams = round(item["grams"]) if approx and item["grams"] >= 10 and not _calculated_pack_mass(item) else item["grams"]
    return f"{approx}{_number_text(grams)} г"


def _portion_math(item: dict, mass: str) -> str:
    if published_portion(item) and item["nutrition_evidence"]["nutrition_basis"] == "serving":
        return mass
    count = item.get("unit_count")
    volume = item.get("volume_ml")
    by_volume = (item.get("nutrition_evidence") or {}).get("nutrition_basis") == "per100ml"
    if volume and not by_volume and not isclose(volume, item["grams"]):
        approx = "≈" if _estimated_mass(item) else ""
        mass += f" / {approx}{_number_text(item['grams'])} г"
    if not count:
        return mass
    if count == 1:
        return f"1 шт. · {mass}"
    size = _number_text((volume or item["grams"]) / count)
    approx = "≈" if _estimated_mass(item) else ""
    return f"{_number_text(count)} шт. × {approx}{size} {'мл' if volume else 'г'} ({mass})"


def _energy_rate(item: dict) -> str:
    evidence = item.get("nutrition_evidence") or {}
    kcal, unit = item["per100"]["kcal"], "г"
    if evidence.get("nutrition_basis") == "per100ml" and item.get("volume_ml"):
        kcal *= item["grams"] / item["volume_ml"]
        unit = "мл"
    approx = "≈" if item["source"] == "estimate" and evidence.get("kind") != "energy_only" else ""
    return f"{approx}{_number_text(kcal)} ккал/100 {unit}"


def _draft_item_key(item: dict) -> tuple[str, ...]:
    return tuple(" ".join((item.get(field) or "").casefold().split()) for field in ("name", "brand", "venue", "barcode"))


def recipe_rate_text(items, yield_g, *, stated=False):
    from foodbot.core import calculate

    if stated:
        rate = items[0]["per100"]
    else:
        mass = yield_g or sum(item["grams"] for item in items)
        rate = {key: value * 100 / mass for key, value in calculate(items).items()}
    basis = "На 100 г" if stated or yield_g else "На 100 г состава"
    unknown = {key for item in items for key in (item.get("nutrition_evidence") or {}).get("unknown_macros", [])}
    nutrients = " · ".join(f"{label} " + ("—" if key in unknown else _number_text(rate[key]))
                           for label, key in (("Б", "protein"), ("Ж", "fat"), ("У", "carbs")))
    return f"{basis}: {_number_text(rate['kcal'])} ккал · {nutrients} г"


def draft_card(pending: dict, result: dict, prefix="", *, footer="", transcript="", compact=False) -> str:
    from foodbot.core import calculate

    action = pending.get("action", {})
    items = pending.get("items", [])
    clean_transcript = plain_ui(" ".join(transcript.split()))
    spoken = clip_text(clean_transcript, 220)
    if len(spoken) < len(clean_transcript):
        spoken = clip_text(spoken, 219) + "…"
    quote = f"\n\n<blockquote>Распознано: {escape(spoken)}</blockquote>" if spoken else ""
    quote_size = len(("Распознано: " + spoken).encode("utf-16-le")) // 2 + 2 if spoken else 0
    if not pending.get("ready") or not items:
        return escape(clip_text(plain_ui(result["text"] + footer), 4096 - quote_size)) + quote
    if pending.get("catalog_only"):
        from foodbot.new_product import catalog_card
        return escape(clip_text(catalog_card(items, photo=pending.get("catalog_photo", False)) + footer,
                                4096 - quote_size)) + quote
    recipe = action.get("intent") == "create_recipe"
    display_recipe_portion = False
    rate = ""
    if recipe:
        from foodbot.llm import Action
        from foodbot.service import FoodService, _has_stated_recipe_rate

        stored_recipe = {"items": items, "yield_g": action.get("yield_g")}
        stated = _has_stated_recipe_rate(stored_recipe)
        rate = "\n" + recipe_rate_text(items, action.get("yield_g"), stated=stated)
        if stated and action.get("portion_g") is not None:
            items = FoodService.recipe_portion(Action.model_validate(action), stored_recipe)
            display_recipe_portion = True
        if stated and not any(action.get(key) for key in ("yield_g", "portion_g", "fraction")):
            return escape(clip_text(plain_ui(result["text"] + footer), 4096 - quote_size)) + quote
    totals = calculate(items)
    parts = []
    remaining = 4096 - quote_size

    def add(raw, *, bold=False, reserve=0, href=None):
        nonlocal remaining
        value = clip_text(plain_ui(raw), max(0, remaining - reserve))
        remaining -= len(value.encode("utf-16-le")) // 2
        content = escape(value)
        if href and content:
            content = f'<a href="{escape(href, quote=True)}">{content}</a>'
        parts.append(f"<b>{content}</b>" if bold else content)

    footer = plain_ui(footer)
    share = f"\nТебе учтено {action['share_fraction']:.0%} общей порции." if action.get("share_fraction") is not None else ""
    before = pending.get("before_meal") or pending.get("before_draft")
    old_items = defaultdict(list)
    if before:
        for item in before["items"]:
            old_items[_draft_item_key(item)].append(item)
    new_item_counts = Counter(map(_draft_item_key, items)) if old_items else {}
    partial_labels = [i for i in items if (i.get("nutrition_evidence") or {}).get("kind") == "energy_only"]
    estimated = any((_estimated_mass(i) and not published_portion(i)) or (i.get("source") == "estimate" and i not in partial_labels)
                    for i in items) or (bool(pending.get("estimate_warning")) and not partial_labels)
    serving = ""
    if recipe and action.get("portion_g") is not None:
        serving = f"В рацион: {_number_text(action['portion_g'])} г"
    elif recipe and action.get("fraction") is not None:
        serving = f"В рацион: {action['fraction']:.1%} от полного блюда".replace(".", ",")
    total_label = "Итого · оценка" if estimated else "Итого"
    if display_recipe_portion:
        total_label = "КБЖУ порции"
    elif recipe:
        total_label = "КБЖУ всего рецепта · оценка" if estimated else "КБЖУ всего рецепта"
    elif estimated and all(i["source"] == "label" for i in items):
        total_label = ("Итого · примерный объём порции" if all(
            (i.get("nutrition_evidence") or {}).get("mass_measured") for i in items)
            else "Итого · примерный вес порции")
    user_energy = any(i.get("source") == "label" or i.get("source_ref") in
                      ("Этикетка пользователя", "Фото этикетки") for i in items)
    show_label_precision = user_energy and (not estimated or all(_calculated_pack_mass(i) for i in items))
    kcal = _number_text(totals["kcal"]) if show_label_precision else f"{totals['kcal']:.0f}"
    if before:
        old_kcal = before["totals"]["kcal"]
        if not isclose(old_kcal, totals["kcal"]):
            old_display = _number_text(old_kcal) if show_label_precision else f"{old_kcal:.0f}"
            if old_display != kcal:
                kcal = f"{old_display} → {kcal}"
    kcal_text = f"\nКкал = {kcal}"
    missing = {key for item in partial_labels for key in item["nutrition_evidence"].get("unknown_macros", [])}
    stated_macros = not estimated and all(item["source"] == "label" for item in items)
    macro_text = "\n" + " · ".join(
        f"{label} = " + ("—" if key in missing else
                         f"{_number_text(totals[key]) if stated_macros else format(totals[key], '.0f')} г")
        for label, key in (("Б", "protein"), ("Ж", "fat"), ("У", "carbs")))
    total_text = f"\n\n{total_label}{kcal_text}{macro_text}"
    change = pending.get("label_change")
    correction = (f"\n\nПо этикетке · {clip_text(plain_ui(change['name']), 65)}: "
                  f"{change['old_kcal']:.0f} → {change['new_kcal']:.0f} ккал за порцию") if change else ""
    if not recipe:
        from foodbot.photo_tools import range_note
        footer = range_note(items) + footer
    ending = correction + share + total_text + footer + rate
    reserved = len(ending.encode("utf-16-le")) // 2
    if recipe:
        add("Сохранить рецепт и записать порцию" if serving else "Сохранить рецепт (в рацион не запишется)", bold=True)
        add("\n" + (action.get("recipe_name") or action.get("description") or "Рецепт"), reserve=reserved)
        add(rate, reserve=reserved - len(rate.encode("utf-16-le")) // 2)
        reserved -= len(rate.encode("utf-16-le")) // 2
        if action.get("yield_g"):
            add(f"\nГотовый выход: {_number_text(action['yield_g'])} г", reserve=reserved)
        if serving:
            add("\n" + serving, reserve=reserved)
        add("\n\n")
    if action.get("intent") == "correct_meal" and before and len(before["items"]) == len(items) >= 3:
        changes = [(old, new) for old, new in zip(before["items"], items, strict=True) if old != new]
        if len(changes) == 1:
            old, new = changes[0]
            if (_draft_item_key(old) == _draft_item_key(new) and old["per100"] == new["per100"]
                    and old["grams"] != new["grams"] and not action.get("remember_dish")):
                add("Исправить порцию", bold=True)
                add("\n" + clip_text(plain_ui(before.get("description", "")), 85))
                add(f"\n{clip_text(plain_ui(new['name']), 85)}: {_item_mass(old)} → {_item_mass(new)}")
                add("\nОстальные позиции без изменений." + ending)
                return "".join(parts) + quote
    add("Состав", bold=True)
    mass_label = _draft_mass_label(pending)
    if mass_label.startswith("Готовая порция:"):
        add("\n" + mass_label.split("\n", 1)[0], reserve=reserved)
    for index, item in enumerate(items):
        mass = _item_mass(item)
        row_budget = max(0, (remaining - reserved) // (len(items) - index))
        detail = len(items) == 1 or (item.get("unit_count") and row_budget >= 150)
        if detail:
            mass = _portion_math(item, mass)
        if old_items:
            key = _draft_item_key(item)
            matches = old_items.get(key, [])
            if len(matches) == 1 and new_item_counts[key] == 1 and _item_mass(matches[0]) != _item_mass(item):
                mass = f"{_item_mass(matches[0])} → {mass}"
        if compact:
            name = clip_text(plain_ui(item["name"]), min(65, max(0, row_budget - len(mass) - 7)))
            add(f"\n• {name} — {mass}", reserve=reserved)
            continue
        provenance = ingredient_provenance(item)
        nutrition, quantity = provenance["nutrition"], provenance.get("quantity")
        proof = item.get("nutrition_evidence") or {}
        if proof.get("product_memory") or proof.get("kind") == "product_memory":
            if unit := (item.get("unit_weight_evidence") or {}).get("grams"):
                quantity = f"из твоих продуктов · {_number_text(unit)} г/шт."
            elif not quantity:
                quantity = "из твоих продуктов"
        if row_budget < 105 and quantity in {"вес оценён", "объём оценён"} and "≈" in mass:
            quantity = None
        published = published_portion(item)
        rate = f"{_energy_rate(item)} · " if detail and not published else ""
        approximate = (_estimated_mass(item) and not published) or (item.get("source") == "estimate" and item not in partial_labels)
        energy = calculate([item])["kcal"]
        item_kcal = f"{'≈' if approximate else ''}{_number_text(energy) if published else f'{energy:.0f}'} ккал"
        suffix = f" — {mass} · {item_kcal} · {rate}{nutrition}" + (f" · {quantity}" if quantity else "")
        name_budget = max(0, row_budget - len(("\n• " + suffix).encode("utf-16-le")) // 2)
        name = clip_text(plain_ui(item["name"]), min(65, name_budget))
        add(f"\n• {name} — {mass} · {item_kcal} · {rate}", reserve=reserved)
        add(nutrition, href=provenance.get("nutrition_url"), reserve=reserved)
        if quantity:
            add(" · ", reserve=reserved)
            add(quantity, href=provenance.get("quantity_url"), reserve=reserved)
    add(correction)
    add(share)
    add("\n\n" + total_label, bold=True)
    add(kcal_text, bold=True)
    add(macro_text)
    add(footer)
    return "".join(parts) + quote
