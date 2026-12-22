"""Fixtures for the research suite. The doubles themselves live in
:mod:`research_doubles`, which every test module imports directly."""

from __future__ import annotations

import pytest
from research_doubles import RecordingGates, RecordingTransactionalStore, seeded_store

from mip_contracts.testing import FakeLLMService


@pytest.fixture
def store() -> RecordingTransactionalStore:
    return seeded_store()


@pytest.fixture
def gates(store: RecordingTransactionalStore) -> RecordingGates:
    return RecordingGates(store)


@pytest.fixture
def llm() -> FakeLLMService:
    return FakeLLMService()
