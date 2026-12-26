"""Quantities explicitly given in a food message or its transcript."""

import re
from dataclasses import dataclass, field, replace

from foodbot.core import validate_item

_NUMBER = r"\d+(?:[.,]\d+)?"
_GRAM = r"(?:грам(?:м[а-яё]*)?|г|g)(?![а-яёa-z])"
_ML = r"(?:миллилитр[а-яё]*|мл|ml)(?![а-яёa-z])"
_VOLUME = re.compile(rf"(?<![\d.,-])({_NUMBER})(?:\s+ровно)?\s*{_ML}", re.I)
_MASS = re.compile(rf"(?<![\d.,-])({_NUMBER})(?:\s+ровно)?\s*{_GRAM}", re.I)
_ENERGY = re.compile(rf"(?<![\d.,-])({_NUMBER})\s*(?:ккал|килокалори[а-яё]*|калори[а-яё]*|kcal)\b", re.I)
_BASIS = re.compile(rf"(?:\b(?:на|в)\s*(?:порци[яюи]\s*)?|/\s*)({_NUMBER}|сто)\s*({_GRAM}|{_ML})", re.I)
_TOTAL_ENERGY = re.compile(
    r"\b(?:итого|всего(?:\s+за\s+порцию)?|суммарно|в\s+сумме|вместе)\s*[:=—–-]?\s*"
    r"(?:(?:примерно|около|приблизительно)\s+|[≈~]\s*)?$", re.I,
)
_QUALIFIED_ENERGY = re.compile(
    r"\b(?:всего за день|вместе(?!\s+с\s+(?:упаковкой|тарой)\b)|суммарно|в сумме|в среднем|"
    r"сколько|верно ли|правда ли|точно ли)\b", re.I,
)
_SINGLE = (r"(?:(?:одн(?:ой|ом|у)|один|1)\s+)?(?:порци[юия]|штук[еу]|батончик[е]?|шоколадк[еу]|"
           r"упаковк[еу]|сыр(?:ок|ке)|пакетик[е]?)\b")
_UNIT = re.compile(rf"(?:\b(?:на|за|в)\s+|/\s*){_SINGLE}", re.I)
_MACRO = r"(?:бел(?:к[аиов]*|ок)|жир[а-яё]*|углевод[а-яё]*|[бжу])"
_UNCERTAIN = re.compile(r"(?:\b(?:примерно|приблизительно|порядка|около|наверное|кажется|или|не)|[~≈<>±])\s*$", re.I)
_AMOUNTS = {"protein": 4, "fat": 9, "carbs": 4}
_PACKAGING = r"(?:упаковк\w*|пачк\w*|коробк\w*|пакет\w*)"
_PACK_TOTAL_PREFIX = (
    rf"\b(?:всего(?:\s+тут)?\s+было|всего|было|в\s+{_PACKAGING}(?:\s+было)?)\s+"
    r"(\d+)\s+([а-яёa-z]{2,})\s+(?:в\s+сумме|вместе|общим\s+весом|суммарно)\s+"
)
_PACK_TOTAL = re.compile(rf"{_PACK_TOTAL_PREFIX}({_NUMBER})\s*{_GRAM}", re.I)
_COUNT_WORDS = {"один": 1, "одна": 1, "одну": 1, "одно": 1, "две": 2, "два": 2, "три": 3, "четыре": 4}
_LEFTOVER = r"(?:остал(?:ось|ись)|остат(?:ок|ка|ке|ки|ков))"
_PORTION_CUE = re.compile(r"\b(?:съел[аи]?|съем|выпил[аи]?|отпил[аи]?|моя порция|мне достал\w*)\b", re.I)
_SINGLE_UNIT_MASS = re.compile(
    rf"\b(?:всего\s+)?в\s+одн(?:ом|ой)\s+(?P<unit>[а-яё]{{3,}})\s+"
    rf"(?:(?:всего|было|весит|ровно)\s+)*(?P<mass>{_NUMBER})\s*{_GRAM}", re.I)
_UNIT_MASS = re.compile(
    rf"\bв\s+(?P<unit>{_PACKAGING})\s+(?:(?:всего|было|весит|ровно)\s+)*"
    rf"(?P<mass>{_NUMBER})\s*{_GRAM}", re.I)
_EATEN_UNIT_FRACTION = re.compile(
    r"\b(?:съел[аи]?|выпил[аи]?)\s+(?:(?:примерно|около|приблизительно)\s+)?"
    r"(?P<fraction>половин(?:у|ку)|треть|четверть|(?:1|одну)\s+(?:вторую|третью|четв[её]ртую)|"
    r"1\s*/\s*[234])\s+(?P<unit>[а-яё]{3,})\b", re.I)
_FRACTION_DIVISORS = {"половину": 2, "половинку": 2, "вторую": 2, "треть": 3, "третью": 3,
                      "четверть": 4, "четвертую": 4, "четвёртую": 4}
_HALVED_DIFFERENCE = re.compile(
    rf"\s*(?:(?:получается|то есть|съел примерно|ещ[её] раз)[\s,]+)*"
    rf"({_NUMBER})\s*(?:минус|[-−–])\s*({_NUMBER})[\s,]+"
    rf"(?:(?:и|потом|вс[её] это|вместе|разделить|поделить)[\s,]+)*(?:пополам|на (?:два|2))\s*",
    re.I)


