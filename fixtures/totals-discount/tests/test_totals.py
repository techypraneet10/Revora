from totals import calculate_total


def test_calculate_total_without_discount():
    items = [{"price": 25.0, "qty": 2}]
    assert calculate_total(items, discount_pct=0.0) == 50.0


def test_calculate_total_applies_discount_once():
    items = [{"price": 100.0, "qty": 1}]
    assert calculate_total(items, discount_pct=10.0) == 90.0
