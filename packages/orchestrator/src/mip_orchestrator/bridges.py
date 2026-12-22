"""Composition bridges — glue that belongs to the composition root, not to the runner.

Two rungs of the MVP ladder cannot be pure functions of a
:class:`~mip_contracts.stages.StageContext` alone, because ``contracts`` v1.0 froze the
stage contract before it froze readers for scores and research runs:

* **dossier** — ``assemble_dossier(household, *, store, score, runs)`` needs a score row and
  the household's research runs as arguments. ``mip_assembler.stages:dossier`` is therefore
  deliberately unimplemented by ``assembler`` (step 7): inventing a contracts-level reader
  to save a caller an argument would be a contracts change made for convenience;
* **score** — ``mip_scoring.stages:score`` is real and pure, and returns its row in
  ``detail`` rather than writing it, because a stage that persisted would be doing the
  runner's job at a stage transition (Architecture B.6).

So the glue lives here: in the composition layer, reaching every component by
config-named entry point exactly as the CLI does, with no static import anywhere. When
``contracts`` grows score/run readers, :func:`dossier_stage` moves into
``mip_assembler.stages:dossier`` and the config override that names it is deleted. Nothing
else changes — which is the test of whether this is glue or a design decision.

Phase 2 step 2.10 adds the operator tools' glue for the same reason and on the same terms:
``mip dossier`` re-renders through :func:`render_dossier` — *the* render path, shared
verbatim with the ladder's rung, so "no gate bypass" is structural rather than reviewed —
and ``mip rereview`` reads a run by id (:func:`read_run`, duck-typed like the score reader)
and hands it to ``research``'s own gate → mapper transaction.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast

from mip_contracts.assessment import (
    ASSESSED_STATES,
    DEFAULT_PROVISIONAL_WEIGHTS,
    Attribution,
    DimensionMeasurement,
    HouseholdAssessment,
    ProvisionalWeights,
    aggregate_household_assessment,
)
from mip_contracts.calibration import CANDIDATE_FEATURE_REGISTRY, AdmissionState
from mip_contracts.coverage import suppressed_research_run_id
from mip_contracts.digest import CapacityBandEvidence
from mip_contracts.domain import HouseholdSnapshot, ResearchFlags, ScoreRow, Slot
from mip_contracts.enums import (
    AgeLabel,
    ArtifactKind,
    CallSite,
    DevelopmentClass,
    IdentityStatus,
    MemberFollowerSignalCategory,
    OutcomeKind,
    RenderStatus,
    SlotState,
    StageStatus,
    TaskKind,
    TimeBasis,
)
from mip_contracts.evaluation import ArtifactLineage
from mip_contracts.factual_projection import project_fallback, render_checksum
from mip_contracts.features import MeasurementAvailability
from mip_contracts.ids import HouseholdId, Money, PersonId, ProfileId, RunId
from mip_contracts.person_profile import HouseholdProjection, PersonProfile, ProfileProjectionInput
from mip_contracts.profile_projection import project_household
from mip_contracts.render_review import ReviewDepth, ReviewVerdictRecord
from mip_contracts.slots import DIMENSION_OF_SLOT
from mip_contracts.stages import StageContext, StageResult
from mip_contracts.store import Store

from .entrypoints import load_entrypoint
from .render_assessment import render_assessment_for

#: Composition-injected handles the runner places on every stage's ``StageConfig.settings``.
#: Declared as constants because they are a convention, and an undeclared convention is a
#: magic string waiting to be typo'd.
SETTING_STORE = "store"
SETTING_OUT_DIR = "out_dir"
SETTING_CONFIG = "app_config"
#: The built ``LLMService`` (or the stub). The dossier rung needs it for two things the
#: render path grew in Phase 3: ``dossier_prose`` produces the short version, and the
#: adversarial render reviewer sits behind the same service (F8.2/F8.2b).
SETTING_LLM = "llm"
#: The instantiated connector waterfall, built from ``runtime.connectors`` (Phase 2 §3).
#: ``enrich_free`` reads it from here, so registering a connector is a config edit.
SETTING_CONNECTORS = "connector_registry"
# Optional S3 verifier for sourced-note measurement/adoption qualification. S5 installs
# the real #618/#622 collaborators; absence leaves notes useful as attributed context only.
SETTING_NOTE_QUALIFICATION_PROJECTOR = "note_qualification_projector"
# The scoring component stays closed over household snapshots.  The composition root
# installs this callback when its store implements the co-primary profile reader.
SETTING_PROFILE_SCORE_ADAPTER = "profile_score_adapter"

_C17_FEATURE_KEY = "personal_capacity_estimate"
_C17_DECLARATION = next(
    row for row in CANDIDATE_FEATURE_REGISTRY if row.measurement_key == _C17_FEATURE_KEY
)

#: Entry points the dossier bridge reaches. All overridable per deployment.
DEFAULT_BRIDGE_ENTRYPOINTS: dict[str, str] = {
    "assemble_dossier": "mip_assembler:assemble_dossier",
    "connector_sentence_table": "mip_assembler:connector_sentence_table",
    "section_named": "mip_assembler:section_named",
    "assemble_digest": "mip_assembler:assemble_digest",
    "digest_select": "mip_assembler:select",
    "household_connections": "mip_assembler:household_connections",
    "review_dossier": "mip_assembler:review_dossier",
    "render_markdown": "mip_assembler.markdown:render_markdown",
    "render_html": "mip_assembler:render_html",
    "render_pdf": "mip_assembler:render_pdf",
    "assert_html_compliance": "mip_gates.assertions:assert_html_render_compliance",
    "gates": "mip_gates:ReviewGates",
    "persist_render_verdict": "mip_gates:persist_render_verdict",
    "review_status_for": "mip_gates:review_status_for",
    "render_context": "mip_gates.assertions:RenderContext",
    "delivery": "mip_delivery:FileDelivery",
    "dossier_body": "mip_delivery:DossierBody",
    "email_delivery": "mip_delivery:EmailDelivery",
    "email_body": "mip_delivery:EmailBody",
    "build_smtp_transport": "mip_delivery:build_smtp_transport",
    #: ``mip delivery test-send``'s fixture message. Named here rather than imported for
    #: the reason every other collaborator is: orchestrator depends on contracts and drives
    #: the rest.
    "build_transport_check_message": "mip_delivery:build_transport_check_message",
    "build_smtp_drill_message": "mip_delivery:build_smtp_drill_message",
    "build_feed_certification_status": "mip_watch.certification:build_certification_status",
    #: ``mip rereview``'s mechanism. Reached by name for the same reason everything else
    #: here is: ``orchestrator`` depends on ``contracts`` and PyYAML, and drives the rest.
    "research_pass": "mip_research.service:ResearchPass",
}


def _reviewer_routes(config: Any) -> dict[TaskKind, tuple[Any, ...]]:
    """Pass the configured reviewer chains to dynamically loaded gates unchanged."""
    routing = getattr(config, "routing", None)
    if routing is None:
        return {}
    return {
        task: tuple(routing.chain_for(task))
        for task in (TaskKind.research_review, TaskKind.render_review)
    }


def _build_gates(gates_cls: Any, llm: Any, config: Any, *, adoption_store: Any = None) -> Any:
    """Inject the configured reviewer routes at the production composition boundary."""
    try:
        return gates_cls(
            llm,
            config=config,
            reviewer_routes=_reviewer_routes(config),
            adoption_store=adoption_store,
        )
    except TypeError as exc:
        # Test-only and legacy configured gates retain the original narrow constructor.
        # Do not conceal an arbitrary TypeError raised by a route-aware gate itself.
        unsupported = str(exc)
        if "adoption_store" not in unsupported and "reviewer_routes" not in unsupported:
            raise
        if "reviewer_routes" in unsupported:
            return gates_cls(llm, config=config)
        try:
            return gates_cls(llm, config=config, reviewer_routes=_reviewer_routes(config))
        except TypeError as legacy_exc:
            if "reviewer_routes" not in str(legacy_exc):
                raise
            return gates_cls(llm, config=config)


def _digest_review_config(config: Any) -> Any:
    """Force digest review outages to hold; digests never get factual projection."""
    if config is None:
        return None
    review = getattr(config, "review", None)
    policies = getattr(review, "policies", None)
    if review is None or policies is None:
        return config
    held_policies = tuple(
        policy.model_copy(update={"fallback": "hold"})
        if policy.task is TaskKind.render_review
        else policy
        for policy in policies
    )
    return config.model_copy(
        update={"review": review.model_copy(update={"policies": held_policies})}
    )


class _RecordingGate:
    """Persist rejected render reasons without teaching assembler about the backlog."""

    def __init__(self, gates: Any, store: Any) -> None:
        self.gates = gates
        self.store = store
        self.persisted_render_id: Any = None

    def persist_render_verdict(self, store: Any, render_id: Any, verdict: Any) -> Any:
        self.persisted_render_id = self.gates.persist_render_verdict(store, render_id, verdict)
        return self.persisted_render_id

    def review_render(self, doc: Any) -> Any:
        verdict = self.gates.review_render(doc)
        if not verdict.passed and doc.render_id is not None:
            self.store.record_render_rejection(
                doc.render_id, [f"{reason.code}: {reason.detail}" for reason in verdict.reasons]
            )
        return verdict


class _ContextualGate:
    """Hands the render gate the context it needs, through the protocol it is called by.

    ``assembler``'s ``RenderGate`` protocol is ``review_render(doc)``: the component that
    owns the state machine deliberately does not know what the *gate* needs to judge a
    document. ``gates`` wants a ``RenderContext`` built from store reads. Only the
    composition root has both, so it closes over one and forwards — leaving both components
    exactly as narrow as they were designed to be.
    """

    def __init__(
        self,
        gates: Any,
        context: Any,
        store: Any,
        note_qualification_projector: Any = None,
        persist_render_verdict: Any = None,
        review_status_for: Any = None,
    ) -> None:
        self.gates = gates
        self.context = context
        self.store = store
        self.persisted_render_id: Any = None
        self.fallback_render_id: Any = None
        self.note_qualification_projector = note_qualification_projector
        self._persist_render_verdict = persist_render_verdict
        self._review_status_for = review_status_for

    def persist_render_verdict(self, store: Any, render_id: Any, verdict: Any) -> Any:
        if verdict.depth is ReviewDepth.factual_fallback:
            outcome = getattr(self.gates, "last_render_review", None)
            if (
                outcome is None
                or outcome.verdict != verdict
                or outcome.record is None
                or outcome.packet is None
                or self._persist_render_verdict is None
                or self._review_status_for is None
            ):
                raise ValueError("fallback persistence requires the exact reviewed packet")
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
            self._persist_render_verdict(
                store,
                render_id,
                verdict.model_copy(update={"passed": False, "depth": ReviewDepth.held}),
                held,
            )
            projected = projected.model_copy(
                update={"review_status": self._review_status_for(outcome.record)}
            )
            projected_id = store.create_draft(projected)
            store.transition(projected_id, RenderStatus.review_pending, by="assembler")
            record = ReviewVerdictRecord.model_validate(
                {
                    **outcome.record.model_dump(exclude={"content_checksum"}),
                    "projection_checksum": render_checksum(store.render_doc(projected_id)),
                }
            )
            self._persist_render_verdict(store, projected_id, verdict, record)
            self.gates.last_render_review = replace(outcome, record=record)
            self.persisted_render_id = projected_id
            self.fallback_render_id = projected_id
            return projected_id
        self.persisted_render_id = self.gates.persist_render_verdict(store, render_id, verdict)
        return self.persisted_render_id

    def review_render(self, doc: Any) -> Any:
        projector = self.note_qualification_projector
        if projector is not None and doc.household is not None:
            from mip_contracts.notes import (
                NoteLifecycle,
                NoteQualificationState,
                effective_note_subject,
            )

            receipts = {}
            subjects = [effective_note_subject(self.store, household_id=doc.household)]
            subjects.extend(
                effective_note_subject(
                    self.store,
                    household_id=doc.household,
                    person_id=profile.person_id,
                    profile_id=profile.profile_id,
                )
                for profile in self.store.profiles_for_household(doc.household)
                if self.store.supersession_for(profile.profile_id) is None
            )
            reader = getattr(projector, "receipt_reader", None)
            for subject in subjects:
                fresh = self.store.effective_note_context(subject, as_of=datetime.now(UTC))
                qualified = projector.qualify_note_context(fresh)
                for item in qualified.notes:
                    qualification = item.qualification
                    if (
                        reader is None
                        or item.note.subject != subject
                        or item.effective_lifecycle is not NoteLifecycle.active
                        or qualification.state is not NoteQualificationState.qualified
                    ):
                        continue
                    receipt = reader.note_measurement_receipt_by_ref(qualification.measurement_ref)
                    if (
                        receipt is not None
                        and receipt.content_checksum == qualification.measurement_ref
                        and receipt.candidate.subject == subject
                        and receipt.note_source_checksum == item.note.source.raw_statement_checksum
                    ):
                        receipts[receipt.note_source_checksum] = receipt
            self.context.note_qualifications = receipts
        evidence = None
        gate_config = getattr(self.gates, "config", None)
        policies = getattr(getattr(gate_config, "review", None), "policies", ())
        policy = next(
            (item for item in policies if item.task is TaskKind.render_review),
            None,
        )
        if policy is not None and policy.independence == "same_model_separate_context":
            from mip_contracts.dossier_prose import ResolvedSlotRow
            from mip_contracts.render_review import ReviewEvidencePacket

            evidence = ReviewEvidencePacket(
                slots=tuple(
                    ResolvedSlotRow(
                        name=slot.slot_name,
                        state=slot.state,
                        date=slot.as_of.isoformat() if slot.as_of is not None else "",
                    )
                    for slot in self.context.slots.values()
                ),
                identity_status=self.context.identity_status,
            )
        if evidence is None:
            verdict = self.gates.review_render(doc, context=self.context)
        else:
            verdict = self.gates.review_render(doc, context=self.context, evidence=evidence)
        if not verdict.passed and doc.render_id is not None:
            self.store.record_render_rejection(
                doc.render_id, [f"{reason.code}: {reason.detail}" for reason in verdict.reasons]
            )
        return verdict


def bridge_entrypoint(key: str, settings: Mapping[str, Any] | None = None) -> Any:
    """Load a bridged collaborator by name, honouring a per-deployment override.

    Split out of the stage helper because the operator commands (``mip rereview``,
    ``mip dossier``) reach the same collaborators without a :class:`StageContext` to hand.
    Same names, same overrides, one table.
    """
    override = (settings or {}).get(f"{key}_entrypoint")
    return load_entrypoint(override or DEFAULT_BRIDGE_ENTRYPOINTS[key])


def _entrypoint(ctx: StageContext, key: str) -> Any:
    return bridge_entrypoint(key, ctx.config.settings)


# --------------------------------------------------------------------------------------
# Reading what contracts froze no reader for
# --------------------------------------------------------------------------------------


def latest_score(store: Any, household: HouseholdId) -> ScoreRow | None:
    """The most recent persisted score row for a household."""
    rows = list(store.scores_for(household))
    return rows[-1] if rows else None


def latest_assessment(store: Any, household: HouseholdId) -> Any | None:
    """Read the append-only assessment if the S2 store surface is installed."""
    try:
        return store.latest_assessment(household)
    except AttributeError:
        return None


def _capacity_bands_for(store: Store, household: HouseholdId) -> tuple[CapacityBandEvidence, ...]:
    """Read only persisted, admitted C17 rows for the production digest rank path.

    The registry declaration is the initial admission authority.  A later durable #622
    event may roll it back; when present, that latest event wins.  Invalid scalar-bearing
    or wrongly attributed rows are refused rather than converted into a capacity point.
    """

    if _C17_DECLARATION.admission is not AdmissionState.admitted:
        return ()
    current = store.current_feature_admissions().get(_C17_FEATURE_KEY)
    if current is not None and current.to_state is not AdmissionState.admitted:
        return ()
    admitted_version = current.feature_version if current is not None else _C17_DECLARATION.version

    bands: list[CapacityBandEvidence] = []
    for row in store.feature_measurements_for(household).measurements:
        if row.feature_key != _C17_FEATURE_KEY:
            continue
        if row.availability is not MeasurementAvailability.available:
            continue
        if (
            str(row.dimension) != "capacity"
            or row.attribution not in {Attribution.personal, Attribution.household_joint}
            or row.value is not None
            or isinstance(row.band_low, bool)
            or not isinstance(row.band_low, int)
            or isinstance(row.band_high, bool)
            or not isinstance(row.band_high, int)
            or row.feature_version != admitted_version
            or row.builder_id != _C17_DECLARATION.builder_id
            or row.admission_decision_ref != _C17_DECLARATION.admission_decision_ref
        ):
            raise ValueError("persisted personal_capacity_estimate violates the C17 rank rail")
        bands.append(
            CapacityBandEvidence(
                measurement_ref=str(row.measurement_id),
                band_low_minor_units=row.band_low,
                band_high_minor_units=row.band_high,
                currency=row.currency,
            )
        )
    return tuple(sorted(bands, key=lambda row: row.measurement_ref))


def list_households(store: Any) -> list[HouseholdId]:
    return list(store.list_households())


def _digest_change_anchor(period: Any) -> datetime:
    """Use the current weekly period's start as the previous digest boundary.

    ``DateRange.start`` is the previous period's end under the weekly cadence. The
    render receipt is the idempotency anchor for the current period, but the store does
    not expose a cross-period receipt lookup, so the boundary is the stable producer
    comparison point for this section.
    """
    return datetime.combine(period.start, datetime.min.time(), tzinfo=UTC)


def _monitor_evidence_enum(evidence: dict[str, str], key: str, enum_type: type[Any]) -> Any | None:
    """Read an optional closed monitor label without changing legacy event delivery."""

    value = evidence.get(key)
    if not value:
        return None
    try:
        return enum_type(value)
    except ValueError:
        return None


def _monitor_evidence_datetime(evidence: dict[str, str], key: str) -> datetime | None:
    """Read the monitor's recorded seen time; malformed legacy evidence stays absent."""

    value = evidence.get(key)
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _legacy_outcome_events(store: Any, household: HouseholdId) -> list[Any]:
    """Read the legacy CRM movement clock across Postgres and memory stores.

    The #375 demo path records ``OutcomeEvent`` rows rather than Phase 8.5 folios. The
    Postgres facade exposes a household reader; the in-memory fixture exposes the same
    rows as a list. Keeping this compatibility read here avoids widening the store
    contract for a producer-only section.
    """
    source = store.outcome_events  # type: ignore[attr-defined]
    if callable(source):
        return list(source(household))
    return [event for event in source if event.household == household]


