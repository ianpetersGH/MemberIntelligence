from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from packages.ingest.tests.test_phase815_identity_linking import _install_canonical_records
from psycopg.types.json import Jsonb

from mip_contracts.first_party import OriginClass
from mip_contracts.identity_linking import (
    IdentityLinkBatchKey,
    IdentityLinkEvidenceClass,
    IdentityLinkTokenKind,
    build_identity_link_record,
)
from mip_contracts.source_chassis import EvidenceScope
from mip_contracts.testing import InMemoryStore
from mip_ingest.identity_linking import IdentityLinkBatchRunner
from mip_ingest.synthetic_identity_linking import (
    SYNTHETIC_AT,
    SYNTHETIC_LEFT_SOURCE,
    SYNTHETIC_RIGHT_SOURCE,
    adversarial_synthetic_identity_corpus,
)

POLICY_CHECKSUM = "b" * 64


def _late_observed_stable_key_collision(corpus):
    right = next(
        record
        for record in corpus.records
        if record.source_id == SYNTHETIC_RIGHT_SOURCE
        and any(token.kind is IdentityLinkTokenKind.stable_shared_key for token in record.tokens)
    )
    return build_identity_link_record(
        source_id=right.source_id,
        source_class=right.source_class,
        evidence_scope=right.evidence_scope,
        origin_class=right.origin_class,
        subject_node_id="late-observed-subject",
        canonical_revision_id="late-observed-revision",
        provisional_person_id="late-observed-person",
        provisional_household_id="late-observed-household",
        effective_at=right.effective_at,
        observed_at=SYNTHETIC_AT + timedelta(days=2),
        tokens=right.tokens,
    )


def _proposal_signature(store, batch_id: str) -> tuple[tuple[str, str, str, str], ...]:
    return tuple(
        sorted(
            (
                row.left_record_id,
                row.right_record_id,
                row.evidence.evidence_class.value,
                row.state.value,
            )
            for row in store.identity_link_proposals(batch_id)
        )
    )


