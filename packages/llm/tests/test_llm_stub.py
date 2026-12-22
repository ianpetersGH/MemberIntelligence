"""The step-0 suite, kept verbatim past step 2.

``StubLLMService`` survives the promotion to REAL depth: other components still want an
``LLMService``-shaped object with no behaviour at all, and these assertions are the ones
that must keep holding after the real service lands. The real surface is exercised in
``test_service.py``; the config-load rail in ``test_config.py``.
"""

from __future__ import annotations

import pytest

from mip_contracts.config import RoutingEntry, RoutingTable
from mip_contracts.enums import TaskKind
from mip_contracts.errors import ReviewPolicyUnqualified
from mip_contracts.ids import ModelRef
from mip_contracts.testing.conformance import check_llm_service_conformance
from mip_llm import MVP_TASK_KINDS, StubLLMService, assert_no_self_grading


def test_stub_llm_conformance() -> None:
    check_llm_service_conformance(StubLLMService())


def test_the_mvp_surface_is_narrow_by_design() -> None:
    assert MVP_TASK_KINDS == {TaskKind.research_r2, TaskKind.research_review}


def test_a_distinct_reviewer_passes_the_deprecated_assertion() -> None:
    assert_no_self_grading(
        RoutingTable(
            entries=[
                RoutingEntry(task=TaskKind.research_r2, chain=[ModelRef("a/one")]),
                RoutingEntry(task=TaskKind.research_review, chain=[ModelRef("b/two")]),
            ]
        )
    )


def test_a_shared_model_is_refused_at_every_call_site() -> None:
    """R4 is included deliberately: its output reaches Member Follower Signal renders."""
    for producer in (
        TaskKind.research_r1,
        TaskKind.research_r2,
        TaskKind.research_r3,
        TaskKind.research_r4,
    ):
        table = RoutingTable.model_construct(
            entries=[
                RoutingEntry(task=producer, chain=[ModelRef("a/one")]),
                RoutingEntry(task=TaskKind.research_review, chain=[ModelRef("a/one")]),
            ]
        )
        with pytest.raises(ReviewPolicyUnqualified):
            assert_no_self_grading(table)
