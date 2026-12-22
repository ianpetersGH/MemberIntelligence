"""No-DSN proofs for the retrieval promotion reader and primary transaction."""

from __future__ import annotations

import hashlib
import io
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest
from packages.orchestrator.tests.fixture_retrieval_replay import (
    ConfirmationReplayFixture,
    independent_origin_confirmation_fixture,
    same_page_confirmation_fixture,
)

from mip_contracts.bootstrap_research import (
    BootstrapAttemptOutcome,
    BootstrapResearchAttemptResult,
)
from mip_contracts.domain import Person
from mip_contracts.enums import (
    CallSite,
    IdentityStatus,
    PersonKind,
    ReviewState,
    RunOutcome,
)
from mip_contracts.gates import GateVerdict, RejectReason
from mip_contracts.ids import (
    HouseholdId,
    ModelRef,
    PersonId,
    ProfileId,
    RetrievalBatchId,
    RetrievalCallId,
    RetrievalResultId,
    RunId,
)
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.research import ResearchRunRecord, ResearchSeed
from mip_contracts.retrieval import (
    AdmittedRetrievalResult,
    DateBasis,
    RetrievalArtifactReference,
    RetrievalArtifactRole,
    RetrievalBatch,
    RetrievalCall,
    RetrievalCallResult,
    RetrievalCallStatus,
    RetrievalUsage,
    RetrievedSource,
)
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.cli import main
from mip_orchestrator.retrieval_promotion import (
    ProfileRetrievalRuns,
    _claims,
    promote_retrieval_batch,
    promote_retrieval_evidence,
    promote_retrieval_evidence_for_profile,
    promotions_report,
    read_batch_for_promotion,
)
from mip_research import mvp_research_config
from mip_research.retrieval_request import build_person_research_request

NOW = datetime(2026, 9, 3, 18, 0, tzinfo=UTC)


def test_v2_3_typed_claims_carry_through_promotion_without_inventing_relationships() -> None:
    raw_claims = [
        {
            "category": "contact",
            "state": "CONFIRMED",
            "claim": "The firm directory lists jordan@example.org.",
            "source_url": "https://example.test/directory",
            "source_date": "2026-09-08",
            "confidence": "high",
            "contact": {"kind": "email", "value": "jordan@example.org", "label": "firm"},
        },
        {
            "category": "family",
            "state": "CONFIRMED",
            "claim": "The source identifies River Example as Jordan Example's spouse.",
            "source_url": "https://example.test/profile",
            "source_date": "undated",
            "confidence": "high",
            "family": {
                "related_person_name": "River Example",
                "relationship_type": "SPOUSE",
                "direction": "related_is",
            },
        },
        {
            "category": "family",
            "state": "CONFIRMED",
            "claim": "Jordan Example attended the event with River Example.",
            "source_url": "https://example.test/event",
            "source_date": "undated",
            "confidence": "medium",
        },
    ]
    result = AdmittedRetrievalResult(
        structured_output={"claims": raw_claims},
        usage=RetrievalUsage(computed_cost=Decimal("0.01")),
    )
    interpretation = SimpleNamespace(result=result)
    row = ProfileRetrievalRuns(
        profile_id=ProfileId("profile-typed"),
        calls=(),
        interpretations=(interpretation,),
        failed_calls=(),
        union=SimpleNamespace(confirmations=(interpretation,)),
        computed_cost=Decimal("0.01"),
    )

    claims = _claims(row, RunId("run-v23-typed"))

    assert claims[0].contact is not None and claims[0].contact.value == "jordan@example.org"
    assert claims[1].family is not None
    assert claims[1].family.relationship_type.value == "SPOUSE"
    assert claims[1].family.direction == "related_is"
    assert claims[2].family is None


class _Vault:
    def __init__(self, payloads: dict[str, bytes]) -> None:
        self.root = Path("/fixture/retrieval-vault")
        self.payloads = payloads
        self.read_paths: list[Path] = []

    def read(self, path: Path) -> bytes:
        self.read_paths.append(path)
        assert "retrieval-admitted" in path.parts
        assert "retrieval-raw" not in path.parts
        return self.payloads[path.name]

    def read_raw_artifact(self, _artifact_id: str) -> bytes:
        raise AssertionError("raw vault namespace must never be opened")


