"""Every invariant, provoked with raw SQL that goes *around* the write API.

The write APIs raise typed errors — that is what ``test_store_conformance`` proves. This
module proves the other half of Architecture B.2's "every invariant exists twice": with the
API bypassed entirely, migration 0001 still refuses, and ``mip_store.errors.translate``
turns the refusal back into the same :class:`~mip_contracts.errors.InvariantViolation`
subclass a legitimate caller would have seen.

Tech §2 is explicit about why this matters: the rules are "enforced by CHECK constraint,
not by convention". A rule that only lives in Python is a convention with extra steps —
one psql session, one ad-hoc script, one future component that forgot, and it is gone.
"""

from __future__ import annotations

from datetime import UTC, datetime

import psycopg
import pytest

from mip_contracts.config import AppConfig
from mip_contracts.enums import EvaluationStageState, RenderKind, RenderStatus
from mip_contracts.errors import (
    AppearanceImmutable,
    CacheKeyConflict,
    EvaluationInvariantViolation,
    IllegalRenderTransition,
    InvariantViolation,
    MissingResearchProvenance,
    MonotonicSlotViolation,
    ResearchAbsentForbidden,
    SupersessionRequired,
)
from mip_contracts.evaluation import (
    EvaluationExperiment,
    EvaluationJobEvent,
    EvaluationRequest,
    EvaluationStageEvent,
    SeedIdentity,
    unknown_evaluation_assertions,
)
from mip_contracts.ids import (
    EvaluationJobEventId,
    EvaluationStageEventId,
    ExperimentId,
    HouseholdId,
)
from mip_contracts.render import ALERT_BANNER, RenderDoc, RenderLine, RenderSection
from mip_contracts.slot_semantics import ClaimRemapRecord, RemapBasis
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.store import ALERT_CODE_GATE_ACTOR
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS
from mip_orchestrator.evaluation import EvaluationApplicationService
from mip_store import translate
from mip_workbench.commands import WorkbenchCommands

HH = HouseholdId("hh-bypass")


@pytest.fixture()
def household(pg_store) -> HouseholdId:
    pg_store.create_household(HH, "Bypass Household")
    return HH


@pytest.fixture()
def evaluation(pg_store):
    commands = WorkbenchCommands(store=pg_store)
    subject = commands.create_subject("Phase 6 bypass")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    service = EvaluationApplicationService(store=pg_store, config=AppConfig(), code_version="test")
    request = EvaluationRequest(seed_revision_id=revision.revision_id, profile="low")
    run_id = service.queue(request, service.preflight(request).fingerprint)
    detail = pg_store.run_detail(run_id)
    assert detail is not None and detail.job is not None
    return commands, subject, run_id, detail.job


def _provoke(conn, sql: str, params: tuple = ()) -> InvariantViolation:
    """Run SQL that the schema must refuse, and return the translated invariant."""
    with pytest.raises(psycopg.Error) as caught:
        with conn.transaction():
            conn.execute(sql, params)
    translated = translate(caught.value)
    assert translated is not None, (
        f"the database refused, but {caught.value.diag.sqlstate!r} does not map to a typed "
        "invariant — add it to mip_store.errors so callers see the rule, not the SQLSTATE"
    )
    return translated