def _seed_fixture_records(pg_store, records) -> None:
    # The identity ledger's FKs prove production provenance. This fixture deliberately
    # seeds only the derived corpus so the test remains about memory/Postgres linker parity;
    # disabling and immediately restoring owner-only FK triggers is test setup, not runtime.
    pg_store._conn.execute("ALTER TABLE identity_link_record DISABLE TRIGGER ALL")
    try:
        for record in records:
            pg_store._conn.execute(
                """INSERT INTO identity_link_record
                   (record_id,source_id,evidence_scope,origin_class,subject_node_id,
                    canonical_revision_id,effective_at,content_checksum,record_json)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    record.record_id,
                    record.source_id,
                    record.evidence_scope.value,
                    record.origin_class.value,
                    record.subject_node_id,
                    record.canonical_revision_id,
                    record.effective_at,
                    record.content_checksum,
                    Jsonb(record.model_dump(mode="json")),
                ),
            )
            for token in record.tokens:
                pg_store._conn.execute(
                    """INSERT INTO identity_link_token
                       (record_id,kind,token_hash,authoritative,authority_ref)
                       VALUES (%s,%s,%s,%s,%s)""",
                    (
                        record.record_id,
                        token.kind.value,
                        token.token_hash,
                        token.authoritative,
                        token.authority_ref,
                    ),
                )
    finally:
        pg_store._conn.execute("ALTER TABLE identity_link_record ENABLE TRIGGER ALL")


def _key(store) -> IdentityLinkBatchKey:
    provisional = IdentityLinkBatchKey(
        left_source_id=SYNTHETIC_LEFT_SOURCE,
        right_source_id=SYNTHETIC_RIGHT_SOURCE,
        evidence_scope=EvidenceScope.fixture,
        origin_class=OriginClass.synthetic,
        cutoff=SYNTHETIC_AT + timedelta(days=1),
        policy_checksum=POLICY_CHECKSUM,
        input_snapshot_checksum="0" * 64,
    )
    return provisional.model_copy(
        update={"input_snapshot_checksum": store.identity_link_snapshot_checksum(provisional)}
    )


def test_postgres_identity_linking_matches_frozen_synthetic_mechanics_and_is_isolated(
    pg_store,
) -> None:
    corpus = adversarial_synthetic_identity_corpus()
    _seed_fixture_records(pg_store, corpus.records)
    now = datetime.now(UTC)

    def clock() -> datetime:
        return now

    pg_store._conn.execute("SET SESSION AUTHORIZATION first_party_writer")
    try:
        assert pg_store.first_party_principal_posture().first_party_authority_allowed
        runner = IdentityLinkBatchRunner(pg_store, clock=clock)
        receipt = runner.run(
            runner.new_receipt(_key(pg_store), page_size=3, candidate_limit=8, claim_token="9" * 64)
        )
        assert receipt is not None
        assert (receipt.processed_count, receipt.linked_count, receipt.held_count) == (9, 1, 8)
        proposals = pg_store.identity_link_proposals(receipt.batch_id)
        assert len(proposals) == 10
        assert pg_store.identity_link_hold_bucket_counts()
    finally:
        pg_store._conn.execute("RESET SESSION AUTHORIZATION")

    pg_store._conn.execute("SET SESSION AUTHORIZATION operator")
    try:
        assert not pg_store._conn.execute(
            "SELECT has_table_privilege(current_user,'identity_link_record','SELECT') AS allowed"
        ).fetchone()["allowed"]
        assert not pg_store._conn.execute(
            "SELECT has_function_privilege(current_user,"
            "'identity_link_commit_page(name,text,text,jsonb)','EXECUTE') AS allowed"
        ).fetchone()["allowed"]
    finally:
        pg_store._conn.execute("RESET SESSION AUTHORIZATION")


def test_memory_and_postgres_linking_stores_pass_the_same_conformance_suite(pg_store) -> None:
    corpus = adversarial_synthetic_identity_corpus()
    records = (*corpus.records, _late_observed_stable_key_collision(corpus))
    _seed_fixture_records(pg_store, records)
    memory = InMemoryStore()
    _install_canonical_records(memory, records)
    now = datetime.now(UTC)

    def clock() -> datetime:
        return now

    pg_store._conn.execute("SET SESSION AUTHORIZATION first_party_writer")
    try:
        pg_runner = IdentityLinkBatchRunner(pg_store, clock=clock)
        pg_receipt = pg_runner.run(
            pg_runner.new_receipt(
                _key(pg_store), page_size=3, candidate_limit=8, claim_token="6" * 64
            )
        )
    finally:
        pg_store._conn.execute("RESET SESSION AUTHORIZATION")
    memory_runner = IdentityLinkBatchRunner(memory, clock=clock)
    memory_receipt = memory_runner.run(
        memory_runner.new_receipt(
            _key(memory), page_size=3, candidate_limit=8, claim_token="6" * 64
        )
    )
    assert pg_receipt is not None and memory_receipt is not None
    assert (
        pg_receipt.processed_count,
        pg_receipt.linked_count,
        pg_receipt.held_count,
        pg_receipt.unlinkable_count,
    ) == (
        memory_receipt.processed_count,
        memory_receipt.linked_count,
        memory_receipt.held_count,
        memory_receipt.unlinkable_count,
    )
    assert _proposal_signature(pg_store, pg_receipt.batch_id) == _proposal_signature(
        memory, memory_receipt.batch_id
    )
    assert tuple(row.hold_id for row in pg_store.open_identity_link_holds()) == tuple(
        row.hold_id for row in memory.open_identity_link_holds()
    )
    assert tuple(
        row.hold_id
        for row in pg_store.sample_identity_link_holds(
            evidence_class=IdentityLinkEvidenceClass.exact_contact,
            seed="cross-store-review-seed",
            limit=10,
        )
    ) == tuple(
        row.hold_id
        for row in memory.sample_identity_link_holds(
            evidence_class=IdentityLinkEvidenceClass.exact_contact,
            seed="cross-store-review-seed",
            limit=10,
        )
    )
    assert len(pg_store.identity_link_records_for_batch(_key(pg_store))) == len(corpus.records)

    stored = pg_store._conn.execute(
        "SELECT proposal_json::text AS document FROM identity_link_proposal"
    ).fetchall()
    assert stored
    assert all("@" not in row["document"] and "+1" not in row["document"] for row in stored)
    with pytest.raises(Exception, match="append-only"):
        pg_store._conn.execute("UPDATE identity_link_proposal SET authority=authority")
    pg_store._conn.rollback()


def test_postgres_expired_identity_link_lease_resumes_without_losing_progress(pg_store) -> None:
    corpus = adversarial_synthetic_identity_corpus()
    _seed_fixture_records(pg_store, corpus.records)
    pg_store._conn.execute("SET SESSION AUTHORIZATION first_party_writer")
    try:
        runner = IdentityLinkBatchRunner(pg_store, lease_seconds=300)
        first_claim = runner.new_receipt(
            _key(pg_store), page_size=3, candidate_limit=8, claim_token="4" * 64
        )
        partial = runner.run(first_claim, max_pages=1)
        assert partial is not None
        assert partial.processed_count == 3 and partial.cursor is not None
    finally:
        pg_store._conn.execute("RESET SESSION AUTHORIZATION")

    pg_store._conn.execute(
        "UPDATE identity_link_batch SET lease_expires_at=clock_timestamp()-interval '1 second'"
    )
    pg_store._conn.execute("SET SESSION AUTHORIZATION first_party_writer")
    try:
        runner = IdentityLinkBatchRunner(pg_store, lease_seconds=300)
        resumed_claim = runner.new_receipt(
            _key(pg_store), page_size=1, candidate_limit=1, claim_token="5" * 64
        )
        reclaimed = pg_store.claim_identity_link_batch(resumed_claim)
        assert reclaimed is not None
        assert reclaimed.attempt == 2
        assert reclaimed.cursor == partial.cursor
        assert reclaimed.processed_count == partial.processed_count
        assert reclaimed.page_size == 3 and reclaimed.candidate_limit == 8
        complete = runner.run(resumed_claim)
        assert complete is not None
        assert complete.processed_count == 9
        assert complete.linked_count == 1 and complete.held_count == 8
    finally:
        pg_store._conn.execute("RESET SESSION AUTHORIZATION")
