from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from datetime import UTC, datetime, timedelta
from math import isfinite
from urllib.parse import urlsplit

from .core import number, validate_item
from .gtin import normalize_gtin
from .stated_label import StatedEnergy
from .web_search import public_url

_WEB_TTL = timedelta(days=180)
_RECENT_USE = timedelta(days=90)
_MENU_TTL = timedelta(days=90)
_MENU_LIMIT = 128
_MENU_STATE = "product_memory:venue_menus_v1"
_USAGE_FIELDS_MARKER = "product_memory:sqlite_usage_v1"
_PREFIX = "verified_product:v1:"
_MACROS = {"protein", "fat", "carbs"}
_GENERIC = {"фарш", "молоко", "сыр", "сырок", "йогурт", "печенье", "сок", "вода", "шоколад",
            "кола", "блинчики", "бургер", "колбаса", "сосиска", "сосиски", "хлеб", "продукт"}
_WORD_FORMS = {
    "фарша": "фарш", "домашнего": "домашний", "домашним": "домашний",
    "говяжьего": "говядина", "свиного": "свинина", "куриного": "курица",
    "печенья": "печенье", "малинового": "малиновое", "молока": "молоко",
    "творога": "творог", "сырка": "сырок", "йогурта": "йогурт", "шоколада": "шоколад",
    "свиной": "свинина", "свинины": "свинина", "свининой": "свинина", "свино": "свинина",
    "говяжий": "говядина", "говядины": "говядина", "говядиной": "говядина", "говяжье": "говядина",
    "куриный": "курица", "курицы": "курица", "индейки": "индейка",
}
_STATES = {"as sold": "as_sold", "unknown": "", "неизвестно": "", "сырой": "raw", "сырая": "raw", "сухой": "raw",
           "dry": "raw", "готовый": "cooked", "готовая": "cooked", "prepared": "cooked"}
_BRAND_PREFIXES = {"ооо", "ао", "пао", "зао", "оао", "тк", "ип"}
_TRANSLIT = str.maketrans(dict(zip("абвгдезийклмнопрстуфхцчшщъыьэюя", (
    "a", "b", "v", "g", "d", "e", "z", "i", "i", "k", "l", "m", "n", "o", "p",
    "r", "s", "t", "u", "f", "h", "ts", "ch", "sh", "shch", "", "y", "", "e", "yu", "ya",
), strict=True)) | {"ж": "zh"})
_BRAND_ALIASES = {"hochland": "hohland", "aktivya": "aktivia", "activia": "aktivia"}
_VENUE_DESCRIPTORS = {"cafe", "kafe", "restaurant", "restoran", "pizza"}
_INFLECTION = re.compile(
    r"^([а-я]{4,}?)(?:ыми|ими|ого|его|ому|ему|ую|юю|ая|яя|ые|ие|ой|ей|ый|ий|ое|ее|ом|ем|"
    r"ами|ями|ов|ев|ам|ям|ах|ях|ых|их|ым|им|а|я|у|ю|ы|и)$"
)
_PRODUCT_FIELDS = ("name", "brand", "venue", "barcode", "variant", "state", "source", "source_ref",
                   "basis", "alcohol_g_per100", "verified_at", "package_volume_ml", "verification_kind")
_USER_CONFIRMED_GROUNDING = "user_confirmed_grounding"
_NUTRIENTS = ("kcal", "protein", "fat", "carbs")
_CONNECTORS = {"без", "в", "для", "за", "из", "на", "не", "под", "с", "of", "in", "with", "without"}
_OPTIONAL_WORDS = {"продукт", "издели", "классическ"}
_CATALOG_METADATA = re.compile(
    r"\b(?:гост(?:\s+р)?|ту)\b\s*(?:[\d.-]+)?|\b\d+(?:[.,]\d+)?\s*(?:кг|г|мг|мл|л|kg|g|ml|l|шт)\b|\bбез\s+добавок\b",
    re.I,
)
_FAT_PERCENT = re.compile(r"(?<![\d.,])(\d+(?:[.,]\d+)?)\s*%")
_SUGAR_FREE = r"\b(?:без\s+(?:добавления\s+)?сахара|zero|sugar[ -]?free)\b"
_LACTOSE_FREE = r"\b(?:безлактозн\w*|без\s+лактозы|lactose[ -]?free)\b"
_DRINKABLE = r"\bпитьев\w*|\bdrinking\s+yogurt\b"
_STRAINED = r"\b(?:процеженн\w*|strained)\b"
_FLAVOURS = (r"\bмалин", r"\bклубнич|\bклубник", r"\bванил", r"\bкарамел", r"\bшоколад", r"\bкокос",
             r"\bбанан", r"\bперсик", r"\bяблоч|\bяблок", r"\bвишн", r"\bарбуз", r"\bчернич|\bчерник",
             r"\bпаприк", r"\bкориц", r"\bчеснок", r"\bостр(?:ый|ая|ое|ые|ым|ых)\b")
_MARKED_VARIANTS = {_SUGAR_FREE, _LACTOSE_FREE, _DRINKABLE, *_FLAVOURS}
_VARIANT_GROUPS = (
    (_SUGAR_FREE, r"\b(?:с\s+сахаром|original\s+taste)\b"),
    (_LACTOSE_FREE, r"\bс\s+лактозой\b"),
    (r"\bосветленн\w*", r"\bс\s+мякотью\b"),
    (r"\bгреческ\w*", _DRINKABLE, r"\bтермостатн\w*"),
    (r"\bсвинин|\bсвин[оы]", r"\bговядин|\bговяж|\bтелят", r"\bкуриц|\bкурин",
     r"\bиндей|\bиндюш", r"\bбаран|\bягн[её]н"),
    _FLAVOURS,
)
_PIECE_COUNTS = {"один": 1, "одна": 1, "одну": 1, "одно": 1, "два": 2, "две": 2, "три": 3,
                 "четыре": 4, "пять": 5, "шесть": 6, "семь": 7, "восемь": 8, "девять": 9, "десять": 10}
_PIECE_ORDER = re.compile(
    r"\s*(?:(?:и\s+ещ[её]\s+)?(?:я\s+)?(?:съел[аи]?|поел[аи]?)\s+)?"
    rf"(\d+(?:[.,]\d+)?|{'|'.join(_PIECE_COUNTS)})\s+(?:шт\.?\s+)?"
    r"([\w «»\"'’&.-]{2,100}?)\s*[.!]?\s*", re.I,
)


def product_word(word: str) -> str:
    return _WORD_FORMS.get(word, word)


