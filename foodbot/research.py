from __future__ import annotations

import asyncio
import base64
import json
import re
import unicodedata
from urllib.parse import unquote, unquote_plus, urlsplit, urlunsplit

from pydantic import Field, ValidationError

from foodbot.core import NUTRIENTS, validate_energy
from foodbot.label_correction import LABEL_SYSTEM, LabelReading, _corrected_item
from foodbot.llm import Macros, NutritionBatch, NutritionEvidence, ProviderError, clean_query
from foodbot.processing_trace import note_source, stage
from foodbot.product_memory import (
    _brand_key,
    _stem,
    brand_mentioned,
    brands_match,
    compatible_names,
    distinctive_label_name,
    grounded_name_matches,
)
from foodbot.sources import generic_meat_estimate
from foodbot.web_search import VK_ARTICLE_HOSTS, manufacturer_catalog, public_url

DOCUMENT_BUDGET_BYTES = 48000
ROSTAGROKOMPLEKS_CONDENSED_CURD = (
    "https://rostagrokomplex.ru/catalog/syrok-tvorozhnyj-glazirovannyj-v-molochnom-shokolade-"
    "s-molokom-sgushhennym-varenym-a-rostagrokompleks-massovaya-dolya-zhira-26/"
)
ROSTAGROEXPORT_CONDENSED_CURD = "https://rostagrokomplex.ru/catalog/syrok-tvorozhnyj-glazirovannyj-s-varyonkoj/"
_NUTRITION_MARKERS = re.compile(
    r"пищев\w*|энергетич\w*|ккал|kcal|белк\w*|protein\w*|жир\w*|\bfat\b|углевод\w*|carbohydrat\w*|\bбжу\b|(?:на|per)\s*100",
    re.I,
)
_TABLE_HEADING = re.compile(
    r"(?:\bб\b[\s/|,:·]+\bж\b[\s/|,:·]+\bу\b|белк\w*.{0,70}жир\w*.{0,70}углевод\w*"
    r"|protein.{0,70}fat.{0,70}carb)", re.I | re.S,
)


def _search_term(word):
    return _brand_key((_stem(word.lower().replace("ё", "е")),))


def nutrition_fragments(text: str, max_bytes: int, *, queries=()) -> str:
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    terms = {_search_term(word) for query in queries for word in re.findall(r"[^\W_]+", query)
             if len(word) >= 3 or word.isdecimal()}
    tokens = [(match.start(), match.end(), _search_term(match[0]))
              for match in re.finditer(r"[^\W_]+", text)] if terms else []
    windows = {}
    headings = list(_TABLE_HEADING.finditer(text))

    def window(start, end):
        return max(0, start - 450), min(len(text), end + 450)

    for index, (start, end, term) in enumerate(tokens):
        if term in terms:
            nearby = {part for _, _, part in tokens[max(0, index - 8):index + 9]} & terms
            windows[window(start, end)] = (len(nearby), bool(_NUTRITION_MARKERS.search(text[max(0, start-150):end+180])))
    for match in _NUTRITION_MARKERS.finditer(text):
        windows.setdefault(window(match.start(), match.end()), (0, False))

    selected = [(0, min(400, len(text)))]
    for start, end in sorted(windows, key=windows.get, reverse=True):
        if any(start < right and end > left for left, right in selected[1:]):
            continue
        if windows[(start, end)][0]:
            heading = next((h for h in reversed(headings) if h.start() < start), None)
            if heading and not any(left <= heading.start() < right for left, right in selected):
                selected.append((heading.start(), min(start, heading.end() + 55)))
        selected.append((start, end))
        if sum(right - left for left, right in selected) * 2 >= max_bytes:
            break
    return " … ".join(text[left:right] for left, right in selected).encode("utf-8")[:max_bytes].decode(
        "utf-8", errors="ignore")


def bounded_documents(documents: list[dict], *, ingredients=()) -> list[dict]:
    unique = {}
    for document in documents:
        if not (document.get("body") or document.get("title")):
            continue
        document = {**document, "body": document.get("body") or document["title"]}
        key = source_key(document["uri"]) or document["uri"]
        existing = unique.get(key)
        if existing is None or (existing.get("search_snippet_only", False), -len(existing["body"])) > (
                document.get("search_snippet_only", False), -len(document["body"])):
            unique[key] = document
    values = sorted(unique.values(), key=lambda doc: (bool(doc.get("search_snippet_only")), "product_index" not in doc))[:12]

    def weight(doc):
        return 1 if doc.get("search_snippet_only") else 6 if "product_index" in doc else 3

    total_weight = sum(map(weight, values))
    remaining = DOCUMENT_BUDGET_BYTES - 2
    result = []
    for doc in values:
        share = remaining * weight(doc) // total_weight
        total_weight -= weight(doc)
        fields = {key: value for key, value in doc.items() if key != "body"}
        index = doc.get("product_index")
        targets = [ingredients[index]] if type(index) is int and 0 <= index < len(ingredients) else ingredients
        queries = [item["name"] for item in targets if item.get("name")]
        overhead = len(json.dumps({**fields, "body": ""}, ensure_ascii=False).encode("utf-8")) + 2
        if share <= overhead:
            continue
        body = nutrition_fragments(doc["body"], share - overhead, queries=queries)
        escaped = len(json.dumps(body, ensure_ascii=False).encode("utf-8")) - 2
        if escaped + overhead > share:
            body = body.encode("utf-8")[:max(0, share - overhead - (escaped - len(body.encode("utf-8"))))].decode(
                "utf-8", errors="ignore")
        if body:
            row = {**fields, "body": body}
            result.append(row)
            remaining -= len(json.dumps(row, ensure_ascii=False).encode("utf-8")) + 2
    return result


def normalized(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).lower().replace("ё", "е").split())


class WebLabelReading(LabelReading):
    printed_brand: str = Field(default="", max_length=120)
    printed_name: str = Field(default="", max_length=240)


def source_key(uri):
    if not isinstance(uri, str) or not public_url(uri):
        return ""
    url = urlsplit(uri)
    if ((url.hostname or "").removeprefix("www.").removeprefix("m.") in VK_ARTICLE_HOSTS
            and (path := unquote(url.path)).startswith("/@")):
        return "https://vk.com" + path.rstrip("/")
    parts = [part for part in url.query.split("&")
             if not unquote_plus(part.partition("=")[0]).casefold().startswith("utm_")]
    return urlunsplit((url.scheme, url.netloc, url.path, "&".join(parts), url.fragment))


def source_document(documents, uri):
    key = source_key(uri)
    return next((doc for doc in documents if key and key in (
        source_key(doc.get("uri")), source_key(doc.get("retrieved_uri"))
    )), None)


def matches_basis(quote: str, basis: str) -> bool:
    units = {"per100g": r"(?:г\b|g\b|грамм\w*|grams?\b)",
             "per100ml": r"(?:мл\b|ml\b|миллилитр\w*|millilit(?:er|re)s?\b)"}
    prefix = r"(?:на|\bв|per|/|(?:энергетическая|пищевая)\s+ценность\s*[:(]?\s*(?:в)?)\s*100\s*"
    return basis in units and bool(re.search(prefix + units[basis], quote) or
        re.search(r"(?<![\d.,])100\s*" + units[basis] + r"\s+(?:продукта|напитка)\b", quote))


def matches_portion(quote: str, grams: float | None) -> bool:
    if not grams or matches_basis(quote, "per100g") or matches_basis(quote, "per100ml"):
        return False
    serving = r"(?:порци[яию]|(?:1|одна)\s+шт(?:ука)?\.?|portion|serving(?: size)?)"
    mass = r"(\d+(?:[.,]\d+)?)\s*(?:г\b|g\b|грамм\w*|grams?\b)"
    bases = re.findall(rf"\b{serving}\s*(?:(?:весом|массой|составляет|of)\s*)?[:(=–—-]?\s*{mass}", quote)
    bases += re.findall(rf"\b(?:на|per)\s+{mass}", quote)
    return bool(bases) and all(abs(float(n.replace(",", ".")) - grams) < .005 for n in bases)


def menu_row_has_mass(quote, grams, body):
    row = re.search(r"[^\d]\s+(\d+(?:[.,]\d+)?)(?:\s*г\b)?(?:\s*\|?\s+\d+(?:[.,]\d+)?){4}\s*$", quote)
    if not row or abs(float(row[1].replace(",", ".")) - grams) >= .005:
        return False
    header = r"(?:вес|масса)\s+(?:порции|блюда)[^\d]{0,20}(?:ккал|калори|белк|бжу)"
    return bool(re.search(header, normalized(body)))


_SERVING_BASIS = re.compile(r"\b(?:(?:на|за|в)\s+(?:(?:1|одну?|одной)\s+)?порци[юия]|per\s+serving)\b")


def nutrition_section(quote: str, basis: str, portion_g: float | None) -> str:
    groups = {}
    current = None
    heading = r"(?:на|в|per)\s+(?:\d|порци|serving)|(?:порция|serving(?: size)?)\s*[:(]?\s*\d"
    separator = rf";|[.,|]\s+(?=(?:\d+(?:[.,]\d+)?\s*(?:ккал|kcal)\s+)?(?:{heading}))"
    for clause in re.split(separator, quote):
        if matches_basis(clause, "per100g"):
            current = "per100g"
        elif matches_basis(clause, "per100ml"):
            current = "per100ml"
        elif matches_portion(clause, portion_g) or re.search(r"\b(?:на\s+порцию|порция|per serving|serving size)\b", clause):
            current = "portion"
        if current:
            groups.setdefault(current, []).append(clause)
    return "; ".join(groups.get(basis, [])) if len(groups) > 1 else quote


def retrieved_quote(quote, source):
    if source.get("search_snippet_only"):
        return False
    body = normalized(str(source.get("body") or ""))
    compact = re.sub(r"[^\w.,%]", "", quote)
    return bool(compact and compact in re.sub(r"[^\w.,%]", "", body))


_MACRO_LABELS = {"protein": r"бел(?:ки|ка|ков|ок)|proteins?", "fat": r"жир(?:ы|а|ов)?|(?:total )?fat",
                 "carbs": r"углевод(?:ы|а|ов)?|carbohydrates?"}
_COMPACT_MACRO_LABELS = dict(zip(_MACRO_LABELS, "бжу", strict=True))
_DECIMAL_VALUE = r"(\d+(?:[.,]\d+)?)"
_COMPACT_MACROS = re.compile(
    r"\b(?:бжу|б\s*/\s*ж\s*/\s*у)\s*[:=—–-]?\s*" + r"\s*/\s*".join([_DECIMAL_VALUE] * 3)
)
_TABLE_COLS = {"kcal": r"ккал|kcal|калории|калорийность", **{
    key: rf"{pattern}|{_COMPACT_MACRO_LABELS[key]}" for key, pattern in _MACRO_LABELS.items()
}}
_TABLE_COL = "(?:" + "|".join(_TABLE_COLS.values()) + ")"
_TABLE_SEP = r"[\s,;:|]+"
_TABLE_CELL = r"(\d+(?:[.,]\d+)?)(?:\s*(?:ккал|kcal|г|g)\b)?"


