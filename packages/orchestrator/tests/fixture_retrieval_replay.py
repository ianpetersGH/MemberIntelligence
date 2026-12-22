"""Typed adversarial and replay corpus for issue #617 S2.

These builders carry no provider, store, or dispatch behavior.  They only provide
durable-contract-shaped rows for later admission, promotion, and replay tests.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    ResearchClaimState,
    RunOutcome,
)
from mip_contracts.ids import (
    ClaimId,
    HouseholdId,
    PersonId,
    ProfileId,
    RetrievalBatchId,
    RetrievalCallEventId,
    RetrievalCallId,
    RetrievalResultId,
    RunId,
)
from mip_contracts.research import ResearchClaim, ResearchRunRecord, ResearchSeed
from mip_contracts.retrieval import (
    AdmittedRetrievalResult,
    DateBasis,
    RetrievalBatch,
    RetrievalCall,
    RetrievalCallEvent,
    RetrievalCallEventKind,
    RetrievalCallResult,
    RetrievalCallStatus,
    RetrievalEventOutcome,
    RetrievalMode,
    RetrievalRequest,
    RetrievalTier,
    RetrievalUsage,
    RetrievedSource,
)
from mip_research.retrieval_request import build_person_research_request

NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
BATCH_ID = RetrievalBatchId("batch-617-s2-replay")
PROFILE_ID = ProfileId("profile-617-replay-jordan")
SAME_PAGE_URL = "https://identity.example.test/people/jordan-vale"
SAME_PAGE_URL_NORMALIZED_VARIANT = "http://www.identity.example.test/people/jordan-vale"
ORIGIN_A_URL = "https://registry.example.com/people/jordan-vale"
ORIGIN_B_URL = "https://press.example.org/profiles/jordan-vale"


def _request(idempotency_key: str) -> RetrievalRequest:
    return RetrievalRequest(
        objective="Replay issue 617 S2 retrieval call.",
        queries=("Jordan Vale public profile",),
        mode=RetrievalMode.search,
        tier=RetrievalTier.standard,
        idempotency_key=idempotency_key,
    )


def _checksum(character: str) -> str:
    return character * 64


@dataclass(frozen=True)
class RetrievalReplayFixture:
    """One batch containing every dispatch/reconciliation state required by S2."""

    batch: RetrievalBatch
    calls: tuple[RetrievalCall, ...]
    events: tuple[RetrievalCallEvent, ...]
    results: tuple[RetrievalCallResult, ...]

    @property
    def calls_by_status(self) -> dict[RetrievalCallStatus, RetrievalCall]:
        return {call.status: call for call in self.calls}


def build_retrieval_replay_fixture() -> RetrievalReplayFixture:
    calls_data = (
        ("completed", RetrievalCallStatus.completed),
        ("failed", RetrievalCallStatus.failed),
        ("unknown", RetrievalCallStatus.outcome_unknown),
        ("never", RetrievalCallStatus.intent_recorded),
    )
    calls: list[RetrievalCall] = []
    events: list[RetrievalCallEvent] = []
    results: list[RetrievalCallResult] = []
    for index, (label, status) in enumerate(calls_data, start=1):
        call_id = RetrievalCallId(f"call-617-s2-{label}")
        created_at = NOW + timedelta(minutes=index)
        calls.append(
            RetrievalCall(
                call_id=call_id,
                batch_id=BATCH_ID,
                subject_ref=f"profile-617-s2-{label}",
                repeat_ordinal=1,
                request=_request(f"idempotency-617-s2-{label}"),
                status=status,
                provider_name="parallel",
                created_at=created_at,
            )
        )
        events.append(
            RetrievalCallEvent(
                event_id=RetrievalCallEventId(f"event-617-s2-{label}-intent"),
                call_id=call_id,
                kind=RetrievalCallEventKind.call_intent,
                occurred_at=created_at,
            )
        )
        if status is RetrievalCallStatus.intent_recorded:
            continue
        events.append(
            RetrievalCallEvent(
                event_id=RetrievalCallEventId(f"event-617-s2-{label}-dispatch"),
                call_id=call_id,
                kind=RetrievalCallEventKind.dispatch,
                occurred_at=created_at + timedelta(seconds=1),
                provider_run_id=f"provider-run-617-s2-{label}",
            )
        )
        if status is RetrievalCallStatus.outcome_unknown:
            events.append(
                RetrievalCallEvent(
                    event_id=RetrievalCallEventId(f"event-617-s2-{label}-unknown"),
                    call_id=call_id,
                    kind=RetrievalCallEventKind.timeout,
                    occurred_at=created_at + timedelta(seconds=2),
                    provider_run_id=f"provider-run-617-s2-{label}",
                    outcome=RetrievalEventOutcome.outcome_unknown,
                )
            )
            continue
        outcome = (
            RetrievalEventOutcome.ok
            if status is RetrievalCallStatus.completed
            else RetrievalEventOutcome.provider_failed
        )
        events.append(
            RetrievalCallEvent(
                event_id=RetrievalCallEventId(f"event-617-s2-{label}-terminal"),
                call_id=call_id,
                kind=RetrievalCallEventKind.terminal,
                occurred_at=created_at + timedelta(seconds=2),
                provider_run_id=f"provider-run-617-s2-{label}",
                outcome=outcome,
            )
        )
        results.append(
            RetrievalCallResult(
                result_id=RetrievalResultId(f"result-617-s2-{label}"),
                call_id=call_id,
                outcome=status,
                usage=RetrievalUsage(computed_cost=Decimal("0.01")),
                provider_run_id=f"provider-run-617-s2-{label}",
                recorded_at=created_at + timedelta(seconds=3),
            )
        )

    batch = RetrievalBatch(
        batch_id=BATCH_ID,
        manifest_checksum=_checksum("a"),
        config_version="fixture-2026-09-08",
        config_checksum=_checksum("b"),
        pricing_version="fixture-pricing-2026-09-08",
        pricing_checksum=_checksum("c"),
        schema_version="fixture-schema-1",
        schema_checksum=_checksum("d"),
        requested_ceiling=4,
        created_at=NOW,
        sealed_at=NOW + timedelta(seconds=1),
        total_calls=4,
        completed_calls=1,
        failed_calls=1,
        computed_cost=Decimal("0.02"),
    )
    return RetrievalReplayFixture(
        batch=batch,
        calls=tuple(calls),
        events=tuple(events),
        results=tuple(results),
    )


@dataclass(frozen=True)
class ConfirmationReplayFixture:
    """Two typed confirming retrieval results for one profile."""

    profile_id: ProfileId
    request: RetrievalRequest
    results: tuple[AdmittedRetrievalResult, AdmittedRetrievalResult]
    source_urls: tuple[str, str]

    @property
    def normalized_origins(self) -> tuple[str, str]:
        first, second = self.source_urls
        return (
            (urlsplit(first).hostname or "").casefold().removeprefix("www."),
            (urlsplit(second).hostname or "").casefold().removeprefix("www."),
        )


def _confirmation_result(
    *,
    source_url: str,
    claim: str,
    run_label: str,
) -> AdmittedRetrievalResult:
    source = RetrievedSource(
        url=source_url,
        title=f"Jordan Vale public record ({run_label})",
        excerpts=(claim,),
        date_basis=DateBasis.undated,
    )
    output: dict[str, Any] = {
        "identity_status": "CONFIRMED",
        "identity_anchors_used": ["name", "employer"],
        "resolved_anchors": [
            {
                "kind": "municipality",
                "value": "Alderbrook, NY",
                "source_url": source_url,
                "source_date": "undated",
            },
            {
                "kind": "employer",
                "value": "Vale Civic Works",
                "source_url": source_url,
                "source_date": "undated",
            },
        ],
        "claims": [
            {
                "category": "career",
                "state": "CONFIRMED",
                "claim": claim,
                "source_url": source_url,
                "source_date": "undated",
                "confidence": "high",
                "anchors": ["name", "employer"],
                "slot": "exec_or_founder_role",
            }
        ],
        "unknowns": [],
        "contradictions": [],
        "sources_checked_but_empty": [],
        "narrative": claim,
    }
    return AdmittedRetrievalResult(
        sources=(source,),
        structured_output=output,
        usage=RetrievalUsage(computed_cost=Decimal("0.01")),
    )


def same_page_confirmation_fixture() -> ConfirmationReplayFixture:
    """Two confirming runs with distinct content but one shared page."""

    request = build_person_research_request(
        ResearchSeed(
            name="Jordan Vale",
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="40s",
            occupation_hint="Vale Civic Works",
        ),
        repeat_ordinal=1,
    )
    return ConfirmationReplayFixture(
        profile_id=PROFILE_ID,
        request=request,
        results=(
            _confirmation_result(
                source_url=SAME_PAGE_URL,
                claim="Jordan Vale founded Vale Civic Works.",
                run_label="same-page-first",
            ),
            _confirmation_result(
                source_url=SAME_PAGE_URL_NORMALIZED_VARIANT,
                claim="Jordan Vale serves as Vale Civic Works managing director.",
                run_label="same-page-second",
            ),
        ),
        source_urls=(SAME_PAGE_URL, SAME_PAGE_URL_NORMALIZED_VARIANT),
    )


def independent_origin_confirmation_fixture() -> ConfirmationReplayFixture:
    """Two confirming runs with two distinct registrable source origins."""

    request = build_person_research_request(
        ResearchSeed(
            name="Jordan Vale",
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="40s",
            occupation_hint="Vale Civic Works",
        ),
        repeat_ordinal=1,
    )
    return ConfirmationReplayFixture(
        profile_id=PROFILE_ID,
        request=request,
        results=(
            _confirmation_result(
                source_url=ORIGIN_A_URL,
                claim="Jordan Vale founded Vale Civic Works in Alderbrook.",
                run_label="origin-a",
            ),
            _confirmation_result(
                source_url=ORIGIN_B_URL,
                claim="Jordan Vale leads Vale Civic Works from Alderbrook.",
                run_label="origin-b",
            ),
        ),
        source_urls=(ORIGIN_A_URL, ORIGIN_B_URL),
    )


def ambiguous_claim_result() -> tuple[RetrievalRequest, AdmittedRetrievalResult]:
    """A valid-shaped ambiguous response that still carries a non-empty claim list."""

    request = build_person_research_request(
        ResearchSeed(
            name="Jordan Vale",
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="40s",
            occupation_hint="Vale Civic Works",
        ),
        repeat_ordinal=1,
    )
    source_url = "https://ambiguous.example.test/jordan-vale"
    result = AdmittedRetrievalResult(
        sources=(RetrievedSource(url=source_url, date_basis=DateBasis.undated),),
        structured_output={
            "identity_status": "AMBIGUOUS",
            "identity_anchors_used": ["name"],
            "ambiguous_candidates": ["Jordan Vale of Alderbrook", "Jordan Vale of Albany"],
            "resolved_anchors": [],
            "claims": [
                {
                    "category": "career",
                    "state": "CONFIRMED",
                    "claim": "Jordan Vale founded Vale Civic Works.",
                    "source_url": source_url,
                    "source_date": "undated",
                    "confidence": "high",
                    "anchors": ["name"],
                    "slot": "exec_or_founder_role",
                }
            ],
            "unknowns": [],
            "contradictions": [],
            "sources_checked_but_empty": [],
            "narrative": "",
        },
    )
    return request, result


def ambiguous_claim_run() -> ResearchRunRecord:
    """A persisted AMBIGUOUS run with a non-empty claim for mapper gate tests."""

    run_id = RunId("run-617-s2-ambiguous")
    claim = ResearchClaim(
        claim_id=ClaimId("claim-617-s2-ambiguous"),
        run_id=run_id,
        category=ClaimCategory.career,
        state=ResearchClaimState.CONFIRMED,
        claim="Jordan Vale founded Vale Civic Works.",
        source_url="https://ambiguous.example.test/jordan-vale",
        source_date=datetime(2026, 9, 1, tzinfo=UTC).date(),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        anchors=["name"],
        slot="exec_or_founder_role",
    )
    return ResearchRunRecord(
        run_id=run_id,
        household_id=HouseholdId("household-617-s2-ambiguous"),
        profile_id=ProfileId("profile-617-s2-ambiguous"),
        person_id=PersonId("person-617-s2-ambiguous"),
        call_site=CallSite.RETRIEVAL,
        prompt_version="3",
        model=None,
        gateway="parallel",
        identity_status=IdentityStatus.AMBIGUOUS,
        identity_anchors_used=["name"],
        ambiguous_candidates=["Jordan Vale of Alderbrook", "Jordan Vale of Albany"],
        outcome=RunOutcome.completed,
        claims=[claim],
        claims_returned=1,
        claims_mapped=0,
        cache_key="fixture:617:s2:ambiguous",
        narrative="The identity remains ambiguous despite a non-empty claim payload.",
    )


RETRIEVAL_REPLAY_FIXTURE = build_retrieval_replay_fixture()


__all__ = [
    "BATCH_ID",
    "NOW",
    "ORIGIN_A_URL",
    "ORIGIN_B_URL",
    "PROFILE_ID",
    "RETRIEVAL_REPLAY_FIXTURE",
    "SAME_PAGE_URL",
    "SAME_PAGE_URL_NORMALIZED_VARIANT",
    "ConfirmationReplayFixture",
    "RetrievalReplayFixture",
    "ambiguous_claim_result",
    "ambiguous_claim_run",
    "build_retrieval_replay_fixture",
    "independent_origin_confirmation_fixture",
    "same_page_confirmation_fixture",
]
