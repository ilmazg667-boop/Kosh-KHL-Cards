import csv

from app.seed import read_csv_cards


def _write_csv(path, row):
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "player_name", "position", "ovr", "club", "league", "season",
                "source", "player_key",
            ],
        )
        writer.writeheader()
        writer.writerow(row)


def test_missing_source_defaults_to_demo_and_missing_key_is_stable(tmp_path):
    path = tmp_path / "cards.csv"
    row = {
        "player_name": "Тестовый Игрок",
        "position": "C",
        "ovr": "80",
        "club": "Клуб А",
        "league": "Лига А",
        "season": "2026",
        "source": "",
        "player_key": "",
    }
    _write_csv(path, row)

    first = read_csv_cards(path)[0]
    second = read_csv_cards(path)[0]

    assert first.source == "demo"
    assert first.player_key.startswith("auto:")
    assert first.player_key == second.player_key


def test_fallback_player_key_is_shared_across_club_versions(tmp_path):
    first_path = tmp_path / "first.csv"
    second_path = tmp_path / "second.csv"
    base = {
        "player_name": "Тестовый Игрок",
        "position": "C",
        "ovr": "80",
        "league": "Лига А",
        "season": "2026",
        "source": "balance-draft",
        "player_key": "",
    }
    _write_csv(first_path, {**base, "club": "Клуб А"})
    _write_csv(second_path, {**base, "club": "Клуб Б", "season": "2027"})

    first = read_csv_cards(first_path)[0]
    second = read_csv_cards(second_path)[0]

    assert first.player_key == second.player_key
    assert first.source == "balance-draft"
    assert second.source == "balance-draft"


def test_explicit_player_key_and_source_are_preserved(tmp_path):
    path = tmp_path / "cards.csv"
    _write_csv(
        path,
        {
            "player_name": "Тестовый Игрок",
            "position": "G",
            "ovr": "90",
            "club": "Клуб А",
            "league": "Лига А",
            "season": "2026",
            "source": "verified-source",
            "player_key": "player-123",
        },
    )

    card = read_csv_cards(path)[0]

    assert card.player_key == "player-123"
    assert card.source == "verified-source"


def test_fallback_player_key_normalizes_repeated_whitespace(tmp_path):
    from app.seed import _stable_player_key

    assert _stable_player_key("Иванов  Иван") == _stable_player_key(" Иванов\tИван ")


def test_fallback_player_key_normalizes_yo_and_case():
    from app.seed import _stable_player_key

    assert _stable_player_key("СЕМЁНОВ") == _stable_player_key("семенов")
