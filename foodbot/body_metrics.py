from __future__ import annotations

import re
from datetime import date, timedelta
from statistics import median

CLOUD_KEYS = {
    "bmi": "bmi",
    "bmr": "bmr",
    "bwp": "waterPercent",
    "bwm": "waterMass",
    "bfm": "fatMass",
    "bmc": "boneMinerals",
    "ffm": "fatFree",
    "smm": "skeletal",
    "heartRate": "heartRate",
    "bodyRes": "impedance",
    "ma": "metabolicAge",
    "vfl": "visceralFat",
    "pp": "proteinPercent",
    "pm": "proteinMass",
}
FIELDS = {
    "waterMass": ("Вода", " кг", 1, 350),
    "fatMass": ("Жировая масса", " кг", 0.1, 400),
    "fatFree": ("Безжировая масса", " кг", 1, 400),
    "skeletal": ("Скелетные мышцы", " кг", 1, 250),
    "boneMinerals": ("Минеральная масса костей", " кг", 0.1, 20),
    "heartRate": ("Пульс при взвешивании", " уд/мин", 25, 240),
    "proteinPercent": ("Белок в составе тела", "%", 0.1, 50),
    "proteinMass": ("Белок в составе тела", " кг", 0.1, 100),
    "impedance": ("Импеданс", " Ом", 10, 3000),
    "waterPercent": ("Вода", "%", 1, 100),
    "muscleMass": ("Мышечная масса", " кг", 1, 300),
    "boneMass": ("Костная масса", " кг", 0.1, 20),
    "visceralFat": ("Висцеральный жир", " ур.", 1, 100),
    "bmi": ("ИМТ", "", 5, 150),
    "bmr": ("Базовый обмен", " ккал/сут", 200, 8000),
    "metabolicAge": ("Метаболический возраст", " г.", 1, 150),
    "physiqueRating": ("Тип телосложения", " (код)", 1, 20),
}
TAPE = {
    "талия": (35, 250),
    "бёдра": (40, 260),
    "грудь": (40, 240),
    "шея": (20, 85),
    "бедро": (20, 130),
    "плечо": (12, 95),
}
GUIDE = (
    "Еженедельные замеры\nУтром после туалета, до еды. Весы — на твёрдый пол, встань босиком "
    "на электроды и стой до конца измерения.\n"
    "Лента горизонтально, без натяжения. Стой прямо, живот не втягивай. "
    "Талия — на середине между нижним ребром и верхом тазовой кости после обычного выдоха. "
    "Бёдра — по самой широкой части ягодиц. Грудь — по выступающим точкам. "
    "Шея — чуть ниже гортани, плечо — посередине между плечевым суставом и локтем на расслабленной руке, "
    "бедро — посередине между паховой складкой и коленом. Всегда измеряй одну сторону. "
    "Замерь дважды в тех же местах.\n"
    "Можно сказать: «Талия 83,5, бёдра 98, грудь 101». Достаточно одной талии. "
    "Чтобы выключить: «Отключи напоминания о замерах»."
)
HISTORY = "tape:v1"
_NAMES = {
    "талия": "талия",
    "талию": "талия",
    "бедра": "бёдра",
    "грудь": "грудь",
    "шея": "шея",
    "бедро": "бедро",
    "плечо": "плечо",
    "бицепс": "плечо",
}
_VALUE = re.compile(
    r"(" + "|".join(_NAMES) + r")\s*[:—-]?\s*(\d{2,3}(?:[.,]\d{1,2})?)\s*(?:см|сантиметр(?:ов|а)?)?\b"
)


def clean_metrics(row):
    return {
        k: row[k]
        for k, (_, _, lo, hi) in FIELDS.items()
        if type(row.get(k)) in (int, float) and lo <= row[k] <= hi
    }


def cloud_metrics(data):
    values = {}
    for key, field in CLOUD_KEYS.items():
        value = data.get(key)
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,5}(?:[.][0-9]{1,5})?", value):
            value = float(value)
        values[field] = value
    return clean_metrics(values)


def readings(store, row):
    key = str(row["id"])
    original = store.get_state("cloud_metrics:" + key, {})
    bridge = store.get_state("scale_metrics:" + key, {})
    return clean_metrics(original or bridge), bool(original)


def reminder_due(store, now):
    if not 9 <= now.hour < 12 or not store.get_state("tape:enabled", True):
        return False
    last = max([*store.get_state(HISTORY, {}), store.get_state("tape:reminded", "2000-01-01")])
    return (now.date() - date.fromisoformat(last)).days >= 7


