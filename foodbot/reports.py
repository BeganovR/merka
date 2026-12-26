from __future__ import annotations

from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from statistics import mean
from zoneinfo import ZoneInfo

from foodbot import insights, personal, walking
from foodbot.adaptive import adaptive_tdee, ema_weight_series
from foodbot.body_metrics import composition_trend, scale_context
from foodbot.coaching import analyse_report, weight_goal_line
from foodbot.planning import daily_activity, effective_profile, report_target
from foodbot.presentation import daily_weights, fmt, readable_date, weekly_card


def _bounds(end: date, period: str) -> tuple[date, date]:
    if period == "week":
        return end - timedelta(days=6), end
    if period == "month":
        return end.replace(day=1), end
    raise ValueError("Период должен быть week или month")


def weekly_food_gaps(rows, summaries, zone):
    complete = [row for row in rows if row["complete"] and row["protein_g"] is not None]
    estimates = sum(row["estimated_items"] for row in rows)
    if len(complete) < 3:
        return [f"Точность: {estimates} позиций с оценкой КБЖУ."] if estimates else []
    low = [row for row in complete if row["protein_g"] < .85 * row["target_protein_g"]]
    amounts = defaultdict(list)
    familiar = Counter()
    low_days = {row["day"] for row in low}
    for row in complete:
        daily = defaultdict(float)
        for meal in summaries[row["day"]]["entries"]:
            recorded = datetime.fromisoformat(meal["created_at"]).astimezone(zone)
            if recorded.date().isoformat() != row["day"]:
                continue
            slot = "утром" if recorded.hour < 12 else "днём" if recorded.hour < 17 else "вечером"
            daily[slot] += meal["totals"]["protein"]
            names = {item["name"] for item in meal["items"] if item.get("source") in {"label", "reference", "recipe", "off"}
                     and item["per100"]["protein"] * item["grams"] / 100 >= 10}
            familiar.update(names)
        if row["day"] in low_days:
            for slot, protein in daily.items():
                amounts[slot].append(protein)
    result = []
    if len(low) >= 2:
        typical = [slot for slot in amounts if len(amounts[slot]) >= 2]
        where = ""
        if typical:
            slot = min(typical, key=lambda value: mean(amounts[value]))
            where = f" Меньше всего среди учтённых приёмов {slot} (в среднем {mean(amounts[slot]):.0f} г)."
        result.append(f"Белок заметно ниже ориентира в {len(low)} из {len(complete)} полных дней.{where}")
        if familiar:
            name, frequency = familiar.most_common(1)[0]
            if frequency >= 2:
                result.append(f"Привычный источник белка по дневнику — {name[:90]}.")
    if estimates:
        result.append(f"Точность: {estimates} из {sum(row['total_items'] for row in rows)} позиций с оценкой КБЖУ.")
    return result


def _previous(start: date, end: date, period: str) -> tuple[date, date]:
    if period == "week":
        return start - timedelta(days=7), start - timedelta(days=1)
    previous_end = start - timedelta(days=1)
    previous_start = previous_end.replace(day=1)
    if end.day < monthrange(end.year, end.month)[1]:
        previous_end = previous_end.replace(day=min(end.day, previous_end.day))
    return previous_start, previous_end


def observed_macros(values, unknown=(), *, grams=100):
    return {key + "_g": None if key in unknown or key not in values else values[key] * grams / 100
            for key in ("protein", "fat", "carbs")}


def agent_meal(meal):
    if not meal.get("unknown_macros"):
        return meal
    return {**meal, "totals": {**meal["totals"], **dict.fromkeys(meal["unknown_macros"])},
            "items": [{**item, "per100": {**item["per100"], **dict.fromkeys(
                (item.get("nutrition_evidence") or {}).get("unknown_macros", []))}} for item in meal["items"]]}


