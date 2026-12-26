from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import re
import time
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any

import httpx

from .catalog import PersonalFoods
from .core import validate_energy
from .processing_trace import note_source
from .product_memory import brands_match, compatible_names, distinctive_label_name

USER_AGENT = "Merka/0.1 (self-hosted nutrition diary)"
SOURCE_BUDGET_SECONDS = 8
OFF_BASE = "https://world.openfoodfacts.org"
OFF_FIELDS = ("code,product_name,product_name_ru,brands,nutriments,nutrition,nutrition_data_per,"
              "quantity,product_quantity,product_quantity_unit")
_STATES = {"raw": "raw", "сырой": "raw", "сырая": "raw", "dry": "raw", "сухой": "raw", "cooked": "cooked", "готовый": "cooked", "готовая": "cooked", "вареный": "cooked", "prepared": "cooked"}
_MEAT_NAMES = r"куриц[ауыей]|курин(?:ое|ая|ые) (?:филе|грудка|бедро|голень|крылья)|мясо|свинин[ауы]|говядин[ауы]|индейк[ауы]|баранин[ауы]"
_MEAT_STATES = r"готов\w*|сыр\w*|варен\w*|отварн\w*|жарен\w*|запечен\w*|тушен\w*"
_GENERIC_MEAT = re.compile(rf"(?:(?:{_MEAT_STATES}) )?(?:{_MEAT_NAMES})(?: (?:{_MEAT_STATES}))?(?: без кожи)?")


def _normal(value: str) -> str:
    return re.sub(r"[^\w%]+", " ", value.lower().replace("ё", "е")).strip()


def _number(value: Any) -> float:
    if value is None or isinstance(value, bool):
        raise ValueError("Неизвестное пищевое значение")
    try:
        result = float(str(value).replace(",", "."))
    except (TypeError, ValueError) as exc:
        raise ValueError("Некорректное пищевое значение") from exc
    if not math.isfinite(result) or result < 0:
        raise ValueError("Некорректное пищевое значение")
    return result


def _per100(values: dict, alcohol_g_per100: float = 0) -> dict[str, float]:
    if not isinstance(values, dict):
        raise ValueError("Нет полных пищевых значений на 100 г")
    result = {key: _number(values.get(key)) for key in ("kcal", "protein", "fat", "carbs")}
    macros = result["protein"] + result["fat"] + result["carbs"]
    if macros > 105 or result["kcal"] > 1000:
        raise ValueError("Противоречивые значения на 100 г")
    validate_energy(result, alcohol_g_per100)
    return result


def _concordant_nutrition(products: list[dict]) -> bool:
    rates = [product["per100"] for product in products]
    calories = [rate["kcal"] for rate in rates]
    if max(calories) - min(calories) > max(15, .08 * sum(calories) / len(calories)):
        return False
    for key in ("protein", "fat", "carbs"):
        amounts = [rate[key] for rate in rates]
        if max(amounts) - min(amounts) > 2:
            return False
    return True


def generic_meat_estimate(item: dict) -> bool:
    if (any(item.get(field) for field in ("brand", "venue", "barcode", "user_label"))
            or not _GENERIC_MEAT.fullmatch(_normal(str(item.get("name") or "")))):
        return False
    try:
        _per100(item.get("per100"), item.get("alcohol_g_per100") or 0)
    except ValueError:
        return False
    return True


def _new_nutrition(product: dict) -> dict | None:
    nutrition = product.get("nutrition")
    if not isinstance(nutrition, dict):
        return None
    selected = nutrition.get("aggregated_set")
    if not isinstance(selected, dict) or selected.get("per") != "100g":
        return None
    nutrients = selected.get("nutrients", {})
    if not isinstance(nutrients, dict):
        return None

    def value(name: str, unit: str) -> float:
        entry = nutrients.get(name)
        if not isinstance(entry, dict) or entry.get("unit") != unit or entry.get("source") == "estimate" or entry.get("modifier"):
            raise ValueError("Нет точного значения нутриента")
        return _number(entry.get("value"))

    try:
        if "energy-kcal" in nutrients:
            kcal = value("energy-kcal", "kcal")
        elif "energy-kj" in nutrients:
            kcal = value("energy-kj", "kJ") / 4.184
        else:
            kcal = value("energy", "kJ") / 4.184
        values = _per100({"kcal": kcal, "protein": value("proteins", "g"), "fat": value("fat", "g"), "carbs": value("carbohydrates", "g")})
    except (TypeError, ValueError):
        return None
    return {"per100": values, "preparation": selected.get("preparation", "as_sold")}


