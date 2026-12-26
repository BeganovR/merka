from __future__ import annotations

from datetime import date, timedelta
from math import ceil
from statistics import median

from foodbot import insights, personal
from foodbot.adaptive import adaptive_tdee, ema_weight_series
from foodbot.body_metrics import HISTORY
from foodbot.planning import daily_activity, effective_profile

PLANTS = set(
    "яблоко яблоки банан бананы груша груши апельсин мандарин виноград ананас киви помидор помидоры томат томаты огурец огурцы морковь свёкла свекла кабачок брокколи капуста шпинат редис баклажан персик нектарин клубника черника малина арбуз дыня манго гранат".split()
) | {
    "болгарский перец",
    "цветная капуста",
    "белокочанная капуста",
    "пекинская капуста",
    "помидоры черри",
    "свежий огурец",
    "свежие огурцы",
}
START_KEY = "analytics:start_day"
EXTRAS = ("fiber", "sugar", "salt", "saturated")


def history_start(store):
    return store.get_state(START_KEY, "0001-01-01")


def cloud_info(store, today):
    rows = store._db.execute(
        """SELECT max(w.day) FROM weights w WHERE active=1 AND w.day<=?
        AND (external_id LIKE 'xiaomi-cloud:%' OR EXISTS(SELECT 1 FROM state WHERE key IN ('cloud_fat:'||w.id, 'xiaomi_cloud_link:'||w.id)))""",
        (str(today),),
    ).fetchone()
    stamp = rows[0]
    latest = store._db.execute(
        "SELECT max(day) FROM weights WHERE active=1 AND external_id LIKE 'xiaomi-ble:%' AND day<=?",
        (str(today),),
    ).fetchone()[0]
    if (
        latest
        and store.get_state("xiaomi_cloud:selected")
        and (not stamp or (date.fromisoformat(latest) - date.fromisoformat(stamp)).days >= 3)
    ):
        since = (
            "Последний замер Xiaomi Home: " + date.fromisoformat(stamp).strftime("%d.%m.%Y") + ". "
            if stamp
            else ""
        )
        return (
            since
            + "Свежие замеры только по Bluetooth. Открой весы в Xiaomi Home рядом с телефоном и проверь профиль. Бот заберёт историю автоматически."
        )
    return ""


