from __future__ import annotations

from datetime import date, timedelta
from html import escape
from math import ceil, isfinite
from statistics import mean, pstdev

from foodbot.adaptive import adaptive_tdee, ema_weight_series
from foodbot.insights import decrease_check


def _number(value, *, nullable=False):
    if value is None and nullable:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value < 0:
        raise ValueError("Некорректное число в снимке отчёта")
    return float(value)


def _rows(values, start, end):
    result = {}
    for row in values:
        day = date.fromisoformat(row["day"])
        if not start <= day <= end:
            continue
        if row["day"] in result:
            raise ValueError("Дубли дней в снимке отчёта")
        result[row["day"]] = {
            "day": day, "target_kcal": _number(row["target_kcal"]),
            "base_target_kcal": _number(row.get("base_target_kcal", row["target_kcal"])),
            "logged_kcal": _number(row.get("logged_kcal"), nullable=True),
            "protein_g": _number(row.get("protein_g"), nullable=True),
            "fat_g": _number(row.get("fat_g"), nullable=True),
            "carbs_g": _number(row.get("carbs_g"), nullable=True),
            "weight_kg": _number(row.get("weight_kg"), nullable=True),
            "ema_weight_kg": _number(row.get("ema_weight_kg"), nullable=True),
            "complete": row.get("complete") is True and row.get("logged_kcal") is not None,
            "complete_source": row.get("complete_source"),
            "estimated_kcal": _number(row.get("estimated_kcal", 0)),
            "missing_kcal": _number(row.get("missing_kcal", 0)),
            "weak_source_kcal": _number(row.get("weak_source_kcal", 0)),
            "estimated_items": _number(row.get("estimated_items", 0)),
            "total_items": _number(row.get("total_items", 0)),
        }
    return sorted(result.values(), key=lambda row: row["day"])


def _ema_trend(weights, ema_by_day, end, minimum_span):
    if len(weights) < 4:
        return None
    first, last = weights[0], weights[-1]
    span = (last["day"] - first["day"]).days
    if span < minimum_span or (end - last["day"]).days > 4:
        return None
    if any(abs(right["weight_kg"] - left["weight_kg"]) >
           .02 * left["weight_kg"] * (right["day"] - left["day"]).days
           for left, right in zip(weights, weights[1:])):
        return None
    latest = last["ema_weight_kg"] or ema_by_day[last["day"].isoformat()]
    baseline = first["ema_weight_kg"] or ema_by_day[first["day"].isoformat()]
    return round(7 * (latest - baseline) / span, 3)


def _weight_goal_eta(target_kg, latest, ema_by_day, rate) -> dict | None:
    if target_kg is None or latest is None or rate is None or rate > -.1:
        return None
    latest_ema = latest["ema_weight_kg"] or ema_by_day[latest["day"].isoformat()]
    weeks = (latest_ema - target_kg) / abs(rate)
    if not 1 <= weeks <= 104:
        return None
    return {"target_kg": target_kg, "weeks": round(weeks, 1),
            "date": (latest["day"] + timedelta(days=ceil(weeks * 7))).isoformat(),
            "rate_kg_per_week": rate}


def weight_goal_line(eta: dict) -> str:
    target = f"{eta['target_kg']:.1f}".replace(".", ",")
    weeks = f"{eta['weeks']:g}".replace(".", ",")
    pace = f"{abs(eta['rate_kg_per_week']):.2f}".replace(".", ",")
    eta_day = date.fromisoformat(eta["date"]).strftime("%d.%m.%Y")
    return f"До цели {target} кг: ≈{weeks} нед., около {eta_day} (ориентир при темпе −{pace} кг/нед.)."