def menu_dish_name(name, category):
    name = normalized(name)
    if category:
        name = re.sub(rf"^{re.escape(normalized(category))}\b\s*", "", name) or name
    return re.sub(r"\b(?:на\s+([а-я-]+)\s+тесте|с\s+([а-я-]+)\s+тестом)\b",
                  lambda match: f"{match[1] or match[2]} тесто", name)
_TABLE_ROW = re.compile(
    r"(?<!\w)(" + _TABLE_SEP.join([rf"\b{_TABLE_COL}\b"] * 4) + r")" +
    _TABLE_SEP + _TABLE_SEP.join([_TABLE_CELL] * 4) + r"(?![\d.,]\d)")


def table_columns_match(quote: str, values: dict) -> bool:
    headers = list(re.finditer(r"(?<!\w)" + _TABLE_SEP.join([rf"\b{_TABLE_COL}\b"] * 4), quote))
    rows = []
    cells = re.compile(r"(?<![\d.,])" + _TABLE_SEP.join([_TABLE_CELL] * 4) + r"(?![\d.,]\d)")
    for i, header in enumerate(headers):
        keys = [next(k for k, pattern in _TABLE_COLS.items() if re.fullmatch(pattern, h))
                for h in re.findall(rf"\b{_TABLE_COL}\b", header[0])]
        if len(set(keys)) != 4:
            continue
        section = quote[header.end():headers[i + 1].start() if i + 1 < len(headers) else len(quote)]
        for row in re.split(r"[;\n]|(?<=\s)на\s+(?=\d|порци)", section):
            matches = list(cells.finditer(row))
            # The nutritional columns are the final four values, after size/weight.
            if matches:
                tail = list(re.finditer(_TABLE_CELL, row))
                if len(tail) >= 4:
                    rows.append(dict(zip(keys, (float(n[1].replace(",", ".")) for n in tail[-4:]), strict=True)))
    return not rows or any(all(abs(row[key] - values[key]) < .005 for key in values) for row in rows)


def printed_calories(quote: str) -> list[float]:
    digits = r"(\d+(?:[.,]\d+)?)"
    printed = re.findall(rf"(?<![\w.,-]){digits}\s*(?:ккал|kcal)\b", quote)
    if not printed and not _TABLE_ROW.search(quote):
        printed = re.findall(rf"(?<![/\w])(?:ккал|kcal)\b\s*[:=—–-]?\s*{digits}(?!\d|[.,]\d|\s*/)", quote)
    return [float(n.replace(",", ".")) for n in printed]


def generic_dish(name: str) -> bool:
    words = re.findall(r"[a-zа-я]+", normalized(name))
    generic = {"бургер", "burger",
               "готовый", "готовое", "жареный", "из", "в", "ресторан", "ресторана"}
    return bool(words) and all(word in generic for word in words)


RESEARCH_BUDGET_SECONDS = 90
GROUNDING_BUDGET_SECONDS = 65
EXTRACTION_BUDGET_SECONDS = 45


def needs_weight(item, result):
    evidence = result.get("nutrition_evidence") or {}
    if (item.get("need_weight") is False or not item.get("portion_estimated", True)
            or not (item.get("unit_count") or item.get("venue")) or item.get("volume_ml")
            or result.get("unit_weight_evidence") or result.get("portion_refined")
            or evidence.get("estimated_basis") or evidence.get("nutrition_basis") == "per100ml"):
        return False
    name = item.get("name") or ""
    words = re.findall(r"[^\W\d_]{3,}", name)
    return bool(item.get("need_weight") or any(item.get(k) for k in ("brand", "venue", "barcode", "lookup_query"))
                or distinctive_label_name(name) or len(words) >= 2)


