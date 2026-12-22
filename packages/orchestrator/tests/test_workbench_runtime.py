from __future__ import annotations

from types import SimpleNamespace

import pytest

from mip_contracts.config import AppConfig
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.evaluation_runtime import (
    WORKBENCH_TOKEN_ENV_VAR,
    build_workbench_application,
)


class _DurableStore(InMemoryStore):
    """A structurally durable test double; startup rejection is name-based by design."""


def test_workbench_runtime_requires_explicit_local_token(monkeypatch: pytest.MonkeyPatch) -> None:
    composition = SimpleNamespace(store=_DurableStore(), config=AppConfig())
    monkeypatch.delenv(WORKBENCH_TOKEN_ENV_VAR, raising=False)
    with pytest.raises(RuntimeError, match=WORKBENCH_TOKEN_ENV_VAR):
        build_workbench_application(composition_factory=lambda **_kwargs: composition)


def test_workbench_runtime_refuses_true_inmemory_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(WORKBENCH_TOKEN_ENV_VAR, "local-test-token")
    composition = SimpleNamespace(store=InMemoryStore(), config=AppConfig())
    with pytest.raises(RuntimeError, match="requires Postgres"):
        build_workbench_application(composition_factory=lambda **_kwargs: composition)


def test_workbench_runtime_keeps_the_inmemory_noop_request_context() -> None:
    from mip_orchestrator.evaluation_runtime import InMemoryRequestStoreFactory

    store = InMemoryStore()
    factory = InMemoryRequestStoreFactory(store)
    with factory.store_for_request(actor="workbench:test") as request_store:
        assert request_store is store
