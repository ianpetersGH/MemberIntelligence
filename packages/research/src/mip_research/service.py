"""``ResearchPass`` — the component's public surface (Architecture B.8, C.5).

One method carries the whole state machine::

    connector (cache → chain → bounded run → persisted record)
        └─ branch on OUTCOME first, then IDENTITY
             refused / exhausted → research_exhausted, slots UNKNOWN, no gate
             AMBIGUOUS          → parked, candidates retained, zero facts, zero slots
             NOT_FOUND          → zero facts, completeness lowered, NO flag, in rotation
             CONFIRMED          → gate → mapper, in ONE transaction

The pass is bound to a household at construction. The frozen
``ResearchService.research(seed, call_site, ttl_window)`` signature carries no household,
and the run record, the cache key and every store write need one — so the binding is
explicit rather than smuggled through a seed field that does not exist.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from mip_contracts.config import AppConfig
from mip_contracts.domain import ResearchFlags
from mip_contracts.enums import CallSite, ReviewState, SlotState
from mip_contracts.errors import GateInfrastructureFailure, NotInMVP
from mip_contracts.evidence import EvidenceRecord
from mip_contracts.evidence import content_equal as evidence_content_equal
from mip_contracts.evidence_admission import ADMISSION_STANDARD_V1, AdmissionStandard
from mip_contracts.gates import GateVerdict
from mip_contracts.ids import (
    ClaimId,
    DeedId,
    EvaluationRunId,
    EvidenceRecordId,
    HouseholdId,
    RunId,
)
from mip_contracts.person_profile import PersonProfile
from mip_contracts.person_profile import SlotRef as ProfileSlotRef
from mip_contracts.relationships import content_equal as relationship_content_equal
from mip_contracts.research import (
    EntityHypothesis,
    MappingReport,
    PersistedRejectReason,
    ResearchRunRecord,
    ResearchSeed,
)
from mip_contracts.slot_semantics import ClaimRemapRecord, RemapBasis
from mip_contracts.timeutil import require_aware

from .connector import DeepResearchConnector
from .hypotheses import EntityHypothesisRunner
from .mapper import (
    QUARANTINE_REASONS,
    AttachEvidence,
    MappingPlan,
    _age_eligibility,
    apply_plan_to_claims,
    check_identity_confirmed,
    empty_plan,
)
from .mapper import plan_mapping as build_plan
from .mapper import plan_profile_mapping as build_profile_plan
from .outcomes import NON_EVIDENTIAL_OUTCOMES, OutcomeDecision, decide
from .registry import require
from .routing import mvp_research_config
from .transaction import research_transaction

#: Call sites that ROUTE and never write (FR2, F3.9). An R1 triage produces a verdict and
#: its leads; it writes no fact, resolves no slot, sets no research flag and lowers nobody's
#: standing. ``none_found`` is a completeness statement that steers Stage-2 dollars toward
#: identity and property appends — a household with no findable footprint is not thereby a
#: worse candidate (Functional §3, FR8). Whether a verdict causes a *later* stage to spend
#: is config, read from the store by the planner (Architecture B.7) — never a write from
#: here.
ROUTE_ONLY_CALL_SITES: frozenset[CallSite] = frozenset({CallSite.R1})

#: What the mapping report says for a run the mapper was never going to touch.
ROUTE_ONLY_REASON = "triage_routes_only"

# A narrative is optional presentation over the claim ledger. If its only blocking defect
# is that the reviewer cannot ground one or more assertions, the safe fallback is the same
# one used by dossier prose: discard the prose and submit the unchanged claims to the full
# gate again. The failed prose verdict remains in review_reasons as superseded audit.
NARRATIVE_ONLY_REJECT_CODE = "narrative_assertion_unbacked"


def _now() -> datetime:
    return datetime.now(tz=UTC)


#: Prefix stamped on a verdict reason carried forward from a *superseded* verdict, so the
#: original rejection survives the re-verdict as audit rather than being overwritten
#: (Phase 2 §3 step 2.10). ``research_run.review_reasons`` is the only place a verdict's
#: reasons live — there is no separate verdict table — so retention means appending here,
#: and the prefix is what keeps the two generations of verdict tellable apart by grep.
SUPERSEDED_VERDICT_PREFIX = "superseded_verdict"


def retained_reasons(
    state: ReviewState, reasons: Sequence[PersistedRejectReason | str]
) -> list[PersistedRejectReason]:
    """Stamp a prior verdict's reasons for retention alongside a newer verdict."""
    retained: list[PersistedRejectReason] = []
    for value in reasons:
        reason = PersistedRejectReason.from_value(value)
        if reason.code.startswith(SUPERSEDED_VERDICT_PREFIX):
            retained.append(reason)
        else:
            retained.append(
                reason.model_copy(
                    update={"code": f"{SUPERSEDED_VERDICT_PREFIX}[{state.value}] {reason.code}"}
                )
            )
    return retained


def rejection_codes(reasons: Sequence[PersistedRejectReason | str]) -> frozenset[str]:
    """Parse persisted rejection records into exact gate codes.

    Research verdicts have historically persisted either ``code`` or ``code: detail``;
    rereview also retains either form behind ``superseded_verdict[state]``. Keeping that
    parsing here prevents a short code from reproducing merely because it is a substring
    of another retained reason.
    """
    parsed: set[str] = set()
    for value in reasons:
        text = PersistedRejectReason.from_value(value).code.strip()
        if text.startswith(f"{SUPERSEDED_VERDICT_PREFIX}[") and "] " in text:
            text = text.split("] ", 1)[1]
        if text:
            parsed.add(text)
    return frozenset(parsed)


def _review_with_narrative_fallback(
    gate: Any, run: ResearchRunRecord
) -> tuple[ResearchRunRecord, GateVerdict, list[PersistedRejectReason]]:
    """Run the production gate, retrying once without optional ungrounded narrative.

    The claim ledger, unknowns, contradictions, sources, identity result, and every other
    field remain unchanged. Any non-narrative blocking reason disables the fallback.
    """
    verdict = gate.review_research(run, list(run.claims))
    if (
        not run.narrative.strip()
        or verdict.passed
        or not verdict.reasons
        or any(reason.code != NARRATIVE_ONLY_REJECT_CODE for reason in verdict.reasons)
    ):
        return run, verdict, []
    repaired = run.model_copy(update={"narrative": ""})
    retained = retained_reasons(ReviewState.rejected, verdict.reasons)
    return repaired, gate.review_research(repaired, list(repaired.claims)), retained


def _unreachable_review_reasons(exc: GateInfrastructureFailure) -> list[PersistedRejectReason]:
    """Retain each failed review rung while leaving the run eligible for a later retry."""
    attempts = tuple(getattr(exc, "attempts", ()))
    if not attempts:
        return [PersistedRejectReason(code="review_unreachable:outage", detail=str(exc))]
    return [
        PersistedRejectReason(
            code=(
                "review_unreachable:"
                f"{attempt.failure_class.value if attempt.failure_class else 'outage'}"
            ),
            detail=f"rung={attempt.rung_index} model={attempt.model} error={attempt.error_code or ''}".rstrip(),
        )
        for attempt in attempts
    ]


