import json
import math
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from unittest.mock import patch

from foodbot.core import portion
from foodbot.storage import Store


def food(grams=100):
    return {
        "name": "Творог", "grams": grams,
        "per100": {"kcal": 121, "protein": 17, "fat": 5, "carbs": 1.8},
        "source": "label", "source_ref": "Этикетка пользователя", "assumptions": [],
    }


class StorageTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(tempfile.gettempdir()) / "codex-foodbot" / "scratchpad"
        scratch.mkdir(parents=True, exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(dir=scratch)
        self.path = Path(self.directory.name) / "nutrition.sqlite3"
        self.store = Store(self.path)

    def tearDown(self):
        self.store.close()
        self.directory.cleanup()

    def meal(self, event="meal", grams=100):
        return self.store.add_meal(event, "2026-11-12", "Завтрак", [food(grams)])

    def test_default_profile_and_private_database(self):
        self.assertEqual(self.store.profile()["target_kcal"], 2000)

    def test_meal_examples_match_old_unicode_names_and_use_latest_revision(self):
        meal = self.store.add_meal("old-pastry", "2026-09-05", "Улитка", [{**food(), "name": "УЛИТКА с мясом"}])
        for index in range(26):
            self.meal(f"recent-{index}")
        self.store.revise_meal(meal["id"], "fixed-pastry", [{**food(160), "name": "УЛИТКА с мясом"}])
        deleted = self.store.add_meal("deleted", "2026-11-13", "Улитка", [{**food(90), "name": "Улитка с сыром"}])
        self.store.delete_meal(deleted["id"], "delete")
        example, = self.store.meal_examples("Съел улитку 100 граммов", date(2026, 12, 6))
        self.assertEqual(example["meal_id"], meal["id"])
        self.assertEqual(example["grams"], 160)
        self.assertEqual(example["source"], "label")
        self.assertEqual(self.store.profile()["timezone"], "Europe/Moscow")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        for suffix in ("-wal", "-shm"):
            self.assertEqual(Path(str(self.path) + suffix).stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store._db.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_add_meal_and_remaining(self):
        entry = self.meal(grams=200)
        day = self.store.day_summary("2026-11-12")
        self.assertEqual(entry["totals"]["kcal"], 242)
        self.assertEqual(day["totals"]["protein"], 34)
        self.assertEqual(day["remaining"]["kcal"], 1758)
        self.assertFalse(day["complete"])

    def test_event_repeat_returns_original_snapshot(self):
        first = self.meal()
        self.assertEqual(self.meal(grams=200), first)
        self.assertEqual(len(self.store.meals("2026-11-12")), 1)
        self.assertEqual(self.store.add_meal("meal", "invalid", None, None), first)

    def test_event_key_cannot_change_operation(self):
        self.meal()
        with self.assertRaises(ValueError):
            self.store.add_weight("meal", "2026-11-12", 84)

    def test_revision_changes_existing_entry_and_keeps_history(self):
        entry = self.meal(grams=200)
        revised = self.store.revise_meal(entry["id"], "edit", [food(150)])
        self.assertEqual(revised["id"], entry["id"])
        self.assertEqual(self.store.day_summary("2026-11-12")["totals"]["kcal"], 181.5)
        history = self.store.export_data()["meal_revisions"]
        self.assertEqual(len(history), 2)
        self.assertEqual(history[-1]["before"]["items"][0]["grams"], 200)

    def test_revision_replay_after_delete_returns_original_result(self):
        entry = self.meal()
        revised = self.store.revise_meal(entry["id"], "edit", [food(150)])
        self.store.delete_meal(entry["id"], "delete")
        replay = self.store.revise_meal(entry["id"], "edit", None)
        self.assertEqual(replay, revised)
        self.assertEqual(self.store.meals("2026-11-12"), [])
        with self.assertRaises(ValueError):
            self.store.revise_meal(entry["id"], "new-edit", [food(200)])

    def test_deleted_meal_is_hidden_without_erasing_data(self):
        entry = self.meal()
        first = self.store.delete_meal(entry["id"], "delete")
        self.assertTrue(first["deleted"])
        self.assertEqual(self.store.delete_meal(entry["id"], "delete"), first)
        self.assertEqual(self.store.delete_meal(entry["id"], "another-delete"), first)
        self.assertEqual(self.store.day_summary("2026-11-12")["totals"]["kcal"], 0)
        self.assertEqual(self.store.get_meal(entry["id"])["items"][0]["grams"], 100)

    def test_invalid_revision_leaves_original_and_event_key_reusable(self):
        entry = self.meal()
        with self.assertRaises(ValueError):
            self.store.revise_meal(entry["id"], "edit", [food(-1)])
        self.assertEqual(self.store.get_meal(entry["id"]), entry)
        self.store.revise_meal(entry["id"], "edit", [food(200)])
        self.assertEqual(self.store.get_meal(entry["id"])["totals"]["kcal"], 242)

    def test_failure_after_insert_rolls_back_both_meal_and_event(self):
        with patch.object(self.store, "_revision", side_effect=RuntimeError("simulated failure")):
            with self.assertRaises(RuntimeError):
                self.meal()
        self.assertEqual(self.store.meals("2026-11-12"), [])
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        self.meal()
        self.assertEqual(len(self.store.meals("2026-11-12")), 1)

    def test_recipe_versions_do_not_change_previous_meals(self):
        first = self.store.save_recipe("recipe1", "Запеканка", [food(1000)], yield_g=800)
        self.store.add_meal("portion", "2026-11-12", "Запеканка", portion(first["items"], fraction=0.2), first["id"])
        second = self.store.save_recipe("recipe2", "запеканка", [food(2000)], yield_g=1600)
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual(self.store.get_recipe("ЗАПЕКАНКА")["id"], second["id"])
        self.assertEqual(len(self.store.recipes()), 1)
        self.assertEqual(self.store.get_recipe(first["id"])["totals"]["kcal"], 1210)
        self.assertEqual(self.store.day_summary("2026-11-12")["totals"]["kcal"], 242)

    def test_recipe_replay_and_missing_foreign_key(self):
        first = self.store.save_recipe("r", "Блюдо", [food()], yield_g=80)
        self.assertEqual(self.store.save_recipe("r", None, None), first)
        with self.assertRaises(ValueError):
            self.store.add_meal("bad", "2026-11-12", "Нет", [food()], recipe_id=999)
        self.assertEqual(self.store.recent_meals(), [])

    def test_weight_event_is_idempotent_and_same_day_measurements_are_preserved(self):
        first = self.store.add_weight("scale:1", "2026-11-12", 84.1, 20, "xiaomi-s400")
        self.assertEqual(self.store.add_weight("scale:1", "invalid", None), first)
        self.store.add_weight("scale:2", "2026-11-12", 84.2, 20.1, "xiaomi-s400")
        self.assertEqual(len(self.store.weights()), 2)
        self.assertEqual(self.store.weights()[0]["kg"], 84.2)

    def test_invalid_weights_do_not_write(self):
        for kg, fat in ((math.nan, None), (0, None), (84, 100), (True, 20), (84, math.inf)):
            with self.subTest(kg=kg, fat=fat), self.assertRaises(ValueError):
                self.store.add_weight("bad", "2026-11-12", kg, fat)
        self.assertEqual(self.store.weights(), [])

    def test_daily_activity_is_a_snapshot_not_a_sum(self):
        first = self.store.add_activity("a1", "2026-11-12", steps=1000, active_kcal=50, source="health-connect")
        updated = self.store.add_activity("a2", "2026-11-12", steps=3000, source="health-connect")
        self.assertEqual(first["id"], updated["id"])
        self.assertEqual(updated["steps"], 3000)
        self.assertEqual(updated["active_kcal"], 50)
        self.assertEqual(len(self.store.activities("2026-11-12")), 1)
        self.assertEqual(self.store.add_activity("a1", "invalid", steps=-1), first)

    def test_activity_sources_remain_separate_and_do_not_change_budget(self):
        self.store.add_activity("a1", "2026-11-12", steps=5000, active_kcal=300, source="health-connect")
        self.store.add_activity("a2", "2026-11-12", steps=5200, active_kcal=310, source="xiaomi")
        self.assertEqual(len(self.store.activities("2026-11-12")), 2)
        self.assertEqual(self.store.day_summary("2026-11-12")["remaining"]["kcal"], 2000)

    def test_invalid_activity_does_not_overwrite_snapshot(self):
        self.store.add_activity("a", "2026-11-12", steps=100)
        for changes in ({"steps": -1}, {"steps": 1.5}, {"steps": True}, {"active_kcal": math.nan}, {}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.store.add_activity("bad", "2026-11-12", **changes)
        self.assertEqual(self.store.activities("2026-11-12")[0]["steps"], 100)

    def test_complete_day_and_unlogged_day_are_distinct(self):
        self.meal()
        self.store.mark_complete("2026-11-12", "complete")
        result = self.store.list_days("2026-11-11", "2026-11-12")
        self.assertEqual([d["complete"] for d in result], [False, True])
        self.assertEqual(result[0]["entries"], [])

    def test_date_validation_and_no_sql_injection(self):
        for day in ("20261112", "2026-02-30", "2026-11-12' OR 1=1 --", None):
            with self.subTest(day=day), self.assertRaises(ValueError):
                self.store.add_meal("bad", day, "Обед", [food()])
        self.assertEqual(self.store.recent_meals(), [])
        with self.assertRaises(ValueError):
            self.store.list_days("2026-11-12", "2026-11-11")

    def test_profile_updates_survive_restart(self):
        result = self.store.update_profile({"target_kcal": 2100, "weekly_enabled": False})
        self.assertEqual(result["protein_g"], 140)
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.profile()["target_kcal"], 2100)
        self.assertFalse(self.store.profile()["weekly_enabled"])

    def test_invalid_profile_updates_are_atomic(self):
        original = self.store.profile()
        for changes in (
            {"target_kcal": 1000}, {"target_kcal": 2100, "age": 10},
            {"age": 20.5}, {"weekly_day": 7}, {"weekly_enabled": 1},
            {"timezone": "Not/AZone"}, {"timezone": "../etc"},
            {"sex": []}, {"unknown": True}, {"fat_g": math.nan},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.store.update_profile(changes)
            self.assertEqual(self.store.profile(), original)

    def test_draft_and_claim_survive_restart(self):
        self.store.set_state("draft", {"intent": "log_meal", "text": "Борщ"})
        self.assertTrue(self.store.claim("week:2026-11-09"))
        self.assertFalse(self.store.claim("week:2026-11-09"))
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.get_state("draft")["text"], "Борщ")
        self.assertFalse(self.store.claim("week:2026-11-09"))
        self.store.release("week:2026-11-09")
        self.assertTrue(self.store.claim("week:2026-11-09"))
        self.store.delete_state("draft")
        self.assertEqual(self.store.get_state("draft", "missing"), "missing")

    def test_concurrent_replay_and_claim_have_one_winner(self):
        other = Store(self.path)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda store: store.add_meal("same", "2026-11-12", "Обед", [food()]), [self.store, other]))
                winners = list(pool.map(lambda store: store.claim("report"), [self.store, other]))
            self.assertEqual(results[0], results[1])
            self.assertEqual(len(self.store.meals("2026-11-12")), 1)
            self.assertEqual(sum(winners), 1)
        finally:
            other.close()

    def test_undo_revisions_delete_and_create_in_reverse_order(self):
        entry = self.meal(grams=200)
        self.store.revise_meal(entry["id"], "edit", [food(150)])
        self.store.delete_meal(entry["id"], "delete")
        result = self.store.undo("undo-delete")
        self.assertEqual(result["action"], "delete_meal")
        self.assertEqual(self.store.meals("2026-11-12")[0]["items"][0]["grams"], 150)
        self.assertEqual(self.store.undo("undo-delete"), result)
        self.store.undo("undo-edit")
        self.assertEqual(self.store.meals("2026-11-12")[0]["items"][0]["grams"], 200)
        self.store.undo("undo-create")
        self.assertEqual(self.store.meals("2026-11-12"), [])
        self.assertIsNone(self.store.undo("undo-empty")["action"])

    def test_undo_recipe_restores_previous_version_selection(self):
        first = self.store.save_recipe("r1", "Каша", [food(100)])
        self.store.save_recipe("r2", "Каша", [food(200)])
        self.store.undo("u")
        self.assertEqual(self.store.get_recipe("Каша")["id"], first["id"])

    def test_undo_weight_complete_and_activity_snapshot(self):
        self.store.add_weight("w", "2026-11-12", 84)
        self.store.mark_complete("2026-11-12", "complete")
        self.store.add_activity("a1", "2026-11-12", steps=1000, active_kcal=50)
        self.store.add_activity("a2", "2026-11-12", steps=2000)
        self.store.undo("u1")
        self.assertEqual(self.store.activities("2026-11-12")[0]["steps"], 1000)
        self.store.undo("u2")
        self.assertEqual(self.store.activities("2026-11-12"), [])
        self.store.undo("u3")
        self.assertFalse(self.store.day_summary("2026-11-12")["complete"])
        self.store.undo("u4")
        self.assertEqual(self.store.weights(), [])

    def test_new_activity_after_undo_does_not_resurrect_old_fields(self):
        self.store.add_activity("a1", "2026-11-12", steps=1000, active_kcal=100)
        self.store.undo("undo")
        self.store.add_activity("a2", "2026-11-12", steps=2000)
        self.assertIsNone(self.store.activities("2026-11-12")[0]["active_kcal"])

    def test_backup_restores_events_drafts_and_history(self):
        entry = self.meal()
        self.store.revise_meal(entry["id"], "edit", [food(200)])
        self.store.set_state("draft", {"food": "Каша"})
        self.store.claim("week")
        backup_path = Path(self.directory.name) / "backup.sqlite3"
        self.store.backup(backup_path)
        restored = Store(backup_path)
        try:
            self.assertEqual(restored.day_summary("2026-11-12")["totals"]["kcal"], 242)
            self.assertEqual(restored.get_state("draft"), {"food": "Каша"})
            self.assertFalse(restored.claim("week"))
            self.assertEqual(restored.add_meal("meal", "invalid", None, None), entry)
            self.assertEqual(len(restored.export_data()["meal_revisions"]), 2)
            self.assertEqual(restored._db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(backup_path.stat().st_mode & 0o777, 0o600)
        finally:
            restored.close()
        with self.assertRaises(ValueError):
            self.store.backup(self.path)

    def test_export_contains_snapshots_and_deleted_history_but_not_runtime_secrets(self):
        entry = self.meal()
        self.store.delete_meal(entry["id"], "delete")
        self.store.set_state("secret", "private")
        exported = self.store.export_data()
        self.assertTrue(exported["meals"][0]["deleted"])
        self.assertEqual(len(exported["meal_revisions"]), 2)
        self.assertNotIn("private", json.dumps(exported))

    def test_retired_plans_remain_exportable_and_untouched_by_meal_changes(self):
        batches = {"events": {"old": {"meal_id": 1}}, "consumptions": {}, "batches": {}}
        purchases = [{"id": 5, "name": "Крупа"}]
        plan = {"id": "p1", "status": "cancelled"}
        self.store.set_state("home_batches:v1", batches)
        self.store.set_state("purchases:v1", purchases)
        self.store.set_state("bank_plans", ["p1"])
        self.store.set_state("bank_plan:p1", plan)
        entry = self.meal()
        self.store.revise_meal(entry["id"], "edit", [food(200)])
        self.store.delete_meal(entry["id"], "delete")
        self.store.undo("undo-delete")
        exported = self.store.export_data()
        self.assertEqual(exported["home_batches"], batches)
        self.assertEqual(exported["purchases"], purchases)
        self.assertEqual(exported["calorie_banks"], [plan])

    def test_weights_for_day_filters_out_other_days_and_inactive_records(self):
        old = self.store.add_weight("old", "2026-11-11", 83)
        today = self.store.add_weight("today", "2026-11-12", 84)
        later = self.store.add_weight("later", "2026-11-12", 84.2)
        hidden = self.store.upsert_weight("imported", "external-a", "2026-11-12", 84.3)
        self.store.delete_external_weight("external-a", "removed")
        self.assertEqual(self.store.weights_for_day("2026-11-12"), [later, today])
        self.assertEqual(self.store.get_weight(old["id"]), old)
        self.assertIsNone(self.store.get_weight(hidden["id"]))

    def test_newer_database_schema_is_rejected(self):
        path = Path(self.directory.name) / "newer.sqlite3"
        connection = sqlite3.connect(path)
        connection.execute("PRAGMA user_version=100")
        connection.close()
        with self.assertRaises(ValueError):
            Store(path)

    def test_batch_transaction_rolls_back_data_events_and_state(self):
        with self.assertRaises(ValueError):
            with self.store.transaction():
                self.store.add_weight("w1", "2026-11-12", 84)
                self.store.add_activity("a1", "2026-11-12", steps=1000)
                self.store.set_state("batch", "uncommitted")
                self.store.add_weight("bad", "2026-11-12", -1)
        self.assertEqual(self.store.weights(), [])
        self.assertEqual(self.store.activities("2026-11-12"), [])
        self.assertIsNone(self.store.get_state("batch"))
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM weight_revisions").fetchone()[0], 0)
        self.store.add_weight("w1", "2026-11-12", 85)
        self.assertEqual(self.store.weights()[0]["kg"], 85)

    def test_nested_savepoint_can_fail_without_discarding_parent_changes(self):
        with self.store.transaction() as store:
            store.add_weight("w1", "2026-11-12", 84)
            with self.assertRaises(RuntimeError):
                with store.transaction():
                    store.add_weight("w2", "2026-11-12", 85)
                    raise RuntimeError("Abort inner batch")
            store.add_weight("w3", "2026-11-12", 86)
        self.assertEqual([row["kg"] for row in self.store.weights()], [86, 84])
        self.assertEqual(self.store._db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 2)

    def test_internal_event_does_not_commit_parent_transaction(self):
        other = Store(self.path)
        try:
            with self.store.transaction():
                self.meal()
                self.store.add_weight("w", "2026-11-12", 84)
                self.assertEqual(other.weights(), [])
                self.assertEqual(other.meals("2026-11-12"), [])
            self.assertEqual(len(other.weights()), 1)
            self.assertEqual(len(other.meals("2026-11-12")), 1)
        finally:
            other.close()

    def test_backup_inside_write_transaction_fails_instead_of_blocking(self):
        with self.store.transaction():
            self.meal()
            with self.assertRaises(ValueError):
                self.store.backup(Path(self.directory.name) / "unsafe.sqlite3")
        self.assertEqual(len(self.store.meals("2026-11-12")), 1)

    def test_external_weight_upsert_preserves_id_and_revises_day_and_values(self):
        first = self.store.upsert_weight("hc:w1", "external-1", "2026-11-12", 84, body_fat_pct=20)
        updated = self.store.upsert_weight("hc:w2", "external-1", "2026-11-11", 83.5)
        self.assertEqual(first["id"], updated["id"])
        self.assertEqual(len(self.store.weights()), 1)
        self.assertEqual(updated["day"], "2026-11-11")
        self.assertEqual(updated["kg"], 83.5)
        self.assertIsNone(updated["body_fat_pct"])
        history = self.store.export_data()["weight_revisions"]
        self.assertEqual(len(history), 2)
        self.assertEqual(history[-1]["before"]["kg"], 84)
        self.assertEqual(history[-1]["after"]["kg"], 83.5)
        self.assertEqual(self.store.upsert_weight("hc:w1", None, None, None), first)

    def test_external_weight_ids_are_scoped_to_source(self):
        first = self.store.upsert_weight("hc:w1", "external-1", "2026-11-12", 84)
        other = self.store.upsert_weight("scale:w1", "external-1", "2026-11-12", 85, source="xiaomi")
        self.assertNotEqual(first["id"], other["id"])
        self.store.delete_external_weight("external-1", "hc:delete")
        self.assertEqual([row["source"] for row in self.store.weights()], ["xiaomi"])

    def test_external_weight_delete_is_soft_and_hidden_from_current_export(self):
        first = self.store.upsert_weight("hc:w1", "external-1", "2026-11-12", 84)
        deleted = self.store.delete_external_weight("external-1", "hc:delete")
        self.assertEqual(deleted["id"], first["id"])
        self.assertTrue(deleted["deleted"])
        self.assertEqual(self.store.weights(), [])
        exported = self.store.export_data()
        self.assertEqual(exported["weights"], [])
        self.assertEqual(len(exported["weight_revisions"]), 2)
        self.assertEqual(exported["weight_revisions"][-1]["after"]["active"], 0)
        self.assertEqual(self.store.delete_external_weight("external-1", "hc:delete-again"), deleted)
        self.assertEqual(self.store.delete_external_weight(None, "hc:delete"), deleted)
        self.assertEqual(self.store.upsert_weight("hc:w1", None, None, None), first)
        self.assertEqual(self.store.weights(), [])

    def test_external_weight_delete_of_unknown_id_is_idempotent_no_op(self):
        deleted = self.store.delete_external_weight("never-imported", "hc:d1")
        self.assertIsNone(deleted["id"])
        self.assertEqual(self.store.delete_external_weight("never-imported", "hc:d2"), deleted)
        self.assertEqual(self.store.weights(), [])
        self.assertEqual(self.store.export_data()["weight_revisions"], [])

    def test_external_weight_undo_restores_edits_deletes_and_initial_insert(self):
        self.store.upsert_weight("hc:w1", "external-1", "2026-11-12", 84)
        self.store.upsert_weight("hc:w2", "external-1", "2026-11-11", 85)
        self.store.delete_external_weight("external-1", "hc:d1")
        self.store.undo("u1", user_only=False)
        self.assertEqual(self.store.weights()[0]["kg"], 85)
        self.store.undo("u2", user_only=False)
        self.assertEqual(self.store.weights()[0]["kg"], 84)
        self.assertEqual(self.store.weights()[0]["day"], "2026-11-12")
        self.store.undo("u3", user_only=False)
        self.assertEqual(self.store.weights(), [])
        self.assertEqual(len(self.store.export_data()["weight_revisions"]), 6)

    def test_user_undo_skips_external_imports_without_changing_sync_state(self):
        self.meal("tg:1")
        prefixes = ("hc:", "scale:", "import:", "ingest:")
        for index, prefix in enumerate(prefixes):
            self.store.add_weight(prefix + "measurement", "2026-11-12", 84 + index)
        self.store.set_state("ingest:health:cursor", "current-cursor")
        result = self.store.undo("tg:undo1")
        self.assertEqual(result["action"], "add_meal")
        self.assertEqual(self.store.meals("2026-11-12"), [])
        self.assertEqual(len(self.store.weights()), 4)
        self.assertEqual(self.store.get_state("ingest:health:cursor"), "current-cursor")
        self.assertIsNone(self.store.undo("tg:undo2")["action"])
        self.assertEqual(len(self.store.weights()), 4)
        self.store.undo("admin:undo", user_only=False)
        self.assertEqual(len(self.store.weights()), 3)

    def test_external_upsert_is_excluded_even_with_an_unrecognized_prefix(self):
        self.store.upsert_weight("future-bridge:1", "external-1", "2026-11-12", 84)
        self.assertIsNone(self.store.undo("tg:undo")["action"])
        self.assertEqual(self.store.weights()[0]["kg"], 84)

    def test_deleted_external_weight_can_be_reimported_with_same_stable_id(self):
        first = self.store.upsert_weight("hc:w1", "external-1", "2026-11-12", 84)
        self.store.delete_external_weight("external-1", "hc:d1")
        restored = self.store.upsert_weight("hc:w2", "external-1", "2026-11-12", 83)
        self.assertEqual(restored["id"], first["id"])
        self.assertEqual(self.store.weights()[0]["kg"], 83)

    def test_invalid_external_weight_does_not_change_snapshot(self):
        self.store.upsert_weight("hc:w1", "external-1", "2026-11-12", 84)
        for external_id, kg in (("external-1", 0), ("", 84), (None, 84), ("external-1", math.nan)):
            with self.subTest(external_id=external_id, kg=kg), self.assertRaises(ValueError):
                self.store.upsert_weight("hc:bad", external_id, "2026-11-12", kg)
        self.assertEqual(len(self.store.weights()), 1)
        self.assertEqual(self.store.weights()[0]["kg"], 84)
        self.assertEqual(len(self.store.export_data()["weight_revisions"]), 1)

    def test_schema_one_database_is_migrated_without_losing_measurements(self):
        legacy_path = Path(self.directory.name) / "legacy.sqlite3"
        legacy = sqlite3.connect(legacy_path)
        legacy.executescript("""
            CREATE TABLE weights (
                id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, kg REAL NOT NULL,
                body_fat_pct REAL, source TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            INSERT INTO weights(day,kg,body_fat_pct,source,created_at)
                VALUES('2026-11-10',84,20,'manual','2026-11-10T08:00:00+00:00');
            PRAGMA user_version=1;
        """)
        legacy.close()
        migrated = Store(legacy_path)
        try:
            self.assertEqual(migrated.weights()[0]["kg"], 84)
            self.assertEqual(migrated.weights()[0]["updated_at"], "2026-11-10T08:00:00+00:00")
            self.assertIsNone(migrated.weights()[0]["external_id"])
            migrated.upsert_weight("hc:w1", "external-1", "2026-11-12", 83)
            self.assertEqual(len(migrated.weights()), 2)
            self.assertEqual(migrated._db.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertEqual(migrated._db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            migrated.close()


if __name__ == "__main__":
    unittest.main()
