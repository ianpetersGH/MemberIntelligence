"""Shared #598 S5 fixtures plus their ledger and reprojection acceptance cases."""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.fernet import Fernet
from test_adoption_service import CanaryExecutor, Clock, Monitor, _artifact

from mip_assembler import assemble_dossier, render_markdown
from mip_contracts.adoption import (
    ADOPTION_POLICY_VERSION,
    AcceptanceOutcome,
    AdoptionMetric,
    CandidateQualification,
    CandidateSubjectKind,
    DataOrigin,
    ExecutedCheckArtifacts,
    IntegrityFailureKind,
    MetricParameter,
    ReleaseClass,
    ReplayCorrectionObservation,
    RequiredCheck,
    UnavailableInputInventory,
    adoption_checksum,
    build_acceptance_evidence,
    build_adoption_candidate,
    build_evaluation_record,
    build_preregistration,
)
from mip_contracts.assessment import (
    AssessmentDimension,
    Attribution,
    AvailabilityState,
    DimensionMeasurement,
    MeasurementKind,
)
from mip_contracts.ids import HouseholdId
from mip_contracts.note_recovery import LegacyNoteRecoveryRow, build_legacy_note_recovery_manifest
from mip_contracts.notes import (
    NoteContext,
    NoteContextKind,
    NoteLifecycle,
    NoteMeasurementCandidate,
    NoteQualification,
    NoteQualificationReason,
    NoteQualificationState,
    NoteSourceKind,
    NoteSubject,
    NoteSubjectKind,
    build_note_measurement_receipt,
)
from mip_contracts.research import ResearchSeed
from mip_contracts.testing.integrity_cases import CandidateIntegrityExecution
from mip_contracts.testing.memory_store import InMemoryStore
from mip_gates.integrity_floor import integrity_guards
from mip_ingest.note_recovery import LegacyNoteRecoveryService
from mip_ingest.notes import build_note_import_entry
from mip_ingest.vault import Vault
from mip_orchestrator.adoption_service import AdoptionService
from mip_orchestrator.bridges import SETTING_NOTE_QUALIFICATION_PROJECTOR, render_dossier
from mip_orchestrator.cli.reprocess import cmd_reprocess_legacy_notes
from mip_orchestrator.composition import build_adoption_service
from mip_research.note_context import project_note_context
from mip_research.note_measurement import (
    NoteMeasurementProposal,
    VerifiedNoteContextProjector,
)

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
HH = HouseholdId("note-s5-combined-household")
FEATURE_KEY = "staff_note.attributed_text.availability"


def _execute_fixture_measurement(artifact: dict[str, object], statement: str) -> float | None:
    """Execute the fixture builder; its only measurement is exact note availability."""

    operation = artifact.get("operation")
    if operation == "reject_all_note_measurements_v0":
        return None
    if operation == "measure_attributed_note_presence_v1":
        return 1.0 if statement.strip() else None
    raise ValueError("fixture artifact does not implement the registered note mechanism")


class FixtureFunctionalEvidenceProducer:
    """Truthful #618 fixture evidence derived from executing the two artifacts."""

    def __init__(self, artifacts: dict[str, dict[str, object]]) -> None:
        self.artifacts = artifacts

    def produce(self, **values: Any):
        candidate = values["candidate"]
        preregistration = values["preregistration"]
        integrity = values["integrity_result"]
        receipts = values["check_receipts"]
        before = self.artifacts[preregistration.incumbent_ref]
        after = json.loads(values["artifact"].document_json)
        source = "The household prefers a quiet table near the window."
        before_value = _execute_fixture_measurement(before, source)
        after_value = _execute_fixture_measurement(after, source)
        result_ref = next(
            row.result_ref for row in receipts if row.check is RequiredCheck.functional_replay
        )
        evaluation = build_evaluation_record(
            preregistration_ref=preregistration.content_checksum,
            candidate_ref=candidate.content_checksum,
            release_class=candidate.release_class,
            data_origin=DataOrigin.reference_fixture,
            comparisons=(),
            integrity_result_ref=integrity.content_checksum,
            replay_before_ref=preregistration.incumbent_ref,
            replay_after_ref=candidate.payload_ref,
            unavailable_inputs=(),
            sample_size=1,
            household_count=1,
            excluded_row_counts={},
            holdout_touch_count=0,
            computed_at=NOW,
        )
        evidence = build_acceptance_evidence(
            preregistration_ref=preregistration.content_checksum,
            evaluation_ref=evaluation.content_checksum,
            integrity_result_ref=integrity.content_checksum,
            candidate=candidate,
            required_checks=receipts,
            replay_correction=ReplayCorrectionObservation(
                before_ref=preregistration.incumbent_ref,
                after_ref=candidate.payload_ref,
                result_ref=result_ref,
                correction_observed=before_value is None and after_value == 1.0,
                observed_at=NOW,
            ),
            unavailable_input_inventory=UnavailableInputInventory(
                inventory_ref=adoption_checksum({"fixture_inputs": ["bounded_note"]}),
                result_ref=result_ref,
                unavailable_inputs=(),
                observed_at=NOW,
            ),
            split_observation=None,
            primary_metric_observation=None,
            observed_at=NOW,
        )
        return evaluation, evidence


