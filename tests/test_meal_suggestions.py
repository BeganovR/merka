import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from foodbot.core import calculate
from foodbot.meal_suggestions import get_meal_suggestions
from foodbot.product_memory import ProductMemory
from foodbot.storage import Store

DAY = date(2026, 11, 16)
FOOD = {"name": "Творог <домашний>", "grams": 100, "source": "estimate",
        "per100": {"kcal": 100, "protein": 15, "fat": 2, "carbs": 5.5}}


@pytest.fixture
def store():
    instance = Store(":memory:")
    yield instance
    instance.close()


def interpreter(raw=None, error=None):
    model = AsyncMock()
    model._generate = AsyncMock(return_value=raw, side_effect=error)
    return model


async def test_suggestions_use_sql_and_recalculate_totals_without_logging_food(store):
    store.add_meal("meal", DAY.isoformat(), "Творог", [FOOD])
    store.save_memory_fact("preference", "Люблю творог")
    model = interpreter({"options": [
        {"title": "Творог", "items": [{"food_id": "0", "grams": 200}]},
        {"title": "Творог и курица", "items": [{"food_id": "0", "grams": 100},
                                                {"food_id": "1", "grams": 100}]}]})
    before = store.meals(DAY.isoformat())
    result = await get_meal_suggestions(store, model, DAY)
    assert result["status"] == "ai"
    assert len(result["options"]) == 2
    assert result["options"][0]["totals"]["protein"] > result["options"][1]["totals"]["protein"]
    assert result["options"][1]["totals"]["kcal"] == 200
    assert all(option["totals"] == calculate(option["items"]) for option in result["options"])
    assert "&lt;домашний&gt;" in result["text"]
    assert store.meals(DAY.isoformat()) == before
    payload = json.loads(model._generate.call_args.args[0][0]["text"])
    assert payload["remaining"]["kcal"] == 1900
    assert payload["memory_facts"][0]["value"] == "Люблю творог"
    assert model._generate.call_args.kwargs["search"] is False
    assert await get_meal_suggestions(store, model, DAY) == result
    model._generate.assert_awaited_once()


async def test_new_food_invalidates_cached_suggestions_and_records_revision(store):
    model = interpreter(error=RuntimeError("offline"))
    first = await get_meal_suggestions(store, model, DAY)
    store.add_meal("meal", DAY.isoformat(), "Творог", [FOOD])
    second = await get_meal_suggestions(store, model, DAY)
    assert first["fingerprint"] != second["fingerprint"]
    assert second["revision"] == 2
    assert second["revisions"][0]["fingerprint"] == first["fingerprint"]
    assert store.get_state("meal_suggestions:" + DAY.isoformat()) == second


async def test_fallback_is_useful_with_no_history_and_is_backed_off(store, monkeypatch):
    now = datetime(2026, 11, 16, 18, tzinfo=timezone.utc)
    monkeypatch.setattr("foodbot.meal_suggestions._now", lambda: now)
    model = interpreter(error=RuntimeError("offline"))
    result = await get_meal_suggestions(store, model, DAY)
    assert result["status"] == "fallback"
    assert len(result["options"]) == 3
    assert "ориентировочные" in result["text"]
    assert "ничего не записано" in result["text"]
    assert all(item["source"] == "estimate" for option in result["options"] for item in option["items"])
    for option in result["options"]:
        assert option["totals"]["kcal"] <= result["remaining"]["kcal"]
        assert option["totals"]["fat"] <= result["remaining"]["fat"] + .5
    await get_meal_suggestions(store, model, DAY)
    model._generate.assert_awaited_once()
    now += timedelta(hours=2)
    await get_meal_suggestions(store, model, DAY)
    assert model._generate.await_count == 2