def _in_motion_households(store: Store) -> list[HouseholdId]:
    """Return households whose latest legacy outcome is contacted or toured.

    ``converted`` and ``declined`` are terminal for the legacy movement clock. The
    latest observed event wins, so a closed household cannot re-enter this section from
    an older contacted/toured event.
    """
    active: list[HouseholdId] = []
    for household in list_households(store):
        events = _legacy_outcome_events(store, household)
        if not events:
            continue
        latest = max(
            enumerate(events),
            key=lambda item: (item[1].observed_at, item[0]),
        )[1]
        if latest.kind in {OutcomeKind.contacted, OutcomeKind.toured}:
            active.append(household)
    return active


def _score_move_description(before: ScoreRow, after: ScoreRow) -> str:
    def quadrant_label(row: ScoreRow) -> str:
        return row.quadrant.value.replace("_", "/")

    if before.quadrant != after.quadrant:
        change = f"Moved from {quadrant_label(before)} to {quadrant_label(after)}"
        if before.tier != after.tier:
            change += f" (Tier {before.tier.value} to Tier {after.tier.value})"
        return change
    if before.tier != after.tier:
        return f"Moved from Tier {before.tier.value} to Tier {after.tier.value}"
    return (
        f"Score moved from fit {before.fit:.1f}/evidence {before.evidence_strength:.1f} "
        f"to fit {after.fit:.1f}/evidence {after.evidence_strength:.1f}"
    )