def _non_consumed_mass(before, after):
    clause = re.split(r"[,;.!?\n]", before)[-1]
    # Retail mass and leftovers can include a food name, so name matching is insufficient.
    unless_eaten = _PORTION_CUE.split(clause)[-1]
    return (
        re.search(rf"\b(?:{_PACKAGING}|{_LEFTOVER})\b", unless_eaten, re.I)
        or re.search(rf"{_PACK_TOTAL_PREFIX}$", unless_eaten, re.I)
        or re.match(rf"\s*(?:{_LEFTOVER}\b|(?:в|по)\s+{_PACKAGING}\b|(?:минус|вычесть)\b|[-−–]\s*\d)", after, re.I)
    )


def non_consumed_masses(text):
    return {_number(mass[1]) for mass in _MASS.finditer(text)
            if not any(b.start() <= mass.start() < b.end() for b in _BASIS.finditer(text))
            and _non_consumed_mass(text[:mass.start()], text[mass.end():])}


def halved_remainder(text):
    if not re.search(r"минус|[-−–]", text, re.I):
        return None
    weights, approximate = non_consumed_masses(text), set()
    clauses = re.split(r"[;\n]|[.!?](?=\s|$)", text)
    for clause in clauses:
        for mass in _MASS.finditer(clause):
            if (_UNCERTAIN.search(clause[:mass.start()]) or
                    re.search(r"\bс\s+упаковкой\b|\bс\s+тарой\b", clause, re.I)):
                approximate.add(_number(mass[1]))
    calculations = set()
    for index, clause in enumerate(clauses):
        match = _HALVED_DIFFERENCE.fullmatch(clause)
        if match:
            if index and re.search(r"\b(?:цен[аыу]|рубл\w*|стоимость|скидк\w*|ккал|калори[яйи])\b",
                                   clauses[index-1], re.I) and not _MASS.search(clauses[index-1]):
                return None
            total, remaining = map(_number, match.groups())
            if {total, remaining} <= weights and 0 < remaining < total <= 20000:
                calculations.add(((total - remaining) / 2, bool({total, remaining} & approximate)))
            else:
                return None
    return calculations.pop() if len(calculations) == 1 else None


def _number(value):
    return 100.0 if value.lower() == "сто" else float(value.replace(",", "."))


_NUTRIENT_NAMES = {"protein": r"(?:б(?:елки|елка|елков|елок)?|протеин[аы]?)", "fat": r"ж(?:иры|ира|иров|ир)?",
                   "carbs": r"у(?:глеводы|глеводов|глевода)?"}
_NUTRIENT_GAP = r"\s*(?:(?:у него|у неё|в н[её]м|в ней|всего|содержится|ровно)\s+)*(?:[:=—–]\s*|-\s+)?"
_NON_MASS_WORD = re.compile(rf"\s*(?!{_GRAM})[^\W\d_]", re.I)
_GENITIVE_MACRO = r"(?:белк(?:а|ов)|протеина|жир(?:а|ов)|углевод(?:а|ов))\b"
_SHARED_ZERO = re.compile(rf"\b({_GENITIVE_MACRO})\s+и\s+({_GENITIVE_MACRO}){_NUTRIENT_GAP}"
                          r"(?:ноль\b|0(?![\d.,]\d|\d|\s*[-–]\s*\d))", re.I)
_SPOKEN_MACRO = re.compile(
    rf"{_BASIS.pattern}|\b{_MACRO}{_NUTRIENT_GAP}{_NUMBER}(?:\s*{_GRAM})?"
    rf"|(?<![\w.,-])(?:ровно\s+)?(?P<value>{_NUMBER})"
    rf"(?P<marker>\s*{_GRAM}\s+|\s+ровно\s+|\s+)(?P<nutrient>{_GENITIVE_MACRO})", re.I)
_SPOKEN_ONE_PROTEIN = re.compile(
    rf"(\bна\s+(?:сто|100)\s*{_GRAM}(?:\s+продукта)?\s*[,=:]?\s*)"
    rf"один\s+(белок)\s+({_NUMBER})\s*({_GENITIVE_MACRO})", re.I)


def _spoken_macro_order(text):
    text = re.sub(rf"(?<![\w.,-])(\d+)\s+с половиной\s+{_GRAM}\s+({_GENITIVE_MACRO})",
                  r"\2 \1.5 г", text, flags=re.I)
    text = re.sub(
        rf"\b{_GRAM}\s+{_GENITIVE_MACRO}\s+(?={_NUMBER}\s*{_GRAM}\s+{_GENITIVE_MACRO})",
        lambda m: m[0] if re.search(r"\d\s*$", m.string[:m.start()]) else "",
        text, flags=re.I,
    )
    text = _SHARED_ZERO.sub(r"\1 0 и \2 0", text)

    def normalize(match):
        before = text[:match.start()]
        if not match["nutrient"] or _UNCERTAIN.search(before) or re.search(r"\d\s*[-–—]\s*$", before):
            return match[0]
        if not match["marker"].strip() and not match[0].casefold().startswith("ровно"):
            clause = re.split(r"[;\n]|[.!?](?=\s)", before)[-1]
            if not (_BASIS.search(clause) or _ENERGY.search(clause)):
                return match[0]
        return f"{match['nutrient']} {match['value']} г"

    return _SPOKEN_MACRO.sub(normalize, text)


