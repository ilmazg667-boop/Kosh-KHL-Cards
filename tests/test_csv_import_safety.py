import csv

from app.seed import read_csv_cards


def _write_card_csv(path, **overrides):
    row = {
        "player_name": "Тестовый Игрок",
        "position": "C",
        "ovr": "75",
        "country": "Россия",
        "club": "Тестовый клуб",
        "league": "DEMO",
        "season": "balance-draft",
        "source": "",
    }
    row.update(overrides)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=row.keys())
        writer.writeheader()
        writer.writerow(row)


def test_missing_source_defaults_to_demo(tmp_path):
    path = tmp_path / "cards.csv"
    _write_card_csv(path)
    card = read_csv_cards(path)[0]
    assert card.source == "demo"


def test_blank_source_defaults_to_demo(tmp_path):
    path = tmp_path / "cards.csv"
    _write_card_csv(path, source="   ")
    assert read_csv_cards(path)[0].source == "demo"


def test_missing_player_key_is_stable_across_imports(tmp_path):
    path = tmp_path / "cards.csv"
    _write_card_csv(path)
    first = read_csv_cards(path)[0].player_key
    second = read_csv_cards(path)[0].player_key
    assert first.startswith("generated:")
    assert first == second


def test_explicit_player_key_and_source_are_preserved(tmp_path):
    path = tmp_path / "cards.csv"
    _write_card_csv(path, player_key="legacy116:001", source="legacy116")
    card = read_csv_cards(path)[0]
    assert card.player_key == "legacy116:001"
    assert card.source == "legacy116"
