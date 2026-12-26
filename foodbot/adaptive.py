from __future__ import annotations

from datetime import date, timedelta
from math import ceil, floor, isfinite
from statistics import mean, median, pstdev

SOURCES = (
    "https://www.niddk.nih.gov/health-information/professionals/diabetes-discoveries-practice/nih-body-weight-planner",
    "https://www.niddk.nih.gov/-/media/Files/BWP/Hall_Lancet_Web_Appendix.pdf",
)
CAUTION = ("Приблизительная оценка по дневнику, не измерение обмена и не рекомендация новой цели. "
           "Вода, гликоген, состав тела и ошибки порций влияют на результат; 7700 ккал/кг — лишь допущение. "
           "Диапазон показывает чувствительность расчёта, а не статистический доверительный интервал.")


def _finite(value, name, *, positive=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise ValueError(f"{name}: нужно конечное число")
    if value < 0 or positive and value == 0:
        raise ValueError(f"{name}: недопустимое значение")
    return float(value)


def ema_weight_series(weights: list[dict], *, alpha: float = .25) -> list[dict]:
    alpha = _finite(alpha, "alpha", positive=True)
    if alpha > 1:
        raise ValueError("alpha должна быть не больше 1")
    grouped = {}
    for row in weights:
        stamp = date.fromisoformat(row["day"]).isoformat()
        grouped.setdefault(stamp, []).append(_finite(row["kg"], "Вес", positive=True))
    result = []
    previous_day, smoothed = None, None
    for stamp, values in sorted(grouped.items()):
        day, kg = date.fromisoformat(stamp), median(values)
        if smoothed is None:
            smoothed = kg
        else:
            effective_alpha = 1 - (1 - alpha) ** (day - previous_day).days
            smoothed += effective_alpha * (kg - smoothed)
        result.append({"day": stamp, "kg": kg, "ema_kg": smoothed})
        previous_day = day
    return result


def adaptive_tdee(history: list[dict], end: date, *, window_days: int = 28) -> dict:
    if isinstance(window_days, bool) or window_days not in (14, 28):
        raise ValueError("Для оценки нужен период 14 или 28 дней")
    if not isinstance(end, date):
        end = date.fromisoformat(end)
    start = end - timedelta(days=window_days - 1)
    rows = {}
    raw_weights = []
    for row in history:
        day = date.fromisoformat(row["day"])
        if day > end:
            continue
        if row.get("weight_kg") is not None:
            raw_weights.append({"day": day.isoformat(), "kg": row["weight_kg"]})
        if start <= day <= end:
            if day in rows:
                raise ValueError("Дубли дней в истории питания")
            rows[day] = row
    series = ema_weight_series(raw_weights)
    points = [point for point in series if start.isoformat() <= point["day"] <= end.isoformat()]
    full = [row for row in rows.values() if row.get("complete") is True and row.get("logged_kcal") is not None]
    calories = [_finite(row["logged_kcal"], "Калории") for row in full]
    blockers = []
    if len(full) != window_days:
        blockers.append("incomplete_food_window")
    minimum_weights = ceil(window_days * .65)
    if len(points) < minimum_weights:
        blockers.append("sparse_weights")
    if points:
        days = [date.fromisoformat(point["day"]) for point in points]
        if (days[0] - start).days > 2 or (end - days[-1]).days > 2:
            blockers.append("missing_endpoint_weights")
        if any((right - left).days > 3 for left, right in zip(days, days[1:])):
            blockers.append("weight_gaps")
        if any(abs(right["kg"] - left["kg"]) / left["kg"] > .02 * (date.fromisoformat(right["day"]) - date.fromisoformat(left["day"])).days
               for left, right in zip(points, points[1:])):
            blockers.append("abrupt_weight_change")
    if any(value < 800 or value > 6000 for value in calories):
        blockers.append("intake_outside_estimation_range")
    result = {"ready": False, "window_days": window_days, "start": start.isoformat(), "end": end.isoformat(),
              "confirmed_days": len(full), "weight_days": len(points), "estimate_kcal": None,
              "automatic_complete_days": sum(row.get("complete_source") == "automatic_threshold" for row in full),
              "range_kcal": None, "confidence": "insufficient", "blockers": blockers,
              "ema_latest_kg": points[-1]["ema_kg"] if points else None,
              "ema_trend_kg_per_week": None, "average_logged_kcal": mean(calories) if calories else None,
              "method": "diary_energy_balance_sensitivity", "caution": CAUTION, "sources": list(SOURCES),
              "assumptions": {"energy_density_kcal_per_kg": 7700, "density_sensitivity_range": [6000, 9500],
                              "intake_relative_sensitivity": .2, "validated_niddk_model": False}}
    if blockers:
        return result
    fitted = [point for point in points if date.fromisoformat(point["day"]) >= start + timedelta(days=3)]
    xs = [(date.fromisoformat(point["day"]) - start).days for point in fitted]
    ys = [point["ema_kg"] for point in fitted]
    center_x, center_y = mean(xs), mean(ys)
    slope = sum((x - center_x) * (y - center_y) for x, y in zip(xs, ys)) / sum((x - center_x) ** 2 for x in xs)
    result["ema_trend_kg_per_week"] = slope * 7
    if abs(slope * 7) / mean(point["kg"] for point in points) > .01:
        result["blockers"].append("rapid_weight_change")
        return result
    residual = pstdev(y - (center_y + slope * (x - center_x)) for x, y in zip(xs, ys))
    if residual > .6:
        result["blockers"].append("unstable_weight")
        return result
    average = mean(calories)
    estimated = average - 7700 * slope
    if not 1000 <= estimated <= 6000:
        result["blockers"].append("estimate_outside_plausible_range")
        return result
    quality = sum(row.get("estimated_kcal", 0) for row in full) / sum(calories)
    variation = .30 if quality > .5 else .20
    result["assumptions"]["intake_relative_sensitivity"] = variation
    result["estimated_share"] = round(100 * quality)
    uncertainty = max(.015, 2 * residual / max(1, xs[-1] - xs[0]))
    candidates = [intake - density * speed for intake in (average * (1 - variation), average * (1 + variation))
                  for density in (6000, 9500) for speed in (slope - uncertainty, slope + uncertainty)]
    result.update({"ready": True, "estimate_kcal": round(estimated / 50) * 50,
                   "range_kcal": [max(0, floor(min(candidates) / 100) * 100), ceil(max(candidates) / 100) * 100],
                   "confidence": "moderate" if window_days == 28 and quality <= .5 and not result["automatic_complete_days"] else "low"})
    return result
