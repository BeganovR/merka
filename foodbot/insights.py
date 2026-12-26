from collections import defaultdict
from datetime import date, timedelta
from statistics import mean, median

from foodbot.nutrition_display import estimated_mass


def food_evidence(summary):
    for meal in summary["entries"]:
        for item in meal["items"]:
            evidence = item.get("nutrition_evidence") or {}
            kcal = item["grams"] * item["per100"]["kcal"] / 100
            portion = estimated_mass(item)
            weak = (evidence.get("variant_exact") is False or evidence.get("kind") == "grounding_unfetched"
                    or bool(evidence.get("estimated_basis")))
            composition = item.get("source") == "estimate" or weak
            yield item, kcal, portion, composition, weak, evidence.get("unknown_macros") or ()


def day_quality(summary):
    result = dict(estimated_kcal=0., missing_kcal=0., weak_source_kcal=0., estimated_items=0, total_items=0)
    for _, kcal, portion, composition, weak, missing in food_evidence(summary):
        result["total_items"] += 1
        if portion or composition:
            result["estimated_kcal"] += kcal
            result["estimated_items"] += 1
        if missing:
            result["missing_kcal"] += kcal
        if weak:
            result["weak_source_kcal"] += kcal
    return result


def decrease_check(rows):
    full = [row for row in rows if row["complete"] and row.get("complete_source") != "manual_incomplete"
            and row.get("logged_kcal") is not None]
    kcal = sum(row["logged_kcal"] for row in full)
    reasons = []
    if len(full) < 10 or not kcal:
        reasons.append("food_coverage")
    result = {"decrease_blockers": reasons}
    for key, maximum in (("estimated", .5), ("missing", .25), ("weak_source", .25)):
        share = sum(row.get(key + "_kcal", 0) for row in full) / kcal if kcal else 0
        result[key + "_share_14"] = round(100 * share) if kcal else None
        if round(share, 7) > maximum:
            reasons.append(key)
    return result


def portion_quality(summaries):
    groups = defaultdict(float)
    totals = defaultdict(float)
    days = 0
    for summary in summaries:
        if not summary.get("complete") or not summary.get("entries"):
            continue
        days += 1
        for item, kcal, weight, recipe, weak, missing in food_evidence(summary):
            totals["all"] += kcal
            if missing:
                totals["missing"] += kcal
            if weak:
                totals["weak_source"] += kcal
            if recipe:
                totals["composition"] += kcal
            if not (weight or recipe):
                continue
            totals["estimated"] += kcal
            if weight:
                totals["portion"] += kcal
            key = (" ".join(item["name"].lower().split())[:45], weight)
            groups[key] += kcal
    if not totals["all"]:
        return None
    result = {"days": days}
    for key in ("estimated", "portion", "missing", "composition", "weak_source"):
        result[key + "_share"] = round(100 * totals[key] / totals["all"])
    if groups:
        (name, weight), kcal = max(groups.items(), key=lambda pair: pair[1])
        if kcal >= totals["all"] * 0.05:
            result["focus"] = {
                "name": name,
                "check": "portion" if weight else "label",
                "kcal_share": round(100 * kcal / totals["all"]),
            }
    return result


def quality_text(info):
    if not info:
        return ""
    text = f"Полных дней: {info['days']}. Оценочный состав или порция — у продуктов на ≈{info['estimated_share']}% записанных ккал. Это не процент ошибки."
    focus = info.get("focus")
    if focus:
        action = (
            "взвесить порцию" if focus["check"] == "portion" else "сверить состав с этикеткой или рецептом"
        )
        text += f" В первую очередь стоит {action}: «{focus['name']}» ({focus['kcal_share']}% ккал)."
    if info["missing_share"]:
        text += f" У позиций на {info['missing_share']}% ккал известны не все БЖУ."
    return text


