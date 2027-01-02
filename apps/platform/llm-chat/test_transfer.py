import datetime
import unittest

from transfer import convert, files


class TransferTests(unittest.TestCase):
    def test_preserve_json_null_precision_and_sqlite_numeric_affinity(self):
        for text in ("null", '"1"', "false", '{"value":1.23456789123456789}'):
            self.assertEqual(convert(text, "json"), text)
        self.assertIsNone(convert(None, "json"))
        self.assertEqual(convert(0, "json"), "0")
        self.assertEqual(convert(0.25, "json"), "0.25")
        with self.assertRaises(ValueError):
            convert(float("nan"), "json")

    def test_types(self):
        self.assertIs(convert(1, "bool"), True)
        self.assertEqual(convert("2026-01-02", "date"), datetime.date(2026, 1, 2))
        for value, kind in [(2, "bool"), ("invalid", "json"), (0, "unknown")]:
            with self.assertRaises(ValueError):
                convert(value, kind)

    def test_names(self):
        for name in ("../private", ".", "..", "", "/root"):
            with self.assertRaises(ValueError):
                list(files({"files": {"id": name}}))
