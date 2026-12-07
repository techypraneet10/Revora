from csv_exporter import export_csv


def test_export_csv_formats_valid_date():
    records = [{"name": "Alice", "date": "2026-01-15"}]
    assert export_csv(records) == "name,date\nAlice,2026/01/15\n"


def test_export_csv_allows_blank_date():
    records = [{"name": "Bob", "date": ""}]
    assert export_csv(records) == "name,date\nBob,\n"