def outlook(store, end, rows, series, target, *, monitor=False):
    if insights.maintenance(store):
        return {}
    points = [p for p in series if 0 <= (end - date.fromisoformat(p["day"])).days < 28]
    if not points or (end - date.fromisoformat(points[-1]["day"])).days > 3:
        return {}
    groups = [
        [p["kg"] for p in points if (end - date.fromisoformat(p["day"])).days // 7 == i] for i in range(4)
    ]
    if any(len(g) < 3 for g in groups):
        return {}
    weeks = list(map(median, groups))
    delta = (weeks[0] - weeks[3]) / 3
    recent = (weeks[0] - weeks[2]) / 2
    result = {"rate": round(delta, 2)}
    if abs(delta) < 0.15 and max(weeks) - min(weeks) < 0.5:
        result["note"] = "Вес стабилен около четырёх недель. Это ещё не доказательство плато."
        waist = [
            (d, r["талия"])
            for d, r in sorted(store.get_state(HISTORY, {}).items())
            if "талия" in r and 0 <= (end - date.fromisoformat(d)).days < 28
        ]
        if (
            len(waist) >= 2
            and (date.fromisoformat(waist[-1][0]) - date.fromisoformat(waist[0][0])).days >= 14
            and waist[-1][1] <= waist[0][1] - 1
        ):
            result["note"] += " Талия уменьшается — не суди о прогрессе только по весу."
        if sum(r["complete"] for r in rows if 0 <= (end - date.fromisoformat(r["day"])).days < 28) < 23:
            result["note"] += " Сначала проверь пропуски в дневнике."
        steps = [
            [daily_activity(store, str(end - timedelta(days=i))).get("steps") for i in range(j, j + 7)]
            for j in (0, 21)
        ]
        steps = [[x for x in g if x is not None] for g in steps]
        if all(len(g) >= 4 for g in steps) and median(steps[0]) < median(steps[1]) * 0.8:
            result["note"] += " По доступным дням стало меньше шагов."
        result["note"] += (
            " Вода и погрешность порций могут влиять на оценку. Автоматически снижать цель не нужно."
        )
    if recent * delta <= 0 or abs(delta) < 0.15 or max(abs(delta), abs(recent)) > weeks[0] * 0.01:
        return result
    stats = personal.performance(store, end)
    if not monitor and stats["count"] >= 3:
        result["median_error"] = stats["median_error"]
        if stats["median_error"] >= abs(delta * 2):
            result["note"] = "Прошлые прогнозы отклонялись сильнее ожидаемого изменения веса. Пока показываю только динамику."
            return result
    result["projection"] = [round(weeks[0] + delta * i, 2) for i in range(3)]
    if not target or (target - weeks[0]) * delta <= 0:
        return result
    gap = abs(target - weeks[0])
    low = min(abs(delta), abs(recent)) * 0.8
    high = max(abs(delta), abs(recent)) * 1.2
    if low < 0.1 or gap / low > 104:
        return result
    result.update(
        weeks=[max(1, ceil(gap / high)), max(1, ceil(gap / low))],
        target=target,
    )
    return result


def progress_data(store, today, summaries=None):
    start = history_start(store)
    stamps = [
        r[0]
        for r in store._db.execute(
            "SELECT DISTINCT day FROM meals WHERE deleted=0 AND day BETWEEN ? AND ? ORDER BY day",
            (start, str(today)),
        )
    ]
    raw = [
        dict(r)
        for r in store._db.execute(
            "SELECT kg,day FROM weights WHERE active=1 AND day BETWEEN ? AND ?", (start, str(today))
        )
    ]
    series = ema_weight_series(raw)
    weights = {p["day"]: p["kg"] for p in series}
    rows = []
    details = {}
    for stamp in stamps:
        entry = (summaries or {}).get(stamp) or store.effective_day_summary(stamp, today=today)
        details[stamp] = entry
        rows.append(
            {
                "day": stamp,
                "complete": entry["complete"],
                "complete_source": entry.get("complete_source"),
                "logged_kcal": entry["totals"]["kcal"],
                **insights.day_quality(entry),
                "weight_kg": weights.get(stamp),
                "target": effective_profile(store, stamp, include_rebalance=False)["target_kcal"],
            }
        )
    end = today - timedelta(days=1)
    by_day = {row["day"]: row for row in rows}
    dates = [str(end - timedelta(days=i)) for i in range(27, -1, -1)]
    history = [by_day.get(day, {"day": day, "weight_kg": weights.get(day)}) for day in dates]
    windows = [adaptive_tdee(history, end, window_days=n) for n in (28, 14)]
    rate = next((x for x in windows if x["ready"]), None)
    results = {}
    for key, first, last in [
        ("today", today, today),
        ("week", today - timedelta(days=today.weekday()), today),
        ("7", today - timedelta(days=7), end),
        ("30", today - timedelta(days=30), end),
        ("all", date.fromisoformat(stamps[0]) if stamps else today, today),
    ]:
        selected = [r for r in rows if str(first) <= r["day"] <= str(last)]
        full = [r for r in selected if r["complete"]]
        eaten = sum(r["logged_kcal"] for r in full)
        plan = sum(r["target"] for r in full)
        info = {
            "first": str(first),
            "last": str(last),
            "count": len(full),
            "logged": round(eaten),
            "plan": round(plan),
            "days": (last - first).days + 1,
            "manual": sum(r["complete_source"] == "manual" for r in full),
            "open": round(sum(r["logged_kcal"] for r in selected if not r["complete"])),
        }
        if full:
            info.update(average=round(eaten / len(full)), balance=round(eaten - plan))
        if key == "today":
            info["today_target"] = round(effective_profile(store, today)["target_kcal"])
        if (
            key in ("7", "30", "all")
            and rate
            and len(full) == info["days"]
            and len(full) <= rate["window_days"]
        ):
            info["energy_delta"] = round(eaten / len(full) - rate["estimate_kcal"])
        items = [i for r in selected for m in details[r["day"]]["entries"] for i in m["items"]]
        info["items"] = len(items)
        if key != "today":
            info["precision"] = insights.quality_text(insights.portion_quality(details[r["day"]] for r in selected))
        plants = [i for i in items if i["name"].casefold().strip() in PLANTS]
        info["plants"] = [round(sum(i["grams"] for i in plants)), len(plants)] if plants else []
        protein = {}
        for item in items:
            if "protein" not in (item.get("nutrition_evidence") or {}).get("unknown_macros", ()):
                name = item["name"].strip().casefold()
                protein[name] = protein.get(name, 0) + item["per100"]["protein"] * item["grams"] / 100
        info["protein_sources"] = [
            k[:55] for k in sorted(protein, key=protein.get, reverse=True) if protein[k] >= 5
        ][:5]
        info["extras"] = {}
        for k in EXTRAS:
            amounts = [
                e[k] * i["grams"] / 100
                for i in items
                if k in (e := (i.get("nutrition_evidence") or {}).get("extra_per100", {}))
            ]
            if amounts:
                info["extras"][k] = [round(sum(amounts), 2), len(amounts)]
        info["protein_meals"] = (
            [
                None if "protein" in m.get("unknown_macros", []) else round(m["totals"]["protein"], 1)
                for m in details.get(str(today), {}).get("entries", [])
            ]
            if key == "today"
            else []
        )
        results[key] = info
    return {
        "periods": results,
        "tape": {
            day: values for day, values in store.get_state(HISTORY, {}).items() if start <= day <= str(today)
        },
        "expenditure": {k: rate[k] for k in ("window_days", "estimate_kcal", "range_kcal", "confidence")}
        if rate
        else None,
        "outlook": outlook(store, end, rows, series, store.profile().get("target_weight_kg")),
        "sync_note": cloud_info(store, today),
    }


def food_options(store, today, **options):
    from foodbot.meal_suggestions import familiar_meals
    return familiar_meals(store, today, **options)


def progress_command(store, today, phrase):
    import re

    from foodbot.photo_tools import tableware

    direct = " ".join(phrase.lower().replace("ё", "е").strip(" .!?").split())
    direct = direct.removeprefix("мерка, ").removeprefix("мерка ").removeprefix("пожалуйста, ")
    if direct in {"точность фото", "насколько точны фото", "как ты оцениваешь порции", "точность порций по фото"}:
        return ("insight", "photos")
    if direct in {"проверь прогноз", "прогноз веса", "насколько точен прогноз", "как сбылся прогноз", "сбылся ли прогноз", "какой прогноз веса"}:
        return ("personal", "forecast")
    if direct in {"мой расход", "мой расход калорий", "сколько калорий я трачу", "какой у меня расход", "мой tdee"}:
        return ("personal", "expense")
    if direct in {"как меняется тело", "как меняется мое тело", "прогресс тела", "динамика тела"}:
        return ("personal", "body")
    if direct in {"проверь бжу", "проверь неполные бжу", "где не хватает бжу", "какие этикетки прислать", "что уточнить по бжу", "дополни бжу"}:
        return ("macro_review", None)
    if match := re.fullmatch(r"дополни бжу ([0-9]{6})", direct):
        return ("macro_fill", match[1] if "?" not in phrase else "")
    if direct in {"почему вес стоит", "почему мой вес стоит", "почему я не худею", "у меня плато", "почему стоит вес", "как меняется вес"}:
        return ("insight", "trend")
    if direct in {"где я ошибаюсь с калориями", "что лучше взвесить", "точность питания", "насколько точен дневник", "что мне лучше взвесить"}:
        return ("insight", "quality")
    if not phrase.rstrip().endswith("?") and not store.get_state("pending") and not store.get_state("cooking:v1"):
        if direct in {"включи режим поддержания", "включи поддержание веса", "перейди на поддержание веса"}:
            return ("maintenance", True)
        if direct in {"выключи режим поддержания", "верни режим похудения", "включи режим похудения", "верни режим снижения веса"}:
            return ("maintenance", False)
        if store.get_state("walking:goal"):
            if direct in {"сбрось темп ходьбы", "забудь мой темп ходьбы"}:
                return ("pace", None)
            pace = re.fullmatch(r"мой темп(?: ходьбы)?[ —:-]+(\d{2,5}) (?:шагов|шага|шаг) (?:в минуту|за (\d{1,2}) (?:минут|минуты|минуту))", direct)
            if pace:
                minutes = int(pace[2] or 1)
                return ("pace", round(int(pace[1])/minutes) if minutes else 0)
    dish = tableware(phrase)
    if dish:
        return ("dish", dish)
    if re.fullmatch(r"хочу (?:сегодня )?(?:съесть )?шоколад(?:ку)? и (?:нормально )?поужинать", direct):
        return ("food", {"dinner": True, "treat": "шоколад"})
    if foods := re.fullmatch(r"(?:подбери ужин|что на ужин|что (?:мне )?(?:съесть|поесть))(?: из |[?,. ]+дома (?:есть )?)([^.!?]{2,160})", direct):
        return ("food", {"available": foods[1], "dinner": "ужин" in direct})
    if reserve := re.fullmatch(r"(?:подбери ужин[, ]+)?оставь (\d{2,4}) ккал(?: на [^.!?]{1,60})?(?: и подбери ужин)?", direct):
        if "ужин" in direct:
            return ("food", {"reserve": int(reserve[1]), "dinner": True})
    phrase = direct.replace(",", "")
    if phrase in (
        "что мне съесть",
        "что съесть",
        "что поесть",
        "что мне поесть",
        "что съесть вечером",
        "что на ужин",
        "подбери ужин",
        "что мне сегодня лучше поесть вечером",
        "что осталось съесть",
        "что лучше съесть",
        "подбери еду",
    ):
        return ("food", {"dinner": True} if "ужин" in direct or "вечером" in direct else None)
    if (
        phrase in ("да все", "да это все", "это все за день", "да все за день")
        and not store.get_state("pending")
        and not store.get_state("cooking:v1")
    ):
        asked = store.get_state("evening:question", {})
        if asked.get("day") == str(today) and asked.get("entries") == meal_signature(store, today):
            return ("done", None)
    return None


def meal_signature(store, day):
    return [[m["id"], m["updated_at"]] for m in store.meals(str(day))]


def respond(store, today, command, key):
    kind, value = command
    if kind == "personal":
        return personal.describe(store, today, value)
    if kind in {"macro_review", "macro_fill"}:
        from foodbot.macro_review import review
        return review(store, today, value)
    if kind == "insight":
        return insights.answer(store, today, value)
    if kind == "maintenance":
        if value != insights.maintenance(store):
            store.set_state("maintenance:active", value)
            store.delete_state("goal_proposal")
        if value:
            return "Режим поддержания. Автокоррекция по отчётам выключена. Калории и недельный бюджет не менял. Оценку расхода покажу в разборе, когда хватит данных."
        return "Режим снижения веса. Возвращены обычные правила недельных отчётов. Текущую норму не менял."
    if kind == "pace":
        if value is None:
            store.delete_state("walking:pace")
            return "Вернул расчёт из 100 шагов в минуту."
        if not 40 <= value <= 180:
            return "Не менял темп. Уточни число шагов за минуту обычной ходьбы."
        store.set_state("walking:pace", value)
        return f"Для длительности прогулки использую твой темп: {value} шагов в минуту. Шаги в дневник не добавлял."
    if kind == "food":
        return food_options(store, today, **(value or {}))
    if kind == "done":
        store.mark_complete(str(today), "evening:" + key)
        store.delete_state("evening:question")
        return "День отмечен полным. Учту его в аналитике."
    dishes = store.get_state("tableware:v1", {})
    if value == "забудь посуду":
        store.delete_state("tableware:v1")
        return "Убрал измерения посуды."
    if isinstance(value, tuple):
        dishes[value[0]] = value[1]
        store.set_state("tableware:v1", dict(list(dishes.items())[-12:]))
    return (
        "Моя посуда:\n" + "\n".join(f"{k.capitalize()}: {v}" for k, v in dishes.items())
        if dishes
        else "Назови размер, например «Моя большая тарелка 26 см» или «Моя кружка 350 мл»."
    )