def test_phase6_raw_sql_bypass_cannot_break_relationship_lifecycle_or_telemetry_invariants(
    raw_conn, pg_store, evaluation
) -> None:
    commands, _subject, run_id, job = evaluation
    other = commands.create_subject("Other subject")
    experiment = EvaluationExperiment(
        experiment_id=ExperimentId("cross-subject-experiment"),
        subject_id=other.subject_id,
        title="must not attach",
    )
    pg_store.create_experiment(experiment)
    assert isinstance(
        _provoke(
            raw_conn,
            "UPDATE evaluation_run SET experiment_id=%s WHERE run_id=%s",
            (experiment.experiment_id, run_id),
        ),
        EvaluationInvariantViolation,
    )

    now = datetime.now(tz=UTC)
    pg_store.record_evaluation_stage(
        EvaluationStageEvent(
            event_id=EvaluationStageEventId("one-terminal"),
            run_id=run_id,
            stage="contract",
            attempt=1,
            state=EvaluationStageState.completed,
            completed_at=now,
        )
    )
    assert isinstance(
        _provoke(
            raw_conn,
            """INSERT INTO evaluation_stage_event
               (event_id,run_id,stage,attempt,state,cache_outcome,completed_at)
               VALUES ('second-terminal',%s,'contract',1,'failed','unavailable',%s)""",
            (run_id, now),
        ),
        EvaluationInvariantViolation,
    )
    assert isinstance(
        _provoke(
            raw_conn,
            """INSERT INTO evaluation_provider_call
               (call_id,run_id,stage,attempt,task,outcome,cost,completed_at)
               VALUES ('negative-call',%s,'contract',1,'research_r2','failed',-1,%s)""",
            (run_id, now),
        ),
        EvaluationInvariantViolation,
    )
    assert isinstance(
        _provoke(
            raw_conn,
            """INSERT INTO evaluation_feedback
               (feedback_id,scope,label,rubric_version,run_id,actor)
               VALUES ('bad-feedback','comparison','preferred','phase6-v1',%s,'operator')""",
            (run_id,),
        ),
        EvaluationInvariantViolation,
    )
    event = EvaluationJobEvent(
        event_id=EvaluationJobEventId("immutable-job-event"),
        job_id=job.job_id,
        run_id=run_id,
        state=job.state,
        at=now,
    )
    pg_store.record_evaluation_job_event(event)
    assert isinstance(
        _provoke(
            raw_conn,
            "UPDATE evaluation_job_event SET detail='{}'::jsonb WHERE event_id=%s",
            (event.event_id,),
        ),
        EvaluationInvariantViolation,
    )


# --------------------------------------------------------------------------------------
# fact
# --------------------------------------------------------------------------------------


def test_retired_dnt_member_is_readable_and_insertable(raw_conn, household) -> None:
    raw_conn.execute(
        """
        INSERT INTO fact (fact_id, household_id, category, sensitivity, source_kind,
                          source_date, created_by)
        VALUES ('fact-dnt', %s, 'life_event', 'dnt', 'watch', DATE '2026-01-01', 'raw-sql')
        """,
        (household,),
    )
    row = raw_conn.execute("SELECT sensitivity FROM fact WHERE fact_id='fact-dnt'").fetchone()
    assert row["sensitivity"] == "dnt"


def test_contact_evidence_requires_typed_detail_even_via_raw_sql(raw_conn, household) -> None:
    def insert_sql(detail: str) -> str:
        return f"""
            INSERT INTO research_evidence_record(
                record_id, household_id, category, run_id, claim_id, record_kind,
                temporal_status, subject_attribution, recorded_at, record_subtype, document
            ) VALUES (
                'evidence-' || repeat('a', 64), %s, 'contact', 'run-contact', 'claim-contact',
                'assertion', 'undated', 'household', now(),
                {"'contact_point'" if detail else "NULL"},
                jsonb_build_object(
                    'record_id', 'evidence-' || repeat('a', 64), 'household_id', %s::text,
                    'category', 'contact', 'run_id', 'run-contact', 'claim_id', 'claim-contact',
                    'record_kind', 'assertion', 'temporal_status', 'undated',
                    'subject_attribution', 'household', 'scoring_eligibility', 'non_scoring',
                    'resolution_state', 'unresolved'{detail}
                )
            )
        """

    with pytest.raises(psycopg.errors.CheckViolation) as caught:
        with raw_conn.transaction():
            raw_conn.execute(insert_sql(""), (household, household))
    assert caught.value.diag.constraint_name == "research_evidence_contact_is_typed"

    detail = (
        ", 'detail', jsonb_build_object('subtype', 'contact_point', 'kind', 'phone', "
        "'value', '202-555-0142', 'value_norm', '+12025550142')"
    )
    raw_conn.execute(insert_sql(detail), (household, household))
    assert (
        raw_conn.execute(
            "SELECT category::text FROM research_evidence_record WHERE claim_id='claim-contact'"
        ).fetchone()["category"]
        == "contact"
    )


