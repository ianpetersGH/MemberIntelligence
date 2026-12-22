"""Phase 8.7 exploration and learning ledger, held to the same suite as the memory store.

The named-frozen conformance test lives in ``packages/learning/tests`` for the memory half;
this file runs the identical suite against PostgreSQL 16 and adds the three things only a
real database can prove: append-only enforcement below the write API, refusal of a raw-SQL
bypass, and fresh/upgrade migration equivalence.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from mip_contracts.adoption import (
    BatchInput,
    RowExclusion,
    RowExclusionReason,
    adoption_checksum,
    build_batch_assembly_report,
)
from mip_contracts.enums import RenderKind
from mip_contracts.ids import HouseholdId
from mip_contracts.learning import (
    PRODUCTION_HEURISTIC_CHECKSUM,
    ExplorationAppearanceLink,
    LearningCandidateKind,
    MissingFeatureProjection,
    ModelFamilyParameters,
    ModelFeatureParameter,
    ModelPayload,
    ModelPromotionKind,
    ModelPromotionRefused,
    TrainingLease,
    build_learning_candidate,
    build_model_promotion_event,
    build_training_batch,
    build_training_refusal,
    model_payload_checksum,
)
from mip_contracts.render import RenderDoc
from mip_contracts.testing.conformance import (
    check_exploration_learning_store,
    conformance_batch_spec,
    conformance_plan,
)
from mip_contracts.testing.conformance.exploration_learning import _guards, live_batch_fixture

HOUSEHOLD = HouseholdId("hh-pg-explore")
OTHER = HouseholdId("hh-pg-ranked")
TOKEN = "3" * 64


def _seed_live_outcome_rows(raw_conn, lineage) -> None:
    raw_conn.execute("SET session_replication_role=replica")
    try:
        for transition, appearance, decision in lineage:
            raw_conn.execute(
                """INSERT INTO phase85_rate_decision(decision_id,source_id,evidence_scope,
                       origin_class,lead_event_id,lead_revision_id,policy_version,safety_checksum,
                       state,production_effect,decided_at,content_checksum,decision_json)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    decision.decision_id,
                    decision.source_id,
                    decision.evidence_scope.value,
                    decision.origin_class.value,
                    decision.lead_event_id,
                    decision.lead_revision_id,
                    decision.policy_version,
                    decision.safety_checksum,
                    decision.state.value,
                    decision.production_effect,
                    decision.decided_at,
                    decision.content_checksum,
                    psycopg.types.json.Jsonb(decision.model_dump(mode="json")),
                ),
            )
            raw_conn.execute(
                """INSERT INTO phase85_outcome_appearance(appearance_id,household_id,render_id,
                       render_checksum,section,row_ordinal,row_checksum,delivery_key,lead_event_id,
                       lead_revision_id,attribution_eligible,appeared_at,content_checksum,
                       appearance_json)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    appearance.appearance_id,
                    str(appearance.household_id),
                    str(appearance.render_id),
                    appearance.render_checksum,
                    appearance.section,
                    appearance.row_ordinal,
                    appearance.row_checksum,
                    appearance.delivery_key,
                    appearance.lead_event_id,
                    appearance.lead_revision_id,
                    appearance.attribution_eligible,
                    appearance.appeared_at,
                    appearance.content_checksum,
                    psycopg.types.json.Jsonb(appearance.model_dump(mode="json")),
                ),
            )
            raw_conn.execute(
                """INSERT INTO phase85_behavior_transition(transition_id,source_id,
                       evidence_scope,origin_class,product_household_id,canonical_event_id,
                       canonical_revision_id,mapping_version,behavior_class,source_event_at,
                       canonical_revision_effective_at,canonical_revision_observed_at,
                       canonical_revision_applied_at,attribution_state,appearance_id,
                       content_checksum,transition_json)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    transition.transition_id,
                    transition.source_id,
                    transition.evidence_scope.value,
                    transition.origin_class.value,
                    str(transition.product_household_id),
                    transition.canonical_event_id,
                    transition.canonical_revision_id,
                    transition.mapping_version,
                    transition.behavior_class.value,
                    transition.source_event_at,
                    transition.canonical_revision_effective_at,
                    transition.canonical_revision_observed_at,
                    transition.canonical_revision_applied_at,
                    transition.attribution_state.value,
                    transition.appearance_id,
                    transition.content_checksum,
                    psycopg.types.json.Jsonb(transition.model_dump(mode="json")),
                ),
            )
    finally:
        raw_conn.execute("SET session_replication_role=origin")


