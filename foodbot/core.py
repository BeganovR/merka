from __future__ import annotations

from copy import deepcopy
from math import fsum, isfinite
from numbers import Real
from typing import Any, Iterable

NUTRIENTS = ("kcal", "protein", "fat", "carbs")
SOURCES = frozenset({"label", "off", "reference", "estimate", "recipe"})


def number(value: Any, name: str, minimum: float = 0, maximum: float = 100_000) -> float:
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(f"{name}: требуется число")
    value = float(value)
    if not isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{name}: значение вне допустимого диапазона")
    return value


def package_portion_grams(net_g: float, *, remaining_g: float | None = None,
                          package_count: float | None = None, unit_count: float | None = None,
                          share: float = 1) -> float:
    net_g = number(net_g, "Масса упаковки", minimum=0.000001, maximum=20000)
    share = number(share, "Доля упаковки", minimum=0.000001, maximum=1)
    if remaining_g is not None:
        if package_count is not None:
            raise ValueError("Укажи либо остаток в граммах, либо количество штук в упаковке")
        net_g -= number(remaining_g, "Остаток", maximum=net_g)
    elif package_count is not None:
        count = number(package_count, "Количество в упаковке", minimum=0.000001, maximum=10000)
        net_g *= number(unit_count, "Съеденное количество", minimum=0.000001, maximum=10000) / count
    return number(net_g * share, "Масса порции", minimum=0.000001, maximum=20000)


