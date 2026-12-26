"""One product at a time: preview, explicit approval, a single reversible event."""

import hashlib
import json
import secrets
import time
from collections import Counter, defaultdict
from datetime import timedelta

from foodbot.core import validate_item
from foodbot.gtin import normalize_gtin

PREVIEW = "macros:preview:v1"


def _text(value):
    return " ".join((value or "").casefold().split())


def _basis(item):
    proof = item.get("nutrition_evidence") or {}
    if (
        item.get("alcohol_g_per100")
        or proof.get("estimated_basis")
        or proof.get("volume_estimated")
        or proof.get("variant_exact") is False
    ):
        return None
    basis = item.get("basis") or proof.get("nutrition_basis")
    return basis if basis in ("per100g", "per100ml") else None


def _matches(item, row):
    basis = _basis(item)
    if not basis or basis != _basis(row) or _text(item["name"]) != _text(row["name"]):
        return False
    from foodbot.product_memory import _state

    if _state(item) != _state(row) or any(
        _text(item.get(k)) != _text(row.get(k)) for k in ("brand", "venue")
    ):
        return False
    left, right = (normalize_gtin(x.get("barcode")) for x in (item, row))
    return left is not None and right is not None and (not left or left == right)


def _fill(item, label):
    from foodbot.service import complete_label

    proof = item["nutrition_evidence"]
    scale = 1
    if label["basis"] == "per100ml":
        if not item.get("volume_ml"):
            return None
        scale = item["volume_ml"] / item["grams"]
    # Both sides of the comparison must be per 100 g, including drinks with a measured density.
    checked = {**item, "nutrition_evidence": {**proof, "nutrition_basis": "per100g"}}
    candidate = {
        **label,
        "per100": {k: v * scale for k, v in label["per100"].items()},
        "barcode": item.get("barcode"),
    }
    updated = complete_label(checked, candidate)
    if updated is checked:
        return None
    evidence = {
        **updated["nutrition_evidence"],
        "kind": "label",
        "nutrition_basis": label["basis"],
        "macro_reference": label["name"][:120],
        "macro_verified_at": label["verified_at"],
    }
    try:
        return validate_item(
            {**item, "source": "label", "per100": updated["per100"], "nutrition_evidence": evidence}
        )
    except ValueError:
        return None


def scan(store, today):
    start = max(str(today - timedelta(days=89)), store.get_state("analytics:start_day", "0001-01-01"))
    from contextlib import nullcontext

    with nullcontext(store) if store._db.in_transaction else store.read_snapshot() as db:
        meals = [
            db._meal(r)
            for r in db._db.execute(
                """SELECT * FROM meals WHERE day BETWEEN ? AND ?
            AND deleted=0 AND items LIKE '%unknown_macros%' ORDER BY day DESC,id DESC""",
                (start, str(today)),
            )
        ]
        labels = defaultdict(list)
        if (
            meals
            and db._db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='products'"
            ).fetchone()
        ):
            for row in db._db.execute("""SELECT name,brand,venue,state,barcode,basis,kcal,protein,fat,carbs,
                source,source_ref,alcohol_g_per100,verified_at FROM products WHERE source='label'
                AND protein IS NOT NULL AND fat IS NOT NULL AND carbs IS NOT NULL ORDER BY verified_at DESC"""):
                labels[_text(row["name"])].append(
                    {**row, "per100": {k: row[k] for k in ("kcal", "protein", "fat", "carbs")}}
                )
    gaps = Counter()
    groups = defaultdict(list)
    for meal in meals:
        for index, item in enumerate(meal["items"]):
            missing = (item.get("nutrition_evidence") or {}).get("unknown_macros")
            if not missing:
                continue
            name = _text(item["name"])
            gaps[name] += 1
            if meal.get("recipe_id"):
                continue
            matches = [r for r in labels[name] if _matches(item, r)]
            if len(matches) != 1:
                continue
            label = matches[0]
            if updated := _fill(item, label):
                group = (
                    name,
                    label["brand"],
                    label["barcode"],
                    label["state"],
                    label["basis"],
                    label["venue"],
                )
                groups[group].append((meal["id"], meal["day"], meal["updated_at"], index, updated, label))
    return gaps, max(groups.values(), key=len, default=[])[:20]


def hint(gaps, changes):
    if changes:
        return "Есть совпадение с этикеткой. Скажи «Проверь БЖУ», чтобы сверить записи."
    if gaps and (pair := gaps.most_common(1)[0])[1] >= 2:
        return f"Не хватает БЖУ: «{pair[0][:60]}» ({pair[1]} зап.). Поможет фото этикетки с названием."
    return ""


def _digest(changes):
    return hashlib.sha256(json.dumps(changes, sort_keys=True, allow_nan=False).encode()).hexdigest()


def review(store, today, code=None):
    with store.transaction():
        if store.get_state("pending") or store.get_state("cooking:v1"):
            return "Сначала закончи текущую запись. Историю не менял."
        gaps, changes = scan(store, today)
        preview = store.get_state(PREVIEW, {})
        if code is not None:
            if (
                not changes
                or preview.get("code") != code
                or preview.get("digest") != _digest(changes)
                or not 0 <= time.time() - preview["time"] <= 600
            ):
                return "Подтверждение не подошло или данные изменились. Скажи «Проверь БЖУ» заново."
            by_meal = {}
            for mid, _, _, index, item, _ in changes:
                if mid not in by_meal:
                    by_meal[mid] = store.get_meal(mid)["items"]
                by_meal[mid][index] = item
            group = "macro-fill:" + secrets.token_hex(12)
            keys = []
            for mid, items in by_meal.items():
                keys.append(f"{group}:{mid}")
                store.revise_meal(mid, keys[-1], items)
            store.group_meal_events(group, keys)
            store.delete_state(PREVIEW)
            return f"Дополнил только неизвестные БЖУ в {len(changes)} поз. Калории и порции прежние. Отменить сразу: /undo."
        store.delete_state(PREVIEW)
        if not gaps:
            return "За последние 90 дней не нашёл записей с неизвестными БЖУ."
        text = (
            "Неполные БЖУ за 90 дней: "
            + ", ".join(f"{name[:55]} ×{n}" for name, n in gaps.most_common(3))
            + "."
        )
        if not changes:
            return (
                text + " Однозначной этикетки нет. Пришли состав и лицевую сторону упаковки. Ничего не менял."
            )
        code = str(100000 + secrets.randbelow(900000))
        store.set_state(PREVIEW, {"code": code, "digest": _digest(changes), "time": time.time()})
        label = changes[0][-1]
        state = {"raw": "сырой", "cooked": "готовый", "as_sold": "из упаковки"}.get(label["state"])
        product = " · ".join(
            x for x in (label["name"], label["brand"], label["venue"], state, label["barcode"]) if x
        )
        v = label["per100"]
        unit = "мл" if label["basis"] == "per100ml" else "г"
        dates = ", ".join(dict.fromkeys(f"{d[8:]}.{d[5:7]}" for _, d, *_ in changes))
        return (
            text
            + f"\nЭтикетка «{product}» на 100 {unit}: {v['kcal']:g} ккал, Б {v['protein']:g} · Ж {v['fat']:g} · У {v['carbs']:g} г."
            f"\nПозиции: {len(changes)} ({dates}). Если везде тот же продукт, напиши «Дополни БЖУ {code}» в течение 10 минут."
            " Изменятся только неизвестные БЖУ. Пока ничего не менял."
        )
