from __future__ import annotations

from datetime import date, datetime, timedelta
from html import escape
from math import isfinite
from statistics import mean, median
from zoneinfo import ZoneInfo

from foodbot.chat_ui import plain_ui
from foodbot.insights import day_quality, decrease_check, maintenance
from foodbot.planning import daily_activity


def readable_date(value: date | str, weekday: bool = True) -> str:
    day = date.fromisoformat(value) if isinstance(value, str) else value
    months = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
              "сентября", "октября", "ноября", "декабря")
    weekdays = ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье")
    text = f"{day.day} {months[day.month - 1]} {day.year}"
    return f"{weekdays[day.weekday()]}, {text}" if weekday else text


def fmt(value: float, decimals: int = 0) -> str:
    return f"{value:.{decimals}f}".replace(".", ",")


def macros(total: dict, unknown=()) -> str:
    figures = [("—" if key in unknown else fmt(total[key])) for key in ("protein", "fat", "carbs")]
    return f"{fmt(total['kcal'])} ккал · Б {figures[0]} · Ж {figures[1]} · У {figures[2]} г"


def meal_card(meal: dict, summary: dict, *, revised=False) -> str:
    totals = meal["totals"]
    lines = [f"{'Исправлено' if revised else 'Записано'} · {readable_date(meal['day'], weekday=False)}", meal["description"][:300], macros(totals, meal.get("unknown_macros", []))]
    for item in meal["items"]:
        lines.append(f"• {item['name']} — {fmt(item['grams'])} г")
    estimates = [i for i in meal["items"] if i.get("source") == "estimate"]
    if meal.get("unknown_macros"):
        lines.append("Для части БЖУ нет данных.")
    elif estimates and all((i.get("nutrition_evidence") or {}).get("kind") == "energy_only" for i in estimates):
        lines.append("Часть БЖУ рассчитана приблизительно.")
    elif estimates:
        lines.append("≈ Пищевая ценность оценена; этикетка или точная масса продуктов уточнят расчёт.")
    if totals.get("kcal_max", totals["kcal"]) - totals.get("kcal_min", totals["kcal"]) >= 1:
        lines.append(f"Порция: примерно {fmt(totals['kcal_min'])}–{fmt(totals['kcal_max'])} ккал.")
    assumptions = list(dict.fromkeys(a for i in meal["items"] for a in i.get("assumptions", [])))
    if assumptions:
        lines.append("Учтено: " + "; ".join(assumptions)[:500])
    lines.extend(["", remaining(summary)])
    return "\n".join(lines)[:3900]


def remaining(summary: dict) -> str:
    p, t = summary["profile"], summary["totals"]
    left = p["target_kcal"] - t["kcal"]
    title = f"Осталось {fmt(left)} из {fmt(p['target_kcal'])} ккал" if left >= 0 else f"Выше ориентира на {fmt(-left)} ккал"
    nutrition = " · ".join(label + " " + ("—" if macro in summary.get("unknown_macros", [])
                                          else fmt(max(0, p[key] - t[macro]))) for label, key, macro in (
        ("Б", "protein_g", "protein"), ("Ж", "fat_g", "fat"), ("У", "carbs_g", "carbs")))
    return title + "\n" + nutrition + " г до ориентира"


def _bar(value: float, target: float, width: int = 12) -> str:
    point = min(width - 1, max(0, round(value / target * (width - 1)))) if target > 0 else 0
    return "━" * point + "●" + "─" * (width - point - 1)


def _allocate(total: int, weights: list[float]) -> list[int]:
    denominator = sum(weights)
    if not denominator:
        return [0] * len(weights)
    exact = [total * weight / denominator for weight in weights]
    result = [int(value) for value in exact]
    for i in sorted(range(len(weights)), key=lambda i: exact[i] - result[i], reverse=True)[:total - sum(result)]:
        result[i] += 1
    return result


def _recorded_slots(summary: dict, local: datetime | None) -> set[str]:
    slots = set()
    labels = {"завтрак": "breakfast", "обед": "lunch", "ужин": "dinner", "перекус": "snack"}
    for meal in summary.get("entries", []):
        description = meal.get("description", "").casefold()
        explicit = {slot for label, slot in labels.items() if label in description}
        if explicit:
            slots.update(explicit)
            continue
        if local is None or not isinstance(meal.get("created_at"), str):
            continue
        try:
            created = datetime.fromisoformat(meal["created_at"].replace("Z", "+00:00"))
            if created.tzinfo is None:
                continue
            created = created.astimezone(local.tzinfo)
        except ValueError:
            continue
        if created.date() == local.date() and created <= local:
            slots.add("breakfast" if created.hour < 12 else "lunch" if created.hour < 17 else "dinner")
    return slots