def report_evidence(context: dict) -> dict:
    metrics = context.get("metrics", {})
    if "coverage" not in metrics or "days" not in context:
        return context
    current, previous, history = (context[key] for key in ("days", "previous_period", "history"))
    ordered = {row["day"]: row for row in (*history, *previous, *current)}
    adaptive = context["adaptive_tdee"]
    previous_summary = {}
    for key in ("logged_kcal", "protein_g", "fat_g", "carbs_g", "weight_kg", "steps"):
        values = [row[key] for row in previous if row.get(key) is not None
                  and (key in {"steps", "weight_kg"} or row.get("complete"))]
        previous_summary[key] = {"average": mean(values) if values else None, "days": len(values)}
    return {
        "period": context["period"],
        "current_period": {"start": context["start"], "end": context["end"], "coverage": metrics["coverage"]},
        "previous_period": {"start": previous[0]["day"], "end": previous[-1]["day"], "summary": previous_summary},
        "current_goal": context["profile"],
        "intake": {key: metrics[key] for key in ("calories", "protein", "fat", "carbs")},
        "weight": {k: v for k, v in metrics["weight"].items() if k not in ("start_body_fat_pct", "end_body_fat_pct")},
        "scale_context": context.get("scale_context", {}),
        "insights": context.get("insights", {}),
        "activity": context["activity"],
        "tdee": {key: adaptive[key] for key in ("ready", "start", "end", "window_days", "confirmed_days", "weight_days",
                                              "estimate_kcal", "range_kcal", "confidence", "blockers")},
        "goal_review": metrics["readiness"],
        "daily": [{k: v for k, v in ordered[stamp].items() if k != "body_fat_pct"} for stamp in sorted(ordered)],
        "current_meals_by_day": context["meals_by_day"],
    }