def _integrity_processor(*, candidate, artifact, fixture):
    behavior = json.loads(artifact.document_json)
    enabled = fixture.case.kind.value in behavior["enabled_integrity_boundaries"]

    def future_guard(payload):
        return (
            "candidate rejected a feature timestamp after the cutoff"
            if any(row.as_of > payload.cutoff for row in payload.features)
            else None
        )

    guard = integrity_guards(future_guard)[fixture.case.kind]
    detail = guard(fixture.payload) if enabled else None
    return CandidateIntegrityExecution(
        candidate_ref=candidate.content_checksum,
        artifact_ref=candidate.payload_ref,
        subject_kind=candidate.subject_kind,
        case_id=fixture.case.case_id,
        kind=fixture.case.kind,
        fixture_ref=fixture.case.fixture_ref,
        refused=detail is not None,
        observed=(
            f"fixture note mechanism executed {fixture.case.kind.value} and "
            + ("refused" if detail is not None else "admitted")
        ),
        detail=detail or "fixture did not trigger the independent guard",
    )


def _semantic_check(**values: Any) -> ExecutedCheckArtifacts:
    behavior = json.loads(values["artifact"].document_json)
    source = "The household prefers a quiet table near the window."
    output = _execute_fixture_measurement(behavior, source)
    result = {"input": source, "output": output, "operation": behavior["operation"]}
    return ExecutedCheckArtifacts(
        run_ref=adoption_checksum(
            {"check": values["check"].value, "artifact": values["candidate"].payload_ref}
        ),
        result_ref=adoption_checksum({"check": values["check"].value, "result": result}),
        candidate_ref=values["candidate"].content_checksum,
        artifact_ref=values["candidate"].payload_ref,
        check=values["check"],
        check_version=values["check_version"],
        started_at=NOW,
        completed_at=NOW,
    )