def meal_budget(summary: dict, now: datetime | None = None) -> list[dict]:
    if summary.get("complete"):
        return []
    left = round(max(0, summary["profile"]["target_kcal"] - summary["totals"]["kcal"]))
    if not left:
        return []
    hour, local = 0, None
    if now is not None:
        zone = ZoneInfo(summary["profile"].get("timezone", "Europe/Moscow"))
        local = now.astimezone(zone) if now.tzinfo is not None else now.replace(tzinfo=zone)
        if summary.get("day") != local.date().isoformat() or local.hour >= 22:
            return []
        hour = local.hour
    breakfast = summary["profile"].get("breakfast_kcal", 325)
    if not isinstance(breakfast, (int, float)) or isinstance(breakfast, bool) or not isfinite(breakfast):
        breakfast = 325
    breakfast = round(min(400, max(250, breakfast)))
    rest = max(0, summary["profile"]["target_kcal"] - breakfast)
    slots = [("breakfast", "Завтрак", breakfast, 12), ("lunch", "Обед", rest * 750 / 1675, 17),
             ("dinner", "Ужин", rest * 750 / 1675, 22), ("snack", "Перекус", rest * 175 / 1675, 22)]
    recorded = _recorded_slots(summary, local)
    active = [slot for slot in slots if hour < slot[3] and (slot[0] == "snack" or slot[0] not in recorded)]
    if not active:
        return []
    allocated = _allocate(left, [slot[2] for slot in active])
    if active[0][0] == "breakfast" and allocated[0] > breakfast and len(active) > 1:
        allocated = [breakfast, *_allocate(left - breakfast, [slot[2] for slot in active[1:]])]
    return [{"slot": slot[0], "label": slot[1], "kcal": amount} for slot, amount in zip(active, allocated, strict=True) if amount]


def _dashboard_meal_products(meal: dict) -> str:
    items = meal.get("items") or []
    if not items:
        return escape(" ".join(meal["description"].split())[:160], quote=False)
    labels = []
    size = 0
    for item in items:
        name = " ".join(item["name"].split())
        if len(name) > 160:
            name = name[:159] + "…"
        amount, unit = item.get("grams"), "г"
        evidence = item.get("nutrition_evidence") or {}
        if item.get("volume_ml") and evidence.get("nutrition_basis") == "per100ml":
            amount, unit = item["volume_ml"], "мл"
        if evidence.get("nutrition_basis") == "serving":
            amount = item.get("unit_count") or 1
            unit = "шт." if evidence.get("serving_units", 1) != 1 else "порц."
        approx = "≈" if unit == "мл" and evidence.get("volume_estimated") else ""
        weight = "" if amount is None else f" ({approx}{fmt(amount, 2).rstrip('0').rstrip(',')} {unit})"
        label = escape(name, quote=False) + weight
        size += len(label.encode("utf-16-le")) // 2 + 3
        if size > 2400:
            return ", ".join([*labels, f"ещё {len(items) - len(labels)} — в аналитике"])
        labels.append(label)
    return " и ".join([", ".join(labels[:-1]), labels[-1]]) if len(labels) > 1 else labels[0]


