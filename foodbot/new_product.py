import re

from foodbot.product_memory import product_word
from foodbot.stated_label import stated_energy

_DECLARE = re.compile(
    r"^\s*(?:запомни(?:\s+продукт)?|(?:сохрани|добавь|запиши)\s+(?:продукт\s+)?в\s+(?:мой\s+)?каталог)"
    r"\b\s*[:,—-]?\s*(?P<body>.+)", re.I | re.S)
_FOOD_ACTION = re.compile(
    r"\b(?:съе[лмш]\w*|сьел\w*|ел[аи]?|ем|поел\w*|куша\w*|выпи[лт]\w*|пью|завтрака\w*|поужина\w*|"
    r"запиши в рацион|на ужин|на завтрак|на обед|в дневник|пригото\w*|рецепт\w*|мой (?:обычный|домашний)|"
    r"обычно|исправ\w*|поправ\w*|удали\w*)\b", re.I)
_BASIS = re.compile(r"(?:\b(?:на|в)\s*(?:100|сто)|/\s*100)\s*(г(?:рамм\w*)?|мл|миллилитр\w*)\b", re.I)
_ENERGY = re.compile(r"(?:\d+(?:[.,]\d+)?\s*(?:ккал|(?:кило)?калори\w*|kcal)|\bккал\s*[:=]?\s*\d)", re.I)
_PHOTO_DECLARATION = re.compile(
    r"(?:(?:(?:сохрани|добавь|запиши)(?:\s+(?:это|продукты))?\s+)?в\s+(?:базу|каталог)|"
    r"запомни\s+продукты)(?=[\s,.:!—-]|$)", re.I)


def catalog_photo_request(text: str) -> bool:
    return bool(_PHOTO_DECLARATION.match(text.strip()))


def catalog_declaration(text: str) -> str | None:
    match = _DECLARE.fullmatch(text)
    if not match or _FOOD_ACTION.search(text):
        return None
    body = match["body"].strip()
    basis = _BASIS.search(body)
    explicit_catalog = "каталог" in text[:match.start("body")].lower()
    if not explicit_catalog and (not basis or not _ENERGY.search(body)):
        return None
    unit = "мл" if basis and basis[1].lower().startswith("м") else "г"
    return f"{body.rstrip(' .;')}. Образец продукта 100 {unit}."


def standalone_label(text):
    if _FOOD_ACTION.search(text) or not _BASIS.search(text):
        return None
    energy = stated_energy(text)
    if not energy or energy.basis_g != 100:
        return None
    rest = _BASIS.sub(" ", _ENERGY.sub(" ", text))
    nutrient = r"(?:бел(?:ки|ка|ков|ок)|жир(?:ы|а|ов)?|углевод(?:ы|а|ов)|[бжу])"
    amount = r"\d+(?:[.,]\d+)?"
    rest = re.sub(rf"\b{nutrient}\s*[:=]?\s*{amount}\s*(?:грамм\w*|г)?\b", " ", rest, flags=re.I)
    if re.search(r"\b(?:завтрак\w*|обед\w*|ужин\w*|перекус\w*|половин\w*|треть|четверть|кусок|одну?|один|дв[ае]|"
                 r"три|взя[лт]\w*|добавил\w*|намаза\w*|сдела[лн]\w*|запис\w*|порци\w*|сегодня|вчера|позавчера)\b|"
                 r"\d[.,\d]*\s*(?:мл|л|к?г|грамм\w*|шт\w*|ломтик\w*|кусоч\w*|/\s*\d)\b", rest, re.I):
        return None
    rest = re.sub(r"\b(?:и|но|а|у|в|из|с|по|на|для|это[ймг]?|этого|этой|него|неё|ней|нем|нём|там|тут|"
                  r"продукт[ае]?|марк[аи]|бренд[а]?|компании|упаковк[еи]|этикетк[еи]|написано|указано|составляет|калорийность|ценность|"
                  r"энергетическая|содержится|содержит|на самом деле|точнее|поправка|уточнение)\b",
                  " ", rest, flags=re.I)
    words = re.findall(r"[а-яёa-z]{2,}|\d+(?:[.,]\d+)?%?", rest.casefold())
    return energy, words


def matching_label_items(words, items):
    endings = {"а", "я", "у", "ю", "е", "ы", "и", "ом", "ем", "ов"}
    def matches(word, token):
        word, token = product_word(word), product_word(token)
        if {word, token} == {"фасоли", "фасоль"}:
            return True
        return (word == token or word.startswith(token) and word[len(token):] in endings
                or token.startswith(word) and token[len(word):] in endings)

    result = []
    for index, item in enumerate(items):
        name = " ".join(filter(None, (item["name"], item.get("brand"), item.get("venue"))))
        tokens = re.findall(r"[а-яёa-z]+|\d+(?:[.,]\d+)?%?", name.casefold().replace("ё", "е").replace(",", "."))
        if all(any(matches(word.replace("ё", "е").replace(",", "."), token) for token in tokens) for word in words):
            result.append(index)
    return result