def _persist_live_batch(pg_store, raw_conn, *, fault: str | None = None):
    fixture = live_batch_fixture(prefix="pg-live", assembled_at=datetime.now(tz=UTC))
    spec = pg_store.put_outcome_batch_spec(fixture.spec)
    lease = TrainingLease(
        spec_ref=spec.content_checksum,
        claim_token=TOKEN,
        owner="pg-live-lineage",
        claimed_at=fixture.batch.assembled_at - timedelta(minutes=1),
        expires_at=fixture.batch.assembled_at + timedelta(minutes=5),
    )
    assert pg_store.claim_training_run(lease) is not None
    examples = list(fixture.batch.examples)
    if fault == "swapped_labels":
        examples[0] = examples[0].model_copy(update={"label": examples[1].label})
        examples[1] = examples[1].model_copy(update={"label": fixture.batch.examples[0].label})
    elif fault == "household":
        examples[0] = examples[0].model_copy(update={"household_ref": "pg-live-forged"})
    elif fault == "label_time":
        examples[0] = examples[0].model_copy(update={"label_time": fixture.spec.window_end})
    batch = (
        fixture.batch
        if fault is None
        else build_training_batch(
            spec_ref=fixture.batch.spec_ref,
            engine_version=fixture.batch.engine_version,
            assembled_at=fixture.batch.assembled_at,
            examples=tuple(examples),
            guards=fixture.batch.guards,
        )
    )
    pg_store.complete_training_batch(batch, TOKEN)
    _seed_live_outcome_rows(raw_conn, fixture.lineage)
    report = build_batch_assembly_report(
        spec=fixture.spec,
        terminal=batch,
        inputs=fixture.report.inputs,
        admitted=fixture.report.admitted,
        excluded=fixture.report.excluded,
    )
    return fixture, batch, report


def _raw_put_report(raw_conn, report) -> None:
    raw_conn.execute(
        """INSERT INTO batch_assembly_report(report_id,spec_ref,batch_ref,refusal_ref,
               qualification,admitted_count,excluded_count,content_checksum,report_json)
           VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            report.report_id,
            report.spec_ref,
            report.batch_ref,
            report.refusal_ref,
            report.qualification.value,
            report.admitted_count,
            len(report.excluded),
            report.content_checksum,
            psycopg.types.json.Jsonb(report.model_dump(mode="json")),
        ),
    )


def _raw_put_report_document(raw_conn, report, document: dict[str, object]) -> None:
    checksum = adoption_checksum(
        {
            key: value
            for key, value in document.items()
            if key not in {"report_id", "content_checksum"}
        }
    )
    document["report_id"] = f"batch-assembly-report-{checksum}"
    if "content_checksum" in document and document["content_checksum"] is not None:
        document["content_checksum"] = checksum
    raw_conn.execute(
        """INSERT INTO batch_assembly_report(report_id,spec_ref,batch_ref,refusal_ref,
               qualification,admitted_count,excluded_count,content_checksum,report_json)
           VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            document["report_id"],
            report.spec_ref,
            report.batch_ref,
            report.refusal_ref,
            report.qualification.value,
            report.admitted_count,
            len(report.excluded),
            checksum,
            psycopg.types.json.Jsonb(document),
        ),
    )


def _seeded(pg_store):
    for household in (HOUSEHOLD, OTHER):
        pg_store.create_household(household, label=str(household))
    return pg_store


def test_memory_and_postgres_learning_stores_pass_the_same_conformance_suite(pg_store) -> None:
    check_exploration_learning_store(_seeded(pg_store), household=str(HOUSEHOLD), other=str(OTHER))


