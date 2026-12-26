from math import isclose

from foodbot.web_search import public_url

NUTRITION_LABELS = {
    "label": "КБЖУ с этикетки",
    "reference": "КБЖУ из источника",
    "off": "КБЖУ из Open Food Facts",
    "estimate": "КБЖУ оценены",
    "recipe": "КБЖУ по рецепту",
}


def number_text(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def calculated_pack_mass(item: dict) -> bool:
    return any(note.startswith("Доля упаковки:") for note in item.get("assumptions", []))


def verified_piece_weight(item: dict) -> dict | None:
    evidence = item.get("unit_weight_evidence") or {}
    weight, url, count = evidence.get("grams"), evidence.get("source_url"), item.get("unit_count")
    verified = isinstance(url, str) and public_url(url) or evidence.get("source") == "label_photo" and item.get("source") == "label"
    if (weight and count and not item.get("volume_ml") and verified
            and isclose(item["grams"], weight * count, abs_tol=0.01)):
        return evidence
    return None


def estimated_mass(item: dict) -> bool:
    evidence = item.get("nutrition_evidence") or {}
    if item.get("volume_ml") and evidence.get("nutrition_basis") == "per100ml":
        return bool(evidence.get("volume_estimated"))
    return (item.get("grams_min", item["grams"]) != item.get("grams_max", item["grams"])
            or bool(item.get("portion_estimated") and not verified_piece_weight(item))
            or calculated_pack_mass(item))


def published_portion(item: dict) -> bool:
    evidence = item.get("nutrition_evidence") or {}
    return (item.get("source") == "reference" and bool(evidence.get("estimated_basis"))
            and (evidence.get("nutrition_basis") == "serving"
                 or evidence.get("nutrition_basis") == "portion" and bool(item.get("unit_count"))))


def ingredient_provenance(item: dict) -> dict[str, str]:
    source, ref = item.get("source"), item.get("source_ref")
    evidence = item.get("nutrition_evidence") or {}
    energy_only = evidence.get("kind") == "energy_only"
    provisional = evidence.get("kind") == "grounding_unfetched"
    menu_only = evidence.get("kind") == "ambiguous_menu"
    label = NUTRITION_LABELS.get(source)
    if source == "reference" and isinstance(ref, str) and ref.startswith("https://perek.us/food/"):
        label = "Данные: perek.us"
    if energy_only:
        if ref in ("Этикетка пользователя", "Фото этикетки"):
            label = ("Ккал с этикетки · неполные БЖУ" if evidence.get("unknown_macros")
                     else "Ккал с этикетки · БЖУ оценены")
            letters = {"protein": "Б", "fat": "Ж", "carbs": "У"}
            verified = evidence.get("verified_macros") or []
            if verified and not evidence.get("unknown_macros"):
                exact = ", ".join(letter for key, letter in letters.items() if key in verified)
                estimated = ", ".join(letter for key, letter in letters.items() if key not in verified)
                if exact and estimated:
                    label = f"Ккал, {exact} с этикетки · {estimated} оценены"
        else:
            label = "Ккал из источника · БЖУ оценены"
    if evidence.get("kind") == "label" and evidence.get("estimated_basis") and evidence.get("nutrition_basis") == "per100g":
        label = "КБЖУ с упаковки · принято на 100 г"
    if provisional:
        label = "КБЖУ из поиска · страница не проверена"
    if menu_only:
        label = "КБЖУ оценены · меню найдено"
    serving = published_portion(item) and evidence.get("nutrition_basis") == "serving"
    if serving:
        units, kcal = evidence.get("serving_units", 1), evidence.get("serving_kcal")
        portion = f"{number_text(units)} шт." if units != 1 else evidence.get("serving_label") or "1 порция"
        label = f"КБЖУ из меню ({portion} = {number_text(kcal)} ккал)" if kcal is not None else "КБЖУ из меню"
    elif published_portion(item):
        label = "КБЖУ за порцию из меню"
    if serving and evidence.get("product_memory"):
        label = "Из твоих продуктов · " + label
    result = {"nutrition": label} if label else {}
    if (energy_only or provisional or menu_only or source in {"reference", "off"}) and isinstance(ref, str) and public_url(ref):
        result["nutrition_url"] = ref

    if serving:
        result["quantity"] = "вес в г не указан"
    elif calculated_pack_mass(item):
        result["quantity"] = "вес по доле упаковки"
    elif evidence.get("volume_estimated"):
        result["quantity"] = "объём оценён"
    elif piece := verified_piece_weight(item):
        origin = "по этикетке" if piece.get("source") == "label_photo" else "по источнику"
        low, high = piece.get("grams_min"), piece.get("grams_max")
        mass = (f"{number_text(low)}–{number_text(high)}" if low is not None and high is not None
                else number_text(piece["grams"]))
        result["quantity"] = f"{mass} г/шт. {origin}"
        if source_url := piece.get("source_url"):
            result["quantity_url"] = source_url
    elif estimated_mass(item):
        result["quantity"] = "вес оценён"
    return result
