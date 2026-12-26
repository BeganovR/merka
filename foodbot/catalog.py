from __future__ import annotations

from .core import calculate
from .product_memory import ProductMemory, _state


class PersonalFoods:
    def __init__(self, store):
        self.store = store
        self.products = ProductMemory(store)

    def list(self) -> list[dict]:
        recipes = [self._recipe_card(recipe) for recipe in self.store.recipes()]
        return [*self.products.export(), *(recipe for recipe in recipes if recipe)]

    def remember(self, items: list[dict]) -> None:
        if isinstance(items, list):
            with self.store.transaction():
                for item in items:
                    self.products.remember(item)

    def lookup(self, item: dict) -> dict | None:
        return self.lookup_recipe(item) or self.products.lookup_exact(item)

    def lookup_recipe(self, item: dict) -> dict | None:
        name = item.get("name")
        if (not isinstance(name, str) or not name.strip() or len(name.strip()) > 300
                or item.get("brand") or item.get("venue") or _state(item) not in {"", "cooked"}):
            return None
        return self._recipe_card(self.store.get_recipe(name.strip()))

    @staticmethod
    def _recipe_card(recipe: dict | None) -> dict | None:
        if not recipe or not recipe["items"]:
            return None
        items = recipe["items"]
        amount = recipe["yield_g"]
        if amount is None:
            if len(items) != 1 or items[0]["source"] != "recipe":
                return None
            amount = items[0]["grams"]
        totals = calculate(items)
        return {"name": recipe["name"], "source": "recipe", "source_ref": "Сохранённый домашний рецепт",
                "recipe_id": recipe["id"], "yield_g": recipe["yield_g"], "state": "cooked", "grams": 100.0,
                "per100": {k: totals[k] * 100 / amount for k in ("kcal", "protein", "fat", "carbs")}}