def _macro_rates(text):
    text = _spoken_macro_order(text)
    macros, bases = {}, {}
    for key, label in _NUTRIENT_NAMES.items():
        matches = list(re.finditer(rf"\b(?:{label}){_NUTRIENT_GAP}({_NUMBER})(?!\d|[.,]\d)", text, re.I))
        if key == "carbs":
            matches = [m for m in matches if not (
                re.match(r"у\s+\d", m[0], re.I) and _NON_MASS_WORD.match(text, m.end())
            )]
        if len(matches) > 1 and all(
            re.fullmatch(rf"\s*(?:{_GRAM})?\s*[,;]?\s*(?:(?:ну|точнее)\s+)?", text[a.end():b.start()], re.I)
            and (_number(a[1]) == _number(b[1]) or
                 _number(a[1]).is_integer() and _number(a[1]) == int(_number(b[1])))
            for a, b in zip(matches, matches[1:])
        ):
            matches = matches[-1:]
        if len(matches) != 1:
            continue
        match, = matches
        if _UNCERTAIN.search(text[:match.start()]) or re.match(r"\s*[-–—]\s*\d", text[match.end():]):
            continue
        clause_start = max((m.end() for m in re.finditer(r"[;\n]|[.!?](?=\s)", text[:match.start()])), default=0)
        clause_end = re.search(r"[;\n]|[.!?](?=\s)", text[match.end():])
        end = match.end() + clause_end.start() if clause_end else len(text)
        local = list(_BASIS.finditer(text, clause_start, end))
        following = next((b for b in local if b.start() >= match.end() and
                          re.fullmatch(rf"\s*(?:{_GRAM})?\s*", text[match.end():b.start()], re.I)), None)
        preceding = [b for b in local if b.end() <= match.start()]
        basis = following or (preceding[-1] if preceding else local[0] if len(local) == 1 else None)
        if basis:
            amount = _number(basis[1])
            if not 0 < amount <= 20000 or _UNCERTAIN.search(text[:basis.start()]):
                continue
            bases[key] = (amount, bool(re.fullmatch(_ML, basis[2], re.I)))
        macros[key] = _number(match[1])
    if set(macros) == {"carbs"} and re.search(
        r"(?:^|[.,;]\s*|\b(?:там|в составе|из бжу|в н[её]м|в ней|это)\s+)"
        r"только\s+углевод(?:ы|ов)\b", text, re.I
    ):
        macros.update(protein=0.0, fat=0.0)
    if "carbs" not in macros and re.search(r"\b(?:без углеводов|углеводов нет)\b", text, re.I):
        macros["carbs"] = 0.0
    return macros, bases


def _glass_estimate_ml(text):
    match = re.search(r"(?:(?<!не )\b(?:выпил[аи]?|пью)\s+|^\s*)"
                      r"(?:(?:примерно|приблизительно|около|ну|не знаю|где-то|обычный|один|целый|стандартный)"
                      r"[\s,]+)*(?:стакан|стаканчик)\b", text, re.I)
    return 250.0 if match else None


def _label_continuation(part):
    value = re.sub(r"^(?:[\s,]+|\b(?:грамм(?:ов|а)?|плюс|тут|здесь|ну|"
                   r"чтобы ты понимал|на всякий случай|я говорю)\b)*", "", part, flags=re.I)
    value = re.sub(r"^(?:его|е[её]|у него|у не[её])\s+(?:кбжу|бжу|пищевая ценность)\s*[:—–-]?\s*",
                   "", value, flags=re.I)
    value = re.sub(r"^калорийность\s+", "", value, flags=re.I)
    if _BASIS.match(value) or re.match(
        rf"(?:по этикетке|это (?:его|её|ее) калории\b|(?:и\s+)?{_NUMBER}\s*(?:ккал|калори)|"
        rf"{_MACRO}{_NUTRIENT_GAP}\d)", _spoken_macro_order(value), re.I
    ):
        return True
    if re.fullmatch(r"(?:было|всего)\s+\d+\s*(?:штук\w*|шт)", value, re.I):
        return True
    if re.match(r"(?:(?:то есть|получается)\s+)?(?:я\s+)?съел[аи]?\s+(?:сейчас\s+)?"
                r"(?:\d+(?:[.,]\d+)?|одну|две|три|четыре)\s+шт(?:ук[аиу]?)?\s*$", value, re.I):
        return True
    if re.fullmatch(rf"(?:(?:а\s+)?чтобы посчитать[^,]{{0,60}},\s*)?(?:нужно\s+)?{_NUMBER}\s*{_GRAM}\s+"
                    r"(?:разделить|поделить)\s+на\s+\d+\s+шт(?:ук[аи]?)?", value, re.I):
        return True
    return _HALVED_DIFFERENCE.fullmatch(part) or bool(_MASS.search(value) and re.fullmatch(
        rf"(?:\s|[,\d.]|{_GRAM}|\b(?:{_LEFTOVER}|{_PACKAGING}|вместе|всего|в|с)\b)+", value, re.I))