def _tape_report(store, end):
    history = store.get_state(HISTORY, {})
    rows = sorted((day, v) for day, v in history.items() if day <= end.isoformat())
    if not rows or (end - date.fromisoformat(rows[-1][0])).days > 35:
        return []
    day, latest = rows[-1]
    lines = [f"Обхваты · {day}"]
    for key, value in latest.items():
        prior = [
            (d, v[key])
            for d, v in rows[:-1]
            if key in v and 5 <= (date.fromisoformat(day) - date.fromisoformat(d)).days <= 35
        ]
        text = f"{key.capitalize()}: {value:g} см"
        if prior:
            prev, old = prior[-1]
            text += f" ({value - old:+.1f} см с {prev})"
        lines.append(text)
    if len(rows) == 1:
        lines.append("Это исходный замер. Для динамики повтори через неделю.")
    elif "талия" in latest:
        baseline = [
            (d, v["талия"])
            for d, v in rows
            if "талия" in v and 19 <= (date.fromisoformat(day) - date.fromisoformat(d)).days <= 35
        ]
        if baseline:
            prev, old = baseline[0]
            delta = latest["талия"] - old
            lines.append(
                f"Талия с {prev}: {delta:+.1f} см. "
                + (
                    "Изменение небольшое."
                    if abs(delta) < 1
                    else "Проверь, сохранится ли направление при следующем замере."
                )
            )
    return lines


def scale_context(store, rows, start, end, previous_start, previous_end):
    floor = store.get_state("analytics:start_day", "0001-01-01")
    daily = {}
    for row in rows:
        day = row["day"]
        if row.get("source") != "xiaomi_s400" or day < floor:
            continue
        if str(start) <= day <= str(end):
            index = 1
        elif str(previous_start) <= day <= str(previous_end):
            index = 0
        else:
            continue
        fields, original = readings(store, row)
        source = "Xiaomi Home" if original else "Bluetooth"
        if original and "heartRate" not in fields:
            pulse = clean_metrics(store.get_state(f"scale_metrics:{row['id']}", {})).get("heartRate")
            if pulse is not None:
                daily.setdefault(("Bluetooth", "heartRate"), [{}, {}])[index].setdefault(day, []).append(pulse)
        if original and 0 < fields.get("skeletal", 0) < row["kg"]:
            fields["skeletal_pct"] = 100 * fields["skeletal"] / row["kg"]
        for name, value in fields.items():
            buckets = daily.setdefault((source, name), [{}, {}])
            buckets[index].setdefault(day, []).append(value)
    result = {}
    for (source, name), buckets in daily.items():
        if not buckets[1]:
            continue
        label, unit = ("Скелетные мышцы", "%") if name == "skeletal_pct" else FIELDS[name][:2]
        if name == "physiqueRating":
            result.setdefault(source, {})[label] = {"last_code": buckets[1][max(buckets[1])][-1]}
            continue
        series = [[median(values) for values in bucket.values()] for bucket in buckets]
        row = {"unit": unit.strip(), "current": round(median(series[1]), 2), "days": len(series[1])}
        if min(map(len, series)) >= 3:
            row.update(previous=round(median(series[0]), 2), previous_days=len(series[0]))
        result.setdefault(source, {})[label + " " + row["unit"]] = row
    return result


def composition_trend(store, end, rows):
    start = max(str(end - timedelta(days=13)), store.get_state("analytics:start_day", "0001-01-01"))
    daily = {}
    for row in rows:
        day = row["day"]
        if not start <= day <= str(end) or row.get("body_fat_pct") is None:
            continue
        source = row.get("source", "manual")
        if source == "xiaomi_s400":
            external = row.get("external_id") or ""
            if store.get_state(f"cloud_fat:{row['id']}") or external.startswith("xiaomi-cloud:"):
                source = "Xiaomi Home"
            elif external.startswith("xiaomi-ble:"):
                source = "Bluetooth"
        daily.setdefault(source, {}).setdefault(day, []).append(row["body_fat_pct"])
    result = {}
    cutoff = str(end - timedelta(days=6))
    for source in sorted(daily, key=lambda s: (s != "Xiaomi Home", s != "Bluetooth", s)):
        days = daily[source]
        previous = [median(v) for d, v in days.items() if d < cutoff]
        current = [median(v) for d, v in days.items() if d >= cutoff]
        if not current:
            continue
        latest = max(days)
        if "latest" not in result or latest > result["latest"]["day"]:
            result["latest"] = {"source": source, "day": latest, "pct": median(days[latest])}
        if min(len(previous), len(current)) >= 3 and "fat" not in result:
            result["fat"] = {
                "source": source,
                "previous_pct": median(previous),
                "current_pct": median(current),
                "previous_days": len(previous),
                "current_days": len(current),
            }
    waist = sorted(
        (d, v["талия"])
        for d, v in store.get_state(HISTORY, {}).items()
        if "талия" in v and str(end - timedelta(days=35)) <= d <= str(end)
    )
    if waist and waist[-1][0] >= str(end - timedelta(days=7)):
        day, cm = waist[-1]
        result["waist"] = {"day": day, "cm": cm}
        for prior, old in waist:
            if 14 <= (date.fromisoformat(day) - date.fromisoformat(prior)).days <= 35:
                result["waist"].update(previous_day=prior, previous_cm=old, change_cm=round(cm - old, 1))
                break
    return result


