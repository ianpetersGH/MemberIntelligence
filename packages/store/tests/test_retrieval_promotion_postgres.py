"""Postgres rails for migration 0007 and retrieval promotion (#525 S3.2)."""

from __future__ import annotations

from datetime import UTC, datetime

import psycopg
import pytest
from psycopg.rows import dict_row

from mip_contracts.domain import Person
from mip_contracts.enums import (
    CallSite,
    IdentityStatus,
    PersonKind,
    RunOutcome,
)
from mip_contracts.ids import HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.research import ResearchRunRecord
from mip_contracts.retrieval_promotion import RetrievalPromotion
from mip_store.postgres import PostgresStore

NOW = datetime(2026, 9, 3, 12, tzinfo=UTC)
HH = HouseholdId("hh-retrieval-promotion-pg")
PERSON = PersonId("person-retrieval-promotion-pg")
PROFILE = ProfileId("profile-retrieval-promotion-pg")


def _setup_profile(store: PostgresStore) -> PersonProfile:
    store.create_household(
        HH,
        "Retrieval Promotion Postgres Test",
        people=[
            Person(
                person_id=PERSON,
                household_id=HH,
                full_name="Riley Retrieval",
                kind=PersonKind.candidate,
            )
        ],
    )
    return store.instantiate_profile(
        PersonProfile(
            profile_id=PROFILE,
            household_id=HH,
            person_id=PERSON,
            display_name="Riley Retrieval",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="test:retrieval-promotion",
            instantiated_at=NOW,
        )
    )


def _promotion() -> RetrievalPromotion:
    return RetrievalPromotion(
        retrieval_batch_id="retrieval-batch-pg-525",
        retrieval_call_ids=("retrieval-call-1", "retrieval-call-2"),
        household_id=HH,
        person_id=PERSON,
        profile_id=PROFILE,
        disposition="anchored",
        anchor_ids=("anchor-000000000000000000000525",),
        promoted_at=NOW,
    )


def test_retrieval_call_site_round_trips_and_r2_latest_is_unaffected(
    pg_store: PostgresStore,
) -> None:
    _setup_profile(pg_store)
    retrieval = ResearchRunRecord(
        run_id=RunId("run-retrieval-promotion-pg"),
        household_id=HH,
        profile_id=PROFILE,
        person_id=PERSON,
        call_site=CallSite.RETRIEVAL,
        prompt_version="retrieval-request-v2",
        model=None,
        gateway="parallel",
        search_engine="parallel/task/base",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        cache_key=f"{HH}|profile:{PROFILE}|RETRIEVAL|retrieval-request-v2|parallel|batch",
        completed_at=NOW,
    )
    pg_store.persist(retrieval)
    assert pg_store.get_run(retrieval.run_id) == retrieval
    assert pg_store.latest_profile_run(PROFILE, CallSite.RETRIEVAL) == retrieval
    assert pg_store.latest_profile_run(PROFILE, CallSite.R2) is None
    assert pg_store.cost_report().calls == []
    assert pg_store.research_spend().runs == ()


def test_database_refuses_a_modelled_retrieval_run(
    pg_store: PostgresStore, raw_conn: psycopg.Connection
) -> None:
    pg_store.create_household(HH, "Retrieval provenance check")
    with pytest.raises(psycopg.errors.CheckViolation, match="research_run_retrieval_provenance"):
        raw_conn.execute(
            """INSERT INTO research_run
               (run_id, household_id, call_site, prompt_version, model, gateway,
                identity_status, outcome, cache_key)
               VALUES (%s,%s,'RETRIEVAL','retrieval-request-v2','not-parallel',
                       'parallel','CONFIRMED','completed',%s)""",
            ("run-modelled-retrieval", HH, "modelled-retrieval-cache"),
        )