def _score_change_since(
    store: Store, household: HouseholdId, anchor: datetime
) -> tuple[str, datetime] | None:
    """Compare the appended latest score with the latest timestamped score at the anchor."""
    rows = list(store.scores_for(household))
    if not rows or rows[-1].computed_at is None or rows[-1].computed_at <= anchor:
        return None

    previous = [
        (index, row)
        for index, row in enumerate(rows[:-1])
        if row.computed_at is not None and row.computed_at <= anchor
    ]
    if not previous:
        return None
    before = max(previous, key=lambda item: (item[1].computed_at, item[0]))[1]
    after = rows[-1]
    moved = (
        before.fit != after.fit
        or before.evidence_strength != after.evidence_strength
        or before.completeness != after.completeness
        or before.quadrant != after.quadrant
        or before.tier != after.tier
    )
    if not moved:
        return None
    current_at = after.computed_at
    assert current_at is not None
    return _score_move_description(before, after), current_at


def _confirmed_facts_since(store: Store, household: HouseholdId, anchor: datetime) -> list[Any]:
    """Return live facts for currently CONFIRMED slots that became valid after anchor."""
    snapshot = store.snapshot(household)
    confirmed_slots = {
        slot.slot_name for slot in snapshot.slots if slot.state is SlotState.CONFIRMED
    }
    return [
        fact
        for fact in store.facts_for(household)
        if fact.category in confirmed_slots and fact.valid_from > anchor
    ]


def _change_summary_for(
    store: Store,
    household: HouseholdId,
    anchor: datetime,
    watch_event: Any | None,
) -> tuple[Any, float] | None:
    """Build one plain-language row per in-motion household and its ranking strength."""
    from mip_contracts.digest import ChangeSummary

    snapshot = store.snapshot(household)
    changes: list[tuple[datetime, str]] = []

    facts = _confirmed_facts_since(store, household, anchor)
    if facts:
        latest_fact = max(facts, key=lambda fact: fact.valid_from)
        categories = sorted({fact.category.replace("_", " ") for fact in facts})
        category_text = ", ".join(categories)
        changes.append(
            (
                latest_fact.valid_from,
                f"Evidence strengthened — new confirmed {category_text} fact",
            )
        )

    score_change = _score_change_since(store, household, anchor)
    if score_change is not None:
        description, changed_at = score_change
        changes.append((changed_at, description))

    if watch_event is not None and watch_event.occurred_at > anchor:
        changes.append(
            (
                watch_event.occurred_at,
                f"Watch event — {watch_event.summary}",
            )
        )

    if not changes:
        return None

    changes.sort(key=lambda item: item[0])
    latest_at = changes[-1][0]
    score = latest_score(store, household)
    evidence_strength = score.evidence_strength if score is not None else 0.0
    return (
        ChangeSummary(
            household=household,
            label=snapshot.label or str(household),
            change="; ".join(description for _, description in changes),
            at=latest_at,
        ),
        evidence_strength,
    )


