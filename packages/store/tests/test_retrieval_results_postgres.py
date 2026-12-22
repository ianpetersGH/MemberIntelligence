"""D3 PostgreSQL result/quarantine persistence and adversarial acceptance."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import psycopg
import pytest
from cryptography.fernet import Fernet
from psycopg import sql
from psycopg.rows import dict_row

import mip_store.retrieval_postgres as retrieval_postgres_module
from mip_contracts.retrieval import (
    AdmissionDecision,
    AdmissionDisposition,
    AdmissionOutcome,
    AdmittedRetrievalResult,
    ProviderRetrievalResult,
    QuarantineRule,
    RawArtifactKind,
    RawArtifactPayload,
    RetrievalAdmissionAudit,
    RetrievalArtifactReference,
    RetrievalBatch,
    RetrievalCallEvent,
    RetrievalCallIntent,
    RetrievalCallResult,
    RetrievalConfidence,
    RetrievalFinding,
    RetrievalQuarantineRecord,
    RetrievalRequest,
    RetrievalStoreQuarantineRecord,
    RetrievalUsage,
    retrieval_request_checksum,
)
from mip_contracts.testing.conformance import check_retrieval_store_conformance
from mip_contracts.testing.conformance.retrieval import (
    check_retrieval_policy_store_conformance,
    check_retrieval_result_store_conformance,
    check_retrieval_retention_store_conformance,
    conformance_execution_policy,
)
from mip_ingest import (
    RETRIEVAL_ADMITTED_NAMESPACE,
    RETRIEVAL_RAW_NAMESPACE,
    RETRIEVAL_VAULT_EPOCH,
    RetrievalVaultSink,
    Vault,
    run_retrieval_retention,
)
from mip_orchestrator.retrieval_execution import (
    RetrievalBatchBindings,
    _sealed_call_id,
    execute_sealed_retrieval_plan,
)
from mip_retrieval.admission import ContentAdmissionFilter
from mip_retrieval.providers.parallel import parallel_capabilities
from mip_retrieval.service import ConfiguredRetrievalService
from mip_store.retrieval_migrations import DSN_ENV_VAR, migrate_database
from mip_store.retrieval_postgres import (
    PostgresRetrievalStore,
    RetrievalStoreConflict,
    RetrievalStoreNotConfigured,
    harden_retrieval_runtime_grants,
)

_NOW = datetime(2026, 9, 3, 12, 0, tzinfo=UTC)


def _deeply_encoded(value: str, layers: int = 10) -> str:
    for _layer in range(layers):
        value = quote(value, safe="")
    return value


def _configured_dsn() -> str:
    dsn = os.environ.get(DSN_ENV_VAR)
    if not dsn:
        pytest.skip(
            f"no retrieval Postgres DSN: run scripts/test-retrieval-postgres.sh or set {DSN_ENV_VAR}"
        )
    return dsn


@pytest.fixture(scope="module")
def result_database(destructive_postgres_guard) -> Iterator[tuple[str, psycopg.Connection]]:
    owner_dsn = _configured_dsn()
    migration_dsn = os.environ.get("MIP_RETRIEVAL_PG_MIGRATE_DSN")
    destructive_postgres_guard.migrate(
        owner_dsn,
        migration_dsn,
        lambda: migrate_database(owner_dsn, migrate_dsn=migration_dsn),
        scope="retrieval",
    )
    suffix = uuid4().hex[:12]
    login = f"retrieval_d3_{suffix}"
    password = f"retrieval-d3-{suffix}"
    owner = psycopg.connect(owner_dsn, autocommit=True, row_factory=dict_row)
    destructive_postgres_guard.execute(
        owner,
        "TRUNCATE retrieval.retrieval_artifact_reference_tombstone, "
        "retrieval.retrieval_artifact_tombstone, retrieval.retrieval_artifact_reference, "
        "retrieval.retrieval_artifact, retrieval.retrieval_quarantine, retrieval.retrieval_result, "
        "retrieval.retrieval_call_event, retrieval.retrieval_call, retrieval.retrieval_batch, retrieval.execution_policy",
        scope="retrieval",
        family="truncate",
    )
    destructive_postgres_guard.execute(
        owner,
        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            sql.Identifier(login), sql.Literal(password)
        ),
        scope="retrieval",
        family="create-role",
    )
    owner.execute(sql.SQL("GRANT retrieval_operator TO {}").format(sql.Identifier(login)))
    runtime_dsn = psycopg.conninfo.make_conninfo(owner_dsn, user=login, password=password)
    harden_retrieval_runtime_grants(owner)
    try:
        yield runtime_dsn, owner
    finally:
        destructive_postgres_guard.execute(
            owner,
            "TRUNCATE retrieval.retrieval_artifact_reference_tombstone, "
            "retrieval.retrieval_artifact_tombstone, retrieval.retrieval_artifact_reference, "
            "retrieval.retrieval_artifact, retrieval.retrieval_quarantine, retrieval.retrieval_result, "
            "retrieval.retrieval_call_event, retrieval.retrieval_call, retrieval.retrieval_batch, retrieval.execution_policy",
            scope="retrieval",
            family="truncate",
        )
        destructive_postgres_guard.execute(
            owner,
            sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(login)),
            scope="retrieval",
            family="drop-role",
        )
        owner.close()


@pytest.fixture()
def result_store(
    result_database: tuple[str, psycopg.Connection],
    destructive_postgres_guard,
) -> Iterator[tuple[PostgresRetrievalStore, str, psycopg.Connection]]:
    runtime_dsn, owner = result_database
    destructive_postgres_guard.execute(
        owner,
        "TRUNCATE retrieval.retrieval_artifact_reference_tombstone, "
        "retrieval.retrieval_artifact_tombstone, retrieval.retrieval_artifact_reference, "
        "retrieval.retrieval_artifact, retrieval.retrieval_quarantine, retrieval.retrieval_result, "
        "retrieval.retrieval_call_event, retrieval.retrieval_call, retrieval.retrieval_batch, retrieval.execution_policy",
        scope="retrieval",
        family="truncate",
    )
    checksum = "a" * 64
    owner.execute(
        """INSERT INTO retrieval.retrieval_batch (
               batch_id,manifest_checksum,config_version,config_checksum,
               schema_version,schema_checksum,pricing_version,pricing_checksum,
               requested_ceiling,created_at,total_calls
           ) VALUES ('batch-d3',%s,'config-v1',%s,'schema-v1',%s,'pricing-v1',%s,
                     4,%s,1)""",
        (checksum, checksum, checksum, checksum, _NOW),
    )
    with PostgresRetrievalStore.connect(runtime_dsn) as store:
        yield store, runtime_dsn, owner


def test_postgres_retrieval_store_passes_the_same_c4_suite(
    result_database: tuple[str, psycopg.Connection],
    destructive_postgres_guard,
) -> None:
    runtime_dsn, owner = result_database
    destructive_postgres_guard.execute(
        owner,
        "TRUNCATE retrieval.retrieval_artifact_reference_tombstone, "
        "retrieval.retrieval_artifact_tombstone, retrieval.retrieval_artifact_reference, "
        "retrieval.retrieval_artifact, retrieval.retrieval_quarantine, retrieval.retrieval_result, "
        "retrieval.retrieval_call_event, retrieval.retrieval_call, retrieval.retrieval_batch, retrieval.execution_policy",
        scope="retrieval",
        family="truncate",
    )
    with PostgresRetrievalStore.connect(runtime_dsn) as store:
        check_retrieval_store_conformance(store)
        check_retrieval_result_store_conformance(store)
        check_retrieval_retention_store_conformance(store)


def _ready_call(store: PostgresRetrievalStore, call_id: str = "call-result") -> None:
    request = RetrievalRequest(
        objective="evaluate subject",
        queries=("subject background",),
        mode="research",
        idempotency_key=f"idem:{call_id}",
    )
    store.append_call_intent(
        RetrievalCallIntent(
            call_id=call_id,
            batch_id="batch-d3",
            subject_ref="subject-a",
            repeat_ordinal=1,
            provider_name="fake-provider",
            mode=request.mode,
            tier=request.tier,
            request_checksum=retrieval_request_checksum(request),
            idempotency_key=request.idempotency_key,
            created_at=_NOW,
        ),
        request,
    )
    for event in (
        RetrievalCallEvent(
            event_id=f"{call_id}:dispatch",
            call_id=call_id,
            kind="dispatch",
            occurred_at=_NOW + timedelta(seconds=1),
            provider_request_id="provider-request-1",
        ),
        RetrievalCallEvent(
            event_id=f"{call_id}:provider",
            call_id=call_id,
            kind="provider_id_observed",
            occurred_at=_NOW + timedelta(seconds=2),
            provider_run_id="provider-run-1",
            provider_request_id="provider-request-1",
        ),
        RetrievalCallEvent(
            event_id=f"{call_id}:terminal",
            call_id=call_id,
            kind="terminal",
            outcome="ok",
            occurred_at=_NOW + timedelta(seconds=3),
            provider_run_id="provider-run-1",
            provider_request_id="provider-request-1",
        ),
    ):
        store.append_call_event(event)


def _result(*, cost: str = "1.25") -> RetrievalCallResult:
    return RetrievalCallResult(
        result_id="result:1",
        call_id="call-result",
        outcome="completed",
        usage=RetrievalUsage(
            requests=2,
            billable_units=3,
            configured_price=Decimal("0.50"),
            computed_cost=Decimal(cost),
            provider_reported_cost=Decimal("1.20"),
        ),
        raw_artifacts=(
            RetrievalArtifactReference(
                artifact_id="raw:1", role="raw", checksum="b" * 64, byte_size=81
            ),
        ),
        admitted_artifacts=(
            RetrievalArtifactReference(
                artifact_id="admitted:1",
                role="admitted",
                checksum="c" * 64,
                byte_size=40,
            ),
        ),
        provider_run_id="provider-run-1",
        provider_request_id="provider-request-1",
        recorded_at=_NOW + timedelta(seconds=4),
    )


def _quarantine(
    *,
    quarantine_id: str = "quarantine:1",
    detail: str = "digest sha256:" + ("d" * 64) + "; redacted",
    location: str = "sources[0].excerpts[0]",
    source_url: str = "https://arbitrary.example/profile",
) -> RetrievalStoreQuarantineRecord:
    return RetrievalStoreQuarantineRecord(
        quarantine_id=quarantine_id,
        call_id="call-result",
        source=AdmissionDecision(
            outcome="quarantined",
            admitted=AdmittedRetrievalResult(structured_output={"safe": "retained"}),
            quarantines=(
                RetrievalQuarantineRecord(
                    rule="phone",
                    location=location,
                    source_url=source_url,
                    detail=detail,
                    detected_at=_NOW,
                ),
            ),
        ),
        recorded_at=_NOW + timedelta(seconds=4),
    )


def test_batch_metadata_round_trips_and_changed_replay_conflicts(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, _runtime_dsn, _owner = result_store
    _ready_call(store)
    store.record_result(_result())
    durable = store.batch("batch-d3")
    assert durable is not None
    assert durable.completed_calls == 1
    assert durable.config_version == "config-v1"
    assert durable.config_checksum == "a" * 64
    assert durable.schema_checksum == "a" * 64
    assert durable.pricing_checksum == "a" * 64
    checksum = "a" * 64
    sealed = RetrievalBatch(
        batch_id="batch-d3",
        manifest_checksum=checksum,
        config_version="config-v1",
        config_checksum=checksum,
        schema_version="schema-v1",
        schema_checksum=checksum,
        pricing_version="pricing-v1",
        pricing_checksum=checksum,
        requested_ceiling=4,
        created_at=_NOW,
        total_calls=1,
    )
    replayed = store.create_batch(sealed)
    assert replayed == durable
    with pytest.raises(RetrievalStoreConflict, match="different content"):
        store.create_batch(sealed.model_copy(update={"config_checksum": "f" * 64}))


def test_result_metrics_references_and_evidence_round_trip(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, _runtime_dsn, owner = result_store
    _ready_call(store)
    expected = _result()
    assert store.record_result(expected, (_quarantine(),)) == expected
    assert store.call_result("call-result") == expected
    rows = store.quarantine_records("call-result")
    assert store.quarantine_count("call-result") == 1
    assert store.quarantine_total() == 1
    assert len(rows) == 1
    assert isinstance(rows[0].source, AdmissionDecision)
    assert rows[0].source.admitted is None
    assert rows[0].source.quarantines[0].source_url == "https://arbitrary.example/profile"
    durable = owner.execute(
        """SELECT requests,billable_units,configured_price,computed_cost,
                  provider_reported_cost,jsonb_array_length(raw_artifacts) AS raw_count,
                  jsonb_array_length(admitted_artifacts) AS admitted_count
             FROM retrieval.retrieval_result WHERE call_id='call-result'"""
    ).fetchone()
    assert durable == {
        "requests": 2,
        "billable_units": 3,
        "configured_price": Decimal("0.50"),
        "computed_cost": Decimal("1.25"),
        "provider_reported_cost": Decimal("1.20"),
        "raw_count": 1,
        "admitted_count": 1,
    }
    source = owner.execute("SELECT source_document FROM retrieval.retrieval_quarantine").fetchone()[
        "source_document"
    ]
    assert "admitted" not in source
    assert source["quarantines"][0]["retained"] is False
    assert owner.execute(
        """SELECT completed_calls,failed_calls,computed_cost,provider_reported_cost
             FROM retrieval.retrieval_batch WHERE batch_id='batch-d3'"""
    ).fetchone() == {
        "completed_calls": 1,
        "failed_calls": 0,
        "computed_cost": Decimal("1.25"),
        "provider_reported_cost": Decimal("1.20"),
    }


def test_exact_replay_is_idempotent_but_changed_replay_conflicts(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, _runtime_dsn, owner = result_store
    _ready_call(store)
    result = _result()
    quarantines = (
        _quarantine(quarantine_id="quarantine:z"),
        _quarantine(quarantine_id="quarantine:a"),
    )
    assert store.record_result(result, quarantines) == result
    assert store.record_result(result, tuple(reversed(quarantines))) == result
    with pytest.raises(RetrievalStoreConflict, match="different content"):
        store.record_result(_result(cost="1.26"), quarantines)
    assert owner.execute("SELECT count(*) AS n FROM retrieval.retrieval_result").fetchone() == {
        "n": 1
    }
    assert owner.execute(
        "SELECT completed_calls FROM retrieval.retrieval_batch WHERE batch_id='batch-d3'"
    ).fetchone() == {"completed_calls": 1}
    assert [row.quarantine_id for row in store.quarantine_records("call-result")] == [
        "quarantine:a",
        "quarantine:z",
    ]


def test_postgres_store_and_encrypted_vault_tombstone_together(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection], tmp_path: Path
) -> None:
    store, _runtime_dsn, _owner = result_store
    key = Fernet.generate_key()
    sink = RetrievalVaultSink(tmp_path / "retrieval-vault", key=key)
    vault = Vault(tmp_path / "retrieval-vault", key=key)
    raw_path = Path(
        vault.store(
            b"encrypted raw retention fixture",
            source_id=RETRIEVAL_RAW_NAMESPACE,
            filename="raw.enc",
            at=_NOW,
        )
    )
    admitted_path = Path(
        vault.store(
            b"encrypted admitted retention fixture",
            source_id=RETRIEVAL_ADMITTED_NAMESPACE,
            filename="admitted.enc",
            at=_NOW,
        )
    )
    _ready_call(store)
    result = _result().model_copy(
        update={
            "raw_artifacts": (
                RetrievalArtifactReference(
                    artifact_id="raw:postgres-d4",
                    role="raw",
                    checksum=hashlib.sha256(raw_path.read_bytes()).hexdigest(),
                    byte_size=31,
                ),
            ),
            "admitted_artifacts": (
                RetrievalArtifactReference(
                    artifact_id="admitted:postgres-d4",
                    role="admitted",
                    checksum=hashlib.sha256(admitted_path.read_bytes()).hexdigest(),
                    byte_size=36,
                ),
            ),
        }
    )
    store.record_result(result)
    cutoff = _NOW + timedelta(days=1)
    report = run_retrieval_retention(
        store,
        sink,
        cutoff=cutoff,
        apply=True,
        clock=lambda: cutoff + timedelta(seconds=1),
    )
    assert report.tombstoned_artifacts == 2
    assert not raw_path.exists() and not admitted_path.exists()
    assert not store.retention_candidates(cutoff=cutoff).active_references


def test_unsafe_quarantine_url_is_omitted_and_audit_is_retained_without_leaking(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, _runtime_dsn, owner = result_store
    _ready_call(store)
    unsafe = _quarantine(
        quarantine_id="unsafe:q",
        source_url=(
            "https://example.test/?next=https%253A%252F%252Fnested.example%252F212-555-0199"
        ),
    )
    store.record_result(_result(), (_quarantine(quarantine_id="safe:q"), unsafe))
    assert "212-555-0199" not in caplog.text
    rows = store.quarantine_records("call-result")
    assert len(rows) == 2
    assert all(
        row.source.quarantines[0].source_url is None
        for row in rows
        if row.quarantine_id == "unsafe:q"
    )
    assert "212-555-0199" not in repr(rows)
    assert store.quarantine_count("call-result") == 2
    assert owner.execute("SELECT count(*) AS n FROM retrieval.retrieval_result").fetchone() == {
        "n": 1
    }


@pytest.mark.parametrize(
    "unsafe",
    [
        _quarantine(detail="digest=staff.review%252B465%2540example.com"),
        _quarantine(detail=_deeply_encoded("staff.review+465@example.com")),
        _quarantine(location="sources%255B212-555-0199%255D"),
        _quarantine(source_url="https://arbitrary.example/%252532%252531%252532-555-0199"),
    ],
)
def test_encoded_quarantine_metadata_is_sanitized_before_persistence(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
    unsafe: RetrievalStoreQuarantineRecord,
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, _runtime_dsn, owner = result_store
    _ready_call(store)
    store.record_result(_result(), (unsafe,))
    assert "staff.review" not in caplog.text
    assert "212-555-0199" not in caplog.text
    assert owner.execute("SELECT count(*) AS n FROM retrieval.retrieval_result").fetchone() == {
        "n": 1
    }
    assert owner.execute("SELECT count(*) AS n FROM retrieval.retrieval_quarantine").fetchone() == {
        "n": 1
    }
    assert "staff.review" not in repr(store.quarantine_records("call-result"))
    assert "212-555-0199" not in repr(store.quarantine_records("call-result"))


def test_encoded_quarantine_identity_is_rejected_before_persistence(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, _runtime_dsn, owner = result_store
    _ready_call(store)
    unsafe = _quarantine(quarantine_id="staff.review%252B465%2540example.com")
    with pytest.raises(ValueError):
        store.record_result(_result(), (unsafe,))
    assert owner.execute("SELECT count(*) AS n FROM retrieval.retrieval_result").fetchone() == {
        "n": 0
    }


def _execution_authority_fixture(result_store, monkeypatch, *, repeats=1):
    from mip_contracts.ids import ProfileId
    from mip_contracts.research import ResearchSeed
    from mip_orchestrator.retrieval_plan import RetrievalPlanCohort, build_retrieval_plan
    from mip_research import PERSON_RESEARCH_REQUEST_VERSION, build_person_research_request
    from mip_retrieval.pricing import estimate_sealed_requests
    from mip_retrieval.settings import RetrievalConfig
    from mip_store.retrieval_preflight import cluster_fingerprint

    _store, runtime_dsn, owner = result_store
    monkeypatch.setenv(DSN_ENV_VAR, runtime_dsn)
    target = owner.execute(
        "SELECT current_database() AS db, inet_server_addr()::text AS address, inet_server_port() AS port"
    ).fetchone()

    class Source:
        def require_read_only_authority(self):
            pass

        def read_research_seeds(self, profile_ids):
            return {
                key: ResearchSeed("Opaque subject", None, "Alderbrook, NY", "40s", None)
                for key in profile_ids
            }

    config = RetrievalConfig.model_validate(
        {
            "enabled": True,
            "limits": {"repeats": repeats},
            "pricing": {
                "pricing_version": "test-v1",
                "effective_at": "2026-09-01",
                "rows": [
                    {
                        "provider": "parallel",
                        "mode": "research",
                        "tier": "standard",
                        "unit_price": "0.40",
                        "billing_unit": {
                            "kind": "requests",
                            "name": "test requests",
                            "per_unit_count": 1,
                        },
                    }
                ],
            },
        }
    )
    manifest = build_retrieval_plan(
        RetrievalPlanCohort(
            cohort_id="pg-policy",
            cohort_version="v1",
            profile_ids=(ProfileId("profile-pg-admission"),),
        ),
        source=Source(),
        request_factory=build_person_research_request,
        request_factory_version=PERSON_RESEARCH_REQUEST_VERSION,
        retrieval_config=config,
    )
    estimate = estimate_sealed_requests(config, tuple(row.request for row in manifest.requests))
    policy = conformance_execution_policy(
        cohort_scope_checksum=manifest.cohort_checksum,
        config_checksum=manifest.retrieval_config_checksum,
        pricing_version=estimate.pricing_version,
        pricing_checksum=estimate.pricing_checksum,
        database_name=target["db"],
        cluster_fingerprint=cluster_fingerprint(address=target["address"], port=target["port"]),
        runtime_role=psycopg.conninfo.conninfo_to_dict(runtime_dsn)["user"],
    )
    bindings = RetrievalBatchBindings(
        manifest=manifest,
        config=config,
        estimate=estimate,
        report=None,
        policy_id=policy.policy_id,
        policy_version=policy.policy_version,
    )
    return bindings, policy


@pytest.mark.postgres
def test_execution_policy_postgres_conformance(result_store) -> None:
    store, _dsn, _owner = result_store
    check_retrieval_policy_store_conformance(store)


@pytest.mark.postgres
def test_execution_policy_postgres_immutable_authority(result_store) -> None:
    store, _dsn, owner = result_store
    policy = conformance_execution_policy()
    store.create_policy(policy)
    for statement in (
        "UPDATE retrieval.execution_policy SET budget_ceiling_calls=999",
        "DELETE FROM retrieval.execution_policy",
    ):
        with pytest.raises(psycopg.Error):
            owner.execute(statement)
    assert store.active_policy(policy.policy_id) == policy


@pytest.mark.postgres
@pytest.mark.parametrize(
    "refusal",
    [
        "older-version",
        "newer-version",
        "superseded",
        "provider",
        "cohort",
        "config",
        "money",
        "calls",
        "environment",
    ],
)
def test_execution_policy_postgres_refusal_preserves_all_ledger_tables(
    result_store, monkeypatch, refusal, destructive_postgres_guard
) -> None:
    from dataclasses import replace

    from mip_contracts.errors import ConfigError

    store, _dsn, owner = result_store
    destructive_postgres_guard.execute(
        owner,
        "TRUNCATE retrieval.retrieval_artifact_reference_tombstone, "
        "retrieval.retrieval_artifact_tombstone, retrieval.retrieval_artifact_reference, "
        "retrieval.retrieval_artifact, retrieval.retrieval_quarantine, retrieval.retrieval_result, "
        "retrieval.retrieval_call_event, retrieval.retrieval_call, retrieval.retrieval_batch, "
        "retrieval.execution_policy",
        scope="retrieval",
        family="truncate",
    )
    bindings, policy = _execution_authority_fixture(result_store, monkeypatch, repeats=2)
    if refusal.endswith("version"):
        bindings = replace(bindings, policy_version=0 if refusal == "older-version" else 2)
    elif refusal == "provider":
        policy = policy.model_copy(update={"provider_set": ("other",)})
    elif refusal == "cohort":
        policy = policy.model_copy(update={"cohort_scope_checksum": "0" * 64})
    elif refusal == "config":
        policy = policy.model_copy(update={"config_checksum": "0" * 64})
    elif refusal == "money":
        policy = policy.model_copy(update={"budget_ceiling_money": Decimal("0.01")})
    elif refusal == "calls":
        policy = policy.model_copy(update={"budget_ceiling_calls": 1})
    elif refusal == "environment":
        policy = policy.model_copy(update={"cluster_fingerprint": "0" * 64})
    store.create_policy(policy)
    if refusal == "superseded":
        successor = policy.model_copy(update={"policy_id": "successor", "policy_version": 2})
        store.create_policy(successor)
        store.supersede_policy(policy.policy_id, successor.policy_id)
    tables = ("retrieval_batch", "retrieval_call", "retrieval_call_event", "retrieval_result")

    def snapshot():
        return [owner.execute(f"SELECT * FROM retrieval.{table}").fetchall() for table in tables]

    before = snapshot()
    with pytest.raises(ConfigError, match="^retrieval execution authority validation failed$"):
        execute_sealed_retrieval_plan(
            bindings,
            store=store,
            provider_factory=lambda _: pytest.fail("provider reached"),
            raw_sink=None,
            content_admission=None,
            vault_store=lambda **_: "",
            admitted_namespace="admitted",
            artifact_epoch=_NOW,
        )
    assert snapshot() == before
    assert [len(rows) for rows in before] == [0, 0, 0, 0]


@pytest.mark.postgres
def test_default_contact_retain_audit_round_trips_without_plaintext_or_quarantine_count(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _runtime_dsn, owner = result_store
    phone = "212-555-0199"
    email = "research@example.test"
    structured = {email: {"detail": f"Call {phone} about the fund."}}
    bindings, policy = _execution_authority_fixture(result_store, monkeypatch)
    store.create_policy(policy)
    manifest = bindings.manifest
    call_id = _sealed_call_id(manifest.manifest_checksum, "profile-pg-admission", 1, 0)
    provider_calls = 0

    class Provider:
        name = "parallel"
        capabilities = parallel_capabilities()

        def __init__(self, capture) -> None:
            self._capture = capture

        def retrieve(self, supplied: RetrievalRequest) -> ProviderRetrievalResult:
            nonlocal provider_calls
            provider_calls += 1
            self._capture(
                RawArtifactPayload(
                    kind=RawArtifactKind.final,
                    media_type="application/json",
                    body=b'{"provider":"payload"}',
                )
            )
            return ProviderRetrievalResult(
                provider_name=self.name,
                status="completed",
                mode=supplied.mode,
                tier=supplied.tier,
                provider_request_id="request-pg-admission",
                provider_run_id="run-pg-admission",
                findings=(
                    RetrievalFinding(
                        field_path="identity.status",
                        reasoning="Public directory contact is supplied in the typed section.",
                        confidence=RetrievalConfidence.high,
                    ),
                ),
                structured_output=structured,
                usage=RetrievalUsage(
                    requests=1,
                    billable_units=1,
                    configured_price=Decimal("0.40"),
                    computed_cost=Decimal("0.40"),
                ),
            )

    vault = Vault(tmp_path)

    def run() -> dict[str, object]:
        return execute_sealed_retrieval_plan(
            bindings,
            store=store,
            provider_factory=Provider,
            raw_sink=RetrievalVaultSink(tmp_path),
            content_admission=ContentAdmissionFilter(now=_NOW),
            vault_store=vault.store,
            admitted_namespace=RETRIEVAL_ADMITTED_NAMESPACE,
            artifact_epoch=RETRIEVAL_VAULT_EPOCH,
            service_factory=ConfiguredRetrievalService,
        )

    first = run()
    assert first["completed_calls"] == 1
    [admitted_path] = (tmp_path / RETRIEVAL_ADMITTED_NAMESPACE).rglob("*.enc")
    admitted = vault.read(admitted_path).decode("utf-8")
    assert phone in admitted
    assert email in admitted
    assert json.loads(admitted)["structured_output"] == structured

    [durable] = store.admission_audit_records(call_id)
    assert isinstance(durable.source, RetrievalAdmissionAudit)
    assert durable.source.outcome is AdmissionOutcome.admitted
    assert {(row.rule, row.disposition) for row in durable.source.redactions} == {
        (QuarantineRule.email, AdmissionDisposition.retain),
        (QuarantineRule.phone, AdmissionDisposition.retain),
    }
    assert not hasattr(durable.source, "admitted")
    assert store.quarantine_records(call_id) == ()
    assert store.quarantine_count(call_id) == 0
    source_document = owner.execute(
        "SELECT source_document FROM retrieval.retrieval_quarantine WHERE call_id=%s",
        (call_id,),
    ).fetchone()["source_document"]
    assert source_document["outcome"] == "admitted"
    assert "admitted" not in source_document
    assert phone not in repr(source_document)
    assert email not in repr(source_document)
    assert all(email not in row.location for row in durable.source.redactions)
    assert "payload" not in repr(source_document)

    second = run()
    assert second["skipped_calls"] == 1
    assert provider_calls == 1
    assert store.admission_audit_records(call_id) == (durable,)
    assert owner.execute(
        "SELECT count(*) AS n FROM retrieval.retrieval_quarantine WHERE call_id=%s",
        (call_id,),
    ).fetchone() == {"n": 1}


def test_postgres_oversized_metadata_is_bounded_before_shared_redaction(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, _runtime_dsn, _owner = result_store
    _ready_call(store)
    original = retrieval_postgres_module.redact_contact_details

    def bounded_redactor(value: str, *, replacement: str) -> str:
        assert len(value) <= 4096
        return original(value, replacement=replacement)

    monkeypatch.setattr(retrieval_postgres_module, "redact_contact_details", bounded_redactor)
    evidence = RetrievalQuarantineRecord.model_construct(
        rule=QuarantineRule.phone,
        location="x" * 100_000,
        source_url=None,
        detail="digest sha256:" + ("e" * 64),
        retained=False,
        detected_at=_NOW,
    )
    source = AdmissionDecision.model_construct(
        outcome=AdmissionOutcome.quarantined,
        admitted=None,
        quarantines=(evidence,),
        redactions=(),
    )
    row = RetrievalStoreQuarantineRecord.model_construct(
        quarantine_id="oversized:metadata",
        call_id="call-result",
        source=source,
        recorded_at=_NOW + timedelta(seconds=4),
    )

    store.record_result(_result(), (row,))

    [durable] = store.quarantine_records("call-result")
    assert durable.source.quarantines[0].location.startswith("quarantine location redacted")


def test_constructed_quarantine_is_sanitized_without_serializer_warning_or_plaintext(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
    recwarn: pytest.WarningsRecorder,
) -> None:
    store, _runtime_dsn, owner = result_store
    _ready_call(store)
    evidence = RetrievalQuarantineRecord.model_construct(
        rule=QuarantineRule.phone,
        location="sources[0]",
        source_url="https://212-555-0199@example.test/profile",
        detail="digest sha256:" + ("e" * 64),
        detected_at=_NOW,
    )
    source = AdmissionDecision.model_construct(
        outcome=AdmissionOutcome.quarantined,
        admitted=None,
        quarantines=(evidence,),
    )
    row = RetrievalStoreQuarantineRecord.model_construct(
        quarantine_id="unsafe:constructed",
        call_id="call-result",
        source=source,
        recorded_at=_NOW + timedelta(seconds=4),
    )
    store.record_result(_result(), (row,))
    assert "212-555-0199" not in repr(store.quarantine_records("call-result"))
    assert "212-555-0199" not in "".join(str(item.message) for item in recwarn)

    malformed = RetrievalStoreQuarantineRecord.model_construct(
        quarantine_id="unsafe:source",
        call_id="call-result",
        source="contact 212-555-0199",
        recorded_at=_NOW + timedelta(seconds=4),
    )
    with pytest.raises(ValueError) as malformed_error:
        store.record_result(_result(), (malformed,))
    assert "212-555-0199" not in str(malformed_error.value)
    assert "212-555-0199" not in "".join(str(item.message) for item in recwarn)
    assert owner.execute("SELECT count(*) AS n FROM retrieval.retrieval_result").fetchone() == {
        "n": 1
    }


def test_result_and_quarantine_chronology_are_enforced_atomically(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, _runtime_dsn, owner = result_store
    _ready_call(store)
    before_terminal = _NOW + timedelta(seconds=2)
    with pytest.raises(ValueError, match="terminal lifecycle"):
        store.record_result(_result().model_copy(update={"recorded_at": before_terminal}))
    with pytest.raises(ValueError, match="terminal lifecycle"):
        store.record_result(
            _result(), (_quarantine().model_copy(update={"recorded_at": before_terminal}),)
        )
    assert owner.execute("SELECT count(*) AS n FROM retrieval.retrieval_result").fetchone() == {
        "n": 0
    }
    assert owner.execute("SELECT completed_calls FROM retrieval.retrieval_batch").fetchone() == {
        "completed_calls": 0
    }


def test_blank_identities_and_incoherent_success_are_rejected_atomically(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, _runtime_dsn, owner = result_store
    _ready_call(store)
    with pytest.raises(ValueError, match="identity"):
        store.record_result(_result().model_copy(update={"result_id": "   "}))
    with pytest.raises(ValueError):
        store.record_result(_result(), (_quarantine().model_copy(update={"quarantine_id": "   "}),))
    with pytest.raises(ValueError, match="admitted artifact"):
        store.record_result(_result().model_copy(update={"admitted_artifacts": ()}))
    rejected = _quarantine().model_copy(
        update={
            "source": AdmissionDecision(
                outcome=AdmissionOutcome.rejected,
                quarantines=_quarantine().source.quarantines,
            )
        }
    )
    with pytest.raises(ValueError, match="disposition"):
        store.record_result(_result(), (rejected,))
    assert owner.execute("SELECT count(*) AS n FROM retrieval.retrieval_result").fetchone() == {
        "n": 0
    }
    assert owner.execute("SELECT completed_calls FROM retrieval.retrieval_batch").fetchone() == {
        "completed_calls": 0
    }


def test_concurrent_exact_replay_has_one_result_and_one_cost_increment(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, runtime_dsn, owner = result_store
    _ready_call(store)
    result = _result()
    quarantine = _quarantine()

    def append() -> RetrievalCallResult:
        with PostgresRetrievalStore.connect(runtime_dsn) as concurrent:
            return concurrent.record_result(result, (quarantine,))

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(lambda _index: append(), range(4))) == [result] * 4
    assert owner.execute("SELECT count(*) AS n FROM retrieval.retrieval_result").fetchone() == {
        "n": 1
    }
    assert owner.execute(
        """SELECT completed_calls,computed_cost FROM retrieval.retrieval_batch
            WHERE batch_id='batch-d3'"""
    ).fetchone() == {"completed_calls": 1, "computed_cost": Decimal("1.25")}


def test_concurrent_conflicting_results_have_one_winner(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, runtime_dsn, owner = result_store
    _ready_call(store)
    candidates = (_result(cost="1.25"), _result(cost="1.26"))

    def append(result: RetrievalCallResult) -> str:
        try:
            with PostgresRetrievalStore.connect(runtime_dsn) as concurrent:
                concurrent.record_result(result, (_quarantine(),))
            return "committed"
        except RetrievalStoreConflict:
            return "conflict"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(append, candidates)) == ["committed", "conflict"]
    assert owner.execute("SELECT count(*) AS n FROM retrieval.retrieval_result").fetchone() == {
        "n": 1
    }
    assert owner.execute(
        "SELECT completed_calls FROM retrieval.retrieval_batch WHERE batch_id='batch-d3'"
    ).fetchone() == {"completed_calls": 1}


def test_runtime_and_owner_cannot_mutate_immutable_result_or_quarantine(
    result_store: tuple[PostgresRetrievalStore, str, psycopg.Connection],
) -> None:
    store, runtime_dsn, owner = result_store
    _ready_call(store)
    store.record_result(_result(), (_quarantine(),))
    with psycopg.connect(runtime_dsn, autocommit=True) as runtime:
        for statement in (
            "UPDATE retrieval.retrieval_result SET computed_cost=0",
            "DELETE FROM retrieval.retrieval_result",
            "UPDATE retrieval.retrieval_quarantine SET source_document='{}'",
            "DELETE FROM retrieval.retrieval_quarantine",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                runtime.execute(statement)
        for statement in (
            "UPDATE retrieval.retrieval_batch SET manifest_checksum='f'",
            "UPDATE retrieval.retrieval_batch SET config_version='unsafe'",
            "UPDATE retrieval.retrieval_batch SET requested_ceiling=99",
            "UPDATE retrieval.retrieval_batch SET total_calls=99",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                runtime.execute(statement)
        runtime.execute(
            """UPDATE retrieval.retrieval_batch
                  SET completed_calls=completed_calls,
                      failed_calls=failed_calls,
                      computed_cost=computed_cost,
                      provider_reported_cost=provider_reported_cost"""
        )
    for statement in (
        "UPDATE retrieval.retrieval_result SET computed_cost=0",
        "DELETE FROM retrieval.retrieval_result",
        "UPDATE retrieval.retrieval_quarantine SET source_document='{}'",
        "DELETE FROM retrieval.retrieval_quarantine",
    ):
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState, match="immutable"):
            owner.execute(statement)


def test_connect_fails_if_result_or_quarantine_mutation_is_granted(
    result_database: tuple[str, psycopg.Connection],
) -> None:
    runtime_dsn, owner = result_database
    for table in ("retrieval_result", "retrieval_quarantine", "execution_policy"):
        owner.execute(
            sql.SQL("GRANT UPDATE ON retrieval.{} TO retrieval_operator").format(
                sql.Identifier(table)
            )
        )
        try:
            with pytest.raises(RetrievalStoreNotConfigured, match="least-privilege"):
                PostgresRetrievalStore.connect(runtime_dsn)
        finally:
            owner.execute(
                sql.SQL("REVOKE UPDATE ON retrieval.{} FROM retrieval_operator").format(
                    sql.Identifier(table)
                )
            )


@pytest.mark.postgres
@pytest.mark.parametrize("column", ["manifest_checksum", "policy_id", "policy_version"])
def test_connect_fails_if_stable_batch_mutation_is_granted(
    result_database: tuple[str, psycopg.Connection],
    column: str,
) -> None:
    runtime_dsn, owner = result_database
    owner.execute(
        sql.SQL("GRANT UPDATE ({}) ON retrieval.retrieval_batch TO retrieval_operator").format(
            sql.Identifier(column)
        )
    )
    try:
        with pytest.raises(RetrievalStoreNotConfigured, match="least-privilege"):
            PostgresRetrievalStore.connect(runtime_dsn)
    finally:
        owner.execute(
            sql.SQL(
                "REVOKE UPDATE ({}) ON retrieval.retrieval_batch FROM retrieval_operator"
            ).format(sql.Identifier(column))
        )
