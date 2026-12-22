"""The planner reads R1's verdict as DATA (Architecture B.7, F3.9).

Phase 2 step 2.8's dependency-direction acceptance criterion, as tests. ``enrichment``
targets Stage-2/3 spend on the footprint verdict — and gets it from a row of
``research_run``, never by calling into ``research``. The direction is the point: two
components that never import each other can be built, tested and deployed apart.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from waterfall_doubles import HOUSEHOLD

import mip_enrichment
from mip_contracts.enums import CallSite, FootprintVerdict
from mip_contracts.store import ResearchRunReader
from mip_contracts.testing import GOLDEN_R1_RUNS
from mip_contracts.testing.memory_store import InMemoryStore
from mip_enrichment import footprint_leads, footprint_verdict

SOURCE_ROOT = Path(mip_enrichment.__file__).parent


def _persist(store: InMemoryStore, name: str):
    record = GOLDEN_R1_RUNS[name].record.model_copy(
        update={"household_id": HOUSEHOLD, "cache_key": f"{HOUSEHOLD}|R1|12-v1|c|{name}"}
    )
    store.persist(record)
    return record


# --- the dependency direction ---------------------------------------------------------------


def test_enrichment_imports_no_research_module_anywhere() -> None:
    """The criterion, asserted structurally rather than trusted: the verdict arrives as a
    store read. If this ever fails, the fix is a store method, never an import."""
    offenders = []
    for path in SOURCE_ROOT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            if any(name.split(".")[0] == "mip_research" for name in names):
                offenders.append(str(path))
    assert offenders == []


def test_the_read_is_the_frozen_store_protocol_and_nothing_wider() -> None:
    """``footprint_verdict`` takes a ``ResearchRunReader`` — a two-method read surface —
    so nothing about this path can grow into a write or a call."""
    store = InMemoryStore()
    assert isinstance(store, ResearchRunReader)
    assert footprint_verdict(store, HOUSEHOLD) is None


@pytest.mark.parametrize("name", sorted(GOLDEN_R1_RUNS))
def test_every_verdict_round_trips_through_the_store(name: str) -> None:
    store = InMemoryStore()
    record = _persist(store, name)

    assert footprint_verdict(store, HOUSEHOLD) is record.footprint_verdict
    assert [lead.url for lead in footprint_leads(store, HOUSEHOLD)] == [
        lead.url for lead in record.source_leads
    ]


def test_the_latest_triage_wins_when_a_household_has_been_re_triaged() -> None:
    store = InMemoryStore()
    _persist(store, "r1_none_found")
    later = _persist(store, "r1_substantial")

    assert footprint_verdict(store, HOUSEHOLD) is FootprintVerdict.substantial
    assert store.latest_run(HOUSEHOLD, CallSite.R1).run_id == later.run_id


def test_a_household_with_no_triage_reads_none_which_is_not_none_found() -> None:
    """ "No R1 run" and "R1 found nothing" are different facts and must stay different: one
    is a gap in the pipeline's coverage, the other is a routing instruction (FR8)."""
    store = InMemoryStore()
    assert footprint_verdict(store, HOUSEHOLD) is None

    _persist(store, "r1_none_found")
    assert footprint_verdict(store, HOUSEHOLD) is FootprintVerdict.none_found


def test_a_deep_run_is_not_mistaken_for_a_triage() -> None:
    """The read is keyed on the call site. An R2 run carries a footprint verdict too, and
    reading it here would report a triage that never happened."""
    from mip_contracts.testing import GOLDEN_RESEARCH_RUNS

    store = InMemoryStore()
    store.persist(
        GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
            update={"household_id": HOUSEHOLD, "cache_key": f"{HOUSEHOLD}|R2|12-v1|c|w"}
        )
    )
    assert footprint_verdict(store, HOUSEHOLD) is None