def _words(value):
    if not isinstance(value, str) or len(value) > 600:
        return []
    text = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    tokens = re.findall(r"\d+(?:\.\d+)?|[^\W\d_]+|%", re.sub(r"(?<=\d),(?=\d)", ".", text))
    return [token.rstrip("0").rstrip(".") if "." in token else token for token in tokens]


def _variant(name, brand):
    words = _words(name)
    span = _brand_span(words, brand)
    if span:
        words = words[:span[0]] + words[span[1]:]
    tokens = [product_word(word) for word in words]
    if "фарш" in tokens and set(tokens) <= {"фарш", "домашний", "свинина", "говядина", "курица", "индейка", "из", "и", "с"}:
        tokens = sorted(w for w in tokens if w not in {"из", "и", "с"})
    return " ".join(tokens)


def brand_tokens(value):
    words = _words(value)
    while words and words[0] in _BRAND_PREFIXES:
        words.pop(0)
    return tuple(words)


def _brand_key(words):
    key = "".join(words).translate(_TRANSLIT).replace("kh", "h")
    return _BRAND_ALIASES.get(key, key)


def brands_match(left, right):
    left, right = brand_tokens(left), brand_tokens(right)
    return bool(left and right and (
        _brand_key(left) == _brand_key(right) or
        left[0] in ("а", "a") and _brand_key(left[1:]) == _brand_key(right) or
        right[0] in ("а", "a") and _brand_key(right[1:]) == _brand_key(left)))


def _venue_keys(value):
    words = brand_tokens(value)
    if not words:
        return "", ""
    phonetic = [word.translate(_TRANSLIT).replace("kh", "h") for word in words]
    phonetic = ["pizza" if word == "pitstsa" else word for word in phonetic]
    if len(phonetic) > 2 and phonetic[-2] in {"to", "tu", "2"} and phonetic[-1] in {"go", "gou"}:
        phonetic[-2:] = ["to", "go"]
    key = re.sub(r"(?:tu|to)gou?$", "togo", "".join(phonetic))
    short = key if len(key) >= 4 else ""
    if len(phonetic) > 1 and phonetic[-1] in _VENUE_DESCRIPTORS:
        stem = "".join(phonetic[:-1])
        short = stem if len(stem) >= 4 else ""
    return key, short


def venues_match(left, right):
    left_key, left_base = _venue_keys(left)
    right_key, right_base = _venue_keys(right)
    return left_key == right_key or (
        bool(left_base and right_base) and left_base == right_base
        and (left_key == left_base or right_key == right_base)
    )


def _brand_span(words, requested):
    target = brand_tokens(requested)
    if not target:
        return None
    key = _brand_key(target)
    for start in range(len(words)):
        for width in range(1, min(len(target) + 2, len(words) - start + 1)):
            if _brand_key(words[start:start + width]) == key:
                return start, start + width
    return None


def brand_mentioned(brand, text):
    if not brand_tokens(brand):
        return False
    normalized = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    words = re.findall(r"[^\W_]+", normalized)
    return _brand_span(words, brand) is not None


def _stem(word):
    word = product_word(word)
    match = _INFLECTION.fullmatch(word)
    return match[1] if match else word


def _identity_terms(variant):
    return tuple(_stem({"со": "с", "изо": "из"}.get(w, w)) for w in _words(variant))


def compatible_names(candidate, requested, brand="", *, catalog=False):
    if catalog:
        candidate = _variant(_CATALOG_METADATA.sub(" ", candidate), brand)
        requested = _variant(_CATALOG_METADATA.sub(" ", requested), brand)
        if not _fat_percent(requested) <= _fat_percent(candidate) or _variant_conflict(requested, candidate):
            return False
        a = _identity_terms(_FAT_PERCENT.sub(" ", candidate))
        b = _identity_terms(_FAT_PERCENT.sub(" ", requested))
        return bool(
            set(b) - _CONNECTORS - _OPTIONAL_WORDS and
            set(b) - _OPTIONAL_WORDS <= set(a) and
            _qualifiers(a) == _qualifiers(b)
        )
    a = _identity_terms(_variant(candidate, brand))
    b = _identity_terms(_variant(requested, brand))
    if not a or not b:
        return False
    if a == b:
        return True
    return (all(token.isalpha() and token not in _CONNECTORS for token in (*a, *b)) and sorted(a) == sorted(b))


def _qualifiers(terms):
    positions = [i for i, term in enumerate(terms) if term in {"с", "без", "не", "with", "without"}]
    return tuple(terms[start:end] for start, end in zip(positions, [*positions[1:], len(terms)]))


def _fat_percent(name):
    return {float(n.replace(",", ".")) for n in _FAT_PERCENT.findall(name)}


def _variant_conflict(requested, observed):
    requested = requested.casefold().replace("ё", "е")
    observed = observed.casefold().replace("ё", "е")
    target_fat = _fat_percent(requested)
    actual_fat = _fat_percent(observed)
    if target_fat and actual_fat and actual_fat != target_fat:
        return True
    for group in _VARIANT_GROUPS:
        target = {pattern for pattern in group if re.search(pattern, requested)}
        actual = {pattern for pattern in group if re.search(pattern, observed)}
        if target and actual and target != actual:
            return True
        if not target and actual.intersection(_MARKED_VARIANTS):
            return True
    return False


def grounded_name_matches(requested, observed, brand="", venue=""):
    product_name = _variant(_variant(requested, brand), venue)
    observed_name = _variant(_variant(observed, brand), venue)
    if "йогурт" in _identity_terms(product_name):
        product_name = re.sub(_STRAINED, "греческий", product_name)
        observed_name = re.sub(_STRAINED, "греческий", observed_name)
    if _variant_conflict(product_name, observed_name):
        return False
    terms = _identity_terms(product_name)
    observed_terms = _identity_terms(observed_name)
    if any(not brand_mentioned(value, observed) for value in (brand, venue) if brand_tokens(value)):
        return False
    required = set(terms) - _CONNECTORS - _OPTIONAL_WORDS
    target_qualifiers = _qualifiers(_identity_terms(product_name))
    observed_qualifiers = _qualifiers(_identity_terms(observed_name))
    if target_qualifiers and not all(
        any(observed_qualifier[:len(qualifier)] == qualifier for observed_qualifier in observed_qualifiers)
        for qualifier in target_qualifiers
    ):
        return False
    return bool(required and required <= set(observed_terms))