def fat_summary(trend):
    fat = trend.get("fat")
    row = fat or trend.get("latest")
    if not row:
        return ""
    source = row["source"] if row["source"] in ("Xiaomi Home", "Bluetooth") else "дневник"
    if fat:
        return (
            f"Жир · {source}, оценка по неделям: {fat['previous_pct']:.1f}% → {fat['current_pct']:.1f}% "
            f"(дней: {fat['previous_days']} и {fat['current_days']}). Вода влияет на оценку."
        )
    return f"Жир · {source}, {row['day']}: ≈{row['pct']:.1f}%. Для сравнения пока мало сопоставимых дней."


def body_report(store, end, *, weekly=False):
    lines = _tape_report(store, end)
    if weekly:
        return "\n".join(lines)
    start = end - timedelta(days=34)
    rows = [
        r
        for r in store.weights(limit=365)
        if start.isoformat() <= r["day"] <= end.isoformat() and r["source"] == "xiaomi_s400"
    ]
    if rows:
        window = end - timedelta(days=6)
        earlier = window - timedelta(days=7)
        older = [
            r
            for r in store.weights(limit=365)
            if earlier.isoformat() <= r["day"] < window.isoformat() and r["source"] == "xiaomi_s400"
        ]
        latest = rows[0]
        lines.append(f"Весы · {latest['day']} · {latest['kg']:g} кг")
        groups = [older, [r for r in rows if r["day"] >= window.isoformat()]]
        weights = []
        for group in groups:
            by_day = {}
            for row in group:
                by_day.setdefault(row["day"], []).append(row["kg"])
            weights.append([median(v) for v in by_day.values()])
        if min(map(len, weights)) >= 3:
            prev, curr = map(median, weights)
            lines.append(f"Медиана веса за 7 дней: {curr:g} кг ({curr - prev:+.2f} кг к предыдущим 7 дням)")
        if summary := fat_summary(composition_trend(store, end, rows)):
            lines.append(summary)
        elif latest.get("body_fat_pct") is not None:
            lines.append(f"Жир на дату замера: ≈{latest['body_fat_pct']:g}%")

        values, original = readings(store, latest)
        if values:
            lines.append("Xiaomi Home" if original else "Bluetooth · расчёт моста")

        for k, (title, unit, _, _) in FIELDS.items():
            if k in values:
                lines.append(f"{title}: {values[k]:g}{unit}")
        if values or latest.get("body_fat_pct") is not None:
            lines.append(
                "Состав тела — расчётная оценка. Вода влияет на результат; по одному замеру нельзя судить о потере жира или мышц."
            )
    return "\n".join(lines)


def tape_request(text):
    phrase = text.lower().replace("ё", "е").strip(" .!?\n")
    if phrase in ("как сделать замеры", "как измерить талию", "как делать замеры", "как измерить обхваты"):
        return "guide", None
    if phrase in (
        "мои замеры",
        "замеры",
        "замеры тела",
        "динамика замеров",
        "состав тела",
        "покажи замеры",
        "показатели весов",
    ):
        return "show", None
    if phrase in ("включи напоминания о замерах", "отключи напоминания о замерах"):
        return "switch", phrase.startswith("включи")
    phrase = re.sub(r"^(?:запиши |мои )?(?:замеры(?: тела)?[ :,.]+)?", "", phrase)
    if not re.match(r"(?:" + "|".join(_NAMES) + r")\s*[:—-]?\s*\d", phrase):
        return None
    values = {}
    while phrase:
        match = _VALUE.match(phrase)
        if not match:
            return "invalid", None
        key, value = _NAMES[match[1]], float(match[2].replace(",", "."))
        low, high = TAPE[key]
        if key in values or not low <= value <= high:
            return "invalid", None
        values[key] = value
        phrase = phrase[match.end() :].lstrip(" ,;.\n").removeprefix("и ")
    return "save", values


def apply_request(store, today, request):
    mode, value = request
    if mode == "guide":
        return GUIDE
    if mode == "switch":
        store.set_state("tape:enabled", value)
        return "Напоминания о замерах " + ("включены." if value else "отключены.")
    if mode == "invalid":
        return "Ничего не сохранил. Проверь обхваты в сантиметрах, например «Талия 83,5, бёдра 98»."
    if mode == "show":
        return body_report(store, today) or GUIDE
    history = store.get_state(HISTORY, {})
    history.setdefault(today.isoformat(), {}).update(value)
    store.set_state(HISTORY, history)
    return "Записал замеры.\n" + body_report(store, today)