def analyse_report(report: dict) -> dict:
    start, end = date.fromisoformat(report["start"]), date.fromisoformat(report["end"])
    if end < start or (end - start).days > 30 or report["period"] not in {"week", "month"}:
        raise ValueError("Некорректный период отчёта")
    rows = _rows(report["days"], start, end)
    history_start = end - timedelta(days=27)
    history = _rows(report.get("history", report["days"]), history_start, end)
    target = _number(report["profile"]["target_kcal"])
    protein_target = _number(report["profile"]["protein_g"])
    if not 1600 <= target <= 4000 or not 20 <= protein_target <= 300:
        raise ValueError("Некорректные ориентиры отчёта")
    logged = [row for row in rows if row["logged_kcal"] is not None]
    confirmed = [row for row in logged if row["complete"]]
    automatic = sum(row["complete_source"] == "automatic_threshold" for row in confirmed)
    full_history = [row for row in history if row["complete"]]
    count, total = len(logged), (end - start).days + 1
    calories = [row["logged_kcal"] for row in logged]
    proteins = [row["protein_g"] for row in logged if row["protein_g"] is not None]
    weights = [row["weight_kg"] for row in rows if row["weight_kg"] is not None]
    early = [row["weight_kg"] for row in history if row["day"] < history_start + timedelta(days=7)
             and row["weight_kg"] is not None]
    latest = [row["weight_kg"] for row in history if row["day"] >= end - timedelta(days=6)
              and row["weight_kg"] is not None]
    preceding = [row["weight_kg"] for row in history
                 if end - timedelta(days=13) <= row["day"] <= end - timedelta(days=7)
                 and row["weight_kg"] is not None]
    recent_change = mean(latest) - mean(preceding) if len(latest) >= 3 and len(preceding) >= 3 else None
    trend = (mean(latest) - mean(early)) / 3 if len(early) >= 3 and len(latest) >= 3 else None
    average = mean(calories) if calories else None
    deviation = pstdev(calories) if len(calories) >= 3 else None
    mean_protein = mean(proteins) if proteins else None
    low_protein = sum(value < protein_target * .85 for value in proteins)
    items = sum(row["total_items"] for row in rows)
    estimates = sum(row["estimated_items"] for row in rows)
    fortnight = [row for row in history if row["day"] >= end - timedelta(days=13)]
    recent_food = [row for row in fortnight if row["logged_kcal"] is not None]
    reliable_food = [row for row in recent_food if row["complete"] and row["complete_source"] != "manual_incomplete"]
    adherence_days = sum(abs(row["logged_kcal"] - row["base_target_kcal"]) <= 150 for row in reliable_food)
    surplus_days = [{"day": row["day"].isoformat(), "surplus_kcal": round(row["logged_kcal"] - row["base_target_kcal"])}
                    for row in recent_food if row["logged_kcal"] - row["base_target_kcal"] > 250]
    surplus_kcal = sum(row["surplus_kcal"] for row in surplus_days)
    surplus_blocks_decrease = surplus_kcal >= 500
    recent_weights = [row for row in fortnight if row["weight_kg"] is not None]
    all_weights = [row for row in history if row["weight_kg"] is not None]
    ema = ema_weight_series([{"day": row["day"].isoformat(), "kg": row["weight_kg"]} for row in all_weights])
    ema_by_day = {row["day"]: row["ema_kg"] for row in ema}
    ema_rate = _ema_trend(recent_weights, ema_by_day, end, minimum_span=7)
    forecast_rate = ema_rate if ema_rate is not None else _ema_trend(all_weights, ema_by_day, end, minimum_span=14)
    target_weight = report["profile"].get("target_weight_kg")
    goal_eta = _weight_goal_eta(target_weight, all_weights[-1] if all_weights else None, ema_by_day, forecast_rate)
    latest_weight = recent_weights[-1]["weight_kg"] if recent_weights else None
    goal_reached = target_weight is not None and latest_weight is not None and min(
        latest_weight, recent_weights[-1]["ema_weight_kg"] or ema[-1]["ema_kg"]) <= target_weight
    changed = report.get("goal_changed_day")
    cooldown = not changed or (end - date.fromisoformat(changed)).days >= 14
    stable = all(abs(row["base_target_kcal"] - target) < 1 for row in reliable_food)
    stable_history = all(abs(row["base_target_kcal"] - target) < 1 for row in full_history)
    near_target = bool(reliable_food) and adherence_days >= ceil(len(reliable_food) * 2 / 3)
    blockers = []
    if len(recent_food) < 10 or len(reliable_food) < 8:
        blockers.append("insufficient_confirmed_food")
    if ema_rate is None:
        blockers.append("insufficient_weight_history")
    if not cooldown:
        blockers.append("goal_change_cooldown")
    if not stable:
        blockers.append("changing_targets")
    safety = decrease_check(fortnight)
    refusal = safety["decrease_blockers"]
    uncertain_majority = "estimated" in refusal
    refusal.extend(blockers)
    for condition, reason in ((goal_reached, "goal_reached"), (not near_target, "away_from_target"),
                              (surplus_blocks_decrease, "surplus"), (ema_rate is not None and ema_rate < -.15, "already_losing")):
        if condition:
            refusal.append(reason)
    notes = report.get("insights") or {}
    if notes.get("maintenance"):
        refusal.append("maintenance")
    if (notes.get("weight") or {}).get("review_coverage"):
        refusal.append("check_" + notes["weight"]["kind"])
    allow_decrease = not refusal
    allow_increase = not blockers and ema_rate < -1
    proposal = None
    requested = report.get("proposal")
    if not blockers and stable_history and isinstance(requested, dict):
        value = requested.get("target_kcal")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value):
            lower = value == target - 100 and allow_decrease
            higher = value == target + 100 and allow_increase
            if (lower or higher) and 1800 <= value <= 4000:
                proposal = {"target_kcal": value, "requires_confirmation": True}
    metrics = {
        "coverage": {"logged_days": count, "total_days": total, "confirmed_days": len(confirmed),
                     "automatic_complete_days": automatic, "manual_complete_days": len(confirmed) - automatic,
                     "missing_days": total - count, "unconfirmed_days": count - len(confirmed),
                     "estimated_items": estimates, "total_items": items},
        "calories": {"target_kcal": target, "logged_total_kcal": sum(calories),
                     "logged_average_kcal": average, "logged_stddev_kcal": deviation,
                     "confirmed_total_kcal": sum(row["logged_kcal"] for row in confirmed) if confirmed else None,
                     "confirmed_average_kcal": mean(row["logged_kcal"] for row in confirmed) if confirmed else None,
                     "logged_min_kcal": min(calories) if calories else None,
                     "logged_max_kcal": max(calories) if calories else None,
                     "above_target_days": sum(row["logged_kcal"] > row["target_kcal"] + 150 for row in logged),
                     "adherence_days": adherence_days, "surplus_days": surplus_days, "surplus_kcal": surplus_kcal},
        "protein": {"target_g": protein_target, "logged_average_g": mean_protein,
                    "observed_days": len(proteins), "below_85pct_target_days": low_protein,
                    "average_gap_g": max(0, protein_target - mean_protein) if proteins else None},
        "weight": {"observed_days": len(weights), "average_kg": mean(weights) if weights else None,
                   "early_week_days": len(early), "latest_week_days": len(latest),
                   "previous_week_days": len(preceding),
                   "previous_week_average_kg": mean(preceding) if preceding else None,
                   "latest_week_average_kg": mean(latest) if latest else None,
                   "week_over_week_kg": recent_change,
                   "trend_kg_per_week": trend, "ema_trend_kg_per_week": ema_rate, "latest_kg": latest_weight,
                   "goal_eta": goal_eta},
        "readiness": {"confirmed_days_28": len(full_history), "cooldown_ok": cooldown,
                      "stable_targets": stable, "logged_intake_near_target": near_target,
                      "window_days": 14, "logged_days_14": len(recent_food), "reliable_days_14": len(reliable_food),
                      "weight_days_14": len(recent_weights), "surplus_blocks_decrease": surplus_blocks_decrease,
                      "uncertain_majority": uncertain_majority, **safety,
                      "allow_decrease": allow_decrease, "allow_increase": allow_increase,
                      "ready_for_review": not blockers, "blockers": blockers, "proposal": proposal},
    }
    for key in ("protein", "fat", "carbs"):
        field = key + "_g"
        values = [row[field] for row in logged if row[field] is not None]
        complete_values = [row[field] for row in confirmed if row[field] is not None]
        metrics.setdefault(key, {}).update({
            "target_g": _number(report["profile"].get(field), nullable=True),
            "logged_total_g": sum(values) if values else None,
            "logged_average_g": mean(values) if values else None,
            "observed_days": len(values),
            "confirmed_total_g": sum(complete_values) if complete_values else None,
            "confirmed_average_g": mean(complete_values) if complete_values else None,
            "confirmed_observed_days": len(complete_values),
        })
    adaptive28 = adaptive_tdee(report.get("history", report["days"]), end, window_days=28)
    adaptive14 = adaptive_tdee(report.get("history", report["days"]), end, window_days=14)
    adaptive = adaptive28 if adaptive28["ready"] else adaptive14
    metrics["adaptive_tdee"] = adaptive
    metrics["weight"]["ema_latest_kg"] = ema[-1]["ema_kg"] if ema else None
    if "activity" in report:
        metrics["activity"] = report["activity"]
    if "weight_trend" in report:
        metrics["weight"].update(report["weight_trend"])
    observations, recommendations, questions = [], [], []

    def observation(key, text):
        observations.append({"id": key, "text": text})

    def recommendation(key, text):
        recommendations.append({"id": key, "text": text})

    observation("coverage", f"Еда записана за {count} из {total} дней; полных дней по дневнику {len(confirmed)}. "
                + (f"Из них {automatic} закрыты автоматически по порогу калорий; это предположение о полноте. " if automatic else "")
                + ("Пропуски и неполные записи не показывают реальный дефицит." if len(confirmed) < total
                   else "Это подтверждение полноты записей, а не точности порций."))
    if adaptive["ready"]:
        low, high = adaptive["range_kcal"]
        observation("tdee_estimate", f"Приблизительный расход по {adaptive['window_days']} дням: около {adaptive['estimate_kcal']} ккал/сут "
                    f"(диапазон чувствительности {low}–{high}). Это расчёт с допущениями о воде, учёте и 7700 ккал/кг, а не измерение обмена или новая цель.")
    if not count:
        recommendation("start_logging", "Начни с фото, текста или голосового описания следующего приёма пищи; пропущенные дни восстанавливать не обязательно.")
    elif len(confirmed) < count or automatic:
        recommendation("check_coverage", "Вспомни напитки, масло, соусы и перекусы; затем укажи одной кнопкой, вся ли еда учтена в отчёте.")
    elif count < total:
        recommendation("regular_logging", "Записывай еду сразу после приёма, чтобы дни без записей не мешали оценить тенденцию.")
    if estimates and items and estimates / items >= .5:
        recommendation("improve_portions", "В следующем описании назови массу или размер порции и бренд; для упаковки пришли этикетку. Так будет меньше приблизительных оценок.")
    if mean_protein is not None:
        observation("protein", f"В записанной еде в среднем {mean_protein:.0f} г белка при ориентире {protein_target:.0f} г; "
                    f"заметно ниже ориентира в {low_protein} из {len(proteins)} дней с данными.")
        complete_proteins = [row["protein_g"] for row in confirmed if row["protein_g"] is not None]
        if len(complete_proteins) >= 3 and sum(p < protein_target * .85 for p in complete_proteins) >= len(complete_proteins) / 2:
            recommendation("protein_meals", "Добавь белковый продукт к обеду и ужину: например, творог, рыбу, мясо или бобовые; часть гарнира или соуса можно заменить, сохранив общий калораж.")
    if all(metrics[key]["logged_average_g"] is not None for key in ("protein", "fat", "carbs")):
        observation("macros", "По дням с записями в среднем: "
                    f"Б {metrics['protein']['logged_average_g']:.0f} · "
                    f"Ж {metrics['fat']['logged_average_g']:.0f} · "
                    f"У {metrics['carbs']['logged_average_g']:.0f} г/день. "
                    "Неполные дни могут занижать эти значения; пропуски не считаются нулём.")
    if deviation is not None and average and deviation / average > .2:
        observation("variability", f"Разброс записанных калорий: от {min(calories):.0f} до {max(calories):.0f} ккал в день. "
                    + ("Часть разницы может объясняться неполным учётом." if len(confirmed) < count else "Разные дни сами по себе не означают проблему."))
        recommendation("steady_meals", "Оставь небольшой привычный завтрак, а основную часть плана выдели обеду и ужину; после калорийного дня вернись к обычному плану без голодания.")
    if trend is not None:
        observation("weight_trend", f"По средним первой и последней недели за 28 дней: {trend:+.2f} кг/неделю. Это изменение веса, а не измерение потери жира.")
        if trend < -.8:
            recommendation("check_wellbeing", "Не усиливай дефицит. Обсудим голод, слабость и восстановление; при плохом самочувствии стоит обратиться к врачу.")
            questions.append({"id": "wellbeing", "text": "Как сейчас с голодом, энергией и восстановлением?"})
    elif recent_change is not None:
        observation("weight_trend", f"Сравнение двух последних недель: {recent_change:+.2f} кг по средним весам.")
    elif ema_rate is not None:
        observation("weight_trend", f"Сглаженный темп за 14 дней: {ema_rate:+.2f} кг/неделю.")
    else:
        observation("weight_insufficient", f"Для устойчивого сравнения не хватает взвешиваний: {len(early)} в первой и {len(latest)} в последней неделе из 28 дней.")
        recommendation("weight_routine", "Взвешивайся в сопоставимых условиях, например утром после туалета; выводы делаем по нескольким неделям, а не отдельному скачку.")
    if surplus_days:
        dates = ", ".join(f"{row['day'][8:]}.{row['day'][5:7]}" for row in surplus_days)
        observation("surplus", f"Дни выше базового ориентира более чем на 250 ккал: {dates}. Всего +{surplus_kcal} ккал.")
    if proposal:
        observation("goal_proposal", f"Данных достаточно для обсуждения {proposal['target_kcal']:.0f} ккал; текущая цель {target:.0f} ккал сохраняется до твоего подтверждения.")
        recommendation("discuss_goal", "Сначала проверь полноту учёта и самочувствие, затем решим, принимать ли предложенную цель.")
    else:
        observation("keep_goal", f"Пока сохраняем {target:.0f} ккал. "
                    + (f"За 14 дней: {len(recent_food)} из 10 дней с едой, {len(reliable_food)} из 8 достаточно полных "
                       f"дней и {len(recent_weights)} из 4 дней с весом. Учитываем свежесть замеров и изменения цели."
                       if blockers else "По текущей политике оснований для новой цели нет."))
    if not recommendations:
        recommendation("maintain", "Продолжай текущий план и привычный ритм питания; следующий обзор сравнит новые записи и средние веса.")
    required_observations = ["coverage", "goal_proposal" if proposal else "keep_goal"]
    if ema_rate is not None and ema_rate < -1 and not any(r["id"] == "check_wellbeing" for r in recommendations):
        recommendation("check_wellbeing", "Вес снижается быстро. Проверь самочувствие, восстановление и достаточность питания.")
        questions.append({"id": "wellbeing", "text": "Как сейчас с голодом, энергией и восстановлением?"})
    required_recommendations = ["check_wellbeing"] if any(r["id"] == "check_wellbeing" for r in recommendations) else []
    optional = next((key for key in ("weight_trend", "protein", "weight_insufficient")
                     if any(item["id"] == key for item in observations)), None)
    default = {"observation_ids": required_observations + ([optional] if optional else []),
               "recommendation_ids": list(dict.fromkeys(required_recommendations + [item["id"] for item in recommendations]))[:2],
               "question_id": questions[0]["id"] if questions else None}
    return {"version": 1, "period": report["period"], "start": report["start"], "end": report["end"],
            "metrics": metrics, "observations": observations, "recommendations": recommendations,
            "questions": questions, "required_observation_ids": required_observations,
            "required_recommendation_ids": required_recommendations, "default_selection": default}