def _replace_gate_quarantines(
    run: ResearchRunRecord, verdict: GateVerdict | None
) -> ResearchRunRecord:
    """Replace stale gate quarantine stamps with only the final verdict's findings.

    A narrative-only fallback performs two complete reviews. Persisting or mapping the
    union would let the superseded review keep a claim quarantined after the final review
    cleared it. Mapper-owned decisions are recomputed later, except the connector's
    structural ``claim_missing_date_field`` stamp: the normalized typed claim cannot
    otherwise distinguish an invalid source-date string from an explicit ``undated``.
    """
    if verdict is None:
        return run
    by_claim = {
        reason.claim_id: reason.code
        for reason in verdict.quarantines
        if reason.claim_id is not None
    }
    return run.model_copy(
        update={
            "claims": [
                claim.model_copy(update={"quarantine_reason": by_claim[claim.claim_id]})
                if claim.claim_id in by_claim
                else (
                    claim
                    if claim.quarantine_reason == "claim_missing_date_field"
                    else claim.model_copy(update={"quarantine_reason": None})
                )
                for claim in run.claims
            ]
        }
    )


def _dedupe_reasons(
    reasons: Sequence[PersistedRejectReason | str],
) -> list[PersistedRejectReason]:
    """Retain one structured copy of each audit reason in stable order."""
    result: list[PersistedRejectReason] = []
    seen: set[tuple[str, str, str, int | None]] = set()
    for value in reasons:
        reason = PersistedRejectReason.from_value(value)
        key = (
            reason.code,
            reason.detail,
            str(reason.claim_id or ""),
            reason.sentence_idx,
        )
        if key not in seen:
            seen.add(key)
            result.append(reason)
    return result


@dataclass(frozen=True)
class RereviewOutcome:
    """What re-verdicting a persisted run under today's gate code produced.

    ``reviewer_called`` is not bookkeeping: the whole point of ``mip rereview`` is that a
    cached rejected run can be re-verdicted without a second research spend (Phase 2 §6
    exit criterion 5), and a caller that cannot see whether money moved cannot assert it.
    """

    run_id: RunId
    previous_state: ReviewState
    previous_reasons: tuple[str, ...]
    verdict: GateVerdict
    reproduced: tuple[str, ...]
    report: MappingReport
    run: ResearchRunRecord
    reviewer_called: bool

    @property
    def recovered(self) -> bool:
        """The rejection no longer reproduces and the claims mapped."""
        return self.verdict.passed and self.previous_state is ReviewState.rejected


@dataclass(frozen=True)
class EvidenceAdmissionOutcome:
    """Reviewed run and its route-neutral mapping report."""

    run: ResearchRunRecord
    verdict: GateVerdict
    report: MappingReport
    reviewer_called: bool


RetainOnlyOutcome = EvidenceAdmissionOutcome  # One-release compatibility with #525 callers.


@dataclass(frozen=True)
class RemapChange:
    claim_id: str
    before: str | None
    after: str | None
    quarantine_reason: str | None = None


@dataclass(frozen=True)
class SlotReplacement:
    """One slot whose resolving claim changed hands during a remap (issue #280).

    A vacate-and-replace is the one thing ``remap`` does that can change what the dossier
    asserts about a household, so it is reported as its own fact rather than being left to
    be inferred from two rows of the change table. ``taken_by`` is ``None`` when the slot
    was vacated and nothing legitimately earned it back.
    """

    slot: str
    vacated_claim_id: str
    taken_by_claim_id: str | None


@dataclass(frozen=True)
class RemapOutcome:
    """A zero-model repair of one persisted, gate-passed run."""

    run: ResearchRunRecord
    changes: tuple[RemapChange, ...]
    report: MappingReport
    #: Every slot whose resolving claim changed hands, stated explicitly (issue #280).
    replacements: tuple[SlotReplacement, ...] = ()
    remap_records: tuple[ClaimRemapRecord, ...] = ()

    @property
    def corrections(self) -> int:
        return sum(1 for change in self.changes if change.before is not None)


@dataclass(frozen=True)
class HeldClaimRecovery:
    """One historical held-claim disposition under the current pure mapper."""

    claim_id: ClaimId
    population: str
    disposition: str
    reason: str = ""


@dataclass(frozen=True)
class HeldRunRecovery:
    """Per-row recovery truth for one persisted research run."""

    run: ResearchRunRecord
    rows: tuple[HeldClaimRecovery, ...]
    remap_records: tuple[ClaimRemapRecord, ...] = ()


def _same_source_lineage(left: EvidenceRecord, right: EvidenceRecord) -> bool:
    """Whether two derived records came from exactly the same stored source claim.

    Reprocessing may repair attribution or another mapper-derived field. It may never use
    a colliding record id to normalize changed source input, so every source-owned byte is
    compared before a successor is allowed.
    """
    fields = (
        "household_id",
        "run_id",
        "claim_id",
        "claim",
        "source_url",
        "source_date",
        "date_status",
        "category",
        "state",
        "confidence",
        "anchors",
    )
    return all(getattr(left, field) == getattr(right, field) for field in fields)


def _recovery_evidence_id(record_id: EvidenceRecordId) -> EvidenceRecordId:
    digest = hashlib.sha256(f"{record_id}\x1fe616-v1".encode()).hexdigest()
    return EvidenceRecordId(f"evidence-{digest}")


def _prepare_superseding_evidence(
    plan: MappingPlan, existing_by_id: Mapping[EvidenceRecordId, EvidenceRecord]
) -> None:
    """Turn an immutable-record collision into one deterministic successor append."""
    operations: list[Any] = []
    replacement_ids: dict[ClaimId, EvidenceRecordId] = {}
    for operation in plan.operations:
        if not isinstance(operation, AttachEvidence):
            operations.append(operation)
            continue
        desired = operation.record
        existing = existing_by_id.get(desired.record_id)
        if existing is None or evidence_content_equal(existing, desired):
            operations.append(operation)
            continue
        if not _same_source_lineage(existing, desired):
            raise ValueError("reprocessing cannot supersede changed source lineage")
        successor = desired.model_copy(
            update={
                "record_id": _recovery_evidence_id(existing.record_id),
                "supersedes_record_id": existing.record_id,
            }
        )
        prior_successor = existing_by_id.get(successor.record_id)
        if prior_successor is not None and not evidence_content_equal(prior_successor, successor):
            raise ValueError("reprocessing successor id names different evidence content")
        operations.append(AttachEvidence(record=successor))
        replacement_ids[successor.claim_id] = successor.record_id
    plan.operations = operations
    plan.attached_evidence = [
        (claim_id, replacement_ids.get(claim_id, EvidenceRecordId(record_id)))
        for claim_id, record_id in plan.attached_evidence
    ]


def _slot_replacements(
    before_claims: Sequence[Any], after_by_id: Mapping[Any, Any]
) -> tuple[SlotReplacement, ...]:
    """Slots that changed owner, read off the before/after claim stamps."""
    before_owner = {
        claim.mapped_slot: str(claim.claim_id) for claim in before_claims if claim.mapped_slot
    }
    after_owner = {
        after_by_id[claim.claim_id].mapped_slot: str(claim.claim_id)
        for claim in before_claims
        if after_by_id[claim.claim_id].mapped_slot
    }
    return tuple(
        SlotReplacement(
            slot=slot,
            vacated_claim_id=owner,
            taken_by_claim_id=after_owner.get(slot),
        )
        for slot, owner in sorted(before_owner.items())
        if after_owner.get(slot) != owner
    )