def normalize_off(product: dict, expected_code: str | None = None) -> dict | None:
    if not isinstance(product, dict):
        return None
    code = str(product.get("code", ""))
    if not re.fullmatch(r"\d{8,14}", code) or expected_code is not None and code != expected_code:
        return None
    name = product.get("product_name_ru") or product.get("product_name")
    if not isinstance(name, str) or not name.strip():
        return None
    normalized = _new_nutrition(product)
    if normalized is None:
        if isinstance(product.get("nutrition"), dict) and product["nutrition"].get("aggregated_set"):
            return None
        nutrients = product.get("nutriments")
        if not isinstance(nutrients, dict) or not nutrients:
            return None
        try:
            if nutrients.get("energy-kcal_100g") is not None:
                kcal = _number(nutrients["energy-kcal_100g"])
            else:
                kj = nutrients.get("energy-kj_100g")
                if kj is None:
                    kj = nutrients.get("energy_100g")
                kcal = _number(kj) / 4.184
            normalized = {"per100": _per100({"kcal": kcal, "protein": nutrients.get("proteins_100g"), "fat": nutrients.get("fat_100g"), "carbs": nutrients.get("carbohydrates_100g")}), "preparation": "as_sold"}
        except (TypeError, ValueError):
            return None
    brands = product.get("brands", "")
    result = {
        "name": name.strip()[:250],
        "grams": 100.0,
        "per100": normalized["per100"],
        "source": "off",
        "source_ref": f"{OFF_BASE}/product/{code}",
        "assumptions": ["Open Food Facts: данные сообщества, сверь с упаковкой."],
        "barcode": code,
        "brands": str(brands)[:250],
        "preparation": normalized["preparation"],
    }
    units = {"г": ("package_grams", 1), "g": ("package_grams", 1),
             "кг": ("package_grams", 1000), "kg": ("package_grams", 1000),
             "мл": ("package_volume_ml", 1), "ml": ("package_volume_ml", 1),
             "л": ("package_volume_ml", 1000), "l": ("package_volume_ml", 1000)}
    amount = product.get("product_quantity")
    unit = str(product.get("product_quantity_unit") or "").strip().lower()
    if amount is None or unit not in units:
        printed = re.fullmatch(r"\s*(\d+(?:[.,]\d+)?)\s*(кг|г|kg|g|мл|ml|л|l)\s*℮?\s*",
                               str(product.get("quantity") or "").lower())
        if not printed:
            return result
        amount, unit = printed.groups()
    field, multiplier = units[unit]
    try:
        total = _number(amount) * multiplier
    except ValueError:
        return result
    if 0 < total <= 20000:
        result[field] = total
    return result


def _matches_preparation(item, product):
    state = _STATES.get(_normal(str(item.get("state", ""))))
    if product.get("preparation") == "prepared":
        return state == "cooked"
    return product.get("preparation") == "as_sold" and state != "cooked"