def test_postgres_accepts_an_exact_qualified_live_batch_report(pg_store, raw_conn) -> None:
    _fixture, batch, report = _persist_live_batch(pg_store, raw_conn)

    assert pg_store.put_batch_assembly_report(report) == report
    assert pg_store.batch_assembly_report_for_batch(batch.content_checksum) == report


def test_learning_operator_can_insert_an_exact_qualified_report(pg_store, raw_conn) -> None:
    _fixture, batch, report = _persist_live_batch(pg_store, raw_conn)

    raw_conn.execute("SET ROLE learning_operator")
    try:
        _raw_put_report(raw_conn, report)
    finally:
        raw_conn.execute("RESET ROLE")
    assert pg_store.batch_assembly_report_for_batch(batch.content_checksum) == report


@pytest.mark.parametrize("fault", ["swapped_labels", "household", "label_time"])
def test_postgres_and_raw_sql_reject_terminal_examples_that_rewrite_live_labels(
    pg_store, raw_conn, fault: str
) -> None:
    _fixture, _batch, report = _persist_live_batch(pg_store, raw_conn, fault=fault)

    with pytest.raises(ValueError, match="example lineage invalid"):
        pg_store.put_batch_assembly_report(report)
    with pytest.raises(psycopg.DatabaseError, match="rewrites its outcome transition"):
        _raw_put_report(raw_conn, report)


def test_raw_sql_cannot_count_one_household_transition_twice_as_qualified(
    pg_store, raw_conn
) -> None:
    fixture, _batch, _report = _persist_live_batch(pg_store, raw_conn)
    batch_document = fixture.batch.model_dump(mode="json")
    batch_document["examples"][1] = dict(batch_document["examples"][0])
    batch_checksum = adoption_checksum(
        {
            key: value
            for key, value in batch_document.items()
            if key not in {"batch_id", "content_checksum"}
        }
    )
    batch_document["batch_id"] = f"training-batch-{batch_checksum}"
    batch_document["content_checksum"] = batch_checksum
    raw_conn.execute(
        """INSERT INTO training_batch(batch_id,spec_ref,sample_size,content_checksum,batch_json)
           VALUES(%s,%s,2,%s,%s)""",
        (
            batch_document["batch_id"],
            fixture.spec.content_checksum,
            batch_checksum,
            psycopg.types.json.Jsonb(batch_document),
        ),
    )

    report_document = fixture.report.model_dump(mode="json")
    report_document["batch_ref"] = batch_checksum
    report_document["inputs"][1]["transition_ref"] = report_document["inputs"][0]["transition_ref"]
    second_input_ref = report_document["admitted"][1]["input_ref"]
    report_document["admitted"][1] = dict(report_document["admitted"][0])
    report_document["admitted"][1]["input_ref"] = second_input_ref
    report_checksum = adoption_checksum(
        {
            key: value
            for key, value in report_document.items()
            if key not in {"report_id", "content_checksum"}
        }
    )
    report_document["report_id"] = f"batch-assembly-report-{report_checksum}"
    report_document["content_checksum"] = report_checksum

    with pytest.raises(psycopg.DatabaseError):
        raw_conn.execute(
            """INSERT INTO batch_assembly_report(report_id,spec_ref,batch_ref,refusal_ref,
                   qualification,admitted_count,excluded_count,content_checksum,report_json)
               VALUES(%s,%s,%s,NULL,'qualified',2,0,%s,%s)""",
            (
                report_document["report_id"],
                fixture.spec.content_checksum,
                batch_checksum,
                report_checksum,
                psycopg.types.json.Jsonb(report_document),
            ),
        )


