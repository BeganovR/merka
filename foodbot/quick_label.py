"""Read a complete single-product declaration without a model round trip."""

import re

from foodbot.core import validate_energy
from foodbot.llm import Action, Ingredient
from foodbot.product_memory import distinctive_label_name

_NUMBER = r"\d+(?:[.,]\d+)?"
_GRAMS = r"(?:грамм(?:а|ов)?|г)"
_LABEL = re.compile(
    rf"(?:по этикетке\s*|на этикетке\s*)?на\s+(?:порцию\s+)?(?P<basis>{_NUMBER})\s*{_GRAMS}\s*[:,—-]?\s*"
    rf"(?P<kcal>{_NUMBER})\s*(?:ккал|калорий)\s*[,;]\s*"
    rf"(?:белки|белка|б)\s*[:=]?\s*(?P<protein>{_NUMBER})\s*г?\s*[,;]\s*"
    rf"(?:жиры|жира|ж)\s*[:=]?\s*(?P<fat>{_NUMBER})\s*г?\s*[,;]\s*"
    rf"(?:углеводы|углеводов|у)\s*[:=]?\s*(?P<carbs>{_NUMBER})\s*г?\s*[.!]?\s*$",
    re.I,
)
_NAME = r"(?P<name>[а-яёa-z][а-яёa-z '-]{0,84}?)"
_START = r"(?:съел[аи]?|выпил[аи]?)\s+(?:(?:одну|одно|один)\s+)?"
_PACK = re.compile(
    rf"{_START}{_NAME}[.,]\s*в (?:пачке|упаковке|коробке)\s+(?P<pack>{_NUMBER})\s*{_GRAMS}"
    rf"\s*[,;.]\s*съел[аи]?\s+(?P<count>{_NUMBER})\s+из\s+(?P<units>\d+)", re.I,
)
_PORTIONS = [
    re.compile(rf"{_START}{_NAME}\s+(?P<grams>{_NUMBER})\s*{_GRAMS}", re.I),
    re.compile(rf"{_START}(?P<grams>{_NUMBER})\s*{_GRAMS}\s+{_NAME}", re.I),
]
_OTHER_INTENT = re.compile(
    r"\b(?:и|или|да|плюс|ещ[её]|вдво[её]м|вчера|позавчера|потом|половин\w*|часть|треть|около|"
    r"примерно|почти|больше|меньше|вместо|без|из|не|всего|остат\w*|пачк\w*|упаковк\w*|"
    r"на завтрак|на ужин|на обед|обычн\w*|снова|наш\w*|мо[йёяеи]|съел\w*|выпил\w*)\b", re.I,
)


def complete_label_action(text: str) -> Action | None:
    label = _LABEL.search(text)
    if not label:
        return None
    description = text[:label.start()].strip(" .,;:\n")
    portion = _PACK.fullmatch(description)
    count = None
    if portion:
        count, units, pack = (float(portion[key].replace(",", ".")) for key in ("count", "units", "pack"))
        if not 0 < count <= units or pack <= 0:
            return None
        grams = count * pack / units
    else:
        portion = next((m for pattern in _PORTIONS if (m := pattern.fullmatch(description))), None)
        if not portion:
            return None
        grams = float(portion["grams"].replace(",", "."))
    name = portion["name"].strip()
    brand = None
    declared_brand = re.fullmatch(r"(.+?)\s+(?:марки|бренда|от компании)\s+(.+)", name, re.I)
    if declared_brand:
        name, brand = declared_brand.groups()
    if _OTHER_INTENT.search(name) or (brand and _OTHER_INTENT.search(brand)):
        return None
    if not brand and len(name.split()) > 1 and not distinctive_label_name(name):
        return None
    basis = float(label["basis"].replace(",", "."))
    if basis <= 0:
        return None
    raw = {key: float(label[key].replace(",", ".")) for key in ("kcal", "protein", "fat", "carbs")}
    per100 = {key: value * 100 / basis for key, value in raw.items()}
    try:
        validate_energy(per100)
        ingredient = Ingredient(name=name, brand=brand, grams=grams, unit_count=count, portion_estimated=False,
                                user_label=True, label_basis_g=basis, label_macros=raw, per100=per100)
    except ValueError:
        return None
    return Action(intent="log_meal", description=name, items=[ingredient])