class ResearchPass:
    """The ``ResearchService`` implementation for one household."""

    def __init__(
        self,
        *,
        household: HouseholdId,
        store: Any,
        llm: Any,
        gates: Any,
        config: AppConfig | None = None,
        call_site: CallSite = CallSite.R2,
        connector: Any | None = None,
        clock: Callable[[], datetime] = _now,
        evaluation_run_id: EvaluationRunId | None = None,
        profile: PersonProfile | None = None,
        legacy_profile_compatibility: bool = False,
        anchor_digest: str | None = None,
        parent_r1_run_id: RunId | None = None,
        parent_r2_run_id: RunId | None = None,
        generation: int = 0,
    ) -> None:
        self.household = household
        self.config = config or mvp_research_config()
        self.call_site = call_site
        self._store = store
        self._llm = llm
        self._gates = gates
        self._clock = clock
        self.evaluation_run_id = evaluation_run_id
        if profile is not None and profile.household_id != household:
            raise ValueError("a profiled research pass must use the profile's household")
        if legacy_profile_compatibility and profile is None:
            raise ValueError("legacy profile compatibility requires a bound profile")
        self.profile = profile
        #: A migrated/singleton profile must be attributed on the durable run ledger, but
        #: one-profile behaviour is a compatibility contract: keep its old seed, cache,
        #: mapper, flags, score and render surfaces until a second adult is admitted.
        self.legacy_profile_compatibility = legacy_profile_compatibility
        self.anchor_digest = anchor_digest
        self.parent_r1_run_id = parent_r1_run_id
        self.parent_r2_run_id = parent_r2_run_id
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            raise ValueError("generation must be a non-negative integer")
        self.generation = generation
        #: Built on demand, not at construction. A pass that never researches — the
        #: ``rereview`` recovery path — must not require a routing chain to exist, and a
        #: connector that is never built is a stronger "no model call" than one that is
        #: built and not used.
        self._connector = connector
        self.last_report: MappingReport | None = None
        self.last_decision: OutcomeDecision | None = None
        self.last_verdict: GateVerdict | None = None
        #: Whether the last :meth:`research` was served from the run cache. Operational,
        #: never evidential — the ladder rung reads it to report *marginal* spend, because
        #: a run that made no model call spent nothing however much its answer once cost.
        self.last_cache_hit: bool = False
        self.transactional: bool = False

    # -- ResearchService -----------------------------------------------------------------

    def research(
        self,
        seed: ResearchSeed,
        call_site: CallSite = CallSite.R2,
        ttl_window: str = "current",
    ) -> ResearchRunRecord:
        """Run the pass and apply its outcome. Returns the persisted run record."""
        if call_site is CallSite.RETRIEVAL or self.call_site is CallSite.RETRIEVAL:
            raise ValueError(
                "RETRIEVAL is persisted by the promotion bridge and cannot run a ResearchPass"
            )
        if call_site is CallSite.R3:
            raise ValueError(
                "R3 returns EntityHypothesis objects through hypothesize_entities(); it is "
                "not a person-research run and cannot accept a ResearchSeed"
            )
        require(call_site)
        connector = self._connector_for(call_site)
        run = connector.research(seed, ttl_window)
        run = self._bind_profile(run)
        self.last_cache_hit = connector.last_cache_hit
        if run.review_state is not ReviewState.pending:
            # A cache hit on an already-reviewed run. Re-entering must not re-spend, and it
            # must not double-write: the orchestrator's crash-resume path lands here.
            self.last_decision = decide(run, self._flags())
            self.last_report = self._report_from_persisted(run)
            return run

        return self._apply(run)

    def map_passed_run(self, run_id: RunId) -> MappingReport:
        """Map a gate-passed run. Idempotent: an already-mapped run re-reports, never
        re-writes (exposed for backtest/audit, Architecture B.8)."""
        run = self._run_by_id(run_id)
        if run.review_state is not ReviewState.passed:
            raise ValueError(
                f"run {run_id} is {run.review_state}; only a run reaching review_state="
                "'passed' may create llm_research facts (Tech §2)"
            )
        if (
            any(claim.mapped_slot or claim.evidence_record_id for claim in run.claims)
            or run.claims_mapped
        ):
            # A run that only retained evidence has still been mapped: `claims_mapped` is
            # 0 and no slot moved, but the records exist (ADR-0021). Re-entering would be
            # harmless — record identity is derived, so the append is idempotent — and it
            # would still be a lie about what this method did.
            return self._report_from_persisted(run)
        with research_transaction(self._store) as transactional:
            self.transactional = transactional
            plan = self._plan(run)
            report = plan.commit(self._store)
            self._persist_run(run, verdict=None, plan=plan)
        self.last_report = report
        return report

    def apply_persisted_run(self, run_id: RunId) -> ResearchRunRecord:
        """Send a producer-persisted pending run through the normal gate → mapper path.

        Panel synthesis owns its fan-out and lineage in :mod:`mip_research.panel`; this
        narrow entry keeps it from copying the state machine or reaching private methods.
        """
        run = self._run_by_id(run_id)
        if run.review_state is not ReviewState.pending:
            return run
        return self._apply(run)

    def admit_run_evidence(
        self, run_id: RunId, *, standard: AdmissionStandard
    ) -> EvidenceAdmissionOutcome:
        """Review and map one persisted run under the common evidence standard."""
        run = self._run_by_id(run_id)
        if run.review_state is not ReviewState.pending:
            raise ValueError("evidence admission requires a pending run")
        if any(claim.mapped_slot or claim.evidence_record_id for claim in run.claims):
            raise ValueError("run already carries mapping output")

        with research_transaction(self._store) as transactional:
            self.transactional = transactional
            reviewed, verdict, narrative_retain = _review_with_narrative_fallback(self._gates, run)
            gated_run = _replace_gate_quarantines(reviewed, verdict)
            if verdict.passed:
                plan = self._mapping_plan(
                    gated_run,
                    snapshot=self._store.snapshot(self.household),
                    facts=self._store.facts_for(self.household),
                    standard=standard,
                )
                plan.commit(self._store)
            else:
                plan = empty_plan(gated_run, "gate_rejected_run")
            persisted = self._persist_run(
                gated_run,
                verdict=verdict,
                plan=plan,
                retain=narrative_retain,
            )
            self._append_planned_relationships(plan)
            for record in plan.remaps:
                self._store.append_claim_remap_record(record)

        reviewer_called = bool(
            getattr(getattr(self._gates, "last_research_review", None), "reviewer_called", False)
        )
        self.last_verdict = verdict
        self.last_report = plan.report()
        return EvidenceAdmissionOutcome(
            run=persisted,
            verdict=verdict,
            report=plan.report(),
            reviewer_called=reviewer_called,
        )

    def promote_retrieval_evidence(self, run_id: RunId) -> RetainOnlyOutcome:
        """One-release compatibility alias for route-neutral evidence admission."""
        return self.admit_run_evidence(run_id, standard=ADMISSION_STANDARD_V1)

    def rereview(self, run_id: RunId, *, gates: Any = None) -> RereviewOutcome:
        """Re-verdict a persisted run under **today's** gate code (Phase 2 §3 step 2.10).

        The motivating case is a live one: a 16-claim run was hard-rejected for
        ``narrative_assertion_unbacked`` on a bare middle initial, the gate was fixed (PR
        #13), and the run's claims were unreachable because re-verdicting meant re-running
        the research — a second $1.50 to re-derive an answer already sitting in the store.

        Two properties make this safe to hand an operator:

        * **No model call is implied.** The connector is never entered, so nothing is
          re-searched; whether the *reviewer* is called is entirely the ``gates`` object's
          business, and a gate constructed without an LLM performs code assertions only.
          Passing ``gates`` is how the caller chooses (``--full`` re-runs the adversarial
          reviewer, which costs money).
        * **Nothing bypasses the gate.** A run whose rejection no longer reproduces
          re-enters the *same* gate → mapper transaction as a fresh run; a run that still
          rejects writes nothing. The prior verdict's reasons are retained on the record
          rather than overwritten, so the rejection stays auditable after the recovery.
        """
        run = self._run_by_id(run_id)
        if run.review_state is ReviewState.pending:
            raise ValueError(
                f"run {run_id} has never been reviewed (review_state='pending'); rereview "
                "re-verdicts a run the gate has already judged — an unreviewed run belongs "
                "on the normal gate path, not the recovery one"
            )
        if run.claims_mapped or any(claim.mapped_slot for claim in run.claims):
            raise ValueError(
                f"run {run_id} has already mapped {run.claims_mapped} claim(s); re-verdicting "
                "a mapped run would re-derive evidence that already resolved slots"
            )

        previous_state = run.review_state
        previous_reasons = tuple(run.review_reasons)
        previous_codes = rejection_codes(previous_reasons)
        gate = self._gates if gates is None else gates
        decision = decide(run, self._flags())

        with research_transaction(self._store) as transactional:
            self.transactional = transactional
            reviewed_run, verdict, narrative_retain = _review_with_narrative_fallback(gate, run)
            plan: MappingPlan
            gated_run = _replace_gate_quarantines(reviewed_run, verdict)
            if decision.evidential and verdict.passed:
                plan = self._plan(gated_run)
                plan.commit(self._store)
            elif decision.evidential:
                plan = empty_plan(gated_run, "gate_rejected_run")
            else:
                plan = empty_plan(gated_run, check_identity_confirmed(run) or "run_not_evidential")
            persisted = self._persist_run(
                gated_run,
                verdict=verdict,
                plan=plan,
                retain=[
                    *retained_reasons(previous_state, previous_reasons),
                    *narrative_retain,
                ],
            )
            self._write_flags(decision.flags)

        self.last_verdict = verdict
        self.last_decision = decision
        self.last_report = plan.report()
        return RereviewOutcome(
            run_id=persisted.run_id,
            previous_state=previous_state,
            previous_reasons=previous_reasons,
            verdict=verdict,
            reproduced=tuple(
                reason.code for reason in verdict.reasons if reason.code in previous_codes
            ),
            report=self.last_report,
            run=persisted,
            reviewer_called=bool(
                getattr(getattr(gate, "last_research_review", None), "reviewer_called", False)
            ),
        )

    def remap(self, run_id: RunId) -> RemapOutcome:
        """Re-apply today's mapper rules to a persisted, already-passed run.

        The connector and gate are intentionally absent: remap spends nothing and changes
        no verdict. It vacates old resolutions through ``SlotResolver.correct`` and sends
        changed claims plus claims previously blocked by an occupied slot through the
        ordinary ``MappingPlan.commit`` write path.
        """
        run = self._run_by_id(run_id)
        if run.review_state is not ReviewState.passed:
            raise ValueError(
                f"run {run_id} is {run.review_state}; only a gate-passed run may be remapped"
            )

        snapshot = self._store.snapshot(self.household)
        facts = self._store.facts_for(self.household)
        # Mapper quarantines describe a prior plan, not immutable producer/gate input.
        # Clear only that closed vocabulary so today's mapper can recompute it; gate-owned
        # Historical quarantine reasons remain data, even when the run gate that coined
        # one of them has since been retired.
        replan_run = run.model_copy(
            update={
                "claims": [
                    claim.model_copy(update={"quarantine_reason": None})
                    if (
                        claim.quarantine_reason in QUARANTINE_REASONS
                        and claim.quarantine_reason != "claim_missing_date_field"
                    )
                    else claim
                    for claim in run.claims
                ]
            }
        )
        run_fact_ids = {
            fact.fact_id
            for fact in facts
            if fact.research_run_id == run.run_id and fact.valid_to is None
        }
        neutral_snapshot = snapshot.model_copy(
            update={
                "slots": [
                    slot.model_copy(
                        update={
                            "state": SlotState.UNKNOWN,
                            "fact_ref": None,
                            "as_of": None,
                            "resolved_by": None,
                        }
                    )
                    if slot.fact_ref in run_fact_ids
                    else slot
                    for slot in snapshot.slots
                ]
            }
        )
        # Issue #280. Vacating this run's own resolutions and replaying the run in claim
        # order silently hands a slot to whichever claim comes first — which is how a
        # spouse-attributed claim took Marina Castellan's ``exec_or_founder_role`` from her
        # own, still-valid claim. The incumbent resolving claim keeps its slot whenever it
        # still maps to that slot under today's rules; a resolution may change only when
        # the incumbent itself no longer holds up, and when it does, ``replacements`` says
        # so out loud rather than leaving a silent swap inside ``corrections``.
        incumbent_slots = self._valid_incumbents(replan_run, neutral_snapshot, facts)
        neutral_profile_slots = self._neutral_profile_slots(run_fact_ids)
        target_plan = self._mapping_plan(
            replan_run,
            snapshot=neutral_snapshot,
            facts=facts,
            incumbent_slots=incumbent_slots,
            profile_slots=neutral_profile_slots,
        )
        target_claims = apply_plan_to_claims(replan_run, target_plan)
        target_by_id = {claim.claim_id: claim for claim in target_claims}
        changes = tuple(
            RemapChange(
                claim_id=str(claim.claim_id),
                before=claim.mapped_slot,
                after=target_by_id[claim.claim_id].mapped_slot,
                quarantine_reason=target_by_id[claim.claim_id].quarantine_reason,
            )
            for claim in run.claims
            if (
                claim.mapped_slot != target_by_id[claim.claim_id].mapped_slot
                or claim.quarantine_reason != target_by_id[claim.claim_id].quarantine_reason
            )
        )
        if not changes:
            report = self._report_from_persisted(run)
            return RemapOutcome(
                run=run,
                changes=(),
                report=report,
                replacements=(),
                remap_records=(),
            )

        changed_ids = {change.claim_id for change in changes}
        # Reassert the target owner of every slot this correction vacates, even if that
        # claim's own stamp is unchanged. Otherwise correcting an extra/incorrect claimant
        # can leave a valid sibling's slot UNKNOWN. The target plan was computed against a
        # snapshot neutralized only for this run's facts, so unrelated evidence stays put.
        vacated_slots = {
            change.before
            for change in changes
            if change.before is not None and change.before != change.after
        }
        reconsidered_ids = changed_ids | {
            str(claim.claim_id) for claim in target_claims if claim.mapped_slot in vacated_slots
        }
        with research_transaction(self._store) as transactional:
            self.transactional = transactional
            corrected_slots: set[str] = set()
            for change in changes:
                if (
                    change.before is not None
                    and change.before != change.after
                    and change.before not in corrected_slots
                ):
                    self._correct_mapped_slot(
                        change.before,
                        reason=f"remap {run_id} claim {change.claim_id}",
                    )
                    corrected_slots.add(change.before)

            reconsidered_claim_ids = frozenset(ClaimId(value) for value in reconsidered_ids)
            changed_run = replan_run.model_copy(
                update={
                    "claims_returned": len(reconsidered_ids),
                    "claims_mapped": 0,
                }
            )
            changed_plan = self._mapping_plan(
                changed_run,
                snapshot=self._store.snapshot(self.household),
                facts=self._store.facts_for(self.household),
                incumbent_slots=incumbent_slots,
                write_claim_ids=reconsidered_claim_ids,
            )
            changed_plan.commit(self._store)
            self._append_planned_relationships(changed_plan)
            for record in changed_plan.remaps:
                self._store.append_claim_remap_record(record)
            changed_stamped = {
                claim.claim_id: claim
                for claim in apply_plan_to_claims(changed_run, changed_plan)
                if claim.claim_id in reconsidered_claim_ids
            }
            final_claims = [changed_stamped.get(claim.claim_id, claim) for claim in run.claims]
            # ASSUMPTION(Phase 4.0): "re-stamp the claim" means the mapping metadata on
            # the canonical claim row is updated in place, as persist() already does for
            # rereview. Append-only history is carried by the closed fact, slot/audit rows,
            # and retained run; research_claim has no version table in the frozen schema.
            final_run = run.model_copy(
                update={
                    "claims": final_claims,
                    "claims_mapped": sum(
                        1
                        for claim in final_claims
                        if claim.mapped_slot is not None and claim.quarantine_reason is None
                    ),
                }
            )
            self._store.persist(final_run)

            final_by_id = {claim.claim_id: claim for claim in final_run.claims}
            recorded_at = self._clock()
            remap_records = tuple(
                ClaimRemapRecord(
                    run_id=run.run_id,
                    claim_id=claim.claim_id,
                    from_disposition=(
                        claim.mapped_slot
                        or (
                            f"quarantine:{claim.quarantine_reason}"
                            if claim.quarantine_reason
                            else "unmapped"
                        )
                    ),
                    to_slot=final_by_id[claim.claim_id].mapped_slot,
                    basis=RemapBasis.operator_remap,
                    rule_id=None,
                    recorded_by="operator",
                    decision_ref=f"mip remap {run_id}",
                    recorded_at=recorded_at,
                )
                for claim in run.claims
                if (
                    claim.mapped_slot != final_by_id[claim.claim_id].mapped_slot
                    or claim.quarantine_reason != final_by_id[claim.claim_id].quarantine_reason
                )
            )
            for record in remap_records:
                self._store.append_claim_remap_record(record)

        final_by_id = {claim.claim_id: claim for claim in final_run.claims}
        changes = tuple(
            RemapChange(
                claim_id=str(claim.claim_id),
                before=claim.mapped_slot,
                after=final_by_id[claim.claim_id].mapped_slot,
                quarantine_reason=final_by_id[claim.claim_id].quarantine_reason,
            )
            for claim in run.claims
            if (
                claim.mapped_slot != final_by_id[claim.claim_id].mapped_slot
                or claim.quarantine_reason != final_by_id[claim.claim_id].quarantine_reason
            )
        )

        report = self._report_from_persisted(final_run)
        self.last_report = report
        return RemapOutcome(
            run=final_run,
            changes=changes,
            report=report,
            replacements=_slot_replacements(run.claims, final_by_id),
            remap_records=remap_records,
        )

    def recover_held_claims(
        self,
        run_id: RunId,
        *,
        decision_ref: str,
        recovered_at: datetime,
        dry_run: bool = False,
    ) -> HeldRunRecovery:
        """Re-evaluate only #616's held rows without a provider, gate, or new claim.

        The full run remains mapper context so typed family claims can attribute another
        claim from the same identity-gated run. Only rows selected by a historical stamp
        (or by the exact old evidence attachment) may be written. Claim/source/date bytes
        are checked before a stale evidence row is superseded.
        """
        require_aware(recovered_at)
        run = self._run_by_id(run_id)
        stored_remaps = self._store.claim_remap_records_for(run_id)
        recovered_audits = {
            record.claim_id: record
            for record in stored_remaps
            if record.basis is RemapBasis.reprocess and record.rule_version == "e616-v1"
        }
        evidence = self._store.evidence_records_for(self.household)
        evidence_by_id = {record.record_id: record for record in evidence}
        superseded_evidence_ids = {
            record.supersedes_record_id
            for record in evidence
            if record.supersedes_record_id is not None
        }
        relative_by_claim = {
            record.claim_id: record
            for record in evidence
            if record.run_id == run_id
            and record.attachment_reason == "claim_attributes_to_relative_not_subject"
            and record.subject_attribution.value == "other"
            and record.supersedes_record_id is None
            and record.record_id not in superseded_evidence_ids
        }

        populations: dict[ClaimId, str] = {}
        for claim in run.claims:
            audit = recovered_audits.get(claim.claim_id)
            if audit is not None:
                if "contact_detail_present" in audit.from_disposition:
                    populations[claim.claim_id] = "contact_claim"
                elif "category_ambiguous_without_slot" in audit.from_disposition:
                    populations[claim.claim_id] = "ambiguous_claim"
                elif "evidence:other" in audit.from_disposition:
                    populations[claim.claim_id] = "relative_attribution"
                continue
            if claim.quarantine_reason == "contact_detail_present":
                populations[claim.claim_id] = "contact_claim"
            elif claim.quarantine_reason == "category_ambiguous_without_slot":
                populations[claim.claim_id] = "ambiguous_claim"
            elif claim.claim_id in relative_by_claim:
                populations[claim.claim_id] = "relative_attribution"
        if not populations:
            return HeldRunRecovery(run=run, rows=())

        if run.review_state is not ReviewState.passed:
            return HeldRunRecovery(
                run=run,
                rows=tuple(
                    HeldClaimRecovery(
                        claim_id=claim_id,
                        population=population,
                        disposition="unsupported",
                        reason="run_not_gate_passed",
                    )
                    for claim_id, population in populations.items()
                ),
            )

        identity_failure = check_identity_confirmed(run)
        if identity_failure is not None:
            return HeldRunRecovery(
                run=run,
                rows=tuple(
                    HeldClaimRecovery(
                        claim_id=claim_id,
                        population=population,
                        disposition="unsupported",
                        reason=identity_failure,
                    )
                    for claim_id, population in populations.items()
                ),
            )

        replan_run = run.model_copy(
            update={
                "claims": [
                    claim.model_copy(update={"quarantine_reason": None})
                    if claim.quarantine_reason
                    in {"contact_detail_present", "category_ambiguous_without_slot"}
                    else claim
                    for claim in run.claims
                ]
            }
        )
        snapshot = self._store.snapshot(self.household)
        facts = self._store.facts_for(self.household)
        target_plan = self._mapping_plan(
            replan_run,
            snapshot=snapshot,
            facts=facts,
            write_claim_ids=frozenset(populations),
        )
        target_claims = apply_plan_to_claims(replan_run, target_plan)
        target_by_id = {claim.claim_id: claim for claim in target_claims}
        target_evidence = {
            operation.record.claim_id: operation.record
            for operation in target_plan.operations
            if isinstance(operation, AttachEvidence)
        }
        unsupported_reasons = {
            "claim_missing_source_url",
            "claim_missing_date_field",
            "identity_not_confirmed",
            "named_slot_semantic_mismatch",
            "named_slot_identifies_relative_not_subject",
            "education_payload_not_constructible",
        }
        rows: list[HeldClaimRecovery] = []
        recover_ids: set[ClaimId] = set()
        for claim in run.claims:
            population = populations.get(claim.claim_id)
            if population is None:
                continue
            audit = recovered_audits.get(claim.claim_id)
            if audit is not None and self._held_recovery_present(
                claim,
                run_id=run.run_id,
                population=population,
                desired_evidence=target_evidence.get(claim.claim_id),
                planned_relationships=target_plan.relationships,
                snapshot=snapshot,
                facts=facts,
                evidence=evidence,
            ):
                rows.append(HeldClaimRecovery(claim.claim_id, population, "recovered"))
                continue
            target = target_by_id[claim.claim_id]
            if target.quarantine_reason:
                disposition = (
                    "unsupported"
                    if target.quarantine_reason in unsupported_reasons
                    or population == "ambiguous_claim"
                    and target.quarantine_reason != "category_ambiguous_without_slot"
                    else "unchanged"
                )
                rows.append(
                    HeldClaimRecovery(
                        claim.claim_id, population, disposition, target.quarantine_reason
                    )
                )
                continue
            desired = target_evidence.get(claim.claim_id)
            if population == "relative_attribution" and (
                desired is None or desired.subject_attribution.value == "other"
            ):
                rows.append(
                    HeldClaimRecovery(
                        claim.claim_id,
                        population,
                        "unchanged",
                        "typed_family_context_unavailable",
                    )
                )
                continue
            if desired is not None and desired.record_id in evidence_by_id:
                existing = evidence_by_id[desired.record_id]
                if not evidence_content_equal(existing, desired) and not _same_source_lineage(
                    existing, desired
                ):
                    rows.append(
                        HeldClaimRecovery(
                            claim.claim_id,
                            population,
                            "unsupported",
                            "immutable_evidence_lineage_conflict",
                        )
                    )
                    continue
            rows.append(HeldClaimRecovery(claim.claim_id, population, "recovered"))
            recover_ids.add(claim.claim_id)

        if dry_run or not recover_ids:
            return HeldRunRecovery(run=run, rows=tuple(rows))

        with research_transaction(self._store) as transactional:
            self.transactional = transactional
            write_plan = self._mapping_plan(
                replan_run,
                snapshot=self._store.snapshot(self.household),
                facts=self._store.facts_for(self.household),
                write_claim_ids=frozenset(recover_ids),
            )
            write_claims = {
                claim.claim_id: claim for claim in apply_plan_to_claims(replan_run, write_plan)
            }
            write_evidence = {
                operation.record.claim_id: operation.record
                for operation in write_plan.operations
                if isinstance(operation, AttachEvidence)
            }
            write_semantic_rules = {record.claim_id: record.rule_id for record in write_plan.remaps}
            for claim_id in recover_ids:
                candidate = write_claims[claim_id]
                if candidate.quarantine_reason is not None:
                    raise ValueError(
                        f"held-evidence recovery changed before commit for {claim_id}: "
                        f"{candidate.quarantine_reason}"
                    )
                if populations[claim_id] == "relative_attribution" and (
                    claim_id not in write_evidence
                    or write_evidence[claim_id].subject_attribution.value == "other"
                ):
                    raise ValueError(
                        f"held relative attribution changed before commit for {claim_id}"
                    )
            _prepare_superseding_evidence(write_plan, evidence_by_id)
            write_plan.commit(self._store)
            self._append_planned_relationships(write_plan)
            stamped = {
                claim.claim_id: claim for claim in apply_plan_to_claims(replan_run, write_plan)
            }
            final_claims = [
                stamped[claim.claim_id] if claim.claim_id in recover_ids else claim
                for claim in run.claims
            ]
            if any(
                before.claim != after.claim
                for before, after in zip(run.claims, final_claims, strict=True)
            ):
                raise ValueError("held-evidence recovery may not alter stored claim text")
            final_run = run.model_copy(
                update={
                    "claims": final_claims,
                    "claims_mapped": sum(
                        claim.mapped_slot is not None and claim.quarantine_reason is None
                        for claim in final_claims
                    ),
                }
            )
            self._store.persist(final_run)
            committed_snapshot = self._store.snapshot(self.household)
            committed_facts = self._store.facts_for(self.household)
            committed_evidence = self._store.evidence_records_for(self.household)
            for claim_id in recover_ids:
                if not self._held_recovery_present(
                    stamped[claim_id],
                    run_id=run.run_id,
                    population=populations[claim_id],
                    desired_evidence=write_evidence.get(claim_id),
                    planned_relationships=write_plan.relationships,
                    snapshot=committed_snapshot,
                    facts=committed_facts,
                    evidence=committed_evidence,
                ):
                    raise ValueError(
                        f"held-evidence recovery did not produce a current output for {claim_id}"
                    )
            audit_records = tuple(
                (
                    recovered_audits.get(claim.claim_id)
                    if recovered_audits.get(claim.claim_id) is not None
                    and recovered_audits[claim.claim_id].to_slot
                    == stamped[claim.claim_id].mapped_slot
                    else None
                )
                or ClaimRemapRecord(
                    run_id=run.run_id,
                    claim_id=claim.claim_id,
                    from_disposition=(
                        f"quarantine:{claim.quarantine_reason}"
                        if claim.quarantine_reason
                        else "evidence:other:claim_attributes_to_relative_not_subject"
                    ),
                    to_slot=stamped[claim.claim_id].mapped_slot,
                    basis=RemapBasis.reprocess,
                    rule_id=write_semantic_rules.get(claim.claim_id),
                    rule_version="e616-v1",
                    recorded_by="reprocess",
                    decision_ref=decision_ref,
                    recorded_at=recovered_at,
                )
                for claim in run.claims
                if claim.claim_id in recover_ids
            )
            for record in audit_records:
                self._store.append_claim_remap_record(record)
        return HeldRunRecovery(run=final_run, rows=tuple(rows), remap_records=audit_records)

    def _held_recovery_present(
        self,
        claim: Any,
        *,
        run_id: RunId,
        population: str,
        desired_evidence: EvidenceRecord | None,
        planned_relationships: Sequence[Any],
        snapshot: Any,
        facts: Sequence[Any],
        evidence: Sequence[EvidenceRecord],
    ) -> bool:
        """Verify an old reprocess receipt still has its effective derived output."""
        expected_relationships = (
            tuple(planned_relationships)
            if population == "relative_attribution"
            else tuple(
                relationship
                for relationship in planned_relationships
                if claim.family is not None and relationship.source_url == claim.source_url
            )
        )
        stored_relationships = self._store.research_relationships_for(self.household)
        if any(
            not any(relationship_content_equal(expected, stored) for stored in stored_relationships)
            for expected in expected_relationships
        ):
            return False
        superseded = {
            record.supersedes_record_id
            for record in evidence
            if record.supersedes_record_id is not None
        }
        current_evidence = [
            record
            for record in evidence
            if record.run_id == run_id
            and record.claim_id == claim.claim_id
            and record.record_id not in superseded
        ]
        if population == "relative_attribution":
            return bool(
                desired_evidence is not None
                and any(
                    _same_source_lineage(record, desired_evidence)
                    and record.subject_attribution == desired_evidence.subject_attribution
                    and record.detail == desired_evidence.detail
                    and record.attachment_reason == desired_evidence.attachment_reason
                    for record in current_evidence
                )
            )
        if claim.quarantine_reason is not None:
            return False
        if claim.mapped_slot is not None:
            if self.profile is not None:
                profile_slots = self._store.effective_slots_for_profile(
                    self.household, self.profile.person_id
                )
                slot = next((s for s in profile_slots if s.slot_name == claim.mapped_slot), None)
            else:
                slot = snapshot.slot(claim.mapped_slot)
            fact = next(
                (
                    row
                    for row in facts
                    if slot is not None
                    and row.fact_id == slot.fact_ref
                    and row.valid_to is None
                    and row.research_run_id == run_id
                    and row.source_url == claim.source_url
                    and row.source_date == claim.source_date
                    and row.date_status == claim.date_status
                ),
                None,
            )
            if fact is not None and (
                self.profile is None or fact.person_id == self.profile.person_id
            ):
                return True
        return bool(
            desired_evidence is not None
            and any(
                _same_source_lineage(record, desired_evidence)
                and record.subject_attribution == desired_evidence.subject_attribution
                and record.detail == desired_evidence.detail
                for record in current_evidence
            )
        )

    def _valid_incumbents(
        self,
        replan_run: ResearchRunRecord,
        neutral_snapshot: Any,
        facts: Sequence[Any],
    ) -> dict[str, str]:
        """Which currently-resolving claims still resolve the same slot under today's rules.

        Planned one claim at a time against the neutralized snapshot, so an incumbent is
        judged on its own merits and never on its position in claim order. An incumbent
        that no longer maps to its slot — the pre-slot-faithful misfiles ``remap`` exists
        to repair — is simply absent from the result, which leaves the slot open for
        whichever claim legitimately earns it (issue #280).
        """
        incumbents: dict[str, str] = {}
        for claim in replan_run.claims:
            slot = claim.mapped_slot
            if not slot or claim.quarantine_reason:
                continue
            solo = replan_run.model_copy(
                update={"claims": [claim], "claims_returned": 1, "claims_mapped": 0}
            )
            plan = self._mapping_plan(
                solo,
                snapshot=neutral_snapshot,
                facts=facts,
                profile_slots=self._neutral_profile_slots(
                    {
                        fact.fact_id
                        for fact in facts
                        if fact.research_run_id == replan_run.run_id and fact.valid_to is None
                    }
                ),
            )
            if (claim.claim_id, slot) in plan.mapped_claims:
                incumbents[slot] = str(claim.claim_id)
        return incumbents

    def hypothesize_entities(self, entity_name: str, deed_id: DeedId) -> list[EntityHypothesis]:
        """R3 — generate transient search directions and persist a zero-claim run."""
        require(CallSite.R3)
        return EntityHypothesisRunner(
            llm=self._llm,
            runs=self._store,
            config=self.config,
            clock=self._clock,
        ).hypothesize(entity_name, deed_id)

    def sweep(self, folio_anchors: list[Any]) -> ResearchRunRecord:
        """R4 — the watch sweep."""
        raise NotInMVP("research.sweep (R4)", "post-MVP on-ramp #7 (watch + fast lane)")

    # -- the state machine ---------------------------------------------------------------

    def _apply(self, run: ResearchRunRecord) -> ResearchRunRecord:
        run = self._bind_profile(run)
        # ``ResearchFlags`` is the pre-#283 household surface.  Letting a quiet second
        # adult's AMBIGUOUS outcome write it would make that adult park the first adult's
        # legacy score/render path, which is precisely the subtractive household behavior
        # ADR-0023 forbids.  Profile posture/cadence is the authoritative outcome surface
        # for a profile-bound pass; retain the existing flag behavior byte-for-byte for
        # the one-profile legacy path.
        previous = (
            ResearchFlags()
            if self.profile is not None and not self.legacy_profile_compatibility
            else self._flags()
        )
        decision = decide(run, previous)
        self.last_decision = decision
        route_only = run.call_site in ROUTE_ONLY_CALL_SITES

        # Gate + mapper in one transaction (Tech §2). The gate is inside the boundary
        # because its verdict is what authorises every write the mapper then makes.
        with research_transaction(self._store) as transactional:
            self.transactional = transactional
            verdict: GateVerdict | None = None
            plan: MappingPlan

            # Nothing a research pass returns touches a score until the gate passes
            # (F8.2a) — it runs BEFORE the mapper, never only at render. A run that is
            # neither evidential nor carrying claims has nothing to review and is not sent:
            # a refusal is not a document, and the reviewer is not free.
            #
            # A triage always goes through the gate. Its code assertions are free and they
            # are the layer that catches a verdict contradicting its own leads or an excluded
            # category in a lead label; the *adversarial* half still
            # only fires where there is something to grade, so a `none_found` costs nothing
            # to review (F8.2b, and `gates._is_worth_reviewing`).
            if run.outcome not in NON_EVIDENTIAL_OUTCOMES and (
                decision.evidential or run.claims or route_only
            ):
                try:
                    run, verdict, narrative_retain = _review_with_narrative_fallback(
                        self._gates, run
                    )
                except GateInfrastructureFailure as exc:
                    narrative_retain = _unreachable_review_reasons(exc)
                    verdict = None
            else:
                narrative_retain = []

            gated_run = _replace_gate_quarantines(run, verdict)

            if route_only:
                # R1 routes; it never cuts and never writes (FR2). Even a gate-passed,
                # identity-CONFIRMED triage resolves nothing: the deep pass is what earns
                # a fact, and a verdict is not evidence about a person.
                plan = empty_plan(gated_run, ROUTE_ONLY_REASON)
            elif decision.evidential and verdict is not None and verdict.passed:
                plan = self._plan(gated_run)
                plan.commit(self._store)
            elif decision.evidential and verdict is None:
                plan = empty_plan(gated_run, "review_unreachable")
            elif decision.evidential:
                plan = empty_plan(gated_run, "gate_rejected_run")
            else:
                # AMBIGUOUS / NOT_FOUND / refused / exhausted: zero facts, zero slots. The
                # claims (if any) are still persisted for inspection.
                plan = empty_plan(gated_run, check_identity_confirmed(run) or "run_not_evidential")

            persisted = self._persist_run(
                gated_run,
                verdict=verdict,
                plan=plan,
                retain=narrative_retain,
            )
            self._append_planned_relationships(plan)
            for record in plan.remaps:
                self._store.append_claim_remap_record(record)
            if not route_only and (self.profile is None or self.legacy_profile_compatibility):
                # No flag, in either direction. A triage that found nothing must not mark
                # the household `research_absent_run`, and one that found plenty must not
                # clear a park the deep pass set: the flags describe the deep pass's state
                # (F3.12, F3.13), and R1 has not done that work.
                self._write_flags(decision.flags)

        self.last_verdict = verdict
        self.last_report = plan.report()
        return persisted

    def _plan(self, run: ResearchRunRecord) -> MappingPlan:
        return self._mapping_plan(
            run,
            snapshot=self._store.snapshot(self.household),
            facts=self._store.facts_for(self.household),
        )

    def _mapping_plan(
        self,
        run: ResearchRunRecord,
        *,
        snapshot: Any,
        facts: Sequence[Any],
        incumbent_slots: Mapping[str, str] | None = None,
        profile_slots: Sequence[Any] | None = None,
        standard: AdmissionStandard = ADMISSION_STANDARD_V1,
        write_claim_ids: frozenset[ClaimId] | None = None,
    ) -> MappingPlan:
        """Build a plan through the profile rail when this pass owns a profile.

        ``remap`` and incumbent checks call the same helper as the ordinary mapper.  That
        makes the #280 protection independent of claim ordering and avoids a legacy
        household-addressed replay silently re-opening another adult's slot surface.
        """

        if self.profile is not None and not self.legacy_profile_compatibility:
            return build_profile_plan(
                run,
                profile=self.profile,
                profile_slots=(
                    profile_slots
                    if profile_slots is not None
                    else self._store.effective_slots_for_profile(
                        self.profile.household_id, self.profile.person_id
                    )
                ),
                snapshot=snapshot,
                facts=facts,
                config=self.config,
                incumbent_slots=incumbent_slots,
                standard=standard,
                write_claim_ids=write_claim_ids,
            )
        return build_plan(
            run,
            snapshot=snapshot,
            facts=facts,
            config=self.config,
            incumbent_slots=incumbent_slots,
            standard=standard,
            write_claim_ids=write_claim_ids,
        )

    def _append_planned_relationships(self, plan: MappingPlan) -> None:
        """Append new edges and preserve the first observation of exact undated replays."""

        existing_relationships = {
            relationship.relationship_fact_id: relationship
            for relationship in self._store.research_relationships_for(
                self.household, include_superseded=True
            )
        }
        for relationship in plan.relationships:
            existing = existing_relationships.get(relationship.relationship_fact_id)
            if (
                existing is not None
                and existing.source_date is None
                and relationship.source_date is None
            ):
                replay = relationship.model_copy(
                    update={
                        "valid_from": existing.valid_from,
                        "related_age_eligibility": _age_eligibility(
                            relationship.related_birth_date, observed_at=existing.valid_from
                        ),
                        "recorded_at": existing.recorded_at,
                    }
                )
                if relationship_content_equal(existing, replay):
                    continue
            self._store.append_research_relationship(relationship)

    def _neutral_profile_slots(self, fact_ids: set[Any]) -> Sequence[Any] | None:
        """Vacate only this profile's own run facts for an order-independent replay."""

        if self.profile is None or self.legacy_profile_compatibility:
            return None
        return [
            slot.model_copy(
                update={
                    "state": SlotState.UNKNOWN,
                    "fact_ref": None,
                    "as_of": None,
                    "resolved_by": None,
                }
            )
            if slot.fact_ref in fact_ids
            else slot
            for slot in self._store.effective_slots_for_profile(
                self.profile.household_id, self.profile.person_id
            )
        ]

    def _correct_mapped_slot(self, slot: str, *, reason: str) -> None:
        if self.profile is None or self.legacy_profile_compatibility:
            self._store.correct(self.household, slot, reason=reason)
            return
        self._store.correct_profile_slot(
            ProfileSlotRef(
                household_id=self.profile.household_id,
                person_id=self.profile.person_id,
                slot_name=slot,
            ),
            reason=reason,
        )

    def _persist_run(
        self,
        run: ResearchRunRecord,
        *,
        verdict: GateVerdict | None,
        plan: MappingPlan,
        retain: Sequence[PersistedRejectReason | str] = (),
    ) -> ResearchRunRecord:
        """Every run persists, whatever its outcome — with its verdict, its quarantine
        reasons and its mapped-slot stamps, because that ratio is the reviewer loop's
        signal (Tech §2/§3, F8.6).

        ``retain`` carries verdict reasons forward from a *superseded* verdict, which is
        how ``rereview`` appends a new verdict without erasing the one it replaces.
        """
        report = plan.report()
        update: dict[str, Any] = {
            "claims": apply_plan_to_claims(run, plan),
            "claims_mapped": report.claims_mapped,
        }
        if verdict is not None:
            update["review_state"] = ReviewState.passed if verdict.passed else ReviewState.rejected
            update["review_reasons"] = _dedupe_reasons(
                [*retain, *verdict.reasons, *verdict.quarantines]
            )
        elif retain:
            update["review_state"] = ReviewState.pending
            update["review_reasons"] = _dedupe_reasons(retain)
        updated = run.model_copy(update=update)
        self._store.persist(updated)
        return updated

    # -- store adaptors -------------------------------------------------------------------

    def _flags(self) -> ResearchFlags:
        return self._store.snapshot(self.household).research

    def _write_flags(self, flags: ResearchFlags) -> None:
        """Write the household's research flags through the typed store boundary."""
        self._store.set_research_flags(self.household, flags)

    def _connector_for(self, call_site: CallSite) -> Any:
        if call_site is self.call_site:
            if self._connector is None:
                self._connector = self._build_connector(call_site)
            return self._connector
        return self._build_connector(call_site)

    def _build_connector(self, call_site: CallSite) -> Any:
        parent_run_id = self.parent_r1_run_id if call_site is CallSite.R1 else self.parent_r2_run_id
        return DeepResearchConnector(
            household=self.household,
            llm=self._llm,
            runs=self._store,
            config=self.config,
            call_site=call_site,
            clock=self._clock,
            evaluation_run_id=self.evaluation_run_id,
            profile_id=self.profile.profile_id if self.profile is not None else None,
            person_id=self.profile.person_id if self.profile is not None else None,
            legacy_household_cache_key=self.legacy_profile_compatibility,
            anchor_digest=self.anchor_digest,
            parent_run_id=parent_run_id,
            generation=self.generation,
        )

    def _bind_profile(self, run: ResearchRunRecord) -> ResearchRunRecord:
        """Apply explicit profile provenance even when a test connector is injected.

        An injected connector is intentionally part of the public test seam.  Binding at
        the pass boundary keeps that seam unable to accidentally turn a second adult's
        run into an un-attributed household run.
        """

        if self.profile is None:
            return run
        if run.household_id != self.profile.household_id:
            raise ValueError("a profiled run must stay in its profile's household")
        if run.profile_id not in {None, self.profile.profile_id} or run.person_id not in {
            None,
            self.profile.person_id,
        }:
            raise ValueError("a research connector returned another profile's run")
        return run.model_copy(
            update={"profile_id": self.profile.profile_id, "person_id": self.profile.person_id}
        )

    def _run_by_id(self, run_id: RunId) -> ResearchRunRecord:
        found = self._store.get_run(run_id)
        if found is not None:
            if self.profile is None and found.profile_id is not None:
                raise ValueError("a profiled run must be mapped through its profile-bound pass")
            if self.profile is not None and (
                found.profile_id != self.profile.profile_id
                or found.person_id != self.profile.person_id
            ):
                raise ValueError("a profile-bound pass cannot operate on another profile's run")
            return found
        raise KeyError(f"no research run {run_id!r} is known to the configured store")

    def _report_from_persisted(self, run: ResearchRunRecord) -> MappingReport:
        return MappingReport(
            run_id=run.run_id,
            claims_returned=run.claims_returned or len(run.claims),
            claims_mapped=run.claims_mapped,
            quarantined=[
                (claim.claim_id, claim.quarantine_reason)
                for claim in run.claims
                if claim.quarantine_reason
            ],
            slots_resolved=[claim.mapped_slot for claim in run.claims if claim.mapped_slot],
            evidence_attached=[
                (claim.claim_id, claim.evidence_record_id)
                for claim in run.claims
                if claim.evidence_record_id
            ],
        )


__all__ = [
    "ROUTE_ONLY_CALL_SITES",
    "ROUTE_ONLY_REASON",
    "SUPERSEDED_VERDICT_PREFIX",
    "HeldClaimRecovery",
    "HeldRunRecovery",
    "RereviewOutcome",
    "RetainOnlyOutcome",
    "EvidenceAdmissionOutcome",
    "RemapChange",
    "RemapOutcome",
    "ResearchPass",
    "retained_reasons",
]
