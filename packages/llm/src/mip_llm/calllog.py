"""The per-call log — the provenance substrate FR7 needs (Architecture B.3).

``llm`` logs ``{task, model, gateway, search_engine, tokens_in/out, cost, duration}`` for
every provider call. Architecture B.3 says that lands in a call-log table *via* ``store``,
but ``llm`` may not import ``store`` (E.1: components share only ``contracts``). The seam is
therefore structural: :class:`CallLogSink` is a duck-typed protocol, and
:func:`sink_for_store` hands back a sink bound to any object exposing ``record_call``.

Where no sink is supplied, :class:`MemoryCallLog` keeps the typed
:class:`~mip_contracts.llm.CallLogEntry` records so the orchestrator or store can persist
them after the fact — nothing is lost, and the dependency stays clean.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

from mip_contracts.ids import Money
from mip_contracts.llm import CallLogEntry, CostReport


@runtime_checkable
class CallLogSink(Protocol):
    """One row per model call. Implemented by ``store`` when it lands (MVP step 1)."""

    def record_call(self, entry: CallLogEntry) -> None: ...


class MemoryCallLog:
    """The default sink: hold the typed records in order.

    Deliberately *not* a no-op. A dropped call log is a dropped audit trail, and the
    orchestrator's per-run cost report (MVP step 8) reads exactly these rows.
    """

    def __init__(self) -> None:
        self._entries: list[CallLogEntry] = []

    def record_call(self, entry: CallLogEntry) -> None:
        self._entries.append(entry)

    @property
    def entries(self) -> list[CallLogEntry]:
        return list(self._entries)

    def report(self) -> CostReport:
        return CostReport(
            calls=self.entries,
            total_cost=Money(sum((e.cost for e in self._entries), Money(0))),
        )


class TeeCallLog:
    """Writes to the in-memory log *and* a downstream sink.

    ``cost_report()`` must keep answering even when the durable sink is the store, so the
    service always keeps its own copy.
    """

    def __init__(self, downstream: CallLogSink) -> None:
        self.memory = MemoryCallLog()
        self.downstream = downstream

    def record_call(self, entry: CallLogEntry) -> None:
        self.memory.record_call(entry)
        self.downstream.record_call(entry)

    def record_call_intent(self, entry: CallLogEntry) -> None:
        """Forward a pre-dispatch intent only when the durable sink supports it.

        The regular call log deliberately contains final observations only.  Evaluation
        execution adds an intent ledger so a process death in the provider uncertainty
        window remains visible without changing legacy store implementations.
        """
        recorder = getattr(self.downstream, "record_call_intent", None)
        if callable(recorder):
            recorder(entry)

    def report(self) -> CostReport:
        return self.memory.report()


def sink_for_store(store: Any) -> CallLogSink | None:
    """Bind to a store that can persist call-log rows, or return ``None``.

    Duck-typed on purpose: ``llm`` depends on nothing but ``contracts`` (Architecture B.3),
    so it cannot name the store type. A store without ``record_call`` is not an error — the
    typed records simply stay in :class:`MemoryCallLog` for the caller to persist.
    """
    recorder = getattr(store, "record_call", None)
    return store if callable(recorder) else None


__all__ = ["CallLogSink", "MemoryCallLog", "TeeCallLog", "sink_for_store"]