def label_scopes(text, items):
    text = re.sub(rf"(\bсъел[аи]?\s+){_NUMBER}[\s.,]+(?:ой|точнее)[\s.,]+(?={_NUMBER})",
                  r"\1", text, flags=re.I)
    if len(items) == 1:
        return {id(items[0]): text}
    def tokens(value):
        words = re.findall(r"[а-яёa-z]{3,}|\d+(?:[.,]\d+)?\s*%",
                           value.casefold().replace("ё", "е").replace(",", ".").replace(" %", "%"))
        inflected = {w[:-1] for w in words if len(w) >= 4 and w[-1] in "аеуяыи"}
        return set(words) | inflected | {w[:5] for w in words if w.isalpha()}

    scopes = {}
    names = {id(item): tokens(" ".join(filter(None, [item.name, item.brand, item.venue]))) for item in items}
    for match in re.finditer(r"\b(?:у этих|у этого|у этой)\s+([а-яё]{5,})\s+от\s+([а-яёa-z]{2,})\b",
                             text, re.I):
        alias, brand = (v.casefold() for v in match.groups())
        variant = tokens(" ".join(text[match.end():].lstrip(" ,").split(maxsplit=3)[:3]))
        candidates = [item for item in items if any(word.startswith(alias[:4]) for word in names[id(item)])
                      and (item.brand and brand.startswith(item.brand.casefold()) or
                           not item.brand and names[id(item)] & variant)]
        if len(candidates) == 1:
            names[id(candidates[0])].add(alias[:5])
    prefixes = sorted({t for markers in names.values() for t in markers if t.isalpha()})
    if not prefixes:
        return {}
    start = rf"(?:{'|'.join(map(re.escape, prefixes))})[а-яёa-z]*\b"
    text = re.sub(rf",\s*(?={start})", ";", text, flags=re.I)
    addition = (rf"(?:(?:на (?:всю|весь) \w+)\s+)?(?:{_NUMBER}\s*{_GRAM}\s+)?"
                rf"(?:моего\s+|моей\s+)?(?:[а-яёa-z-]+\s+){{0,2}}?{start}")
    text = re.sub(rf"\s+(?:плюс|также)\s+(?={addition})", " ; ", text, flags=re.I)
    spoon_count = rf"(?:{_NUMBER}|одна|одну|две|три|четыре|пять|пол)"
    text = re.sub(rf"\s+(?={spoon_count}\s+(?:чайн|столов)\w*\s+ложк\w*\s+{start})"
                  rf"|\s+и\s+(?=(?:совсем\s+)?немного\s+{start})", " ; ", text, flags=re.I)
    text = re.sub(r"\s+плюс\s+(?=(?:(?:я|мы)\s+)?(?:(?:на|по)ложил\w*|добавил\w*|съел\w*|выпил\w*|взял\w*)\b)",
                  " ; ", text, flags=re.I)
    previous = None
    for clause in re.split(r"[;\n]|[.!?](?=\s)", text):
        parts = re.split(rf"\s+и\s+(?={start})", clause, flags=re.I)
        if len(parts) > 1 and not all(_ENERGY.search(part) for part in parts[:-1]):
            parts = [clause]
        for part in parts:
            if not part.strip(" \t.,"):
                continue
            words = tokens(part)
            matches = {key: words & markers for key, markers in names.items() if words & markers}
            if matches:
                candidates = [key for key, found in matches.items() if all(
                    other == key or markers < found for other, markers in matches.items())]
                previous = candidates[0] if len(candidates) == 1 else None
            elif not _label_continuation(part):
                previous = None
            if previous is not None:
                scopes.setdefault(previous, []).append(part)
    return {key: ". ".join(parts) for key, parts in scopes.items()}


@dataclass(frozen=True)
class StatedEnergy:
    kcal: float
    basis_g: float | None
    quote: str
    macros: dict
    by_volume: bool = False
    measured_ml: float | None = None
    estimated_ml: float | None = None
    macro_bases: dict = field(default_factory=dict)
    assumed_basis: bool = False
    mass_measured: bool = False

    def apply(self, item, *, unknown_macros=False):
        basis = self.basis_g or item["grams"] / (item.get("unit_count") or 1)
        volume = self.measured_ml or item.get("volume_ml") or self.estimated_ml
        estimated_volume = bool(volume and not self.measured_ml and (
            item.get("portion_estimated") or self.estimated_ml))
        if self.by_volume:
            if not volume:
                return None
            basis *= item["grams"] / volume
        if volume:
            item = {**item, "volume_ml": volume}
            if estimated_volume and not self.mass_measured:
                item["portion_estimated"] = True
        kcal = self.kcal * 100 / basis
        if not 0 <= kcal <= 1000:
            return None
        specified = {}
        for key, value in self.macros.items():
            macro_basis = basis
            if key in self.macro_bases:
                macro_basis, by_volume = self.macro_bases[key]
                if by_volume:
                    if not volume:
                        continue
                    macro_basis *= item["grams"] / volume
            specified[key] = value * 100 / macro_basis
        missing = set(_AMOUNTS) - specified.keys()
        values = {**(item.get("per100") or {}), **specified, "kcal": kcal}
        alcohol = item.get("alcohol_g_per100") or 0
        fixed_energy = sum(values[key] * _AMOUNTS[key] for key in specified) + 7 * alcohol
        if missing == {"carbs"} and abs(kcal - fixed_energy) <= 2:
            values["carbs"] = 0.0
        if self.by_volume and specified and missing:
            unknown_macros = True
        if unknown_macros:
            values.update(dict.fromkeys(missing, 0.0))
        if any(key not in values for key in missing):
            if kcal != 0:
                return None
            values.update(dict.fromkeys(missing, 0.0))
        estimated_energy = sum(values[key] * _AMOUNTS[key] for key in missing)
        if missing and not unknown_macros and (abs(fixed_energy + estimated_energy - kcal) > max(12, .15 * kcal) or kcal == 0):
            if not estimated_energy and kcal - fixed_energy > 15:
                return None
            if estimated_energy:
                ratio = max(0.0, kcal - fixed_energy) / estimated_energy
                free_mass = max(0.0, 100 - alcohol - sum(specified.values()))
                ratio = min(ratio, free_mass / sum(values[key] for key in missing))
                for key in missing:
                    values[key] *= ratio
        result = {**item, "per100": values, "user_label": not missing and not self.assumed_basis,
                "source": "estimate" if missing or self.assumed_basis else "label",
                "source_ref": "Этикетка пользователя", "needs_confirmation": True,
                "nutrition_evidence": {"kind": "energy_only" if missing else "label", "variant_exact": True,
                    "nutrition_basis": "per100ml" if self.by_volume else ("per100g" if self.basis_g == 100 else "portion"),
                    "portion_g": basis, "evidence_quote": self.quote,
                    "verified_macros": sorted(specified),
                    **({"volume_estimated": True} if estimated_volume else {}),
                    **({"mass_measured": True} if self.mass_measured else {}),
                    **({"estimated_basis": True} if self.assumed_basis or
                       self.basis_g is None and item.get("portion_estimated", True) else {}),
                    **({"unknown_macros": sorted(missing)} if unknown_macros and missing else {})}}
        try:
            validate_item(result)
        except ValueError:
            return None
        return result


