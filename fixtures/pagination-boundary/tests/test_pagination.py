from paginator import paginate


def test_paginate_empty_list():
    assert paginate([], page=1, page_size=2) == []


def test_paginate_includes_boundary_item():
    items = [1, 2, 3, 4, 5]
    assert paginate(items, page=1, page_size=2) == [1, 2]
    assert paginate(items, page=2, page_size=2) == [3, 4]