def day_card(summary: dict, now: datetime | None = None) -> str:
    t, p = summary["totals"], summary["profile"]
    title = readable_date(summary["day"]) if summary.get("day") else "Сегодня"
    eaten, target = round(t["kcal"]), round(p["target_kcal"])
    left = round(max(0, p["target_kcal"] - t["kcal"]))
    rows = [("Ккал", "kcal", "target_kcal"), ("Б", "protein", "protein_g"),
            ("Ж", "fat", "fat_g"), ("У", "carbs", "carbs_g")]
    values = {key: ("≥" if key in summary.get("unknown_macros", []) else "") + fmt(t[key]) for _, key, _ in rows}
    width = max(4, *(len(value) for value in values.values()))
    bars = [f"{label:<4} {_bar(t[nutrient], p[goal])} {values[nutrient]:>{width}} / {fmt(p[goal]):>4}"
            for label, nutrient, goal in rows]
    lines = [f"<b>{escape(title)}</b>", "",
             f"<b>{eaten} из {target} ккал</b> (осталось {left})",
             "<pre>" + "\n".join(bars) + "</pre>", ""]
    if summary.get("unknown_macros"):
        lines.extend(["БЖУ показаны по продуктам с известным составом.", ""])
    if summary.get("complete_source") == "manual":
        lines.extend(["<i>День отмечен полным.</i>", ""])
    zone = ZoneInfo(p.get("timezone", "Europe/Moscow"))
    local_now = now.astimezone(zone) if now and now.tzinfo else now or datetime.now(zone)
    if (summary.get("day") == local_now.date().isoformat() and local_now.hour >= 17
            and not summary.get("complete") and "protein" not in summary.get("unknown_macros", ())
            and t["protein"] < p["protein_g"] * .6 and p["target_kcal"] - t["kcal"] > 200):
        lines.extend([f"Фокус на белок: осталось добрать {fmt(p['protein_g'] - t['protein'])} г.", ""])
    budget = meal_budget(summary, local_now)
    if budget:
        plan = "\n".join(f"• {slot['label']}: {slot['kcal']} ккал" for slot in budget)
        lines.extend(["<blockquote><b>План на остаток дня:</b>\n" + plan + "</blockquote>", ""])
    entries = summary.get("entries", [])
    if summary.get("weekly_budget_text"):
        lines.extend(["<blockquote>" + escape(summary["weekly_budget_text"]) + "</blockquote>", ""])
    if not entries:
        return "\n".join([*lines, "<i>Пока нет записей за этот день.</i>"])
    rendered = []
    for meal in entries:
        description = _dashboard_meal_products(meal)
        clock = ""
        if meal.get("created_at"):
            try:
                recorded = datetime.fromisoformat(meal["created_at"].replace("Z", "+00:00"))
                if recorded.tzinfo is not None:
                    recorded = recorded.astimezone(ZoneInfo(p.get("timezone", "Europe/Moscow")))
                    if recorded.date().isoformat() == summary.get("day"):
                        clock = recorded.strftime("%H:%M") + " — "
            except ValueError:
                pass
        rendered.append(f"• {clock}{description} ({round(meal['totals']['kcal'])} ккал)")
    lines.append("<b>Приёмы пищи:</b>")
    omitted = 0
    while True:
        tail = [f"<i>Ещё {omitted} записей — в аналитике.</i>"] if omitted else []
        card = "\n".join([*lines, *rendered, *tail])
        if len(card.encode("utf-16-le")) // 2 <= 3900:
            return plain_ui(card)
        rendered.pop(0)
        omitted += 1


def daily_weights(weights: list[dict]) -> list[tuple[str, float]]:
    grouped: dict[str, list[float]] = {}
    for w in weights:
        grouped.setdefault(w["day"], []).append(w["kg"])
    return [(day, median(values)) for day, values in sorted(grouped.items())]


def weight_card(weights: list[dict]) -> str:
    days = daily_weights(weights)
    if not days:
        return "Вес пока не записан. Напиши: «Сегодня утром 72,5 кг»."
    last_day, last_weight = days[-1]
    lines = [f"Вес · {fmt(last_weight, 1)} кг", f"Измерение: {readable_date(last_day, weekday=False)}"]
    recent = [v for d, v in days if date.fromisoformat(d) >= date.fromisoformat(last_day) - timedelta(days=6)]
    if len(recent) >= 3:
        lines.append(f"Средний за 7 дней: {fmt(mean(recent), 1)} кг ({len(recent)} дней)")
    if len(days) > 1:
        delta = last_weight - days[0][1]
        lines.append(f"От первого измерения: {delta:+.1f} кг")
    lines.append("Колебания отдельных дней нормальны. Оцениваем тенденцию за недели.")
    return "\n".join(lines)


