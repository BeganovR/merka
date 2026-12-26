import copy
import math
import unittest

from foodbot.core import calculate, portion, validate_item, validate_items


def food(grams=100, **changes):
    item = {
        "name": "Творог 5%", "grams": grams,
        "per100": {"kcal": 121, "protein": 17, "fat": 5, "carbs": 1.8},
        "source": "label", "source_ref": "Этикетка пользователя", "assumptions": [],
    }
    item.update(changes)
    return item


class CoreTests(unittest.TestCase):
    def test_totals_are_calculated_from_snapshot(self):
        result = calculate([food(200), food(50)])
        self.assertEqual(result, {
            "kcal": 302.5, "protein": 42.5, "fat": 12.5,
            "carbs": 4.5, "kcal_min": 302.5, "kcal_max": 302.5,
        })

    def test_empty_day_is_zero_without_synthesizing_a_meal(self):
        self.assertEqual(set(calculate([]).values()), {0})
        with self.assertRaises(ValueError):
            validate_items([])

    def test_fraction_scales_eaten_pieces_and_preserves_unit_size(self):
        one = {"grams": 60, "source_url": "https://food.example/bun"}
        item, = portion([food(180, unit_count=3, unit_weight_evidence=one)], fraction=0.5)
        self.assertEqual((item["grams"], item["unit_count"], item["unit_weight_evidence"]), (90, 1.5, one))

    def test_missing_nutrients_are_rejected(self):
        for name in ("kcal", "protein", "fat", "carbs"):
            with self.subTest(name=name):
                item = food()
                del item["per100"][name]
                with self.assertRaises(ValueError):
                    validate_item(item)

    def test_nonfinite_and_nonnumeric_values_are_rejected(self):
        for value in (None, True, "100", math.nan, math.inf, -math.inf, -1):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    validate_item(food(grams=value))
                item = food()
                item["per100"]["kcal"] = value
                with self.assertRaises(ValueError):
                    validate_item(item)

    def test_zero_portion_is_rejected_but_small_positive_mass_is_valid(self):
        with self.assertRaises(ValueError):
            validate_item(food(0))
        self.assertEqual(validate_item(food(0.0000001))["grams"], 0.0000001)

    def test_macro_mass_and_energy_limits(self):
        for values in (
            {"kcal": 200, "protein": 40, "fat": 40, "carbs": 40},
            {"kcal": 1001, "protein": 0, "fat": 0, "carbs": 0},
            {"kcal": 20, "protein": -1, "fat": 0, "carbs": 1},
        ):
            with self.subTest(values=values), self.assertRaises(ValueError):
                validate_item(food(per100=values))

    def test_alcohol_and_water_do_not_require_four_nine_energy_equality(self):
        alcohol = food(per100={"kcal": 224, "protein": 0, "fat": 0, "carbs": 0}, alcohol_g_per100=32)
        water = food(per100={"kcal": 0, "protein": 0, "fat": 0, "carbs": 0})
        self.assertEqual(calculate([alcohol, water])["kcal"], 224)

    def test_uncertainty_follows_explicit_mass_bounds(self):
        result = calculate([food(200, grams_min=150, grams_max=250)])
        self.assertEqual(result["kcal"], 242)
        self.assertEqual(result["kcal_min"], 181.5)
        self.assertEqual(result["kcal_max"], 302.5)

    def test_invalid_mass_bounds(self):
        for changes in ({"grams_min": 101}, {"grams_max": 99}, {"grams_min": -1}, {"grams_max": None, "grams_min": 101}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_item(food(**changes))

    def test_canonicalization_does_not_mutate_original(self):
        item = food(name="  Творог  ")
        before = copy.deepcopy(item)
        result = validate_item(item)
        result["per100"]["fat"] = 10
        result["assumptions"].append("Изменение")
        self.assertEqual(item, before)
        self.assertEqual(result["name"], "Творог")

    def test_source_and_assumptions_are_validated(self):
        for changes in (
            {"source": "usda"}, {"source": []}, {"source_ref": None},
            {"assumptions": "примерно"}, {"assumptions": [None]}, {"name": " "},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                validate_item(food(**changes))

    def test_one_third_recipe_uses_exact_ingredient_ratio(self):
        ingredients = [food(300), food(150)]
        third = portion(ingredients, fraction=1 / 3)
        self.assertEqual([x["grams"] for x in third], [100, 50])
        self.assertEqual(calculate(third)["kcal"], 181.5)
        self.assertEqual([x["grams"] for x in ingredients], [300, 150])

    def test_portion_in_grams_uses_cooked_yield(self):
        ingredients = [food(1000)]
        result = portion(ingredients, portion_g=140, yield_g=700)
        self.assertEqual(result[0]["grams"], 200)
        self.assertEqual(calculate(result)["kcal"], 242)

    def test_fraction_scales_explicit_uncertainty_bounds(self):
        result = portion([food(200, grams_min=100, grams_max=300)], fraction=0.5)
        self.assertEqual((result[0]["grams_min"], result[0]["grams"], result[0]["grams_max"]), (50, 100, 150))

    def test_invalid_portion_modes(self):
        cases = (
            {}, {"fraction": 0}, {"fraction": -1}, {"fraction": 1.01},
            {"fraction": True}, {"fraction": 0.5, "portion_g": 100},
            {"portion_g": 100}, {"portion_g": 100, "yield_g": 0},
            {"portion_g": 101, "yield_g": 100}, {"portion_g": math.nan, "yield_g": 100},
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                portion([food()], **kwargs)

    def test_day_can_aggregate_more_than_one_recipe_limit(self):
        self.assertEqual(calculate([food(1)] * 200)["kcal"], 242)
        with self.assertRaises(ValueError):
            validate_items([food()] * 151)


if __name__ == "__main__":
    unittest.main()