def _adopt_fixture_measurement(store: InMemoryStore):
    clock = Clock()
    incumbent = _artifact(
        operation="reject_all_note_measurements_v0", enabled_integrity_boundaries=[]
    )
    artifact = _artifact(
        operation="measure_attributed_note_presence_v1",
        enabled_integrity_boundaries=sorted(kind.value for kind in IntegrityFailureKind),
    )
    artifacts = {incumbent["content_checksum"]: incumbent, artifact["content_checksum"]: artifact}
    monitor = Monitor()
    service: AdoptionService = build_adoption_service(
        store,
        artifact_readers={CandidateSubjectKind.feature_set: artifacts.get},
        measurement_executors={check: _semantic_check for check in RequiredCheck},
        evidence_producers={
            ReleaseClass.functional_measurement: FixtureFunctionalEvidenceProducer(artifacts)
        },
        integrity_processors={CandidateSubjectKind.feature_set: _integrity_processor},
        canary_unit_providers={
            CandidateSubjectKind.feature_set: lambda **_values: tuple(
                f"household-{index}" for index in range(10)
            )
        },
        canary_executor=CanaryExecutor(),
        regression_monitor=monitor,
        clock=clock,
    )
    candidate = build_adoption_candidate(
        subject_kind=CandidateSubjectKind.feature_set,
        subject_key=FEATURE_KEY,
        release_class=ReleaseClass.functional_measurement,
        qualification=CandidateQualification.qualified,
        payload_ref=artifact["content_checksum"],
        submitted_by="#598",
        supersedes=incumbent["content_checksum"],
        created_at=NOW - timedelta(minutes=2),
    )
    preregistration = build_preregistration(
        candidate_ref=candidate.content_checksum,
        release_class=candidate.release_class,
        incumbent_ref=incumbent["content_checksum"],
        baseline_ref=None,
        target_spec_ref=None,
        cohort_ref=adoption_checksum({"fixture": "attributed-note-preference"}),
        primary_metric=AdoptionMetric.replay_correction,
        secondary_metrics=(AdoptionMetric.unavailable_input_exposure,),
        metric_parameters=(
            MetricParameter(
                metric=AdoptionMetric.replay_correction,
                name="expected_score_delta_sign",
                value="positive",
            ),
        ),
        top_k=1,
        materiality=0.01,
        non_inferiority_bound=-0.01,
        min_relative_improvement=0.05,
        resampling_unit="household",
        resamples=2,
        seed="note-fixture-functional-mechanism",
        policy_version=ADOPTION_POLICY_VERSION,
        frozen_at=NOW - timedelta(minutes=1),
    )
    service.submit(candidate)
    service.preregister(preregistration)
    decision = service.evaluate(preregistration.preregistration_id)
    assert decision.outcome is AcceptanceOutcome.promote
    service.apply_decision(decision.decision_id)
    return service, clock, monitor, candidate, decision, artifact


@dataclass
class FixtureNoteMeasurementAdapter:
    """Bounded #618 stand-in: real receipts, one adopted implementation, no live claims."""

    candidate_ref: str
    decision_ref: str
    artifact_ref: str
    artifact: dict[str, object]
    proposals: dict[str, NoteMeasurementProposal]
    receipts: dict[str, object]

    @classmethod
    def build(
        cls,
        candidate_ref: str,
        decision_ref: str,
        artifact_ref: str,
        artifact: dict[str, object],
    ):
        document_checksum = adoption_checksum(
            {key: value for key, value in artifact.items() if key != "content_checksum"}
        )
        if artifact.get("content_checksum") != artifact_ref or document_checksum != artifact_ref:
            raise ValueError("fixture #618 adapter received a forged builder artifact")
        _execute_fixture_measurement(artifact, "fixture mechanism probe")
        return cls(candidate_ref, decision_ref, artifact_ref, artifact, {}, {})

    def register(self, context: NoteContext) -> None:
        note = context.note
        value = _execute_fixture_measurement(self.artifact, note.statement or "")
        if value is None:
            return
        candidate = NoteMeasurementCandidate(
            note_id=note.note_id,
            subject=note.subject,
            proposition=note.statement or "",
            target_dimension=AssessmentDimension.use_case_fit,
            evidence_ids=note.evidence_ids,
            underlying_event_key=note.underlying_event_key,
            feature_key=FEATURE_KEY,
        )
        measurement = DimensionMeasurement(
            dimension=candidate.target_dimension,
            person_id=note.subject.person_id,
            household_id=note.subject.household_id,
            state=AvailabilityState.observed,
            value=value,
            units="binary exact attributed-note availability",
            denominator="one checksum-bound attributed fixture proposition",
            confidence=1.0,
            attribution=(
                Attribution.primary_person
                if note.subject.person_id is not None
                else Attribution.household_joint
            ),
            kind=MeasurementKind.descriptive,
            producer="fixture-618-note-builder",
            producer_version="fixture-618.v1",
            contributing_event_keys=(note.underlying_event_key,),
        )
        receipt = build_note_measurement_receipt(
            context,
            candidate,
            measurement,
            feature_artifact_ref=self.artifact_ref,
            recorded_at=NOW,
        )
        self.receipts[receipt.content_checksum] = receipt
        self.proposals[note.note_id] = NoteMeasurementProposal(
            candidate=candidate,
            measurement_ref=receipt.content_checksum,
            adoption_candidate_ref=self.candidate_ref,
            acceptance_decision_ref=self.decision_ref,
        )

    def propose(self, context: NoteContext):
        return self.proposals.get(context.note.note_id)

    def note_measurement_receipt_by_ref(self, checksum: str):
        return self.receipts.get(checksum)

    def qualify(
        self,
        candidate,
        *,
        measurement_receipt,
        adoption_candidate,
        accepted_decision,
    ) -> NoteQualification:
        return NoteQualification(
            state=NoteQualificationState.qualified,
            reason=NoteQualificationReason.qualified_measurement,
            measurement_ref=measurement_receipt.content_checksum,
            acceptance_decision_ref=accepted_decision.content_checksum,
        )