def render_coaching(analysis: dict, selection: dict | None = None, *, limit: int = 950) -> str:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 950 <= limit <= 1200:
        raise ValueError("Лимит рекомендации должен быть от 950 до 1200 символов")
    observations = {item["id"]: item["text"] for item in analysis["observations"]}
    recommendations = {item["id"]: item["text"] for item in analysis["recommendations"]}
    questions = {item["id"]: item["text"] for item in analysis["questions"]}

    def valid(value):
        if not isinstance(value, dict) or set(value) != {"observation_ids", "recommendation_ids", "question_id"}:
            return False
        for key, allowed in (("observation_ids", observations), ("recommendation_ids", recommendations)):
            ids = value[key]
            if not isinstance(ids, list) or not 1 <= len(ids) <= 3 or any(not isinstance(key, str) for key in ids):
                return False
            if len(set(ids)) != len(ids) or any(key not in allowed for key in ids):
                return False
        return value["question_id"] is None or isinstance(value["question_id"], str) and value["question_id"] in questions

    chosen = selection if valid(selection) else analysis["default_selection"]
    essential = [observations[key] for key in analysis["required_observation_ids"]]
    essential.extend(recommendations[key] for key in analysis["required_recommendation_ids"])
    extra = [observations[key] for key in chosen["observation_ids"]]
    extra.extend(recommendations[key] for key in chosen["recommendation_ids"])
    if chosen["question_id"]:
        extra.append(questions[chosen["question_id"]])
    lines = list(dict.fromkeys(essential))
    for text in extra:
        if text not in lines and len("\n".join([*lines, text])) <= limit:
            lines.append(text)
    return "\n".join(lines)