def stated_energy(text):
    original_text = text
    text = _SPOKEN_ONE_PROTEIN.sub(r"\1\2 1 г, \4 \3 г", text)
    text = _PACK_TOTAL.sub("", text)
    text = re.sub(
        rf"((?:{_BASIS.pattern}))\.(?=\s+(?:{_MACRO}{_NUTRIENT_GAP}\d|"
        rf"(?:ровно\s+)?{_NUMBER}\s*(?:{_GRAM}\s+)?{_GENITIVE_MACRO}))",
        r"\1:",
        text,
        flags=re.I,
    )
    energies = list(_ENERGY.finditer(text))
    if len(energies) == 2:
        previous, total = energies
        cue = _TOTAL_ENERGY.search(text, previous.end(), total.start())
        if cue and _BASIS.search(text, 0, cue.start()) and not _BASIS.search(text, total.end()):
            text = text[:cue.start()]
            energies = [previous]
    if len(energies) != 1:
        return None
    energy = energies[0]
    if re.search(r"(?<![\d.,])\d+\s+$", text[:energy.start()]):
        return None
    if _UNCERTAIN.search(text[:energy.start()]) or re.search(r"\d\s*[–—-]\s*$", text[:energy.start()]):
        return None
    bases = list(_BASIS.finditer(text))
    linked = []
    for basis in [*bases, *_UNIT.finditer(text)]:
        start = min(energy.start(), basis.start())
        end = max(energy.end(), basis.end())
        gap = text[min(energy.end(), basis.end()):max(energy.start(), basis.start())]
        if re.fullmatch(r"[\s,:()=—–-]*(?:(?:содержится|приходится|составляет|написано|указано|это(?:\s+вс[её])?)\s*)?", gap, re.I):
            linked.append((basis, text[start:end]))
    if not linked and bases and len({(_number(b[1]), bool(re.fullmatch(_ML, b[2], re.I))) for b in bases}) == 1:
        basis = next((b for b in reversed(bases) if b.end() <= energy.start()), bases[0])
        lo, hi = sorted((basis, energy), key=lambda m: m.start())
        gap = text[lo.end():hi.start()]
        nutrition_terms = re.sub(rf"\b{_MACRO}\s*[:=]?\s*{_NUMBER}\s*(?:{_GRAM})?", " ",
                                 _spoken_macro_order(gap), flags=re.I)
        nutrition_terms = re.sub(r"\b(?:и|продукта|содержится|содержит|содержат|калорийность|энергетическая|ценность|составляет|написано)\b",
                                 " ", nutrition_terms, flags=re.I)
        if lo is basis:
            nutrition_terms = re.sub(r"^\s*[а-яёa-z-]+\s+(?=\s*[,.;:]|\s*$)", "", nutrition_terms, flags=re.I)
        named_basis = (lo is basis and re.fullmatch(r"[\s«»()а-яёa-z-]{1,95}", gap, re.I)
                       and not re.search(r"\b(?:съе\w*|выпи\w*|порци\w*|всего|примерно|около|кажется|или|не|"
                                         r"вместе|получ\w*|килоджоул\w*|кдж)\b", gap, re.I))
        if named_basis or not re.search(r"[^\s.,;:()=—–-]", nutrition_terms):
            linked.append((basis, text[lo.start():hi.end()]))
    if len(linked) == 1:
        basis, quote = linked[0]
        start, end = min(energy.start(), basis.start()), max(energy.end(), basis.end())
        clause_prefix = re.split(r"[;\n]|[.!?](?=\s)", text[:start])[-1]
        if (_UNCERTAIN.search(text[:basis.start()]) or _QUALIFIED_ENERGY.search(clause_prefix)
                or re.match(r"\s*\?", text[end:])):
            return None
        grams = _number(basis[1]) if basis.re is _BASIS else None
        if basis.re is _UNIT and re.search(r"порци|упаковк", basis.group(), re.I):
            if not re.search(r"\b(?:съел[аи]?|выпил[аи]?)\s+(?:(?:одну|один|1|две|\d+)\s+)?"
                             r"(?:порци[юи]|упаковк[уи])\b", text, re.I):
                masses = list(_MASS.finditer(text, 0, energy.start()))
                if ("порци" not in basis.group().casefold() or len(masses) != 1
                        or re.search(rf"\b(?:{_PACKAGING}|половин\w*|треть\w*|четверт\w*|дол[яию]|{_LEFTOVER})\b|\d\s*/\s*\d",
                                     text, re.I)):
                    return None
                mass = masses[0]
                if (_UNCERTAIN.search(text[:mass.start()])
                        or not re.fullmatch(r"[\s,:()=—–-]*", text[mass.end():energy.start()])):
                    return None
                grams = _number(mass[1])
                quote = text[mass.start():max(basis.end(), energy.end())]
        if grams is None or 0 < grams <= 20000:
            macro_text = re.sub(r"(\d+)\s+(?:и\s+)?(\d{1,2})(?=\s*(?:грамм|г\b))",
                                r"\1.\2", text, flags=re.I)
            macros, macro_bases = _macro_rates(macro_text)
            by_volume = basis.re is _BASIS and bool(re.fullmatch(_ML, basis[2], re.I))
            volume = estimated = None
            needs_volume = by_volume or any(volume_basis for _, volume_basis in macro_bases.values())
            if needs_volume:
                volumes = [(_number(v[1]), bool(_UNCERTAIN.search(text[:v.start()]))) for v in _VOLUME.finditer(text)
                           if not any(b.start() <= v.start() < b.end() for b in bases)
                           and not re.search(r"\b(?:не|или)\s*$|[<>±]\s*$", text[:v.start()], re.I)
                           and (re.search(r"\b(?:выпил[аи]?|отпил[аи]?)\s*$", text[:v.start()], re.I)
                                or not re.search(r"бутылк|пачк|упаковк|половин|дол[яюи]|шт\b|\d/\d", text, re.I))]
                if len(set(volumes)) == 1 and 0 < volumes[0][0] <= 20000:
                    amount, approximate = volumes[0]
                    if approximate:
                        estimated = amount
                    else:
                        volume = amount
                if volume is None and estimated is None:
                    estimated = _glass_estimate_ml(text)
            if macros:
                quote = original_text[:2000]
            return StatedEnergy(_number(energy[1]), grams, quote, macros, by_volume, volume, estimated, macro_bases)
    return None