def test_database_enforces_the_anchored_ledger_shape(
    pg_store: PostgresStore, raw_conn: psycopg.Connection
) -> None:
    _setup_profile(pg_store)
    with pytest.raises(psycopg.errors.CheckViolation, match="retrieval_promotion_anchored_shape"):
        raw_conn.execute(
            """INSERT INTO retrieval_promotion
               (promotion_id, retrieval_batch_id, retrieval_call_ids,
                household_id, person_id, profile_id, disposition, promoted_at)
               VALUES ('promotion-000000000000000000000525', 'batch-invalid',
                       '["call-invalid"]', %s, %s, %s, 'anchored', %s)""",
            (HH, PERSON, PROFILE, NOW),
        )


def test_database_round_trips_independently_confirmed_with_anchors(
    pg_store: PostgresStore,
) -> None:
    _setup_profile(pg_store)
    promotion = _promotion().model_copy(update={"disposition": "independently_confirmed"})
    assert pg_store.append_retrieval_promotion(promotion) == promotion


def test_database_refuses_a_promotion_without_a_retrieval_call(
    pg_store: PostgresStore, raw_conn: psycopg.Connection
) -> None:
    _setup_profile(pg_store)
    with pytest.raises(
        psycopg.errors.CheckViolation, match="retrieval_promotion_call_ids_array_check"
    ):
        raw_conn.execute(
            """INSERT INTO retrieval_promotion
               (promotion_id, retrieval_batch_id, retrieval_call_ids,
                household_id, person_id, profile_id, disposition, promoted_at)
               VALUES ('promotion-000000000000000000000526', 'batch-no-call',
                       '[]', %s, %s, %s, 'no_anchor', %s)""",
            (HH, PERSON, PROFILE, NOW),
        )


def test_evidence_receipt_definer_pins_the_trusted_catalog_search_path(
    raw_conn: psycopg.Connection,
) -> None:
    row = raw_conn.execute(
        """SELECT p.prosecdef, p.proconfig
             FROM pg_proc p
             JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname='public'
              AND p.proname='retrieval_promotion_record_evidence'"""
    ).fetchone()
    assert row is not None
    assert row["prosecdef"] is True
    assert row["proconfig"] == ["search_path=pg_catalog"]


def test_operator_can_append_and_record_once_but_cannot_update_or_delete(
    dsn: str, pg_store: PostgresStore
) -> None:
    _setup_profile(pg_store)
    operator_conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    operator_conn.execute("SET ROLE operator")
    operator = PostgresStore(operator_conn)
    try:
        with pytest.raises(psycopg.Error, match="evidence fields must be pristine on insert"):
            operator_conn.execute(
                """INSERT INTO retrieval_promotion
                   (promotion_id, retrieval_batch_id, retrieval_call_ids,
                    household_id, person_id, profile_id, disposition, promoted_at,
                    evidence_promoted_at, evidence_record_ids)
                   VALUES ('promotion-000000000000000000000527', 'batch-prefilled',
                           '["call-prefilled"]', %s, %s, %s, 'no_anchor', %s, %s,
                           '["evidence-bypass"]')""",
                (HH, PERSON, PROFILE, NOW, NOW),
            )
        promotion = operator.append_retrieval_promotion(_promotion())
        recorded = operator.record_evidence_promotion(
            promotion.promotion_id,
            promoted_at=NOW,
            evidence_record_ids=("evidence-pg-1",),
        )
        assert recorded.evidence_record_ids == ("evidence-pg-1",)
        with pytest.raises(ValueError, match="already recorded evidence"):
            operator.record_evidence_promotion(
                promotion.promotion_id,
                promoted_at=NOW,
                evidence_record_ids=(),
            )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            operator_conn.execute(
                "UPDATE retrieval_promotion SET reasons='[]' WHERE promotion_id=%s",
                (promotion.promotion_id,),
            )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            operator_conn.execute(
                "DELETE FROM retrieval_promotion WHERE promotion_id=%s",
                (promotion.promotion_id,),
            )
    finally:
        operator.close()