class _RetrievalStore:
    def __init__(
        self,
        batch: RetrievalBatch,
        calls: tuple[RetrievalCall, ...],
        results: dict[str, RetrievalCallResult],
    ) -> None:
        self._batch = batch
        self._calls = calls
        self._results = results
        self._quarantine_counts: dict[str, int] = {}
        self.read_only = False

    @contextmanager
    def read_only_transaction(self) -> Iterator[_RetrievalStore]:
        self.read_only = True
        yield self
        self.read_only = False

    def batch(self, _batch_id: RetrievalBatchId) -> RetrievalBatch:
        assert self.read_only
        return self._batch

    def batch_calls(self, _batch_id: RetrievalBatchId) -> tuple[RetrievalCall, ...]:
        assert self.read_only
        return self._calls

    def call_result(self, call_id: str) -> RetrievalCallResult | None:
        assert self.read_only
        return self._results.get(str(call_id))

    def quarantine_count(self, call_id: str) -> int:
        assert self.read_only
        return self._quarantine_counts.get(str(call_id), 0)

    def quarantine_records(self, _call_id: str) -> tuple[()]:
        raise AssertionError("promotion must never materialize quarantine rows")

    def append_call_event(self, *_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("retrieval store write reached")

    append_call_intent = append_call_event
    record_result = append_call_event

    def close(self) -> None:
        pass


def _output(*, confirmed: bool, source_url: str = "https://example.test/bio") -> dict[str, Any]:
    return {
        "identity_status": "CONFIRMED" if confirmed else "AMBIGUOUS",
        "identity_anchors_used": ["name", "employer"] if confirmed else ["name"],
        "ambiguous_candidates": [] if confirmed else ["candidate one", "candidate two"],
        "resolved_anchors": (
            [
                {
                    "kind": "employer",
                    "value": "Example Widgets",
                    "source_url": source_url,
                    "source_date": "undated",
                }
            ]
            if confirmed
            else []
        ),
        "claims": (
            [
                {
                    "category": "career",
                    "state": "CONFIRMED",
                    "claim": "Jordan Example founded Example Widgets.",
                    "source_url": source_url,
                    "source_date": "undated",
                    "confidence": "high",
                    "anchors": ["name", "employer"],
                    "slot": "business_owner",
                }
            ]
            if confirmed
            else []
        ),
        "unknowns": [],
        "contradictions": [],
        "sources_checked_but_empty": [],
        "narrative": "",
    }


def _fixture() -> tuple[_RetrievalStore, _Vault]:
    batch_id = RetrievalBatchId("batch-promotion-test")
    calls: list[RetrievalCall] = []
    results: dict[str, RetrievalCallResult] = {}
    payloads: dict[str, bytes] = {}
    for profile_id, confirmed in (("profile-a", True), ("profile-b", False)):
        request = build_person_research_request(
            ResearchSeed(
                name="Jordan Example",
                spouse_name=None,
                municipality="Brackett, NY",
                age_band="40s",
                occupation_hint="Example Widgets",
            ),
            repeat_ordinal=1,
        )
        call_id = RetrievalCallId(f"call-{profile_id}")
        admitted = AdmittedRetrievalResult(
            sources=(
                RetrievedSource(url="https://example.test/bio", date_basis=DateBasis.undated),
            ),
            structured_output=_output(confirmed=confirmed),
            usage=RetrievalUsage(computed_cost=Decimal("0.40")),
        )
        payload = admitted.model_dump_json().encode()
        checksum = hashlib.sha256(payload).hexdigest()
        reference = RetrievalArtifactReference(
            artifact_id=f"admitted-{call_id}-{checksum[:12]}",
            role=RetrievalArtifactRole.admitted,
            checksum=checksum,
            byte_size=len(payload),
        )
        calls.append(
            RetrievalCall(
                call_id=call_id,
                batch_id=batch_id,
                subject_ref=profile_id,
                repeat_ordinal=1,
                request=request,
                status=RetrievalCallStatus.completed,
                provider_name="parallel",
                created_at=NOW,
            )
        )
        results[call_id] = RetrievalCallResult(
            result_id=RetrievalResultId(f"result-{profile_id}"),
            call_id=call_id,
            outcome=RetrievalCallStatus.completed,
            usage=RetrievalUsage(computed_cost=Decimal("0.40")),
            admitted_artifacts=(reference,),
            recorded_at=NOW,
        )
        payloads[f"{checksum[:12]}.enc"] = payload
    batch = RetrievalBatch(
        batch_id=batch_id,
        manifest_checksum="a" * 64,
        config_version="1",
        config_checksum="b" * 64,
        pricing_version="1",
        pricing_checksum="c" * 64,
        schema_version="2",
        schema_checksum="d" * 64,
        requested_ceiling=2,
        created_at=NOW,
        sealed_at=NOW,
        total_calls=2,
        completed_calls=2,
        computed_cost=Decimal("0.80"),
    )
    return _RetrievalStore(batch, tuple(calls), results), _Vault(payloads)


def _confirmation_fixture(
    fixture: ConfirmationReplayFixture,
) -> tuple[_RetrievalStore, _Vault]:
    """Adapt S2's sealed confirmation rows without calling a provider."""
    batch_id = RetrievalBatchId("batch-617-s6-confirmation")
    calls: list[RetrievalCall] = []
    results: dict[str, RetrievalCallResult] = {}
    payloads: dict[str, bytes] = {}
    for index, fixture_result in enumerate(fixture.results, start=1):
        output = fixture_result.structured_output
        assert isinstance(output, dict)
        admitted = fixture_result.model_copy(
            update={"structured_output": {**output, "narrative": ""}}
        )
        call_id = RetrievalCallId(f"call-617-s6-{index}")
        payload = admitted.model_dump_json().encode()
        checksum = hashlib.sha256(payload).hexdigest()
        reference = RetrievalArtifactReference(
            artifact_id=f"admitted-{call_id}-{checksum[:12]}",
            role=RetrievalArtifactRole.admitted,
            checksum=checksum,
            byte_size=len(payload),
        )
        calls.append(
            RetrievalCall(
                call_id=call_id,
                batch_id=batch_id,
                subject_ref=str(fixture.profile_id),
                repeat_ordinal=index,
                request=fixture.request,
                status=RetrievalCallStatus.completed,
                provider_name="parallel",
                created_at=NOW,
            )
        )
        results[str(call_id)] = RetrievalCallResult(
            result_id=RetrievalResultId(f"result-617-s6-{index}"),
            call_id=call_id,
            outcome=RetrievalCallStatus.completed,
            usage=RetrievalUsage(computed_cost=Decimal("0.01")),
            admitted_artifacts=(reference,),
            recorded_at=NOW,
        )
        payloads[f"{checksum[:12]}.enc"] = payload
    batch = RetrievalBatch(
        batch_id=batch_id,
        manifest_checksum="a" * 64,
        config_version="1",
        config_checksum="b" * 64,
        pricing_version="1",
        pricing_checksum="c" * 64,
        schema_version="2",
        schema_checksum="d" * 64,
        requested_ceiling=len(calls),
        created_at=NOW,
        sealed_at=NOW,
        total_calls=len(calls),
        completed_calls=len(calls),
        computed_cost=Decimal("0.01") * len(calls),
    )
    return _RetrievalStore(batch, tuple(calls), results), _Vault(payloads)


def _primary(
    profile_ids: tuple[str, ...] = ("profile-a", "profile-b"),
    *,
    store: InMemoryStore | None = None,
) -> InMemoryStore:
    store = store or InMemoryStore()
    for profile_id in profile_ids:
        suffix = profile_id.removeprefix("profile-")
        household = HouseholdId(f"household-{suffix}")
        person = PersonId(f"person-{suffix}")
        profile = ProfileId(profile_id)
        store.create_household(
            household,
            f"Household {suffix}",
            people=[
                Person(
                    person_id=person,
                    household_id=household,
                    full_name=f"Jordan {suffix}",
                    kind=PersonKind.member,
                )
            ],
        )
        store.instantiate_profile(
            PersonProfile(
                profile_id=profile,
                household_id=household,
                person_id=person,
                display_name=f"Jordan {suffix}",
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref="fixture",
                instantiated_at=NOW - timedelta(days=30),
            )
        )
        store.record_profile_research_posture(
            str(profile),
            ProfileResearchPosture.ambiguous,
            attempted_at=NOW - timedelta(days=2),
            next_refresh_due_at=NOW + timedelta(days=178),
        )
        store.persist(
            ResearchRunRecord(
                run_id=RunId(f"run-r2-{suffix}"),
                household_id=household,
                profile_id=profile,
                person_id=person,
                call_site=CallSite.R2,
                prompt_version="12-v2.7",
                model=ModelRef("fixture/model"),
                identity_status=IdentityStatus.AMBIGUOUS,
                ambiguous_candidates=["candidate one", "candidate two"],
                outcome=RunOutcome.completed,
                review_state=ReviewState.passed,
                cache_key=f"{household}|profile:{profile}|R2|fixture",
                completed_at=NOW - timedelta(days=2),
            )
        )
    return store


def _large_fixture(count: int) -> tuple[_RetrievalStore, _Vault, tuple[str, ...]]:
    retrieval, vault = _fixture()
    prototype_call = retrieval._calls[0]
    prototype_result = retrieval._results[str(prototype_call.call_id)]
    profile_ids = tuple(f"profile-{index:03d}" for index in range(count))
    calls = []
    results = {}
    for index, profile_id in enumerate(profile_ids):
        call_id = RetrievalCallId(f"call-{index:03d}")
        reference = prototype_result.admitted_artifacts[0].model_copy(
            update={
                "artifact_id": (
                    f"admitted-{call_id}-{prototype_result.admitted_artifacts[0].checksum[:12]}"
                )
            }
        )
        calls.append(
            prototype_call.model_copy(
                update={
                    "call_id": call_id,
                    "batch_id": RetrievalBatchId("batch-large"),
                    "subject_ref": profile_id,
                }
            )
        )
        results[str(call_id)] = prototype_result.model_copy(
            update={
                "result_id": RetrievalResultId(f"result-{index:03d}"),
                "call_id": call_id,
                "admitted_artifacts": (reference,),
            }
        )
    batch = retrieval._batch.model_copy(
        update={
            "batch_id": RetrievalBatchId("batch-large"),
            "requested_ceiling": count,
            "total_calls": count,
            "completed_calls": count,
            "computed_cost": Decimal("0.40") * count,
        }
    )
    return _RetrievalStore(batch, tuple(calls), results), vault, profile_ids


class _FailingPrimary(InMemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.promotion_appends = 0

    def append_retrieval_promotion(self, promotion: Any) -> Any:
        self.promotion_appends += 1
        if self.promotion_appends == 2:
            raise RuntimeError("forced final-ledger failure")
        return super().append_retrieval_promotion(promotion)


def test_reader_authenticates_only_admitted_artifacts_and_refuses_checksum_mismatch() -> None:
    retrieval, vault = _fixture()
    retrieval._quarantine_counts[str(retrieval._calls[0].call_id)] = 2
    rows = read_batch_for_promotion(
        retrieval_store=retrieval,
        retrieval_vault=vault,
        batch_id="batch-promotion-test",
    )
    assert [str(row.profile_id) for row in rows] == ["profile-a", "profile-b"]
    assert rows[0].union.is_confirmed
    assert not rows[1].union.is_confirmed
    assert rows[0].quarantine_count == 2
    assert all("retrieval-admitted" in path.parts for path in vault.read_paths)

    first_name = next(iter(vault.payloads))
    vault.payloads[first_name] += b"tampered"
    with pytest.raises(ValueError, match="byte size mismatch"):
        read_batch_for_promotion(
            retrieval_store=retrieval,
            retrieval_vault=vault,
            batch_id="batch-promotion-test",
        )


def test_reader_fails_closed_without_a_read_only_transaction_surface() -> None:
    retrieval, vault = _fixture()
    incomplete: Any = SimpleNamespace(
        batch=retrieval.batch,
        batch_calls=retrieval.batch_calls,
        call_result=retrieval.call_result,
        quarantine_count=retrieval.quarantine_count,
    )
    with pytest.raises(ValueError, match="requires a store with read_only_transaction"):
        read_batch_for_promotion(
            retrieval_store=incomplete,
            retrieval_vault=vault,
            batch_id="batch-promotion-test",
        )
    assert vault.read_paths == []


@pytest.mark.parametrize(
    "terminal_status", (RetrievalCallStatus.failed, RetrievalCallStatus.cancelled)
)
def test_reader_requires_a_persisted_result_for_every_terminal_call(
    terminal_status: RetrievalCallStatus,
) -> None:
    retrieval, vault = _fixture()
    call = retrieval._calls[1].model_copy(update={"status": terminal_status})
    retrieval._calls = (retrieval._calls[0], call)
    del retrieval._results[str(call.call_id)]
    with pytest.raises(ValueError, match="terminal retrieval call lacks a persisted result row"):
        read_batch_for_promotion(
            retrieval_store=retrieval,
            retrieval_vault=vault,
            batch_id="batch-promotion-test",
        )


@pytest.mark.parametrize(
    "sealed,status,error",
    (
        (False, RetrievalCallStatus.completed, "not sealed"),
        (True, RetrievalCallStatus.outcome_unknown, "reconcile"),
    ),
)
def test_reader_refuses_unsealed_and_uncertain_batches(
    sealed: bool, status: RetrievalCallStatus, error: str
) -> None:
    retrieval, vault = _fixture()
    retrieval._batch = retrieval._batch.model_copy(update={"sealed_at": NOW if sealed else None})
    retrieval._calls = (
        retrieval._calls[0].model_copy(update={"status": status}),
        *retrieval._calls[1:],
    )
    with pytest.raises(ValueError, match=error):
        read_batch_for_promotion(
            retrieval_store=retrieval,
            retrieval_vault=vault,
            batch_id="batch-promotion-test",
        )


def test_from_retrieval_is_atomic_idempotent_and_preserves_posture() -> None:
    retrieval, vault = _fixture()
    primary = _primary()
    result = promote_retrieval_batch(
        store=primary,
        retrieval_store=retrieval,
        retrieval_vault=vault,
        batch_id="batch-promotion-test",
        operator="operator@test",
        decision_ref="issue-525",
        now=lambda: NOW,
    )
    assert result.as_dict()["dispositions"] == {"anchored": 1, "unconfirmed": 1}
    assert len(result.rerun_batches) == 1
    assert [str(row.profile_id) for row in result.rerun_batches[0].profiles] == ["profile-a"]
    profile_a = primary.profile(ProfileId("profile-a"))
    assert profile_a is not None
    assert profile_a.research_posture is ProfileResearchPosture.ambiguous
    assert primary.latest_profile_run(ProfileId("profile-a"), CallSite.RETRIEVAL) is not None
    assert primary.latest_profile_run(ProfileId("profile-b"), CallSite.RETRIEVAL) is not None
    assert promotions_report(primary, "batch-promotion-test")["anchors_by_class"] == {
        "occupation_hint": 1
    }

    rerun = promote_retrieval_batch(
        store=primary,
        retrieval_store=retrieval,
        retrieval_vault=vault,
        batch_id="batch-promotion-test",
        operator="operator@test",
        decision_ref="issue-525",
        now=lambda: NOW + timedelta(hours=1),
    )
    assert rerun.as_dict()["already_promoted"] == 2
    assert rerun.rerun_batches == ()
    assert len(primary.retrieval_promotions_for_batch("batch-promotion-test")) == 2


def test_two_runs_citing_one_page_are_not_independent_and_seal_a_rerun() -> None:
    retrieval, vault = _confirmation_fixture(same_page_confirmation_fixture())
    primary = _primary(("profile-617-replay-jordan",))

    result = promote_retrieval_batch(
        store=primary,
        retrieval_store=retrieval,
        retrieval_vault=vault,
        batch_id="batch-617-s6-confirmation",
        operator="operator@test",
        decision_ref="issue-617-s6",
        now=lambda: NOW,
    )

    assert result.as_dict()["dispositions"] == {"anchored": 1}
    assert len(result.rerun_batches) == 1
    assert result.profiles[0].rerun_batch_id == result.rerun_batches[0].batch_id


def test_independent_origins_skip_rerun_and_are_directly_evidence_promotable() -> None:
    retrieval, vault = _confirmation_fixture(independent_origin_confirmation_fixture())
    primary = _primary(("profile-617-replay-jordan",))

    result = promote_retrieval_batch(
        store=primary,
        retrieval_store=retrieval,
        retrieval_vault=vault,
        batch_id="batch-617-s6-confirmation",
        operator="operator@test",
        decision_ref="issue-617-s6",
        now=lambda: NOW,
    )
    promotion = primary.retrieval_promotion_for(
        "batch-617-s6-confirmation", ProfileId("profile-617-replay-jordan")
    )

    assert result.as_dict()["dispositions"] == {"independently_confirmed": 1}
    assert result.rerun_batches == ()
    assert result.profiles[0].reasons == (
        "independent source origin pair: example.com <> example.org",
    )
    assert promotion is not None and promotion.rerun_batch_id is None
    direct = promote_retrieval_evidence_for_profile(
        store=primary,
        config=mvp_research_config(),
        llm=object(),
        gates=_EvidenceGates(),
        promotion=promotion,
        now=lambda: NOW + timedelta(hours=1),
    )
    assert direct.status == "promoted"


def test_independent_promotion_replay_never_plans_a_second_rerun() -> None:
    retrieval, vault = _confirmation_fixture(independent_origin_confirmation_fixture())
    primary = _primary(("profile-617-replay-jordan",))
    first = promote_retrieval_batch(
        store=primary,
        retrieval_store=retrieval,
        retrieval_vault=vault,
        batch_id="batch-617-s6-confirmation",
        operator="operator@test",
        decision_ref="issue-617-s6",
        now=lambda: NOW,
    )
    replay = promote_retrieval_batch(
        store=primary,
        retrieval_store=retrieval,
        retrieval_vault=vault,
        batch_id="batch-617-s6-confirmation",
        operator="operator@test",
        decision_ref="issue-617-s6",
        now=lambda: NOW + timedelta(hours=1),
    )

    assert first.rerun_batches == replay.rerun_batches == ()
    assert replay.profiles[0].disposition == "independently_confirmed"
    assert replay.profiles[0].already_promoted


def test_v1_and_failed_calls_persist_auditable_runs_without_anchors() -> None:
    retrieval, vault = _fixture()
    v1_call = retrieval._calls[0]
    v1_request = build_person_research_request(
        ResearchSeed(
            name="Jordan Example",
            spouse_name=None,
            municipality="Brackett, NY",
            age_band="40s",
            occupation_hint="Example Widgets",
        ),
        repeat_ordinal=1,
        version="1",
    )
    v1_output = _output(confirmed=True)
    v1_output.pop("resolved_anchors")
    admitted = AdmittedRetrievalResult(
        sources=(RetrievedSource(url="https://example.test/bio", date_basis=DateBasis.undated),),
        structured_output=v1_output,
        usage=RetrievalUsage(computed_cost=Decimal("0.40")),
    )
    payload = admitted.model_dump_json().encode()
    digest = hashlib.sha256(payload).hexdigest()
    reference = RetrievalArtifactReference(
        artifact_id=f"admitted-{v1_call.call_id}-{digest[:12]}",
        role=RetrievalArtifactRole.admitted,
        checksum=digest,
        byte_size=len(payload),
    )
    failed_call = retrieval._calls[1].model_copy(update={"status": RetrievalCallStatus.failed})
    retrieval._calls = (v1_call.model_copy(update={"request": v1_request}), failed_call)
    retrieval._results[str(v1_call.call_id)] = retrieval._results[str(v1_call.call_id)].model_copy(
        update={"admitted_artifacts": (reference,)}
    )
    retrieval._results[str(failed_call.call_id)] = retrieval._results[
        str(failed_call.call_id)
    ].model_copy(update={"outcome": RetrievalCallStatus.failed, "admitted_artifacts": ()})
    vault.payloads[f"{digest[:12]}.enc"] = payload

    primary = _primary()
    result = promote_retrieval_batch(
        store=primary,
        retrieval_store=retrieval,
        retrieval_vault=vault,
        batch_id="batch-promotion-test",
        operator="operator@test",
        decision_ref="issue-525",
        now=lambda: NOW,
    )
    assert result.as_dict()["dispositions"] == {"no_anchor": 1, "unconfirmed": 1}
    assert result.rerun_batches == ()
    run_v1 = primary.latest_profile_run(ProfileId("profile-a"), CallSite.RETRIEVAL)
    failed_run = primary.latest_profile_run(ProfileId("profile-b"), CallSite.RETRIEVAL)
    assert run_v1 is not None and run_v1.prompt_version == "retrieval-request-v1"
    assert len(run_v1.claims) == 1
    assert failed_run is not None and failed_run.searches_used == 0
    assert failed_run.cost == Decimal("0.40")
    failed_promotion = primary.retrieval_promotion_for(
        "batch-promotion-test", ProfileId("profile-b")
    )
    assert failed_promotion is not None
    assert failed_promotion.reasons == ("call call-profile-b: failed",)


def test_reachability_never_constructs_provider_or_dispatch_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mip_retrieval.providers.parallel import ParallelProvider
    from mip_retrieval.providers.parallel_search import ParallelSearchProvider
    from mip_retrieval.providers.parallel_task import ParallelTaskProvider
    from mip_retrieval.service import ConfiguredRetrievalService

    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("provider/service construction is unreachable")

    for cls in (
        ConfiguredRetrievalService,
        ParallelProvider,
        ParallelSearchProvider,
        ParallelTaskProvider,
    ):
        monkeypatch.setattr(cls, "__init__", forbidden)
    monkeypatch.setattr(ConfiguredRetrievalService, "run", forbidden)

    retrieval, vault = _fixture()
    result = promote_retrieval_batch(
        store=_primary(),
        retrieval_store=retrieval,
        retrieval_vault=vault,
        batch_id="batch-promotion-test",
        operator="operator@test",
        decision_ref="issue-525",
        now=lambda: NOW,
    )
    assert result.as_dict()["dispositions"]["anchored"] == 1


def test_fifty_one_anchors_make_deterministic_fifty_plus_one_batches() -> None:
    retrieval, vault, profile_ids = _large_fixture(51)
    result = promote_retrieval_batch(
        store=_primary(profile_ids),
        retrieval_store=retrieval,
        retrieval_vault=vault,
        batch_id="batch-large",
        operator="operator@test",
        decision_ref="issue-525",
        now=lambda: NOW,
    )
    assert [len(batch.profiles) for batch in result.rerun_batches] == [50, 1]
    assert all(row.rerun_batch_id for row in result.profiles)
    assert [str(row.profile_id) for row in result.rerun_batches[0].profiles] == list(
        profile_ids[:50]
    )

    retrieval2, vault2, _ = _large_fixture(51)
    replay = promote_retrieval_batch(
        store=_primary(profile_ids),
        retrieval_store=retrieval2,
        retrieval_vault=vault2,
        batch_id="batch-large",
        operator="operator@test",
        decision_ref="issue-525",
        now=lambda: NOW,
    )
    assert [batch.batch_id for batch in replay.rerun_batches] == [
        batch.batch_id for batch in result.rerun_batches
    ]


def test_failure_before_final_ledger_row_rolls_back_every_primary_write() -> None:
    retrieval, vault = _fixture()
    primary = _primary(store=_FailingPrimary())
    with pytest.raises(RuntimeError, match="forced final-ledger failure"):
        promote_retrieval_batch(
            store=primary,
            retrieval_store=retrieval,
            retrieval_vault=vault,
            batch_id="batch-promotion-test",
            operator="operator@test",
            decision_ref="issue-525",
            now=lambda: NOW,
        )
    assert primary.retrieval_promotions_for_batch("batch-promotion-test") == ()
    assert primary.research_anchors_for_profile(ProfileId("profile-a")) == ()
    assert primary.latest_profile_run(ProfileId("profile-a"), CallSite.RETRIEVAL) is None
    assert primary.bootstrap_research_batches == {}


class _EvidenceGates:
    def __init__(self, *, passed: bool = True) -> None:
        self.passed = passed
        self.calls = 0
        self.last_research_review = SimpleNamespace(reviewer_called=True)

    def review_research(self, _run: Any, _claims: Any) -> GateVerdict:
        self.calls += 1
        reasons = (
            []
            if self.passed
            else [RejectReason(code="source_url_blocklisted", detail="fixture rejection")]
        )
        return GateVerdict(
            passed=self.passed,
            reasons=reasons,
            reviewer_model="fixture/adversarial-reviewer",
            at=NOW + timedelta(hours=2),
        )


class _FailingEvidenceReceipt(InMemoryStore):
    def record_evidence_promotion(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("forced evidence receipt failure")


def _eligible_evidence_fixture(
    *,
    attempt_outcome: BootstrapAttemptOutcome = BootstrapAttemptOutcome.confirmed,
    store: InMemoryStore | None = None,
) -> tuple[InMemoryStore, Any, Any]:
    retrieval, vault = _fixture()
    primary = _primary(store=store)
    bridge = promote_retrieval_batch(
        store=primary,
        retrieval_store=retrieval,
        retrieval_vault=vault,
        batch_id="batch-promotion-test",
        operator="operator@test",
        decision_ref="issue-525",
        now=lambda: NOW,
    )
    promotion = primary.retrieval_promotion_for("batch-promotion-test", ProfileId("profile-a"))
    assert promotion is not None and promotion.retrieval_run_id is not None
    assert promotion.rerun_batch_id is not None
    retrieval_run = primary.get_run(promotion.retrieval_run_id)
    assert retrieval_run is not None and retrieval_run.parent_run_id is not None
    retrieval_run = retrieval_run.model_copy(
        update={
            "claims": [
                claim.model_copy(
                    update={
                        "claim": "The subject founded Example Widgets.",
                        "slot": "exec_or_founder_role",
                    }
                )
                for claim in retrieval_run.claims
            ]
        }
    )
    primary.persist(retrieval_run)

    r1 = ResearchRunRecord(
        run_id=RunId("run-confirmed-r1-a"),
        household_id=promotion.household_id,
        profile_id=promotion.profile_id,
        person_id=promotion.person_id,
        call_site=CallSite.R1,
        prompt_version="12-v2.7",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key="confirmed-r1-a",
        completed_at=NOW + timedelta(hours=1),
    )
    r2 = ResearchRunRecord(
        run_id=RunId("run-confirmed-r2-a"),
        household_id=promotion.household_id,
        profile_id=promotion.profile_id,
        person_id=promotion.person_id,
        call_site=CallSite.R2,
        prompt_version="12-v2.7",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key="confirmed-r2-a",
        parent_run_id=retrieval_run.parent_run_id,
        completed_at=NOW + timedelta(hours=1),
    )
    primary.persist(r1)
    primary.persist(r2)
    attempt = primary.start_bootstrap_research_attempt(
        promotion.rerun_batch_id,
        promotion.profile_id,
        started_at=NOW + timedelta(minutes=30),
    )
    result = BootstrapResearchAttemptResult(
        outcome=attempt_outcome,
        identity_status=(
            IdentityStatus.CONFIRMED
            if attempt_outcome is BootstrapAttemptOutcome.confirmed
            else None
        ),
        r1_run_id=(r1.run_id if attempt_outcome is not BootstrapAttemptOutcome.failed else None),
        r2_run_id=(r2.run_id if attempt_outcome is not BootstrapAttemptOutcome.failed else None),
        review_state=(
            ReviewState.passed if attempt_outcome is BootstrapAttemptOutcome.confirmed else None
        ),
        failure_type=(
            "fixture_failure" if attempt_outcome is BootstrapAttemptOutcome.failed else None
        ),
        completed_at=NOW + timedelta(hours=1),
    )
    primary.complete_bootstrap_research_attempt(attempt.attempt_id, result)
    primary.record_profile_research_posture(
        str(promotion.profile_id),
        ProfileResearchPosture.confirmed,
        attempted_at=NOW + timedelta(hours=1),
        next_refresh_due_at=NOW + timedelta(days=180),
    )
    assert bridge.rerun_batches[0].batch_id == promotion.rerun_batch_id
    return primary, promotion, retrieval_run


def test_retrieval_evidence_promotion_maps_open_slot_and_is_idempotent() -> None:
    primary, promotion, _retrieval_run = _eligible_evidence_fixture()
    facts_before = dict(primary.facts)
    gates = _EvidenceGates()

    result = promote_retrieval_evidence_for_profile(
        store=primary,
        config=mvp_research_config(),
        llm=object(),
        gates=gates,
        promotion=promotion,
        now=lambda: NOW + timedelta(hours=2),
    )

    assert result.status == "promoted"
    assert result.evidence_record_ids == ()
    assert gates.calls == 1
    assert len(primary.facts) == len(facts_before) + 1
    mapped_run = primary.get_run(_retrieval_run.run_id)
    assert mapped_run is not None
    assert mapped_run.claims[0].mapped_slot == "exec_or_founder_role"
    assert primary.evidence_records_for(promotion.household_id) == ()
    facts_after = dict(primary.facts)
    slots_after = dict(primary.slots)

    replay = promote_retrieval_evidence_for_profile(
        store=primary,
        config=mvp_research_config(),
        llm=object(),
        gates=gates,
        promotion=promotion,
        now=lambda: NOW + timedelta(hours=3),
    )
    assert replay.status == "already_promoted"
    assert replay.evidence_record_ids == result.evidence_record_ids
    assert gates.calls == 1
    assert primary.facts == facts_after
    assert primary.slots == slots_after


def test_failed_exact_attempt_refuses_even_when_a_later_same_parent_r2_exists() -> None:
    primary, promotion, retrieval_run = _eligible_evidence_fixture(
        attempt_outcome=BootstrapAttemptOutcome.failed
    )
    unrelated = ResearchRunRecord(
        run_id=RunId("run-unrelated-later-r2-a"),
        household_id=promotion.household_id,
        profile_id=promotion.profile_id,
        person_id=promotion.person_id,
        call_site=CallSite.R2,
        prompt_version="12-v2.7",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key="unrelated-later-r2-a",
        parent_run_id=retrieval_run.parent_run_id,
        completed_at=NOW + timedelta(hours=2),
    )
    primary.persist(unrelated)

    with pytest.raises(ValueError, match="latest terminal attempt is not confirmed"):
        promote_retrieval_evidence_for_profile(
            store=primary,
            config=mvp_research_config(),
            llm=object(),
            gates=_EvidenceGates(),
            promotion=promotion,
            now=lambda: NOW + timedelta(hours=3),
        )
    assert primary.evidence_records_for(promotion.household_id) == ()


def test_parent_lineage_mismatch_refuses_before_review() -> None:
    primary, promotion, _retrieval_run = _eligible_evidence_fixture()
    attempt = primary.bootstrap_research_attempts(promotion.rerun_batch_id or "")[0]
    assert attempt.result is not None and attempt.result.r2_run_id is not None
    confirmed = primary.get_run(attempt.result.r2_run_id)
    assert confirmed is not None
    primary.persist(confirmed.model_copy(update={"parent_run_id": RunId("run-wrong-prior-r2")}))
    gates = _EvidenceGates()

    with pytest.raises(ValueError, match="prior-R2 lineage"):
        promote_retrieval_evidence_for_profile(
            store=primary,
            config=mvp_research_config(),
            llm=object(),
            gates=gates,
            promotion=promotion,
        )
    assert gates.calls == 0


def test_confirmation_must_postdate_retrieval_and_profile_must_still_be_confirmed() -> None:
    primary, promotion, retrieval_run = _eligible_evidence_fixture()
    attempt = primary.bootstrap_research_attempts(promotion.rerun_batch_id or "")[0]
    assert attempt.result is not None and attempt.result.r2_run_id is not None
    confirmed = primary.get_run(attempt.result.r2_run_id)
    assert confirmed is not None and retrieval_run.completed_at is not None
    primary.persist(
        confirmed.model_copy(
            update={"completed_at": retrieval_run.completed_at - timedelta(seconds=1)}
        )
    )
    with pytest.raises(ValueError, match="does not postdate"):
        promote_retrieval_evidence_for_profile(
            store=primary,
            config=mvp_research_config(),
            llm=object(),
            gates=_EvidenceGates(),
            promotion=promotion,
        )

    primary.persist(confirmed)
    primary.record_profile_research_posture(
        str(promotion.profile_id),
        ProfileResearchPosture.ambiguous,
        attempted_at=NOW + timedelta(hours=2),
        next_refresh_due_at=NOW + timedelta(days=180),
    )
    with pytest.raises(ValueError, match="same confirmed profile"):
        promote_retrieval_evidence_for_profile(
            store=primary,
            config=mvp_research_config(),
            llm=object(),
            gates=_EvidenceGates(),
            promotion=promotion,
        )


def test_adversarial_rejection_records_an_empty_one_time_receipt() -> None:
    primary, promotion, _retrieval_run = _eligible_evidence_fixture()
    gates = _EvidenceGates(passed=False)
    result = promote_retrieval_evidence(
        store=primary,
        config=mvp_research_config(),
        llm=object(),
        gates=gates,
        retrieval_batch_id="batch-promotion-test",
        now=lambda: NOW + timedelta(hours=2),
    )

    promoted = next(row for row in result.profiles if row.profile_id == "profile-a")
    assert promoted.status == "review_rejected"
    assert promoted.evidence_record_ids == ()
    assert gates.calls == 1
    assert primary.evidence_records_for(promotion.household_id) == ()
    receipt = primary.retrieval_promotion_for(promotion.retrieval_batch_id, promotion.profile_id)
    assert receipt is not None and receipt.evidence_promoted_at is not None
    report = promotions_report(primary, promotion.retrieval_batch_id)
    assert report["evidence_promoted_profiles"] == 1
    assert report["evidence_records"] == 0
    rejected_run = primary.get_run(promotion.retrieval_run_id or RunId("missing"))
    assert rejected_run is not None
    assert rejected_run.review_state is ReviewState.rejected


def test_evidence_and_review_roll_back_if_the_one_time_receipt_fails() -> None:
    primary, promotion, _retrieval_run = _eligible_evidence_fixture(store=_FailingEvidenceReceipt())
    before = primary.get_run(promotion.retrieval_run_id or RunId("missing"))
    assert before is not None and before.review_state is ReviewState.pending
    facts_before = dict(primary.facts)
    slots_before = dict(primary.slots)

    with pytest.raises(RuntimeError, match="forced evidence receipt failure"):
        promote_retrieval_evidence_for_profile(
            store=primary,
            config=mvp_research_config(),
            llm=object(),
            gates=_EvidenceGates(),
            promotion=promotion,
        )

    after = primary.get_run(promotion.retrieval_run_id or RunId("missing"))
    assert after is not None and after.review_state is ReviewState.pending
    assert after.claims[0].evidence_record_id is None
    assert after.claims[0].mapped_slot is None
    assert primary.facts == facts_before
    assert primary.slots == slots_before
    assert primary.evidence_records_for(promotion.household_id) == ()
    receipt = primary.retrieval_promotion_for(promotion.retrieval_batch_id, promotion.profile_id)
    assert receipt is not None and receipt.evidence_promoted_at is None


def test_resume_from_retrieval_and_promotions_cli_publish_after_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    retrieval, vault = _fixture()
    primary = _primary()
    monkeypatch.setattr(
        "mip_orchestrator.cli.resume.build_foundation",
        lambda **_kwargs: SimpleNamespace(store=primary),
    )
    monkeypatch.setattr(
        "mip_orchestrator.cli.resume.open_retrieval_reader",
        lambda: (retrieval, vault),
    )
    output = tmp_path / "rerun.json"
    out = io.StringIO()
    assert (
        main(
            [
                "resume",
                "from-retrieval",
                "--batch-id",
                "batch-promotion-test",
                "--operator",
                "operator@test",
                "--decision-ref",
                "issue-525",
                "--output",
                str(output),
            ],
            out=out,
        )
        == 0
    )
    report = json.loads(out.getvalue())
    assert report["dispositions"] == {"anchored": 1, "unconfirmed": 1}
    assert output.exists()
    assert json.loads(output.read_text())["batch_id"] == report["rerun_batches"][0]["batch_id"]

    promotions = io.StringIO()
    assert (
        main(
            [
                "resume",
                "promotions",
                "--retrieval-batch-id",
                "batch-promotion-test",
            ],
            out=promotions,
        )
        == 0
    )
    assert json.loads(promotions.getvalue())["anchors_by_class"] == {"occupation_hint": 1}
