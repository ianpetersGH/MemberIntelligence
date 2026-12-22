"""The two stores read drill receipts back the same way (#597 S4).

The release evidence publisher reads these rows straight into published evidence, so the
property under test is that the read hides nothing — in particular that a ``failed``
receipt survives both the narrowing read and the unnarrowed one.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance import StoreFactory
from mip_contracts.testing.conformance.operational_drills import DRILL_RECEIPT_CHECKS


@pytest.mark.parametrize("check", DRILL_RECEIPT_CHECKS, ids=lambda c: c.__name__)
def test_in_memory_drill_receipt_conformance(check: Callable[[StoreFactory], None]) -> None:
    check(InMemoryStore)


@pytest.mark.parametrize("check", DRILL_RECEIPT_CHECKS, ids=lambda c: c.__name__)
def test_postgres_drill_receipt_conformance(
    check: Callable[[StoreFactory], None], pg_factory: StoreFactory
) -> None:
    """The same pair, the real database: the fake is only useful while these agree."""
    check(pg_factory)
