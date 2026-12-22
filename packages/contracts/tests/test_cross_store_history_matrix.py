"""Shared cursor/order matrix used by both history-store implementations."""

from __future__ import annotations

import pytest

from mip_contracts.evaluation_projection import history_after_cursor, order_history_rows
from mip_contracts.ids import EvaluationRunId

SORT_KEYS = (
    "created_at",
    "duration",
    "known_cost",
    "possible_cost",
    "fit",
    "evidence_strength",
    "capacity",
    "completeness",
)


ROWS = (
    {
        "created_at": 4,
        "duration": None,
        "known_cost": 1,
        "possible_cost": 3,
        "fit": None,
        "evidence_strength": 40,
        "capacity": 0.2,
        "completeness": None,
    },
    {
        "created_at": 2,
        "duration": 20,
        "known_cost": 3,
        "possible_cost": None,
        "fit": 80,
        "evidence_strength": None,
        "capacity": 0.8,
        "completeness": 0.4,
    },
    {
        "created_at": 1,
        "duration": 20,
        "known_cost": 2,
        "possible_cost": 1,
        "fit": 80,
        "evidence_strength": 50,
        "capacity": None,
        "completeness": 0.7,
    },
    {
        "created_at": None,
        "duration": 10,
        "known_cost": 1,
        "possible_cost": 1,
        "fit": 20,
        "evidence_strength": 50,
        "capacity": 0.1,
        "completeness": 0.1,
    },
    {
        "created_at": 3,
        "duration": None,
        "known_cost": None,
        "possible_cost": 2,
        "fit": 20,
        "evidence_strength": None,
        "capacity": 0.1,
        "completeness": 0.1,
    },
)


@pytest.mark.parametrize("sort_key", SORT_KEYS)
@pytest.mark.parametrize("descending", (True, False))
def test_cross_store_history_matrix(sort_key: str, descending: bool) -> None:
    rows = [
        (values[sort_key], EvaluationRunId(f"run-{index}"), values)
        for index, values in enumerate(ROWS)
    ]
    expected = order_history_rows(rows, descending=descending)
    pages = []
    cursor = None
    while True:
        eligible = [
            row
            for row in rows
            if history_after_cursor(row[0], row[1], cursor, descending=descending)
        ]
        page = order_history_rows(eligible, descending=descending)[:2]
        if not page:
            break
        pages.extend(page)
        last = next(row for row in rows if row[2] is page[-1])
        cursor = (last[0], last[1])

    assert pages == expected
    assert len({id(row) for row in pages}) == len(ROWS)


def test_ascending_cursor_returns_the_second_page_not_the_first_reversed() -> None:
    rows = [
        (value, EvaluationRunId(f"run-{index}"), value) for index, value in enumerate((1, 2, 3, 4))
    ]
    ordered = order_history_rows(rows, descending=False)
    first = ordered[:2]
    cursor_row = next(row for row in rows if row[2] == first[-1])
    second = order_history_rows(
        [
            row
            for row in rows
            if history_after_cursor(
                row[0], row[1], (cursor_row[0], cursor_row[1]), descending=False
            )
        ],
        descending=False,
    )[:2]

    assert first == [1, 2]
    assert second == [3, 4]
