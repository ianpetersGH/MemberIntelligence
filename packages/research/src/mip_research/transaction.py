"""The transaction boundary around gate + mapper (Tech §2).

    "Research writes are transactional and gated. A ``research_run`` reaching
    ``review_state='passed'`` is the only thing that may create ``fact`` rows with
    ``source_kind='llm_research'``; the mapper runs in the same transaction."

The frozen store protocols (Architecture C.2) expose write APIs, not a unit of work — so
the boundary is built from two halves, and both are needed:

1. **Plan, then commit.** :class:`~mip_research.mapper.MappingPlan` computes every write
   before any write happens. Nothing at all is applied until the gate verdict is in hand
   and the whole plan exists, so a rejected verdict cannot leave a half-mapped run behind
   whatever the store is.
2. **The store's own transaction, when it has one.** :func:`research_transaction` uses
   ``store.transaction()`` if the implementation offers it (Postgres will, from step 1),
   so a failure part-way through applying the plan rolls back rather than stranding facts
   without their slots.

Discovering the handle by duck-typing rather than importing ``mip_store`` is deliberate:
``research`` depends on ``contracts`` and nothing else (Architecture E.1), and a store that
grows a transaction API later is picked up with no change here.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class TransactionalStore(Protocol):
    """A store that can bracket a unit of work.

    Not part of the frozen ``contracts`` surface — it is the optional capability
    ``research`` will use when the real store offers it.
    """

    def transaction(self) -> Any: ...


def supports_transactions(store: object) -> bool:
    return callable(getattr(store, "transaction", None))


@contextmanager
def research_transaction(store: object) -> Iterator[bool]:
    """Bracket the gate + mapper sequence.

    Yields whether a real transaction is in force, so a caller can assert the boundary it
    actually got rather than assume one. When the store offers no handle the block still
    runs — the plan-then-commit half of the boundary is what makes that safe, and it is not
    a licence to write before the verdict.
    """
    if supports_transactions(store):
        with store.transaction():  # type: ignore[attr-defined]
            yield True
        return
    yield False


__all__ = ["TransactionalStore", "research_transaction", "supports_transactions"]
