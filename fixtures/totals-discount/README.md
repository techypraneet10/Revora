# Fixture: totals-discount

## Issue
`calculate_total` double-counts the percentage discount by applying it once per line item and a second time to the subtotal.

## Expected Behavior
For `items=[{"price": 100.0, "qty": 1}]` and `discount_pct=10.0`, `calculate_total` should return `90.0`.

## Reproduction Command
From the repository root (`d:\DiffSeal`):
```powershell
pytest fixtures/totals-discount/tests/test_totals.py
```