_DECLARED_RECIPE_EATEN = re.compile(
    rf"(?:[,.;\n]\s*(?:и\s+)?|\s+и\s+)(?:я\s+)?(?:сегодня\s+)?(?:съел[аи]?|поел[аи]?|ел[аи]?)\s+"
    rf"(?:(?:его|е[её])\s+)?(?:ровно\s+)?({_NUMBER})\s*{_GRAM}[.!\s]*$", re.I,
)


def recipe_declaration(text):
    """Read a deliberate recipe save containing exact nutrition per 100 g."""
    eaten = _DECLARED_RECIPE_EATEN.search(text)
    grams = _number(eaten[1]) if eaten else None
    declaration = text[:eaten.start()] if eaten else text
    if "?" in text or re.match(r"\s*если\b", text, re.I) or re.search(
        r"\b(?:съел[аи]?|съ[её]м|ел[аи]?|поел[аи]?|выпил[аи]?|запиши\s+в\s+рацион)\b",
        declaration, re.I,
    ) or grams is not None and not 0 < grams <= 20000:
        return None
    name = re.search(
        r"(?<!не )\b(?:(?:пригот(?:овил[аи]?|отовлен[ао]?)|сварил[аи]?|сделал[аи]?)\s+|"
        r"(?:запомни|сохрани)\s+(?:рецепт|блюдо)(?:\s*[:—–-]\s*|\s+))"
        r"(?:(?:недавно|сегодня|вчера|мой|мо[ёе]|мою)\s+)*"
        r"([^,.!?;:\n]{2,180}?)(?=\s+(?:у\s+(?:него|не[её])|в\s+(?:н[её]м|ней)|"
        r"(?:кбжу\s+)?на\s+(?:100|сто)|готовый\s+выход|всего\s+получ)\b|\s*[,.:!?;\n])",
        declaration, re.I,
    )
    if not name:
        return None
    title = re.sub(r"\s+(?:недавно|сегодня|вчера)$", "", name[1].strip(), flags=re.I)
    title = title.strip(" «»\"–—-")
    if not re.search(r"[а-яёa-z]", title, re.I):
        return None
    report = cooked_nutrition_report(declaration)
    if report:
        energy, ready, _, _ = report
    else:
        rate_text = re.sub(
            rf"(\bна\s+(?:100|сто)\s*{_GRAM})(?:\s+готового\s+(?:перемешанного\s+)?блюда)?"
            rf"\s*(?:получается\s*)?[~≈]\s*(?={_NUMBER}\s*ккал\b)",
            r"\1 — ", declaration, flags=re.I,
        )
        energy = stated_energy(rate_text)
        output = re.search(
            rf"\b(?:готовый\s+выход|всего\s+получил[аои]сь|вес\s+всего\s+блюда)\s*[:=—–-]?\s*"
            rf"({_NUMBER})\s*{_GRAM}", declaration, re.I)
        ready = _number(output[1]) if output else None
    if (not energy or energy.basis_g != 100 or energy.by_volume
            or set(energy.macros) != set(_AMOUNTS)
            or any(basis != (100, False) for basis in energy.macro_bases.values())
            or ready is not None and not 0 < ready <= 50000):
        return None
    return title, energy, ready, grams


def stated_home_rate(scope):
    text = re.sub(rf"\s*/\s*(?={_NUMBER}\s*{_GRAM}\s+{_GENITIVE_MACRO})", ", ", scope)
    text = re.sub(rf"(?:\b(?:примерно|около)\s+|[≈~]\s*)(?={_NUMBER}\s*(?:ккал|килокалори))",
                  "", text, flags=re.I)
    rate = stated_energy(text)
    if (rate and rate.basis_g == 100 and not rate.by_volume
            and rate.macros.keys() == _AMOUNTS.keys()
            and all(basis == (100, False) for basis in rate.macro_bases.values())):
        return replace(rate, quote=scope[:2000])
    return None


