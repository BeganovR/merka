"""Prospective checks against weekly medians, never a food target."""

from datetime import date, timedelta
from statistics import mean, median

from foodbot import insights
from foodbot.adaptive import ema_weight_series
from foodbot.body_metrics import composition_trend
from foodbot.planning import daily_activity

RECORDS = "forecast:14d:v1"


def _context(store, end):
    start = store.get_state("analytics:start_day", "0001-01-01")
    stamps = [str(end - timedelta(days=i)) for i in range(14) if str(end - timedelta(days=i)) >= start]
    days = [store.effective_day_summary(d, today=end + timedelta(days=1)) for d in stamps]
    steps = [v for d in stamps if (v := daily_activity(store, d).get("steps")) is not None]
    full = [d["totals"]["kcal"] for d in days if d["complete"] and d["entries"]]
    quality = insights.portion_quality(days)
    return dict(
        days=len(full),
        intake=round(mean(full)) if len(full) >= 10 else None,
        steps=round(mean(steps)) if len(steps) >= 10 else None,
        estimated=quality["estimated_share"] if quality else None,
    )


def performance(store, end):
    boundary = store.get_state("analytics:start_day", "0001-01-01")
    checks = [
        r
        for r in store.get_state(RECORDS, [])
        if r.get("checked") and r["checked"] <= str(end) and r["origin"] >= boundary
    ]
    if not checks:
        return {"count": 0}
    errors = [abs(r["error"]) for r in checks[-8:]]
    return {"count": len(checks), "median_error": round(median(errors), 2), "last": checks[-1]}


def tick(store, today):
    from foodbot.progress import history_start, outlook

    end = today - timedelta(days=1)
    if store.get_state("forecast:last_day") == str(end):
        return
    records = store.get_state(RECORDS, [])
    start = history_start(store)
    series = ema_weight_series([r for r in store.weights(limit=10000) if start <= r["day"] <= str(end)])
    for r in records:
        due = date.fromisoformat(r["due"])
        if r.get("checked") or end < due or r["origin"] < start:
            continue
        points = [p["kg"] for p in series if 0 <= (due - date.fromisoformat(p["day"])).days < 7]
        if len(points) < 4:
            continue
        r.update(
            checked=str(end),
            actual=round(median(points), 2),
            error=round(median(points) - r["predicted"], 2),
            weight_days=len(points),
            observed=_context(store, due),
        )
    if not insights.maintenance(store) and (not records or records[-1]["due"] <= str(end)):
        forecast = outlook(store, end, [], series, None, monitor=True)
        if forecast.get("projection"):
            records.append(
                dict(
                    origin=str(end),
                    due=str(end + timedelta(days=14)),
                    predicted=forecast["projection"][2],
                    baseline=_context(store, end),
                    rate=forecast["rate"],
                )
            )
    with store.transaction():
        if store.get_state("forecast:last_day", "") < str(end):
            store.set_state(RECORDS, records[-26:])
            store.set_state("forecast:last_day", str(end))


def body_change(store, end, weights):
    start = max(store.get_state("analytics:start_day", "0001-01-01"), str(end - timedelta(days=27)))
    if start > str(end - timedelta(days=27)):
        return {}
    rows = [r for r in weights if start <= r["day"] <= str(end)]
    points = ema_weight_series(rows)
    weeks = [
        [p["kg"] for p in points if (end - date.fromisoformat(p["day"])).days // 7 == n] for n in range(4)
    ]
    if any(len(w) < 4 for w in weeks):
        return {}
    medians = list(map(median, weeks))
    result = {"delta_kg": round(medians[0] - medians[3], 2), "medians": medians[::-1]}
    recent = composition_trend(store, end, rows)
    past = composition_trend(store, end - timedelta(days=14), rows)
    if "waist" in recent and recent["waist"].get("previous_day", "") >= start:
        result["waist_delta"] = recent["waist"]["change_cm"]
    a, b = past.get("fat"), recent.get("fat")
    if a and b and a["source"] == b["source"]:
        result.update(method=a["source"], fat_delta_pp=round(b["current_pct"] - a["previous_pct"], 2))
    return result


def describe(store, today, topic):
    from foodbot.progress import history_start, progress_data

    end = today - timedelta(days=1)
    if topic == "body":
        change = body_change(store, end, store.weights(limit=10000))
        if not change:
            return "Для сравнения за четыре недели нужно хотя бы четыре разных дня с весом в каждой неделе."
        text = "За 4 недели медианы веса: " + " → ".join(f"{v:.1f}" for v in change["medians"]) + " кг."
        if "waist_delta" in change:
            text += f" Изменение талии между замерами: {change['waist_delta']:+g} см."
        if "method" in change:
            text += f" Оценка доли жира ({change['method']}): {change['fat_delta_pp']:+.1f} п.п. между первой и последней неделями."
        return text + " По этим данным нельзя точно разделить изменение веса на жир, мышцы и воду."
    if topic == "expense":
        rate = progress_data(store, today)["expenditure"]
        if not rate:
            ctx = _context(store, end)
            return f"Полных дней питания: {ctx['days']} из 14. Для оценки расхода нужны 14 или 28 полных дней и регулярные взвешивания без резких скачков. Норму не меняю."
        low, high = rate["range_kcal"]
        context = _context(store, end)
        line = f"Оценка за {rate['window_days']} дней: ≈{rate['estimate_kcal']} ккал/сут. При других допущениях: {low}–{high}."
        if context["steps"] is not None:
            line += f" За последние 14 дней по имеющимся данным в среднем {context['steps']} шагов."
        if rate["confidence"] == "low":
            line += " Уверенность невысокая."
        return line + " Это расчёт по дневнику, а не измерение и не новая норма."
    stats = performance(store, end)
    boundary = history_start(store)
    waiting = [r for r in store.get_state(RECORDS, []) if boundary <= r["origin"] <= str(end) < r["due"]]
    lines = []
    if stats["count"]:
        last = stats["last"]
        lines.append(
            f"Недельная медиана на {date.fromisoformat(last['due']):%d.%m}: прогноз {last['predicted']:.2f} кг, факт {last['actual']:.2f} кг ({last['error']:+.2f} кг)."
        )
        base, after = last["baseline"], last["observed"]
        if after["days"] < 14 or base["days"] < 14:
            lines.append(f"Полных дней питания до и после: {base['days']} и {after['days']} из 14.")
        for k, threshold, name in [
            ("steps", 1500, "Шаги в среднем"),
            ("intake", 200, "Ккал по полным дням"),
            ("estimated", 15, "Доля оценочных калорий, %"),
        ]:
            if None not in (base[k], after[k]) and abs(after[k] - base[k]) >= threshold:
                lines.append(f"{name}: {base[k]} → {after[k]}.")
        if stats["count"] >= 3:
            lines.append(
                f"Медиана абсолютных отклонений за последние {min(8, stats['count'])} проверок: {stats['median_error']:.2f} кг."
            )
        lines.append("Это не доказывает причину отклонения.")
    if (
        waiting
        and not insights.maintenance(store)
        and (stats["count"] < 3 or stats["median_error"] < abs(waiting[-1]["rate"] * 2))
    ):
        r = waiting[-1]
        lines.append(
            f"Следующий ориентир: медиана за неделю по {date.fromisoformat(r['due']):%d.%m} ≈{r['predicted']:.1f} кг. Для проверки нужны ≥4 дня с весом."
        )
    return (
        " ".join(lines)
        or "Пока нет проверяемого прогноза. Нужны четыре недели регулярных замеров и устойчивое направление веса. Задним числом прогнозы не создаю."
    )
