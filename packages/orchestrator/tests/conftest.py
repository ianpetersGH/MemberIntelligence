"""Pytest fixtures for the stage runner. The test doubles live in :mod:`runner_fixtures`."""

from __future__ import annotations

import pytest
from runner_fixtures import seeded_store

from mip_contracts.testing import InMemoryStore
from mip_orchestrator import InMemoryRunStateStore


@pytest.fixture
def store() -> InMemoryStore:
    return seeded_store()


@pytest.fixture
def run_state() -> InMemoryRunStateStore:
    return InMemoryRunStateStore()
