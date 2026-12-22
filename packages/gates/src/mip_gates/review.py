"""``ReviewGates`` — the component's public surface (Architecture C.7).

Verdict in, verdict out. The gate decides *nothing* about what happens next: ``research``
quarantines and leaves slots UNKNOWN, ``assembler``/``delivery`` obey the render state
machine through ``store``. Only this component can produce a verdict, which is what keeps
"the gate runs twice" a structural fact rather than a convention (F8.2a).

Two depths, two depths of implementation, exactly as MVP §2 specifies:

* **Research review is complete** — the code assertion library *and* the adversarial
  reviewer on a distinct model (F8.2b), because a bad claim admitted here has already moved
  a score and poisoned the training signal before any render exists to catch it.
* **Render review is now both halves too** (Phase 3 step 3.1) — the code assertions
  (grounding, value match, identity, source+date, no-PII, no recommended action, state
  precondition) run first and cheap, and where they pass *and* config enables it, the
  adversarial reviewer runs on a distinct model (F8.2b). It stays coupled to
  ``dossier_prose`` in config: free LLM prose and the gate that reads it are turned on
  together or not at all (MVP §6), and a gate configured on without a reviewer behind it
  refuses to construct — so "turn the prose on and forget the gate" cannot happen quietly.

Gates never raise on *content*. Research retains its bounded infrastructure failure and
hold behavior. Render review records each route attempt and, on exhaustion, retains a
restricted factual projection or an explicit hold; that projection is never recorded as
a full model review.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from time import monotonic
from typing import Literal, cast

from mip_contracts.call_attribution import attributed_calls, attributed_render_calls
from mip_contracts.adoption import (
    CandidateQualification,
    CandidateSubjectKind,
    ReleaseClass,
)
from mip_contracts.config import (
    AppConfig,
    ComplianceConfig,
    RoutingEntry,
    assert_review_policies_valid,
)
from mip_contracts.enums import (
    IdentityStatus,
    RenderStatus,
    ReviewState,
    RunOutcome,
    TaskKind,
)
from mip_contracts.errors import (
    ConfigError,
    GateInfrastructureFailure,
    LLMError,
    LLMPreDispatchFailure,
)
from mip_contracts.gates import GATE_REJECT_CODES, GateVerdict, RejectReason
from mip_contracts.ids import ModelRef, RenderId
from mip_contracts.llm import CallLogEntry, LLMService, RoutedLLMService
from mip_contracts.render import FACTUAL_FALLBACK_NOTICE, RenderDoc, ReviewStatus
from mip_contracts.factual_projection import project_fallback, render_checksum
from mip_contracts.render_review import (
    FactualFallbackPacket,
    ReviewAttempt,
    ReviewDepth,
    ReviewEvidencePacket,
    ReviewFailureClass,
    ReviewVerdictRecord,
)
from mip_contracts.research import PersistedRejectReason, ResearchClaim, ResearchRunRecord
from mip_contracts.schemas import RESEARCH_REVIEWER_HARD_REJECTS
from mip_contracts.store import FACTUAL_FALLBACK_ACTOR, RenderStore, ResearchRunStore
from pydantic import ValidationError

from .assertions import (
    RenderContext,
    assert_narrative_backed_by_claims,
    check_render,
    check_research_run,
)
from .rubric import (
    RENDER_REVIEW_PROMPT_VERSION,
    RENDER_REVIEW_RUBRIC,
    RESEARCH_REVIEW_PROMPT_VERSION,
    RESEARCH_REVIEW_RUBRIC,
    RenderReviewRequest,
    RenderReviewResponse,
    ResearchReviewRequest,
    ResearchReviewResponse,
    ResearchReviewSubject,
    ReviewedClaim,
)
from .fallback import build_factual_fallback, classify_failure


@dataclass(frozen=True)
class ResearchReviewOutcome:
    """The verdict plus what the reviewer said that the verdict cannot carry.

    ``GateVerdict`` is frozen ``contracts`` and has no field for advisory signal, so the
    rubric's non-blocking dimensions (tone, "what we don't know" completeness) surface here
    for the reviewer loop (F8.6) rather than being dropped or smuggled into a reject code.
    """

    verdict: GateVerdict
    reviewer_called: bool
    tone_ok: bool = True
    unknowns_complete: bool = True
    notes: str = ""
    advisory: tuple[str, ...] = field(default_factory=tuple)
    quarantines: tuple[RejectReason, ...] = field(default_factory=tuple)
    attempts: tuple[ReviewAttempt, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class RenderReviewOutcome:
    """The render review verdict plus non-blocking rubric signals."""

    verdict: GateVerdict
    reviewer_called: bool
    grounding_ok: bool = True
    identity_discipline_ok: bool = True
    tone_ok: bool = True
    unknowns_complete: bool = True
    notes: str = ""
    advisory: tuple[str, ...] = field(default_factory=tuple)
    record: ReviewVerdictRecord | None = None
    packet: FactualFallbackPacket | None = None


def review_status_for(record: ReviewVerdictRecord) -> ReviewStatus:
    """Project one deliverable persisted verdict into its reader-visible status.

    A held verdict has no reader-facing document: callers must keep that render from
    delivery instead of inventing a status which the closed ``ReviewStatus`` contract
    deliberately cannot express.
    """
    if record.depth is ReviewDepth.held:
        raise ValueError("a held review verdict has no reader-visible review status")
    return ReviewStatus(
        state=cast(
            Literal["full", "alternate", "factual_fallback"],
            record.depth.value,
        ),
        notice=(FACTUAL_FALLBACK_NOTICE if record.depth is ReviewDepth.factual_fallback else None),
        reviewer_class=record.reviewer_class,
    )


class ReviewGates:
    """The ``Gates`` protocol, implemented (Architecture C.7).

    ``llm`` is optional so the assertion half can be exercised — by CI, by the bench, by a
    caller that has already decided not to spend — without a provider. A gate constructed
    without one performs code validation only and says so on the verdict's reviewer model.
    That mode is for a gate whose adversarial half is *off*: enabling render review without
    an llm raises :class:`ConfigError` rather than quietly reporting passes nobody reviewed.
    """

    def __init__(
        self,
        llm: LLMService | None = None,
        *,
        reviewer_model: ModelRef | str = ModelRef("unconfigured/reviewer"),
        config: AppConfig | None = None,
        compliance: ComplianceConfig | None = None,
        reviewer_routes: Mapping[TaskKind, Sequence[ModelRef | str]] | None = None,
        adoption_store: object | None = None,
    ) -> None:
        self.llm = llm
        self.reviewer_model = str(reviewer_model)
        self.config = config or AppConfig()
        self.compliance = compliance or self.config.compliance
        self.reviewer_routes = reviewer_routes
        self.adoption_store = adoption_store
        #: The last research review, including its advisory rubric signal.
        self.last_research_review: ResearchReviewOutcome | None = None
        self.last_render_review: RenderReviewOutcome | None = None

        if self.config.adversarial_render_review_enabled and self.llm is None:
            # The llm-optional mode above is for a gate whose adversarial half is *off*.
            # A gate configured on with no reviewer behind it would perform code validation
            # and report a pass — a render passing "the automated review gate" (FR3) that no
            # reviewer ever saw. Config couples prose to this flag precisely so it cannot be
            # enabled and forgotten; failing here keeps that coupling honest at construction
            # as well as at load.
            raise ConfigError(
                "adversarial render review is enabled but this gate was constructed without "
                "an llm: a configured-on gate with no reviewer would pass renders unreviewed "
                "(F8.2/FR3). Pass an llm service, or turn the flag off together with "
                "dossier_prose"
            )

    # -- Gates protocol -----------------------------------------------------------------

    def review_research(
        self, run: ResearchRunRecord, claims: Sequence[ResearchClaim] | None = None
    ) -> GateVerdict:
        """Pre-mapper (F8.2a). Nothing a research pass returns touches a score until this
        passes."""
        findings = check_research_run(run, claims, blocklist=self.compliance.no_scrape_blocklist)
        quarantines, reasons = _partition_claim_quarantines(findings)
        subject = list(claims) if claims is not None else list(run.claims)
        quarantined_ids = {reason.claim_id for reason in quarantines}
        reviewable = [claim for claim in subject if claim.claim_id not in quarantined_ids]
        reviewer_called = False
        response: ResearchReviewResponse | None = None
        reviewer_model = self.reviewer_model
        attempts: tuple[ReviewAttempt, ...] = ()

        if not reasons and self._is_worth_reviewing(run, reviewable):
            # The reviewer's spend belongs to the run it is grading, and the gate is the
            # only place holding both the run and the service that will be billed. Without
            # this the adversarial half of a research pass — including the retries a
            # reviewer outage costs — stayed unattributable in `call_log` (issue #103).
            with attributed_calls(self.llm, run.run_id):
                response, attempts, reviewer_model = self._call_reviewer(run, reviewable)
            reviewer_called = True
            reviewer_findings = _reasons_from(response, run, reviewable)
            reviewer_quarantines, reviewer_blockers = _partition_claim_quarantines(
                reviewer_findings
            )
            quarantines.extend(reviewer_quarantines)
            reasons.extend(reviewer_blockers)

            # A reviewer-discovered exclusion was present during the first narrative
            # check. Remove it from the backing corpus and prove the surviving narrative
            # does not smuggle the quarantined detail through a second channel.
            if reviewer_quarantines and run.narrative.strip():
                all_quarantined = {reason.claim_id for reason in quarantines}
                narrative_run = run.model_copy(
                    update={
                        "claims": [
                            claim for claim in subject if claim.claim_id not in all_quarantined
                        ]
                    }
                )
                narrative_reason = assert_narrative_backed_by_claims(narrative_run)
                if narrative_reason is not None:
                    reasons.append(narrative_reason)

        verdict = self._verdict(reasons, quarantines=quarantines).model_copy(
            update={
                "reviewer_model": (
                    reviewer_model
                    if reviewer_called or self.llm is not None
                    else "code-validation-only"
                ),
                "attempts": attempts if reviewer_called else (),
            }
        )
        self.last_research_review = ResearchReviewOutcome(
            verdict=verdict,
            reviewer_called=reviewer_called,
            tone_ok=response.tone_ok if response else True,
            unknowns_complete=response.unknowns_complete if response else True,
            notes=response.notes if response else "",
            advisory=_advisory(response),
            quarantines=tuple(quarantines),
            attempts=attempts if reviewer_called else (),
        )
        return verdict

    def review_render(
        self,
        doc: RenderDoc,
        *,
        context: RenderContext | None = None,
        evidence: ReviewEvidencePacket | None = None,
    ) -> GateVerdict:
        """Pre-delivery. Code validation and adversarial render review when enabled."""
        reasons = check_render(doc, context=context)
        reviewer_called = False
        response: RenderReviewResponse | None = None
        attempts: list[ReviewAttempt] = []
        depth = ReviewDepth.full
        packet = None
        projection_checksum = None
        held_reason = None
        policy = next(
            (item for item in self.config.review.policies if item.task is TaskKind.render_review),
            None,
        )
        model = self.reviewer_model

        if not reasons and self.config.adversarial_render_review_enabled and self.llm is not None:
            # The reviewer's spend belongs to the render it is grading (issue #186). The
            # render row is already committed — `assembler.review_dossier` moves it to
            # `review_pending` before calling here — so unlike the research half this
            # correlation lands in a column with a foreign key behind it. A doc reviewed
            # without a `render_id` is a caller that never created the draft; it stays
            # unattributed rather than being given an id that references nothing.
            with attributed_render_calls(self.llm, doc.render_id):
                route = self._route_for(TaskKind.render_review)
                if policy is None:
                    route = ()
                for rung_index, rung in enumerate(route):
                    start = monotonic()
                    call_count = self._call_log_count()
                    try:
                        if self._is_forbidden_local_rung(rung):
                            raise LLMPreDispatchFailure("local", f"remote reviewer rung {rung!r}")
                        same_model = (
                            policy is not None
                            and policy.independence == "same_model_separate_context"
                        )
                        self._require_same_model_adoption(TaskKind.render_review, rung)
                        if same_model and evidence is None:
                            raise ConfigError(
                                "same-model separate-context review requires a store-built "
                                "evidence packet"
                            )
                        if not same_model and evidence is not None:
                            raise ConfigError(
                                "only same-model separate-context review may receive an "
                                "evidence packet"
                            )
                        configured = self.config.routing.chain_for(TaskKind.render_review)
                        if configured and str(rung) not in {str(item) for item in configured}:
                            raise ConfigError("review rung is outside the configured route")
                        proposed_routing = self.config.routing.model_copy(
                            update={
                                "entries": [
                                    entry
                                    for entry in self.config.routing.entries
                                    if entry.task is not TaskKind.render_review
                                ]
                                + [
                                    RoutingEntry(
                                        task=TaskKind.render_review, chain=[ModelRef(str(rung))]
                                    )
                                ]
                            }
                        )
                        assert_review_policies_valid(proposed_routing, self.config.review)
                        response = self._review_with_route(
                            doc,
                            str(rung),
                            evidence=evidence,
                        )
                    except (LLMError, ValidationError, TimeoutError, ConfigError) as exc:
                        attempts.extend(
                            self._failed_attempts(
                                TaskKind.render_review,
                                rung,
                                rung_index,
                                exc,
                                call_count,
                                start,
                            )
                        )
                        continue
                    reviewer_reasons = _render_reasons_from(response)
                    attempts.extend(
                        self._completed_attempts(
                            TaskKind.render_review,
                            rung,
                            rung_index,
                            "rejected" if reviewer_reasons else "passed",
                            call_count,
                            start,
                        )
                    )
                    model = str(rung)
                    depth = ReviewDepth.full if rung_index == 0 else ReviewDepth.alternate
                    reasons.extend(reviewer_reasons)
                    break
                else:
                    held_reason = (
                        attempts[-1].failure_class.value
                        if attempts and attempts[-1].failure_class
                        else ReviewFailureClass.route_forbidden.value
                    )
                    depth = ReviewDepth.held
                    if (
                        policy is not None
                        and policy.fallback == "factual"
                        and doc.render_id is not None
                        and doc.household is not None
                    ):
                        packet = build_factual_fallback(doc, context)
                        if packet.facts:
                            depth = ReviewDepth.factual_fallback
                            held_reason = None
                            projection_checksum = render_checksum(project_fallback(doc, packet))
                        else:
                            held_reason = ReviewFailureClass.evidence_failure.value
            reviewer_called = bool(attempts)

        verdict = self._verdict(reasons).model_copy(
            update={
                "passed": not reasons and depth is not ReviewDepth.held,
                "depth": depth,
                "attempts": tuple(attempts),
                "reviewer_model": model
                if attempts
                else ("code-validation-only" if self.llm is None else model),
            }
        )
        record = ReviewVerdictRecord(
            depth=depth,
            policy_key=f"render_review:{policy.independence if policy else 'unconfigured'}",
            policy_version="619-s1",
            attempts=tuple(attempts),
            reviewer_class="deterministic"
            if depth in {ReviewDepth.held, ReviewDepth.factual_fallback} or not attempts
            else ("local_model" if model.startswith(("codex/", "local/")) else "remote_model"),
            fallback_packet_checksum=packet.content_checksum
            if depth is ReviewDepth.factual_fallback and packet
            else None,
            projection_checksum=projection_checksum,
            held_reason=held_reason,
            excluded_line_count=len(packet.excluded) if packet else 0,
            recorded_at=verdict.at,
        )
        self.last_render_review = RenderReviewOutcome(
            verdict=verdict,
            reviewer_called=reviewer_called,
            grounding_ok=response.grounding_ok if response else True,
            identity_discipline_ok=response.identity_discipline_ok if response else True,
            tone_ok=response.tone_ok if response else True,
            unknowns_complete=response.unknowns_complete if response else True,
            notes=response.notes if response else "",
            advisory=_advisory_render(response),
            record=record,
            packet=packet,
        )
        return verdict

    def persist_render_verdict(
        self, store: RenderStore, render_id: RenderId, verdict: GateVerdict
    ) -> RenderId:
        outcome = self.last_render_review
        if outcome is None or outcome.verdict != verdict or outcome.record is None:
            raise ValueError("persistence requires the exact last render verdict")
        if verdict.depth is ReviewDepth.factual_fallback:
            assert outcome.packet is not None
            original = store.render_doc(render_id)
            projected = project_fallback(original, outcome.packet)
            held = ReviewVerdictRecord(
                depth=ReviewDepth.held,
                policy_key=outcome.record.policy_key,
                policy_version=outcome.record.policy_version,
                attempts=verdict.attempts,
                reviewer_class="deterministic",
                held_reason="projected_to_factual_fallback",
                recorded_at=verdict.at,
            )
            persist_render_verdict(
                store,
                render_id,
                verdict.model_copy(update={"passed": False, "depth": ReviewDepth.held}),
                held,
            )
            render_id = store.create_draft(projected)
            store.transition(render_id, RenderStatus.review_pending, by="assembler")
            record = ReviewVerdictRecord.model_validate(
                {
                    **outcome.record.model_dump(exclude={"content_checksum"}),
                    "projection_checksum": render_checksum(store.render_doc(render_id)),
                }
            )
        else:
            record = outcome.record
        persist_render_verdict(store, render_id, verdict, record)
        self.last_render_review = replace(outcome, record=record)
        return render_id

    # -- internals ----------------------------------------------------------------------

    def _verdict(
        self,
        reasons: list[RejectReason],
        *,
        quarantines: list[RejectReason] | None = None,
    ) -> GateVerdict:
        return GateVerdict(
            passed=not reasons,
            reasons=reasons,
            quarantines=quarantines or [],
            reviewer_model=self.reviewer_model if self.llm else "code-validation-only",
            at=datetime.now(tz=UTC),
        )

    def _is_worth_reviewing(
        self, run: ResearchRunRecord, claims: Sequence[ResearchClaim] | None
    ) -> bool:
        """A zero-claim run has no evidence to grade.

        AMBIGUOUS, NOT_FOUND, refused and exhausted runs return nothing that can resolve a
        slot, so the adversarial pass would be spend with no decision attached to it — and
        the code assertions have already checked the only things such a run can get wrong
        (identity shape, candidate list, contact details, an invented narrative).
        """
        if self.llm is None:
            return False
        if run.outcome in {RunOutcome.refused, RunOutcome.exhausted, RunOutcome.error}:
            return False
        subject = list(claims) if claims is not None else list(run.claims)
        return bool(subject)

    def _route_for(self, task: TaskKind) -> tuple[ModelRef, ...]:
        """Read an injected route first, then a routed service, never manufacture one."""
        if self.reviewer_routes is not None:
            return tuple(ModelRef(str(model)) for model in self.reviewer_routes.get(task, ()))
        if self.llm is not None and isinstance(self.llm, RoutedLLMService):
            return tuple(ModelRef(str(model)) for model in self.llm.route_for(task))
        return (ModelRef(self.reviewer_model),)

    def _is_forbidden_local_rung(self, rung: ModelRef) -> bool:
        return (
            self.llm is not None
            and isinstance(self.llm, RoutedLLMService)
            and self.llm.is_local_only()
            and not str(rung).startswith(("codex/", "local/"))
        )

    def _require_same_model_adoption(self, task: TaskKind, rung: ModelRef) -> None:
        """Fail closed unless the exact same-model policy is the live adopted candidate.

        Direct gate construction is retained for the pre-adoption acceptance runner. Every
        production composition injects its durable store; once injected, caller-provided
        config references are only locators and never qualification by themselves.
        """
        policy = next((item for item in self.config.review.policies if item.task is task), None)
        if policy is None or policy.independence != "same_model_separate_context":
            return
        if self.adoption_store is None:
            return
        if not policy.acceptance_evidence or not policy.adoption_decision:
            raise ConfigError("same-model review policy has no durable adoption references")

        store = self.adoption_store
        try:
            decision = store.acceptance_decision_by_ref(policy.adoption_decision)  # type: ignore[attr-defined]
            evidence = (
                store.acceptance_evidence_for_evaluation(decision.evaluation_ref)  # type: ignore[attr-defined]
                if decision is not None
                else None
            )
            snapshot = (
                store.active_adoption_qualification(  # type: ignore[attr-defined]
                    candidate_ref=decision.candidate_ref,
                    decision_ref=decision.content_checksum,
                )
                if decision is not None
                else None
            )
        except Exception as exc:  # noqa: BLE001 - a broken authority read must fail closed
            raise ConfigError("same-model review adoption authority is unavailable") from exc

        expected_policy_key = f"{task.value}:{rung}"
        if decision is None or evidence is None or snapshot is None:
            raise ConfigError(
                f"same-model review policy {expected_policy_key!r} lacks current, "
                "policy-bound acceptance evidence and a promote decision"
            )
        candidate = evidence.candidate
        if (
            policy.adoption_decision != decision.content_checksum
            or policy.acceptance_evidence != evidence.content_checksum
            or evidence.evaluation_ref != decision.evaluation_ref
            or evidence.preregistration_ref != decision.preregistration_ref
            or candidate.content_checksum != decision.candidate_ref
            or candidate.subject_kind is not CandidateSubjectKind.review_policy
            or candidate.subject_key != expected_policy_key
            or candidate.release_class is not ReleaseClass.research_review_route
            or candidate.qualification is not CandidateQualification.qualified
            or snapshot.candidate != candidate
            or snapshot.decision != decision
        ):
            raise ConfigError(
                f"same-model review policy {expected_policy_key!r} lacks current, "
                "policy-bound acceptance evidence and a promote decision"
            )

    def _call_reviewer(
        self, run: ResearchRunRecord, claims: Sequence[ResearchClaim] | None
    ) -> tuple[ResearchReviewResponse, tuple[ReviewAttempt, ...], str]:
        assert self.llm is not None  # guarded by _is_worth_reviewing
        payload = ResearchReviewRequest(
            rubric=RESEARCH_REVIEW_RUBRIC,
            hard_rejects=tuple(
                "any claim without a source URL; source_date='undated' is explicitly valid"
                if item == "any claim without URL + date"
                else item
                for item in RESEARCH_REVIEWER_HARD_REJECTS
            ),
            subject=_subject_of(run, claims),
        )
        attempts: list[ReviewAttempt] = []
        last: Exception | None = None
        for rung_index, rung in enumerate(self._route_for(TaskKind.research_review)):
            start = monotonic()
            call_count = self._call_log_count()
            try:
                if self._is_forbidden_local_rung(rung):
                    raise LLMPreDispatchFailure("local", f"remote reviewer rung {rung!r}")
                self._require_same_model_adoption(TaskKind.research_review, rung)
                configured = self.config.routing.chain_for(TaskKind.research_review)
                if configured and str(rung) not in {str(item) for item in configured}:
                    raise ConfigError("review rung is outside the configured route")
                response = self.llm.complete(
                    TaskKind.research_review,
                    payload,
                    ResearchReviewResponse,
                    model=rung,
                    prompt=_research_review_prompt(payload),
                )
            except (LLMError, ValidationError, TimeoutError, ConfigError) as exc:
                last = exc
                attempts.extend(
                    self._failed_attempts(
                        TaskKind.research_review,
                        rung,
                        rung_index,
                        exc,
                        call_count,
                        start,
                    )
                )
                continue
            attempts.extend(
                self._completed_attempts(
                    task=TaskKind.research_review,
                    rung=rung,
                    rung_index=rung_index,
                    outcome="rejected" if response.findings else "passed",
                    call_count=call_count,
                    start=start,
                )
            )
            return response, tuple(attempts), str(rung)
        failure = GateInfrastructureFailure(
            "the adversarial reviewer could not be reached across configured route "
            f"{[str(attempt.model) for attempt in attempts]}: {last}. "
            "A run is never passed unreviewed — an unreachable gate holds the run"
        )
        failure.attempts = tuple(attempts)  # type: ignore[attr-defined]
        raise failure from last

    def _call_log_count(self) -> int:
        return len(self.llm.cost_report().calls) if self.llm is not None else 0

    def _call_rows_since(self, call_count: int) -> tuple[CallLogEntry, ...]:
        if self.llm is None:
            return ()
        calls = tuple(self.llm.cost_report().calls)
        return calls[call_count:] if call_count <= len(calls) else ()

    def _failed_attempts(
        self,
        task: TaskKind,
        rung: ModelRef,
        rung_index: int,
        exc: Exception,
        call_count: int,
        start: float,
    ) -> tuple[ReviewAttempt, ...]:
        rows = self._call_rows_since(call_count)
        failure_class = classify_failure(exc)
        if rows:
            return tuple(
                ReviewAttempt(
                    task=task,
                    model=row.model,
                    rung_index=rung_index,
                    outcome="failed",
                    failure_class=failure_class,
                    error_code=row.error_code or type(exc).__name__,
                    provider_call_id=row.provider_call_id,
                    duration_ms=row.duration_ms,
                )
                for row in rows
            )
        return (
            ReviewAttempt(
                task=task,
                model=rung,
                rung_index=rung_index,
                outcome="failed",
                failure_class=failure_class,
                error_code=type(exc).__name__,
                duration_ms=int((monotonic() - start) * 1000),
            ),
        )

    def _completed_attempts(
        self,
        task: TaskKind,
        rung: ModelRef,
        rung_index: int,
        outcome: Literal["passed", "rejected"],
        call_count: int,
        start: float,
    ) -> tuple[ReviewAttempt, ...]:
        rows = self._call_rows_since(call_count)
        if not rows:
            return (
                ReviewAttempt(
                    task=task,
                    model=rung,
                    rung_index=rung_index,
                    outcome=outcome,
                    duration_ms=int((monotonic() - start) * 1000),
                ),
            )
        attempts = [
            ReviewAttempt(
                task=task,
                model=row.model,
                rung_index=rung_index,
                outcome="failed",
                failure_class=ReviewFailureClass.malformed_response,
                error_code=row.error_code or "LLMSchemaError",
                provider_call_id=row.provider_call_id,
                duration_ms=row.duration_ms,
            )
            for row in rows[:-1]
        ]
        last = rows[-1]
        attempts.append(
            ReviewAttempt(
                task=task,
                model=last.model,
                rung_index=rung_index,
                outcome=outcome,
                error_code=last.error_code,
                provider_call_id=last.provider_call_id,
                duration_ms=last.duration_ms,
            )
        )
        return tuple(attempts)

    def _review_with_route(
        self,
        doc: RenderDoc,
        model: str,
        *,
        evidence: ReviewEvidencePacket | None = None,
    ) -> RenderReviewResponse:
        assert self.llm is not None
        payload = RenderReviewRequest(
            rubric=RENDER_REVIEW_RUBRIC,
            doc=doc,
            evidence=evidence,
        )
        return self.llm.complete(
            TaskKind.render_review,
            payload,
            RenderReviewResponse,
            model=ModelRef(model),
            prompt=_render_review_prompt(payload),
        )


# --------------------------------------------------------------------------------------
# Verdict persistence (rejection reasons feed the reviewer loop, F8.6)
# --------------------------------------------------------------------------------------


def persist_research_verdict(
    store: ResearchRunStore, run: ResearchRunRecord, verdict: GateVerdict
) -> ResearchRunRecord:
    """Persist the reviewed run with its verdict.

    "A rejected run persists with ``review_state='rejected'`` and its reasons; slots stay
    UNKNOWN" (Tech §8). Persisting the *rejection* is the point: refusals, ambiguities and
    rejections are prompt-tuning signal, not failures to discard.
    """
    reviewed = run.model_copy(
        update={
            "review_state": ReviewState.passed if verdict.passed else ReviewState.rejected,
            "review_reasons": [
                PersistedRejectReason.from_value(reason)
                for reason in [*verdict.reasons, *verdict.quarantines]
            ],
        }
    )
    store.persist(reviewed)
    return reviewed


def persist_render_verdict(
    store: RenderStore,
    render_id: RenderId,
    verdict: GateVerdict,
    record: ReviewVerdictRecord | None = None,
    *,
    by: str = "gates",
) -> None:
    """Record the exact review depth before its terminal transition (X27).

    This is the sole production writer of accepted/held review transitions. Content
    rejection returns to draft; fallback acceptance requires the projected row checksum.
    Replaying the same record after a crash between persistence and transition is safe.
    """
    if record is None:
        record = ReviewVerdictRecord(
            depth=verdict.depth,
            policy_key="render_review:legacy",
            policy_version="619-s1",
            attempts=verdict.attempts,
            reviewer_class="deterministic" if not verdict.attempts else "remote_model",
            recorded_at=verdict.at,
        )
    if record.depth is not verdict.depth or record.attempts != verdict.attempts:
        raise ValueError("verdict and persisted review record disagree")
    target = RenderStatus.draft
    actor = verdict.reviewer_model or by
    if record.depth is ReviewDepth.held:
        target = RenderStatus.review_held
    elif verdict.passed:
        target = (
            RenderStatus.review_passed_fallback
            if record.depth is ReviewDepth.factual_fallback
            else RenderStatus.review_passed
        )
        if record.depth is ReviewDepth.factual_fallback:
            actor = FACTUAL_FALLBACK_ACTOR
    store.record_review_verdict(render_id, record)
    if store.render_status(render_id) is not target:
        store.transition(render_id, target, by=actor, fallback_checksum=record.projection_checksum)


# --------------------------------------------------------------------------------------
# Payload / response plumbing
# --------------------------------------------------------------------------------------


def _subject_of(
    run: ResearchRunRecord, claims: Sequence[ResearchClaim] | None
) -> ResearchReviewSubject:
    subject = list(claims) if claims is not None else list(run.claims)
    return ResearchReviewSubject(
        identity_status=cast(IdentityStatus, run.identity_status),
        identity_anchors_used=list(run.identity_anchors_used),
        ambiguous_candidates=list(run.ambiguous_candidates),
        claims=[
            ReviewedClaim(
                index=index,
                category=claim.category,
                state=claim.state,
                claim=claim.claim,
                source_url=claim.source_url,
                source_date=(claim.source_date.isoformat() if claim.source_date else "undated"),
                confidence=claim.confidence,
                anchors=list(claim.anchors),
            )
            for index, claim in enumerate(subject)
        ],
        unknowns=list(run.unknowns),
        contradictions=list(run.contradictions),
        sources_checked_but_empty=list(run.sources_checked_but_empty),
        narrative=run.narrative,
    )


def _reasons_from(
    response: ResearchReviewResponse,
    run: ResearchRunRecord,
    claims: Sequence[ResearchClaim] | None,
) -> list[RejectReason]:
    subject = list(claims) if claims is not None else list(run.claims)
    reasons: list[RejectReason] = []
    for finding in response.findings:
        claim_id = None
        if finding.claim_index is not None and 0 <= finding.claim_index < len(subject):
            claim_id = subject[finding.claim_index].claim_id
        reasons.append(
            RejectReason(
                code=finding.code,
                detail=f"adversarial reviewer: {finding.detail}",
                claim_id=claim_id,
            )
        )
    return reasons


def _partition_claim_quarantines(
    reasons: Sequence[RejectReason],
) -> tuple[list[RejectReason], list[RejectReason]]:
    """Split claim exclusions from blockers.

    Under ADR-0026, category-based claim quarantining is retired and redaction occurs at
    render time. Findings returned by the gate or reviewer remain run blockers.
    """
    return [], list(reasons)


def _advisory(response: ResearchReviewResponse | None) -> tuple[str, ...]:
    if response is None:
        return ()
    out: list[str] = []
    if not response.tone_ok:
        out.append("tone: the reviewer judged the register wrong for business diligence")
    if not response.unknowns_complete:
        out.append("unknowns: the reviewer judged the 'what we don't know' block incomplete")
    return tuple(out)


@dataclass(frozen=True)
class _Prompt:
    """What ``llm.complete(prompt=…)`` accepts, declared structurally.

    ``llm`` owns no prompt content and ``gates`` owns the review rubric (Architecture B.3),
    so the reviewer's prompt is rendered here. Declared locally rather than imported from
    ``mip_llm`` for the same reason ``research`` declares its own — the service accepts it
    structurally, and importing the llm package to name a shape would buy a cross-component
    dependency for nothing.
    """

    system: str
    user: str
    version: str = RENDER_REVIEW_PROMPT_VERSION


def _research_review_prompt(payload: ResearchReviewRequest) -> _Prompt:
    """The rubric as the system text, the run under review as the thing to be graded.

    The reviewer sees the claims, narrative and identity shape the research pass produced —
    the same subject the code assertions already checked — and nothing else (F8.2b).
    """
    return _Prompt(
        system=payload.rubric,
        user=(
            "Review the research run below. Hard-reject codes you may use: "
            f"{list(payload.hard_rejects)}.\n\n"
            "Every claim below already has a source_date field. The literal value "
            "'undated' is an explicit, valid date state, not a missing field. Structural "
            "date-field validation happened before this review.\n\n"
            "It is JSON; grade the claims and narrative a reader would see.\n\n"
            + payload.subject.model_dump_json(indent=2)
        ),
        version=RESEARCH_REVIEW_PROMPT_VERSION,
    )


def _render_review_prompt(payload: RenderReviewRequest) -> _Prompt:
    """The rubric as the system text, the document as the thing to be graded.

    The reviewer sees the assembled document and nothing else — no snapshot, no scores, no
    vault notes. It grades what would surface, which is what F8.2 is about.
    """
    return _Prompt(
        system=payload.rubric,
        user=(
            "Review the rendered document below. It is JSON; grade the text a reader would "
            "see.\n\n" + payload.doc.model_dump_json(indent=2)
        ),
    )


def _render_reasons_from(response: RenderReviewResponse) -> list[RejectReason]:
    """Turn a reviewer response into reject reasons, on the system's vocabulary.

    Two rules, both about not letting the reviewer define the record. Reject codes are
    validated against the frozen registry — the schema already restricts them, and this is
    the belt to that braces, because these reasons are persisted and feed the reviewer loop
    (F8.6); a code the registry does not define makes that record unreadable. And a
    ``passed: false`` with no codes still rejects: a reviewer that says "no" without saying
    why is a rejection whose reason is that it gave none, never a pass.
    """
    reasons: list[RejectReason] = []
    seen: set[str] = set()
    reviewer_note = response.notes.strip()

    def detail_for(code: str) -> str:
        base = f"adversarial render review: {GATE_REJECT_CODES[code]}"
        return f"{base} Reviewer note: {reviewer_note}" if reviewer_note else base

    for code in response.reasons:
        if code not in GATE_REJECT_CODES:  # pragma: no cover - the schema forbids it first
            reasons.append(
                RejectReason(
                    code="gate_not_implemented",
                    detail=(
                        f"the render reviewer returned {code!r}, which is not in the frozen "
                        "reject-code registry; a reviewer does not get to invent the "
                        "vocabulary its verdict is recorded in"
                    ),
                )
            )
            continue
        if code in seen:
            continue
        seen.add(code)
        reasons.append(RejectReason(code=code, detail=detail_for(code)))

    # The two blocking dimensions, in case the reviewer set the flag but named no code.
    if not response.grounding_ok and "sentence_ungrounded" not in seen:
        seen.add("sentence_ungrounded")
        reasons.append(
            RejectReason(
                code="sentence_ungrounded",
                detail=(
                    "adversarial render review: the grounding dimension failed"
                    + (f" Reviewer note: {reviewer_note}" if reviewer_note else "")
                ),
            )
        )
    if not response.identity_discipline_ok and "sentence_value_mismatch" not in seen:
        seen.add("sentence_value_mismatch")
        reasons.append(
            RejectReason(
                code="sentence_value_mismatch",
                detail=(
                    "adversarial render review: the document appears to mix a different "
                    "same- or similar-name person"
                    + (f" Reviewer note: {reviewer_note}" if reviewer_note else "")
                ),
            )
        )

    if not response.passed and not reasons:
        reasons.append(
            RejectReason(
                code="gate_not_implemented",
                detail=(
                    "the render reviewer rejected the render and named no reason; a verdict "
                    "with no reason cannot tune a prompt (F8.6), so it is recorded as the "
                    "gate failing closed"
                ),
            )
        )
    return reasons


def _advisory_render(response: RenderReviewResponse | None) -> tuple[str, ...]:
    if response is None:
        return ()
    out: list[str] = []
    if not response.tone_ok:
        out.append("tone: the reviewer judged the register wrong for business diligence")
    if not response.unknowns_complete:
        out.append("unknowns: the reviewer judged the 'what we don't know' block incomplete")
    return tuple(out)


__all__ = [
    "RenderReviewOutcome",
    "ResearchReviewOutcome",
    "ReviewGates",
    "persist_render_verdict",
    "persist_research_verdict",
    "review_status_for",
]