def weight_signal(history, composition, end):
    by_day = {row["day"]: row for row in history}
    pairs = [
        (by_day.get(str(end - timedelta(days=i + 7)), {}), by_day.get(str(end - timedelta(days=i)), {}))
        for i in range(7)
    ]
    weights = [
        [pair[j]["weight_kg"] for pair in pairs if pair[j].get("weight_kg") is not None] for j in (0, 1)
    ]
    days = [d for pair in pairs for r in pair if r.get("weight_kg") is not None and (d := r.get("day"))]
    if (
        min(map(len, weights)) < 4
        or (date.fromisoformat(max(days)) - date.fromisoformat(min(days))).days < 10
    ):
        return None
    delta = median(weights[1]) - median(weights[0])
    if abs(round(delta, 5)) >= 0.2 or abs(round(mean(weights[1]) - mean(weights[0]), 5)) >= 0.3:
        return None
    total = sum(bool(r.get("complete")) for pair in pairs for r in pair)
    signal = {"median_delta_kg": round(delta, 2), "full_days": total, "weight_days": len(days)}
    paired = [
        (a["steps"], b["steps"])
        for a, b in pairs
        if a.get("steps") is not None and b.get("steps") is not None
    ]
    if len(paired) >= 5:
        prior, recent = [round(mean(v)) for v in zip(*paired, strict=True)]
        signal["activity"] = {"paired_days": len(paired), "prior": prior, "recent": recent}
    else:
        prior = recent = 0
    signal["review_coverage"] = total < 10 or (prior - recent >= 1500 and recent <= 0.8 * prior)
    waist = composition.get("waist", {})
    fat = composition.get("fat")
    lead = "За 14 дней вес почти не изменился."
    if waist.get("previous_day") and waist.get("change_cm", 0) <= -1:
        text = f"{lead} Талия с {date.fromisoformat(waist['previous_day']):%d.%m} уменьшилась на {abs(waist['change_cm']):g} см."
        if fat and fat["current_pct"] <= fat["previous_pct"] - 0.3:
            text += " Оценка доли жира одним методом тоже снизилась. Это не точный замер потери жира."
        else:
            text += " Проверь обхват ещё раз в тех же условиях."
        signal.update(kind="waist", text=text, review_coverage=True)
        return signal
    if total < 10:
        signal.update(
            kind="coverage", text=f"{lead} Полных дней питания — {total} из 14. Пока рано говорить о плато."
        )
    elif prior - recent >= 1500 and recent <= 0.8 * prior:
        signal.update(
            kind="activity",
            text=f"{lead} В сопоставимые дни записано меньше шагов: {prior} → {recent} в среднем. Проверь синхронизацию и привычный ритм прогулок. Это не доказанная причина.",
        )
    else:
        signal.update(
            kind="steady",
            text=f"{lead} Это ещё не доказательство плато. Сравни следующую неделю и талию, прежде чем менять план.",
        )
    return signal


def maintenance(store):
    return store.get_state("maintenance:active") is True


def mode_note(signal, rate):
    if not rate or not rate.get("ready"):
        return "Поддержание · автоматические изменения нормы выключены. Для оценки расхода нужны полные дни и регулярные взвешивания."
    low, high = rate["range_kcal"]
    lead = "Вес примерно стабилен." if signal else "Следи за средним весом за две недели."
    return (
        f"Поддержание · {lead} Оценка расхода {low}–{high} ккал/сут, не новая норма. Автокоррекция выключена."
    )


def current(store, today, summaries, weights, rate):
    from foodbot.adaptive import ema_weight_series
    from foodbot.body_metrics import composition_trend
    from foodbot.planning import daily_activity

    end = today - timedelta(days=1)
    stamps = [str(end - timedelta(days=i)) for i in range(14)]
    kg = {row["day"]: row["kg"] for row in ema_weight_series(weights) if row["day"] in stamps}
    days = [summaries.get(d) or store.effective_day_summary(d, today=today) for d in stamps]
    history = [
        {
            "day": r["day"],
            "weight_kg": kg.get(r["day"]),
            "complete": bool(r["entries"] and r["complete"]),
            "steps": daily_activity(store, r["day"])["steps"],
        }
        for r in days
    ]
    signal = weight_signal(history, composition_trend(store, end, weights), end)
    return {
        "weight": signal,
        "mode": mode_note(signal, rate) if maintenance(store) else "",
    }


def answer(store, today, topic):
    from foodbot.reports import period_report

    if topic == "photos":
        from foodbot.photo_tools import accuracy
        return accuracy(store)
    report = period_report(store, today - timedelta(days=1))
    notes = report["insights"]
    if topic == "quality":
        from foodbot.macro_review import hint, scan
        text = quality_text(notes["food"]) or "За семь завершённых дней нет полных записей для сравнения."
        return (text + " " + hint(*scan(store, today))).rstrip()
    if notes["maintenance"]:
        return mode_note(notes["weight"], report["adaptive_tdee"])
    if notes["weight"]:
        return notes["weight"]["text"]
    delta = report["metrics"]["weight"].get("week_over_week_kg")
    if delta is not None and abs(delta) >= 0.2:
        return f"За последние 7 завершённых дней средний вес изменился на {delta:+.2f} кг к предыдущей семидневке. Уверенного плато не видно. Один замер не показывает динамику жира."
    return "Пока недостаточно сопоставимых данных для вывода о плато. Нужны замеры в разные дни обеих недель, желательно утром в похожих условиях."
