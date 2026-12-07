# Fixture: pagination-boundary

## Issue
`paginate` skips the boundary item at the end of each page due to an off-by-one slice end calculation.

## Expected Behavior
`paginate([1, 2, 3, 4, 5], page=1, page_size=2)` should return `[1, 2]`, and `page=2` should return `[3, 4]`.

## Reproduction Command
From the repository root (`d:\DiffSeal`):
```powershell
pytest fixtures/pagination-boundary/tests/test_pagination.py
```
