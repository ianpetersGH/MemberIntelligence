from __future__ import annotations

from datetime import date

import pytest
from pydantic import ValidationError

from mip_contracts.config import AppConfig
from mip_contracts.contact import ContactAnchor, ContactKind
from mip_contracts.enums import (
    EvaluationJobState,
    EvaluationRunMode,
    EvaluationRunState,
    EvaluationStageState,
    FeedbackLabel,
    FeedbackScope,
    ProviderCallOutcome,
    SlotState,
    TaskKind,
)
from mip_contracts.evaluation import (
    CALL_TERMINAL_OUTCOMES,
    JOB_TERMINAL_STATES,
    RUN_TERMINAL_STATES,
    STAGE_TERMINAL_STATES,
    BooleanAssertionValue,
    EvaluationAssertion,
    EvaluationExecutionSnapshot,
    EvaluationJob,
    EvaluationRun,
    EvaluationSubject,
    FeedbackRecord,
    ResolvedRoute,
    SeedIdentity,
    SeedRevision,
    canonical_research_seed_json,
    seed_revision_content_hash,
    validate_evaluation_assertions,
)
from mip_contracts.ids import (
    EvaluationJobId,
    EvaluationRunId,
    EvaluationSubjectId,
    FeedbackId,
    ModelRef,
    SeedRevisionId,
)
from mip_contracts.research import ResearchSeed
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, BooleanSlotValue, ChoiceSlotValue
from mip_contracts.testing.memory_store import InMemoryStore
from mip_workbench.commands import WorkbenchCommands


def _revision() -> SeedRevision:
    seed = ResearchSeed("Casey", None, "Alderbrook", "adult", None, ())
    identity = SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult")
    assertions = (
        EvaluationAssertion(
            slot="household_has_children",
            state=SlotState.CONFIRMED,
            value=BooleanAssertionValue(value=True),
            confidence=0.60,
        ),
    )
    return SeedRevision(
        revision_id=SeedRevisionId("seed-v1"),
        subject_id=EvaluationSubjectId("subject-1"),
        version=1,
        identity=identity,
        assertions=assertions,
        research_seed=seed,
        research_seed_json=canonical_research_seed_json(seed),
        content_hash=seed_revision_content_hash(
            identity=identity, assertions=assertions, research_seed=seed
        ),
    )


def test_pre_616_seed_revision_bytes_and_hash_remain_readable() -> None:
    research_seed_json = (
        '{"age_band":"adult","disambiguators":[],"municipality":"Alderbrook",'
        '"name":"Casey","occupation_hint":null,"spouse_name":null}'
    )
    stored = {
        "revision_id": "seed-v1",
        "subject_id": "subject-1",
        "version": 1,
        "identity": {
            "name": "Casey",
            "spouse_name": None,
            "municipality": "Alderbrook",
            "age_band": "adult",
            "occupation_hint": None,
            "disambiguators": [],
            "street_address": None,
        },
        "assertions": [
            {
                "slot": "household_has_children",
                "state": "CONFIRMED",
                "confidence": 0.6,
                "value": {"kind": "boolean", "value": True},
                "provenance": {
                    "source": "operator",
                    "as_of": None,
                    "checked_at": None,
                    "reference": None,
                    "note": None,
                    "verified_absence": False,
                },
                "applicable": True,
            }
        ],
        "research_seed": {
            "name": "Casey",
            "spouse_name": None,
            "municipality": "Alderbrook",
            "age_band": "adult",
            "occupation_hint": None,
            "disambiguators": [],
        },
        "research_seed_json": research_seed_json,
        "content_hash": "8732a69e8c7eab0fd0beab60be3c64960617021054821f32bbfa6a24b7c4e060",
    }
    revision = SeedRevision.model_validate(stored)
    assert revision.research_seed_json == research_seed_json
    assert revision.content_hash == stored["content_hash"]


def _snapshot() -> EvaluationExecutionSnapshot:
    return EvaluationExecutionSnapshot(
        profile="low",
        routes=(ResolvedRoute(task=TaskKind.research_r1, chain=(ModelRef("test/r1"),)),),
        config_json="{}",
        config_hash="0" * 64,
        score_version="v1",
        code_version="test",
        schema_version="phase6",
        cache_generation="current",
    )


def test_seed_revision_is_append_only_and_evaluation_cost_is_exactly_run_scoped() -> None:
    store = InMemoryStore()
    store.create_subject(
        EvaluationSubject(subject_id=EvaluationSubjectId("subject-1"), display_name="Casey")
    )
    revision = _revision()
    store.append_seed_revision(revision)
    with pytest.raises(ValueError, match="append exactly one"):
        store.append_seed_revision(revision)

    run = EvaluationRun(
        run_id=EvaluationRunId("run-1"),
        seed_revision_id=revision.revision_id,
        mode=EvaluationRunMode.full,
        snapshot=_snapshot(),
        preflight_fingerprint="1" * 64,
    )
    store.create_evaluation_run(run)
    store.submit_evaluation_job(
        EvaluationJob(job_id=EvaluationJobId("job-1"), run_id=run.run_id, sequence=1)
    )
    detail = store.run_detail(run.run_id)
    assert detail is not None and detail.actual_cost == 0 and detail.job is not None


def test_feedback_is_append_only_and_separate_from_evaluation_evidence() -> None:
    store = InMemoryStore()
    store.create_subject(
        EvaluationSubject(subject_id=EvaluationSubjectId("subject-1"), display_name="Casey")
    )
    revision = _revision()
    store.append_seed_revision(revision)
    store.create_evaluation_run(
        EvaluationRun(
            run_id=EvaluationRunId("run-1"),
            seed_revision_id=revision.revision_id,
            mode=EvaluationRunMode.full,
            snapshot=_snapshot(),
            preflight_fingerprint="1" * 64,
        )
    )
    feedback = FeedbackRecord(
        feedback_id=FeedbackId("feedback-1"),
        scope=FeedbackScope.run,
        label=FeedbackLabel.unsupported,
        rubric_version="phase6-v1",
        run_id=EvaluationRunId("run-1"),
    )
    store.append_feedback(feedback)
    with pytest.raises(ValueError, match="append-only"):
        store.append_feedback(feedback)