def period_report(store, end: date, period: str = "week", *, raw_weights=None, day_summaries=None) -> dict:
    start, end = _bounds(end, period)
    profile = store.profile()
    today = datetime.now(ZoneInfo(profile["timezone"])).date()
    summaries = dict(day_summaries or {})
    snapshots_by_day = {}

    def day_summary(stamp):
        if stamp not in summaries:
            summaries[stamp] = store.effective_day_summary(stamp, today=today)
        return summaries[stamp]
    if raw_weights is None:
        raw_weights = store.weights(limit=10000)
    boundary = store.get_state("analytics:start_day", "0001-01-01")
    raw_weights = [row for row in raw_weights if boundary <= row["day"] <= end.isoformat()]
    weekly_weights = raw_weights[:180]
    weights = dict(daily_weights(raw_weights))
    ema_weights = {row["day"]: row["ema_kg"] for row in ema_weight_series(raw_weights)}
    body_fat = {}
    for measurement in raw_weights:
        if measurement.get("body_fat_pct") is not None:
            body_fat.setdefault(measurement["day"], []).append(measurement["body_fat_pct"])
    def report_day(day):
        stamp = day.isoformat()
        summary = day_summary(stamp)
        target, snapshots_by_day[stamp] = report_target(store, summary)
        recorded = bool(summary.get("entries"))
        window = [kg for stamp in ((day - timedelta(days=offset)).isoformat() for offset in range(7))
                  if (kg := weights.get(stamp)) is not None]
        kg = weights.get(stamp)
        return {"day": stamp, "target_kcal": target,
                     "base_target_kcal": effective_profile(store, stamp, include_rebalance=False)["target_kcal"],
                     "target_protein_g": summary["profile"]["protein_g"],
                     "target_fat_g": summary["profile"]["fat_g"], "target_carbs_g": summary["profile"]["carbs_g"],
                     "logged_kcal": summary["totals"]["kcal"] if recorded else None,
                     **observed_macros(summary["totals"] if recorded else {}, summary.get("unknown_macros", ())),
                     "complete": bool(summary.get("complete") and recorded),
                     "complete_source": summary.get("complete_source"),
                     **daily_activity(store, stamp),
                     "body_fat_pct": mean(body_fat[stamp]) if stamp in body_fat else None,
                     **insights.day_quality(summary),
                     "ema_weight_kg": ema_weights.get(stamp),
                     "weight_kg": kg, "weight_trend_kg": mean(window) if kg is not None and len(window) >= 3 else None}
    rows = [report_day(start + timedelta(days=offset)) for offset in range((end - start).days + 1)]
    snapshots = sum(snapshots_by_day.values())
    recorded = [row for row in rows if row["logged_kcal"] is not None]
    count, total_days = len(recorded), len(rows)
    planned = sum(row["target_kcal"] for row in rows)
    logged = sum(row["logged_kcal"] for row in recorded)
    covered_plan = sum(row["target_kcal"] for row in recorded)
    difference = logged - covered_plan if recorded else None
    complete = sum(row["complete"] for row in rows)
    previous_start, previous_end = _previous(start, end, period)
    current_weight = [row["weight_kg"] for row in rows if row["weight_kg"] is not None]
    prior_weight = [kg for stamp, kg in weights.items() if previous_start.isoformat() <= stamp <= previous_end.isoformat()]
    delta = mean(current_weight) - mean(prior_weight) if len(current_weight) >= 3 and len(prior_weight) >= 3 else None
    title = "Неделя" if period == "week" else "Месяц"
    lines = [f"{title} · {readable_date(start, weekday=False)} — {readable_date(end, weekday=False)}", "",
             f"План периода: {fmt(planned)} ккал",
             f"Записано: {fmt(logged)} ккал · {count} из {total_days} дней"]
    if snapshots < total_days:
        lines.append(f"Для дней без сохранённой цели план рассчитан по текущему ориентиру {fmt(profile['target_kcal'])} ккал.")
    macro_days = {key: [row[key] for row in recorded if row[key] is not None] for key in ("protein_g", "fat_g", "carbs_g")}
    if count:
        displayed = [fmt(mean(values)) if values else "—" for values in macro_days.values()]
        lines.extend([f"План для дней с записями: {fmt(covered_plan)} ккал",
                      f"Разница по этим дням: {difference:+.0f} ккал",
                      f"Среднее записанное: {fmt(logged / count)} ккал · "
                      f"Б {displayed[0]} · Ж {displayed[1]} · У {displayed[2]} г/день"])
        if any(len(values) < count for values in macro_days.values()):
            lines.append("Средние БЖУ учитывают только дни с известным значением соответствующего нутриента.")
    if count < total_days:
        lines.append(f"{total_days - count} дней без еды в дневнике — потребление неизвестно, это не ноль.")
    if complete < count or any(row.get("complete_source") == "automatic_threshold" for row in rows):
        lines.append("Записи могут охватывать не всю еду; разница с планом не означает дефицит энергии.")
    lines.extend(["", "Вес"])
    if current_weight:
        lines.append(f"Средний: {fmt(mean(current_weight), 1)} кг · {len(current_weight)} дней с замерами")
        if delta is not None:
            previous_name = "прошлой неделе" if period == "week" else "прошлому месяцу"
            lines.append(f"{delta:+.2f} кг к {previous_name}")
        else:
            lines.append("Для сравнения нужны хотя бы 3 дня с замерами в каждом периоде.")
    else:
        lines.append("Замеры ещё не поступили. После подключения весов появится динамика.")
    history = []
    by_day = {row["day"]: row for row in rows}
    for offset in range(28):
        day = end - timedelta(days=27 - offset)
        existing = by_day.get(day.isoformat())
        history.append(dict(existing) if existing else report_day(day))
    _, proposal = weekly_card(store, end, summaries=summaries, raw_weights=weekly_weights)
    goal_changed_day = store.get_state("goal_changed_day")
    maintenance = insights.maintenance(store)
    safe_profile = {key: profile[key] for key in ("target_kcal", "protein_g", "fat_g", "carbs_g", "target_weight_kg")}
    assessment = analyse_report({"period": period, "start": start.isoformat(), "end": end.isoformat(),
                                "days": rows, "history": history, "profile": safe_profile,
                                "goal_changed_day": goal_changed_day, "proposal": proposal})
    if maintenance:
        assessment["metrics"]["readiness"]["decrease_blockers"].append("maintenance")
        assessment["metrics"]["weight"]["goal_eta"] = None
        assessment["metrics"]["readiness"].update(allow_decrease=False, allow_increase=False, proposal=None)
    if (ema_rate := assessment["metrics"]["weight"]["ema_trend_kg_per_week"]) is not None:
        lines.append(f"Сглаженный темп за последние 14 дней: {ema_rate:+.2f} кг/неделю.")
    if period == "week" and (eta := assessment["metrics"]["weight"]["goal_eta"]):
        lines.append(weight_goal_line(eta))
    if assessment["metrics"]["readiness"]["proposal"] is None:
        proposal = None
    adaptive_windows = {str(size): adaptive_tdee(history, end, window_days=size) for size in (14, 28)}
    adaptive = adaptive_windows["28"] if adaptive_windows["28"]["ready"] else adaptive_windows["14"]
    activity = {"average_steps": mean(values) if (values := [row["steps"] for row in rows if row["steps"] is not None]) else None,
                "average_active_kcal": mean(values) if (values := [row["active_kcal"] for row in rows if row["active_kcal"] is not None]) else None,
                "total_training_minutes": sum(values) if (values := [row["minutes"] for row in rows if row["minutes"] is not None]) else None,
                "step_days": sum(row["steps"] is not None for row in rows),
                "active_kcal_days": sum(row["active_kcal"] is not None for row in rows)}
    if goal := walking.step_goal(store):
        activity.update(step_goal=goal, days_at_goal=sum((r.get("steps") or 0) >= goal for r in rows),
                        days_at_minimum=sum((r.get("steps") or 0) >= walking.MINIMUM for r in rows),
                        step_minimum=walking.MINIMUM)
    ema_points = [row for row in rows if row["ema_weight_kg"] is not None]
    composition = composition_trend(store, end, raw_weights)
    signal = insights.weight_signal(history, composition, end)
    accuracy = insights.portion_quality(day_summary(r["day"]) for r in rows)
    notes = {"weight": signal, "food": accuracy, "maintenance": maintenance,
             "personal": {"forecast":personal.performance(store, end), "body":personal.body_change(store, end, raw_weights)}}
    if signal and signal["review_coverage"]:
        readiness = assessment["metrics"]["readiness"]
        readiness["allow_decrease"] = False
        readiness["decrease_blockers"].append("check_" + signal["kind"])
        if proposal and proposal["target_kcal"] < profile["target_kcal"]:
            readiness["proposal"] = proposal = None
    weight_trend = {"start_ema": ema_points[0]["ema_weight_kg"] if ema_points else None,
                    "end_ema": ema_points[-1]["ema_weight_kg"] if ema_points else None,
                    "delta_kg": ema_points[-1]["ema_weight_kg"] - ema_points[0]["ema_weight_kg"] if len(ema_points) >= 2 else None,
                    "kg_per_week": None,
                    "composition": composition,
                    "start_body_fat_pct": composition.get("fat", {}).get("previous_pct"),
                    "end_body_fat_pct": composition.get("fat", {}).get("current_pct", composition.get("latest", {}).get("pct"))}
    if len(ema_points) >= 2:
        duration = (date.fromisoformat(ema_points[-1]["day"]) - date.fromisoformat(ema_points[0]["day"])).days
        weight_trend["kg_per_week"] = weight_trend["delta_kg"] * 7 / duration
    assessment["metrics"]["activity"] = activity
    assessment["metrics"]["weight"].update(weight_trend)
    lines.extend(["", "Оценка расхода"])
    if adaptive["ready"]:
        low, high = adaptive["range_kcal"]
        lines.append(f"По {adaptive['window_days']} дням: приблизительно {adaptive['estimate_kcal']} ккал/сут; диапазон чувствительности {low}–{high}. "
                     "Это расчёт по дневнику, не измерение обмена: вода, ошибки учёта и условные 7700 ккал/кг влияют на результат.")
    else:
        lines.append("Надёжно оценивать расход пока рано: нужны 14 или 28 последовательных дней с подтверждённой полнотой питания и регулярным весом без резких скачков.")
    protein_days = [row["protein_g"] for row in rows if row["complete"] and row["protein_g"] is not None]
    low_protein = sum(value < profile["protein_g"] * 0.85 for value in protein_days)
    lines.extend(["", "План дальше"])
    if proposal:
        lines.append(proposal["reason"] + f" Предложение: {fmt(proposal['target_kcal'])} ккал; менять только после твоего подтверждения.")
    elif len(protein_days) >= 3 and low_protein >= len(protein_days) / 2:
        lines.append(f"По записям белка мало в {low_protein} из {len(protein_days)} полных дней с известным количеством белка. Проверь, учтена ли вся еда; добавь белковый продукт к обеду или ужину в пределах текущего калоража.")
    elif not protein_days and macro_days["protein_g"] and mean(macro_days["protein_g"]) < profile["protein_g"] * .85:
        lines.append("В неполных записях белка мало. Проверь, учтена ли вся еда: оценить весь рацион пока нельзя.")
    elif delta is not None and delta < -0.8 and period == "week":
        lines.append("Средний вес снизился быстро. Обсудим самочувствие, голод и полноту дневника перед изменением питания.")
    else:
        lines.append("Сохраняем текущие ориентиры. Корректировать калории будем по нескольким неделям веса, питания и самочувствия.")
    text = "\n".join(lines)[:3000]
    caption = (f"{title} · {readable_date(start, weekday=False)} — {readable_date(end, weekday=False)}\n"
               f"План: {fmt(planned)} ккал\nЗаписано: {fmt(logged)} ккал · {count}/{total_days} дней\n"
               + (f"Разница по дням с записями: {difference:+.0f} ккал\n" if count else "")
               + (f"Средний вес: {fmt(mean(current_weight), 1)} кг" if current_weight else "Вес: замеры ещё не поступили.")
               + "\nПропуски не считаются нулём; записи могут быть неполными.")
    result = {"period": period, "start": start.isoformat(), "end": end.isoformat(), "insights": notes,
            "text": text, "caption": caption[:1000], "proposal": proposal, "days": rows,
            "history": history, "profile": safe_profile, "goal_changed_day": goal_changed_day,
            "metrics": assessment["metrics"], "analysis": assessment,
            "adaptive_tdee": adaptive, "adaptive_windows": adaptive_windows,
            "planned_kcal": planned, "logged_kcal": logged, "covered_plan_kcal": covered_plan,
            "difference_kcal": difference, "logged_days": count, "total_days": total_days,
            "confirmed_days": complete, "missing_days": total_days - count,
            "target_snapshots": snapshots, "weight_days": len(current_weight), "weight_change_kg": delta,
            "activity": activity, "weight_trend": weight_trend,
            "automatic_complete_days": sum(row.get("complete_source") == "automatic_threshold" for row in rows)}
    if period == "week":
        result["food_gaps"] = weekly_food_gaps(rows, summaries, ZoneInfo(profile["timezone"]))
    recent_meals = [meal for meal in store.recent_meals(1000) if meal["day"] <= end.isoformat()][:25]
    previous_rows = [report_day(previous_start + timedelta(days=offset))
                     for offset in range((previous_end - previous_start).days + 1)]
    meals_by_day = {row["day"]: [
        {"description": meal["description"], "totals": agent_meal(meal)["totals"]}
        for meal in day_summary(row["day"])["entries"]] for row in rows if row["logged_kcal"] is not None}
    result["agent_context"] = {"period": period, "start": start.isoformat(), "end": end.isoformat(),
                               "profile": safe_profile, "days": rows, "history": history, "insights": notes,
                               "previous_period": previous_rows, "meals_by_day": meals_by_day,
                               "metrics": assessment["metrics"], "activity": activity, "weight_trend": weight_trend,
                               "scale_context": scale_context(store, raw_weights, start, end, previous_start, previous_end),
                               "adaptive_tdee": adaptive,
                               "recent_meals": [agent_meal(meal) for meal in recent_meals],
                               "previous_decisions": [{"id": record["id"], "generated_at": record["generated_at"],
                                                       "agent_outcome": record.get("agent_outcome"),
                                                       "revisions": [{"generated_at": revision.get("generated_at"),
                                                                      "agent_outcome": revision.get("agent_outcome")}
                                                                     for revision in record.get("revisions", [])]}
                                                      for record in store.get_state("report_archive:v1", [])[-8:]
                                                      if record.get("end", "") < end.isoformat()],
                               "data_note": "Пропуски неизвестны. automatic_threshold — предположение полноты по порогу, не подтверждение пользователя. Шаги и active_kcal не равны полному расходу; процент жира весов шумный."}
    return result