def _fresh_decrease(store, report, today):
    from foodbot.reports import period_report

    end = date.fromisoformat(report["end"])
    if not 0 <= (today - end).days <= 1:
        return False
    current = period_report(store, end)
    return (current["metrics"]["readiness"]["allow_decrease"]
            and current["history"][-14:] == report.get("history", [])[-14:])


def apply_agent_decision(store, report: dict, decision: dict, today, *, apply=True, expected_rev=None) -> dict:
    if not isinstance(today, date):
        today = date.fromisoformat(today)
    if not isinstance(decision, dict):
        raise ValueError("Решение агента должно быть объектом")
    verdicts = {"progress", "regress", "plateau", "insufficient_data"}
    actions = {"keep", "decrease_kcal", "increase_kcal", "rebalance_macros"}
    if decision.get("verdict") not in verdicts or decision.get("action") not in actions:
        raise ValueError("Неизвестный вердикт или действие агента")
    points = decision.get("summary_points")
    if not isinstance(points, list) or not 2 <= len(points) <= 4 or any(not isinstance(x, str) or not x.strip() or len(x) > 500 for x in points):
        raise ValueError("Нужны 2–4 кратких вывода агента")
    if not isinstance(decision.get("reasoning_short"), str) or len(decision["reasoning_short"]) > 260:
        raise ValueError("Слишком длинное обоснование агента")
    bounds = {"new_target_kcal": (1800, 4000), "new_protein_g": (90, 220), "new_fat_g": (45, 140)}
    for key, (low, high) in bounds.items():
        value = decision.get(key)
        if type(value) is not int or not low <= value <= high:
            raise ValueError("Решение агента выходит за границы " + key)
    clean = dict(decision)
    week = (today - timedelta(days=today.weekday())).isoformat()
    event_key = "agent:goal:" + week
    keys = ("target_kcal", "protein_g", "fat_g", "carbs_g")
    with store.transaction():
        live_profile = store.profile()
        current = {key: live_profile[key] for key in keys}
        proposed = {"target_kcal": clean["new_target_kcal"], "protein_g": clean["new_protein_g"],
                    "fat_g": clean["new_fat_g"]}
        proposed["carbs_g"] = round((proposed["target_kcal"] - 4 * proposed["protein_g"] - 9 * proposed["fat_g"]) / 4)
        outcome = {"decision": clean, "applied": False, "event_key": None, "previous_profile": current,
                   "profile": current, "proposed_profile": proposed, "blocked_reason": None}
        prior = store.get_state("agent_goal_outcome:" + event_key)
        if (prior and report.get("period") == "week" and prior.get("report_end") == report.get("end")
                and store.get_state("manual_goal_changed_day") != today.isoformat()
                and (expected_rev is None or expected_rev == store.goal_revision())
                and prior.get("goal_revision", store.goal_revision()) == store.goal_revision()
                and prior.get("profile") == current):
            prior["applied"] = not bool(store.get_state("agent_goal_undone:" + event_key))
            prior["profile"] = current
            report["agent_outcome"] = prior
            return prior
        blocked = None
        last_change = store.get_state("agent_last_goal_day")
        reference_profile = report.get("profile", {})
        metrics = report.get("metrics", {})
        readiness = metrics.get("readiness", {})
        latest_weight = metrics.get("weight", {}).get("latest_kg")
        protein_floor = max(current["protein_g"], ceil(1.6 * latest_weight) if latest_weight is not None else 0)
        delta = proposed["target_kcal"] - current["target_kcal"]
        from foodbot.insights import maintenance
        if clean["action"] != "keep" and (maintenance(store) or report.get("insights", {}).get("maintenance")):
            blocked = "Режим поддержания: автоматические изменения нормы отключены."
        elif store.get_state("manual_goal_changed_day") == today.isoformat():
            blocked = "manual_goal_changed_recently"
        elif expected_rev is not None and store.goal_revision() != expected_rev:
            blocked = "profile_goal_revision_changed"
        elif clean["action"] != "keep" and report.get("period") != "week":
            blocked = "Месячный обзор не меняет норму повторно; автоматическая коррекция выполняется раз в неделю."
        elif any(reference_profile.get(key, live_profile[key]) != live_profile[key]
                 for key in (*keys, "target_weight_kg")):
            blocked = "Норма изменилась после подготовки отчёта; требуется новый расчёт."
        elif clean["action"] != "keep" and last_change and (today - date.fromisoformat(last_change)).days < 7:
            blocked = "После предыдущей автоматической коррекции ещё не прошло 7 дней."
        elif clean["action"] != "keep" and prior:
            blocked = "На этой неделе автоматическая коррекция уже выполнялась."
        elif clean["action"] != "keep":
            if not readiness.get("ready_for_review") or clean["verdict"] == "insufficient_data":
                blocked = "Для изменения нужны 10 дней с едой, из них 8 достаточно полных, и 4 дня с весом за две недели."
            elif clean["action"] == "decrease_kcal" and readiness.get("surplus_blocks_decrease"):
                blocked = "Сначала проверим соблюдение базовой нормы в дни с крупным перебором."
            elif clean["action"] == "decrease_kcal" and readiness.get("uncertain_majority"):
                blocked = "Больше половины записанных калорий приходится на оценочные порции или состав. Норму не снижаю."
            elif clean["action"] == "decrease_kcal" and (
                    not readiness.get("allow_decrease") or not -200 <= delta <= -100):
                blocked = "По темпу веса, соблюдению плана или цели веса снижение сейчас не обосновано."
            elif clean["action"] == "decrease_kcal" and apply and not _fresh_decrease(store, report, today):
                blocked = "Данные изменились или отчёт устарел. Норму не снижаю."
            elif clean["action"] == "increase_kcal" and (not readiness.get("allow_increase") or delta != 100):
                blocked = "Повышение на 100 ккал возможно при устойчивом снижении веса быстрее 1 кг в неделю."
            elif clean["action"] == "rebalance_macros" and delta:
                blocked = "Перераспределение макросов должно сохранять калории."
            elif proposed["protein_g"] < protein_floor or proposed["fat_g"] < current["fat_g"]:
                blocked = "Коррекция должна сохранять жиры и не снижать белок ниже текущей цели и 1,6 г/кг."
            elif proposed["carbs_g"] < 80:
                blocked = "Предложенный баланс оставляет меньше 80 г углеводов."
        if blocked:
            if clean["action"] != "keep":
                clean["reasoning_short"] = "Сохраняем текущий ориентир."
            clean["action"] = "keep"
            outcome["blocked_reason"] = blocked
        if clean["action"] == "keep" or proposed == current:
            clean.update(new_target_kcal=round(current["target_kcal"]), new_protein_g=round(current["protein_g"]),
                         new_fat_g=round(current["fat_g"]), action="keep")
        elif apply:
            changed = store.change_goal(event_key, proposed, today.isoformat(), manual=False)
            outcome.update(applied=True, event_key=event_key, previous_profile=changed["previous_profile"],
                           profile={key: changed["profile"][key] for key in keys}, report_end=report["end"],
                           goal_revision=store.goal_revision())
            store.set_state("agent_last_goal_day", today.isoformat())
            store.set_state("agent_goal_outcome:" + event_key, outcome)
        report["agent_outcome"] = outcome
        return outcome