def build_digest_inputs(store: Store, config: Any, period: Any) -> Any:
    """Collect scored views and in-motion changes across live households.

    In-motion eligibility follows the legacy CRM outcome clock used by the current
    #375/demo path: the latest outcome must be ``contacted`` or ``toured`` and must not
    be ``converted`` or ``declined``. A row is emitted when a live CONFIRMED fact,
    score/tier/quadrant move, or watch event is newer than ``period.start`` (the prior
    weekly period boundary). Multiple triggers for one household share one row, and
    rows are ordered by newest trigger first, then evidence strength.
    """
    from mip_contracts.config import DEFAULT_REASON_CODES
    from mip_contracts.digest import (
        DigestInputs,
        EventSummary,
        PreTourSummary,
        ScoredRecordView,
    )
    from mip_contracts.domain import ScoreRow
    from mip_contracts.enums import (
        EntryKind,
        MemberFollowerSignalCategory,
        PersonKind,
        Quadrant,
        Tier,
    )
    from mip_contracts.outcomes import PreTourRequestState

    def _is_member_household(snapshot: Any) -> bool:
        people = getattr(snapshot, "people", ()) or ()
        return any(getattr(person, "kind", None) is PersonKind.member for person in people)

    raw_specs = getattr(config, "reason_codes", None) if config is not None else None
    specs = raw_specs if raw_specs is not None else DEFAULT_REASON_CODES
    registry = specs if isinstance(specs, dict) else {spec.code: spec.phrase for spec in specs}
    connection_reader = bridge_entrypoint("household_connections")

    def connection_pick(household: HouseholdId) -> Any:
        return connection_reader(
            store,
            household,
            as_of=datetime.combine(period.end, datetime.max.time(), tzinfo=UTC),
        ).digest_pick()

    rated_leads: list[ScoredRecordView] = []
    net_new: list[ScoredRecordView] = []
    promising_thin: list[ScoredRecordView] = []
    events = store.events_for_digest()
    anchor = _digest_change_anchor(period)
    in_motion_households = _in_motion_households(store)
    in_motion_people = {
        person.person_id: household
        for household in in_motion_households
        for person in store.snapshot(household).people
    }
    latest_watch_events: dict[HouseholdId, tuple[int, Any]] = {}
    for index, event in enumerate(events):
        household = in_motion_people.get(event.person_id)
        if household is None or event.occurred_at <= anchor:
            continue
        existing = latest_watch_events.get(household)
        if existing is None or (event.occurred_at, index) > (
            existing[1].occurred_at,
            existing[0],
        ):
            latest_watch_events[household] = (index, event)

    in_motion_ranked: list[tuple[Any, float]] = []
    for household in in_motion_households:
        change = _change_summary_for(
            store,
            household,
            anchor,
            (latest_watch_events[household][1] if household in latest_watch_events else None),
        )
        if change is not None:
            in_motion_ranked.append(change)
    in_motion_ranked.sort(
        key=lambda item: (item[0].at, item[1], str(item[0].household)),
        reverse=True,
    )

    tours_needing_dossiers: list[PreTourSummary] = []
    for req in store.pretour_requests(current_only=True):
        if req.state is PreTourRequestState.requested and req.render_id is None:
            snapshot = store.snapshot(req.household_id)
            label = snapshot.label or str(req.household_id)
            scheduled_at = req.source_event_at or req.requested_at
            tours_needing_dossiers.append(
                PreTourSummary(
                    household=req.household_id,
                    label=label,
                    scheduled_at=scheduled_at,
                )
            )
    tours_needing_dossiers.sort(key=lambda item: (item.scheduled_at, str(item.household)))

    territorial: list[ScoredRecordView] = []
    seen_territorial_hh: set[HouseholdId] = set()
    deeds = store.read_territorial_deeds(since=anchor)
    for deed in deeds:
        hh = deed.household_id
        if deed.grantee_kind == "entity" and hh is None:
            continue
        if hh is None or hh in seen_territorial_hh:
            continue
        seen_territorial_hh.add(hh)

        snapshot = store.snapshot(hh)
        label = snapshot.label or str(hh)
        score = latest_score(store, hh)
        assessment = latest_assessment(store, hh)
        if score is None:
            score = ScoreRow(
                household_id=hh,
                fit=0.0,
                evidence_strength=0.0,
                completeness=0.0,
                quadrant=Quadrant.unknown,
                tier=Tier.watch,
                model_version="1.0.0",
                computed_at=deed.ingested_at,
            )
        if assessment is None:
            assessment = _aggregate_assessment(hh, ())
        receipt = (
            store.latest_household_projection(hh)
            if hasattr(store, "latest_household_projection")
            else None
        )
        projection = receipt.projection if receipt is not None else None

        month = (deed.recorded_on or deed.ingested_at.date()).strftime("%B %Y")
        deed_reason = f"Territorial: high-value property purchase in {deed.municipality}, {month}"

        why_surfaced = [deed_reason]
        seen_codes: set[str] = set()
        for item in score.reason_codes:
            code = item.code if hasattr(item, "code") else str(item)
            if code in seen_codes or code == "exploration_slice":
                continue
            seen_codes.add(code)
            phrase = registry.get(code)
            if phrase is None and hasattr(item, "phrase") and item.phrase:
                phrase = item.phrase
            if phrase and phrase not in why_surfaced:
                why_surfaced.append(phrase)
            if len(why_surfaced) == 3:
                break

        view = ScoredRecordView(
            household=hh,
            label=label,
            score=score,
            assessment=assessment,
            why_surfaced=why_surfaced,
            household_projection=projection,
            profile_contributions=projection.profiles if projection is not None else (),
            connection=connection_pick(hh),
            capacity_bands=_capacity_bands_for(store, hh),
        )
        territorial.append(view)

    member_follower_signals: list[EventSummary] = []
    for event in events:
        kind_str = event.kind.value if hasattr(event.kind, "value") else str(event.kind)
        is_priority = False
        category: MemberFollowerSignalCategory | None = None

        if kind_str == "incident":
            category = MemberFollowerSignalCategory.sensitive
            is_priority = True
        elif kind_str == "milestone":
            category = MemberFollowerSignalCategory.celebratory
        elif kind_str == "awareness":
            category = MemberFollowerSignalCategory.sensitive
        elif kind_str == "informational":
            category = MemberFollowerSignalCategory.informational
        elif kind_str == "quiet_prospect":
            category = None
        else:
            continue

        hh_person: HouseholdId | None = None
        if hasattr(store, "effective_household_for_person"):
            hh_person = store.effective_household_for_person(event.person_id)
        if hh_person is None and hasattr(store, "person_by_id"):
            person_rec = store.person_by_id(event.person_id)
            if person_rec is not None:
                hh_person = person_rec.household_id

        evidence = event.evidence if isinstance(event.evidence, dict) else {}
        time_basis = _monitor_evidence_enum(evidence, "time_basis", TimeBasis)
        age_label = _monitor_evidence_enum(evidence, "age_label", AgeLabel)
        development_class = _monitor_evidence_enum(evidence, "development_class", DevelopmentClass)
        is_monitor_event = time_basis is not None

        summary_item = EventSummary(
            event_id=str(event.event_id),
            person_label=_person_label(store, event.person_id),
            kind=kind_str,
            summary=event.summary,
            occurred_at=event.occurred_at,
            source_url=evidence.get("source_url", ""),
            age_label=age_label,
            time_basis=time_basis,
            development_class=development_class,
            first_seen_at=_monitor_evidence_datetime(evidence, "first_seen_at"),
            category=category,
            # Monitor events are held for digest delivery only; their urgent class is
            # rendered below and never turns into an alert priority.
            priority=False if is_monitor_event else is_priority,
            household=hh_person,
        )
        member_follower_signals.append(summary_item)

    member_follower_signals.sort(key=lambda item: (item.occurred_at, item.event_id), reverse=True)

    # Core "Data out": inbound leads are rated, never discovered; discovery only adds names the
    # club does not already have; members are followed, not ranked. The candidate queue says how
    # a household entered, so it decides the bucket, and its ``surfaced_by`` leads the row.
    entry_by_household: dict[HouseholdId, Any] = {}
    for row in store.queued_candidates():
        existing = entry_by_household.get(row.household_id)
        if existing is None or row.fired_at > existing.fired_at:
            entry_by_household[row.household_id] = row

    for hh in list_households(store):
        score = latest_score(store, hh)
        if score is None:
            continue
        assessment = latest_assessment(store, hh)
        snapshot = store.snapshot(hh)
        if _is_member_household(snapshot):
            continue
        receipt = store.latest_household_projection(hh)
        projection = receipt.projection if receipt is not None else None
        entry = entry_by_household.get(hh)

        why_surfaced = []
        if entry is not None and entry.surfaced_by:
            why_surfaced.append(entry.surfaced_by.strip())
        seen_codes = set()
        for item in score.reason_codes:
            code = item.code if hasattr(item, "code") else str(item)
            if code in seen_codes or code == "exploration_slice":
                continue
            seen_codes.add(code)
            phrase = registry.get(code)
            if phrase is None and hasattr(item, "phrase") and item.phrase:
                phrase = item.phrase
            if phrase:
                why_surfaced.append(phrase)
            if len(why_surfaced) == 3:
                break

        view = ScoredRecordView(
            household=hh,
            label=snapshot.label or str(hh),
            score=score,
            assessment=assessment,
            why_surfaced=why_surfaced,
            household_projection=projection,
            profile_contributions=projection.profiles if projection is not None else (),
            connection=connection_pick(hh),
            capacity_bands=_capacity_bands_for(store, hh),
        )
        if entry is not None and entry.entry is EntryKind.inbound_lead:
            rated_leads.append(view)
            continue
        # Every other scored, non-member household is a discovered candidate. The digest's
        # ``select`` applies the completeness floor, the tier rule, and the ranked capacity, and
        # the exploration lottery draws from what those leave out; nothing is dropped here.
        if (assessment is not None and assessment.lane.value != "ranked") or (
            assessment is None and score.quadrant is Quadrant.promising_thin
        ):
            promising_thin.append(view)
        else:
            net_new.append(view)

    return DigestInputs(
        period=period,
        tours_needing_dossiers=tours_needing_dossiers,
        in_motion=[change for change, _ in in_motion_ranked],
        net_new=net_new,
        territorial=territorial,
        rated_leads=rated_leads,
        promising_thin=promising_thin,
        member_follower_signals=member_follower_signals,
        folio_moments=member_follower_signals,
        surfacing_bar=store.get("surfacing_bar"),
    )


def _person_label(store: Store, person_id: Any) -> str:
    person = store.person_by_id(person_id)
    return person.full_name if person is not None else str(person_id)


def _same_household_predecessors(
    store: Store, household: HouseholdId
) -> dict[ProfileId, tuple[ProfileId, ...]]:
    """Successor -> the profiles of *this household* it superseded, ordered by id.

    ``supersessions_for_household`` is scoped by the superseded side, so every value here is
    a profile of this household by construction.  That is the property the walk below relies
    on to stay inside one household without a second membership test.
    """

    predecessors: dict[ProfileId, list[ProfileId]] = {}
    for row in store.supersessions_for_household(household):
        predecessors.setdefault(row.successor_profile_id, []).append(row.superseded_profile_id)
    return {
        successor: tuple(sorted(earlier, key=str)) for successor, earlier in predecessors.items()
    }


#: The ordering ``ResearchRepo.latest_profile_run`` uses in SQL — ``completed_at`` first,
#: ``started_at`` as the fallback, ``run_id`` as the tie-break — so the lineage walk ranks
#: runs from different profiles exactly as the store ranks one profile's own.
_RUN_EPOCH = datetime.min.replace(tzinfo=UTC)


def _run_recency(run: Any) -> tuple[datetime, datetime, str]:
    return (
        run.completed_at or _RUN_EPOCH,
        run.started_at or _RUN_EPOCH,
        str(run.run_id),
    )


def _latest_run_through_lineage(
    store: Store,
    profile: ProfileId,
    predecessors: Mapping[ProfileId, tuple[ProfileId, ...]],
) -> Any | None:
    """This profile's own most recent R2 run, or the nearest one it inherited.

    ADR-0024 §2: run attribution does not move.  ``research_run_profile_owner()`` requires a
    run's household to be its profile's household, so a merge successor genuinely starts with
    no run history and reads as never-researched from its own row alone — the bug this slice
    exists to prevent.  The answer is to walk back through the supersession the repair wrote.

    The walk is breadth-first, so the profile's own run wins over anything it inherited and a
    nearer ancestor wins over a further one.  Slice 2 dropped ``UNIQUE(successor_profile_id)``
    because three CRM records for one member is the ordinary repair, so several predecessors
    can sit at the same distance; among those the answer is the most recent run, ordered the
    way ``latest_profile_run`` orders a single profile's own.  Each profile is visited once,
    so a graph anomaly cannot loop the walk.
    """

    frontier = [profile]
    seen = {profile}
    while frontier:
        level = [
            run
            for node in frontier
            if (run := store.latest_profile_run(node, CallSite.R2)) is not None
        ]
        if level:
            return max(level, key=_run_recency)
        earlier: list[ProfileId] = []
        for node in frontier:
            for predecessor in predecessors.get(node, ()):
                if predecessor not in seen:
                    seen.add(predecessor)
                    earlier.append(predecessor)
        frontier = earlier
    return None


