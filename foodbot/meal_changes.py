from copy import deepcopy
from uuid import uuid4

from foodbot.core import calculate
from foodbot.llm import Action


def stage(service, action, prepared_changes, text, event_key, today):
    previous = deepcopy(service.store.get_state("pending"))
    children, targets = [], set()
    try:
        for index, prepared in enumerate(prepared_changes):
            child = prepared[0]
            if child.intent in {"correct_meal", "delete_meal", "move_meal"}:
                if child.target_entry_id in targets:
                    raise ValueError("Одна запись указана в нескольких изменениях. Объедини правки этой записи.")
                targets.add(child.target_entry_id)
            key = f"{event_key}:op:{index}"
            before = service.store.get_meal(child.target_entry_id) if child.target_entry_id else None
            service.store.set_state("pending", None)
            result = service._handle(child.description, key, today, require_food_confirmation=True,
                                     food_only=True, prepared=prepared)
            pending = deepcopy(service.store.get_state("pending"))
            if not result.get("draft") or not pending or pending.get("token") != result["draft"]:
                raise ValueError("Не удалось подготовить все изменения. Ни одно изменение не сохранено.")
            pending.update(event_key=key, day=pending.get("day", child.local_day(today)),
                           before=before, prompt=result["text"])
            children.append(pending)
            service.store.set_state("pending", previous)
    finally:
        service.store.set_state("pending", previous)
    pending = {"token": uuid4().hex[:12], "action": action.model_dump(exclude_none=True),
               "items": [], "changes": children, "text": text, "event_key": event_key,
               "day": today.isoformat(), "ready": all(child.get("ready") for child in children)}
    service.store.set_state("pending", pending)
    result = preview(pending)
    service.store.set_state("result:" + event_key, result)
    return result


def move_title(before, day):
    return f"Перенести: {before['description'][:80]} · {before['day']} → {day}"


def preview(pending):
    lines = ["Изменения рациона"]
    show_all_items = sum(len(child.get("items", [])) for child in pending["changes"]) <= 18
    for index, child in enumerate(pending["changes"], 1):
        action = child["action"]
        verb = {"correct_meal": "Исправить", "delete_meal": "Удалить"}.get(action["intent"], "Добавить")
        before = child.get("before")
        title = (before or {}).get("description") or action.get("description") or action.get("recipe_name") or "Приём пищи"
        if action["intent"] == "move_meal" and before:
            lines.append(f"\n{index}. {move_title(before, child['day'])}")
            lines.append(f"{calculate(before['items'])['kcal']:.0f} ккал сохраняются")
            continue
        lines.append(f"\n{index}. {verb}: {title[:80]} · {child['day']}")
        if not child.get("ready"):
            lines.append(child.get("prompt", "Уточни изменение.")[:200])
            continue
        items = child.get("items", [])
        if action["intent"] != "delete_meal":
            visible_items = items if show_all_items else items[:3]
            for item in visible_items:
                kcal = item["grams"] * item["per100"]["kcal"] / 100
                lines.append(f"• {item['name'][:50]} — {item['grams']:g} г · {kcal:.0f} ккал")
            if len(items) > len(visible_items):
                lines.append(f"Ещё ингредиентов: {len(items) - len(visible_items)}")
            total = calculate(items)
            old = f"{calculate(before['items'])['kcal']:.0f} → " if before else ""
            lines.append(f"Ккал: {old}{total['kcal']:.0f} · Б {total['protein']:.0f} · Ж {total['fat']:.0f} · У {total['carbs']:.0f}")
        elif before:
            lines.append(f"{calculate(before['items'])['kcal']:.0f} ккал → удалить")
    lines.append("\nВсе изменения сохранятся вместе после подтверждения." if pending["ready"]
                 else "\nНичего не записано. Уточни отмеченные изменения одним сообщением.")
    return {"text": "\n".join(lines), "draft": pending["token"], "ready": pending["ready"],
            "confirm_label": "Сохранить изменения", "can_half": False}


def commit(service, pending):
    for child in pending["changes"]:
        before = child.get("before")
        if before and service.store.get_meal(before["id"]) != before:
            raise ValueError("Запись уже изменилась после расчёта. Отмени черновик и отправь изменения заново.")
    start = service.store._db.execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()[0]
    meal_ids = []
    for child in pending["changes"]:
        result = service.execute(Action.model_validate(child["action"]), child.get("items", []),
                                 child["event_key"], child["day"], remembered_items=child.get("remembered_items"))
        if result.get("meal_id"):
            meal_ids.append(result["meal_id"])
    keys = [row[0] for row in service.store._db.execute(
        "SELECT event_key FROM events WHERE seq>? AND inverse IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM state WHERE key='event_group:' || events.event_key) ORDER BY seq", (start,))]
    service.store.group_meal_events(pending["event_key"] + ":group", keys)
    return {"text": "Изменения сохранены.", "quiet": True, "meal_ids": meal_ids, "view_day": pending["day"]}