def stated_catalog_identity(text, item):
    declaration = standalone_label(text)
    if not declaration:
        return False
    _, words = declaration
    if not matching_label_items(words, [item]):
        return False
    given = {"name": " ".join(words)}
    markers = [marker for marker in (item.get("brand"), item.get("venue")) if marker] or [item["name"]]
    for marker in markers:
        tokens = re.findall(r"[а-яёa-z]+|\d+(?:[.,]\d+)?%?", marker.casefold())
        if not matching_label_items([token for token in tokens if token not in {"из", "и", "с"}], [given]):
            return False
    return True


def catalog_card(items: list[dict], *, photo=False) -> str:
    title = "Сохранить в базу (в рацион не запишется)" if photo else "Сохранить в каталог"
    return "\n\n".join([title, *(_catalog_item(item) for item in items)])


def _catalog_item(item: dict) -> str:
    evidence = item.get("nutrition_evidence") or {}
    unit = "мл" if evidence.get("nutrition_basis") == "per100ml" else "г"
    ratio = item["grams"] / item["volume_ml"] if unit == "мл" and item.get("volume_ml") else 1
    kcal = round(item["per100"]["kcal"] * ratio, 2)
    title = item["name"]
    brand = item.get("brand")
    if brand and brand.casefold() not in title.casefold():
        title = f"{title} · {brand}"
    lines = [title, f"{kcal:g} ккал на 100 {unit}".replace(".", ",")]
    if evidence.get("kind") == "energy_only":
        known = evidence.get("verified_macros", [])
        figures = [f"{label} {item['per100'][key] * ratio:g} г".replace(".", ",")
                   for key, label in (("protein", "Б"), ("fat", "Ж"), ("carbs", "У")) if key in known]
        lines.append(" · ".join(figures) if figures else "Из пищевой ценности подтверждена калорийность.")
    else:
        lines.append(" · ".join(f"{label} {item['per100'][key] * ratio:.2f}".rstrip("0").rstrip(".").replace(".", ",") + " г"
                               for label, key in (("Б", "protein"), ("Ж", "fat"), ("У", "carbs"))))
    if url := evidence.get("source_url"):
        lines.append(f"Источник: {url}")
    if weight := (item.get("unit_weight_evidence") or {}).get("grams"):
        lines.append(f"Масса 1 шт. — {weight:g} г".replace(".", ","))
    if volume := item.get("package_volume_ml"):
        lines.append(f"Объём упаковки — {volume:g} мл".replace(".", ","))
    return "\n".join(lines)


_N = r"\d+(?:[.,]\d+)?"
_UNIT = r"г(?:рамм(?:а|ов)?)?|мл|миллилитр(?:а|ов)?"
_TITLE = r"[а-яёa-z0-9][а-яёa-z0-9\s%.,«»'-]{1,110}?"
_COUNTED = [
    re.compile(rf"(?:(?:съел[аи]?|выпил[аи]?)\s+)?(?P<grams>{_N})\s*(?P<unit>{_UNIT})\s+(?P<title>{_TITLE})[.!]?", re.I),
    re.compile(rf"(?:(?:съел[аи]?|выпил[аи]?)\s+)?(?P<title>{_TITLE})\s+(?P<grams>{_N})\s*(?P<unit>{_UNIT})[.!]?", re.I),
]


def exact_catalog_action(text, catalog, *, allow_energy_only=False):
    from foodbot.llm import Action, Ingredient

    products = getattr(catalog, "products", None)
    if products is None:
        return None
    portion = next((m for pattern in _COUNTED if (m := pattern.fullmatch(text.strip()))), None)
    if not portion:
        return None
    amount = float(portion["grams"].replace(",", "."))
    if not 0 < amount <= 20000:
        return None
    by_volume = portion["unit"].lower().startswith("м")
    if by_volume:
        # The database may know a volume rate without knowing the drink's density.
        return None
    item = products.lookup_named(portion["title"].strip(), grams=amount)
    if not isinstance(item, dict) or not item.get("name"):
        return None
    partial = (item.get("nutrition_evidence") or {}).get("kind") == "energy_only"
    if partial and not allow_energy_only:
        return None
    ingredient = Ingredient(**{k: item[k] for k in ("name", "brand", "state", "venue")
                               if item.get(k)}, grams=amount, per100=None if partial else item.get("per100"),
                            portion_estimated=False)
    return Action(intent="log_meal", description=item["name"], items=[ingredient])


def product_listing(cards: list[dict]) -> str:
    entries = []
    for card in cards:
        title = card["name"]
        if card.get("brand") and card["brand"].casefold() not in title.casefold():
            title += " · " + card["brand"]
        per100 = card["per100"]
        unit = "мл" if card.get("basis") == "per100ml" else "г"
        energy = f"{per100['kcal']:g}".replace(".", ",")
        nutrients = " · ".join(f"{symbol} {per100[key]:g}".replace(".", ",")
                               for key, symbol in (("protein", "Б"), ("fat", "Ж"), ("carbs", "У"))
                               if per100.get(key) is not None)
        values = f"{energy} ккал на 100 {unit}" + (f" · {nutrients} г" if nutrients else "")
        entries.append(f"• {title}\n{values}")
    return "Мои продукты\n\n" + ("\n\n".join(entries) if entries else
        "Здесь появятся подтверждённые продукты. Укажи название и калорийность с упаковки в обычном сообщении о еде.")