def research_runs_for(
    store: Store, household: HouseholdId, snapshot: HouseholdSnapshot
) -> Sequence[Any]:
    """Return the renderable research surface without leaking one profile into another.

    The legacy household flag has one ``last_run_id`` and remains the exact one-profile
    compatibility reader.  A co-primary household instead reads each profile's own most
    recent R2 run, ordered by profile identity, so the dossier can build parallel sections
    and a quiet adult's cadence cannot replace the first adult's narrative.

    **A lineage chain is one person, and reads as one run** (issue #295 slice 5).  A repair
    cannot delete the profile it retires, so without this the ordinary duplicate merge — two
    CRM records for one member, repaired inside one household — renders *two* sections for
    that member, one of them belonging to a tombstoned person, while a freshly instantiated
    successor renders as having no research at all.

    Two boundaries this deliberately does not cross:

    * **The walk stays inside the household.**  A predecessor in another household keeps its
      runs there; pulling one in would put a research narrative built from that household's
      seed — its address, its parcel, its neighbours — into this household's dossier, which is
      the cross-household evidence reach ADR-0024 §2 refuses for joint instruments.  Such a
      successor still reads as unresearched *here*, which is true.
    * **The branch condition still counts every profile row.**  Which households take the
      byte-compatible one-profile render path is a household-level question — the render unit
      is the household's whole live profile set and slice 4 owns the staleness predicate over
      it — so this slice changes which *runs* a profiled household reports, never which shape
      of dossier it gets.

    The result is always a subset of what the unfiltered read returned, and never contains a
    run from another household.
    """

    profiles = store.profiles_for_household(household)
    if len(profiles) > 1:
        predecessors = _same_household_predecessors(store, household)
        superseded = frozenset(earlier for chain in predecessors.values() for earlier in chain)
        return tuple(
            run
            for profile in profiles
            if profile.profile_id not in superseded
            and (run := _latest_run_through_lineage(store, profile.profile_id, predecessors))
            is not None
        )
    last = snapshot.research.last_run_id
    if last is None:
        return ()
    run = store.get_run(last)
    return (run,) if run is not None else ()


def identity_status_of(runs: Sequence[Any]) -> Any:
    """The identity outcome the render gate judges against (F8.1).

    Read from the household's last research run and from nowhere else. A household with no
    research run has *no* identity status — deliberately not "confirmed because the operator
    typed a name". Whether an operator assertion should count as a confirmed identity is a
    gates-level policy question (F8.1), and answering it here, in glue, would be the
    composition root quietly setting policy for the component that owns it.

    ``gates`` has since answered it, and the answer is why this function can keep returning
    ``None`` honestly: identity discipline governs *research-derived* content, so a
    household with no research identity renders its operator-asserted evidence and nothing
    else (:func:`mip_gates.assertions.assert_render_identity_confirmed`).
    """
    # R3 is deed-bound entity-hypothesis work and has no household or person identity
    # fields. Even if a caller hands mixed run types to this helper, R3 must never
    # influence a household render gate.
    person_runs = [run for run in runs if run.call_site is not CallSite.R3]
    return person_runs[-1].identity_status if person_runs else None


def _render_identity_status(runs: Sequence[Any]) -> IdentityStatus | None:
    """Choose the render-gate status without letting an unconfirmed adult subtract.

    The legacy one-profile path retains its exact last-run rule.  In a profiled household,
    every section filters its own unconfirmed run output to generated gaps; research facts
    that remain in the dossier consequently come only from a CONFIRMED profile.  The
    household render may then carry that confirmed status without treating a quiet adult's
    AMBIGUOUS outcome as a veto over another adult's independently verified evidence.
    """

    profiled_runs = [
        run
        for run in runs
        if run.call_site is not CallSite.R3 and getattr(run, "profile_id", None) is not None
    ]
    if profiled_runs:
        return (
            IdentityStatus.CONFIRMED
            if any(run.identity_status is IdentityStatus.CONFIRMED for run in profiled_runs)
            else None
        )
    return identity_status_of(runs)


# --------------------------------------------------------------------------------------
# The score sink
# --------------------------------------------------------------------------------------


class HouseholdScorer(Protocol):
    """The closed scoring-engine surface the profile adapter is allowed to call."""

    @property
    def weights(self) -> ProvisionalWeights: ...

    def measurements_for(
        self, snapshot: HouseholdSnapshot, *, include_research: bool = True
    ) -> tuple[DimensionMeasurement, ...]: ...

    def assess_household(
        self, snapshot: HouseholdSnapshot, *, include_research: bool = True
    ) -> tuple[ScoreRow, HouseholdAssessment]: ...

    def project_assessment(
        self,
        snapshot: HouseholdSnapshot,
        assessment: HouseholdAssessment,
        *,
        include_research: bool = True,
    ) -> ScoreRow: ...


def _aggregate_assessment(
    household_id: HouseholdId,
    per_person: Sequence[Sequence[DimensionMeasurement]],
    *,
    weights: ProvisionalWeights = DEFAULT_PROVISIONAL_WEIGHTS,
    caps: Sequence[str] = (),
) -> HouseholdAssessment:
    """Keep the contract roll-up reachable through one composition-root call site."""

    return aggregate_household_assessment(
        household_id,
        per_person,
        weights=weights,
        caps=caps,
    )


def _fact_event_key(fact: Any) -> str | None:
    body = getattr(fact, "body", None)
    if not isinstance(body, dict):
        return None
    raw = body.get("underlying_event_key", body.get("event_key"))
    if not isinstance(raw, str) or not raw.strip():
        return None
    return raw.strip()


def _profile_underlying_event_keys(
    store: Store,
    household: HouseholdId,
    profile: PersonProfile,
    slots: Sequence[Slot],
) -> tuple[str, ...]:
    """Collect retained event provenance for one profile before household deduplication.

    A record that names a ``person_id`` says whose it is (issue #252); one written before
    that field existed is household-keyed, and its producing run remains the durable
    attribution join. Facts may carry the same provenance directly (including a named
    joint instrument); accept those when the fact belongs to the profile, names that person,
    or is cited by one of the profile's effective slots. ``project_household`` owns the
    cross-profile DISTINCT operation.
    """

    keys: set[str] = set()
    for record in store.evidence_records_for(household):
        key = record.underlying_event_key
        if not key:
            continue
        if record.person_id is not None:
            if record.person_id == profile.person_id:
                keys.add(key)
            continue
        run = store.get_run(record.run_id)
        if run is not None and (
            run.profile_id == profile.profile_id and run.person_id == profile.person_id
        ):
            keys.add(key)
    profile_fact_refs = {slot.fact_ref for slot in slots if slot.fact_ref is not None}
    for fact in store.facts_for(household):
        body = fact.body
        key = _fact_event_key(fact)
        named_people = body.get("joint_instrument_person_ids") if isinstance(body, dict) else None
        is_named_joint = (
            fact.person_id is None
            and isinstance(named_people, list)
            and str(profile.person_id) in {str(person) for person in named_people}
        )
        if key is not None and (
            fact.person_id == profile.person_id
            or is_named_joint
            or fact.fact_id in profile_fact_refs
        ):
            keys.add(key)
    return tuple(sorted(keys))


def _measurement_event_keys(
    measurement: DimensionMeasurement,
    *,
    projection_input: ProfileProjectionInput,
    facts: Sequence[Any],
) -> DimensionMeasurement:
    """Carry slot-grounded profile event keys onto their dimension measurement.

    Rich #618 measurements already name their own events and remain untouched.  The legacy
    adapter has only slots and fact references, so this bridge joins those references back
    to the event keys already recorded on ``ProfileProjectionInput``.  Missing measurements
    cannot carry events under the #601 validator.
    """

    if measurement.contributing_event_keys or measurement.state not in ASSESSED_STATES:
        return measurement
    fact_keys = {fact.fact_id: key for fact in facts if (key := _fact_event_key(fact)) is not None}
    keys = {
        fact_keys[slot.fact_ref]
        for slot in projection_input.slots
        if DIMENSION_OF_SLOT.get(slot.slot_name) is measurement.dimension
        and slot.fact_ref in fact_keys
        and fact_keys[slot.fact_ref] in projection_input.underlying_event_keys
    }
    if not keys:
        return measurement
    return measurement.model_copy(update={"contributing_event_keys": tuple(sorted(keys))})


def _profile_measurement_groups(
    rows_by_profile: Mapping[PersonId, Sequence[DimensionMeasurement]],
) -> tuple[tuple[DimensionMeasurement, ...], ...]:
    """Return exact-row-deduplicated person groups plus one shared joint group."""

    people: dict[PersonId, dict[str, DimensionMeasurement]] = {}
    joint: dict[str, DimensionMeasurement] = {}
    for profile_person_id, rows in rows_by_profile.items():
        for row in rows:
            if row.attribution is Attribution.household_joint:
                key = row.model_dump_json()
                joint[key] = row
                continue
            if row.person_id != profile_person_id:
                raise ValueError("a profile measurement must name that profile's person")
            key = row.model_dump_json()
            people.setdefault(profile_person_id, {})[key] = row
    groups = [
        tuple(rows[key] for key in sorted(rows))
        for _person, rows in sorted(people.items(), key=lambda item: str(item[0]))
    ]
    if joint:
        groups.append(tuple(joint[key] for key in sorted(joint)))
    return tuple(groups)


def _profile_snapshot(
    snapshot: HouseholdSnapshot,
    *,
    person_id: PersonId,
    slots: list[Slot],
) -> HouseholdSnapshot:
    """Narrow a legacy-shaped scoring snapshot to one profile-owned surface.

    ``mip_scoring`` remains deliberately unaware of profiles.  The adapter therefore
    removes every other adult's slots and facts before it invokes that closed engine.  A
    fact is carried only when one of the profile's own slots names it, preserving a
    reason-code's provenance without converting ambient household context into evidence.
    """

    holder = next((person for person in snapshot.people if person.person_id == person_id), None)
    if holder is None:
        raise ValueError("a profile score needs its holder in the household snapshot")
    measurements = tuple(row for row in snapshot.measurements if row.person_id in {None, person_id})
    fact_ids = {slot.fact_ref for slot in slots if slot.fact_ref is not None} | {
        fact_ref for row in measurements for fact_ref in row.contributing_fact_refs
    }
    return snapshot.model_copy(
        update={
            "people": [holder],
            "slots": list(slots),
            "facts": [fact for fact in snapshot.facts if fact.fact_id in fact_ids],
            "measurements": measurements,
            # Household flags can describe another adult's last run. They must not leak
            # into this adult's profile-local reason codes.
            "research": ResearchFlags(),
        }
    )


