"""Self-tests for the issue #617 S2 replay corpus."""

from __future__ import annotations

from collections import Counter

from packages.orchestrator.tests.fixture_retrieval_replay import (
    ambiguous_claim_result,
    ambiguous_claim_run,
    build_retrieval_replay_fixture,
    independent_origin_confirmation_fixture,
    same_page_confirmation_fixture,
)

from mip_contracts.retrieval import (
    RetrievalCallEventKind,
    RetrievalCallStatus,
)
from mip_research.retrieval_interpretation import interpret_person_research_run


def test_retrieval_replay_fixture_seeds_all_four_call_states() -> None:
    fixture = build_retrieval_replay_fixture()
    assert Counter(call.status for call in fixture.calls) == Counter(
        {
            RetrievalCallStatus.completed: 1,
            RetrievalCallStatus.failed: 1,
            RetrievalCallStatus.outcome_unknown: 1,
            RetrievalCallStatus.intent_recorded: 1,
        }
    )
    assert Counter(result.outcome for result in fixture.results) == Counter(
        {RetrievalCallStatus.completed: 1, RetrievalCallStatus.failed: 1}
    )
    assert fixture.batch.total_calls == 4
    assert fixture.batch.completed_calls == 1
    assert fixture.batch.failed_calls == 1
    assert sum(event.kind is RetrievalCallEventKind.dispatch for event in fixture.events) == 3
    never = fixture.calls_by_status[RetrievalCallStatus.intent_recorded]
    assert all(
        event.call_id != never.call_id
        for event in fixture.events
        if event.kind is not RetrievalCallEventKind.call_intent
    )


def test_same_page_confirmation_fixture_is_not_independent() -> None:
    fixture = same_page_confirmation_fixture()

    assert fixture.source_urls[0] != fixture.source_urls[1]
    assert fixture.normalized_origins[0] == fixture.normalized_origins[1]
    claims = tuple(result.structured_output["claims"][0]["claim"] for result in fixture.results)  # type: ignore[index]
    assert len(set(claims)) == 2


def test_independent_confirmation_fixture_has_distinct_origins_and_content() -> None:
    fixture = independent_origin_confirmation_fixture()

    assert fixture.normalized_origins[0] != fixture.normalized_origins[1]
    assert len(set(fixture.source_urls)) == 2
    claims = tuple(result.structured_output["claims"][0]["claim"] for result in fixture.results)  # type: ignore[index]
    assert len(set(claims)) == 2
    for result in fixture.results:
        output = result.structured_output
        assert output is not None
        assert len(output["resolved_anchors"]) == 2
        assert {anchor["kind"] for anchor in output["resolved_anchors"]} == {
            "municipality",
            "employer",
        }


def test_ambiguous_fixture_preserves_nonempty_claims_for_the_identity_gate() -> None:
    request, result = ambiguous_claim_result()
    output = result.structured_output
    assert output is not None
    assert output["identity_status"] == "AMBIGUOUS"
    assert output["claims"]
    interpreted = interpret_person_research_run(request, result)
    assert interpreted.identity_status is not None
    assert interpreted.identity_status.value == "AMBIGUOUS"
    assert not interpreted.is_confirmation

    run = ambiguous_claim_run()
    assert run.identity_status is not None
    assert run.identity_status.value == "AMBIGUOUS"
    assert run.claims
