"""MVP step 4 AC: every step-0 golden fixture produces the expected verdict with the
expected named reasons.

The five clean runs (CONFIRMED, AMBIGUOUS, NOT_FOUND, truncated, refused) must pass —
including the three that found nothing, because "hard to find online" is not a fault and a
gate that rejected them would re-import the never-ABSENT failure through the back door
(F3.11/F3.12). The four adversarial runs must be rejected, each for the code it exists to
exercise.
"""

from __future__ import annotations

import pytest

from mip_contracts.enums import ReviewState
from mip_contracts.gates import GATE_REJECT_CODES, GateVerdict
from mip_contracts.testing import ADVERSARIAL_RESEARCH_RUNS, GOLDEN_RESEARCH_RUNS, InMemoryStore
from mip_contracts.testing.conformance import check_gates_conformance
from mip_gates import ReviewGates, persist_research_verdict


def codes(verdict: GateVerdict) -> set[str]:
    return {reason.code for reason in verdict.reasons}


def test_gates_conformance() -> None:
    check_gates_conformance(ReviewGates())


def test_the_component_satisfies_the_frozen_gates_protocol() -> None:
    from mip_contracts.gates import Gates

    assert isinstance(ReviewGates(), Gates)


@pytest.mark.parametrize("name", sorted(ADVERSARIAL_RESEARCH_RUNS))
def test_the_gate_never_raises_on_content(name: str) -> None:
    """Architecture C.7 — a verdict goes in and a verdict comes out. Gates raise on
    infrastructure only; a gate that threw on a malformed run would turn a bad model
    response into a pipeline outage."""
    fixture = ADVERSARIAL_RESEARCH_RUNS[name]
    assert isinstance(ReviewGates().review_research(fixture.record, []), GateVerdict)
    reviewed = ReviewGates().review_research(fixture.record, fixture.record.claims)
    assert isinstance(reviewed, GateVerdict)


@pytest.mark.parametrize("name", sorted(GOLDEN_RESEARCH_RUNS))
def test_every_clean_golden_run_passes_with_no_reasons(name: str) -> None:
    fixture = GOLDEN_RESEARCH_RUNS[name]
    verdict = ReviewGates().review_research(fixture.record, fixture.record.claims)
    assert verdict.passed is fixture.expected_gate_pass
    assert verdict.reasons == [], f"{name}: {codes(verdict)}"


@pytest.mark.parametrize("name", sorted(ADVERSARIAL_RESEARCH_RUNS))
def test_every_adversarial_run_is_rejected_for_its_named_reason(name: str) -> None:
    fixture = ADVERSARIAL_RESEARCH_RUNS[name]
    verdict = ReviewGates().review_research(fixture.record, fixture.record.claims)
    assert verdict.passed is fixture.expected_gate_pass
    assert set(fixture.expected_reject_codes) <= codes(verdict), (
        f"{name}: expected {fixture.expected_reject_codes}, got {sorted(codes(verdict))}"
    )
    assert codes(verdict) <= set(GATE_REJECT_CODES)


def test_a_synthetic_linkedin_source_url_passes_the_gate() -> None:
    """#465 (2026-08-29): A LinkedIn source URL passes the research review gate."""
    from mip_contracts.testing import PASS_LINKEDIN_SOURCE

    fixture = PASS_LINKEDIN_SOURCE
    assert "linkedin.com" in fixture.record.claims[0].source_url
    verdict = ReviewGates().review_research(fixture.record, fixture.record.claims)
    assert verdict.passed is True
    assert verdict.reasons == []


def test_a_rejected_run_persists_with_its_reasons_and_resolves_nothing() -> None:
    """Tech §8: "a rejected run persists with review_state='rejected' and its reasons;
    slots stay UNKNOWN." The rejection is the tuning backlog (F8.6), not a discard."""
    store = InMemoryStore()
    fixture = ADVERSARIAL_RESEARCH_RUNS["reject_missing_source_url"]
    verdict = ReviewGates().review_research(fixture.record, fixture.record.claims)

    reviewed = persist_research_verdict(store, fixture.record, verdict)

    assert reviewed.review_state is ReviewState.rejected
    assert any(reason.code == "claim_missing_source_url" for reason in reviewed.review_reasons)
    assert any(reason.detail for reason in reviewed.review_reasons)
    assert store.research_runs[fixture.record.run_id].review_state is ReviewState.rejected
    assert store.slots == {}, "a rejected run resolves nothing"


def test_a_passing_run_persists_as_passed() -> None:
    store = InMemoryStore()
    fixture = GOLDEN_RESEARCH_RUNS["confirmed_substantial"]
    verdict = ReviewGates().review_research(fixture.record, fixture.record.claims)

    reviewed = persist_research_verdict(store, fixture.record, verdict)

    assert reviewed.review_state is ReviewState.passed
    assert reviewed.review_reasons == []