def validate_item(item: dict, *, check_energy: bool = True) -> dict:
    if not isinstance(item, dict):
        raise ValueError("Продукт должен быть объектом")
    name = item.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 500:
        raise ValueError("Укажите название продукта")
    grams = number(item.get("grams"), "Масса")
    if grams <= 0:
        raise ValueError("Масса должна быть больше нуля")
    values = item.get("per100")
    if not isinstance(values, dict) or not all(k in values for k in NUTRIENTS):
        raise ValueError("Нужны калории, белки, жиры и углеводы на 100 г")
    per100 = {
        k: number(values[k], k, maximum=1000 if k == "kcal" else 105)
        for k in NUTRIENTS
    }
    if fsum(per100[k] for k in NUTRIENTS[1:]) > 105:
        raise ValueError("Сумма БЖУ превышает массу продукта")
    alcohol = number(item.get("alcohol_g_per100", 0), "Этанол на 100 г", maximum=100)
    evidence = item.get("nutrition_evidence") or {}
    missing = evidence.get("unknown_macros") if isinstance(evidence, dict) else None
    if missing is not None:
        if not (isinstance(missing, list) and 1 <= len(missing) <= 3
                and all(isinstance(k, str) and k in NUTRIENTS[1:] and per100[k] == 0 for k in missing)
                and len(set(missing)) == len(missing)
                and item.get("source") == "estimate" and item.get("source_ref") in ("Этикетка пользователя", "Фото этикетки")
                and evidence.get("kind") == "energy_only" and evidence.get("evidence_quote")):
            raise ValueError("Некорректная пометка неизвестных БЖУ")
    if check_energy:
        if not missing:
            validate_energy(per100, alcohol)
        elif (fsum(per100[k] for k in NUTRIENTS[1:]) + alcohol > 105 or
              per100["kcal"] + 35 < 2 * per100["protein"] + 5 * per100["fat"] + 5 * alcohol):
            raise ValueError("Калорийность не согласована с известными БЖУ")
    source = item.get("source")
    if not isinstance(source, str) or source not in SOURCES:
        raise ValueError("Неизвестный источник пищевой ценности")
    source_ref = item.get("source_ref", "")
    if not isinstance(source_ref, str) or len(source_ref) > 3000:
        raise ValueError("Некорректная ссылка на источник")
    assumptions = item.get("assumptions", [])
    if (
        not isinstance(assumptions, list)
        or len(assumptions) > 30
        or any(not isinstance(x, str) or len(x) > 2000 for x in assumptions)
    ):
        raise ValueError("Некорректные допущения")
    result = {
        "name": name.strip(), "grams": grams, "per100": per100,
        "source": source, "source_ref": source_ref,
        "assumptions": list(assumptions),
    }
    if item.get("unit_count") is not None:
        count = number(item["unit_count"], "Съеденное количество", maximum=10000)
        if count <= 0:
            raise ValueError("Количество должно быть больше нуля")
        result["unit_count"] = count
    if item.get("volume_ml") is not None:
        result["volume_ml"] = number(item["volume_ml"], "Объём в мл", minimum=0.000001)
    if item.get("package_volume_ml") is not None:
        result["package_volume_ml"] = number(item["package_volume_ml"], "Объём упаковки в мл", minimum=0.000001)
    if alcohol:
        result["alcohol_g_per100"] = alcohol
    if isinstance(item.get("nutrition_evidence"), dict):
        evidence = item["nutrition_evidence"]
        result["nutrition_evidence"] = {key: deepcopy(evidence[key]) for key in
            ("kind", "source_url", "variant_exact", "nutrition_basis", "portion_g", "evidence_quote", "unknown_macros",
             "supplemented_macros", "macro_reference", "macro_source", "macro_verified_at",
             "verified_macros", "estimated_basis", "volume_estimated", "mass_measured", "product_memory",
             "new_unit_weight", "verified_at", "serving_units", "serving_label", "serving_kcal")
            if key in evidence}
        extra = evidence.get("extra_per100")
        if isinstance(extra, dict):
            from foodbot.photo_tools import label_extras
            if checked := label_extras(extra, 1, per100):
                result["nutrition_evidence"]["extra_per100"] = checked
    if isinstance(item.get("unit_weight_evidence"), dict):
        evidence = item["unit_weight_evidence"]
        url = evidence.get("source_url")
        if isinstance(url, str) and len(url) <= 1500 and url.startswith(("https://", "http://")):
            weight = number(evidence.get("grams"), "масса штуки", .000001, 20000)
            unit = {"grams": weight, "source_url": url}
            if evidence.get("grams_min") is not None or evidence.get("grams_max") is not None:
                unit["grams_min"] = number(evidence.get("grams_min"), "минимальная масса штуки", .000001, weight)
                unit["grams_max"] = number(evidence.get("grams_max"), "максимальная масса штуки", weight, 20000)
            result["unit_weight_evidence"] = unit
        elif evidence.get("source") == "label_photo" and source == "label":
            result["unit_weight_evidence"] = {"grams": number(evidence["grams"], "масса штуки", .000001, 20000),
                                              "source": "label_photo"}
    for key, limit in (("brand", 100), ("state", 50), ("barcode", 20), ("venue", 100), ("lookup_query", 300)):
        if item.get(key) is not None:
            if not isinstance(item[key], str) or len(item[key]) > limit:
                raise ValueError(f"Некорректное поле продукта: {key}")
            result[key] = item[key].strip()
    if item.get("user_label") is not None:
        if not isinstance(item["user_label"], bool):
            raise ValueError("Некорректное подтверждение этикетки")
        result["user_label"] = item["user_label"]
    if isinstance(item.get("portion_estimated"), bool):
        result["portion_estimated"] = item["portion_estimated"]
    for key in ("grams_min", "grams_max"):
        if item.get(key) is not None:
            result[key] = number(item[key], key)
    if result.get("grams_min", grams) > grams or result.get("grams_max", grams) < grams:
        raise ValueError("Масса порции должна находиться внутри указанного диапазона")
    return result


def validate_energy(per100: dict, alcohol_g_per100: float = 0) -> None:
    macros = fsum(per100[key] for key in NUTRIENTS[1:])
    if macros + alcohol_g_per100 > 105:
        raise ValueError("Сумма БЖУ и этанола превышает массу продукта")
    energy = 4 * per100["protein"] + 9 * per100["fat"] + 4 * per100["carbs"] + 7 * alcohol_g_per100
    minimum_energy = 2 * per100["protein"] + 5 * per100["fat"] + 5 * alcohol_g_per100
    if (per100["kcal"] > (energy + 85 if macros or alcohol_g_per100 else 15)
            or per100["kcal"] + 35 < minimum_energy):
        raise ValueError("Калорийность не согласована с БЖУ и этанолом")