def distinctive_label_name(name):
    if not isinstance(name, str):
        return False
    tokens = re.findall(r"[^\W\d_]+", name)
    if len(tokens) < 2:
        return False
    descriptors = _GENERIC | {"домашний", "говядина", "свинина", "курица", "индейка", "сырой",
                               "готовый", "из", "и", "с", "без", "сахар", "сахара", "лактозы", "глютена", "лайт",
                               "шоколадный", "сливочный", "охлажденный", "классический", "свежий",
                               "light", "zero", "no", "sugar", "added", "free", "lactose", "gluten", "protein"}
    for match in re.finditer(r'[«„“"]([^«»„“”"]+)[»”"]', name):
        if any(_WORD_FORMS.get(w, w) not in descriptors for w in _words(match[1])):
            return True
    return any(word[0].isupper() and len(word) > 1 and
               _WORD_FORMS.get(word.casefold(), word.casefold()) not in descriptors for word in tokens[1:])


def _phrase(name):
    return " ".join(sorted(_WORD_FORMS.get(w, w) for w in _words(name) if w not in {"и", "из", "с"}))


def _key(kind, *parts):
    digest = hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()
    return _PREFIX + kind + ":" + digest


def _state(item):
    name = " ".join(_words(item.get("state")))
    return _STATES.get(name, name)


def _date(value):
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    return stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)