def profile_score_adapter(
    ctx: StageContext,
    engine: HouseholdScorer,
    include_research: bool,
) -> StageResult | None:
    """Assess every effective profile, then project one household-owned score row.

    One- and many-profile households use the same path. Retired profiles remain in the
    projection receipt because the store validates every profile, but their zeroed effective
    view contributes no measurement. Every live profile reads #332's effective slot surface.
    """

    raw_store = ctx.config.settings.get(SETTING_STORE)
    if raw_store is None:
        return None
    store = cast(Store, raw_store)
    profiles = store.profiles_for_household(ctx.record.household_id)
    if not profiles:
        return None

    inputs: list[ProfileProjectionInput] = []
    measurements_by_profile: dict[PersonId, tuple[DimensionMeasurement, ...]] = {}
    caps: set[str] = set()
    supplied_measurements = bool(ctx.record.measurements)
    for profile in profiles:
        slots = store.effective_slots_for_profile(profile.household_id, profile.person_id)
        event_keys = _profile_underlying_event_keys(store, ctx.record.household_id, profile, slots)
        if not any(person.person_id == profile.person_id for person in ctx.record.people):
            if store.supersession_for(profile.profile_id) is None:
                raise ValueError("a live profile score needs its holder in the household snapshot")
            inputs.append(
                ProfileProjectionInput(
                    profile=profile,
                    slots=tuple(slots),
                    underlying_event_keys=event_keys,
                )
            )
            continue
        profile_snapshot = _profile_snapshot(
            ctx.record,
            person_id=profile.person_id,
            slots=slots,
        )
        profile_measurements = engine.measurements_for(
            profile_snapshot, include_research=include_research
        )
        row, profile_assessment = engine.assess_household(
            profile_snapshot, include_research=include_research
        )
        caps.update(profile_assessment.caps_applied)
        projection_input = ProfileProjectionInput(
            profile=profile,
            slots=tuple(slots),
            underlying_event_keys=event_keys,
            score=row,
        )
        normalized: list[DimensionMeasurement] = []
        for measurement in profile_measurements:
            enriched = _measurement_event_keys(
                measurement,
                projection_input=projection_input,
                facts=profile_snapshot.facts,
            )
            if not supplied_measurements and enriched.attribution is Attribution.household_joint:
                enriched = enriched.model_copy(
                    update={
                        "person_id": profile.person_id,
                        "attribution": Attribution.personal,
                    }
                )
            normalized.append(enriched)
        measurements_by_profile[profile.person_id] = tuple(normalized)
        inputs.append(projection_input)
    projection = project_household(ctx.record.household_id, tuple(inputs))
    assessment = _aggregate_assessment(
        ctx.record.household_id,
        _profile_measurement_groups(measurements_by_profile),
        weights=engine.weights,
        caps=tuple(caps),
    )
    row = engine.project_assessment(
        ctx.record,
        assessment,
        include_research=include_research,
    )
    if ctx.evaluation is not None:
        row = row.model_copy(
            update={
                "evaluation_run_id": ctx.evaluation.run_id,
                "run_id": str(ctx.evaluation.run_id),
            }
        )
    return StageResult(
        status=StageStatus.advanced,
        detail={
            "score": row.model_dump(mode="json"),
            "household_projection": projection.model_dump(mode="json"),
            "assessment": assessment.model_dump(mode="json"),
        },
    )


def make_result_sink(store: Store) -> Callable[[HouseholdId, str, StageResult], None]:
    """Persist what a pure stage returned.

    Score versioning at stage transitions is the *runner's* remit (Architecture B.6), but
    knowing that ``detail["score"]`` is a :class:`ScoreRow` is not — so the knowledge sits
    in the composition root and the runner just calls whatever it was handed.
    """

    def sink(household: HouseholdId, stage: str, result: StageResult) -> None:
        payload = result.detail.get("score")
        if not isinstance(payload, dict):
            return
        row = ScoreRow.model_validate(payload)
        assessment_payload = result.detail.get("assessment")
        assessment = (
            HouseholdAssessment.model_validate(assessment_payload)
            if isinstance(assessment_payload, dict)
            else None
        )
        if assessment is not None and assessment.household_id != household:
            raise ValueError("an assessment result cannot carry another household's assessment")
        computed_at = row.computed_at
        if computed_at is None:
            computed_at = datetime.now(tz=UTC)
            row = row.model_copy(update={"computed_at": computed_at})
        projection_payload = result.detail.get("household_projection")
        projection = (
            HouseholdProjection.model_validate(projection_payload)
            if isinstance(projection_payload, dict)
            else None
        )
        if projection is not None and projection.household_id != household:
            raise ValueError("a score result cannot carry another household's projection")
        with store.transaction():
            if projection is not None:
                store.append_household_projection(projection, computed_at=computed_at)
            if assessment is not None:
                store.record_assessment(assessment, row)
            else:
                store.record_score(row)

    return sink


# --------------------------------------------------------------------------------------
# The dossier rung
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RenderOutcome:
    """What one assemble → review → deliver walk produced.

    ``states`` is the render row's own journey, recorded as it happens rather than read
    back afterwards: "the re-render walks the same state machine" (Phase 2 §3 step 2.10 AC)
    is a claim about transitions, and a final status cannot distinguish a row that walked
    from a row that was placed.
    """

    household: HouseholdId
    render_id: Any
    passed: bool
    reasons: tuple[str, ...]
    path: str | None
    states: tuple[str, ...]
    depth: ReviewDepth | None = None
    held_reason: str | None = None
    fallback_render_id: Any = None
    #: Reasons on a discarded prose-bearing draft; separate from the final fallback verdict.
    discarded_reasons: tuple[str, ...] = ()


def _review_result(
    store: Any, doc: Any, verdict: Any, gate: Any, review_status_for: Any
) -> tuple[Any, ReviewDepth, str | None, Any]:
    """Read depth from the persisted verdict and attach its truthful reader status."""
    record = store.review_verdict(doc.render_id) if doc.render_id is not None else None
    depth = record.depth if record is not None else verdict.depth
    held_reason = record.held_reason if record is not None else None
    fallback_render_id = gate.fallback_render_id if depth is ReviewDepth.factual_fallback else None
    if verdict.passed and record is not None:
        doc = doc.model_copy(update={"review_status": review_status_for(record)})
    return doc, depth, held_reason, fallback_render_id