class FoodSources:
    def __init__(self, client: httpx.AsyncClient, catalog: PersonalFoods | None = None):
        self.client = client
        self.catalog = catalog
        self._cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._requests: dict[str, deque[float]] = {"barcode": deque(), "search": deque()}
        data_path = Path(__file__).with_name("data") / "foods.json"
        self.reference = json.loads(data_path.read_text(encoding="utf-8"))["foods"]
        self._reference_aliases = {}
        self._prepared_defaults = {}
        for entry in self.reference:
            for alias in {_normal(alias) for alias in (*entry["aliases"], entry["name"])}:
                self._reference_aliases.setdefault(alias, []).append(entry)
            if default := entry.get("prepared_default"):
                for alias in default["aliases"]:
                    self._prepared_defaults[_normal(alias)] = entry

    def _cached(self, key: str) -> tuple[bool, Any]:
        found = self._cache.get(key)
        if found is not None and found[0] > time.monotonic():
            self._cache.move_to_end(key)
            return True, copy.deepcopy(found[1])
        self._cache.pop(key, None)
        return False, None

    def _remember(self, key: str, value: Any) -> Any:
        self._cache[key] = (time.monotonic() + (86400 if value else 300), copy.deepcopy(value))
        self._cache.move_to_end(key)
        while len(self._cache) > 256:
            self._cache.popitem(last=False)
        return value

    def _admit(self, kind: str) -> bool:
        now = time.monotonic()
        recent = self._requests[kind]
        while recent and recent[0] <= now - 60:
            recent.popleft()
        if len(recent) >= (14 if kind == "barcode" else 9):
            return False
        recent.append(now)
        return True

    async def barcode(self, code: str, *, fresh: bool = False) -> dict | None:
        code = str(code).strip()
        if not re.fullmatch(r"\d{8,14}", code):
            return None
        cache_key = "barcode:" + code
        hit, value = self._cached(cache_key) if not fresh else (False, None)
        if hit:
            return value
        if not self._admit("barcode"):
            return None
        try:
            response = await self.client.get(f"{OFF_BASE}/api/v3.6/product/{code}.json", params={"fields": OFF_FIELDS}, headers={"User-Agent": USER_AGENT}, timeout=SOURCE_BUDGET_SECONDS)
            response.raise_for_status()
            if len(response.content) > 2_000_000:
                return None
            payload = response.json()
            product = payload.get("product") if isinstance(payload, dict) else None
            result = normalize_off(product, code)
        except (httpx.HTTPError, ValueError, TypeError):
            result = None
        return result if fresh else self._remember(cache_key, result)

    async def search(self, query: str, *, fresh: bool = False) -> list[dict]:
        query = query.strip()
        if not query or len(query) > 160 or self.client is None:
            return []
        cache_key = "search:" + _normal(query)
        hit, value = self._cached(cache_key) if not fresh else (False, None)
        if hit:
            return value
        if not self._admit("search"):
            return []
        try:
            response = await self.client.get(f"{OFF_BASE}/cgi/search.pl", params={"search_terms": query, "lc": "ru", "cc": "ru", "search_simple": 1, "action": "process", "json": 1, "page_size": 10, "fields": OFF_FIELDS}, headers={"User-Agent": USER_AGENT}, timeout=SOURCE_BUDGET_SECONDS)
            response.raise_for_status()
            if len(response.content) > 2_000_000:
                return []
            payload = response.json()
            products = payload.get("products", []) if isinstance(payload, dict) else []
            result = [item for p in products[:10] if (item := normalize_off(p)) is not None] if isinstance(products, list) else []
        except (httpx.HTTPError, ValueError, TypeError):
            try:
                response = await self.client.get("https://search.openfoodfacts.org/search", params={"q": query, "page_size": 10}, headers={"User-Agent": USER_AGENT}, timeout=SOURCE_BUDGET_SECONDS)
                response.raise_for_status()
                if len(response.content) > 2_000_000:
                    return []
                payload = response.json()
                products = payload.get("hits", []) if isinstance(payload, dict) else []
                result = []
                for product in products[:10] if isinstance(products, list) else []:
                    if isinstance(product, dict) and isinstance(product.get("brands"), list):
                        product = {**product, "brands": ", ".join(str(b).split(":", 1)[-1] for b in product["brands"])}
                    if (item := normalize_off(product)) is not None:
                        result.append(item)
            except (httpx.HTTPError, ValueError, TypeError):
                result = []
        return result if fresh else self._remember(cache_key, result)

    async def search_perek(self, query: str) -> list[dict]:
        key = os.environ.get("PEREK_API_KEY", "").strip()
        if not key or len(query.strip()) < 2 or self.client is None:
            return []
        cache_key = "perek:" + _normal(query)
        hit, value = self._cached(cache_key)
        if hit:
            return value
        try:
            response = await self.client.get("https://perek.us/api/v1/foods/search",
                params={"q": query[:160], "limit": 10}, headers={"X-Api-Key": key}, timeout=SOURCE_BUDGET_SECONDS)
            response.raise_for_status()
            if len(response.content) > 2_000_000:
                return []
            data = response.json()
            if not isinstance(data, dict) or data.get("similar"):
                return []
            result = []
            for product in data.get("foods", [])[:10]:
                if not isinstance(product, dict) or product.get("unit") != "г":
                    continue
                brand = product.get("brand") or {}
                url = product.get("url")
                if (not isinstance(brand, dict) or not isinstance(product.get("name"), str)
                        or not isinstance(url, str) or not url.startswith("https://perek.us/food/")):
                    continue
                try:
                    values = _per100(product.get("per100"))
                except ValueError:
                    continue
                result.append({"name": product["name"], "brands": brand.get("name") or "",
                               "per100": values, "source": "reference", "source_ref": url,
                               "preparation": "as_sold", "assumptions": ["Данные: perek.us"]})
            return self._remember(cache_key, result)
        except (httpx.HTTPError, ValueError, TypeError):
            return []

    async def search_usda(self, query: str) -> list[dict]:
        key = os.environ.get("USDA_API_KEY", "").strip()
        if not key or len(query.strip()) < 2 or self.client is None:
            return []
        cache_key = "usda:" + _normal(query)
        hit, value = self._cached(cache_key)
        if hit:
            return value
        try:
            response = await self.client.get("https://api.nal.usda.gov/fdc/v1/foods/search",
                params={"query": query[:160], "dataType": "Branded", "pageSize": 10},
                headers={"X-Api-Key": key}, timeout=SOURCE_BUDGET_SECONDS)
            response.raise_for_status()
            if len(response.content) > 2_000_000:
                return []
            data = response.json()
            result = []
            for product in data.get("foods", [])[:10] if isinstance(data, dict) else []:
                if not isinstance(product, dict) or product.get("dataType") != "Branded":
                    continue
                name, food_id = product.get("description"), product.get("fdcId")
                if not isinstance(name, str) or type(food_id) is not int or food_id <= 0:
                    continue
                nutrients = product.get("foodNutrients") or []
                mapped = {n.get("nutrientId"): n for n in nutrients if isinstance(n, dict)}
                try:
                    entries = [mapped[n] for n in (1008, 1003, 1004, 1005)]
                    if [str(n.get("unitName", "")).upper() for n in entries] != ["KCAL", "G", "G", "G"]:
                        continue
                    values = _per100(dict(zip(("kcal", "protein", "fat", "carbs"),
                                              (n.get("value") for n in entries), strict=True)))
                except (KeyError, ValueError):
                    continue
                result.append({"name": name, "brands": product.get("brandName") or product.get("brandOwner") or "",
                    "per100": values, "source": "reference", "source_ref": f"https://fdc.nal.usda.gov/food-details/{food_id}/nutrients",
                    "preparation": "as_sold", "assumptions": ["Данные USDA FoodData Central."]})
            return self._remember(cache_key, result)
        except (httpx.HTTPError, ValueError, TypeError):
            return []

    async def _catalog_search(self, lookup: str, deadline: float) -> list[list[dict]]:
        tasks = [asyncio.create_task(search(lookup)) for search in (self.search_perek, self.search_usda, self.search)]
        try:
            done, _ = await asyncio.wait(tasks, timeout=max(0, deadline - asyncio.get_running_loop().time()))
            return [task.result() if task in done else [] for task in tasks]
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _reference_entry(self, item: dict) -> dict | None:
        name = _normal(str(item.get("name", "")))
        state = _STATES.get(_normal(str(item.get("state", ""))))
        candidates = []
        for entry in self._reference_aliases.get(name, []):
            if state is not None and state != entry["state"]:
                continue
            if state is None and entry.get("requires_state") and name in entry.get("ambiguous_aliases", []):
                continue
            candidates.append(entry)
        return candidates[0] if len(candidates) == 1 else None

    def _reference(self, item: dict) -> dict | None:
        entry = self._reference_entry(item)
        if entry is not None:
            return {"per100": _per100(entry["per100"]), "source": "reference", "source_ref": entry["source_ref"],
                    "assumptions": [entry["note"]] if entry.get("note") else []}
        if item.get("prepared_default"):
            entry = self._prepared_defaults.get(_normal(item["name"]))
            if entry is not None:
                return {"per100": _per100(entry["per100"]), "source": "estimate", "source_ref": entry["source_ref"],
                        "assumptions": [entry["prepared_default"]["note"]]}
        return None

    def measured_items(self, text: str) -> list[dict]:
        if "?" in text:
            return []
        text = re.sub(
            r"^(?:(?:на\s+)?(?:завтрак|обед|ужин|перекус)(?:\s*[:,—–-]\s*|\s+))?"
            r"(?:(?:я\s+)?(?:съел[аи]?|поел[аи]?)\s+)?",
            "", text.strip().rstrip(".!"), flags=re.I,
        )
        text = re.sub(r"\bжирност[ьи]\s+(?:и\s+)?(?=\d+(?:[.,]\d+)?\s*%)", "", text, flags=re.I)
        clauses = re.split(r"\s+и\s+|,(?!\d)\s*|;\s*|\n\s*", text, flags=re.I)
        if not 1 <= len(clauses) <= 6:
            return []
        mass = r"(\d+(?:[.,]\d+)?)\s*(?:г|грамм(?:а|ов)?)"
        items = []
        for clause in clauses:
            leading = re.fullmatch(mass + r"\.?\s+(.+)", clause, flags=re.I)
            trailing = re.fullmatch(r"(.+?)\s+" + mass, clause, flags=re.I)
            if leading:
                amount, name = leading.groups()
            elif trailing:
                name, amount = trailing.groups()
            else:
                return []
            entry = self._reference_entry({"name": name})
            grams = float(amount.replace(",", "."))
            if not 0 < grams <= 20000:
                return []
            if entry:
                item = {"name": entry["name"], "state": entry["state"], "per100": entry["per100"]}
            elif default := self._prepared_defaults.get(_normal(name)):
                item = {"name": default["prepared_default"]["name"], "state": "unknown", "per100": default["per100"]}
            else:
                return []
            items.append({**item, "grams": grams, "portion_estimated": False})
        return items

    async def resolve(self, item: dict) -> dict:
        result = copy.deepcopy(item)
        result.pop("prepared_default", None)
        if item.get("user_label") is True:
            result.update(per100=_per100(item.get("per100", {}), item.get("alcohol_g_per100") or 0), source="label", source_ref="Этикетка: значения пользователя")
            return result
        saved = self.catalog.lookup_recipe(item) if self.catalog is not None else None
        if saved is not None:
            result.update({k: saved[k] for k in ("per100", "source", "source_ref", "nutrition_evidence", "alcohol_g_per100") if k in saved})
            result["assumptions"] = list(item.get("assumptions") or []) + ["Сохранённый домашний рецепт."]
            return result
        code = item.get("barcode")
        brand = str(item.get("brand") or item.get("venue") or "").strip()
        deadline = asyncio.get_running_loop().time() + SOURCE_BUDGET_SECONDS - 0.1
        if code:
            try:
                async with asyncio.timeout_at(deadline):
                    found = await self.barcode(str(code))
            except TimeoutError:
                found = None
            if found is not None:
                brands = [b for b in found.get("brands", "").split(",") if b.strip()]
                if _matches_preparation(item, found) and (not brand or not brands or any(brands_match(brand, b) for b in brands)):
                    note_source(item.get("name"), "barcode", "accepted")
                    result.update({k: found[k] for k in ("per100", "source", "source_ref")})
                    result["assumptions"] = list(item.get("assumptions") or []) + found["assumptions"]
                    return result
            note_source(item.get("name"), "barcode", "identity_mismatch" if found else "not_found")
        reference = self._reference(item) if not any(item.get(key) for key in ("brand", "venue")) else None
        if reference is not None:
            result.update({k: reference[k] for k in ("per100", "source", "source_ref")})
            result["assumptions"] = list(item.get("assumptions") or []) + reference["assumptions"]
            return result
        query = str(item.get("name", "")).strip()
        commercial_name = distinctive_label_name(query) or bool(re.search(r"\b[a-zA-Z]{3,}\b", query))
        if (brand or code or commercial_name) and query and deadline > asyncio.get_running_loop().time():
            lookup = (query + " " + brand).strip()
            results = await self._catalog_search(lookup, deadline)
            for source, products in zip(("perek", "usda", "off"), results, strict=True):
                candidates = []
                for product in products:
                    brands = product.get("brands", "").split(",")
                    matched_brand = next((candidate.strip() for candidate in brands if brands_match(brand, candidate)), "")
                    if ((brand and not matched_brand) or not _matches_preparation(item, product)
                            or (code and product.get("barcode") != code)):
                        continue
                    possible_brands = [matched_brand] if brand else [b.strip() for b in brands if b.strip()]
                    if compatible_names(product["name"], query, brand, catalog=True) or any(
                        compatible_names(product["name"], query, maker, catalog=True) for maker in possible_brands
                    ):
                        candidates.append(product)
                note_source(query, source, "candidate_match" if candidates else "identity_mismatch" if products else "not_found")
                if not candidates:
                    continue
                if len(candidates) > 1 and not _concordant_nutrition(candidates):
                    note_source(query, "catalogs", "ambiguous_variants")
                    break
                found = max(candidates, key=lambda match: sum(bool(match.get(field)) for field in (
                    "barcode", "package_grams", "package_volume_ml",
                )))
                note_source(query, source, "accepted")
                result.update({k: found[k] for k in ("per100", "source", "source_ref")})
                if brand and found.get("barcode"):
                    result["barcode"] = found["barcode"]
                result["assumptions"] = list(item.get("assumptions") or []) + found["assumptions"]
                return result
        estimated = item.get("per100")
        result.update(per100=_per100(estimated, item.get("alcohol_g_per100") or 0) if estimated is not None else None,
                      source="estimate", source_ref="Оценка модели; карточка продукта не подтверждена")
        result["assumptions"] = list(item.get("assumptions") or [])
        if code:
            result["assumptions"].append("Карточку по штрихкоду не удалось подтвердить для указанного состояния продукта.")
        return result