class ProductMemory:
    def __init__(self, store):
        self.store = store

    def _venue_menus(self, now):
        persisted = self.store.get_state(_MENU_STATE, {})
        if not isinstance(persisted, dict):
            return {}
        menus = {}
        for key, entry in persisted.items():
            if not isinstance(entry, dict) or not isinstance(entry.get("venue"), str):
                continue
            url = entry.get("menu_url")
            if not isinstance(url, str) or not public_url(url):
                continue
            try:
                confirmed = _date(entry.get("confirmed_at"))
            except (TypeError, ValueError, AttributeError):
                continue
            if now - _MENU_TTL < confirmed <= now:
                menus[key] = entry
        return menus

    def menu_url(self, venue):
        key, _ = _venue_keys(venue)
        if not key:
            return None
        entries = self._venue_menus(datetime.now(UTC)).values()
        exact = [entry for entry in entries if _venue_keys(entry["venue"])[0] == key]
        if exact:
            return max(exact, key=lambda entry: entry["confirmed_at"])["menu_url"]
        matches = {entry["menu_url"] for entry in entries if venues_match(venue, entry["venue"])}
        return next(iter(matches)) if len(matches) == 1 else None

    def recent_venues(self, limit=8):
        entries = self._venue_menus(datetime.now(UTC)).values()
        return sorted(entries, key=lambda entry: entry["confirmed_at"], reverse=True)[:limit]

    def remember_menu(self, item, *, confirmed_at=None):
        if not isinstance(item, dict):
            return False
        venue = item.get("venue")
        evidence = item.get("nutrition_evidence")
        if not isinstance(venue, str) or not isinstance(evidence, dict):
            return False
        key, _ = _venue_keys(venue)
        url = evidence.get("source_url")
        if (not key or item.get("source") != "reference" or evidence.get("variant_exact") is not True
                or evidence.get("kind") not in {"grounding", "document"}
                or not isinstance(url, str) or url != item.get("source_ref") or not public_url(url)):
            return False
        now = datetime.now(UTC)
        try:
            confirmed = _date(confirmed_at) if confirmed_at is not None else now
        except (TypeError, ValueError, AttributeError):
            return False
        if not now - _MENU_TTL < confirmed <= now:
            return False
        with self.store.transaction():
            menus = self._venue_menus(now)
            aliases = [alias for alias, entry in menus.items() if _venue_keys(entry["venue"])[0] == key]
            if any(_date(menus[alias]["confirmed_at"]) > confirmed for alias in aliases):
                return False
            for alias in aliases:
                del menus[alias]
            menus[key] = {"venue": venue.strip(), "menu_url": url, "confirmed_at": confirmed.isoformat()}
            entries = sorted(menus.items(), key=lambda pair: pair[1]["confirmed_at"], reverse=True)
            self.store.set_state(_MENU_STATE, dict(entries[:_MENU_LIMIT]))
        return True

    def _record(self, item, stamp, *, user_confirmed=False, legacy_catalog=False):
        if not isinstance(item, dict):
            return None
        evidence = item.get("nutrition_evidence") or {}
        if not isinstance(evidence, dict) or evidence.get("product_memory"):
            return None
        serving = evidence.get("nutrition_basis") == "serving"
        if serving and not (user_confirmed and evidence.get("estimated_basis") and item.get("venue")):
            return None
        if not serving and evidence.get("estimated_basis"):
            return None
        code = normalize_gtin(item.get("barcode"))
        name = item.get("name")
        brand = item.get("brand") or ""
        venue = item.get("venue") or ""
        variant = _variant(name, brand)
        explicit_label = item.get("source") == "label" and item.get("user_label") is True
        if (code is None or serving and code or not variant or
                any(not isinstance(value, str) for value in (brand, venue, item.get("state") or ""))
                or not code and variant in _GENERIC and not (legacy_catalog and explicit_label)):
            return None
        source = item.get("source")
        ref = item.get("source_ref") or ""
        if not isinstance(ref, str):
            return None
        kind = evidence.get("kind")
        if kind == "product_memory":
            return None
        quote = evidence.get("evidence_quote")
        has_quote = isinstance(quote, str) and bool(quote.strip())
        partial = source == "estimate" and kind == "energy_only" and has_quote
        own = (source == "label" and item.get("user_label") is True or
               partial and ref in {"Этикетка пользователя", "Фото этикетки"})
        unbranded = not (code or _words(brand) or _words(venue))
        distinctive = distinctive_label_name(name)
        if unbranded:
            if not distinctive and not own:
                return None
            if not distinctive and not (legacy_catalog and explicit_label):
                rows = self._name_rows(item, allow_familiar=False)
                if len(rows) != 1:
                    return None
                previous = rows[0][1]
                name, brand = previous["name"], previous["brand"]
                variant = previous["variant"]
        checked_web = ((has_quote or kind == "grounding" and (serving or user_confirmed))
                       and evidence.get("variant_exact") is True and public_url(ref)
                       and ref == evidence.get("source_url") and kind in {
                           "document", "grounding", "web_label", "manufacturer", "energy_only"})
        confirmed_grounding = (user_confirmed and kind == "grounding_unfetched" and source == "estimate"
                               and has_quote and evidence.get("variant_exact") is True
                               and public_url(ref) and ref == evidence.get("source_url")
                               and not evidence.get("unknown_macros"))
        off_code = ""
        if source == "off" and public_url(ref):
            found = urlsplit(ref)
            if found.hostname == "world.openfoodfacts.org" and found.path.startswith("/product/"):
                off_code = normalize_gtin(found.path.split("/")[-1])
        off_with_weight = user_confirmed and not code and off_code
        off = bool(off_code and (off_code == code or off_with_weight))
        catalog_with_weight = (user_confirmed and source == "reference" and public_url(ref)
                               and urlsplit(ref).hostname == "perek.us" and urlsplit(ref).path.startswith("/food/"))
        if not (own or off or confirmed_grounding or catalog_with_weight
                or checked_web and (source == "reference" or partial)):
            return None
        try:
            checked = validate_item(item)
            verified = set(evidence.get("verified_macros") or []) & _MACROS if partial else _MACROS
            if verified.intersection(evidence.get("unknown_macros") or ()):
                return None
            values = {key: checked["per100"][key] for key in {"kcal", *verified}}
            if serving:
                if source != "reference" or kind not in {"grounding", "document"} or checked.get("volume_ml"):
                    return None
                menu_units = number(evidence.get("serving_units", 1), "Единиц в меню", minimum=0.000001, maximum=1000)
                eaten_units = checked.get("unit_count") or menu_units
                per_serving_factor = checked["grams"] * menu_units / (100 * eaten_units)
                menu_values = {key: values[key] * per_serving_factor for key in _NUTRIENTS}
                menu_kcal = number(evidence.get("serving_kcal"), "Ккал в меню")
                energy = 4 * menu_values["protein"] + 9 * menu_values["fat"] + 4 * menu_values["carbs"]
                if abs(menu_values["kcal"] - menu_kcal) > 0.01 or abs(menu_kcal - energy) > max(35, .22 * energy):
                    return None
            basis = evidence.get("nutrition_basis")
            quote = str(evidence.get("evidence_quote") or "")
            by_volume = basis == "per100ml" or (basis == "portion" and kind in {
                "label", "label_photo", "energy_only", "web_label"} and re.search(
                    r"(?:^|\b(?:на|в|per)\s+)(?:\d+(?:[.,]\d+)?|сто)\s*(?:мл|ml|миллилитр\w*)\b", quote, re.I))
            if by_volume:
                ratio = checked["grams"] / checked["volume_ml"]
                values = {k: v * ratio for k, v in values.items()}
            if not all(isfinite(v) and 0 <= v <= (1000 if k == "kcal" else 105) for k, v in values.items()):
                return None
            alcohol = checked.get("alcohol_g_per100", 0) * (ratio if by_volume else 1)
            evidence_stamp = evidence.get("verified_at")
            stamp = _date(stamp if confirmed_grounding else evidence_stamp or stamp)
            if stamp > datetime.now(UTC):
                return None
        except (AttributeError, KeyError, TypeError, ValueError, ZeroDivisionError):
            return None
        weight = checked.get("unit_weight_evidence") or {}
        weight = ({**weight, "verified_at": stamp.isoformat()}
                  if (public_url(weight.get("source_url", "")) or own and weight.get("source") == "label_photo")
                  and 0 < weight.get("grams", 0) <= 20000 else None)
        if not weight and (catalog_with_weight and not checked_web or off_with_weight or unbranded and not own):
            return None
        if serving:
            weight = {"serving_units": menu_units, "serving_label": str(evidence.get("serving_label") or "")[:120],
                      "serving_kcal": menu_kcal, "grams_per_unit": checked["grams"] / eaten_units,
                      "verified_at": stamp.isoformat()}
        return {"name": name.strip(), "brand": brand.strip(), "venue": "" if code else venue.strip(),
                "barcode": code, "variant": variant, "state": _state(item),
                "source": "label" if own else "off" if off else "reference",
                "source_ref": ref or "Этикетка пользователя",
                "basis": "serving" if serving else "per100ml" if by_volume else "per100g",
                "per100": values, "alcohol_g_per100": alcohol, "verified_at": stamp.isoformat(),
                "unit_weight": weight, "package_volume_ml": checked.get("package_volume_ml"),
                "verification_kind": _USER_CONFIRMED_GROUNDING if confirmed_grounding else ""}

    @staticmethod
    def _row_data(row):
        record = {field: row[field] for field in _PRODUCT_FIELDS}
        record["per100"] = {key: row[key] for key in _NUTRIENTS if row[key] is not None}
        record["unit_weight"] = json.loads(row["unit_weight"]) if row["unit_weight"] else None
        if "usage_count" in row.keys():
            record.update(usage_count=row["usage_count"], last_used_at=row["last_used_at"])
        return row["product_key"], record

    def _matches(self, query, params, state):
        result = []
        with self.store._lock:
            rows = self.store._db.execute(query, params).fetchall()
        for row in rows:
            identifier, record = self._row_data(row)
            if not state or _state(record) == state or state == "as_sold" and not _state(record) and record["source"] == "label":
                result.append((identifier, record))
        return result

    def _slot(self, record):
        brand = " ".join(_words(record["brand"]))

        def same_state(row):
            return (_state(row) == record["state"] or record["source"] == row["source"] == "label"
                    and {_state(row), record["state"]} == {"", "as_sold"})

        by_name = [(key, row) for key, row in self._name_rows(record, fuzzy=False)
                   if same_state(row) and row.get("package_volume_ml") == record.get("package_volume_ml")
                   and (row["basis"] == "serving") == (record["basis"] == "serving")]
        code = record["barcode"]
        if code:
            barcode_rows = [(key, row) for key, row in self._matches(
                            "SELECT * FROM products WHERE barcode=?", (code,), record["state"])
                            if same_state(row)]
            if barcode_rows:
                exact = [(key, row) for key, row in barcode_rows if row["state"] == record["state"]]
                matches = exact or barcode_rows
                return matches[0] if len(matches) == 1 else None
            by_name = [(key, row) for key, row in by_name if not row["barcode"]]
        if len(by_name) > 1:
            return None
        if by_name:
            return by_name[0]
        identifier = [brand, record["variant"], record["state"], code, record.get("package_volume_ml")]
        if record.get("venue"):
            identifier.append(_venue_keys(record["venue"])[0])
        if record["basis"] == "serving":
            identifier.append("serving")
        key = _key("record", *identifier)
        matches = self._matches("SELECT * FROM products WHERE product_key=?", (key,), "")
        return matches[0] if matches else (key, None)

    def can_remember(self, item):
        self.import_history()
        record = self._record(item, datetime.now(UTC))
        if not record:
            return False
        slot = self._slot(record)
        return slot is not None and self._can_replace(record, slot[1])

    @staticmethod
    def _can_replace(record, previous):
        if previous is None:
            return True
        if (record.get("verification_kind") == _USER_CONFIRMED_GROUNDING
                and previous.get("verification_kind") != _USER_CONFIRMED_GROUNDING
                and (previous["source"] == "label" or datetime.now(UTC) - _date(previous["verified_at"]) < _WEB_TTL)):
            return False
        return (record["verified_at"] >= previous["verified_at"] and
                (record["source"] == "label" or previous["source"] != "label"))

    def _write(self, identifier, record):
        brand = " ".join(_words(record["brand"]))
        fields = (*_PRODUCT_FIELDS, *_NUTRIENTS, "unit_weight", "brand_key", "phrase_key", "search_name", "search_brand")
        values = (*(record.get(key) for key in _PRODUCT_FIELDS),
                  *(record["per100"].get(key) for key in _NUTRIENTS),
                  json.dumps(record["unit_weight"]) if record.get("unit_weight") else None,
                  brand, _phrase(record["variant"] + " " + brand),
                  " ".join(map(_stem, _words(record["variant"]))), " ".join(map(_stem, brand_tokens(record["brand"]))))
        self.store._db.execute(
            f"INSERT INTO products(product_key,{','.join(fields)}) VALUES({','.join('?' for _ in range(len(fields)+1))}) "
            f"ON CONFLICT(product_key) DO UPDATE SET {','.join(f'{key}=excluded.{key}' for key in fields)}",
            (identifier, *values))

    def _save(self, record):
        slot = self._slot(record)
        if slot is None or not self._can_replace(record, slot[1]):
            return False
        identifier, old = slot
        if old:
            record["barcode"] = record["barcode"] or old["barcode"]
            record["state"] = record["state"] or old["state"]
            if old["brand"] and not record["brand"]:
                record["brand"] = old["brand"]
                record["variant"] = _variant(record["name"], old["brand"])
            if not record.get("unit_weight") and record["basis"] == old["basis"] == "per100g":
                record["unit_weight"] = old.get("unit_weight")
        self._write(identifier, record)
        return True

    def remember(self, item, *, verified_at=None, user_confirmed=False):
        self.import_history()
        stamp = verified_at or datetime.now(UTC)
        evidence = item.get("nutrition_evidence") if isinstance(item, dict) else None
        if isinstance(evidence, dict) and evidence.get("product_memory") and evidence.get("new_unit_weight"):
            unit = item.get("unit_weight_evidence")
            if not isinstance(unit, dict) or not public_url(unit.get("source_url") or ""):
                return False
            try:
                checked_at = _date(evidence["new_unit_weight"])
                if checked_at > datetime.now(UTC):
                    return False
                valid = validate_item(item)["unit_weight_evidence"]
            except (AttributeError, TypeError, KeyError, ValueError):
                return False
            if not 0 < valid["grams"] <= 20000:
                return False
            with self.store.transaction():
                rows = self._lookup_rows(item)
                if len(rows) != 1:
                    return False
                key, row = rows[0]
                previous = row.get("unit_weight")
                if previous and _date(previous["verified_at"]) >= checked_at:
                    return False
                row["unit_weight"] = {**valid, "verified_at": checked_at.isoformat()}
                self._write(key, row)
                return True
        record = self._record(item, stamp, user_confirmed=user_confirmed)
        if not record:
            return False
        with self.store.transaction():
            if (record["source"] != "label" and record["basis"] != "serving"
                    and record["verification_kind"] != _USER_CONFIRMED_GROUNDING
                    and not verified_at and not (evidence or {}).get("verified_at")):
                slot = self._slot(record)
                previous = slot[1] if slot else None
                if (previous and previous["source"] == record["source"] and previous["source_ref"] == record["source_ref"]
                        and previous.get("verification_kind") == record["verification_kind"]):
                    old_weight = previous.get("unit_weight") or {}
                    new_weight = record.get("unit_weight") or {}
                    if (record["per100"] != previous["per100"] or not new_weight
                            or all(new_weight.get(key) == old_weight.get(key)
                                   for key in ("grams", "grams_min", "grams_max", "source_url", "source"))):
                        return False
                    record["verified_at"] = previous["verified_at"]
            return self._save(record)

    def _migrate_products(self):
        marker = "product_memory:sqlite_v1"
        fields_marker = "product_memory:sqlite_v2"
        if self.store.get_state(fields_marker):
            return
        db = self.store._db
        if self.store.get_state(marker):
            db.execute("ALTER TABLE products ADD COLUMN verification_kind TEXT NOT NULL DEFAULT ''")
            self.store.set_state(fields_marker, True)
            return
        for statement in (
            """CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY,
                product_key TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL, brand TEXT NOT NULL, venue TEXT NOT NULL, barcode TEXT NOT NULL,
                variant TEXT NOT NULL, state TEXT NOT NULL, source TEXT NOT NULL, source_ref TEXT NOT NULL,
                basis TEXT NOT NULL, alcohol_g_per100 REAL NOT NULL, verified_at TEXT NOT NULL,
                package_volume_ml REAL, kcal REAL NOT NULL, protein REAL, fat REAL, carbs REAL,
                unit_weight TEXT, brand_key TEXT NOT NULL, phrase_key TEXT NOT NULL,
                verification_kind TEXT NOT NULL DEFAULT '',
                search_name TEXT NOT NULL, search_brand TEXT NOT NULL
            )""",
            "CREATE INDEX IF NOT EXISTS products_barcode ON products(barcode)",
            "CREATE INDEX IF NOT EXISTS products_variant ON products(brand_key,variant)",
            "CREATE INDEX IF NOT EXISTS products_phrase ON products(phrase_key)",
            "CREATE INDEX IF NOT EXISTS products_recent ON products(verified_at DESC, product_key)",
            """CREATE VIRTUAL TABLE IF NOT EXISTS products_fts USING fts5(
                 search_name, search_brand, content='products', content_rowid='id'
            )""",
            """CREATE TRIGGER IF NOT EXISTS products_insert AFTER INSERT ON products BEGIN
                 INSERT INTO products_fts(rowid,search_name,search_brand) VALUES(new.id,new.search_name,new.search_brand);
            END""",
            """CREATE TRIGGER IF NOT EXISTS products_update AFTER UPDATE ON products BEGIN
                 INSERT INTO products_fts(products_fts,rowid,search_name,search_brand)
                 VALUES('delete',old.id,old.search_name,old.search_brand);
                 INSERT INTO products_fts(rowid,search_name,search_brand) VALUES(new.id,new.search_name,new.search_brand);
            END""",
            """CREATE TRIGGER IF NOT EXISTS products_delete AFTER DELETE ON products BEGIN
                 INSERT INTO products_fts(products_fts,rowid,search_name,search_brand)
                 VALUES('delete',old.id,old.search_name,old.search_brand);
            END""",
        ):
            db.execute(statement)
        for row in db.execute("SELECT key,value,updated_at FROM state WHERE key GLOB ?", (_PREFIX + "record:*",)).fetchall():
            try:
                record = json.loads(row["value"])
            except (TypeError, ValueError):
                continue
            if not isinstance(record, dict) or not isinstance(record.get("per100"), dict):
                continue
            kcal = record["per100"].get("kcal")
            if type(kcal) not in (int, float) or not isfinite(kcal) or kcal < 0 or not _words(record.get("name")):
                continue
            for field in _PRODUCT_FIELDS:
                if field not in {"alcohol_g_per100", "package_volume_ml"}:
                    record[field] = record.get(field) if isinstance(record.get(field), str) else ""
            record["variant"] = record["variant"] or _variant(record["name"], record["brand"])
            record["verified_at"] = record["verified_at"] or row["updated_at"]
            record["basis"] = record["basis"] or "per100g"
            record["alcohol_g_per100"] = record.get("alcohol_g_per100") or 0
            self._write(row["key"], record)
        self.store.set_state(marker, True)
        self.store.set_state(fields_marker, True)

    def _import_legacy_catalog(self):
        marker = "product_memory:legacy_catalog_v1"
        if self.store.get_state(marker):
            return
        catalog = self.store._db.execute("SELECT value,updated_at FROM state WHERE key='food_catalog'").fetchone()
        if catalog:
            try:
                items = json.loads(catalog["value"])
            except (TypeError, ValueError):
                items = ()
            for item in items if isinstance(items, list) else ():
                record = self._record(item, catalog["updated_at"], legacy_catalog=True)
                if record and (slot := self._slot(record)) and slot[1] is None:
                    self._write(slot[0], record)
        self.store.set_state(marker, True)

    def _used_product_key(self, item):
        if not isinstance(item, dict):
            return None
        evidence = item.get("nutrition_evidence") or {}
        if item.get("source") not in {"label", "reference", "off"} and evidence.get("kind") != "grounding_unfetched":
            return None
        rows = self._lookup_rows(item)
        if len(rows) == 1 and rows[0][1]["source_ref"] == item.get("source_ref"):
            return rows[0][0]
        return None

    def _record_uses(self, items, when):
        keys = {key for item in items if (key := self._used_product_key(item))}
        self.store._db.executemany(
            "UPDATE products SET usage_count=usage_count+1, last_used_at=max(last_used_at, ?) WHERE product_key=?",
            ((when, key) for key in keys),
        )

    def record_use(self, items):
        self.import_history()
        with self.store.transaction():
            self._record_uses(items, datetime.now(UTC).isoformat())

    def _migrate_usage(self):
        if self.store.get_state(_USAGE_FIELDS_MARKER):
            return
        db = self.store._db
        db.execute("ALTER TABLE products ADD COLUMN usage_count INTEGER NOT NULL DEFAULT 0")
        db.execute("ALTER TABLE products ADD COLUMN last_used_at TEXT NOT NULL DEFAULT ''")
        db.execute("CREATE INDEX IF NOT EXISTS products_used ON products(last_used_at DESC, usage_count DESC)")
        db.execute("DROP TRIGGER IF EXISTS products_update")
        db.execute("""CREATE TRIGGER products_update AFTER UPDATE OF search_name,search_brand ON products BEGIN
            INSERT INTO products_fts(products_fts,rowid,search_name,search_brand)
            VALUES('delete',old.id,old.search_name,old.search_brand);
            INSERT INTO products_fts(rowid,search_name,search_brand) VALUES(new.id,new.search_name,new.search_brand);
        END""")
        days = (datetime.now(UTC) - _WEB_TTL).isoformat()
        for row in db.execute("SELECT items,created_at FROM meals WHERE deleted=0 AND created_at>=?", (days,)):
            self._record_uses(json.loads(row["items"]), _date(row["created_at"]).isoformat())
        self.store.set_state(_USAGE_FIELDS_MARKER, True)

    def import_history(self):
        marker = _PREFIX + "named_labels_imported"
        if (self.store.get_state(marker) and self.store.get_state("product_memory:sqlite_v2")
                and self.store.get_state("product_memory:legacy_catalog_v1")
                and self.store.get_state(_USAGE_FIELDS_MARKER)):
            return
        with self.store.transaction():
            self._migrate_products()
            self._import_legacy_catalog()
            if not self.store.get_state(marker):
                previously_imported = self.store.get_state(_PREFIX + "history_imported")
                for row in self.store._db.execute(
                        "SELECT items,created_at FROM meals WHERE deleted=0 ORDER BY created_at,id"):
                    for item in json.loads(row["items"]):
                        if previously_imported and not item.get("venue") and (item.get("brand") or item.get("barcode")):
                            continue
                        record = self._record(item, row["created_at"])
                        if record:
                            self._save(record)
                self.store.set_state(_PREFIX + "history_imported", True)
                self.store.set_state(marker, True)
            self._migrate_usage()

    def list(self, limit=50):
        return self._list(max(0, min(int(limit), 1000)))

    def export(self):
        return self._list(-1)

    def high_protein(self, limit=15):
        self.import_history()
        cutoff = (datetime.now(UTC) - _WEB_TTL).isoformat()
        rows = self._matches(
            "SELECT * FROM products WHERE (source='label' OR verified_at>?) AND state<>'raw' "
            "AND basis<>'serving' AND kcal>0 AND fat IS NOT NULL AND carbs IS NOT NULL AND alcohol_g_per100=0 "
            "AND (protein>=10 OR 100*protein>=8*kcal) "
            "ORDER BY protein/kcal DESC, usage_count DESC, last_used_at DESC, product_key LIMIT ?",
            (cutoff, limit), "",
        )
        return [item for _, row in rows if (item := self._apply(row, {
            "grams": 100, "state": row["state"], **({"volume_ml": 100} if row["basis"] == "per100ml" else {}),
        }))]

    def _list(self, limit):
        self.import_history()
        with self.store._lock:
            rows = self.store._db.execute("SELECT * FROM products ORDER BY verified_at DESC,product_key LIMIT ?",
                                          (limit,)).fetchall()
        return [self._row_data(row)[1] for row in rows]

    def _candidates(self, query, limit, state=""):
        terms = list(dict.fromkeys(_stem(word) for word in _words(query[:600]) if len(word) >= 3))[:32]
        if not terms:
            return []
        match = " OR ".join(f'"{word}"*' for word in terms)
        cutoff = (datetime.now(UTC) - _WEB_TTL).isoformat()
        return self._matches(
            "SELECT products.* FROM products_fts JOIN products ON products.id=products_fts.rowid "
            "WHERE products_fts MATCH ? AND (source='label' OR verified_at>?) "
            "ORDER BY bm25(products_fts,1.,4.), verified_at DESC, product_key LIMIT ?", (match, cutoff, limit), state)

    def relevant(self, query, limit=15):
        self.import_history()
        rows = dict(self._candidates(query, max(0, min(int(limit), 15))))
        now = datetime.now(UTC)
        favorites = self._matches(
            "SELECT * FROM products WHERE last_used_at>? AND (source='label' OR verified_at>?) "
            "ORDER BY usage_count DESC, last_used_at DESC, product_key LIMIT 8",
            ((now - _RECENT_USE).isoformat(), (now - _WEB_TTL).isoformat()), "",
        )
        for key, record in favorites:
            rows.setdefault(key, record)
        fields = ("name", "brand", "venue", "state", "per100", "basis", "source", "source_ref", "barcode",
                  "package_volume_ml", "unit_weight", "usage_count", "last_used_at")
        result = []
        for row in rows.values():
            card = {key: row[key] for key in fields if row.get(key) not in ("", None)}
            if card["basis"] == "serving":
                card.pop("per100", None)
                serving = card.pop("unit_weight", None) or {}
                card.update({key: serving[key] for key in ("serving_units", "serving_label", "serving_kcal")
                             if key in serving})
            if ((unit := card.get("unit_weight")) and unit.get("source") != "label_photo"
                    and now - _date(unit["verified_at"]) >= _WEB_TTL):
                card.pop("unit_weight")
            result.append(card)
        return result

    def lookup_named(self, full_name, *, grams, volume_ml=None):
        self.import_history()
        rows = self._name_rows({"name": full_name})
        if len(rows) != 1:
            return None
        record = rows[0][1]
        item = {"name": record["name"], "brand": record["brand"], "state": _state(record) or "unknown",
                "grams": grams, "portion_estimated": False}
        if volume_ml is not None:
            item["volume_ml"] = volume_ml
        return self._apply(record, item)

    def lookup(self, item):
        self.import_history()
        if item.get("user_label") or not _words(item.get("name")) and not item.get("barcode"):
            return None
        rows = self._lookup_rows(item)
        return self._apply(rows[0][1], item) if len(rows) == 1 else None

    def lookup_restaurant_order(self, text):
        order = re.fullmatch(
            r"\s*(?:(?:и\s+ещ[её]|я)\s+)?(?:съел[аи]?|поел[аи]?)\s+"
            r"(\d+(?:[.,]\d+)?|од(?:ин|на|ну|но))\s+(?:шт\.?\s+)?([^\d,;.!?\n]{2,100}?)\s+(?:из|в|во)\s+"
            r"([\w «»\"'’&.-]{2,100}?)\s*[.!]?\s*", text, re.I,
        )
        if not order:
            return None
        count, name, venue = order.groups()
        units = 1 if count.casefold().startswith("од") else float(count.replace(",", "."))
        item = self.lookup({"name": name.strip(), "venue": venue.strip(), "grams": 100,
                            "unit_count": units, "portion_estimated": True})
        if item and item["nutrition_evidence"]["nutrition_basis"] == "serving":
            return item
        return None

    def lookup_piece_order(self, text):
        order = _PIECE_ORDER.fullmatch(text)
        if not order:
            return None
        count, name = order.groups()
        units = _PIECE_COUNTS.get(count.casefold())
        if units is None:
            units = float(count.replace(",", "."))
        if not 0 < units <= 10000:
            return None
        item = self.lookup({"name": name, "grams": 100, "unit_count": units, "portion_estimated": True})
        if item and item.get("unit_weight_evidence"):
            return item
        return None

    def lookup_exact(self, item):
        self.import_history()
        name, brand, venue = (_words(item.get(field)) for field in ("name", "brand", "venue"))
        if not name:
            return None
        rows = self._matches("SELECT * FROM products WHERE brand_key=? AND variant=? AND state=?",
                             (" ".join(brand), _variant(item.get("name"), item.get("brand")), _state(item)), "")
        matches = [record for _, record in rows
                   if _words(record["name"]) == name and _words(record["venue"]) == venue
                   and record["basis"] != "serving"]
        if len(matches) != 1:
            return None
        record = matches[0]
        card = {"name": record["name"], "brand": record["brand"], "venue": record["venue"],
                "state": record["state"], "grams": 100}
        if record["basis"] == "per100ml":
            card["volume_ml"] = 100
        return self._apply(record, card)

    def _lookup_rows(self, item):
        code = normalize_gtin(item.get("barcode"))
        if code is None:
            return []
        brand = item.get("brand")
        rows = (self._matches("SELECT * FROM products WHERE barcode=?", (code,), _state(item))
                if code else self._name_rows(item))
        matched = [(key, record) for key, record in rows
                   if (not code or not brand or brands_match(record["brand"], brand))
                   and (not item.get("package_volume_ml") or record.get("package_volume_ml") == item["package_volume_ml"]
                        or code and not record.get("package_volume_ml"))]
        measured = [(key, record) for key, record in matched if record["basis"] != "serving"]
        if item.get("portion_estimated") is False or item.get("volume_ml"):
            return measured
        if item.get("unit_count") or not measured:
            portions = [(key, record) for key, record in matched if record["basis"] == "serving"]
            return portions or measured
        return measured

    def _name_rows(self, item, *, fuzzy=True, allow_familiar=True):
        name = item.get("name")
        brand = item.get("brand") or ""
        if not isinstance(brand, str):
            return []
        variant = _variant(name, brand)
        if not variant or (variant in _GENERIC and brand):
            return []
        state = _state(item)
        venue = _words(item.get("venue"))
        exact = (dict(self._matches("SELECT * FROM products WHERE brand_key=? AND variant=?",
                                    (" ".join(_words(brand)), variant), state)) if brand or venue else {})
        for key, record in self._matches("SELECT * FROM products WHERE phrase_key=?",
                                         (_phrase(variant + " " + brand),), state):
            if record["brand"] and brand and _words(record["brand"]) != _words(brand):
                continue
            if not record["brand"] and not self._named_without_brand(record, brand):
                continue
            shared_brand = record["brand"] or brand
            left = _variant(name, shared_brand)
            right = _variant(record["name"], shared_brand)
            if left == right and (not shared_brand or left not in _GENERIC):
                exact[key] = record
        if fuzzy:
            familiar = {}
            recent = (datetime.now(UTC) - _RECENT_USE).isoformat()
            for key, record in self._candidates(f"{name} {brand} {' '.join(venue)}", 80, state):
                record_brand = record["brand"]
                if brand and not brands_match(brand, record_brand):
                    continue
                if record_brand and not brand and _variant(name, record_brand) == _variant(name, ""):
                    if (allow_familiar and not venue and not _words(record["venue"]) and variant not in _GENERIC
                            and (record["source"] == "label" or record.get("last_used_at", "") >= recent)
                            and compatible_names(name, record["name"], record_brand)):
                        familiar[key] = record
                    continue
                if not (brand or record_brand or venue or self._named_without_brand(record, brand)):
                    continue
                if variant in _GENERIC or record["variant"] in _GENERIC:
                    continue
                if (compatible_names(name, record["name"], record_brand)
                        or record["source"] == "label" and record_brand and _qualifiers(_identity_terms(variant))
                        and compatible_names(record["name"], name, record_brand, catalog=True)):
                    exact.setdefault(key, record)
            if not exact:
                exact.update(familiar)
        matched = [(key, record) for key, record in exact.items() if venues_match(record.get("venue"), item.get("venue"))]
        venue_key = _venue_keys(item.get("venue"))[0]
        exact_venue = [(key, record) for key, record in matched if _venue_keys(record.get("venue"))[0] == venue_key]
        return exact_venue or matched

    @staticmethod
    def _named_without_brand(record, requested_brand):
        if not distinctive_label_name(record["name"]):
            return False
        return (record["source"] == "label" or bool(record.get("unit_weight"))
                and (not requested_brand or brand_mentioned(requested_brand, record["name"])))

    @staticmethod
    def _apply(record, item):
        if record["source"] != "label" and datetime.now(UTC) - _date(record["verified_at"]) >= _WEB_TTL:
            return None
        try:
            if record["basis"] == "serving":
                if (item.get("volume_ml") or item.get("portion_estimated") is False
                        or not item.get("venue") or not record["venue"]):
                    return None
                serving = record["unit_weight"]
                count = number(item.get("unit_count") or serving["serving_units"], "Количество",
                               minimum=0.000001, maximum=10000)
                grams = number(serving["grams_per_unit"] * count, "Масса", minimum=0.000001, maximum=20000)
                result = {key: value for key, value in item.items()
                          if key not in {"grams_min", "grams_max", "unit_weight_evidence", "alcohol_g_per100"}}
                result.update(name=record["name"], venue=record["venue"], grams=grams, unit_count=count,
                              per100=record["per100"], source="reference", source_ref=record["source_ref"],
                              portion_estimated=True, assumptions=[], nutrition_evidence={
                                  "kind": "product_memory", "product_memory": True, "variant_exact": True,
                                  "nutrition_basis": "serving", "estimated_basis": True,
                                  "serving_units": serving["serving_units"], "serving_label": serving["serving_label"],
                                  "serving_kcal": serving["serving_kcal"], "source_url": record["source_ref"],
                              })
                return validate_item(result)
            ratio = item["volume_ml"] / item["grams"] if record["basis"] == "per100ml" else 1
            values = {k: round(v * ratio, 8) for k, v in record["per100"].items()}
            base = {**item, "name": item.get("name") or record["name"],
                    "alcohol_g_per100": record.get("alcohol_g_per100", 0) * ratio}
            if record["brand"] and not item.get("brand"):
                base.update(name=record["name"], brand=record["brand"])
            if record["barcode"]:
                base["barcode"] = item.get("barcode") or record["barcode"]
            unit = record.get("unit_weight")
            if (unit and item.get("unit_count") and item.get("portion_estimated", True) and not item.get("volume_ml")
                    and (unit.get("source") == "label_photo" or datetime.now(UTC) - _date(unit["verified_at"]) < _WEB_TTL)):
                count, each = item["unit_count"], unit["grams"]
                grams, minimum, maximum = (count * unit.get(key, each) for key in ("grams", "grams_min", "grams_max"))
                if 0 < minimum <= grams <= maximum <= 20000:
                    base.update(grams=grams, grams_min=minimum, grams_max=maximum, portion_estimated=minimum != maximum,
                                portion_refined=True, unit_weight_evidence={k: v for k, v in unit.items() if k != "verified_at"})
            confirmed_grounding = record.get("verification_kind") == _USER_CONFIRMED_GROUNDING
            provenance = "Пользователь подтвердил найденные КБЖУ" if confirmed_grounding else "Карточка"
            quote = f"{provenance} от {record['verified_at'][:10]} · {record['source_ref']}"
            if _MACROS <= values.keys():
                result = {**base, "per100": values, "source": record["source"], "source_ref": record["source_ref"],
                          "user_label": record["source"] == "label",
                          "nutrition_evidence": {"kind": "product_memory", "variant_exact": True,
                              "evidence_quote": quote, "nutrition_basis": record["basis"]}}
            else:
                stated = StatedEnergy(values["kcal"], 100, quote, {k: values[k] for k in _MACROS & values.keys()})
                result = stated.apply(base) or stated.apply(base, unknown_macros=True)
                if not result:
                    return None
                if not result["nutrition_evidence"].get("unknown_macros"):
                    result["source_ref"] = record["source_ref"]
                elif record["source"] != "label":
                    return None
                result["nutrition_evidence"]["verified_macros"] = sorted(_MACROS & values.keys())
            result["nutrition_evidence"]["product_memory"] = True
            result["nutrition_evidence"]["nutrition_basis"] = record["basis"]
            if confirmed_grounding:
                result["nutrition_evidence"]["verification_kind"] = _USER_CONFIRMED_GROUNDING
            if public_url(record["source_ref"]):
                result["nutrition_evidence"]["source_url"] = record["source_ref"]
            validate_item(result)
            return result
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            return None