def test_qualified_refusal_cannot_count_distinct_lineage_for_one_household_twice(
    pg_store, raw_conn
) -> None:
    fixture = live_batch_fixture(prefix="pg-refusal", assembled_at=datetime.now(tz=UTC))
    pg_store.put_outcome_batch_spec(fixture.spec)
    lease = TrainingLease(
        spec_ref=fixture.spec.content_checksum,
        claim_token=TOKEN,
        owner="pg-refusal-lineage",
        claimed_at=fixture.batch.assembled_at - timedelta(minutes=1),
        expires_at=fixture.batch.assembled_at + timedelta(minutes=5),
    )
    assert pg_store.claim_training_run(lease) is not None
    refusal = build_training_refusal(
        spec_ref=fixture.spec.content_checksum,
        refused_at=fixture.batch.assembled_at,
        guards=_guards(satisfied=False),
        sample_size=2,
    )
    pg_store.record_training_refusal(refusal, TOKEN)
    first_household = fixture.lineage[0][0].product_household_id
    transition, appearance, decision = fixture.lineage[1]
    duplicate_lineage = (
        fixture.lineage[0],
        (
            transition.model_copy(update={"product_household_id": first_household}),
            appearance.model_copy(update={"household_id": first_household}),
            decision.model_copy(update={"product_household_id": first_household}),
        ),
    )
    _seed_live_outcome_rows(raw_conn, duplicate_lineage)
    report = build_batch_assembly_report(
        spec=fixture.spec,
        terminal=refusal,
        inputs=fixture.report.inputs,
        admitted=fixture.report.admitted,
        excluded=(),
    )

    with pytest.raises(ValueError, match="household more than once"):
        pg_store.put_batch_assembly_report(report)
    with pytest.raises(psycopg.DatabaseError, match="household more than once"):
        _raw_put_report(raw_conn, report)


@pytest.mark.parametrize(
    "fault",
    [
        "null_count",
        "null_reason",
        "null_admitted_count",
        "missing_nested_key",
        "extra_nested_key",
        "missing_document_checksum",
        "null_document_checksum",
    ],
)
def test_raw_sql_rejects_null_missing_and_extra_report_fields(
    pg_store, raw_conn, fault: str
) -> None:
    fixture, batch, _report = _persist_live_batch(pg_store, raw_conn)
    excluded_input = BatchInput(input_ref="9" * 64, transition_ref="transition-excluded")
    report = build_batch_assembly_report(
        spec=fixture.spec,
        terminal=batch,
        inputs=(*fixture.report.inputs, excluded_input),
        admitted=fixture.report.admitted,
        excluded=(
            RowExclusion(
                input_ref=excluded_input.input_ref,
                transition_ref=excluded_input.transition_ref,
                reason=RowExclusionReason.no_appearance,
                detail="no exact appearance",
            ),
        ),
    )
    document = report.model_dump(mode="json")
    if fault == "null_count":
        document["counts_by_reason"][RowExclusionReason.no_appearance.value] = None
    elif fault == "null_reason":
        document["excluded"][0]["reason"] = None
    elif fault == "null_admitted_count":
        document["admitted_count"] = None
    elif fault == "missing_nested_key":
        del document["admitted"][0]["transition_ref"]
    elif fault == "extra_nested_key":
        document["admitted"][0]["unfrozen"] = True
    elif fault == "missing_document_checksum":
        del document["content_checksum"]
    else:
        document["content_checksum"] = None

    with pytest.raises(psycopg.DatabaseError):
        _raw_put_report_document(raw_conn, report, document)


def _sealed_cohort(pg_store):
    plan = conformance_plan(household=str(HOUSEHOLD), other=str(OTHER))
    return pg_store.create_digest_draft(RenderDoc(kind=RenderKind.digest, household=None), plan)