def _subject() -> NoteSubject:
    return NoteSubject(
        kind=NoteSubjectKind.household,
        household_id=HH,
        effective_owner_version=1,
    )


def _entry(row: int, statement: str, *, predecessor=None, lifecycle=NoteLifecycle.active):
    return build_note_import_entry(
        replay_id=f"closure-note-{row}",
        source_id="fixture-notes",
        row_ordinal=row,
        tenant_id="example-club",
        namespace="closure-fixture",
        source_record_id=(
            predecessor.note.source.source_record_id if predecessor else f"closure-row-{row}"
        ),
        source_revision=f"revision-{row}",
        raw_statement=statement,
        raw_statement_ref=f"vault://fixture-note/{row}",
        subject=_subject(),
        recorded_at=NOW + timedelta(minutes=row),
        source_kind=NoteSourceKind.operator,
        author_ref="staff-a-rivera",
        author_display="A. Rivera",
        context_kind=(NoteContextKind.correction if predecessor else NoteContextKind.preference),
        lifecycle=lifecycle,
        revision=1 if predecessor is None else predecessor.note.revision + 1,
        predecessor_note_id=predecessor.note.note_id if predecessor else None,
        correction_reason="source explicitly corrected the preference" if predecessor else None,
        predecessor_primary_evidence_id=(
            predecessor.note.primary_evidence_id if predecessor else None
        ),
    )


def _append(store: InMemoryStore, entry) -> None:
    store.append_evidence_record(entry.evidence)
    if entry.note.predecessor_note_id is None:
        store.append_note(entry.note)
    else:
        store.append_note_revision(entry.note, expected_current_id=entry.note.predecessor_note_id)


