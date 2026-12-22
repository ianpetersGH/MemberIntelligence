from __future__ import annotations

from datetime import UTC, date, datetime

from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    ResearchClaimState,
    RunOutcome,
    TimeBasis,
)
from mip_contracts.ids import ClaimId, HouseholdId, RunId
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.retrieval import AdmittedRetrievalResult, DateBasis, RetrievedSource
from mip_watch.monitor import normalise_research_run, normalise_retrieval_result

NOW = datetime(2026, 9, 10, 12, tzinfo=UTC)


def _claim(**overrides: object) -> ResearchClaim:
    values: dict[str, object] = {
        "claim_id": ClaimId("claim-monitor"),
        "run_id": RunId("run-monitor"),
        "category": ClaimCategory.life_stage,
        "state": ResearchClaimState.CONFIRMED,
        "claim": "Casey was appointed chief executive.",
        "source_url": "https://example.test/appointment",
        "source_title": "Appointment",
        "source_date": date(2026, 9, 8),
        "date_status": DateStatus.dated,
        "confidence": ClaimConfidence.high,
    }
    values.update(overrides)
    return ResearchClaim(**values)


def _run(claims: list[ResearchClaim], **overrides: object) -> ResearchRunRecord:
    values: dict[str, object] = {
        "run_id": RunId("run-monitor"),
        "household_id": HouseholdId("household-monitor"),
        "call_site": CallSite.R4,
        "prompt_version": "12-v2.8",
        "identity_status": IdentityStatus.CONFIRMED,
        "outcome": RunOutcome.completed,
        "cache_key": "monitor-test",
        "claims": claims,
        "claims_returned": len(claims),
    }
    values.update(overrides)
    return ResearchRunRecord(**values)


def test_research_run_yields_one_observation_per_confirmed_sourced_claim() -> None:
    observations = normalise_research_run(_run([_claim()]), feed_id="monitor", first_seen_at=NOW)

    assert len(observations) == 1
    assert observations[0].time_basis is TimeBasis.source_dated_day
    assert observations[0].published_at == datetime(2026, 9, 8, tzinfo=UTC)


def test_dated_claim_is_source_dated_day_with_day_precision() -> None:
    observation = normalise_research_run(_run([_claim()]), feed_id="monitor", first_seen_at=NOW)[0]

    assert observation.time_basis is TimeBasis.source_dated_day
    assert observation.published_at == datetime(2026, 9, 8, 0, 0, tzinfo=UTC)


def test_contradicted_or_unsourced_claims_yield_no_observation() -> None:
    run = _run(
        [
            _claim(state=ResearchClaimState.CONTRADICTED),
            _claim(claim_id=ClaimId("unsourced"), source_url=""),
        ]
    )

    assert normalise_research_run(run, feed_id="monitor", first_seen_at=NOW) == ()


def test_retrieval_source_with_stated_date_is_published_stated_and_undated_is_first_seen_only() -> (
    None
):
    result = AdmittedRetrievalResult(
        sources=(
            RetrievedSource(
                url="https://example.test/stated",
                title="Stated",
                published_at=date(2026, 9, 9),
                date_basis=DateBasis.stated,
            ),
            RetrievedSource(url="https://example.test/undated", date_basis=DateBasis.undated),
        )
    )

    observations = normalise_retrieval_result(
        result,
        household_id=HouseholdId("household-monitor"),
        feed_id="monitor",
        first_seen_at=NOW,
    )

    assert [row.time_basis for row in observations] == [
        TimeBasis.published_stated,
        TimeBasis.first_seen_only,
    ]
