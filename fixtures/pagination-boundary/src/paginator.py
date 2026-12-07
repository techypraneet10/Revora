from typing import TypeVar

T = TypeVar("T")


def paginate(items: list[T], page: int, page_size: int) -> list[T]:
    """Return a 1-indexed slice of items for the given page and page_size."""
    if page < 1 or page_size < 1:
        raise ValueError("page and page_size must be positive integers")
    start = (page - 1) * page_size
    # Bug: off-by-one drops the boundary item on each page.
    end = start + page_size - 1
    return items[start:end]
