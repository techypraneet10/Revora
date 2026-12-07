def calculate_total(items: list[dict[str, float]], discount_pct: float = 0.0) -> float:
    """Calculate total order amount after applying a percentage discount once."""
    if not 0.0 <= discount_pct <= 100.0:
        raise ValueError("discount_pct must be between 0 and 100")
    factor = 1.0 - (discount_pct / 100.0)
    # Bug: applies discount per item and then again to the subtotal.
    subtotal = sum(item["price"] * item["qty"] * factor for item in items)
    return round(subtotal * factor, 2)