def test_contact_claim_payload_is_typed_even_via_raw_sql(raw_conn, pg_store) -> None:
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    pg_store.persist(run)
    statement = """
        INSERT INTO research_claim(
            claim_id, run_id, category, state, claim, source_url, source_date,
            date_status, confidence, contact
        ) VALUES (
            %s, %s, 'contact', 'CONFIRMED', 'The firm lists an office line.',
            'https://example.org/contact', '2026-08-01', 'dated', 'high', %s
        )
    """
    with pytest.raises(psycopg.errors.CheckViolation) as caught:
        with raw_conn.transaction():
            raw_conn.execute(statement, ("claim-contact-null", run.run_id, None))
    assert caught.value.diag.constraint_name == "research_claim_contact_matches_category"

    raw_conn.execute(
        statement,
        (
            "claim-contact-typed",
            run.run_id,
            '{"kind":"phone","value":"202-555-0142","label":"office"}',
        ),
    )
    assert (
        raw_conn.execute(
            "SELECT contact->>'kind' AS kind FROM research_claim "
            "WHERE claim_id='claim-contact-typed'"
        ).fetchone()["kind"]
        == "phone"
    )


def test_llm_research_without_provenance_is_rejected_by_the_database(raw_conn, household) -> None:
    """Tech §2 CHECK: ``source_kind='llm_research'`` requires ``research_run_id`` AND
    ``source_url`` (FR7). Provenance on a research-derived fact is structural."""
    error = _provoke(
        raw_conn,
        """
        INSERT INTO fact (fact_id, household_id, category, source_kind, source_date,
                          created_by)
        VALUES ('fact-noprov', %s, 'capacity_band', 'llm_research', DATE '2026-01-01',
                'raw-sql')
        """,
        (household,),
    )
    assert isinstance(error, MissingResearchProvenance)


def test_a_fact_cannot_be_overwritten_by_the_database(raw_conn, pg_store, household) -> None:
    """Facts accrete (Tech §2). An UPDATE that changes a value is an overwrite, and an
    overwrite is how the supersession history — and with it point-in-time reconstruction
    (Tech §7) — quietly dies."""
    from mip_contracts.domain import NewFact
    from mip_contracts.enums import SourceKind

    fact_id = pg_store.append(
        NewFact(
            household_id=household,
            category="capacity_band",
            body={"band": 2},
            source_kind=SourceKind.operator_seed,
            source_date=datetime(2026, 1, 1, tzinfo=UTC).date(),
            created_by="operator",
        )
    )
    error = _provoke(
        raw_conn,
        "UPDATE fact SET body = '{\"band\": 9}'::jsonb WHERE fact_id = %s",
        (fact_id,),
    )
    assert isinstance(error, SupersessionRequired)


def test_an_undated_fact_is_capped_even_when_inserted_by_raw_sql(raw_conn, household) -> None:
    """F3.18 lives in a trigger, not only in the write API: an undated source is admitted
    at capped confidence however the row arrives."""
    raw_conn.execute(
        """
        INSERT INTO fact (fact_id, household_id, category, source_kind, source_date,
                          date_status, confidence, created_by)
        VALUES ('fact-undated', %s, 'recent_life_milestone', 'enrichment', NULL, 'undated',
                0.95, 'raw-sql')
        """,
        (household,),
    )
    row = raw_conn.execute("SELECT confidence FROM fact WHERE fact_id = 'fact-undated'").fetchone()
    assert float(row["confidence"]) <= 0.5