def undo_agent_change(store, event_key: str) -> dict:
    if not isinstance(event_key, str) or not event_key.startswith("agent:goal:"):
        raise ValueError("Неизвестное изменение нормы")
    return store.undo("undo:" + event_key, target_event_key=event_key)


def snapshot_report_decision(report: dict, profile: dict) -> dict:
    metrics = report["metrics"]
    delta = metrics["weight"]["week_over_week_kg"]
    ema_rate = metrics["weight"].get("ema_trend_kg_per_week")
    coverage = metrics["coverage"]
    points = [f"В дневнике {coverage['logged_days']} дней с едой, из них {coverage['confirmed_days']} отмечены полными."]
    kcal = metrics["calories"]["confirmed_average_kcal"]
    if kcal is not None:
        points.append(f"По дням, отмеченным полными: в среднем {kcal:.0f} ккал.")
    protein = metrics["protein"]["confirmed_average_g"]
    target = metrics["protein"]["target_g"]
    if protein is not None and target is not None:
        points.append(f"Белок по полным дням с данными: в среднем {protein:.0f} г при ориентире {target:.0f} г.")
    if delta is None and ema_rate is not None:
        points.append(f"Сглаженный темп за последние 14 дней: {ema_rate:+.2f} кг/неделю.")
    elif delta is None:
        points.append("Для сглаженного темпа нужны минимум четыре дня с замерами за две недели.")
    if delta is None:
        delta = ema_rate
    if len(points) < 2:
        points.append(f"В периоде {metrics['weight']['observed_days']} дней с измерениями веса.")
    return {"verdict": "insufficient_data" if delta is None else
            "progress" if delta <= -.2 else "regress" if delta >= .2 else "plateau",
            "summary_points": points, "action": "keep",
            "new_target_kcal": round(profile["target_kcal"]), "new_protein_g": round(profile["protein_g"]),
            "new_fat_g": round(profile["fat_g"]),
            "reasoning_short": ("Вес уже снижается, сохраняем текущий ориентир." if delta is not None and delta <= -.2
                                else "По этому отчёту текущий ориентир сохраняется.")}


