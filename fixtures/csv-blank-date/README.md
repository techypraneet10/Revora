# Fixture: csv-blank-date

## Issue
`export_csv` crashes with `ValueError` when a record's `date` field is blank (`""`, whitespace, or `None`).

## Expected Behavior
Records with a valid `YYYY-MM-DD` date are formatted as `YYYY/MM/DD`. Records with a blank or `None` date are exported with an empty date cell (`""`) without raising an exception.

## Reproduction Command
From the repository root (`d:\DiffSeal`):
```powershell
pytest fixtures/csv-blank-date/tests/test_export.py
```