def validate_items(items: Iterable[dict], *, allow_empty: bool = False, limit: int = 150, check_energy: bool = True) -> list[dict]:
    if not isinstance(items, (list, tuple)) or len(items) > limit:
        raise ValueError(f"Ожидается список не более {limit} продуктов")
    if not items and not allow_empty:
        raise ValueError("В записи нет продуктов")
    return [validate_item(item, check_energy=check_energy) for item in items]


def calculate(items: Iterable[dict]) -> dict:
    valid = validate_items(items, allow_empty=True, limit=10000, check_energy=False)
    result = {
        k: round(fsum(item["per100"][k] * item["grams"] / 100 for item in valid), 4)
        for k in NUTRIENTS
    }
    for key, amount in (("kcal_min", "grams_min"), ("kcal_max", "grams_max")):
        result[key] = round(fsum(
            item["per100"]["kcal"] * item.get(amount, item["grams"]) / 100
            for item in valid
        ), 4)
    return result


def corrected_item_portion(item: dict, amount: float, unit: str) -> dict:
    amount = number(amount, "Размер порции", minimum=0.000001, maximum=20000)
    result = deepcopy(item)
    evidence = result.get("nutrition_evidence") or {}
    if evidence.get("nutrition_basis") == "serving":
        raise ValueError("В меню указан КБЖУ за порцию. Укажи количество штук или порций.")
    if unit == "мл":
        if not result.get("volume_ml") and evidence.get("nutrition_basis") != "per100ml":
            raise ValueError("У позиции нет подтверждённого объёма")
        grams = result["grams"] * amount / (result.get("volume_ml") or result["grams"])
        result.update(grams=number(grams, "Масса порции", minimum=0.000001, maximum=20000), volume_ml=amount)
        evidence.pop("mass_measured", None)
        evidence.pop("volume_estimated", None)
    elif unit == "г":
        if result.get("volume_ml"):
            result["volume_ml"] *= amount / result["grams"]
            evidence.update(mass_measured=True, volume_estimated=True)
            result["nutrition_evidence"] = evidence
        result["grams"] = amount
    else:
        raise ValueError("Укажи порцию в граммах или миллилитрах")
    result["portion_estimated"] = False
    for key in ("unit_count", "unit_weight_evidence", "grams_min", "grams_max"):
        result.pop(key, None)
    result["assumptions"] = [note for note in result.get("assumptions", [])
                             if not note.startswith(("Доля упаковки:", "Объём оценён по массе:"))]
    return result


def portion(
    items: Iterable[dict], fraction: float | None = None,
    portion_g: float | None = None, yield_g: float | None = None,
) -> list[dict]:
    valid = validate_items(items)
    if (fraction is None) == (portion_g is None):
        raise ValueError("Укажите либо долю блюда, либо массу порции")
    if yield_g is not None:
        yield_g = number(yield_g, "Готовый выход", minimum=0.000001)
    if fraction is not None:
        ratio = number(fraction, "Доля", minimum=0.000001, maximum=1)
    else:
        if yield_g is None:
            raise ValueError("Для порции в граммах нужен готовый выход блюда")
        ratio = number(portion_g, "Масса порции", minimum=0.000001) / yield_g
        if ratio > 1:
            raise ValueError("Масса порции превышает готовый выход блюда")
    return scale_items(valid, ratio)


def scale_items(items: Iterable[dict], ratio: float) -> list[dict]:
    result = deepcopy(list(items))
    for item in result:
        for key in ("grams", "grams_min", "grams_max", "volume_ml", "unit_count"):
            if key in item:
                item[key] *= ratio
    return validate_items(result)
