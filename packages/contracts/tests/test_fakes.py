"""Every fake passes the suite it is a stand-in for.

If a fake diverges from its conformance suite, every agent building against it inherits the
divergence — so the fakes are held to the same bar as the real implementations.
"""

from __future__ import annotations

import pytest

from mip_contracts.entity_resolution import Resolution, RouteEvidence
from mip_contracts.enums import EntityTier, TaskKind
from mip_contracts.errors import LLMRefused
from mip_contracts.ids import HouseholdId
from mip_contracts.research import ResearchOutput, ResearchTaskPayload
from mip_contracts.testing import (
    GOLDEN_RESEARCH_SEED,
    FakeConnector,
    FakeDelivery,
    FakeEntityResolution,
    FakeEntryDetector,
    FakeGates,
    FakeGraph,
    FakeIngestSource,
    FakeLLMService,
    FakeResearchConnector,
    FakeScoringEngine,
    FakeStageFn,
)
from mip_contracts.testing.conformance import (
    check_connector_conformance,
    check_delivery_conformance,
    check_detector_conformance,
    check_entity_resolution_conformance,
    check_gates_conformance,
    check_graph_conformance,
    check_ingest_source_conformance,
    check_llm_service_conformance,
    check_research_connector_conformance,
    check_scoring_engine_conformance,
    check_stage_fn_conformance,
)


def test_fake_connector_conformance() -> None:
    check_connector_conformance(FakeConnector(answers={"capacity_band": 3}))


def test_fake_research_connector_conformance() -> None:
    check_research_connector_conformance(FakeResearchConnector())


def test_fake_llm_service_conformance() -> None:
    check_llm_service_conformance(FakeLLMService())


def test_fake_gates_conformance() -> None:
    check_gates_conformance(FakeGates())


def test_fake_graph_conformance() -> None:
    check_graph_conformance(FakeGraph())


def test_fake_entity_resolution_conformance() -> None:
    check_entity_resolution_conformance(FakeEntityResolution())


def test_fake_entity_resolution_confirmed_conformance() -> None:
    confirmed = Resolution(
        tier=EntityTier.confirmed,
        household=HouseholdId("hh-1"),
        corroborations=[
            RouteEvidence(route="parcel_tax_mailing_address", detail="a"),
            RouteEvidence(route="rp_5217", detail="b"),
        ],
    )
    check_entity_resolution_conformance(FakeEntityResolution(resolution=confirmed))


def test_fake_scoring_engine_conformance() -> None:
    check_scoring_engine_conformance(FakeScoringEngine())


def test_fake_detector_conformance() -> None:
    check_detector_conformance(FakeEntryDetector())


def test_fake_ingest_source_conformance() -> None:
    check_ingest_source_conformance(FakeIngestSource())


def test_fake_stage_fn_conformance() -> None:
    check_stage_fn_conformance(FakeStageFn())


def test_fake_delivery_conformance() -> None:
    check_delivery_conformance(FakeDelivery())


def test_fake_llm_serves_the_golden_research_payload() -> None:
    service = FakeLLMService()
    payload = ResearchTaskPayload(
        seed=GOLDEN_RESEARCH_SEED,
        call_site="R2",  # type: ignore[arg-type]
        prompt_version="12-v1",
        max_searches=3,
        max_tokens=8000,
    )
    result = service.complete(TaskKind.research_r2, payload, ResearchOutput)
    assert result.identity_status.value == "CONFIRMED"
    assert service.cost_report().total_cost > 0


def test_fake_llm_can_refuse_so_a_routing_chain_can_be_exercised() -> None:
    """A refusal advances the caller's chain; it is never retried internally (F3.13)."""
    service = FakeLLMService(refuse_tasks={TaskKind.research_r2})
    payload = ResearchTaskPayload(
        seed=GOLDEN_RESEARCH_SEED,
        call_site="R2",  # type: ignore[arg-type]
        prompt_version="12-v1",
        max_searches=3,
        max_tokens=8000,
    )
    with pytest.raises(LLMRefused):
        service.complete(TaskKind.research_r2, payload, ResearchOutput)


def test_fake_gates_can_be_told_to_reject() -> None:
    from mip_contracts.gates import RejectReason

    gates = FakeGates(
        passes=False,
        reasons=[RejectReason(code="source_url_blocklisted", detail="linkedin.com")],
    )
    check_gates_conformance(gates)


def test_fake_graph_with_a_tie_still_conforms() -> None:
    from mip_contracts.domain import TieEvidence, TieSummary
    from mip_contracts.enums import TieKind
    from mip_contracts.ids import PersonId
    from mip_contracts.testing.golden import HH_JORDAN

    graph = FakeGraph(
        ties={
            HH_JORDAN: [
                TieSummary(
                    member_id=PersonId("member-1"),
                    kind=TieKind.copresence,
                    normalized_weight=0.6,
                    evidence=TieEvidence(co_scans=10, days=6, seasons=1),
                )
            ]
        }
    )
    check_graph_conformance(graph)
    assert graph.strongest_member_tie(HH_JORDAN) is not None