def cooked_nutrition_report(text):
    text = text.replace("**", "  ")
    yield_pattern = re.compile(
        rf"\b(?:вес\s+(?:всего\s+)?готов\w*\s+(?P<dish>[^\n.!?]{{1,160}}?)\s+"
        rf"(?:составил[аио]?|получился)|(?:готовый|итоговый)\s+выход(?:\s+готового\s+блюда)?)"
        rf"\s*[:=—–-]?\s*[~≈]?\s*(?P<grams>{_NUMBER})\s*{_GRAM}", re.I)
    yields = list(yield_pattern.finditer(text))
    rates = list(re.finditer(
        rf"\b(?:кбжу|пищевая\s+ценность)\s+на\s+100\s*{_GRAM}\s*[:=—–-]\s*(?=\d)", text, re.I))
    if len(yields) != 1 or not rates:
        return None
    declared = []
    for rate in rates:
        # A numeric rate ends before totals, example portions, or the next sentence.
        line = re.split(r"\.(?=\s|$)|[!?]", text[rate.start():].split("\n", 1)[0], maxsplit=1)[0]
        energy = stated_energy(line)
        if (energy and energy.basis_g == 100 and set(energy.macros) == set(_AMOUNTS)
                and all(basis == (100, False) for basis in energy.macro_bases.values())):
            declared.append((rate, energy))
    if len(declared) != 1:
        return None
    rate, energy = declared[0]
    cooked = yields[0]
    grams = _number(cooked["grams"])
    if 0 < grams <= 50000:
        return energy, grams, cooked["dish"] or "", text[:min(cooked.start(), rate.start())]
    return None


def counted_portion(text, item):
    counts = {"один": 1, "одна": 1, "одну": 1, "две": 2, "два": 2, "три": 3, "четыре": 4,
              "половину": .5, "половина": .5}
    for token in re.findall(r"[а-яёa-z]{3,}", item.name.casefold()):
        pattern = (rf"(?<![\w.,])({_NUMBER}|{'|'.join(counts)})\s+{re.escape(token[:5])}[а-яёa-z]*"
                   rf"\s+(?:(по|весом|массой)\s+)?({_NUMBER})\s*{_GRAM}")
        match = re.search(pattern, text, re.I)
        if match and not _UNCERTAIN.search(text[:match.start()]):
            count = counts.get(match[1].casefold())
            if count is None:
                count = _number(match[1])
            if (match[2] or count <= 1) and 0 < count * _number(match[3]) <= 20000:
                return count, count * _number(match[3])
    return None


def measured_grams(text, item, *, require_weighed=False):
    bases = list(_BASIS.finditer(text))
    amounts = []
    measured = []
    for mass in _MASS.finditer(text):
        if any(b.start() <= mass.start() < b.end() for b in bases):
            continue
        if any(unit.start("mass") == mass.start() for unit in _SINGLE_UNIT_MASS.finditer(text)) and re.search(
            r"\b(?:половин\w*|треть|четверть)\b", text, re.I
        ):
            continue
        before, after = text[:mass.start()], text[mass.end():]
        if (_non_consumed_mass(before, after) or _UNCERTAIN.search(before) or re.match(rf"\s+{_MACRO}\b", after, re.I)
                or re.search(rf"\b{_MACRO}{_NUTRIENT_GAP}$", before, re.I)):
            continue
        weighed = re.search(r"\b(?:взвесил[аи]?|на весах|моя порция|вес порции|вес моей порции|"
                            r"съе(?:л[аи]?|м)|съём|(?:вы|от)пил[аи]?|положил[аи]?|добавил[аи]?)\s*"
                            r"(?:(?:получилось|оказалось|было|если что|ровно)[\s,]+)*[:=—–-]?\s*$", before, re.I)
        if weighed:
            measured.append(_number(mass[1]))
        else:
            if require_weighed:
                continue
            whole_item = (re.search(r"\bв (?:ней|н[её]м) всего\s*$", before, re.I)
                          and re.match(r"\s*(?:[.,;!?]|$|на\s+\d)", after, re.I)
                          and getattr(item, "unit_count", None) in (None, 1))
            if (not whole_item and re.search(r"(?:упаковк\w*|пачк\w*|коробк\w*|пакет\w*|всего|порци\w*|по|из|на|от|до|или)"
                          r"\s*[:=—–-]?\s*(?:вес(?:ом|ит)\s*)?$", before, re.I)
                    or re.match(r"\s*(?:в\s+(?:пачке|упаковке)|на\s+(?:штук|порци))", after, re.I)):
                continue
            around = (re.split(r"[,;.!?\n]", before)[-1] + " " + re.split(r"[,;.!?\n]", after)[0]).casefold()
            tokens = re.findall(r"[а-яёa-z]{3,}", item.name.casefold())
            if not any(re.search(r"\b" + re.escape(t[:5]), around) for t in tokens):
                continue
        amounts.append(_number(mass[1]))
    if measured:
        amounts = measured
    if len(set(amounts)) == 1 and 0 < amounts[0] <= 20000:
        return amounts[0]
    if not amounts and not require_weighed and (remainder := halved_remainder(text)):
        return remainder[0]
    return None


def explicit_consumed_ml(text):
    if "?" in text:
        return None
    bases = list(_BASIS.finditer(text))
    consumed = []
    for volume in _VOLUME.finditer(text):
        if any(b.start() <= volume.start() < b.end() for b in bases):
            continue
        before, after = text[:volume.start()], text[volume.end():]
        if re.search(rf"\b(?:бутылк\w*|{_PACKAGING}|{_LEFTOVER})\s*"
                     r"(?:(?:всего|было|осталось|объ[её]мом)\s+)*[:=]?\s*$", before, re.I):
            continue
        cue = re.search(r"\b(?:(не)\s+)?(?:выпил[аи]?|отпил[аи]?)\s+"
                        r"(?:(?:ровно|всего)\s+)?$", before, re.I)
        if not cue or cue[1]:
            return None
        if re.match(r"\s*(?:по|пополам|кажд\w*|на\s+(?:двоих|всех)|или)\b", after, re.I):
            return None
        consumed.append(_number(volume[1]))
    if consumed and len(set(consumed)) == 1 and 0 < consumed[0] <= 20000:
        return consumed[0]
    return None