class NutritionResearch:
    def __init__(self, interpreter, web_search):
        self.interpreter = interpreter
        self.web_search = web_search

    @staticmethod
    def _estimate(item: dict, reason: str) -> dict:
        try:
            macros = Macros.model_validate(item.get("per100"))
            validate_energy(macros.model_dump(), item.get("alcohol_g_per100") or 0)
        except (ValidationError, ValueError):
            return {"clarification": "Не нашёл проверяемые КБЖУ этого варианта. Пришли фото этикетки/меню "
                    "или состав и примерный вес — сделаю оценку с подтверждением."}
        return {**item, "per100": macros.model_dump(), "source": "estimate", "source_ref": None,
                "needs_confirmation": True,
                "assumptions": list(item.get("assumptions", []))[:6] + [reason]}

    async def resolve_many(self, ingredients: list[dict], text: str, context: dict | None = None) -> list[dict]:
        try:
            async with asyncio.timeout(RESEARCH_BUDGET_SECONDS):
                return await self._resolve_many(ingredients, text, context)
        except TimeoutError:
            return [dict(item) if item.get("need_nutrition") is False
                    else self._estimate(item, "Поиск источника занял слишком много времени.")
                    for item in ingredients]

    async def _resolve_many(self, ingredients: list[dict], text: str, context: dict | None) -> list[dict]:
        direct = [index for index, item in enumerate(ingredients)
                  if item.get("need_nutrition") is not False and self._is_rostagrokompleks_condensed_curd(item)]
        if not direct:
            return await self._search_batch(ingredients, text, context)
        other = [index for index in range(len(ingredients)) if index not in direct]
        official, searched = await asyncio.gather(
            self._official_condensed_curd(),
            self._search_batch([ingredients[index] for index in other], text, context),
        )
        results = dict(zip(other, searched, strict=True))
        if official is None:
            fallback = await self._search_batch([ingredients[index] for index in direct], text, context)
            results.update(zip(direct, fallback, strict=True))
        else:
            weight, evidence = official
            values = self._validated_macros(evidence.macros.model_dump(), evidence) if evidence.macros else None
            for index in direct:
                item = ingredients[index]
                result = self._resolved(item, evidence, values, "manufacturer") if values else self._estimate(
                    item, "Производитель подтвердил массу, КБЖУ остались оценкой.")
                self._apply_unit_weight(item, result, {"grams": weight, "source_url": evidence.source_url})
                results[index] = result
        return [results[index] for index in range(len(ingredients))]

    @staticmethod
    def _is_rostagrokompleks_condensed_curd(item):
        brand = re.sub(r"[^а-я]", "", normalized(str(item.get("brand") or "")))
        name = normalized(str(item.get("name") or ""))
        return (brand in {"ростагрокомплекс", "аростагрокомплекс"} and not item.get("user_label")
                and not item.get("barcode") and "сырок" in name and bool(re.search(r"сгущ[её]|варенк", name))
                and not re.search(r"суфле|белом шоколаде|темном шоколаде|двойн|мини", name))

    async def _official_condensed_curd(self):
        try:
            document = await self.web_search.fetch(ROSTAGROKOMPLEKS_CONDENSED_CURD)
        except (TimeoutError, OSError, ProviderError, ValueError):
            return None
        if not isinstance(document, dict) or document.get("retrieved_uri", document.get("uri")) != ROSTAGROKOMPLEKS_CONDENSED_CURD:
            return None
        product = normalized(document.get("body", "")).partition("вернуться в каталог ")[2]
        weight = re.match(r"ростагрокомплекс сырок [^.]+«а\.ростагрокомплекс».*?масса нетто (\d+(?:[.,]\d+)?) г\b", product)
        if not weight:
            return None
        values = re.search(r"пищевая ценность жира\s*[-–—:]\s*([\d,.]+)\s*г.*?белка\s*[-–—:]\s*([\d,.]+)"
                           r"\s*г.*?углеводов\s*[-–—:]\s*([\d,.]+)\s*г.*?энергетическая ценность "
                           r"[\d,.]+\s*кдж\s*/\s*([\d,.]+)\s*ккал", product)
        try:
            macros = Macros.model_validate(dict(zip(("fat", "protein", "carbs", "kcal"),
                (float(x.replace(",", ".")) for x in values.groups()), strict=True))).model_dump() if values else None
        except (ValidationError, ValueError):
            macros = None
        weight_g = float(weight[1].replace(",", "."))
        if not 0 < weight_g <= 20000:
            return None
        return weight_g, NutritionEvidence(source_url=ROSTAGROKOMPLEKS_CONDENSED_CURD, variant_exact=True,
                                            nutrition_basis="per100g" if macros else "unknown",
                                            macros=macros, evidence_quote=values[0] if values else weight[0][-50:])

    def _producer_table(self, ingredient, documents):
        def title_key(title):
            terms = re.findall(r"[\w]+", normalized(title))
            brand = re.findall(r"[\w]+", normalized(ingredient.get("brand") or ""))
            if brand and terms[:len(brand)] == brand:
                terms = terms[len(brand):]
            if brand and terms[-len(brand):] == brand:
                terms = terms[:-len(brand)]
            return terms

        wanted = title_key(ingredient.get("name") or "")
        if not wanted or not ingredient.get("brand") or ingredient.get("user_label"):
            return None
        found = []
        for doc in documents:
            if (not doc.get("brand_website") or not doc.get("product_brand") or doc.get("search_snippet_only")
                    or title_key(doc.get("product_name") or "") != wanted
                    or ingredient.get("barcode") and not doc.get("product_gtins")
                    or not self._matches_product_brand(ingredient, doc["uri"], None, [doc])):
                continue
            body = normalized(doc.get("body") or "")
            number = r"(\d+(?:[.,]\d+)?)"
            patterns = {key: rf"\b(?:{label})\s*[:–—-]?\s*{number}\s*(?:г|g)\b"
                        for key, label in _MACRO_LABELS.items()}
            patterns["kcal"] = rf"(?<![\w.,]){number}\s*(?:ккал|kcal)\b"
            for heading in re.finditer(r"\b(?:на|в|per)\s+100\s*(г|g|мл|ml)\b", body):
                section = re.split(r"…|\b(?:на|per)\s+\d|\b(?:порци[яию]|serving)\b", body[heading.end():heading.end()+300])[0]
                matches = {k: list(re.finditer(pattern, section)) for k, pattern in patterns.items()}
                if not all(len(values) == 1 for values in matches.values()):
                    continue
                values = {k: float(group[0][1].replace(",", ".")) for k, group in matches.items()}
                quote = body[heading.start():heading.end()+max(group[0].end() for group in matches.values())]
                basis = "per100ml" if heading[1] in {"мл", "ml"} else "per100g"
                try:
                    evidence = NutritionEvidence(source_url=doc["uri"], variant_exact=True,
                        nutrition_basis=basis, evidence_quote=quote, macros=values)
                except ValidationError:
                    continue
                values = self._validated(evidence, [doc], ingredient)
                if values is not None:
                    found.append(self._resolved(ingredient, evidence, values, "manufacturer"))
        if found and all(row["per100"] == found[0]["per100"] for row in found):
            return found[0]
        return None

    def _packaged_card_table(self, item, documents):
        if not item.get("unit_count") or not distinctive_label_name(item.get("name")) or item.get("venue"):
            return None
        pattern = (r"\b(?:на|в)\s+100\s+г\s+(\d+(?:[.,]\d+)?)\s+г\s+белки\s+"
                   r"(\d+(?:[.,]\d+)?)\s+г\s+жиры\s+(\d+(?:[.,]\d+)?)\s+г\s+углеводы\s+"
                   r"(\d+(?:[.,]\d+)?)\s+ккал\b")
        found = []
        for doc in documents:
            title = re.sub(r"[, ]+\d+(?:[.,]\d+)?\s+г\.?$", "", normalized(doc.get("product_name") or ""))
            url = doc.get("uri")
            brand = item.get("brand")
            if (doc.get("search_snippet_only") or not title or not public_url(url or "")
                    or not compatible_names(title, item["name"], brand)
                    or item.get("barcode") and not doc.get("product_gtins")
                    or not self._matches_product_brand(item, url, None, [doc])):
                continue
            matches = list(re.finditer(pattern, normalized(doc.get("body") or "")))
            if len(matches) != 1:
                continue
            match, = matches
            macros = {key: float(value.replace(",", ".")) for key, value in
                      zip(("protein", "fat", "carbs", "kcal"), match.groups(), strict=True)}
            try:
                evidence = NutritionEvidence(source_url=url, variant_exact=True, nutrition_basis="per100g",
                                             evidence_quote=match[0], macros=macros)
            except ValidationError:
                continue
            if values := self._normalize_macros(evidence, macros, item, lambda _: None):
                found.append(self._resolved(item, evidence, values, "document"))
        if found and all(row["per100"] == found[0]["per100"] for row in found):
            return found[0]
        return None

    def _published_dish_summary(self, ingredient, documents):
        venue, wanted = ingredient.get("venue"), ingredient.get("name")
        if not venue or not wanted or generic_dish(wanted):
            return None
        number = r"(\d+(?:[.,]\d+)?)"
        label_values = [
            rf"{number}\s*(?:г|g)\s+(?:{label})\b" for label in _MACRO_LABELS.values()
        ]
        statement = re.compile(
            rf"(?P<dish>[^.!?()\n]{{2,160}}?)\s*\(\s*{number}\s*г\s*\)\s*:\s*{number}\s*ккал"
            + r"[,;]\s*" + r"(?:\s*[,;]\s*|\s+и\s+)".join(label_values)
        )
        category = ingredient.get("product_category")
        requested = menu_dish_name(wanted, category)
        exact = {}
        for doc in documents:
            title = doc.get("product_name") or ""
            if (doc.get("search_snippet_only") or not source_key(doc.get("uri"))
                    or not brand_mentioned(venue, title)
                    or not compatible_names(menu_dish_name(title, category), requested, venue)):
                continue
            for match in statement.finditer(normalized(doc.get("body") or "")):
                # The statement may follow page navigation text. Match the complete printed product name at its end.
                dish = match["dish"].strip()
                words = dish.split()
                if not any(compatible_names(menu_dish_name(" ".join(words[-n:]), category), requested, venue)
                           for n in range(1, len(words) + 1)):
                    continue
                grams, *totals = (float(value.replace(",", ".")) for value in match.groups()[1:])
                if not 0 < grams <= 20000:
                    continue
                values = dict(zip(NUTRIENTS, totals, strict=True))
                try:
                    evidence = NutritionEvidence(
                        name=wanted, venue=venue, source_url=doc["uri"], variant_exact=True, nutrition_basis="portion",
                        portion_g=grams, macros=values, evidence_quote=match[0].strip(),
                    )
                except ValidationError:
                    continue
                found = self._normalize_macros(evidence, values, ingredient, lambda reason: None)
                if found is not None:
                    result = self._resolved(ingredient, evidence, found, "document")
                    self._apply_unit_weight({**ingredient, "unit_count": ingredient.get("unit_count") or 1},
                                            result, {"grams": grams, "source_url": doc["uri"]})
                    exact[(grams, *totals)] = result
        if len(exact) == 1:
            return next(iter(exact.values()))
        return None

    def _menu_table(self, ingredient, documents):
        venue, wanted = ingredient.get("venue"), ingredient.get("name")
        count = ingredient.get("unit_count")
        if not venue or not wanted or not count or not ingredient.get("portion_estimated"):
            return None
        header = re.compile(r"\b" + _TABLE_SEP.join([_TABLE_COL] * 4) + r"\b")
        cells = re.compile(r"^(?P<dish>.+?)\s+" + _TABLE_SEP.join([_TABLE_CELL] * 4) + r"$")
        pieces = re.compile(r"\(\s*(\d+(?:[.,]\d+)?)\s*(?:шт\.?|штук[аи]?|pcs|pieces?)\s*\)\s*$")
        proposals = {}
        for doc in documents:
            if doc.get("search_snippet_only") or not source_key(doc.get("uri")):
                continue
            lines = (doc.get("body") or "").splitlines()
            title = " ".join((doc.get("title") or "", doc.get("page_title") or "", " ".join(lines)[:420]))
            if not brand_mentioned(venue, title):
                continue
            introductory = normalized(" ".join(lines[:4]))
            if not _SERVING_BASIS.search(introductory):
                continue
            keys = None
            for line in lines:
                if headings := header.search(normalized(line)):
                    labels = re.findall(rf"\b{_TABLE_COL}\b", headings[0])
                    order = [next(k for k, pattern in _TABLE_COLS.items() if re.fullmatch(pattern, label))
                             for label in labels]
                    keys = order if len(set(order)) == 4 else None
                    continue
                row = cells.fullmatch(normalized(line)) if keys else None
                if row is None or not (units := pieces.search(row["dish"])):
                    continue
                dish = re.sub(r"^\d+\s*/\s*\d+\s+", "", row["dish"][:units.start()]).strip()
                if not compatible_names(dish, wanted):
                    continue
                values = dict(zip(keys, (float(n.replace(",", ".")) for n in row.groups()[1:]), strict=True))
                try:
                    evidence = NutritionEvidence(
                        name=wanted, venue=venue, source_url=doc["uri"], variant_exact=True, nutrition_basis="serving",
                        serving_units=float(units[1].replace(",", ".")), serving_label=row["dish"], macros=values,
                        evidence_quote=line.strip(),
                    )
                except ValidationError:
                    continue
                if verified := self._validated(evidence, [doc], ingredient):
                    proposals[(evidence.serving_units, *values.values())] = self._resolved(
                        ingredient, evidence, verified, "document")
        if len(proposals) == 1:
            return next(iter(proposals.values()))
        return None

    async def _search_batch(self, ingredients: list[dict], text: str, context: dict | None = None) -> list[dict]:
        results = [dict(item) if item.get("need_nutrition") is False else self._estimate(item, "Поиск не подтвердил КБЖУ точного варианта; использована приблизительная оценка.")
                   for item in ingredients]
        if not ingredients:
            return results

        def needs_nutrition(index):
            return ingredients[index].get("need_nutrition") is not False and results[index].get("source") != "reference"

        def unresolved(index):
            return needs_nutrition(index) or needs_weight(ingredients[index], results[index])

        def pending_goals():
            return [{**item, "need_nutrition": needs_nutrition(i), "need_weight": needs_weight(item, results[i])}
                    for i, item in enumerate(ingredients)]

        def merge(raw, docs, kind, track):
            accepted = {i for i in range(len(results)) if not needs_nutrition(i)}
            needs_servings = {i for i in accepted if ingredients[i].get("need_nutrition") is not False
                              and ingredients[i].get("venue") and unresolved(i)}
            old = [row.get("unit_weight_evidence") for row in results]
            applied = self._apply_batch(raw, docs, ingredients, results, kind, skip=accepted, seek_servings=needs_servings)
            for i, row in enumerate(results):
                if i in applied or (not old[i] and row.get("unit_weight_evidence")):
                    note_source(ingredients[i].get("name"), track, "accepted")
                    if i in applied:
                        row["nutrition_evidence"]["search_track"] = track

        async def extract(docs, *, timeout=None):
            docs = bounded_documents(
                [{key: value for key, value in doc.items() if key != "grounded"} for doc in docs],
                ingredients=ingredients)
            if not docs:
                return {}, []
            async with asyncio.timeout(timeout):
                raw = await self.interpreter.extract_nutrition_many(pending_goals(), docs, text, context=context)
            return raw, docs

        async def load_page(doc):
            try:
                async with fetch_slots:
                    fetched = await self.web_search.fetch(doc["uri"])
                if isinstance(fetched, dict) and fetched.get("body"):
                    return {**doc, **fetched}
            except (OSError, ProviderError, TimeoutError, ValueError):
                return None
            return None

        async def load_pages(docs):
            return [page for page in await asyncio.gather(*(load_page(doc) for doc in docs)) if page]

        async def directory_lookup():
            links = await self.web_search.restaurant_directory()
            if not isinstance(links, (list, tuple)):
                return []
            menus = []
            for i, item in enumerate(ingredients):
                venue = item.get("venue")
                if not venue:
                    continue
                matches = [(uri, title) for uri, title in links
                           if public_url(uri) and brand_mentioned(venue, title)]
                if len(matches) == 1:
                    uri, title = matches[0]
                    menus.append({"uri": uri, "title": title, "product_index": i})
            dish_pages = []
            for menu in await load_pages(menus):
                i = menu["product_index"]
                item = ingredients[i]
                category = item.get("product_category")
                requested = menu_dish_name(item["name"], category)
                matches = [{"uri": uri, "title": title, "product_index": i} for uri, title in menu.get("catalog_links", ())
                           if public_url(uri)
                           and compatible_names(menu_dish_name(title, category), requested, item["venue"])]
                dish_pages.extend(matches[:2])
            return await load_pages(dish_pages)

        async def remembered_menu():
            candidates = [{"uri": item["menu_url"], "title": item.get("venue"), "product_index": i}
                          for i, item in enumerate(ingredients) if source_key(item.get("menu_url"))]
            async with asyncio.timeout(5):
                pages = await load_pages(candidates)
            return await extract(pages, timeout=EXTRACTION_BUDGET_SECONDS)

        async def ground(provider, **kwargs):
            async with asyncio.timeout(GROUNDING_BUDGET_SECONDS):
                return await provider(pending_goals(), text, context=context, **kwargs)

        async def local_lookup():
            return (await self._fresh_documents(ingredients, early_menu=early_menu) if early_menu is not None
                    else await self._fresh_documents(ingredients))

        async def article_extract():
            page = await early_menu
            result = (self._menu_table(ingredients[0], [page])
                      or self._published_dish_summary(ingredients[0], [page]))
            return (result, [page]) if result else await extract([page], timeout=EXTRACTION_BUDGET_SECONDS)

        catalogs = {}
        for i, item in enumerate(ingredients):
            description = " ".join(filter(None, (item.get("product_category"), item.get("name"))))
            if needs_nutrition(i) and (uri := manufacturer_catalog(item.get("brand") or "", description)):
                catalogs[i] = uri
        catalog_decided = set()
        if len(catalogs) == len(ingredients) and not any(needs_weight(item, results[i])
                                                       for i, item in enumerate(ingredients)):
            catalog_decided = await self._bounded_catalog_fallback(
                ingredients, list(catalogs), [], results, text, context, catalogs, seed_only=True)
            if len(catalog_decided) == len(ingredients):
                return results

        async def known_catalogs():
            candidate = list(results)
            decided = await self._bounded_catalog_fallback(
                ingredients, list(catalogs), [], candidate, text, context, catalogs, seed_only=True)
            return candidate, decided

        tasks = {}
        seen_pages = set()
        documents = []
        fetch_slots = asyncio.Semaphore(4)
        early_menu = (asyncio.get_running_loop().create_future()
                      if len(ingredients) == 1 and ingredients[0].get("venue") else None)
        native = ("openai_grounding", "gemini_grounding")

        def start(track, operation, *args, **kwargs):
            async def execute():
                with stage(track):
                    try:
                        return await operation(*args, **kwargs)
                    except TimeoutError:
                        note_source("", track, "budget_expired")
                    except (AttributeError, OSError, ProviderError, TypeError, ValueError):
                        note_source("", track, "unavailable")
                return None
            tasks[asyncio.create_task(execute())] = track

        def queue_citations(raw, refs, track):
            cited = []
            entries = raw.get("products") if isinstance(raw, dict) else None
            for entry in entries if isinstance(entries, list) else ():
                if not isinstance(entry, dict):
                    continue
                i = entry.get("product_index")
                if type(i) is not int or not 0 <= i < len(ingredients) or not unresolved(i):
                    continue
                for url in (entry.get("catalog_url"), (entry.get("evidence") or {}).get("source_url"),
                            entry.get("unit_weight_source_url")):
                    if page := source_document(refs, url):
                        cited.append({**page, "product_index": i})
                if source_document(refs, entry.get("catalog_url")):
                    catalogs.setdefault(i, entry["catalog_url"])
            to_fetch = []
            for doc in [*cited, *refs]:
                key = source_key(doc.get("uri"))
                if not key or key in seen_pages or re.search(r"\.(?:png|webp|jpe?g|gif|svg)$", urlsplit(key).path, re.I):
                    continue
                seen_pages.add(key)
                to_fetch.append(doc)
                if len(to_fetch) >= 8:
                    break
            if to_fetch:
                start(track + "_pages", load_pages, to_fetch)

        async def native_details(raw, refs):
            candidate = [dict(result) for result in results]
            accepted = {i for i, result in enumerate(candidate) if result.get("source") == "reference"}
            async with asyncio.timeout(5):
                await self._retrieve_grounding_details(raw, refs, ingredients, candidate, accepted)
            return raw, refs

        def needs_native_details(raw, refs):
            for entry in raw.get("products", []) if isinstance(raw, dict) else ():
                if not isinstance(entry, dict):
                    continue
                evidence = entry.get("evidence") or {}
                url = evidence.get("source_url")
                if (url and evidence.get("kcal_only") is not None and not evidence.get("macros")
                        or url and not source_document(refs, url) and any(
                            urlsplit(page["uri"]).hostname == "vertexaisearch.cloud.google.com" for page in refs)):
                    return True
            return False

        start("local_search", local_lookup)
        if any(item.get("venue") for item in ingredients) and callable(
            getattr(self.web_search, "restaurant_directory", None)
        ):
            start("restaurant_directory", directory_lookup)
        if early_menu is not None:
            start("local_article", article_extract)
        if any(source_key(item.get("menu_url")) for item in ingredients):
            start("menu_memory", remembered_menu)
        if getattr(self.interpreter, "openai_grounding_available", True) is not False:
            start("openai_grounding", ground, self.interpreter.grounded_nutrition_many)
        gemini = getattr(self.interpreter, "gemini_grounded_nutrition_many", None)
        if callable(gemini) and (getattr(self.interpreter, "gemini_grounding_available", False) is True
                                or bool(getattr(getattr(self.interpreter, "config", None), "gemini_keys", ()))):
            start("gemini_grounding", ground, gemini, budget_seconds=GROUNDING_BUDGET_SECONDS)
        if catalogs and not catalog_decided:
            start("manufacturer_catalog", known_catalogs)

        try:
            async with asyncio.timeout(max(0, RESEARCH_BUDGET_SECONDS - .1)) as budget:
                # Reserve time for a single extraction after independent discovery.
                discovery_deadline = budget.when() - (RESEARCH_BUDGET_SECONDS - GROUNDING_BUDGET_SECONDS - 5)
                local_article_docs = []
                piece_documents = []
                while tasks and any(map(unresolved, range(len(results)))):
                    wait = max(0, discovery_deadline - asyncio.get_running_loop().time())
                    done, _ = await asyncio.wait(tasks, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                    if not done:
                        break
                    for task in sorted(done, key=lambda future: future.get_name()):
                        track = tasks.pop(task)
                        data = task.result()
                        if data is None:
                            continue
                        if track in native:
                            refs = self._grounding_documents(data)
                            merge(data, refs, "grounding", track)
                            if not any(map(unresolved, range(len(results)))):
                                return results
                            if needs_native_details(data, refs):
                                start(track + "_details", native_details, data, refs)
                            queue_citations(data, refs, track)
                        elif track.endswith("_details"):
                            raw, refs = data
                            merge(raw, refs, "grounding", track.removesuffix("_details"))
                        elif track.endswith("_pages") or track in {"local_search", "restaurant_directory"}:
                            documents.extend(data)
                            for i, ingredient in enumerate(ingredients):
                                if needs_nutrition(i):
                                    official = (self._producer_table(ingredient, data) or self._packaged_card_table(ingredient, data)
                                                or self._menu_table(ingredient, data)
                                                or self._published_dish_summary(ingredient, data))
                                    if official:
                                        self._apply_unit_weight(ingredient, official, results[i].get("unit_weight_evidence"))
                                        results[i] = official
                                        official["nutrition_evidence"]["search_track"] = "document_extract"
                                        note_source(ingredient.get("name"), "document_extract", "accepted")
                            if (track == "local_search" and any(name in native for name in tasks.values())
                                    and any(needs_weight(item, results[i]) and item.get("unit_count") and not item.get("venue")
                                            for i, item in enumerate(ingredients))):
                                pages = [page for page in data if page.get("body") and not page.get("search_snippet_only")]
                                if pages:
                                    start("piece_document_extract", extract, pages, timeout=EXTRACTION_BUDGET_SECONDS)
                        elif track == "manufacturer_catalog":
                            candidate, indexes = data
                            catalog_decided.update(indexes)
                            for i in indexes:
                                if not needs_nutrition(i):
                                    continue
                                self._apply_unit_weight(ingredients[i], candidate[i], results[i].get("unit_weight_evidence"))
                                results[i] = candidate[i]
                        else:
                            raw, docs = data
                            if track == "local_article" and raw.get("source") == "reference":
                                if needs_nutrition(0):
                                    raw["nutrition_evidence"]["search_track"] = "document_extract"
                                    results[0] = raw
                                    note_source(ingredients[0].get("name"), "document_extract", "accepted")
                            else:
                                merge(raw, docs, "document", track if track == "menu_memory" else "document_extract")
                            if track == "local_article":
                                local_article_docs = docs
                            elif track == "piece_document_extract":
                                piece_documents = docs
                    if not any(map(unresolved, range(len(results)))):
                        return results
                    if tasks and set(tasks.values()) == {"local_article"} and early_menu is not None and not early_menu.done():
                        break

                documents = [page for page in documents if "product_index" not in page or unresolved(page["product_index"])]
                if not local_article_docs and early_menu is not None and early_menu.done():
                    documents.insert(0, early_menu.result())
                used = {source_key(page["uri"]) for page in [*local_article_docs, *piece_documents]}
                final_documents = [page for page in documents if source_key(page.get("uri")) not in used]
                if final_documents and any(map(unresolved, range(len(results)))):
                    try:
                        with stage("document_extract"):
                            raw, docs = await extract(final_documents)
                        merge(raw, docs, "document", "document_extract")
                    except (AttributeError, OSError, ProviderError, TypeError, ValueError):
                        pass
                missing = [i for i in range(len(results)) if needs_nutrition(i)
                           and ingredients[i].get("brand") and i not in catalog_decided]
                if missing:
                    await self._bounded_catalog_fallback(ingredients, missing, documents, results, text, context, catalogs)
        except TimeoutError:
            for i, item in enumerate(ingredients):
                if unresolved(i):
                    note_source(item.get("name"), "web", "search_budget_expired")
        finally:
            if early_menu is not None:
                early_menu.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return results

    async def _bounded_catalog_fallback(self, *args, budget=12, **kwargs):
        try:
            async with asyncio.timeout(budget):
                return await self._catalog_fallback(*args, **kwargs)
        except TimeoutError:
            return set()

    @staticmethod
    def _has_menu_nutrition(document):
        body = normalized(document.get("body") or "")
        return all(re.search(pattern, body) for pattern in (
            r"\b(?:ккал|kcal)\b", r"\b(?:белк\w*|protein)\b", r"\b(?:углевод\w*|carbohydrates?)\b"))

    @staticmethod
    def _could_verify_piece(document):
        if document.get("search_snippet_only"):
            return False
        title = normalized(str(document.get("product_name") or document.get("title") or ""))
        text = normalized(str(document.get("body") or ""))
        mass = r"\d\s*(?:г|g|граммов|grams)\b"
        stem = (r"штук|шт\b|издели|конфет|печень|пряник|сушк|вафл|зефир|мармелад|пирож|сырник|"
                r"ролл|кусоч|дольк|ломтик|батончик|сырок|сырк|бургер|сэндвич|пончик|круассан|булоч|порци")
        title_piece = rf"\b(?:{stem})"
        if re.search(mass, title) and re.search(title_piece, title):
            return True
        unit = (rf"(?:1|один|одна|одно|одного|одной)\s+(?:{stem}|блинчик)"
                r"|(?:масса|вес)\s+(?:штуки|изделия)|за штуку|per piece|/\s*(?:шт|piece)"
                r"|(?:на|за)\s+(?:шт|изделие|piece)")
        if not re.search(mass, text):
            return False
        return bool(re.search(unit, text) or (
            re.search(r"(?:упаковк\w*|pack(?:age)?)", text) and re.search(r"\d\s*(?:шт|pieces?)", text)))

    async def _catalog_fallback(self, ingredients, missing, documents, results, text, context, catalogs, *, seed_only=False):
        slots = asyncio.Semaphore(3)

        async def fetch(uri):
            try:
                async with slots:
                    doc = await self.web_search.fetch(uri)
                return doc if isinstance(doc, dict) and doc.get("body") else None
            except (TimeoutError, OSError, ValueError, ProviderError):
                return None

        async def discover(index):
            item = ingredients[index]
            name = item.get("name") or ""
            words = re.findall(r"[а-яёa-z]{3,}", name.lower())
            category = item.get("product_category") or next((w for w in words if w not in
                        {"два", "две", "три", "одна", "один", "четыре", "пять", "штук"}), name)
            seed = catalogs.get(index)
            seed_doc = await fetch(seed) if seed else None
            if seed_doc and (seed_doc.get("product_links") or seed_doc.get("product_images")
                             or seed_doc.get("product_brand")):
                hits = [{"uri": seed, "title": seed_doc.get("page_title", "")}]
                loaded = [seed_doc]
            elif seed_only:
                return []
            else:
                try:
                    hits = await self.web_search.catalog_search(brand=item["brand"], category=category, name=name)
                except (AttributeError, OSError, TypeError, ValueError, ProviderError):
                    return []
                if not isinstance(hits, list):
                    return []
                hits = [hit for hit in hits if isinstance(hit, dict) and public_url(hit.get("uri") or "")][:6]
                loaded = await asyncio.gather(*(fetch(hit["uri"]) for hit in hits))
            pages = []
            links = []
            for hit, doc in zip(hits, loaded):
                if doc:
                    pages.append({**doc, "uri": hit["uri"], "product_index": index, "title": hit.get("title", "")})
                    links.extend(doc.get("product_links", [])[:6] if not doc.get("product_brand") else [])
            seen = {source_key(page["uri"]) for page in pages}
            links = [url for url in dict.fromkeys(links) if source_key(url) and source_key(url) not in seen][:6]
            for url, doc in zip(links, await asyncio.gather(*(fetch(url) for url in links))):
                if doc:
                    pages.append({**doc, "uri": url, "product_index": index, "title": doc.get("page_title", "")})
            return pages

        unresolved = [i for i in missing if results[i].get("source") != "reference"]
        groups = await asyncio.gather(*(discover(i) for i in missing if i in catalogs or i in unresolved))
        pages = [page for group in groups for page in group]
        if pages:
            pages.sort(key=lambda p: (not p.get("brand_website"), not p.get("product_brand"),
                                      not re.search(r"ккал|kcal", p["body"], re.I), not p.get("product_images")))
        async def check_images(index):
            ingredient = ingredients[index]
            candidates = [d for d in [*pages, *documents] if
                    d.get("product_index", index) == index and
                    self._matches_product_brand(ingredient, d["uri"], None, [d])]
            docs = [d for d in candidates if d.get("product_images")]
            if results[index].get("source") == "reference":
                docs = [d for d in docs if d.get("brand_website")]
            docs.sort(key=lambda d: (not d.get("brand_website"), not d.get("product_brand")))
            variants = list(dict.fromkeys(d["product_name"] for d in candidates if d.get("product_name")
                                         and (not d.get("product_links") or d.get("product_brand"))))[:12]
            seen = set()
            for doc in docs:
                for url in doc["product_images"][:2]:
                    if url in seen:
                        continue
                    seen.add(url)
                    if len(seen) > 3:
                        return
                    async with slots:
                        found = await self._read_product_image(ingredient, doc, url, variants)
                    if found and found.get("ambiguous"):
                        results[index] = self._estimate(ingredient,
                            "У марки несколько подходящих вариантов с разным составом, взята оценка.")
                        return True
                    if found:
                        previous = results[index]
                        results[index] = {**ingredient, **found}
                        self._apply_unit_weight(ingredient, results[index], previous.get("unit_weight_evidence"))
                        return True

        checked = await asyncio.gather(*(check_images(i) for i in missing))
        decided = {index for index, success in zip(missing, checked, strict=True) if success}
        for index in missing:
            if index in decided:
                continue
            official = self._producer_table(ingredients[index], [page for page in pages
                                                                  if page["product_index"] == index])
            if official is not None:
                self._apply_unit_weight(ingredients[index], official, results[index].get("unit_weight_evidence"))
                results[index] = official
                decided.add(index)
        unresolved = [i for i in unresolved if i not in decided and any(
            re.search(r"ккал|kcal", page["body"], re.I) for page in pages if page["product_index"] == i)]
        if unresolved:
            indexes = {original: local for local, original in enumerate(unresolved)}
            docs = bounded_documents([{**page, "product_index": indexes[page["product_index"]]}
                                      for page in pages if page["product_index"] in indexes],
                                     ingredients=[ingredients[i] for i in unresolved])
            subset = [ingredients[i] for i in unresolved]
            subresults = [results[i] for i in unresolved]
            try:
                raw = await self.interpreter.extract_nutrition_many(subset, docs, text, context=context)
                self._apply_batch(raw, docs, subset, subresults, "document")
                for index, result in zip(unresolved, subresults):
                    results[index] = result
            except (AttributeError, ProviderError, ValueError, TypeError, TimeoutError):
                pass

        decided.update(i for i in unresolved if results[i].get("source") == "reference")
        return decided

    async def _read_product_image(self, ingredient, page, uri, variants):
        try:
            photo = await self.web_search.fetch_image(uri)
            if not isinstance(photo, dict) or not isinstance(photo.get("data"), bytes):
                return None
            product = {k: ingredient[k] for k in ("name", "brand", "barcode") if ingredient.get(k)}
            parts = [{"text": json.dumps({"candidates": [{"candidate": 0, **product}],
                      "page_title": page.get("page_title") or page.get("title"), "catalog_variants": variants}, ensure_ascii=False)},
                     {"inlineData": {"mimeType": photo["mime"], "data": base64.b64encode(photo["data"]).decode()}}]
            system = LABEL_SYSTEM + ("\nЭто фотография с сайта. Для ok название товара, марка и пищевая ценность "
                "должны быть читаемы на самом фото. Перепиши видимые марку и полное название с упаковки "
                "в printed_brand и printed_name. При неоднозначном совпадении вкуса верни ambiguous. "
                "Сверь catalog_variants с тем, что сказано. Если под описание подходят две разные начинки, "
                "рецептуры, жирности или версии товара, верни ambiguous, даже если этикетка читаема. Если "
                "подходит ровно один вариант, бытовое название может быть шире названия на упаковке. "
                "Учитывай явно указанный тип начинки и исключай варианты с другим составом.")
            raw = await self.interpreter._generate(parts, schema=WebLabelReading, system=system,
                                                   search=False, thinking_level="medium")
            reading = WebLabelReading.model_validate(raw)
            if reading.status == "ambiguous" and len(variants) > 1:
                return {"ambiguous": True}
            if (reading.status != "ok" or reading.candidate != 0 or not reading.printed_brand.strip()
                    or not reading.printed_name.strip() or
                    any(getattr(reading, k) is None for k in ("protein_g", "fat_g", "carbs_g"))):
                return None
            label = {"uri": page["uri"], "product_name": reading.printed_name, "product_brand": reading.printed_brand}
            if not self._matches_product_brand(ingredient, page["uri"], reading.printed_brand, [label]):
                return None
            updated = _corrected_item({**ingredient, "per100": ingredient.get("per100") or {}}, reading)
            evidence = updated["nutrition_evidence"]
            evidence.update(kind="web_label", source_url=photo["uri"], variant_exact=True)
            if not self._validated_macros(updated["per100"], NutritionEvidence(
                alcohol_g_per100=ingredient.get("alcohol_g_per100"))):
                return None
            note = f"КБЖУ прочитаны с этикетки «{reading.printed_name}»."
            return {"per100": updated["per100"], "source": "reference", "source_ref": photo["uri"],
                    "nutrition_evidence": evidence, "needs_confirmation": False,
                    "assumptions": [*ingredient.get("assumptions", [])[:6], note]}
        except (AttributeError, KeyError, OSError, ValueError, TypeError, ProviderError):
            return None

    def _apply_batch(self, raw, documents, ingredients, results, evidence_kind, *, skip=(), blocked=(), seek_servings=()):
        if not isinstance(raw, dict):
            return set()
        try:
            batch = NutritionBatch.model_validate({key: value for key, value in raw.items() if key != "_grounding_sources"})
        except (ValidationError, ValueError, TypeError):
            return set()
        accepted = set()
        grounding = evidence_kind == "grounding"
        seen, duplicates = set(), set()
        for entry in batch.products:
            if entry.product_index in seen:
                duplicates.add(entry.product_index)
            seen.add(entry.product_index)
        for entry in batch.products:
            index, evidence = entry.product_index, entry.evidence
            if index >= len(ingredients) or index in duplicates or index in blocked:
                continue
            ingredient = ingredients[index]
            if not grounding and self._is_rostagrokompleks_condensed_curd(ingredient) and (
                ROSTAGROEXPORT_CONDENSED_CURD in (evidence.source_url, entry.unit_weight_source_url)
            ):
                continue
            check_nutrition = ingredient.get("need_nutrition") is not False and (index not in skip or (
                index in seek_servings and evidence.nutrition_basis in ("portion", "serving") and evidence.macros is not None))
            matches = (check_nutrition and not ingredient.get("user_label") and (grounding or self._matches_product_brand(
                ingredient, evidence.source_url, evidence.product_brand, documents, evidence_quote=evidence.evidence_quote)))
            if not matches and check_nutrition and not ingredient.get("user_label"):
                note_source(ingredient.get("name"), evidence_kind, "product_identity_mismatch")
            found = self._validated(evidence, documents, ingredient, grounding=grounding) if matches else None
            verified = found is not None
            result = self._resolved(ingredient, evidence, found, evidence_kind) if verified else results[index]
            if (grounding and matches and not verified and not evidence.variant_exact
                    and ingredient.get("venue") and generic_dish(ingredient.get("name", ""))
                    and (menu := source_document(documents, entry.catalog_url))
                    and menu.get("grounded") and result.get("source") == "estimate"):
                note_source(ingredient.get("name"), "grounding", f"menu_variant_unknown · {menu['uri']}")
                result = {**result, "source_ref": menu["uri"],
                          "nutrition_evidence": {"kind": "ambiguous_menu", "source_url": menu["uri"]},
                          "assumptions": [*ingredient.get("assumptions", [])[:6],
                                          "Меню найдено, вариант блюда не указан. КБЖУ приблизительные."]}
            if (matches and not verified and evidence.kcal_only is not None and evidence.macros is None
                    and (not grounding or self._matches_product_brand(
                        ingredient, evidence.source_url, evidence.product_brand, documents))):
                partial = self._energy_only(ingredient, evidence, documents)
                if partial:
                    result = partial
            if (result.get("nutrition_evidence") or {}).get("nutrition_basis") == "per100ml":
                results[index] = result
                if verified:
                    accepted.add(index)
                continue
            if verified and result["nutrition_evidence"].get("estimated_basis"):
                results[index] = result
                accepted.add(index)
                continue
            previous_weight = results[index].get("unit_weight_evidence")
            unit_weight = previous_weight
            if not unit_weight and not ingredient.get("volume_ml"):
                unit_weight = self._validated_unit_weight(entry, documents, brand=ingredient.get("brand"))
                if not unit_weight and verified and not grounding and needs_weight(ingredient, result):
                    unit_weight = self._explicit_piece_weight(ingredient, evidence.source_url, documents)
            count = ingredient.get("unit_count")
            if verified and evidence.nutrition_basis == "portion" and evidence.portion_g and ingredient.get("venue"):
                unit_weight = {"grams": evidence.portion_g, "source_url": evidence.source_url,
                               "evidence_quote": evidence.evidence_quote}
                if count is None:
                    ingredient = {**ingredient, "unit_count": 1}
            if unit_weight and count is None and ingredient.get("venue") and not ingredient.get("volume_ml"):
                ingredient = {**ingredient, "unit_count": 1}
            refined = self._apply_unit_weight(ingredient, result, unit_weight)
            if refined and not previous_weight and entry.portion_assumption and "grams_min" in unit_weight:
                result["assumptions"] = [*result.get("assumptions", ()), entry.portion_assumption]
            if (not refined
                  and verified and ingredient.get("portion_estimated", True) and count is not None
                  and entry.estimated_grams is not None and not any((entry.unit_weight_g,
                       entry.unit_weight_min_g, entry.unit_weight_max_g, entry.unit_weight_source_url,
                       entry.package_count, entry.package_grams, entry.unit_weight_quote))):
                ratio = entry.estimated_grams / ingredient["grams"]
                low = entry.grams_min if entry.grams_min is not None else ingredient.get("grams_min", ingredient["grams"]) * ratio
                high = entry.grams_max if entry.grams_max is not None else ingredient.get("grams_max", ingredient["grams"]) * ratio
                if low <= entry.estimated_grams <= high and entry.portion_assumption:
                    result.update(grams=entry.estimated_grams, grams_min=low, grams_max=high,
                                  portion_refined=not needs_weight(ingredient, result), needs_confirmation=True)
                    result["assumptions"].append(entry.portion_assumption)
            results[index] = result
            if verified:
                accepted.add(index)
        return accepted

    async def _retrieve_grounding_details(self, raw, documents, ingredients, results, accepted):
        if not documents or not isinstance(raw, dict) or not isinstance(raw.get("products"), list):
            return
        to_retrieve = set()
        unmatched = set()
        for entry in raw["products"]:
            index = entry.get("product_index") if isinstance(entry, dict) else None
            if type(index) is not int or not 0 <= index < len(ingredients):
                continue
            item, result = ingredients[index], results[index]
            weight_url = entry.get("unit_weight_source_url")
            if (weight_url and item.get("unit_count") and item.get("portion_estimated", True)
                    and not item.get("volume_ml") and not result.get("unit_weight_evidence")
                    and result.get("nutrition_evidence", {}).get("nutrition_basis") != "per100ml"):
                to_retrieve.add(source_key(weight_url))
            evidence = entry.get("evidence")
            if index not in accepted and isinstance(evidence, dict):
                key = source_key(evidence.get("source_url"))
                if key and not source_document(documents, evidence["source_url"]):
                    unmatched.add(key)
                elif key and evidence.get("macros") is None and evidence.get("kcal_only") is not None:
                    to_retrieve.add(key)

        async def check(document):
            try:
                fetched = await self.web_search.fetch(document["uri"])
                if isinstance(fetched, dict):
                    document.update({key: fetched[key] for key in (
                        "product_brand", "product_name", "product_gtins", "body", "product_images", "page_title",
                        "brand_website", "retrieved_uri",
                    ) if fetched.get(key)})
            except (TimeoutError, OSError, ProviderError, ValueError):
                pass

        matched = [doc for doc in documents if source_key(doc["uri"]) in to_retrieve]
        redirects = [doc for doc in documents if doc not in matched
                     and urlsplit(doc["uri"]).hostname == "vertexaisearch.cloud.google.com"] if unmatched else []
        await asyncio.gather(*(check(doc) for doc in [*matched, *redirects[:4]]))

    @staticmethod
    def _matches_product_brand(ingredient, url, claimed, documents, *, evidence_quote=""):
        source = source_document(documents, url) or {}
        barcode = ingredient.get("barcode")
        codes = source.get("product_gtins")
        if barcode and codes and str(barcode).zfill(14) not in {code.zfill(14) for code in codes}:
            return False
        product = normalized(source.get("product_name") or "")
        requested_name = normalized(ingredient.get("name") or "")
        if product:
            if re.match(r"фарш\b", requested_name) and re.search(r"\bфарш\b", product):
                meats = (r"свинин|свин[оы]|свиной", r"говядин|говяж|телят",
                         r"куриц|курин", r"индей|индюш", r"баран|ягн[её]н")
                requested_meat = {m for m in meats if re.search(m, requested_name)}
                found_meat = {m for m in meats if re.search(m, product)}
                if requested_meat and found_meat and requested_meat != found_meat:
                    return False
            for free, regular in ((r"\b(?:без\s+сахара|zero|sugar[ -]?free)\b", r"\b(?:с\s+сахаром|original\s+taste)\b"),
                                  (r"\b(?:безлактозн\w*|без\s+лактозы|lactose[ -]?free)\b", r"\bс\s+лактозой\b"),
                                  (r"\bосветленн\w*", r"\bс\s+мякотью\b")):
                if (re.search(free, requested_name) and re.search(regular, product) and not re.search(free, product) or
                        not re.search(free, requested_name) and re.search(regular, requested_name) and re.search(free, product)):
                    return False
            percent = r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*%"
            stated = {float(n.replace(",", ".")) for n in re.findall(percent, requested_name)}
            in_title = {float(n.replace(",", ".")) for n in re.findall(percent, product)}
            if stated and in_title and stated.isdisjoint(in_title):
                return False
        package = ingredient.get("package_volume_ml")
        if package:
            volume_pattern = r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*(мл|ml|л|l)\b"
            description = normalized(" ".join(str(source.get(k) or "") for k in ("title", "body")))
            volumes = re.findall(volume_pattern, product) or re.findall(volume_pattern, description)
            if not any(abs(float(n.replace(",", ".")) * (1000 if u in {"л", "l"} else 1) - package) < .01
                       for n, u in volumes):
                return False
        requested = ingredient.get("brand")
        if not requested:
            return True
        structured = source.get("product_brand")
        # Some catalogues put the producer in the brand field and the retail brand in the product heading.
        title = " ".join(str(source.get(field) or "") for field in ("product_name", "page_title", "title"))
        retail_brand = brand_mentioned(requested, title) and grounded_name_matches(
            requested_name, f"{title[:350]} {evidence_quote[:200]}", requested, ingredient.get("venue") or "")
        if claimed and not brands_match(claimed, requested) and not (
                retail_brand and (brands_match(structured, claimed) or brand_mentioned(claimed, title))):
            return False
        if structured:
            return brands_match(structured, requested) or retail_brand
        return brand_mentioned(requested, " ".join(
            str(source.get(field) or "") for field in ("product_name", "page_title", "title", "body")))

    @staticmethod
    def _apply_unit_weight(ingredient, result, unit_weight):
        count = ingredient.get("unit_count")
        if not ingredient.get("portion_estimated", True) or ingredient.get("volume_ml") or not count or not unit_weight:
            return False
        grams = count * unit_weight["grams"]
        low = count * unit_weight.get("grams_min", unit_weight["grams"])
        high = count * unit_weight.get("grams_max", unit_weight["grams"])
        if not 0 < low <= grams <= high <= 20000:
            return False
        result.update(grams=grams, grams_min=low, grams_max=high, portion_refined=True, portion_estimated=low != high,
                      unit_weight_evidence=unit_weight)
        return True

    @staticmethod
    def _explicit_piece_weight(item, url, documents):
        source = source_document(documents, url)
        brand = item.get("brand")
        if not brand or not public_url(url) or not source or source.get("search_snippet_only"):
            return None
        pattern = (r"\b(?:масса|вес)\s+(?:одной|одного|1)\s+([^.;:\d]{3,100}?)"
                   r"\s*(?:[:=—–-]\s*)?(\d+(?:[.,]\d+)?)\s*(?:г|гр|грамм\w*)\b")
        masses = {}
        for match in re.finditer(pattern, normalized(source.get("body") or "")):
            subject, amount = match.groups()
            weight = float(amount.replace(",", "."))
            if (0 < weight <= 20000 and brand_mentioned(brand, subject)
                    and not re.search(r"упаковк|пачк|коробк|набор|об[её]ртк|брутто", subject)):
                masses[weight] = match[0]
        if len(masses) != 1:
            return None
        weight, quote = next(iter(masses.items()))
        return {"grams": weight, "source_url": url, "evidence_quote": quote}

    @staticmethod
    def _validated_unit_weight(entry, documents, *, brand=None):
        url = entry.unit_weight_source_url
        if not url or not public_url(url):
            return None
        source = source_document(documents, url)
        if not source or source.get("search_snippet_only"):
            return None
        printed_brand = source.get("product_brand")
        if brand and any(value and not brands_match(value, brand) for value in (printed_brand, entry.unit_weight_brand)):
            return None
        packed = entry.package_count is not None or entry.package_grams is not None
        low, high = entry.unit_weight_min_g, entry.unit_weight_max_g
        ranged = low is not None or high is not None
        if ranged and (packed or low is None or high is None or not 0 < low < high <= 20000):
            return None
        if packed and not (entry.package_count and entry.package_grams):
            return None
        expected = entry.package_grams if packed else entry.unit_weight_g
        weight = (low + high) / 2 if ranged else expected / entry.package_count if packed else expected
        if not weight or not 0 < weight <= 20000:
            return None
        record = {"grams": weight, "source_url": url}
        if ranged:
            record.update(grams_min=low, grams_max=high)
        if source.get("grounded"):
            return record

        amount = r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*(?:г|g|грамм\w*|grams?)\b"
        basis = r"(?:\bна|\bв|\bper|/)\s*100\s*(?:г|g|грамм\w*|grams?)\b"
        quote = normalized(entry.unit_weight_quote)
        body = normalized(" ".join(str(source.get(key) or "") for key in ("product_name", "body")))
        mass_scope = re.sub(basis + r"|(?<![\d.,])100\s*(?:г|g|грамм\w*|grams?)\s+(?:продукта|напитка)\b", "", body)
        if ranged:
            printed_range = r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*(?:[-–—]|до)\s*" + amount
            printed = ((float(start.replace(",", ".")), float(stop.replace(",", ".")))
                       for start, stop in re.findall(printed_range, mass_scope))
            if not any(abs(a - low) < .005 and abs(b - high) < .005 for a, b in printed):
                return None
        elif not any(abs(float(n.replace(",", ".")) - expected) < .005 for n in re.findall(amount, mass_scope)):
            return None
        # A multipack's total cannot be used as evidence for one piece.
        pieces = r"шт(?:ук[аи]?)?\.?|pieces?|pcs"
        if packed:
            if quote and retrieved_quote(quote, source):
                mass_scope = re.sub(basis, "", quote)
            count = rf"(?<![\d.,]){entry.package_count}\s*(?:{pieces})\b"
            pack = r"(?:в\s+(?:одной\s+)?упаковке|на\s+упаковку|per\s+(?:pack|package))"
            if not re.search(rf"(?:{pack}\s*[:—-]?\s*{count}|{count}\s+{pack})", mass_scope):
                return None
            net = re.findall(r"(?:масса\s+нетто|вес\s+нетто|net\s+weight)\s*[:—=-]?\s*" + amount,
                             mass_scope)
            printed = {float(n.replace(",", ".")) for n in net or re.findall(amount, mass_scope)}
            if len(printed) != 1 or not any(abs(n - expected) < .005 for n in printed):
                return None
            if not net and re.search(r"\b(?:брутто|gross)\b", mass_scope):
                return None
        else:
            for match in re.finditer(printed_range if ranged else amount, mass_scope):
                numbers = tuple(float(n.replace(",", ".")) for n in match.groups())
                target = (low, high) if ranged else (weight,)
                if not all(abs(a - b) < .005 for a, b in zip(numbers, target, strict=True)):
                    continue
                prefix = mass_scope[max(0, match.start() - 65):match.start()]
                macro_label = "|".join(_MACRO_LABELS.values())
                if not re.search(rf"\b(?:{macro_label})\s*[:=—–-]?\s*$|"
                                 rf"(?:упаковк|пачк|мультипак|набор|pack|брутто|gross|[2-9]\s*(?:{pieces}))[^.;:]*$",
                                 prefix):
                    break
            else:
                return None
        if quote and retrieved_quote(quote, source):
            record["evidence_quote"] = quote
        return record

    async def _fresh_documents(self, ingredients: list[dict], *, early_menu=None) -> list[dict]:
        documents = []
        download_slots = asyncio.Semaphore(3)
        search_slots = asyncio.Semaphore(3)

        async def enrich_document(document):
            try:
                async with download_slots:
                    fetched = await self.web_search.fetch(document["uri"])
                if isinstance(fetched, dict) and isinstance(fetched.get("body"), str) and fetched["body"]:
                    document["body"] = fetched["body"][:120000]
                    document.pop("search_snippet_only", None)
                    document.update({key: fetched[key] for key in ("product_brand", "product_name", "product_gtins", "brand_website", "product_images", "page_title")
                                     if fetched.get(key)})
                    if (early_menu is not None and not early_menu.done()
                            and (urlsplit(document["uri"]).path.startswith("/@") or (
                                document.get("product_name") and grounded_name_matches(
                                    menu_dish_name(ingredients[0]["name"], ingredients[0].get("product_category")),
                                    document["product_name"],
                                    venue=ingredients[document["product_index"]]["venue"])))
                            and self._has_menu_nutrition(document)):
                        early_menu.set_result(document.copy())
                    return fetched.get("catalog_links", ())
            except (ProviderError, OSError, ValueError, TypeError):
                pass
            return ()

        async def search(query):
            try:
                async with search_slots:
                    hits = await self.web_search.search(clean_query(query))
                return hits[:5] if isinstance(hits, list) else []
            except (ProviderError, OSError, ValueError, TypeError):
                return []

        async def collect(index, ingredient):
            query = ingredient.get("lookup_query") or " ".join(str(ingredient.get(key) or "")
                for key in ("brand", "venue", "name")) + " пищевая ценность"
            venue = ingredient.get("venue")
            category = ingredient.get("product_category")
            name = menu_dish_name(ingredient.get("name") or "", category)
            weight_needed = needs_weight(ingredient, ingredient)
            identity = " ".join(dict.fromkeys(filter(None, (ingredient.get("brand"), venue, ingredient.get("name")))))
            identity = re.sub(r'[«»„“”"]', "", identity)
            if weight_needed and re.search(r"вес\w*|масс\w*|сколько\s+весит|weight", query, re.I):
                query = f"{identity} производитель пищевая ценность"
            queries = [(query, False)] if ingredient.get("need_nutrition") is not False else []
            if weight_needed:
                queries.insert(0, (f"{identity} сколько весит одна штука г", False))
            if venue and ingredient.get("need_nutrition") is not False:
                queries = [(f"{venue} КБЖУ site:{host}", True) for host in ("vk.com", "vk.ru")] + [
                    (f"{venue} {name} КБЖУ site:perek.us", False), *queries,
                    (f"{venue} {name} пищевая ценность меню", False)]
            seen = set()

            async def enrich_catalog(document):
                links = await enrich_document(document)
                if not venue or not brand_mentioned(venue, " ".join(
                    document.get(key) or "" for key in ("title", "product_name", "page_title")
                )):
                    return
                matches = []
                for uri, title in links:
                    key = source_key(uri)
                    if key and key not in seen and compatible_names(menu_dish_name(title, category), name, venue):
                        seen.add(key)
                        child = {"uri": uri, "title": title, "body": "", "product_index": index,
                                 "search_snippet_only": True, "catalog_match": True}
                        documents.append(child)
                        matches.append(child)
                        if len(matches) == 2:
                            break
                await asyncio.gather(*(enrich_document(child) for child in matches))

            async def collect_query(query, articles_only):
                found = []
                for result in await search(query):
                    if not isinstance(result, dict) or not (key := source_key(result.get("uri"))) or key in seen:
                        continue
                    if articles_only and not key.startswith("https://vk.com/@"):
                        continue
                    seen.add(key)
                    document = {"uri": result["uri"], "title": str(result.get("title", ""))[:180],
                                "body": str(result.get("body", ""))[:2000], "product_index": index,
                                "search_snippet_only": True}
                    documents.append(document)
                    found.append(document)
                await asyncio.gather(*(enrich_catalog(document) for document in found))

            selected = [asyncio.create_task(collect_query(query, articles_only))
                        for query, articles_only in queries]
            try:
                await asyncio.gather(*selected)
                if venue and ingredient.get("need_nutrition") is not False and not any(
                                     doc["product_index"] == index and not doc.get("search_snippet_only")
                                     and self._has_menu_nutrition(doc) for doc in documents):
                    await collect_query(f"{venue} КБЖУ site:vk.com", True)
            finally:
                for task in selected:
                    task.cancel()
                await asyncio.gather(*selected, return_exceptions=True)

        ordered = sorted(enumerate(ingredients), key=lambda pair: not bool(pair[1].get("brand") or pair[1].get("venue")))
        tasks = [asyncio.create_task(collect(index, ingredient)) for index, ingredient in ordered]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        groups = {}
        for document in documents:
            groups.setdefault(document["product_index"], []).append(document)
        for candidates in groups.values():
            candidates.sort(key=lambda doc: (bool(doc.get("search_snippet_only")), not doc.get("catalog_match"),
                                             needs_weight(ingredients[doc["product_index"]], {}) and
                                             not self._could_verify_piece(doc),
                                             not urlsplit(doc["uri"]).path.startswith("/@"),
                                             not doc.get("brand_website"),
                                             not doc.get("product_name")))
        for index, candidates in groups.items():
            item = ingredients[index]
            if not needs_weight(item, {}) or item.get("need_nutrition") is False:
                continue
            nutrition_cards = [doc for doc in candidates if not doc.get("search_snippet_only")
                               and doc.get("product_name") and _NUTRITION_MARKERS.search(doc["body"])]
            if nutrition_cards:
                cards = nutrition_cards[:2]
                groups[index] = [*candidates[:3], *(card for card in cards if card not in candidates[:3]),
                                 *(doc for doc in candidates[3:] if doc not in cards)]
        ranked = [candidates[rank] for rank in range(5) for candidates in groups.values() if rank < len(candidates)]
        return ranked[:24]

    @staticmethod
    def _resolved(ingredient, evidence, found, kind):
        basis = evidence.nutrition_basis
        is_serving = basis == "serving"
        estimated_basis = is_serving or basis == "portion" and evidence.portion_g is None
        detail = {"per100g": "указаны на 100 г.", "portion": "пересчитаны с порции на 100 г.",
                  "serving": "указаны за порцию меню.",
                  "per100ml": "указаны на 100 мл и рассчитаны по объёму напитка."}[basis]
        alcohol = evidence.alcohol_g_per100
        if alcohol is not None and basis == "per100ml":
            alcohol *= ingredient["volume_ml"] / ingredient["grams"]
        note_source(ingredient.get("name"), kind, "accepted")
        note = ("КБЖУ найдены веб-поиском; " if kind == "grounding" else "КБЖУ извлечены из источника; ") + detail
        if estimated_basis:
            note = "КБЖУ за порцию из меню. Вес оценён, в меню не указан."
            ingredient = {key: value for key, value in ingredient.items()
                          if key not in {"assumptions", "grams_min", "grams_max", "unit_weight_evidence"}}
        serving = {}
        if is_serving:
            _, grams = NutritionResearch._serving_values(evidence, evidence.macros.model_dump(), ingredient)
            ingredient.update(grams=grams, portion_estimated=True,
                              unit_count=ingredient.get("unit_count") or evidence.serving_units or 1)
            serving = {"serving_units": evidence.serving_units or 1, "serving_label": evidence.serving_label,
                       "serving_kcal": evidence.macros.kcal}
        if evidence.venue and (ingredient.get("venue") or ingredient.get("lookup_query")):
            ingredient = {**ingredient, "venue": evidence.venue}
        return {**ingredient, "per100": found, "source": "reference", "source_ref": evidence.source_url,
                **({"alcohol_g_per100": alcohol} if alcohol is not None else {}),
                "nutrition_evidence": {"kind": kind, "source_url": evidence.source_url,
                    "variant_exact": evidence.variant_exact, "nutrition_basis": evidence.nutrition_basis,
                    "portion_g": evidence.portion_g, "evidence_quote": evidence.evidence_quote, **serving,
                    **({"estimated_basis": True} if estimated_basis else {})},
                "needs_confirmation": estimated_basis,
                "assumptions": list(ingredient.get("assumptions", []))[:6] + [note]}

    async def resolve(self, ingredient: dict, text: str, context: dict | None = None) -> dict | None:
        if (ingredient.get("user_label") or generic_meat_estimate(ingredient)
                or not any(ingredient.get(key) for key in ("venue", "brand", "lookup_query"))):
            return None
        name = str(ingredient.get("name", ""))
        venue = str(ingredient.get("venue") or ingredient.get("brand") or "")
        query = clean_query(ingredient.get("lookup_query") or f"{venue} {name} пищевая ценность КБЖУ")
        try:
            raw = await self.interpreter.grounded_nutrition(ingredient, context=context, text=text)
            grounded_docs = self._grounding_documents(raw)
            if grounded_docs:
                result = [ingredient]
                batch = {"products": [{"product_index": 0, "evidence": {
                    key: value for key, value in raw.items() if key != "_grounding_sources"}}]}
                accepted = self._apply_batch(batch, grounded_docs, [ingredient], result, "grounding")
                if not accepted:
                    await self._retrieve_grounding_details(batch, grounded_docs, [ingredient], result, accepted)
                    accepted = self._apply_batch(batch, grounded_docs, [ingredient], result, "grounding")
                if accepted:
                    return result[0]
        except (AttributeError, ProviderError, ValueError, TypeError, TimeoutError):
            pass
        try:
            results = await self.web_search.search(query)
        except (ProviderError, OSError, ValueError):
            results = []
        documents = []
        seen = set()
        candidates = []
        for result in results[:4]:
            uri = result.get("uri", "")
            if uri in seen or not public_url(uri):
                continue
            seen.add(uri)
            candidates.append(result)
        fetched_pages = await asyncio.gather(*(self.web_search.fetch(result["uri"]) for result in candidates[:2]), return_exceptions=True)
        for index, result in enumerate(candidates):
            uri = result["uri"]
            fetched = fetched_pages[index] if index < len(fetched_pages) and isinstance(fetched_pages[index], dict) else None
            body = fetched.get("body", "") if fetched else result.get("body", "")
            if body:
                documents.append({"uri": uri, "title": str(result.get("title", ""))[:180],
                                  "body": str(body)[:120000], "search_snippet_only": not bool(fetched),
                                  **{k: fetched[k] for k in ("product_brand", "product_name", "product_gtins", "brand_website")
                                     if fetched and fetched.get(k)}})
            if len(documents) >= 3:
                break
        evidence = None
        found = None
        if documents:
            official = self._producer_table(ingredient, documents)
            if official is not None:
                return official
            try:
                raw = await self.interpreter.extract_nutrition(ingredient, documents, context=context)
                evidence = NutritionEvidence.model_validate(raw)
                if self._matches_product_brand(ingredient, evidence.source_url, evidence.product_brand, documents):
                    found = self._validated(evidence, documents, ingredient)
            except (ProviderError, ValidationError, ValueError, TypeError):
                pass
        if found is None:
            note_source(name, "web", "no_usable_evidence")
            return self._estimate(ingredient, "Точные КБЖУ этого варианта не подтверждены; требуется подтвердить оценку.")
        return self._resolved(ingredient, evidence, found, "document")

    @staticmethod
    def _energy_only(ingredient, evidence, documents):
        source = source_document(documents, evidence.source_url)
        quote = normalized(evidence.evidence_quote)
        section = nutrition_section(quote, evidence.nutrition_basis, evidence.portion_g)
        basis_ok = (matches_portion(section, evidence.portion_g) if evidence.nutrition_basis == "portion"
                    else matches_basis(section, evidence.nutrition_basis))
        if (not source or not public_url(evidence.source_url or "") or not evidence.variant_exact
                or not basis_ok or not retrieved_quote(quote, source)):
            return None
        if set(printed_calories(section)) != {evidence.kcal_only}:
            return None
        kcal = evidence.kcal_only
        if evidence.nutrition_basis == "portion":
            kcal *= 100 / evidence.portion_g
        elif evidence.nutrition_basis == "per100ml":
            if not ingredient.get("volume_ml") or not ingredient.get("grams"):
                return None
            kcal *= ingredient["volume_ml"] / ingredient["grams"]
        values = {**(ingredient.get("per100") or {}), "kcal": kcal}
        valid = NutritionResearch._validated_macros(values, evidence.model_copy(update={
            "alcohol_g_per100": ingredient.get("alcohol_g_per100")}))
        if valid is None:
            return None
        return {**ingredient, "per100": valid, "source": "estimate", "source_ref": evidence.source_url,
                "needs_confirmation": True, "assumptions": [*ingredient.get("assumptions", []),
                    "Калорийность опубликована для этого продукта. БЖУ оценены."],
                "nutrition_evidence": {"kind": "energy_only", "source_url": evidence.source_url,
                    "variant_exact": True, "nutrition_basis": evidence.nutrition_basis, "evidence_quote": evidence.evidence_quote}}

    @staticmethod
    def _grounding_documents(raw):
        sources = raw.get("_grounding_sources") if isinstance(raw, dict) else None
        if not isinstance(sources, list):
            return []
        return [{"uri": source["uri"], "title": str(source.get("title") or ""), "body": "", "grounded": True}
                for source in sources if isinstance(source, dict) and source_key(source.get("uri"))]

    @staticmethod
    def _validated(evidence: NutritionEvidence, documents: list[dict], ingredient: dict | None = None,
                   *, grounding: bool = False) -> dict | None:
        def reject(reason):
            note_source((ingredient or {}).get("name") or evidence.name, "validation", reason)
            return None

        source = source_document(documents, evidence.source_url)
        if not source or not public_url(evidence.source_url or ""):
            if grounding and not evidence.source_url and not evidence.variant_exact:
                return reject("exact_variant_not_found")
            return reject("missing_search_citation" if grounding else "missing_document_citation")
        if not evidence.variant_exact:
            return reject("exact_variant_not_found")
        if not evidence.macros:
            return reject("incomplete_macros")
        values = evidence.macros.model_dump()
        if grounding:
            if not source.get("grounded"):
                return reject("missing_grounding_source")
            return NutritionResearch._normalize_macros(evidence, values, ingredient, reject)
        if evidence.nutrition_basis == "serving":
            printed = re.findall(r"(\d+(?:[.,]\d+)?)\s*(?:шт|pieces?|pcs)\b",
                                 normalized(evidence.evidence_quote))
            if printed and not any(abs(float(n.replace(",", ".")) - (evidence.serving_units or 1)) < .005
                                   for n in printed):
                return reject("wrong_serving_units")
        original_quote = normalized(evidence.evidence_quote)
        rows = "\n".join(normalized(line) for line in evidence.evidence_quote.splitlines())
        quote = nutrition_section(rows, evidence.nutrition_basis, evidence.portion_g)
        labels = _MACRO_LABELS
        number_g = r"(\d+(?:[.,]\d+)?)\s*(?:г|g)\b"
        pattern_text = re.sub(r"(?<![\d.,])100\s*(?:г|g|мл|ml)\b", "", quote, count=1)
        compact = list(_COMPACT_MACROS.finditer(quote))
        if compact and not any(all(abs(float(n.replace(",", ".")) - values[k]) < .005
                                   for k, n in zip(labels, row.groups(), strict=True)) for row in compact):
            return reject("quoted_macro_mismatch")
        short_macros = {key: re.findall(rf"\b{letter}\s*[:=—–-]?\s*{_DECIMAL_VALUE}(?!\d|[.,]\d)", quote)
                        for key, letter in _COMPACT_MACRO_LABELS.items()}
        has_short_macros = all(short_macros.values())
        if has_short_macros and any(not any(abs(float(n.replace(",", ".")) - values[key]) < .005 for n in numbers)
                                    for key, numbers in short_macros.items()):
            return reject("quoted_macro_mismatch")
        values_first = all(re.search(rf"{number_g}\s+\b(?:{label})\b", pattern_text) for label in labels.values())
        for key, label in labels.items():
            pattern = rf"{number_g}\s+\b(?:{label})\b" if values_first else rf"\b(?:{label})\s*[:—–-]?\s*{number_g}"
            printed = re.findall(pattern, pattern_text if values_first else quote)
            if printed and not any(abs(float(n.replace(",", ".")) - values[key]) < .005 for n in printed):
                return reject("quoted_macro_mismatch")
        if re.search(r"\b(?:кдж|kj)\b", quote) and not re.search(r"\b(?:ккал|kcal|калори\w*)\b", quote):
            return reject("missing_kcal")
        printed = printed_calories(quote)
        if not table_columns_match(quote, values) or (printed and not any(abs(n - values["kcal"]) < .005 for n in printed)):
            return reject("quoted_table_mismatch")
        quoted_numbers = [float(value.replace(",", ".")) for value in re.findall(r"\d+(?:[.,]\d+)?", quote)]
        if not quote or not all(any(abs(number - value) < .005 for number in quoted_numbers) for value in values.values()):
            return reject("missing_values_in_quote")
        if not retrieved_quote(original_quote, source):
            return reject("quote_not_in_document")
        if evidence.alcohol_g_per100 is not None and not any(abs(n - evidence.alcohol_g_per100) < .005 for n in quoted_numbers):
            return reject("alcohol_not_in_quote")
        if evidence.nutrition_basis == "per100g" and not matches_basis(quote, "per100g"):
            return reject("wrong_mass_basis")
        if evidence.nutrition_basis == "portion":
            if evidence.portion_g is None:
                item = ingredient or {}
                body = normalized(str(source.get("body") or ""))
                if (not item.get("venue") or not item.get("unit_count") or not item.get("portion_estimated")
                        or not _SERVING_BASIS.search(body) or matches_basis(body, "per100g")
                        or matches_basis(body, "per100ml")):
                    return reject("missing_portion_mass")
                return NutritionResearch._normalize_macros(
                    evidence, values, item, reject, serving_g=item["grams"] / item["unit_count"])
            if not matches_portion(quote, evidence.portion_g) and not (
                (ingredient or {}).get("venue") and menu_row_has_mass(quote, evidence.portion_g, source.get("body") or "")
            ):
                return reject("wrong_portion_basis")
        if evidence.nutrition_basis == "per100ml" and not matches_basis(quote, "per100ml"):
            return reject("wrong_volume_basis")
        return NutritionResearch._normalize_macros(evidence, values, ingredient, reject)

    @staticmethod
    def _normalize_macros(evidence, values, ingredient, reject, *, serving_g=None):
        if evidence.nutrition_basis == "serving":
            serving = NutritionResearch._serving_values(evidence, values, ingredient or {})
            if serving is None:
                return reject("invalid_menu_serving")
            return serving[0]
        if evidence.nutrition_basis == "per100ml":
            volume = (ingredient or {}).get("volume_ml")
            grams = (ingredient or {}).get("grams")
            if not volume or not grams or volume <= 0 or grams <= 0:
                return reject("missing_meal_volume")
            ratio = volume / grams
            values = {key: value * ratio for key, value in values.items()}
            if evidence.alcohol_g_per100 is not None:
                evidence = evidence.model_copy(update={"alcohol_g_per100": evidence.alcohol_g_per100 * ratio})
        elif evidence.nutrition_basis == "portion":
            mass = evidence.portion_g or serving_g
            if not mass:
                return reject("missing_portion_mass")
            values = {key: value * 100 / mass for key, value in values.items()}
        elif evidence.nutrition_basis != "per100g":
            return reject("unknown_basis")
        valid = NutritionResearch._validated_macros(values, evidence)
        return valid if valid is not None else reject("inconsistent_energy")

    @staticmethod
    def _serving_values(evidence, values, ingredient):
        count = ingredient.get("unit_count")
        # A published serving cannot be converted to a measured weight without a published mass.
        if not count and (ingredient.get("portion_estimated") is False or ingredient.get("volume_ml")):
            return None
        if evidence.alcohol_g_per100:
            return None
        energy = 4 * values["protein"] + 9 * values["fat"] + 4 * values["carbs"]
        if abs(values["kcal"] - energy) > max(35, .22 * energy):
            return None
        ratio = count / (evidence.serving_units or 1) if count else 1
        total = {key: ratio * value for key, value in values.items()}
        grams = max(ingredient.get("grams") or 0, 100, total["kcal"] / 9.5,
                    sum(total[key] for key in NUTRIENTS[1:]))
        if grams > 20000:
            return None
        rates = {key: value * 100 / grams for key, value in total.items()}
        try:
            validate_energy(rates)
        except ValueError:
            return None
        return rates, grams

    @staticmethod
    def _validated_macros(values, evidence):
        try:
            result = Macros.model_validate(values).model_dump()
            alcohol = evidence.alcohol_g_per100 or 0
            validate_energy(result, alcohol)
            energy = 4 * result["protein"] + 9 * result["fat"] + 4 * result["carbs"] + 7 * alcohol
            if sum(result[key] for key in ("protein", "fat", "carbs")) > 105 or abs(result["kcal"] - energy) > max(35, .22 * energy):
                return None
            return result
        except (ValidationError, ValueError):
            return None