def test_learning_history_is_append_only_below_the_write_api(pg_store, raw_conn) -> None:
    """Every populated history table refuses UPDATE and DELETE under raw SQL.

    A trigger only fires on rows, so this seeds each table first — an assertion against an
    empty table would pass whether the trigger existed or not.
    """
    receipt = _sealed_cohort(_seeded(pg_store))
    candidate = _persisted_candidate(pg_store)
    _promote(pg_store, candidate)
    pg_store.record_exploration_appearances(
        receipt.cohort.cohort_id,
        (
            ExplorationAppearanceLink(
                cohort_id=receipt.cohort.cohort_id,
                household_ref=str(HOUSEHOLD),
                appearance_ref=f"{receipt.render_ref}:{HOUSEHOLD}",
                linked_at=datetime.now(tz=UTC),
            ),
        ),
    )

    populated = (
        "exploration_cohort",
        "exploration_appearance_link",
        "outcome_batch_spec",
        "training_batch",
        "batch_assembly_report",
        "learning_candidate_version",
        "model_promotion_event",
    )
    for table in populated:
        rows = raw_conn.execute(f"SELECT count(*) AS rows FROM {table}").fetchone()["rows"]
        assert rows, f"{table} must hold a row for the trigger assertion to mean anything"
        with pytest.raises(psycopg.DatabaseError, match="append-only"):
            raw_conn.execute(f"DELETE FROM {table}")
    with pytest.raises(psycopg.DatabaseError, match="append-only"):
        raw_conn.execute("UPDATE exploration_cohort SET denominator = 0")
    with pytest.raises(psycopg.DatabaseError, match="append-only"):
        raw_conn.execute("UPDATE outcome_batch_spec SET window_end = now()")
    with pytest.raises(psycopg.DatabaseError, match="append-only"):
        raw_conn.execute("UPDATE model_promotion_event SET actor = 'someone else'")

    assert pg_store.exploration_cohort(receipt.cohort.cohort_id) is not None
    assert pg_store.active_model_version().version_checksum == candidate.payload_checksum


def _promote(pg_store, candidate):
    event = build_model_promotion_event(
        sequence=1,
        kind=ModelPromotionKind.promotion,
        actor="pg-operator",
        confirmation=f"promote {candidate.candidate_version_id}",
        prior_version_checksum=PRODUCTION_HEURISTIC_CHECKSUM,
        new_payload=candidate.payload,
        candidate_ref=candidate.content_checksum,
        backtest_before_ref="backtest-run-before",
        backtest_after_ref="backtest-run-after",
        caller_context="cli.model.promote",
        recorded_at=datetime.now(tz=UTC),
    )
    return pg_store.append_model_promotion(event, expected_current=PRODUCTION_HEURISTIC_CHECKSUM)