def verify_real_ledger_qualifies_multiple_notes_then_rollback_invalidates_all(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    store.create_household(HH, "Combined Note Closure Household")
    raw_notes = (
        "The household prefers a quiet table near the window.",
        "The household prefers a quiet room for dinner.",
    )
    rows = tuple(
        LegacyNoteRecoveryRow(
            row_ordinal=index,
            stable_row_id=f"combined-import-{index}",
            subject=_subject(),
            source_record_id=f"combined-source-{index}",
            source_kind=NoteSourceKind.operator,
            raw_statement_ref=f"vault://combined-note/{index}",
            raw_statement_checksum=hashlib.sha256(statement.encode()).hexdigest(),
            author_ref="staff-a-rivera",
            author_display="A. Rivera",
            context_kind=NoteContextKind.preference,
        )
        for index, statement in enumerate(raw_notes)
    )
    manifest = build_legacy_note_recovery_manifest(
        source_id="manual_seed",
        tenant_id="example-club",
        namespace="combined-note-closure",
        rows=rows,
    )

    class Reader:
        def read_note(self, row: LegacyNoteRecoveryRow):
            return raw_notes[row.row_ordinal]

    import_report = LegacyNoteRecoveryService(store, Reader(), now=lambda: NOW).recover(manifest)
    assert import_report.recovered == 2
    contexts = store.effective_note_context(_subject(), as_of=NOW + timedelta(minutes=3))
    research = project_note_context(
        ResearchSeed(
            name="Combined Note Closure Household",
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="adult",
            occupation_hint=None,
        ),
        contexts,
    )
    assert len(research.seed.attributed_context) == 2

    service, clock, monitor, candidate, decision, artifact = _adopt_fixture_measurement(store)
    adapter = FixtureNoteMeasurementAdapter.build(
        candidate.content_checksum,
        decision.content_checksum,
        candidate.payload_ref,
        artifact,
    )
    for context in contexts.notes:
        adapter.register(context)
    projector = VerifiedNoteContextProjector(
        producer=adapter,
        receipt_reader=adapter,
        adoption_reader=store,
        qualifier=adapter,
    )
    qualified = projector.qualify_note_context(contexts)
    assert {row.qualification.state for row in qualified.notes} == {
        NoteQualificationState.qualified
    }
    assert {row.qualification.measurement_ref for row in qualified.notes} == set(adapter.receipts)
    assert (
        store.active_adoption_qualification(
            candidate_ref=candidate.content_checksum,
            decision_ref=decision.content_checksum,
        )
        is not None
    )

    class NeverCalledProvider:
        calls = 0

        def complete(self, *_args, **_kwargs):
            self.calls += 1
            raise AssertionError("deterministic note reprojection called a provider")

    provider = NeverCalledProvider()
    outcome = render_dossier(
        HH,
        store.snapshot(HH),
        store=store,
        llm=provider,
        out_dir=tmp_path,
        settings={
            "gates_entrypoint": "fixture_gates:ScriptedGates",
            SETTING_NOTE_QUALIFICATION_PROJECTOR: projector,
        },
    )
    assert outcome.passed and outcome.path is not None
    assert "qualified descriptive measurement" in Path(outcome.path).read_text()
    assert provider.calls == 0

    window, _selected, _outputs = service.open_canary(
        decision.decision_id,
        household_refs=tuple(f"household-{index}" for index in range(10)),
        closes_at=NOW + timedelta(hours=1),
    )
    monitor.trip = True
    clock.now = NOW + timedelta(hours=2)
    rolled_back = service.check_and_rollback(decision.decision_id, window_id=window.window_id)
    assert rolled_back is not None
    after_rollback = projector.qualify_note_context(contexts)
    assert {row.qualification.state for row in after_rollback.notes} == {
        NoteQualificationState.candidate
    }

    mutated = dict(artifact)
    mutated["operation"] = "constant_fixture_value"
    with pytest.raises(ValueError, match="forged builder artifact"):
        FixtureNoteMeasurementAdapter.build(
            candidate.content_checksum,
            decision.content_checksum,
            candidate.payload_ref,
            mutated,
        )


def verify_correction_withdrawal_and_recovery_reproject_without_provider_calls() -> None:
    store = InMemoryStore()
    store.create_household(HH, "Corrected Note Closure Household")
    original = _entry(1, "The household prefers the patio.")
    _append(store, original)
    service, _clock, _monitor, candidate, decision, artifact = _adopt_fixture_measurement(store)
    context = store.effective_note_context(_subject(), as_of=NOW + timedelta(minutes=1))
    adapter = FixtureNoteMeasurementAdapter.build(
        candidate.content_checksum,
        decision.content_checksum,
        candidate.payload_ref,
        artifact,
    )
    adapter.register(context.notes[0])
    projector = VerifiedNoteContextProjector(
        producer=adapter,
        receipt_reader=adapter,
        adoption_reader=store,
        qualifier=adapter,
    )
    assert projector.qualify_note_context(context).notes[0].qualification.state is (
        NoteQualificationState.qualified
    )
    before = render_markdown(
        assemble_dossier(
            HH,
            store=store,
            generated_at=NOW + timedelta(minutes=1),
            note_qualification_projector=projector,
        )
    )

    corrected = _entry(2, "The household prefers a quiet indoor table.", predecessor=original)
    _append(store, corrected)
    corrected_context = store.effective_note_context(_subject(), as_of=NOW + timedelta(minutes=2))
    assert corrected_context.notes[0].note.note_id == corrected.note.note_id
    assert projector.qualify_note_context(corrected_context).notes[0].qualification.state is (
        NoteQualificationState.context_only
    )
    after_correction = render_markdown(
        assemble_dossier(
            HH,
            store=store,
            generated_at=NOW + timedelta(minutes=2),
            note_qualification_projector=projector,
        )
    )
    withdrawn = _entry(
        3,
        "The source withdrew the table preference.",
        predecessor=corrected,
        lifecycle=NoteLifecycle.withdrawn,
    )
    _append(store, withdrawn)
    withdrawn_context = store.effective_note_context(_subject(), as_of=NOW + timedelta(minutes=3))
    assert projector.qualify_note_context(withdrawn_context).notes[0].qualification.reason is (
        NoteQualificationReason.inactive_revision
    )
    after_withdrawal = render_markdown(
        assemble_dossier(
            HH,
            store=store,
            generated_at=NOW + timedelta(minutes=3),
            note_qualification_projector=projector,
        )
    )
    assert "prefers the patio" in before
    assert "quiet indoor table" in after_correction
    assert "prefers the patio" not in after_correction
    assert "lifecycle=withdrawn" in after_withdrawal
    assert (
        render_markdown(
            assemble_dossier(
                HH,
                store=store,
                generated_at=NOW + timedelta(minutes=1),
                note_qualification_projector=projector,
            )
        )
        == before
    )  # the same historical as-of stays frozen while current reads above change
    assert len(store.note_history(_subject()).revisions) == 3
    assert service is not None  # the actual S7 service supplied the persisted decision chain


def verify_legacy_recovery_feeds_current_research_and_keeps_unknown_source_fields() -> None:
    store = InMemoryStore()
    store.create_household(HH, "Recovered Note Closure Household")
    raw = "Recovered note with no historical author or asserted date."
    checksum = hashlib.sha256(raw.encode()).hexdigest()
    row = LegacyNoteRecoveryRow(
        row_ordinal=0,
        stable_row_id="legacy-source-row-1",
        subject=_subject(),
        source_kind=NoteSourceKind.operator,
        raw_statement_ref="vault://legacy/immutable-source-row-1",
        raw_statement_checksum=checksum,
    )
    manifest = build_legacy_note_recovery_manifest(
        source_id="manual_seed",
        tenant_id="local",
        namespace="manual_seed_legacy",
        rows=(row,),
    )

    class Reader:
        def read_note(self, requested: LegacyNoteRecoveryRow):
            return raw if requested == row else None

    report = LegacyNoteRecoveryService(store, Reader(), now=lambda: NOW).recover(manifest)
    assert report.recovered == 1
    current = store.effective_note_context(_subject(), as_of=NOW)
    projected = project_note_context(
        ResearchSeed(
            name="Recovered Note Closure Household",
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="adult",
            occupation_hint=None,
        ),
        current,
    )
    [note] = current.notes
    assert note.note.source.author_ref is None
    assert note.note.asserted_time.value is None
    assert "author=Unknown author" in projected.seed.attributed_context[0].attribution
    assert "asserted=unknown" in projected.seed.attributed_context[0].attribution


def verify_legacy_note_cli_runs_actual_encrypted_reader_and_emits_only_aggregate(
    tmp_path: Path, monkeypatch
) -> None:
    key = Fernet.generate_key()
    monkeypatch.setenv("MIP_VAULT_KEY", key.decode())
    vault_root = tmp_path / "vault"
    vault = Vault(vault_root)
    raw = "Private legacy note recovered through the production command."
    artifact = vault.store(
        (
            f'person:\n  name: "CLI Legacy"\n  municipality: "Alderbrook, NY"\nnotes: "{raw}"\n'
        ).encode(),
        source_id="manual_seed",
        filename="cli-legacy.yaml",
        at=NOW,
    )
    row = LegacyNoteRecoveryRow(
        row_ordinal=0,
        stable_row_id="cli-legacy-row",
        subject=_subject(),
        source_kind=NoteSourceKind.operator,
        raw_statement_ref=artifact,
        raw_statement_checksum=hashlib.sha256(raw.encode()).hexdigest(),
    )
    manifest = build_legacy_note_recovery_manifest(
        source_id="manual_seed",
        tenant_id="local",
        namespace="manual_seed_legacy_cli",
        rows=(row,),
    )
    manifest_path = tmp_path / "manifest.json"
    receipt_path = tmp_path / "receipt.json"
    manifest_path.write_text(manifest.model_dump_json())
    store = InMemoryStore()
    store.create_household(HH, "CLI Legacy Note Household")
    monkeypatch.setattr(
        "mip_orchestrator.cli.reprocess.build_foundation",
        lambda **_values: SimpleNamespace(store=store),
    )
    out = io.StringIO()
    args = SimpleNamespace(
        manifest=manifest_path,
        vault_root=vault_root,
        dry_run=False,
        receipt=receipt_path,
        json=True,
        config=None,
    )

    assert cmd_reprocess_legacy_notes(args, out) == 0
    output = out.getvalue()
    assert '"recovered": 1' in output
    assert raw not in output
    assert "vault://" not in output
    assert raw not in receipt_path.read_text()
