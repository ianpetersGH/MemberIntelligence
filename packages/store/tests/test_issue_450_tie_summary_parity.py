"""S2 parity checks for legacy graph summaries used by scoring and snapshots."""

from __future__ import annotations

import pytest

from mip_assembler.html import _REASON_LABELS, _fallback_thesis
from mip_contracts.ids import HouseholdId
from mip_contracts.testing.conformance.graph import (
    commit,
    neighbor_edge,
    seed_conformance_households,
)
from mip_contracts.testing.memory_store import InMemoryStore
from mip_store.repositories._base import _tie_from_row

pytestmark = pytest.mark.postgres


def test_connection_reason_labels_and_fallback_do_not_call_a_connection_a_tie() -> None:
    """Current reason-label rails carry the updated vocabulary without stale wording."""

    assert "tie detected" not in _REASON_LABELS["member_tie_detected"].casefold()
    assert "tie detected" not in _fallback_thesis(("member_tie_detected",)).casefold()


def test_legacy_tie_row_mapper_preserves_audit_fields() -> None:
    """The shared row conversion cannot discard the retained compatibility values."""

    tie = _tie_from_row(
        {
            "member_id": "member-1",
            "kind": "neighbor",
            "normalized_weight": 0.45,
            "evidence": {"distance_band": "same_street"},
            "evidence_phrase": "lives near [Member]",
            "edge_id": "graph-edge-450",
        }
    )

    assert (tie.edge_id, tie.evidence_phrase) == ("graph-edge-450", "lives near [Member]")


def test_postgres_and_memory_snapshots_preserve_legacy_tie_audit_fields(pg_store) -> None:
    """A committed graph edge keeps its legacy filler and audit id through both stores."""

    memory = InMemoryStore()
    edge = neighbor_edge()
    for store in (memory, pg_store):
        seed_conformance_households(store)
        commit(store, [edge], version="issue-450-s2")

    memory_tie = memory.snapshot(HouseholdId("hh-candidate")).graph.strongest_tie
    postgres_tie = pg_store.snapshot(HouseholdId("hh-candidate")).graph.strongest_tie

    assert memory_tie is not None
    assert postgres_tie is not None
    assert (memory_tie.edge_id, memory_tie.evidence_phrase) == (
        edge.edge_id,
        "lives near [Member]",
    )
    assert (postgres_tie.edge_id, postgres_tie.evidence_phrase) == (
        memory_tie.edge_id,
        memory_tie.evidence_phrase,
    )
