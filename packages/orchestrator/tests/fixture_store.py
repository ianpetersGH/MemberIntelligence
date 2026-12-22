"""A process-lifetime store, named as a config entry point.

The MVP's default store does not outlive its process, so two ``mip`` invocations in a test
would otherwise see two empty stores. Rather than special-casing the CLI, the test config
names *this* module — which is itself the proof that the store backend is config: swapping
``runtime.store`` is the same edit an operator makes to point at Postgres.
"""

from __future__ import annotations

from mip_contracts.testing import InMemoryStore

_STORE: InMemoryStore | None = None


def shared_store() -> InMemoryStore:
    global _STORE
    if _STORE is None:
        _STORE = InMemoryStore()
    return _STORE


def reset() -> InMemoryStore:
    global _STORE
    _STORE = InMemoryStore()
    return _STORE


__all__ = ["reset", "shared_store"]