def render_dossier(
    household: HouseholdId,
    snapshot: Any,
    *,
    store: Any,
    config: Any = None,
    llm: Any = None,
    out_dir: Path | str = "out",
    settings: Mapping[str, Any] | None = None,
    send: bool = False,
    evaluation_run_id: Any = None,
    parent_artifact_id: str | None = None,
) -> RenderOutcome:
    """Assemble → review → deliver, driving the render state machine end to end.

    The one path. ``dossier_stage`` (the ladder's last rung) and ``mip dossier`` (the
    operator re-rendering from current slots without re-researching, MVP §5.2) are the same
    four calls in the same order, because a second implementation is exactly how a render
    that skips the gate gets written — the state machine would still be in ``store``, but
    nothing would drive the row into ``review_pending`` for it to govern.
    """
    settings = settings or {}
    assemble_dossier = bridge_entrypoint("assemble_dossier", settings)
    build_connector_sentences = bridge_entrypoint("connector_sentence_table", settings)
    section_named = bridge_entrypoint("section_named", settings)
    review_dossier = bridge_entrypoint("review_dossier", settings)
    render_markdown = bridge_entrypoint("render_markdown", settings)
    render_html = bridge_entrypoint("render_html", settings)
    render_pdf = bridge_entrypoint("render_pdf", settings)
    assert_html_compliance = bridge_entrypoint("assert_html_compliance", settings)
    gates_cls = bridge_entrypoint("gates", settings)
    persist_render_verdict = bridge_entrypoint("persist_render_verdict", settings)
    review_status_for = bridge_entrypoint("review_status_for", settings)
    delivery_cls = bridge_entrypoint("delivery", settings)
    body_cls = bridge_entrypoint("dossier_body", settings)
    context_cls = bridge_entrypoint("render_context", settings)

    runs = research_runs_for(store, household, snapshot)
    render_identity = _render_identity_status(runs)
    if render_identity is IdentityStatus.AMBIGUOUS:
        # Ambiguity is a research-owned hard stop, not a relaxed render path.
        return RenderOutcome(
            household=household,
            render_id=None,
            passed=False,
            reasons=("render_below_confirmed_identity",),
            path=None,
            states=(),
        )
    recorder = _TransitionRecorder(store)
    connector_sentences = build_connector_sentences(settings.get(SETTING_CONNECTORS, {}))
    # Bound once. The gate's coverage checks — include_research drift, scored drift and
    # panel-versus-score completeness — are all dead without a score on the context, so the
    # value the document was assembled from is the value the gate must verify against.
    score = latest_score(store, household)
    assessment = render_assessment_for(latest_assessment(store, household))
    suppressed_run_id = suppressed_research_run_id(snapshot, runs)
    # Profile-qualified dossier sections retain canonical slot names for compatibility with
    # the one-person templates.  The render gate therefore receives each person's own
    # slot surface keyed by the section namespace; a household-level ``capacity_band``
    # lookup must never let one adult's resolved slot ground another adult's line.
    #
    # Keep every profile key because the assembled document can carry retired sections.
    # Their current-state lookup is effective, so a retired profile contributes UNKNOWN.
    profile_slots = {
        profile.person_id: tuple(store.effective_slots_for_profile(household, profile.person_id))
        for profile in store.profiles_for_household(household)
    }
    # ``llm`` and ``config`` together are what turn the short version on: ``assembler``
    # short-circuits before any llm construction when prose is off, so passing them costs a
    # prose-off deployment nothing and is the only thing a prose-on one needs (Phase 3 §3.1).
    doc = assemble_dossier(
        household,
        store=recorder,
        score=score,
        assessment=assessment,
        runs=runs,
        llm=llm,
        config=config,
        evaluation_run_id=evaluation_run_id,
        connector_sentences=connector_sentences,
        note_qualification_projector=settings.get(SETTING_NOTE_QUALIFICATION_PROJECTOR),
    )
    gate = _ContextualGate(
        _build_gates(gates_cls, llm, config, adoption_store=store),
        context_cls(
            slots=snapshot.slots,
            facts=snapshot.facts,
            identity_status=render_identity,
            score=score,
            snapshot=snapshot,
            suppressed_research_run_id=suppressed_run_id,
            profile_slots=profile_slots,
        ),
        store,
        note_qualification_projector=settings.get(SETTING_NOTE_QUALIFICATION_PROJECTOR),
        persist_render_verdict=persist_render_verdict,
        review_status_for=review_status_for,
    )
    verdict = review_dossier(doc, store=recorder, gates=gate)
    if gate.persisted_render_id is not None:
        doc = store.render_doc(gate.persisted_render_id)
    reasons = tuple(reason.code for reason in verdict.reasons)
    discarded_reasons: tuple[str, ...] = ()

    if not verdict.passed and section_named(doc, "short_version") is not None:
        # Phase 3 §3.1's pitfall, stated exactly: a rejected review of a prose-bearing doc
        # blocks *that doc*, and the degrade is "regenerate without prose" — not "deliver
        # the rejected doc", and not "deliver nothing". Prose is an enhancement; a household
        # does not lose its dossier because the optional paragraph on top of it failed.
        #
        # The rejected row stays where the gate put it, reasons and all, as the tuning
        # backlog (F8.6). This is a second render of the same household, not a retry of the
        # first — the state machine has no edge back out of a rejection, and inventing one
        # to make the numbers tidier would be exactly the bypass the machine exists to stop.
        discarded_reasons = reasons
        doc = assemble_dossier(
            household,
            store=recorder,
            score=score,
            assessment=assessment,
            runs=runs,
            llm=None,
            config=config,
            evaluation_run_id=evaluation_run_id,
            connector_sentences=connector_sentences,
            note_qualification_projector=settings.get(SETTING_NOTE_QUALIFICATION_PROJECTOR),
        )
        verdict = review_dossier(doc, store=recorder, gates=gate)
        if gate.persisted_render_id is not None:
            doc = store.render_doc(gate.persisted_render_id)
        reasons = tuple(reason.code for reason in verdict.reasons)

    doc, depth, held_reason, fallback_render_id = _review_result(
        store, doc, verdict, gate, review_status_for
    )

    if not verdict.passed:
        return RenderOutcome(
            household=household,
            render_id=doc.render_id,
            passed=False,
            reasons=reasons,
            discarded_reasons=discarded_reasons,
            path=None,
            states=tuple(recorder.states),
            depth=depth,
            held_reason=held_reason,
            fallback_render_id=fallback_render_id,
        )

    # F9.6 on the HTML surface, on the way out. One review governs one RenderDoc and
    # serialisation is mechanical (Phase 3 §3.2) — so anything the assertions find here is a
    # serializer defect, not a content one, and the honest response is to not deliver. The
    # row stays ``review_passed`` and is retriable, exactly as a failed send would leave it.
    html = render_html(doc)
    html_reasons = assert_html_compliance(html)
    if html_reasons:
        store.record_render_rejection(
            doc.render_id, [f"{reason.code}: {reason.detail}" for reason in html_reasons]
        )
        return RenderOutcome(
            household=household,
            render_id=doc.render_id,
            passed=False,
            reasons=reasons + tuple(reason.code for reason in html_reasons),
            discarded_reasons=discarded_reasons,
            path=None,
            states=tuple(recorder.states),
            depth=depth,
            held_reason=held_reason,
            fallback_render_id=fallback_render_id,
        )

    if send:
        from mip_contracts.config import EmailConfig

        email_delivery_cls = bridge_entrypoint("email_delivery", settings)
        email_body_cls = bridge_entrypoint("email_body", settings)
        build_transport = bridge_entrypoint("build_smtp_transport", settings)
        email_config = (
            config.delivery.email if config and hasattr(config, "delivery") else EmailConfig()
        )
        transport = build_transport(email_config)
        email_delivery = email_delivery_cls(
            recorder,
            config=email_config,
            transport=transport,
            outcomes=recorder,
        )
        email_body = email_body_cls(
            subject=f"Intelligence Dossier: {snapshot.label or household}",
            markdown=render_markdown(doc),
            households=(household,),
            projection_checksum=(
                store.review_verdict(doc.render_id).projection_checksum
                if depth is ReviewDepth.factual_fallback
                else None
            ),
        )
        email_delivery.stage(doc.render_id, email_body)
        email_delivery.deliver(doc.render_id)
        return RenderOutcome(
            household=household,
            render_id=doc.render_id,
            passed=True,
            reasons=reasons,
            discarded_reasons=discarded_reasons,
            path=None,
            states=tuple(recorder.states),
            depth=depth,
            held_reason=held_reason,
            fallback_render_id=fallback_render_id,
        )

    delivery = delivery_cls(recorder, output_dir=Path(out_dir))
    delivery.stage(
        doc.render_id,
        body_cls(
            household=household,
            markdown=render_markdown(doc),
            html=html,
            pdf=render_pdf(doc),
            generated_on=datetime.now(tz=UTC).date(),
            projection_checksum=(
                store.review_verdict(doc.render_id).projection_checksum
                if depth is ReviewDepth.factual_fallback
                else None
            ),
        ),
    )
    delivery.deliver(doc.render_id)
    artifact_path = delivery.body_refs.get(doc.render_id)
    if evaluation_run_id is not None and artifact_path is not None:
        path = Path(artifact_path)
        store.append_artifact_lineage(
            ArtifactLineage(
                run_id=evaluation_run_id,
                kind=ArtifactKind.dossier,
                artifact_id=str(doc.render_id),
                parent_artifact_id=parent_artifact_id,
                checksum=hashlib.sha256(path.read_bytes()).hexdigest(),
                location=str(path.resolve()),
                created_at=datetime.now(tz=UTC),
            )
        )
    return RenderOutcome(
        household=household,
        render_id=doc.render_id,
        passed=True,
        reasons=reasons,
        discarded_reasons=discarded_reasons,
        path=artifact_path,
        states=tuple(recorder.states),
        depth=depth,
        held_reason=held_reason,
        fallback_render_id=fallback_render_id,
    )