def render_agent_report(report: dict, outcome: dict) -> str:
    from foodbot.presentation import readable_date
    labels = {"progress": "Вес снижается", "regress": "Вес растёт", "plateau": "Вес существенно не изменился",
              "insufficient_data": "Сравнение веса пока ограничено"}
    decision = outcome["decision"]
    rows = [row for row in report.get("days", []) if row.get("logged_kcal") is not None]
    def average(key):
        values = [row[key] for row in rows if row.get(key) is not None]
        return f"{mean(values):.0f}" if values else "—"
    def display(value, digits=0):
        return f"{value:.{digits}f}" if isinstance(value, (int, float)) else "—"
    activity = report.get("activity", {})
    trend = report.get("weight_trend", {})
    weight = report.get("metrics", {}).get("weight", {})
    week_delta = weight.get("week_over_week_kg")
    ema_rate = weight.get("ema_trend_kg_per_week")
    verdict = decision["verdict"]
    compared = ema_rate if ema_rate is not None else week_delta
    if compared is not None:
        verdict = "progress" if compared <= -.2 else "regress" if compared >= .2 else "plateau"
    total = report.get("total_days", len(report.get("days", [])))
    full = [row["logged_kcal"] for row in rows if row.get("complete")]
    manual = sum(row.get("complete") is True and row.get("complete_source") == "manual" for row in rows)
    title = "Отчёт недели" if report["period"] == "week" else "Отчёт месяца"
    start, end = (readable_date(date.fromisoformat(report[name]), weekday=False) for name in ("start", "end"))
    lines = [f"<b>{title} · {start} – {end}</b>", f"<b>{labels[verdict]}</b>", "",
             f"<b>Рацион</b> · {len(rows)} из {total} дней с записями"]
    if rows:
        lines.append(f"Среднее по записям: {average('logged_kcal')} ккал/день · "
                     f"Б {average('protein_g')} · Ж {average('fat_g')} · У {average('carbs_g')} г.")
        if full and len(full) != len(rows):
            lines.append(f"Только по полным дням: {mean(full):.0f} ккал/день.")
        lines.append(f"Полных дней: {len(full)}" + (f" (подтверждено вручную: {manual})." if manual else "."))
        if any(row.get(key) is None for row in rows for key in ("protein_g", "fat_g", "carbs_g")):
            lines.append("БЖУ усреднены по дням с известными значениями.")
    lines.append("")
    if week_delta is not None:
        lines.append(f"<b>Вес</b> · средние двух последних недель: {weight['previous_week_average_kg']:.2f} → "
                     f"{weight['latest_week_average_kg']:.2f} кг ({week_delta:+.2f} кг).")
    if ema_rate is not None:
        lines.append(f"Сглаженный темп за 14 дней: {ema_rate:+.2f} кг/неделю.")
    if report["period"] == "week" and (eta := weight.get("goal_eta")):
        lines.append(weight_goal_line(eta))
    if trend.get("delta_kg") is not None and (week_delta is None or report["period"] == "month"):
        lines.append(f"Сглаженный вес за период: {display(trend['start_ema'], 1)} → {display(trend['end_ema'], 1)} кг.")
    from foodbot.body_metrics import fat_summary
    notes = report.get("insights", {})
    signal = notes.get("weight")
    if notes.get("maintenance"):
        lines.append("Поддержание · без автоматического изменения нормы.")
    elif signal:
        lines.append(escape(signal["text"]))
    elif summary := fat_summary(trend.get("composition", {})):
        lines.append(summary)
    if activity.get("average_steps") is not None or activity.get("average_active_kcal") is not None:
        lines.append(f"<b>Активность</b> · {display(activity.get('average_steps'))} шагов · "
                     f"{display(activity.get('average_active_kcal'))} активных ккал/день с данными.")
    adaptive = report.get("adaptive_tdee")
    if adaptive:
        if adaptive["ready"]:
            low, high = adaptive["range_kcal"]
            lines.append(f"Оценка суточного расхода: ≈{adaptive['estimate_kcal']} ккал (диапазон {low}–{high}).")
        elif "incomplete_food_window" in adaptive["blockers"]:
            lines.append(f"Для оценки суточного расхода: {adaptive['confirmed_days']} из "
                         f"{adaptive['window_days']} дней отмечены полными.")
    lines.append("")
    lines.extend("• " + escape(point) for point in decision["summary_points"])
    calories = report.get("metrics", {}).get("calories", {})
    if surplus := calories.get("surplus_days"):
        days = ", ".join(f"{row['day'][8:]}.{row['day'][5:7]}" for row in surplus)
        lines.append(f"• Крупный перебор по дневнику: {days}, всего +{calories['surplus_kcal']} ккал за 14 дней.")
    lines.extend("• " + escape(point) for point in report.get("food_gaps", []))
    old, current = outcome["previous_profile"], outcome["profile"]
    if outcome["applied"]:
        lines.extend(["", f"<b>Норма на следующую неделю:</b> {old['target_kcal']:.0f} → <b>{current['target_kcal']:.0f} ккал</b> "
                      f"(Б {current['protein_g']:.0f} · Ж {current['fat_g']:.0f} · У {current['carbs_g']:.0f})"])
    else:
        lines.extend(["", f"<b>Текущая норма: {current['target_kcal']:.0f} ккал</b> "
                      f"(Б {current['protein_g']:.0f} · Ж {current['fat_g']:.0f} · У {current['carbs_g']:.0f})"])
    if outcome.get("blocked_reason") and decision["verdict"] != "insufficient_data" and report["period"] == "week":
        lines.append(escape(outcome["blocked_reason"]))
    reasoning = decision["reasoning_short"]
    if not outcome["applied"] and decision["action"] == "keep" and week_delta is not None and week_delta <= -.2:
        reasoning = "Средний вес снижается. Сохраняем текущий ориентир."
    lines.append("<i>" + escape(reasoning) + "</i>")
    return "\n".join(lines)