def test_undated_confidence_uses_the_proposition_class(raw_conn, household) -> None:
    raw_conn.execute(
        """
        INSERT INTO fact (fact_id, household_id, category, source_kind, source_date,
                          date_status, confidence, created_by)
        VALUES
            ('fact-education', %s, 'education', 'enrichment', NULL, 'undated', 0.95, 'raw-sql'),
            ('fact-liquidity', %s, 'liquidity_event', 'enrichment', NULL, 'undated', 0.95, 'raw-sql')
        """,
        (household, household),
    )
    rows = raw_conn.execute(
        "SELECT fact_id, confidence FROM fact WHERE fact_id LIKE 'fact-%' ORDER BY fact_id"
    ).fetchall()
    caps = {row["fact_id"]: float(row["confidence"]) for row in rows}
    assert caps["fact-education"] == 0.85
    assert caps["fact-liquidity"] == 0.50


def test_claim_remap_rows_refuse_raw_sql_update_and_delete(raw_conn, pg_store, household) -> None:
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
        update={"household_id": household, "cache_key": "remap-append-only-bypass"}
    )
    pg_store.persist(run)
    claim = run.claims[0]
    record = ClaimRemapRecord(
        run_id=run.run_id,
        claim_id=claim.claim_id,
        from_disposition="category_ambiguous_without_slot",
        to_slot=claim.slot,
        basis=RemapBasis.operator_remap,
        rule_version="e27-bypass-v1",
        recorded_by="raw-sql-conformance",
        recorded_at=datetime(2026, 9, 8, 12, tzinfo=UTC),
    )
    pg_store.append_claim_remap_record(record)

    for statement in (
        "UPDATE claim_remap_record SET decision_ref='mutated' WHERE remap_id=%s",
        "DELETE FROM claim_remap_record WHERE remap_id=%s",
    ):
        with pytest.raises(psycopg.Error) as caught:
            with raw_conn.transaction():
                raw_conn.execute(statement, (record.remap_id,))
        assert caught.value.sqlstate == "MI284"

    row = raw_conn.execute(
        "SELECT decision_ref FROM claim_remap_record WHERE remap_id=%s",
        (record.remap_id,),
    ).fetchone()
    assert row == {"decision_ref": None}


def test_valid_from_follows_the_source_date_even_by_raw_sql(raw_conn, household) -> None:
    """The source's publication date governs, never the fetch date (F3.18)."""
    raw_conn.execute(
        """
        INSERT INTO fact (fact_id, household_id, category, source_kind, source_date,
                          created_by)
        VALUES ('fact-dated', %s, 'liquidity_event', 'enrichment', DATE '2019-05-04',
                'raw-sql')
        """,
        (household,),
    )
    row = raw_conn.execute("SELECT valid_from FROM fact WHERE fact_id = 'fact-dated'").fetchone()
    assert row["valid_from"].date() == datetime(2019, 5, 4, tzinfo=UTC).date()


# --------------------------------------------------------------------------------------
# slot
# --------------------------------------------------------------------------------------


def test_research_absent_is_unrepresentable_in_the_database(raw_conn, household) -> None:
    """FR8 / Core rail 1. Tech §9 calls this out by name: "Unrepresentable, not merely
    forbidden" — so it is a CHECK constraint, and the CHECK is the enforcement."""
    error = _provoke(
        raw_conn,
        "UPDATE slot SET state = 'ABSENT', resolved_by = 'research' "
        "WHERE household_id = %s AND slot_name = 'capacity_band'",
        (household,),
    )
    assert isinstance(error, ResearchAbsentForbidden)


def test_a_slot_cannot_be_born_resolved(raw_conn, household) -> None:
    """UNKNOWN is the default at creation, never implicit zero — column default *and*
    insert trigger (Tech §2, F2.6)."""
    error = _provoke(
        raw_conn,
        """
        INSERT INTO slot (household_id, person_id, slot_name, family, state)
        SELECT %s, person_id, 'invented_slot', 'capacity', 'CONFIRMED'
          FROM person WHERE household_id=%s ORDER BY created_at, person_id LIMIT 1
        """,
        (household, household),
    )
    assert isinstance(error, MonotonicSlotViolation)