def render_digest(
    period: Any,
    *,
    store: Any,
    config: Any = None,
    llm: Any = None,
    out_dir: Path | str = "out",
    settings: Mapping[str, Any] | None = None,
    send: bool = False,
) -> RenderOutcome:
    """Assemble -> review -> deliver a digest across live households per Functional §7."""
    from mip_contracts.config import EmailConfig
    from mip_contracts.ids import HouseholdId

    settings = settings or {}
    assemble_digest = bridge_entrypoint("assemble_digest", settings)
    digest_select = bridge_entrypoint("digest_select", settings)
    review_dossier = bridge_entrypoint("review_dossier", settings)
    render_markdown = bridge_entrypoint("render_markdown", settings)
    gates_cls = bridge_entrypoint("gates", settings)
    delivery_cls = bridge_entrypoint("delivery", settings)
    body_cls = bridge_entrypoint("dossier_body", settings)
    review_status_for = bridge_entrypoint("review_status_for", settings)

    recorder = _TransitionRecorder(store)
    inputs = build_digest_inputs(store, config, period)
    doc = assemble_digest(period, inputs=inputs, store=recorder, config=config)

    # The attribution record is of what *appeared* (FR5/F7.1), so it is taken from the
    # selection the document was built from, not from the candidate pool it was chosen out
    # of. Ranked sections drop everything below the completeness floor; crediting those
    # households with an appearance would put a household in the success-fee record for a
    # digest it was filtered out of.
    surfaced = digest_select(inputs, config=config)
    # The exploration slice is part of what appeared, so it is part of the attribution
    # record. Leaving it out would make every exploration outcome unattributable — which is
    # the one thing the recorded denominator exists to prevent (Phase 8.7 §2).
    # The #384 sections carry household rows too: a territorial candidate is a surfacing
    # like any net-new row, and tours/in-motion rows put a household in front of the
    # operator this period. A scored household is usually also in rated_leads, but an
    # unscored deed or tour household appears in the digest with no other section to
    # credit it — leaving it out would be the silent FR5 hole. MFS ledger rows are
    # mentions of a person, not a surfacing of a candidate, and stay out of the record
    # (the same rule that keeps pushed alerts appearance-free).
    households = tuple(
        dict.fromkeys(
            [
                view.household
                for view in surfaced.net_new
                + surfaced.exploration
                + surfaced.promising_thin
                + surfaced.rated_leads
                + surfaced.territorial
            ]
            + [row.household for row in surfaced.tours_needing_dossiers]
            + [row.household for row in surfaced.in_motion]
        )
    )

    gate = _RecordingGate(
        _build_gates(
            gates_cls,
            llm,
            _digest_review_config(config),
            adoption_store=store,
        ),
        store,
    )
    verdict = review_dossier(doc, store=recorder, gates=gate)
    if gate.persisted_render_id is not None:
        doc = store.render_doc(gate.persisted_render_id)
    reasons = tuple(reason.code for reason in verdict.reasons)
    record = store.review_verdict(doc.render_id) if doc.render_id is not None else None
    depth = record.depth if record is not None else verdict.depth
    held_reason = record.held_reason if record is not None else None
    if verdict.passed and record is not None:
        doc = doc.model_copy(update={"review_status": review_status_for(record)})
    if not verdict.passed:
        return RenderOutcome(
            household=HouseholdId("digest"),
            render_id=doc.render_id,
            passed=False,
            reasons=reasons,
            path=None,
            states=tuple(recorder.states),
            depth=depth,
            held_reason=held_reason,
        )

    if send:
        email_delivery_cls = bridge_entrypoint("email_delivery", settings)
        email_body_cls = bridge_entrypoint("email_body", settings)
        build_transport = bridge_entrypoint("build_smtp_transport", settings)
        email_config = (
            config.delivery.email if config and hasattr(config, "delivery") else EmailConfig()
        )
        transport = build_transport(email_config)
        email_delivery = email_delivery_cls(
            recorder,
            config=email_config,
            transport=transport,
            outcomes=recorder,
        )
        email_body = email_body_cls(
            subject=f"Intelligence Digest: {period.start.isoformat()} to {period.end.isoformat()}",
            markdown=render_markdown(doc),
            households=households,
        )
        email_delivery.stage(doc.render_id, email_body)
        email_delivery.deliver(doc.render_id)
        return RenderOutcome(
            household=HouseholdId("digest"),
            render_id=doc.render_id,
            passed=True,
            reasons=reasons,
            path=None,
            states=tuple(recorder.states),
            depth=depth,
            held_reason=held_reason,
        )

    # ``outcomes`` on the file channel too, not only on the email one. A digest written to
    # ``./out/`` still reached ``delivered`` and still surfaced these households, and F7.1
    # timestamps *every* row's appearance — the attribution record is of what surfaced, not
    # of which transport carried it. Without this the FR5 trail simply does not accrue until
    # the day someone runs `--send`.
    delivery = delivery_cls(recorder, output_dir=Path(out_dir), outcomes=recorder)
    delivery.stage(
        doc.render_id,
        body_cls(
            household=HouseholdId("digest"),
            markdown=render_markdown(doc),
            generated_on=datetime.now(tz=UTC).date(),
            households=households,
        ),
    )
    delivery.deliver(doc.render_id)
    _link_exploration_appearances(store, doc.render_id)
    return RenderOutcome(
        household=HouseholdId("digest"),
        render_id=doc.render_id,
        passed=True,
        reasons=reasons,
        path=delivery.body_refs.get(doc.render_id),
        states=tuple(recorder.states),
        depth=depth,
        held_reason=held_reason,
    )


def _link_exploration_appearances(store: Any, render_id: Any) -> None:
    """Tie each selected exploration row to the delivered digest row it became.

    Written after delivery rather than at selection because the appearance is what
    delivery produced; the cohort and its denominator were already committed with the
    render receipt.
    """
    from datetime import UTC as _UTC

    from mip_contracts.learning import ExplorationAppearanceLink, ExplorationStore

    if render_id is None or not isinstance(store, ExplorationStore):
        return
    cohort = store.exploration_cohort_for_render(str(render_id))
    if cohort is None or not cohort.plan.selected:
        return
    now = datetime.now(tz=_UTC)
    store.record_exploration_appearances(
        cohort.cohort_id,
        tuple(
            ExplorationAppearanceLink(
                cohort_id=cohort.cohort_id,
                household_ref=row.household_ref,
                appearance_ref=f"{render_id}:{row.household_ref}",
                linked_at=now,
            )
            for row in cohort.plan.selected
        ),
    )


class _TransitionRecorder:
    """A store proxy that notes the render row's transitions as they are requested.

    It records; it never decides. Every call including ``transition`` goes straight through
    to the real store, so the state machine's authority is untouched — an illegal
    transition still raises from ``store``, and this object learns about it by the exception
    coming back through. The recording exists so a caller can *assert* the walk.
    """

    def __init__(self, store: Any) -> None:
        self._store = store
        self.states: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def create_draft(self, doc: Any) -> Any:
        render_id = self._store.create_draft(doc)
        self.states.append(RenderStatus.draft.value)
        return render_id

    def create_digest_draft(self, doc: Any, plan: Any, *, actor: str = "assembler") -> Any:
        # Named explicitly rather than left to ``__getattr__``: the forwarding proxy would
        # pass the call through and silently drop the ``draft`` state from the recorded
        # walk, which is exactly the assertion callers rely on.
        receipt = self._store.create_digest_draft(doc, plan, actor=actor)
        self.states.append(RenderStatus.draft.value)
        return receipt

    def transition(self, render_id: Any, to: Any, by: str, **kwargs: Any) -> None:
        self._store.transition(render_id, to, by, **kwargs)
        self.states.append(RenderStatus(to).value)


def dossier_stage(ctx: StageContext) -> StageResult:
    """The ladder's dossier rung.

    ``deferred`` on a failed render review rather than ``cut``: a rejected dossier is a
    document that must not surface, not a household that must not be looked at again. The
    gate's named reasons ride in ``detail`` so the rejection accumulates as tuning backlog
    (F8.6) rather than evaporating.
    """
    settings = ctx.config.settings
    store = settings.get(SETTING_STORE)
    if store is None:
        return StageResult(
            status=StageStatus.deferred,
            cost=Money(0),
            detail={"stage": ctx.stage, "reason": "no store was injected into this stage"},
        )

    llm = settings.get(SETTING_LLM)
    call_mark = len(llm.cost_report().calls) if llm is not None else 0
    outcome = render_dossier(
        ctx.record.household_id,
        ctx.record,
        store=store,
        config=settings.get(SETTING_CONFIG),
        llm=settings.get(SETTING_LLM),
        out_dir=settings.get(SETTING_OUT_DIR) or "out",
        settings=settings,
        evaluation_run_id=(ctx.evaluation.run_id if ctx.evaluation is not None else None),
    )
    # Prose precedes the render row, and fallback reviews may use another render ID.
    # Count the calls made by this invocation, as research telemetry does.
    cost = (
        Money(sum((row.cost for row in llm.cost_report().calls[call_mark:]), Money(0)))
        if llm is not None
        else Money(0)
    )
    detail: dict[str, Any] = {
        "stage": ctx.stage,
        "render_id": outcome.render_id,
        "review_passed": outcome.passed,
        "reasons": list(outcome.reasons),
        "discarded_reasons": list(outcome.discarded_reasons),
        "render_states": list(outcome.states),
        "review_depth": outcome.depth.value if outcome.depth is not None else None,
        "held_reason": outcome.held_reason,
        "fallback_render_id": outcome.fallback_render_id,
    }
    if not outcome.passed:
        return StageResult(status=StageStatus.deferred, cost=cost, detail=detail)
    detail["path"] = outcome.path
    return StageResult(status=StageStatus.advanced, cost=cost, detail=detail)


# --------------------------------------------------------------------------------------
# The rereview tool (Phase 2 §3 step 2.10)
# --------------------------------------------------------------------------------------


def read_run(store: Any, run_id: RunId) -> Any:
    """Read a persisted research run by its typed durable identifier."""
    return store.get_run(run_id)


def reviewer_conflict(run: Any, config: Any) -> str | None:
    """Return a conflict only for a separate-model review of an old run."""
    producer = str(run.model) if getattr(run, "model", None) else None
    if producer is None or config is None:
        return None
    policy = next(
        (
            candidate
            for candidate in getattr(getattr(config, "review", None), "policies", ())
            if candidate.task is TaskKind.research_review
        ),
        None,
    )
    if policy is None or policy.independence != "separate_model":
        return None
    chain = [str(model) for model in config.routing.chain_for(TaskKind.research_review)]
    if producer in chain:
        return f"the separate_model reviewer chain names {producer}, which produced this run"
    return None


__all__ = [
    "DEFAULT_BRIDGE_ENTRYPOINTS",
    "SETTING_CONFIG",
    "SETTING_NOTE_QUALIFICATION_PROJECTOR",
    "SETTING_OUT_DIR",
    "SETTING_PROFILE_SCORE_ADAPTER",
    "SETTING_STORE",
    "RenderOutcome",
    "bridge_entrypoint",
    "dossier_stage",
    "identity_status_of",
    "latest_score",
    "list_households",
    "make_result_sink",
    "profile_score_adapter",
    "read_run",
    "render_digest",
    "render_dossier",
    "research_runs_for",
    "reviewer_conflict",
]