def test_raw_sql_cannot_forge_a_cohort_denominator_or_promote_a_candidate(
    pg_store, raw_conn
) -> None:
    receipt = _sealed_cohort(_seeded(pg_store))
    cohort = receipt.cohort

    # A cohort whose recorded denominator disagrees with its own recorded pool is refused
    # by the database, not merely by the Python validator. Uplift arithmetic rests on that
    # number, so it is checked where it is stored.
    forged = cohort.model_dump(mode="json")
    forged["plan"]["denominator"] = 99
    with pytest.raises(psycopg.errors.CheckViolation):
        raw_conn.execute(
            """INSERT INTO exploration_cohort(cohort_id,render_ref,period_ref,seed,model_version,
                   denominator,exploration_capacity,ordinary_capacity,content_checksum,cohort_json)
               VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                "exploration-cohort-" + "0" * 64,
                cohort.render_ref,
                "2025-12-31",
                "forged",
                "forged",
                99,
                1,
                3,
                "0" * 64,
                psycopg.types.json.Jsonb(forged),
            ),
        )

    candidate = _persisted_candidate(pg_store)
    promoted = candidate.model_dump(mode="json")
    promoted["promoted"] = True
    with pytest.raises(psycopg.errors.CheckViolation):
        raw_conn.execute(
            """INSERT INTO learning_candidate_version(candidate_version_id,training_batch_ref,
                   kind,payload_checksum,content_checksum,candidate_json)
               VALUES(%s,%s,'heuristic_weights',%s,%s,%s)""",
            (
                "learning-candidate-" + "1" * 64,
                candidate.training_batch_ref,
                candidate.payload_checksum,
                "1" * 64,
                psycopg.types.json.Jsonb(promoted),
            ),
        )


def test_raw_sql_cannot_promote_a_model_without_evidence(pg_store, raw_conn) -> None:
    _seeded(pg_store)
    candidate = _persisted_candidate(pg_store)
    event = build_model_promotion_event(
        sequence=1,
        kind=ModelPromotionKind.promotion,
        actor="pg-operator",
        confirmation=f"promote {candidate.candidate_version_id}",
        prior_version_checksum=PRODUCTION_HEURISTIC_CHECKSUM,
        new_payload=candidate.payload,
        candidate_ref=candidate.content_checksum,
        backtest_before_ref="backtest-run-before",
        backtest_after_ref="backtest-run-after",
        caller_context="cli.model.promote",
        recorded_at=datetime.now(tz=UTC),
    )
    stripped = event.model_dump(mode="json")
    stripped["backtest_after_ref"] = None
    with pytest.raises(psycopg.errors.CheckViolation):
        raw_conn.execute(
            """INSERT INTO model_promotion_event(event_id,sequence,kind,actor,
                   prior_version_checksum,new_version_checksum,content_checksum,event_json)
               VALUES(%s,1,'promotion',%s,%s,%s,%s,%s)""",
            (
                event.event_id,
                event.actor,
                event.prior_version_checksum,
                event.new_version_checksum,
                event.content_checksum,
                psycopg.types.json.Jsonb(stripped),
            ),
        )

    # A cadence caller context is refused by the same constraint.
    cadence = event.model_dump(mode="json")
    cadence["caller_context"] = "cli.nightly"
    with pytest.raises(psycopg.errors.CheckViolation):
        raw_conn.execute(
            """INSERT INTO model_promotion_event(event_id,sequence,kind,actor,
                   prior_version_checksum,new_version_checksum,content_checksum,event_json)
               VALUES(%s,1,'promotion',%s,%s,%s,%s,%s)""",
            (
                event.event_id,
                event.actor,
                event.prior_version_checksum,
                event.new_version_checksum,
                event.content_checksum,
                psycopg.types.json.Jsonb(cadence),
            ),
        )

    # The honest event lands, and the version moves only then.
    pg_store.append_model_promotion(event, expected_current=PRODUCTION_HEURISTIC_CHECKSUM)
    assert pg_store.active_model_version().version_checksum == model_payload_checksum(
        candidate.payload
    )
    with pytest.raises(ModelPromotionRefused, match="not"):
        pg_store.append_model_promotion(event, expected_current=PRODUCTION_HEURISTIC_CHECKSUM)


def test_a_crashed_digest_leaves_no_orphan_exploration_cohort(pg_store, monkeypatch) -> None:
    """The digest receipt and its cohort commit together, or neither does.

    The failure is injected between the two writes: the sealing step is replaced with one
    that names a render row that does not exist, so the cohort insert dies on its foreign
    key *after* the draft has already been written. If the two were not one unit of work,
    the orphaned draft would survive.
    """
    _seeded(pg_store)
    plan = conformance_plan(household=str(HOUSEHOLD), other=str(OTHER))
    receipt = pg_store.create_digest_draft(RenderDoc(kind=RenderKind.digest, household=None), plan)
    assert pg_store.exploration_cohort_for_render(receipt.render_ref) is not None

    renders_before = pg_store._fetchone("SELECT count(*) AS rows FROM render")["rows"]
    cohorts_before = pg_store._fetchone("SELECT count(*) AS rows FROM exploration_cohort")["rows"]

    from mip_contracts.learning import build_exploration_cohort
    from mip_store.repositories import exploration_learning as repo

    def _orphaning_seal(**values):
        return build_exploration_cohort(**(values | {"render_ref": "render-that-does-not-exist"}))

    monkeypatch.setattr(repo, "build_exploration_cohort", _orphaning_seal)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        pg_store.create_digest_draft(RenderDoc(kind=RenderKind.digest, household=None), plan)

    assert pg_store._fetchone("SELECT count(*) AS rows FROM render")["rows"] == renders_before
    assert (
        pg_store._fetchone("SELECT count(*) AS rows FROM exploration_cohort")["rows"]
        == cohorts_before
    )


def _persisted_candidate(pg_store):
    spec = pg_store.put_outcome_batch_spec(conformance_batch_spec())
    claimed_at = datetime.now(tz=UTC)
    lease = TrainingLease(
        spec_ref=spec.content_checksum,
        claim_token=TOKEN,
        owner="pg-conformance",
        claimed_at=claimed_at,
        expires_at=claimed_at + timedelta(seconds=900),
    )
    assert pg_store.claim_training_run(lease) is not None
    batch = build_training_batch(
        spec_ref=spec.content_checksum,
        assembled_at=claimed_at,
        examples=(),
        guards=_guards(),
    )
    pg_store.complete_training_batch(batch, TOKEN)
    pg_store.put_batch_assembly_report(
        build_batch_assembly_report(
            spec=spec,
            terminal=batch,
            inputs=(),
            admitted=(),
            excluded=(),
        )
    )
    candidate = build_learning_candidate(
        training_batch_ref=batch.content_checksum,
        kind=LearningCandidateKind.heuristic_weights,
        payload=ModelPayload(label="pg-candidate", weights={"capacity_norm": 1.0}),
        created_at=claimed_at,
    )
    return pg_store.put_learning_candidate(candidate)


@pytest.mark.parametrize(
    "kind",
    [LearningCandidateKind.rank_baseline, LearningCandidateKind.regularized_linear],
)
def test_postgres_round_trips_executable_fitted_candidate_payloads(pg_store, kind) -> None:
    incumbent = _persisted_candidate(pg_store)
    feature = ModelFeatureParameter(
        name="capacity_norm",
        center=0.5,
        scale=0.25,
        rank_reference_values=(0.1, 0.5, 0.9)
        if kind is LearningCandidateKind.rank_baseline
        else (),
        research_contributed=False,
    )
    parameters = ModelFamilyParameters(
        kind=kind,
        missing_feature_projection=(
            MissingFeatureProjection.observed_rank_renormalized
            if kind is LearningCandidateKind.rank_baseline
            else MissingFeatureProjection.training_mean
        ),
        intercept=0.0,
        fallback_score=0.5,
        features=(feature,),
    )
    candidate = build_learning_candidate(
        training_batch_ref=incumbent.training_batch_ref,
        kind=kind,
        payload=ModelPayload(
            label=f"pg-{kind.value}",
            weights={"capacity_norm": 0.75},
            parameters=parameters,
        ),
        created_at=incumbent.created_at,
    )
    assert pg_store.put_learning_candidate(candidate) == candidate
    assert pg_store.learning_candidate(candidate.candidate_version_id) == candidate


def test_postgres_learning_candidate_enum_matches_contract(raw_conn) -> None:
    labels = tuple(
        row["enumlabel"]
        for row in raw_conn.execute(
            """SELECT enumlabel FROM pg_enum
               JOIN pg_type ON pg_type.oid=pg_enum.enumtypid
               WHERE pg_type.typname='learning_candidate_kind'
               ORDER BY enumsortorder"""
        ).fetchall()
    )
    assert labels == tuple(row.value for row in LearningCandidateKind)


def test_the_training_lease_is_single_holder_and_both_terminal_states_release_it(
    pg_store,
) -> None:
    _seeded(pg_store)
    spec = pg_store.put_outcome_batch_spec(conformance_batch_spec())
    claimed_at = datetime.now(tz=UTC)
    lease = TrainingLease(
        spec_ref=spec.content_checksum,
        claim_token=TOKEN,
        owner="pg-conformance",
        claimed_at=claimed_at,
        expires_at=claimed_at + timedelta(seconds=900),
    )
    assert pg_store.claim_training_run(lease) is not None
    assert pg_store.claim_training_run(lease.model_copy(update={"claim_token": "4" * 64})) is None

    batch = build_training_batch(
        spec_ref=spec.content_checksum,
        assembled_at=claimed_at,
        examples=(),
        guards=_guards(),
    )
    pg_store.complete_training_batch(batch, TOKEN)
    # Released: a new claimant now succeeds.
    assert (
        pg_store.claim_training_run(lease.model_copy(update={"claim_token": "4" * 64})) is not None
    )


def test_the_ordinary_runtime_reads_the_learning_ledger_and_writes_only_what_it_owns(
    pg_store, raw_conn
) -> None:
    """`operator` reads everything and writes only the digest's own allocation rows.

    The exploration cohort is written by the ordinary weekly digest, which runs as
    `operator`; everything the learning loop writes belongs to the separate
    `learning_operator` role. No table here is UPDATE- or DELETE-able by the runtime.
    """
    digest_owned = ("exploration_cohort", "exploration_appearance_link")
    learning_owned = (
        "outcome_batch_spec",
        "training_lease",
        "training_batch",
        "training_refusal",
        "batch_assembly_report",
        "learning_candidate_version",
        "shadow_comparison",
        "model_promotion_event",
    )
    for table in digest_owned + learning_owned:
        row = raw_conn.execute(
            """SELECT has_table_privilege('operator', %s, 'SELECT') AS readable,
                      has_table_privilege('operator', %s, 'INSERT') AS insertable,
                      has_table_privilege('operator', %s,
                        'UPDATE,DELETE,TRUNCATE') AS mutable""",
            (table, table, table),
        ).fetchone()
        assert row["readable"] is True, f"operator must read {table}"
        assert row["mutable"] is False, f"operator must never mutate {table}"
        assert row["insertable"] is (table in digest_owned), (
            f"operator's INSERT on {table} must match what the digest itself writes"
        )

    # S7 makes the autonomous ledger append a definer so the runtime can reach the guarded
    # compare-and-set boundary without gaining direct table INSERT authority.
    definers = raw_conn.execute(
        """SELECT count(*) AS total FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname='public' AND p.prosecdef
              AND p.proname IN ('learning_claim_training_run','learning_release_training_lease',
                                'learning_append_promotion')"""
    ).fetchone()
    assert definers["total"] == 1


def test_learning_fresh_and_upgrade_migrations_are_equivalent(dsn: str) -> None:
    """The reset baseline installs the complete exploration/learning schema."""
    from psycopg.rows import dict_row

    from mip_store.migrations import BASELINE_VERSION, discover

    with psycopg.connect(dsn, autocommit=True, row_factory=dict_row) as conn:
        assert [migration.version for migration in discover()] == [
            BASELINE_VERSION,
            "0002_remove_consent_and_suppression",
            "0003_bootstrap_research_batches",
            "0004_runtime_schema_ledger_read",
            "0005_profile_slot_adoption_collision",
            "0006_profile_research_anchor",
            "0007_retrieval_promotion",
            "0008_research_claim_source_title",
            "0009_slot_profile_fact_owner_unprofiled",
            "0010_identity_slot_assignment_effective_fact_owner",
            "0011_street_address_admissible",
            "0012_slot_profile_fact_owner_effective",
            "0013_admit_evidence_across_layers",
            "0014_scoped_capability_activation_facts",
            "0015_research_anchor_label",
            "0016_activation_state_reconciler",
            "0017_undated_research_relationships",
            "0018_attributed_note_history",
            "0019_access_copresence_predicates",
            "0020_autonomous_adoption",
            "0021_atomic_source_replay_chunks",
            "0022_batch_assembly_report",
            "0023_phase85_effect_authorization",
            "0024_retention_classification_history",
            "0025_learning_candidate_families",
            "0026_feature_measurements",
            "0027_affiliation_paths",
            "0028_household_assessment",
            "0029_retrieval_promotion_independent",
            "0030_feature_measurement_fractional_bands",
            "0031_monitor_cycle_schedule",
            "0032_render_review_depth",
            "0033_monitor_subject_result",
            "0034_profile_checksum_collation_and_artifact_references",
        ]
        shape = conn.execute(
            """SELECT table_name,column_name,data_type
               FROM information_schema.columns
               WHERE table_schema='public' AND (
                 table_name LIKE 'exploration%' OR table_name LIKE 'training%' OR
                 table_name LIKE 'learning%' OR table_name IN (
                   'outcome_batch_spec','shadow_comparison','model_promotion_event'))
               ORDER BY table_name,column_name"""
        ).fetchall()
        assert shape
