"""``ResearchPass.rereview`` — re-verdicting a persisted run (Phase 2 §3 step 2.10).

The CLI's tests cover the operator's experience. These cover the mechanism, and the two
properties that make it safe to expose at all:

* the recovery path is the **same** gate → mapper transaction a fresh run walks, so nothing
  reaches a slot that a verdict did not authorise;
* the run's *original* verdict survives the one that supersedes it.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from research_doubles import HOUSEHOLDS, RecordingGates, RecordingTransactionalStore

from mip_contracts.domain import Slot
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    ResearchClaimState,
    ReviewState,
    RunOutcome,
    SlotState,
)
from mip_contracts.gates import GateVerdict, RejectReason
from mip_contracts.ids import ClaimId, HouseholdId, ModelRef, Money, RunId
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing import FakeGates
from mip_research.service import SUPERSEDED_VERDICT_PREFIX, ResearchPass

HOUSEHOLD = HouseholdId(HOUSEHOLDS["jordan"][0])
RUN_ID = RunId("run-stale-r2")


def _run(**overrides) -> ResearchRunRecord:
    payload = {
        "run_id": RUN_ID,
        "household_id": HOUSEHOLD,
        "call_site": CallSite.R2,
        "prompt_version": "12.v1",
        "model": ModelRef("anthropic/claude-opus-5"),
        "identity_status": IdentityStatus.CONFIRMED,
        "outcome": RunOutcome.completed,
        "cost": Money("1.53"),
        "claims": [
            ResearchClaim(
                claim_id=ClaimId("c1"),
                run_id=RUN_ID,
                category=ClaimCategory.career,
                state=ResearchClaimState.CONFIRMED,
                claim="Jordan Vale founded Halcyon Partners.",
                source_url="https://example.org/halcyon",
                source_date=date(2026, 5, 12),
                date_status=DateStatus.dated,
                confidence=ClaimConfidence.high,
                slot="exec_or_founder_role",
            )
        ],
        "claims_returned": 1,
        "review_state": ReviewState.rejected,
        "review_reasons": ["narrative_assertion_unbacked"],
        "cache_key": "jordan:R2:12.v1:mvp:current",
    }
    payload.update(overrides)
    return ResearchRunRecord(**payload)


def _pass(store, gates, **kwargs) -> ResearchPass:
    return ResearchPass(household=HOUSEHOLD, store=store, llm=None, gates=gates, **kwargs)


@pytest.fixture
def prepared(store: RecordingTransactionalStore) -> RecordingTransactionalStore:
    """A household with every slot open, and one stale rejected run in the store."""
    store.initialize(
        HOUSEHOLD,
        [
            Slot(household_id=HOUSEHOLD, slot_name=spec.slot_name, family=spec.family)
            for spec in DEFAULT_SLOT_INVENTORY
        ],
    )
    store.persist(_run())
    store.events.clear()
    return store


def test_a_pass_that_never_researches_needs_no_routing_chain(prepared) -> None:
    """Construction alone must not demand a chain.

    ``rereview`` runs on a build whose only job is to re-judge what is already stored; a
    connector built eagerly would make an unconfigured routing table fatal for a command
    that was never going to call a model.
    """
    outcome = _pass(prepared, FakeGates()).rereview(RUN_ID)
    assert outcome.verdict.passed


def test_recovery_maps_the_claims_and_resolves_slots(prepared) -> None:
    outcome = _pass(prepared, FakeGates()).rereview(RUN_ID)

    assert outcome.recovered
    assert outcome.previous_state is ReviewState.rejected
    assert outcome.report.claims_mapped == 1
    resolved = [
        slot for slot in prepared.snapshot(HOUSEHOLD).slots if slot.state is not SlotState.UNKNOWN
    ]
    assert [slot.slot_name for slot in resolved] == ["exec_or_founder_role"]


def test_the_gate_runs_inside_the_transaction_and_before_any_write(prepared) -> None:
    """The same boundary a fresh run gets (Tech §2). Recovery is not a side door."""
    gates = RecordingGates(prepared)
    _pass(prepared, gates).rereview(RUN_ID)

    events = prepared.events
    assert events[0] == "txn:begin"
    assert events[-1] == "txn:commit"
    assert events.index("gate:review_research") < events.index("write:fact")


def test_a_still_rejecting_gate_writes_nothing(prepared) -> None:
    outcome = _pass(prepared, _RejectingGates("narrative_assertion_unbacked")).rereview(RUN_ID)

    assert not outcome.verdict.passed
    assert outcome.reproduced == ("narrative_assertion_unbacked",)
    assert outcome.report.claims_mapped == 0
    assert "write:fact" not in prepared.events
    assert all(slot.state is SlotState.UNKNOWN for slot in prepared.snapshot(HOUSEHOLD).slots)


def test_narrative_only_rejection_retries_full_gate_without_narrative_and_maps(prepared) -> None:
    prepared.persist(_run(narrative="Jordan has the industry's strongest public profile."))
    gates = _NarrativeOnlyRejectingGates()

    outcome = _pass(prepared, gates).rereview(RUN_ID)

    assert outcome.verdict.passed
    assert outcome.report.claims_mapped == 1
    assert gates.narratives == [
        "Jordan has the industry's strongest public profile.",
        "",
    ]
    persisted = prepared.research_runs[RUN_ID]
    assert persisted.narrative == ""
    assert any(
        reason.code == f"{SUPERSEDED_VERDICT_PREFIX}[rejected] narrative_assertion_unbacked"
        for reason in persisted.review_reasons
    )


def test_claim_quarantine_is_recomputed_during_narrative_degradation(prepared) -> None:
    prepared.persist(_run(narrative="Jordan has the industry's strongest public profile."))

    outcome = _pass(prepared, _NarrativeWithChangingQuarantineGates()).rereview(RUN_ID)

    assert outcome.report.claims_mapped == 1
    assert prepared.research_runs[RUN_ID].claims[0].quarantine_reason is None


def test_narrative_plus_non_narrative_rejection_never_degrades(prepared) -> None:
    prepared.persist(_run(narrative="Jordan founded Halcyon Partners."))
    gates = _RejectingGates(
        "narrative_assertion_unbacked",
        "claim_missing_source_url",
    )

    outcome = _pass(prepared, gates).rereview(RUN_ID)

    assert not outcome.verdict.passed
    assert gates.calls == 1


def test_second_review_failure_maps_nothing(prepared) -> None:
    prepared.persist(_run(narrative="Jordan has the industry's strongest public profile."))
    gates = _NarrativeThenFailureGates()

    outcome = _pass(prepared, gates).rereview(RUN_ID)

    assert not outcome.verdict.passed
    assert [reason.code for reason in outcome.verdict.reasons] == ["claim_missing_source_url"]
    assert outcome.report.claims_mapped == 0
    assert prepared.facts_for(HOUSEHOLD) == []
    assert all(slot.state is SlotState.UNKNOWN for slot in prepared.snapshot(HOUSEHOLD).slots)


def test_second_review_infrastructure_failure_maps_nothing(prepared) -> None:
    original = _run(narrative="Jordan has the industry's strongest public profile.")
    prepared.persist(original)

    with pytest.raises(RuntimeError, match="reviewer unavailable"):
        _pass(prepared, _NarrativeThenInfrastructureFailure()).rereview(RUN_ID)

    assert prepared.rollbacks == 1
    assert prepared.research_runs[RUN_ID] == original
    assert prepared.facts_for(HOUSEHOLD) == []
    assert all(slot.state is SlotState.UNKNOWN for slot in prepared.snapshot(HOUSEHOLD).slots)


def test_narrative_degradation_preserves_claim_bytes_and_superseded_audit(prepared) -> None:
    original = _run(narrative="Jordan has the industry's strongest public profile.")
    prepared.persist(original)

    outcome = _pass(prepared, _NarrativeOnlyRejectingGates()).rereview(RUN_ID)

    ignored = {"mapped_slot", "quarantine_reason"}
    before = original.claims[0].model_dump(exclude=ignored, mode="json")
    after = outcome.run.claims[0].model_dump(exclude=ignored, mode="json")
    assert after == before
    assert outcome.run.narrative == ""
    assert any(
        reason.code == f"{SUPERSEDED_VERDICT_PREFIX}[rejected] narrative_assertion_unbacked"
        for reason in outcome.run.review_reasons
    )


def test_repeated_rereview_does_not_duplicate_audit_or_facts(prepared) -> None:
    prepared.persist(_run(narrative="Jordan has the industry's strongest public profile."))
    pass_ = _pass(prepared, _NarrativeThenFailureGates())

    for _ in range(3):
        pass_.rereview(RUN_ID)

    reasons = prepared.research_runs[RUN_ID].review_reasons
    keys = {
        (reason.code, reason.detail, reason.claim_id, reason.sentence_idx) for reason in reasons
    }
    assert len(reasons) == len(keys)
    assert prepared.facts_for(HOUSEHOLD) == []


def test_reproduced_matches_parsed_codes_not_substrings(prepared) -> None:
    prepared.persist(
        _run(review_reasons=["alert_missing_banner_extended: retained rejection detail"])
    )

    outcome = _pass(prepared, _RejectingGates("alert_missing_banner")).rereview(RUN_ID)

    assert outcome.reproduced == ()


def test_the_superseded_verdict_is_retained_on_the_record(prepared) -> None:
    _pass(prepared, FakeGates()).rereview(RUN_ID)
    reasons = prepared.research_runs[RUN_ID].review_reasons
    assert [reason.code for reason in reasons] == [
        f"{SUPERSEDED_VERDICT_PREFIX}[rejected] narrative_assertion_unbacked"
    ]


def test_retention_does_not_compound_across_re_reviews(prepared) -> None:
    """A reason already stamped as superseded is not stamped twice."""
    gates = _RejectingGates("narrative_assertion_unbacked")
    pass_ = _pass(prepared, gates)
    pass_.rereview(RUN_ID)
    pass_.rereview(RUN_ID)

    stamped = f"{SUPERSEDED_VERDICT_PREFIX}[rejected] narrative_assertion_unbacked"
    assert [reason.code for reason in prepared.research_runs[RUN_ID].review_reasons] == [
        stamped,
        stamped,
        "narrative_assertion_unbacked",
    ], "distinct details survive, but exact audit rows are not duplicated"
    assert [reason.detail for reason in prepared.research_runs[RUN_ID].review_reasons] == [
        "",
        "scripted",
        "scripted",
    ]


def test_a_run_the_pass_did_not_produce_is_read_from_the_store_by_id(prepared) -> None:
    """The live case reads from Postgres, which offers ``get_run`` and no runs dict."""

    class ByIdOnly:
        def __init__(self, inner: RecordingTransactionalStore) -> None:
            self._inner = inner

        def __getattr__(self, name: str):
            if name == "research_runs":
                raise AttributeError(name)
            return getattr(self._inner, name)

        def get_run(self, run_id):
            return self._inner.research_runs.get(run_id)

    outcome = _pass(ByIdOnly(prepared), FakeGates()).rereview(RUN_ID)
    assert outcome.recovered


def test_rereview_refuses_an_unreviewed_run(prepared) -> None:
    prepared.persist(_run(review_state=ReviewState.pending, review_reasons=[]))
    with pytest.raises(ValueError, match="never been reviewed"):
        _pass(prepared, FakeGates()).rereview(RUN_ID)


def test_rereview_refuses_a_run_whose_claims_already_mapped(prepared) -> None:
    pass_ = _pass(prepared, FakeGates())
    pass_.rereview(RUN_ID)
    with pytest.raises(ValueError, match="already mapped"):
        pass_.rereview(RUN_ID)


def test_rereview_refuses_a_run_it_cannot_find(prepared) -> None:
    with pytest.raises(KeyError):
        _pass(prepared, FakeGates()).rereview(RunId("run-nobody"))


def test_the_gates_argument_overrides_the_pass_s_own(prepared) -> None:
    """``--full`` swaps the gate per call, not per pass."""
    default = _RejectingGates("narrative_assertion_unbacked")
    outcome = _pass(prepared, default).rereview(RUN_ID, gates=FakeGates())
    assert outcome.recovered
    assert default.calls == 0


class _RejectingGates:
    def __init__(self, *codes: str) -> None:
        self.codes = codes
        self.calls = 0

    def review_research(self, run, claims=None) -> GateVerdict:
        self.calls += 1
        return GateVerdict(
            passed=False,
            reasons=[RejectReason(code=code, detail="scripted") for code in self.codes],
            reviewer_model="code-validation-only",
            at=datetime.now(tz=UTC),
        )


class _NarrativeOnlyRejectingGates:
    def __init__(self) -> None:
        self.narratives: list[str] = []

    def review_research(self, run, claims=None) -> GateVerdict:
        self.narratives.append(run.narrative)
        reasons = (
            [RejectReason(code="narrative_assertion_unbacked", detail="scripted")]
            if run.narrative
            else []
        )
        return GateVerdict(
            passed=not reasons,
            reasons=reasons,
            reviewer_model="scripted-reviewer",
            at=datetime.now(tz=UTC),
        )


class _NarrativeWithChangingQuarantineGates(_NarrativeOnlyRejectingGates):
    def review_research(self, run, claims=None) -> GateVerdict:
        verdict = super().review_research(run, claims)
        if run.narrative:
            return verdict.model_copy(
                update={
                    "quarantines": [
                        RejectReason(
                            code="claim_missing_source_url",
                            detail="superseded claim finding",
                            claim_id=run.claims[0].claim_id,
                        )
                    ]
                }
            )
        return verdict


class _NarrativeThenFailureGates(_NarrativeOnlyRejectingGates):
    def review_research(self, run, claims=None) -> GateVerdict:
        if run.narrative:
            return super().review_research(run, claims)
        self.narratives.append(run.narrative)
        return GateVerdict(
            passed=False,
            reasons=[
                RejectReason(code="claim_missing_source_url", detail="scripted second review")
            ],
            reviewer_model="scripted-reviewer",
            at=datetime.now(tz=UTC),
        )


class _NarrativeThenInfrastructureFailure(_NarrativeOnlyRejectingGates):
    def review_research(self, run, claims=None) -> GateVerdict:
        if run.narrative:
            return super().review_research(run, claims)
        raise RuntimeError("reviewer unavailable")