def test_a_slot_created_by_raw_sql_still_defaults_to_unknown(raw_conn, household) -> None:
    raw_conn.execute(
        """INSERT INTO slot (household_id, person_id, slot_name, family)
           SELECT %s, person_id, 'invented', 'capacity'
             FROM person WHERE household_id=%s ORDER BY created_at, person_id LIMIT 1""",
        (household, household),
    )
    row = raw_conn.execute(
        "SELECT state, resolved_by, research_contributed FROM slot "
        "WHERE household_id = %s AND slot_name = 'invented'",
        (household,),
    ).fetchone()
    assert row["state"] == "UNKNOWN"
    assert row["resolved_by"] is None
    assert row["research_contributed"] is False


def test_slot_transitions_are_monotone_in_the_database(raw_conn, household) -> None:
    raw_conn.execute(
        "UPDATE slot SET state = 'CONFIRMED', resolved_by = 'deterministic' "
        "WHERE household_id = %s AND slot_name = 'capacity_band'",
        (household,),
    )
    error = _provoke(
        raw_conn,
        "UPDATE slot SET state = 'CONTRADICTED' "
        "WHERE household_id = %s AND slot_name = 'capacity_band'",
        (household,),
    )
    assert isinstance(error, MonotonicSlotViolation)


def test_research_contributed_cannot_be_unset_in_the_database(raw_conn, household) -> None:
    """Sticky TRUE in any order (Tech §2). The research-free backtest variant excludes on
    this flag, so clearing it is how research leaks into the one claim §7 promises is
    leakage-clean."""
    raw_conn.execute(
        "UPDATE slot SET state = 'CONFIRMED', resolved_by = 'research' "
        "WHERE household_id = %s AND slot_name = 'capacity_band'",
        (household,),
    )
    error = _provoke(
        raw_conn,
        "UPDATE slot SET research_contributed = FALSE "
        "WHERE household_id = %s AND slot_name = 'capacity_band'",
        (household,),
    )
    assert isinstance(error, MonotonicSlotViolation)


def test_raw_research_resolution_sets_the_sticky_flag(raw_conn, household) -> None:
    raw_conn.execute(
        "UPDATE slot SET state = 'CONFIRMED', resolved_by = 'research' "
        "WHERE household_id = %s AND slot_name = 'capacity_band'",
        (household,),
    )
    row = raw_conn.execute(
        "SELECT research_contributed FROM slot "
        "WHERE household_id = %s AND slot_name = 'capacity_band'",
        (household,),
    ).fetchone()
    assert row["research_contributed"] is True


# --------------------------------------------------------------------------------------
# render
# --------------------------------------------------------------------------------------


def test_illegal_render_transitions_are_rejected_by_the_database(
    raw_conn, pg_store, household
) -> None:
    """Nothing ships from ``draft``; nothing surfaces without ``review_passed`` (Tech §6).
    The state machine is a trigger, so a delivery script cannot skip the gate."""
    render_id = pg_store.create_draft(RenderDoc(kind=RenderKind.dossier, household=household))
    error = _provoke(
        raw_conn,
        "UPDATE render SET status = 'delivered' WHERE render_id = %s",
        (render_id,),
    )
    assert isinstance(error, IllegalRenderTransition)
    assert pg_store.render_status(render_id) is RenderStatus.draft


def test_the_alert_code_gate_path_is_the_only_alert_bypass_and_is_audited(
    raw_conn, pg_store
) -> None:
    """Raw SQL cannot skip from an alert draft to delivery; the API admits only the
    explicit code-gate transition and the normal delivery leg remains intact."""
    render_id = pg_store.create_draft(
        RenderDoc(
            kind=RenderKind.alert,
            title=ALERT_BANNER,
            sections=[
                RenderSection(
                    name="incident",
                    rows=[
                        RenderLine(
                            slot="incident",
                            state_glyph="!",
                            text="Public incident matches two independent anchors.",
                            source_url="https://news.example.test/incident",
                            source_date="2026-07-31",
                        )
                    ],
                )
            ],
        )
    )
    error = _provoke(
        raw_conn,
        "UPDATE render SET status = 'delivered' WHERE render_id = %s",
        (render_id,),
    )
    assert isinstance(error, IllegalRenderTransition)
    pg_store.transition(
        render_id,
        RenderStatus.review_passed,
        by=ALERT_CODE_GATE_ACTOR,
        code_gate_passed=True,
    )
    pg_store.transition(render_id, RenderStatus.delivered, by="delivery")
    assert pg_store.render_status(render_id) is RenderStatus.delivered
    assert any(row.object_id == render_id for row in pg_store.audit_for("render", render_id))