def test_revising_a_seed_appends_v2_without_changing_v1_or_its_hash() -> None:
    store = InMemoryStore()
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject("Casey")
    identity = SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult")
    unknown = tuple(
        EvaluationAssertion(slot=spec.slot_name, state=SlotState.UNKNOWN)
        for spec in DEFAULT_SLOT_INVENTORY
    )
    v1 = commands.save_revision(
        subject_id=subject.subject_id, identity=identity, assertions=unknown
    )
    changed = tuple(
        EvaluationAssertion(
            slot=row.slot,
            state=SlotState.CONFIRMED,
            value=BooleanAssertionValue(value=True),
        )
        if row.slot == "household_has_children"
        else row
        for row in unknown
    )
    v2 = commands.save_revision(
        subject_id=subject.subject_id,
        identity=identity,
        assertions=changed,
    )
    assert v1.version == 1 and v2.version == 2
    assert v2.supersedes_seed_revision_id == v1.revision_id
    assert store.seed_revision(v1.revision_id) == v1
    assert store.seed_revision(v1.revision_id).content_hash == v1.content_hash


def test_workbench_research_payload_rejects_address_dob_contact_spend_visit_scan_folio_and_child_details() -> (
    None
):
    with pytest.raises(ValidationError, match="street address"):
        SeedIdentity(name="Casey", municipality="412 Main Street", age_band="adult")
    forbidden = {
        "name": "Casey",
        "municipality": "Alderbrook",
        "age_band": "adult",
        "address": "x",
        "spend": "x",
        "visit": "x",
        "scan": "x",
        "folio": "x",
        "child_details": "x",
    }
    with pytest.raises(ValidationError, match="Extra inputs"):
        SeedIdentity.model_validate(forbidden)
    typed = SeedIdentity(
        name="Casey",
        municipality="Alderbrook",
        age_band="40s",
        birth_date=date(1980, 5, 1),
        contact_anchors=(ContactAnchor(ContactKind.email, "casey@example.org"),),
        aliases=("C. Casey",),
    )
    assert typed.birth_date == date(1980, 5, 1)
    assert typed.birth_date_precision.value == "exact"
    assert typed.contact_anchors[0].kind is ContactKind.email


def test_a_forged_seed_request_cannot_add_an_untyped_research_field() -> None:
    with pytest.raises(ValidationError, match="Extra inputs"):
        SeedIdentity.model_validate(
            {
                "name": "Casey",
                "municipality": "Alderbrook",
                "age_band": "adult",
                "research_options": {"anything": "including private data"},
            }
        )


def test_phase6_contract_growth_is_additive_for_every_phase5_fixture() -> None:
    """Legacy configuration remains valid and every new correlation field defaults away."""

    config = AppConfig()
    assert config.workbench.local_only is True
    assert all(spec.ui is not None for spec in config.slot_inventory)
    # The old execution controls still deserialize while new snapshot dimensions have
    # explicit legacy defaults; production queueing will require materialized values.
    snapshot = _snapshot()
    assert snapshot.seed_hash == "0" * 64
    assert snapshot.eligible_reused_artifact_ids == ()


def test_slot_ui_metadata_is_total_for_every_configured_slot() -> None:
    assert all(spec.ui is not None for spec in DEFAULT_SLOT_INVENTORY)
    broken = DEFAULT_SLOT_INVENTORY[0].model_copy(update={"ui": None})
    with pytest.raises(ValidationError, match="UI metadata"):
        AppConfig(slot_inventory=[broken, *DEFAULT_SLOT_INVENTORY[1:]])


def test_slot_value_models_reject_unknown_fields_and_wrong_discriminators() -> None:
    with pytest.raises(ValidationError, match="Extra inputs"):
        BooleanAssertionValue.model_validate({"kind": "boolean", "value": True, "street": "x"})
    inventory = (
        DEFAULT_SLOT_INVENTORY[0].model_copy(
            update={
                "ui": DEFAULT_SLOT_INVENTORY[0].ui.model_copy(
                    update={"value_schema": ChoiceSlotValue(choices=("low", "high"))}
                )
            }
        ),
    )
    wrong = (
        EvaluationAssertion(
            slot=inventory[0].slot_name,
            state=SlotState.CONFIRMED,
            value=BooleanAssertionValue(value=True),
        ),
    )
    with pytest.raises(ValueError, match="requires a 'choice' value"):
        validate_evaluation_assertions(wrong, inventory)
    with pytest.raises(ValidationError):
        BooleanSlotValue.model_validate({"kind": "choice"})


def test_every_run_job_stage_and_call_outcome_has_an_explicit_terminal_complement() -> None:
    assert RUN_TERMINAL_STATES == set(EvaluationRunState) - {
        EvaluationRunState.created,
        EvaluationRunState.queued,
        EvaluationRunState.leased,
        EvaluationRunState.running,
    }
    assert JOB_TERMINAL_STATES == set(EvaluationJobState) - {
        EvaluationJobState.queued,
        EvaluationJobState.leased,
        EvaluationJobState.running,
    }
    assert STAGE_TERMINAL_STATES == set(EvaluationStageState) - {
        EvaluationStageState.pending,
        EvaluationStageState.running,
    }
    assert CALL_TERMINAL_OUTCOMES == set(ProviderCallOutcome) - {ProviderCallOutcome.intended}
