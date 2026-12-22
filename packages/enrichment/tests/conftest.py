"""Pytest fixtures for the waterfall tests. The reusable doubles live in
:mod:`waterfall_doubles`, which every test module imports directly."""

from __future__ import annotations

import pytest
from waterfall_doubles import HOUSEHOLD, person

from mip_contracts.domain import HouseholdSnapshot
from mip_contracts.testing.memory_store import InMemoryStore


@pytest.fixture
def store() -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(HOUSEHOLD, "Waterfall Household", people=[person()])
    return store


@pytest.fixture
def snapshot(store: InMemoryStore) -> HouseholdSnapshot:
    return store.snapshot(HOUSEHOLD)
