import json
import unittest

from foodbot.importers import MAX_BYTES, parse_csv, parse_health_export


class CSVTests(unittest.TestCase):
    def test_semicolon_decimal_comma_utf8_bom(self):
        data = "\ufeffдата;вес;жир;шаги;активные ккал;минуты\r\n12.11.2026;84,3;20,5;12345;500,2;60\r\n".encode()
        result = parse_csv(data)
        self.assertEqual(result["weights"][0]["kg"], 84.3)
        self.assertEqual(result["weights"][0]["body_fat_pct"], 20.5)
        self.assertEqual(result["activities"][0]["active_kcal"], 500.2)
        self.assertEqual(result["weights"][0]["day"], "2026-11-12")

    def test_empty_optional_values_and_duplicate_rows(self):
        result = parse_csv(b"date,weight_kg,steps,active_kcal\n2026-11-12,84,,\n2026-11-12,84,,\n2026-11-13,,5000,\n")
        self.assertEqual(len(result["weights"]), 1)
        self.assertEqual(len(result["activities"]), 1)
        self.assertIsNone(result["activities"][0]["active_kcal"])

    def test_stable_event_keys_and_known_zero(self):
        first = parse_csv(b"date,steps,source\n2026-11-12,0,health-connect\n")
        second = parse_csv(b"source;steps;date\nhealth-connect;0;2026-11-12\n")
        self.assertEqual(first, second)
        self.assertEqual(first["activities"][0]["steps"], 0)
        changed = parse_csv(b"date,steps,source\n2026-11-12,1,health-connect\n")
        self.assertNotEqual(first["activities"][0]["event_key"], changed["activities"][0]["event_key"])

    def test_general_calories_are_not_active_calories(self):
        result = parse_csv(b"date,steps,total_kcal\n2026-11-12,1234,2300\n")
        self.assertIsNone(result["activities"][0]["active_kcal"])
        with self.assertRaises(ValueError):
            parse_csv(b"date,calories\n2026-11-12,2300\n")

    def test_quoted_comma_and_tabs(self):
        result = parse_csv(b'date,weight,source\n2026-11-12,"84,2","scale, kitchen"\n')
        self.assertEqual(result["weights"][0]["kg"], 84.2)
        self.assertEqual(result["weights"][0]["source"], "scale, kitchen")
        tabs = parse_csv(b"date\tsteps\n2026-11-12\t1000\n")
        self.assertEqual(tabs["activities"][0]["steps"], 1000)

    def test_invalid_file_rejected_entirely(self):
        invalid = [
            b"", b"\xff\xfe", b"date,weight\n2026-11-12,84\n2026-11-13,nan\n",
            b"date,weight\n2026-02-30,84\n", b"date,weight\n2026-11-12,-84\n",
            b"date,weight\n2026-11-12,inf\n", b"date,weight\n2026-11-12,true\n",
            b"date,weight\n2026-11-12,1\n", b"date,weight\n2026-11-12,\n",
            b"date,weight\n2026-11-12,84,extra\n", b"date,weight\n2026-11-12\n",
            b"date,weight,weight_kg\n2026-11-12,84,84\n", b"date,steps\n2026-11-12,1.5\n",
            b"date,steps\n2026-11-12,150001\n", b"date,minutes\n2026-11-12,1441\n",
            b"date,steps,body_fat\n2026-11-12,1000,20\n", b"date,weight\n",
            b'date,weight\n2026-11-12,"84\n', b"date,weight\n2026-11-12,84\x00\n",
            b"x" * (MAX_BYTES + 1), b"date,weight\n" + b"2026-11-12,84\n" * 10001,
        ]
        for data in invalid:
            with self.subTest(data=data[:80]), self.assertRaises(ValueError):
                parse_csv(data)


class JSONTests(unittest.TestCase):
    def test_json_and_csv_dispatch(self):
        payload = {"weights": [{"day": "2026-11-12", "kg": 84, "body_fat_pct": 22, "source": "scale"}], "activities": [{"date": "12.11.2026", "steps": 5000, "active_kcal": 200}]}
        result = parse_health_export(json.dumps(payload).encode(), "health.json")
        self.assertEqual(result["weights"][0]["kg"], 84)
        self.assertEqual(result["activities"][0]["steps"], 5000)
        self.assertEqual(parse_health_export(b"date,weight\n2026-11-12,84\n", "weight.csv")["weights"][0]["kg"], 84)

    def test_unknown_or_unsafe_format_and_fields(self):
        for payload in ({}, [], {"weights": "bad"}, {"weights": [{"day": "2026-11-12", "kg": True}]}, {"weights": [{"day": "2026-11-12", "kg": 84, "unexpected": "x"}]}, {"activities": [{"day": "2026-11-12", "total_kcal": 2300}]}, {"weights": []}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                parse_health_export(json.dumps(payload).encode(), "health.json")
        for filename in ("health.zip", "health.xml", "health.apk"):
            with self.assertRaises(ValueError):
                parse_health_export(b"untrusted archive", filename)


if __name__ == "__main__":
    unittest.main()