# --------------------------------------------------------------------------------------
# research_run + appearances
# --------------------------------------------------------------------------------------


def test_cache_key_uniqueness_is_a_database_constraint(raw_conn, pg_store) -> None:
    """F3.15: the same input inside the window returns the cached row rather than
    re-rolling a paid run."""
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    pg_store.persist(run)
    error = _provoke(
        raw_conn,
        """
        INSERT INTO research_run (run_id, household_id, call_site, prompt_version,
                                  identity_status, outcome, cache_key)
        VALUES ('run-raw-clash', %s, 'R2', '12-v1', 'CONFIRMED', 'completed', %s)
        """,
        (run.household_id, run.cache_key),
    )
    assert isinstance(error, CacheKeyConflict)


def test_claim_remap_record_cannot_cross_run_ownership(raw_conn, pg_store) -> None:
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    pg_store.persist(run)
    raw_conn.execute(
        """
        INSERT INTO research_run(run_id, household_id, call_site, prompt_version,
                                 identity_status, outcome, cache_key)
        VALUES ('run-remap-other', %s, 'R2', '12-v2.8', 'CONFIRMED', 'completed',
                'remap-other-cache')
        """,
        (run.household_id,),
    )
    claim_id = run.claims[0].claim_id
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as caught:
        with raw_conn.transaction():
            raw_conn.execute(
                """
                INSERT INTO claim_remap_record(
                    remap_id, run_id, claim_id, from_disposition, to_slot, basis,
                    rule_id, rule_version, recorded_by
                ) VALUES (
                    'remap-aaaaaaaaaaaaaaaaaaaaaaaa', 'run-remap-other', %s,
                    'category_ambiguous_without_slot', 'relocation_signal',
                    'semantic_rule', 'e27-relocation', 'e27-v1', 'mapper'
                )
                """,
                (claim_id,),
            )
    assert caught.value.diag.constraint_name == "claim_remap_claim_run_fk"


def test_appearances_are_append_only_in_the_database(raw_conn, pg_store, household) -> None:
    """FR5: the attribution record is timestamps, not advocacy. Both the duplicate insert
    and the in-place edit are refused."""
    render_id = pg_store.create_draft(RenderDoc(kind=RenderKind.digest))
    at = datetime.now(tz=UTC)
    pg_store.record_appearance(household, render_id, at)

    duplicate = _provoke(
        raw_conn,
        "INSERT INTO outcome_appearance (household_id, render_id, appeared_at) VALUES (%s,%s,%s)",
        (household, render_id, at),
    )
    assert isinstance(duplicate, AppearanceImmutable)

    edited = _provoke(
        raw_conn,
        "UPDATE outcome_appearance SET appeared_at = now() WHERE household_id = %s",
        (household,),
    )
    assert isinstance(edited, AppearanceImmutable)


# --------------------------------------------------------------------------------------
# audit
# --------------------------------------------------------------------------------------


def test_raw_sql_writes_are_audited_too(raw_conn, household) -> None:
    """F9.9: every folio write lands an ``audit`` row. The trigger is what makes that true
    of a psql session, and the row names ``current_user`` when nobody set ``mip.actor``."""
    raw_conn.execute(
        """
        INSERT INTO fact (fact_id, household_id, category, source_kind, source_date,
                          created_by)
        VALUES ('fact-audited', %s, 'capacity_band', 'enrichment', DATE '2026-01-01',
                'raw-sql')
        """,
        (household,),
    )
    rows = raw_conn.execute(
        "SELECT actor, action FROM audit WHERE object_kind = 'fact' AND object_id = %s",
        ("fact-audited",),
    ).fetchall()
    assert [row["action"] for row in rows] == ["insert"]
    assert rows[0]["actor"]