def weekly_card(store, end: date, *, summaries=None, raw_weights=None) -> tuple[str, dict | None]:
    def day_summary(day):
        stamp = day.isoformat()
        return summaries[stamp] if summaries is not None and stamp in summaries else store.day_summary(stamp)

    start = end - timedelta(days=6)
    days = [day_summary(start + timedelta(days=n)) for n in range(7)]
    complete = [d for d in days if d.get("complete") and d.get("entries")]
    logged = [d for d in days if d.get("entries")]
    lines = [f"Неделя · {start:%d.%m}–{end:%d.%m}",
             f"Записи в {len(logged)} из 7 дней · полностью записано {len(complete)}"]
    if complete:
        totals = {k: mean(d["totals"][k] for d in complete) for k in ("kcal", "protein", "fat", "carbs")}
        lines.append("Среднее по полным дням:\n" + macros(totals))
        target = store.profile()["target_kcal"]
        over = sum(d["totals"]["kcal"] > target for d in complete)
        lines.append(f"Дней выше ориентира: {over}. Это наблюдение, а не оценка старания.")
    else:
        lines.append("Пока нет полных дней: среднее потребление оценивать рано.")
    raw_weights = store.weights(limit=180) if raw_weights is None else raw_weights
    weights = [(d, w) for d, w in daily_weights(raw_weights) if d <= end.isoformat()]
    current = [v for d, v in weights if start.isoformat() <= d <= end.isoformat()]
    previous = [v for d, v in weights if (start - timedelta(days=7)).isoformat() <= d < start.isoformat()]
    delta = None
    if len(current) >= 3 and len(previous) >= 3:
        delta = mean(current) - mean(previous)
        lines.append(f"Средний вес: {fmt(mean(current), 1)} кг · {delta:+.2f} кг к прошлой неделе")
    elif current:
        lines.append(f"Вес: {len(current)} дней с измерениями. Для сравнения нужны ≥3 в каждой неделе.")
    activity = [daily_activity(store, (start + timedelta(days=n)).isoformat()) for n in range(7)]
    steps = [a["steps"] for a in activity if a["steps"] is not None]
    if steps:
        lines.append(f"Шаги: в среднем {fmt(mean(steps))} в дни с данными.")
    minutes = [a["minutes"] for a in activity if a["minutes"] is not None]
    if any(minutes):
        lines.append(f"Активность по длительности: {fmt(sum(minutes))} мин за неделю с данными.")
    proposal = None
    history_start = end - timedelta(days=27)
    history = [day_summary(history_start + timedelta(days=n)) for n in range(28)]
    full = [d for d in history if d.get("complete") and d.get("entries")]
    p = store.profile()
    early = [v for d, v in weights if history_start.isoformat() <= d < (history_start + timedelta(days=7)).isoformat()]
    recent_change = store.get_state("goal_changed_day")
    cooldown_ok = not recent_change or (end - date.fromisoformat(recent_change)).days >= 21
    if not maintenance(store) and len(full) >= 21 and len(early) >= 3 and len(current) >= 3 and cooldown_ok:
        trend_per_week = (mean(current) - mean(early)) / 3
        average = mean(d["totals"]["kcal"] for d in full)
        close_to_target = abs(average - p["target_kcal"]) <= 150
        check = decrease_check([{**day_quality(d), "logged_kcal": d["totals"]["kcal"],
                                 "complete": bool(d.get("complete") and d.get("entries")),
                                 "complete_source": d.get("complete_source")} for d in history[-14:]])
        if close_to_target and trend_per_week > -0.1 and p["target_kcal"] >= 1900 and not check["decrease_blockers"]:
            proposal = {"target_kcal": p["target_kcal"] - 100, "reason": "За 4 недели устойчивого снижения не видно при полном дневнике."}
        elif close_to_target and trend_per_week < -0.8:
            proposal = {"target_kcal": p["target_kcal"] + 100, "reason": "Темп снижения оказался высоким; предлагаю немного увеличить питание."}
    lines.append("")
    known_protein = [d["totals"]["protein"] for d in complete if "protein" not in d.get("unknown_macros", ())]
    if proposal:
        lines.append(proposal["reason"] + f" Можно попробовать {proposal['target_kcal']} ккал. Цель изменится только после принятия.")
    elif len(complete) < 5:
        lines.append("На следующую неделю: закрывай день, когда записана вся еда. Без полноты дневника цель менять рано.")
    elif delta is not None and delta < -0.8:
        lines.append("Вес снижается быстро. Если есть сильный голод или слабость, стоит пересмотреть рацион; напиши об этом.")
    elif len(known_protein) >= 3 and mean(known_protein) < p["protein_g"] * 0.85:
        short = sum(value < p["protein_g"] * 0.85 for value in known_protein)
        lines.append(f"Фокус недели: белка заметно ниже ориентира в {short} из {len(known_protein)} полных дней. "
                     "Попробуй распределить белковые продукты между основными приёмами пищи в пределах текущего калоража.")
    else:
        lines.append("Продолжаем текущий ориентир. Для изменения стратегии собираем несколько недель полных записей и веса.")
    return "\n".join(lines)[:3900], proposal