def package_fraction_by_mass(text, item):
    fractions = list(_EATEN_UNIT_FRACTION.finditer(text))
    if len(fractions) != 1 or re.search(r"\b(?:не|меньше|больше|почти|чуть)\s+"
                                       r"(?:(?:меньше|больше)\s+)?(?:половин\w*|трет[ьи]|четверт[ьи])\b",
                                       text, re.I):
        return None
    fraction, = fractions
    unit = fraction["unit"].casefold()[:4]
    masses = {_number(match["mass"]) for match in
              [*_SINGLE_UNIT_MASS.finditer(text), *_UNIT_MASS.finditer(text)]
              if match["unit"].casefold().startswith(unit)}
    if len(masses) != 1 or re.search(r"\bне\s*$", text[:fraction.start()], re.I):
        return None
    mass = masses.pop()
    if not 0 < mass <= 20000:
        return None
    fraction_text = fraction["fraction"].casefold()
    divisor = int(fraction_text[-1]) if "/" in fraction_text else _FRACTION_DIVISORS[fraction_text.split()[-1]]
    weighed = measured_grams(text, item, require_weighed=True)
    return (weighed, None, False) if weighed is not None else (mass / divisor, 1 / divisor, True)


def scoped_package_portion(text, item):
    if not re.search(r"\bсъел[аи]?\b", text, re.I):
        return None
    sachets = re.findall(r"\bсъел[аи]?\s+(один|дв[ае]|три|четыре|\d+)\s+пакетик\w*\b", text, re.I)
    if sachets and {qty.casefold() for qty in sachets} <= {"1", "один"}:
        weights = {_number(match[1]) + (0.5 if match[2] else 0) for match in re.finditer(
            rf"\bв\s+(?:одном|1)\s+пакетике\s+(?:было\s+|ровно\s+)?({_NUMBER})(\s+с\s+половиной)?\s*{_GRAM}",
            text, re.I) if not _UNCERTAIN.search(text[:match.start()])}
        if len(weights) == 1 and 0 < (grams := weights.pop()) <= 20000:
            return grams, 1, False
    packs = {_number(m[1]) for m in re.finditer(
        rf"\bв\s+{_PACKAGING}\s+(?:всего\s+)?({_NUMBER})\s*{_GRAM}", text, re.I)}
    counts = {int(m[1]) for m in re.finditer(
        r"\b(?:было|всего|в упаковке)\s+(\d+)\s*(?:штук\w*|шт)\b", text, re.I)}
    words = re.findall(r"[а-яёa-z]{3,}", item.name.casefold())

    def belongs_to_item(noun):
        noun = noun.casefold()
        return noun in {"шт", "штука", "штуку", "штуки", "штук"} or any(
            word.startswith(noun[:4]) for word in words)

    for total in _PACK_TOTAL.finditer(text):
        if belongs_to_item(total[2]):
            counts.add(int(total[1]))
            packs.add(_number(total[3]))
    eaten = set()
    count = rf"(?:{_NUMBER}|{'|'.join(_COUNT_WORDS)})"
    for match in re.finditer(rf"\bсъел[аи]?\s+(?:сейчас\s+)?({count})\s+"
                             r"(?:(вроде как|примерно|около)\s+)?([а-яёa-z]{2,})", text, re.I):
        if belongs_to_item(match[3]):
            number = match[1].casefold()
            eaten.add((_COUNT_WORDS[number] if number in _COUNT_WORDS else _number(number), bool(match[2])))
    if len(packs) != 1 or len(counts) != 1 or len(set(eaten)) != 1:
        return None
    grams, count, (qty, estimated) = packs.pop(), counts.pop(), eaten.pop()
    return (grams * qty / count, qty, estimated) if 0 < qty <= count and 0 < grams <= 20000 else None


def _pack_label(scope):
    marker = re.search(r"\b(?:энергетическая ценность|пищевая ценность|на этикетке)\b", scope, re.I)
    if not marker:
        return None
    text = scope[marker.start():]
    energies = list(_ENERGY.finditer(text))
    if len(energies) != 1 or _BASIS.search(scope) or _UNIT.search(text) or re.search(
        r"\b(?:(?:на|за|в)\s+(?:порци\w*|штук\w*|\d+|вс[юеё]|одн\w*|дв[ае]|три|четыре|"
        r"полпорции|половин\w*)|во всей|всей упаковке|суммарно)\b",
        scope, re.I
    ):
        return None
    macros, _ = _macro_rates(text)
    if macros.keys() != _AMOUNTS.keys():
        return None
    kcal = _number(energies[0][1])
    computed = sum(_AMOUNTS[k] * macros[k] for k in macros)
    if not (0 <= kcal <= 1000 and sum(macros.values()) <= 105 and abs(kcal - computed) <= max(15, computed * .15)):
        return None
    return StatedEnergy(kcal, 100.0, text[:2000], macros, assumed_basis=True)


def stated_quantities(text, items, *, scopes=None):
    if scopes is None:
        scopes = label_scopes(text, items)
    results = {}
    for item in items:
        scope = scopes.get(id(item))
        if scope:
            grams, energy = measured_grams(scope, item), stated_energy(scope)
            if pack := scoped_package_portion(scope, item):
                grams = measured_grams(scope, item, require_weighed=True) or pack[0]
                energy = energy or _pack_label(scope)
            results[id(item)] = grams, energy
    return results
