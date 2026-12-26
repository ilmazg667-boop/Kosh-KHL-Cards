import csv
import tempfile
import unittest
from pathlib import Path

from app.seed import read_csv_cards


class CsvImportSourceTests(unittest.TestCase):
    def read_one(self, extra=None):
        row = {
            "player_name": "Тестовый хоккеист",
            "player_key": "test:001",
            "position": "C",
            "ovr": "80",
            "country": "Россия",
            "club": "Тестовый клуб",
            "league": "DEMO",
            "season": "balance-draft",
        }
        row.update(extra or {})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cards.csv"
            with path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(row))
                writer.writeheader()
                writer.writerow(row)
            return read_csv_cards(path)[0]

    def test_missing_source_defaults_to_demo(self):
        card = self.read_one()
        self.assertEqual(card.source, "demo")

    def test_blank_source_defaults_to_demo(self):
        card = self.read_one({"source": "   "})
        self.assertEqual(card.source, "demo")

    def test_explicit_provisional_catalogue_source_is_preserved(self):
        card = self.read_one({"source": "legacy116"})
        self.assertEqual(card.source, "legacy116")
        self.assertEqual(card.season, "balance-draft")

    def test_missing_player_key_gets_deterministic_generated_key(self):
        first = self.read_one({"player_key": ""})
        second = self.read_one({"player_key": ""})
        self.assertTrue(first.player_key.startswith("import:"))
        self.assertEqual(first.player_key, second.player_key)

    def test_generated_key_changes_for_a_distinct_edition(self):
        first = self.read_one({"player_key": ""})
        second = self.read_one({"player_key": "", "season": "2027/28"})
        self.assertNotEqual(first.player_key, second.player_key)


if __name__ == "__main__":
    unittest.main()