@pytest.mark.parametrize("grams", [1950, 2300])
async def test_no_forced_food_after_calories_exhausted(store, grams):
    store.add_meal("meal", DAY.isoformat(), "Творог", [{**FOOD, "grams": grams}])
    model = interpreter()
    result = await get_meal_suggestions(store, model, DAY)
    assert result["status"] == "no_need"
    assert not result["options"]
    assert "Добор любой ценой не нужен" in result["text"]
    model._generate.assert_not_awaited()


@pytest.mark.parametrize("bad", [float("inf"), 0, -1, 10000])
async def test_invalid_model_portions_fall_back_to_valid_food(store, bad):
    model = interpreter({"options": [{"title": "Порция", "items": [{"food_id": "0", "grams": bad}]}]})
    result = await get_meal_suggestions(store, model, DAY)
    assert result["status"] == "fallback"
    assert result["options"]
    assert all(0 < item["grams"] <= 500 for option in result["options"] for item in option["items"])


async def test_fallback_honours_explicit_vegetarian_preference(store):
    store.save_memory_fact("diet", "Я вегетарианец, не ем мясо")
    result = await get_meal_suggestions(store, interpreter(error=RuntimeError()), DAY)
    assert result["options"]
    assert all("курин" not in item["name"].casefold() for option in result["options"] for item in option["items"])


async def test_in_flight_food_change_does_not_save_stale_advice(store):
    async def changed(*args, **kwargs):
        store.add_meal("late", DAY.isoformat(), "Творог", [FOOD])
        return {"options": []}
    model = interpreter(error=changed)
    result = await get_meal_suggestions(store, model, DAY)
    assert result["status"] == "stale"
    assert store.get_state("meal_suggestions:" + DAY.isoformat()) is None


@pytest.mark.parametrize("restriction", ["Аллергия на молоко", "Я веган"])
async def test_fallback_does_not_guess_food_with_unhandled_restriction(store, restriction):
    store.save_memory_fact("diet", restriction)
    result = await get_meal_suggestions(store, interpreter(error=RuntimeError()), DAY)
    assert not result["options"]


async def test_protein_suggestions_use_saved_labels_and_exclude_disliked_products(store):
    products = ProductMemory(store)
    for name, protein in (("Индейка запечённая", 35), ("Кальмар отварной", 40)):
        assert products.remember({
            "name": name, "brand": "Пример", "source": "label", "user_label": True, "grams": 100,
            "per100": {"kcal": protein * 4, "protein": protein, "fat": 0, "carbs": 0},
        })
    store.save_memory_fact("protein_preference", "Не люблю кальмаров, но люблю индейку")
    model = interpreter(error=RuntimeError("offline"))
    result = await get_meal_suggestions(store, model, DAY)
    context = json.loads(model._generate.call_args.args[0][0]["text"])
    assert context["candidates"][0]["name"] == "Индейка запечённая"
    assert all("Кальмар" not in candidate["name"] for candidate in context["candidates"])
    assert result["options"][0]["totals"]["protein"] >= 85
    assert "Индейка запечённая" in result["text"]
    assert "Кальмар" not in result["text"]
    assert store.meals(DAY.isoformat()) == []


async def test_protein_density_can_qualify_a_drink_with_less_than_ten_grams_per_100_ml(store):
    products = ProductMemory(store)
    assert products.remember({
        "name": "Напиток белковый", "brand": "Пример", "source": "label", "user_label": True,
        "grams": 100, "volume_ml": 100, "nutrition_evidence": {"nutrition_basis": "per100ml"},
        "per100": {"kcal": 40, "protein": 9, "fat": 0, "carbs": 1},
    })
    model = interpreter({"options": [
        {"title": "Напиток", "items": [{"food_id": "0", "grams": 250}]},
        {"title": "Курица", "items": [{"food_id": "1", "grams": 100}]},
    ]})
    result = await get_meal_suggestions(store, model, DAY)
    drink = next(option for option in result["options"] if option["title"] == "Напиток")
    assert drink["totals"]["kcal"] == 100
    assert drink["totals"]["protein"] == 22.5
    assert "Напиток белковый 250 мл" in result["text"]
