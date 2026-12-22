"""The leakage assertion as a pytest plugin (Architecture B.18).

Registered under the ``pytest11`` entry point, so any component's CI gets it by installing
``mip-backtest`` — no conftest wiring, nothing to forget. Usage::

    def test_my_features_do_not_leak(assert_no_leakage):
        assert_no_leakage(features, labels)
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from .leakage import assert_no_leakage as _assert_no_leakage
from .leakage import assert_snapshots_are_leakage_clean as _assert_snapshots_clean


@pytest.fixture
def assert_no_leakage() -> Callable[..., None]:
    """Fail the test if any feature's ``as_of`` postdates its record's label event."""
    return _assert_no_leakage


@pytest.fixture
def assert_snapshots_are_leakage_clean() -> Callable[..., None]:
    """Snapshot-shaped form of the same assertion."""
    return _assert_snapshots_clean
