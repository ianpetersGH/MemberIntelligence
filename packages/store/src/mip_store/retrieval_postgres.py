"""Crash-safe PostgreSQL ledger and result store for retrieval evaluation.

The D2 call-intent/event behavior remains intact.  D3 adds immutable terminal results,
artifact references, usage/cost metrics, and redacted quarantine evidence.  Retention
remains D4.  The store connects only to the dedicated retrieval database and deliberately
has no relationship to the primary :class:`mip_store.postgres.PostgresStore` facade.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Iterator
from urllib.parse import unquote, unquote_plus, urlsplit

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from mip_contracts.ids import RetrievalBatchId, RetrievalCallId
from mip_contracts.privacy import find_contact_details, redact_contact_details
from mip_contracts.retrieval import (
    AdmissionDecision,
    AdmissionOutcome,
    RetrievalAdmissionAudit,
    RetrievalArtifactReference,
    RetrievalArtifactRole,
    RetrievalBatch,
    RetrievalCall,
    RetrievalCallEvent,
    RetrievalCallEventKind,
    RetrievalCallIntent,
    RetrievalCallResult,
    RetrievalCallStatus,
    RetrievalEventOutcome,
    RetrievalExecutionPolicy,
    RetrievalQuarantineRecord,
    RetrievalRedactionRecord,
    RetrievalRequest,
    RetrievalStoreQuarantineRecord,
    RetrievalUsage,
    retrieval_request_checksum,
)
from mip_contracts.retrieval_retention import (
    RetrievalArtifactTombstone,
    RetrievalRetentionCandidates,
    RetrievalRetentionReference,
    retrieval_reference_key,
    retrieval_reference_set_checksum,
)

from .retrieval_migrations import resolve_dsn, schema_state

if TYPE_CHECKING:  # pragma: no cover - typing only
    from psycopg import Connection


class RetrievalStoreNotConfigured(RuntimeError):
    """The retrieval database or runtime principal is unsafe for ledger writes."""


class RetrievalStoreConflict(ValueError):
    """A stable call/event identity is already bound to different durable content."""


_ARTIFACT_RETENTION_LOCK_SEED = 6_572_465_004
_MAX_METADATA_CHARS = 4096


def harden_retrieval_runtime_grants(connection: Connection[Any]) -> None:
    """Narrow D1's bootstrap grants to owned call and batch projection columns.

    D1 installs the tables and a broad bootstrap ``UPDATE`` grant before an owned write
    API exists.  D2 consumes that grant exactly once under the dedicated database-owner
    authority: stable call identity/request columns become unwritable to
    ``retrieval_operator`` while the event transaction retains only the call-header status
    projection it owns.  Runtime connections cannot invoke this helper.
    """
    posture = connection.execute(
        """SELECT current_user=pg_get_userbyid(database.datdba) AS database_owner,
                  marker.marker
             FROM pg_database AS database
             JOIN retrieval.schema_marker AS marker ON marker.singleton
            WHERE database.datname=current_database()"""
    ).fetchone()
    if posture is None or not posture["database_owner"]:
        raise RetrievalStoreNotConfigured(
            "retrieval runtime grant hardening requires the dedicated database owner"
        )
    if posture["marker"] != "MIP_RETRIEVAL_SCHEMA:v1":
        raise RetrievalStoreNotConfigured("retrieval schema marker is missing or incorrect")
    with connection.transaction():
        connection.execute("REVOKE UPDATE ON retrieval.retrieval_call FROM retrieval_operator")
        connection.execute(
            "GRANT UPDATE (status) ON retrieval.retrieval_call TO retrieval_operator"
        )
        connection.execute("REVOKE UPDATE ON retrieval.retrieval_batch FROM retrieval_operator")
        connection.execute(
            """REVOKE UPDATE (
                   batch_id,manifest_checksum,config_version,config_checksum,
                   schema_version,schema_checksum,pricing_version,pricing_checksum,
                   requested_ceiling,policy_id,policy_version,created_at,sealed_at,total_calls,
                   completed_calls,failed_calls,computed_cost,provider_reported_cost
               ) ON retrieval.retrieval_batch FROM retrieval_operator"""
        )
        connection.execute(
            """GRANT UPDATE (
                   completed_calls,failed_calls,computed_cost,provider_reported_cost
               ) ON retrieval.retrieval_batch TO retrieval_operator"""
        )


def _request_checksum(request: RetrievalRequest) -> str:
    """Return the checksum used by the C4 call-intent contract fixtures."""
    return retrieval_request_checksum(request)


def _status_after_event(
    current: RetrievalCallStatus,
    event: RetrievalCallEvent,
) -> RetrievalCallStatus:
    """Project one accepted event onto the mutable call-header status."""
    if event.kind is RetrievalCallEventKind.dispatch:
        return RetrievalCallStatus.dispatched
    if event.kind is RetrievalCallEventKind.timeout:
        return RetrievalCallStatus.outcome_unknown
    if event.kind is RetrievalCallEventKind.reconciliation:
        return RetrievalCallStatus.reconciled
    if event.kind is not RetrievalCallEventKind.terminal:
        return current

    terminal = {
        RetrievalEventOutcome.ok: RetrievalCallStatus.completed,
        RetrievalEventOutcome.provider_failed: RetrievalCallStatus.failed,
        RetrievalEventOutcome.refused: RetrievalCallStatus.failed,
        RetrievalEventOutcome.cancelled: RetrievalCallStatus.cancelled,
        RetrievalEventOutcome.outcome_unknown: RetrievalCallStatus.outcome_unknown,
    }
    assert event.outcome is not None  # enforced by the closed contract model
    return terminal[event.outcome]


def _decoded_layers(value: str) -> tuple[str, ...] | None:
    """Return bounded percent-decoding layers, or fail closed on excessive nesting."""
    layers = [value]
    current = value
    for _depth in range(8):
        expanded = unquote_plus(current)
        if expanded == current:
            return tuple(layers)
        current = expanded
        layers.append(current)
    return None


def _safe_quarantine_text(value: object) -> bool:
    """Inspect raw metadata before serialization, including nested percent encoding."""
    if not isinstance(value, str) or len(value) > _MAX_METADATA_CHARS or not value.strip():
        return False
    layers = _decoded_layers(value)
    return layers is not None and all(
        "http://" not in layer.lower()
        and "https://" not in layer.lower()
        and not find_contact_details(layer)
        for layer in layers
    )


def _metadata_digest(value: str) -> str:
    edge = 128
    material = f"{len(value)}\x1f{value[:edge]}\x1f{value[-edge:]}"
    return sha256(material.encode("utf-8")).hexdigest()[:16]


def _sanitize_quarantine_text(value: object, *, label: str) -> str:
    """Retain safe metadata text, or reduce unsafe text to a digest-only record."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    if len(value) > _MAX_METADATA_CHARS:
        return f"{label} redacted; digest sha256:{_metadata_digest(value)}"
    redacted = redact_contact_details(value, replacement="[contact detail removed]")
    if _safe_quarantine_text(redacted):
        return redacted
    return f"{label} redacted; digest sha256:{_metadata_digest(value)}"


_EMBEDDED_URL = re.compile(r"https?://\S+", re.IGNORECASE)


def _safe_quarantine_url(value: object, *, nesting: int = 0) -> bool:
    """Permit arbitrary hosts, but no contact plaintext in decoded URL material."""
    if not isinstance(value, str) or len(value) > _MAX_METADATA_CHARS or nesting > 4:
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    if parts.username or parts.password:
        return False
    for part, plus in ((parts.path, False), (parts.query, True), (parts.fragment, False)):
        layers = _decoded_layers(part) if plus else _decoded_url_path_layers(part)
        if layers is None:
            return False
        for layer in layers:
            if find_contact_details(layer):
                return False
            if any(
                not _safe_quarantine_url(match.group(0), nesting=nesting + 1)
                for match in _EMBEDDED_URL.finditer(layer)
            ):
                return False
    return True


def _decoded_url_path_layers(value: str) -> tuple[str, ...] | None:
    """Decode a URL path without treating a literal plus as form-space syntax."""
    layers = [value]
    current = value
    for _depth in range(8):
        expanded = unquote(current)
        if expanded == current:
            return tuple(layers)
        current = expanded
        layers.append(current)
    return None


def _preflight_quarantine(
    supplied: RetrievalStoreQuarantineRecord,
) -> RetrievalStoreQuarantineRecord:
    """Rebuild one row without serializing untrusted ``model_construct`` values."""
    try:
        source = supplied.source
        evidence_rows = source.quarantines
        redaction_rows = source.redactions
        if (
            not isinstance(source, (AdmissionDecision, RetrievalAdmissionAudit))
            or not isinstance(evidence_rows, tuple)
            or not isinstance(redaction_rows, tuple)
        ):
            raise TypeError
        if (
            isinstance(source, AdmissionDecision)
            and source.outcome in (AdmissionOutcome.rejected, AdmissionOutcome.rejected.value)
            and source.admitted is not None
        ):
            raise ValueError
        if not _safe_quarantine_text(supplied.quarantine_id) or not _safe_quarantine_text(
            supplied.call_id
        ):
            raise ValueError
        evidence_documents: list[dict[str, object]] = []
        for evidence in evidence_rows:
            if not isinstance(evidence, RetrievalQuarantineRecord):
                raise TypeError
            location = _sanitize_quarantine_text(evidence.location, label="quarantine location")
            detail = _sanitize_quarantine_text(evidence.detail, label="quarantine detail")
            source_url = (
                evidence.source_url
                if evidence.source_url is not None and _safe_quarantine_url(evidence.source_url)
                else None
            )
            evidence_documents.append(
                {
                    "rule": evidence.rule,
                    "location": location,
                    "source_url": source_url,
                    "detail": detail,
                    "retained": evidence.retained,
                    "detected_at": evidence.detected_at,
                }
            )
        redaction_documents: list[dict[str, object]] = []
        for redaction in redaction_rows:
            if not isinstance(redaction, RetrievalRedactionRecord):
                raise TypeError
            redaction_documents.append(
                {
                    "rule": redaction.rule,
                    "location": _sanitize_quarantine_text(
                        redaction.location, label="redaction location"
                    ),
                    "count": redaction.count,
                    "digest": redaction.digest,
                    "disposition": redaction.disposition,
                    "retained": redaction.retained,
                }
            )
        document = {
            "outcome": source.outcome,
            "quarantines": evidence_documents,
            "redactions": redaction_documents,
        }
        safe_source: AdmissionDecision | RetrievalAdmissionAudit
        if source.outcome in (AdmissionOutcome.admitted, AdmissionOutcome.admitted.value):
            safe_source = RetrievalAdmissionAudit.model_validate(document)
        else:
            safe_source = AdmissionDecision.model_validate({**document, "admitted": None})
        return RetrievalStoreQuarantineRecord.model_validate(
            {
                "quarantine_id": supplied.quarantine_id,
                "call_id": supplied.call_id,
                "source": safe_source,
                "recorded_at": supplied.recorded_at,
            }
        )
    except (AttributeError, TypeError, ValueError):
        raise ValueError("quarantine metadata violates the closed redacted schema") from None


def _normalize_quarantines(
    call_id: RetrievalCallId,
    quarantines: tuple[RetrievalStoreQuarantineRecord, ...],
) -> tuple[RetrievalStoreQuarantineRecord, ...]:
    """Validate and reduce quarantine rows to safe evidence-only documents."""
    normalized: list[RetrievalStoreQuarantineRecord] = []
    seen: set[str] = set()
    for supplied in quarantines:
        row = _preflight_quarantine(supplied)
        row_id = str(row.quarantine_id)
        if row_id in seen:
            raise ValueError("quarantine metadata conflicts with an existing identity")
        seen.add(row_id)
        if row.call_id != call_id:
            raise ValueError("quarantine metadata does not reference the result call")
        if not row.source.quarantines and not row.source.redactions:
            raise ValueError("admission audit requires redacted rule evidence")
        if row.source.outcome is AdmissionOutcome.admitted and (
            row.source.quarantines or not row.source.redactions
        ):
            raise ValueError("admitted audit cannot claim quarantine drops")
        normalized.append(row)
    return tuple(sorted(normalized, key=lambda row: (row.recorded_at, str(row.quarantine_id))))


def _validate_artifacts(result: RetrievalCallResult) -> None:
    refs = result.raw_artifacts + result.admitted_artifacts
    if len({ref.artifact_id for ref in refs}) != len(refs):
        raise ValueError("artifact references must have unique identities")
    if any(ref.role is not RetrievalArtifactRole.raw for ref in result.raw_artifacts):
        raise ValueError("raw artifact references require the raw role")
    if any(ref.role is not RetrievalArtifactRole.admitted for ref in result.admitted_artifacts):
        raise ValueError("admitted artifact references require the admitted role")
    if result.outcome is not RetrievalCallStatus.completed and result.admitted_artifacts:
        raise ValueError("only completed calls may reference admitted artifacts")
    if result.outcome is RetrievalCallStatus.completed and not result.admitted_artifacts:
        raise ValueError("completed calls require an admitted artifact reference")


def _validate_dispositions(
    result: RetrievalCallResult,
    quarantines: tuple[RetrievalStoreQuarantineRecord, ...],
) -> None:
    """Bind durable call outcome to the mandatory content-admission disposition."""
    for row in quarantines:
        if row.source.outcome in (AdmissionOutcome.admitted, AdmissionOutcome.quarantined):
            if result.outcome is not RetrievalCallStatus.completed:
                raise ValueError("admission disposition does not match result outcome")
        elif result.outcome is not RetrievalCallStatus.failed:
            raise ValueError("rejected disposition does not match result outcome")


class PostgresRetrievalStore:
    """Dedicated durable retrieval call-intent and event ledger.

    Public methods return only after their transaction commits.  Intent insertions use
    database uniqueness as the concurrency arbiter; event appends lock the call header so
    status projection and immutable history land atomically.
    """

    def __init__(self, connection: Connection[Any]) -> None:
        self._conn = connection

    @classmethod
    def connect(cls, dsn: str | None = None) -> PostgresRetrievalStore:
        """Open a verified, least-privilege runtime connection.

        DDL is never attempted here.  D1's dedicated migration runner must already have
        installed the current schema, and the login must inherit only the managed
        ``retrieval_operator`` authority needed by this ledger.
        """
        connection = psycopg.connect(resolve_dsn(dsn), autocommit=True, row_factory=dict_row)
        try:
            connection.execute("SET TIME ZONE 'UTC'")
            version, pending = schema_state(connection)
            if pending:
                raise RetrievalStoreNotConfigured(
                    f"retrieval schema {version or 'none'} has {len(pending)} pending migration(s)"
                )
            cls._assert_runtime_posture(connection)
            return cls(connection)
        except BaseException:
            connection.close()
            raise

    @classmethod
    def connect_read_only(cls, dsn: str | None = None) -> PostgresRetrievalStore:
        """Open the ordinary hardened runtime login with writes disabled for the session.

        The promotion bridge is intentionally a reader of the retrieval database.  Keeping
        this constructor separate from ``connect`` makes that posture visible at composition
        time and makes an accidental write fail in PostgreSQL, not merely in code review.
        """
        connection = psycopg.connect(resolve_dsn(dsn), autocommit=True, row_factory=dict_row)
        try:
            connection.execute("SET TIME ZONE 'UTC'")
            connection.execute("SET default_transaction_read_only = on")
            setting = connection.execute("SHOW default_transaction_read_only").fetchone()
            if setting is None or str(next(iter(setting.values()))).lower() != "on":
                raise RetrievalStoreNotConfigured(
                    "retrieval promotion session must enforce default_transaction_read_only=on"
                )
            version, pending = schema_state(connection)
            if pending:
                raise RetrievalStoreNotConfigured(
                    f"retrieval schema {version or 'none'} has {len(pending)} pending migration(s)"
                )
            cls._assert_runtime_posture(connection)
            return cls(connection)
        except BaseException:
            connection.close()
            raise

    @contextmanager
    def read_only_transaction(self) -> Iterator[PostgresRetrievalStore]:
        """Yield one repeatable snapshot and prove PostgreSQL applied ``READ ONLY``."""
        with self._conn.transaction():
            self._conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            setting = self._conn.execute("SHOW transaction_read_only").fetchone()
            if setting is None or str(next(iter(setting.values()))).lower() != "on":
                raise RetrievalStoreNotConfigured(
                    "retrieval promotion transaction must be read-only"
                )
            yield self

    @staticmethod
    def _assert_runtime_posture(connection: Connection[Any]) -> None:
        posture = connection.execute(
            """SELECT pg_has_role(current_user, 'retrieval_operator', 'member') AS operator,
                      role.rolsuper, role.rolcreatedb, role.rolcreaterole,
                      role.rolreplication, role.rolbypassrls,
                      has_database_privilege(current_user, current_database(), 'CREATE')
                          AS database_create,
                      has_schema_privilege(current_user, 'retrieval', 'CREATE') AS schema_create,
                      has_table_privilege(current_user,
                          'retrieval.retrieval_call_event','UPDATE,DELETE') AS event_mutation,
                      has_table_privilege(current_user,
                          'retrieval.retrieval_result','UPDATE,DELETE') AS result_mutation,
                      has_table_privilege(current_user,
                          'retrieval.retrieval_quarantine','UPDATE,DELETE')
                          AS quarantine_mutation,
                      has_table_privilege(current_user,
                          'retrieval.retrieval_artifact','UPDATE,DELETE')
                      OR has_table_privilege(current_user,
                          'retrieval.retrieval_artifact_reference','UPDATE,DELETE')
                      OR has_table_privilege(current_user,
                          'retrieval.retrieval_artifact_reference_tombstone','UPDATE,DELETE')
                      OR has_table_privilege(current_user,
                          'retrieval.retrieval_artifact_tombstone','UPDATE,DELETE')
                          AS retention_mutation,
                      has_table_privilege(current_user,
                          'retrieval.retrieval_call','UPDATE') AS call_table_update,
                      has_table_privilege(current_user,
                          'retrieval.retrieval_batch','UPDATE') AS batch_table_update,
                      has_column_privilege(current_user,
                          'retrieval.retrieval_call','status','UPDATE') AS status_update,
                      has_column_privilege(current_user,
                          'retrieval.retrieval_call','call_id','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_call','batch_id','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_call','subject_ref','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_call','repeat_ordinal','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_call','mode','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_call','tier','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_call','request_document','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_call','request_checksum','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_call','idempotency_key','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_call','provider_name','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_call','created_at','UPDATE')
                          AS stable_call_mutation,
                      has_column_privilege(current_user,
                          'retrieval.retrieval_batch','completed_calls','UPDATE')
                      AND has_column_privilege(current_user,
                          'retrieval.retrieval_batch','failed_calls','UPDATE')
                      AND has_column_privilege(current_user,
                          'retrieval.retrieval_batch','computed_cost','UPDATE')
                      AND has_column_privilege(current_user,
                          'retrieval.retrieval_batch','provider_reported_cost','UPDATE')
                          AS batch_projection_update,
                      has_column_privilege(current_user,
                          'retrieval.retrieval_batch','batch_id','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_batch','manifest_checksum','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_batch','config_version','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_batch','config_checksum','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_batch','schema_version','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_batch','schema_checksum','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_batch','pricing_version','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_batch','pricing_checksum','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_batch','requested_ceiling','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_batch','created_at','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_batch','sealed_at','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_batch','total_calls','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_batch','policy_id','UPDATE')
                      OR has_column_privilege(current_user,
                          'retrieval.retrieval_batch','policy_version','UPDATE')
                          AS stable_batch_mutation,
                      has_table_privilege(current_user,
                          'retrieval.execution_policy','UPDATE,DELETE,TRUNCATE')
                      OR EXISTS (
                          SELECT FROM pg_attribute
                          WHERE attrelid='retrieval.execution_policy'::regclass
                            AND attnum > 0 AND NOT attisdropped
                            AND attname <> 'superseded_by'
                            AND has_column_privilege(current_user,attrelid,attnum,'UPDATE')
                      ) AS policy_mutation
                 FROM pg_roles AS role
                WHERE role.rolname=current_user"""
        ).fetchone()
        if posture is None:  # pragma: no cover - current_user always names a role
            raise RetrievalStoreNotConfigured("could not inspect retrieval runtime principal")
        unsafe = (
            not posture["operator"]
            or posture["rolsuper"]
            or posture["rolcreatedb"]
            or posture["rolcreaterole"]
            or posture["rolreplication"]
            or posture["rolbypassrls"]
            or posture["database_create"]
            or posture["schema_create"]
            or posture["event_mutation"]
            or posture["result_mutation"]
            or posture["quarantine_mutation"]
            or posture["retention_mutation"]
            or posture["call_table_update"]
            or posture["batch_table_update"]
            or not posture["status_update"]
            or posture["stable_call_mutation"]
            or not posture["batch_projection_update"]
            or posture["stable_batch_mutation"]
            or posture["policy_mutation"]
        )
        if unsafe:
            raise RetrievalStoreNotConfigured(
                "retrieval runtime must be a hardened least-privilege retrieval_operator member"
            )

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> PostgresRetrievalStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def create_policy(self, policy: RetrievalExecutionPolicy) -> RetrievalExecutionPolicy:
        candidate = RetrievalExecutionPolicy.model_validate(policy.model_dump())
        if candidate.superseded_by is not None:
            raise ValueError("new policy must be active")
        values = candidate.model_dump()
        columns = tuple(values)
        values["provider_set"] = Jsonb(list(candidate.provider_set))
        with self._conn.transaction():
            row = self._conn.execute(
                sql.SQL(
                    "INSERT INTO retrieval.execution_policy ({}) VALUES ({}) ON CONFLICT DO NOTHING RETURNING *"
                ).format(
                    sql.SQL(",").join(map(sql.Identifier, columns)),
                    sql.SQL(",").join(sql.Placeholder() for _ in columns),
                ),
                tuple(values[column] for column in columns),
            ).fetchone()
            if row is not None:
                return RetrievalExecutionPolicy.model_validate(row)
            row = self._fetchone(
                "SELECT * FROM retrieval.execution_policy WHERE policy_id=%s",
                (candidate.policy_id,),
            )
            if row is not None:
                durable = RetrievalExecutionPolicy.model_validate(row)
                if durable.model_dump(exclude={"superseded_by"}) == candidate.model_dump(
                    exclude={"superseded_by"}
                ):
                    return durable
        raise RetrievalStoreConflict("policy identity or cohort version is already bound")

    def active_policy(self, policy_id: str) -> RetrievalExecutionPolicy | None:
        row = self._fetchone(
            "SELECT * FROM retrieval.execution_policy WHERE policy_id=%s AND superseded_by IS NULL",
            (policy_id,),
        )
        return None if row is None else RetrievalExecutionPolicy.model_validate(row)

    def supersede_policy(self, policy_id: str, superseded_by: str) -> RetrievalExecutionPolicy:
        try:
            with self._conn.transaction():
                row = self._conn.execute(
                    "UPDATE retrieval.execution_policy SET superseded_by=%s WHERE policy_id=%s RETURNING *",
                    (superseded_by, policy_id),
                ).fetchone()
                if row is not None:
                    return RetrievalExecutionPolicy.model_validate(row)
        except psycopg.Error as exc:
            raise RetrievalStoreConflict("invalid policy supersession") from exc
        raise RetrievalStoreConflict("policy does not exist")

    def policy(self, policy_id: str) -> RetrievalExecutionPolicy | None:
        """Read authority history without granting execution to retired policies."""
        row = self._fetchone(
            "SELECT * FROM retrieval.execution_policy WHERE policy_id=%s", (policy_id,)
        )
        return None if row is None else RetrievalExecutionPolicy.model_validate(row)

    def create_batch(self, batch: RetrievalBatch) -> RetrievalBatch:
        """Create an exact C4 batch row, or return its exact durable replay."""
        candidate = RetrievalBatch.model_validate(batch.model_dump(mode="python"))
        if candidate.sealed_at is not None and candidate.sealed_at < candidate.created_at:
            raise ValueError("batch seal cannot precede batch creation")
        with self._conn.transaction():
            inserted = self._conn.execute(
                """INSERT INTO retrieval.retrieval_batch (
                       batch_id,manifest_checksum,config_version,config_checksum,
                       schema_version,schema_checksum,pricing_version,pricing_checksum,
                       requested_ceiling,created_at,sealed_at,total_calls,
                       completed_calls,failed_calls,computed_cost,provider_reported_cost,
                       policy_id,policy_version
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT DO NOTHING
                   RETURNING *""",
                (
                    candidate.batch_id,
                    candidate.manifest_checksum,
                    candidate.config_version,
                    candidate.config_checksum,
                    candidate.schema_version,
                    candidate.schema_checksum,
                    candidate.pricing_version,
                    candidate.pricing_checksum,
                    candidate.requested_ceiling,
                    candidate.created_at,
                    candidate.sealed_at,
                    candidate.total_calls,
                    candidate.completed_calls,
                    candidate.failed_calls,
                    candidate.computed_cost,
                    candidate.provider_reported_cost,
                    candidate.policy_id,
                    candidate.policy_version,
                ),
            ).fetchone()
            if inserted is not None:
                return self._batch_from_row(inserted)
            existing = self._fetchone(
                "SELECT * FROM retrieval.retrieval_batch WHERE batch_id=%s",
                (candidate.batch_id,),
            )
            if existing is not None:
                durable = self._batch_from_row(existing)
                projection_fields = {
                    "completed_calls",
                    "failed_calls",
                    "computed_cost",
                    "provider_reported_cost",
                }
                if durable.model_dump(exclude=projection_fields) == candidate.model_dump(
                    exclude=projection_fields
                ):
                    return durable
        raise RetrievalStoreConflict("batch identity is already bound to different content")

    def batch(self, batch_id: RetrievalBatchId) -> RetrievalBatch | None:
        row = self._fetchone(
            "SELECT * FROM retrieval.retrieval_batch WHERE batch_id=%s", (batch_id,)
        )
        return None if row is None else self._batch_from_row(row)

    def batch_calls(self, batch_id: RetrievalBatchId) -> tuple[RetrievalCall, ...]:
        """List one batch's calls in stable lifecycle order for redacted status."""

        rows = self._fetchall(
            """SELECT * FROM retrieval.retrieval_call
                WHERE batch_id=%s ORDER BY created_at,call_id""",
            (batch_id,),
        )
        return tuple(self._call_from_row(row) for row in rows)

    def append_call_intent(
        self,
        intent: RetrievalCallIntent,
        request: RetrievalRequest,
    ) -> RetrievalCall:
        """Commit a stable intent before dispatch, or return its exact durable replay.

        ``ON CONFLICT DO NOTHING`` lets all three unique keys arbitrate concurrent writers.
        The following read occurs after a conflicting inserter commits and accepts only an
        exact immutable replay; crossed call IDs, identity triples, or idempotency keys are
        conflicts rather than aliases.
        """
        self._validate_intent_request(intent, request)
        request_document = request.model_dump(mode="json")
        with self._conn.transaction():
            inserted = self._conn.execute(
                """INSERT INTO retrieval.retrieval_call (
                       call_id,batch_id,subject_ref,repeat_ordinal,mode,tier,
                       request_document,request_checksum,idempotency_key,provider_name,created_at
                   ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT DO NOTHING
                   RETURNING *""",
                (
                    intent.call_id,
                    intent.batch_id,
                    intent.subject_ref,
                    intent.repeat_ordinal,
                    intent.mode.value,
                    intent.tier.value,
                    Jsonb(request_document),
                    intent.request_checksum,
                    intent.idempotency_key,
                    intent.provider_name,
                    intent.created_at,
                ),
            ).fetchone()
            if inserted is not None:
                return self._call_from_row(inserted)

            candidates = self._fetchall(
                """SELECT * FROM retrieval.retrieval_call
                    WHERE call_id=%s
                       OR (batch_id=%s AND subject_ref=%s AND repeat_ordinal=%s)
                       OR idempotency_key=%s
                    ORDER BY call_id""",
                (
                    intent.call_id,
                    intent.batch_id,
                    intent.subject_ref,
                    intent.repeat_ordinal,
                    intent.idempotency_key,
                ),
            )
            for row in candidates:
                if self._row_matches_intent(row, intent, request_document):
                    return self._call_from_row(row)
        raise RetrievalStoreConflict(
            "call intent identity or idempotency key is already bound to different content"
        )

    def append_call_event(self, event: RetrievalCallEvent) -> RetrievalCallEvent:
        """Append one immutable event and atomically project its call status."""
        with self._conn.transaction():
            call_row = self._fetchone(
                "SELECT * FROM retrieval.retrieval_call WHERE call_id=%s FOR UPDATE",
                (event.call_id,),
            )
            if call_row is None:
                raise ValueError(f"unknown retrieval call {event.call_id!r}")
            duplicate = self._fetchone(
                "SELECT event_id FROM retrieval.retrieval_call_event WHERE event_id=%s",
                (event.event_id,),
            )
            if duplicate is not None:
                raise RetrievalStoreConflict(f"event {event.event_id!r} is already durable")

            history = self._fetchall(
                """SELECT * FROM retrieval.retrieval_call_event
                    WHERE call_id=%s ORDER BY occurred_at,event_id""",
                (event.call_id,),
            )
            current = RetrievalCallStatus(call_row["status"])
            self._validate_event_append(call_row, current, history, event)
            next_status = _status_after_event(current, event)

            try:
                self._conn.execute(
                    """INSERT INTO retrieval.retrieval_call_event (
                           event_id,call_id,kind,occurred_at,provider_run_id,
                           provider_request_id,outcome,payload_artifact_id
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        event.event_id,
                        event.call_id,
                        event.kind.value,
                        event.occurred_at,
                        event.provider_run_id,
                        event.provider_request_id,
                        event.outcome.value if event.outcome is not None else None,
                        event.payload_artifact_id,
                    ),
                )
            except psycopg.errors.UniqueViolation as exc:
                if exc.diag.constraint_name == "retrieval_call_event_pkey":
                    raise RetrievalStoreConflict(
                        f"event {event.event_id!r} is already durable"
                    ) from exc
                raise
            if next_status is not current:
                self._conn.execute(
                    "UPDATE retrieval.retrieval_call SET status=%s WHERE call_id=%s",
                    (next_status.value, event.call_id),
                )
        return event

    def finish_call(
        self,
        event: RetrievalCallEvent,
        result: RetrievalCallResult,
        quarantines: tuple[RetrievalStoreQuarantineRecord, ...] = (),
    ) -> RetrievalCallResult:
        """Commit terminal status and its captured result together."""
        if event.kind is not RetrievalCallEventKind.terminal or event.call_id != result.call_id:
            raise ValueError("terminal event and result must identify the same call")
        with self._conn.transaction():
            self.append_call_event(event)
            return self.record_result(result, quarantines)

    def record_result(
        self,
        result: RetrievalCallResult,
        quarantines: tuple[RetrievalStoreQuarantineRecord, ...] = (),
    ) -> RetrievalCallResult:
        """Atomically append one immutable result and its redacted quarantine evidence.

        Exact retries are idempotent.  A call/result/quarantine identity rebound to any
        different content is a conflict.  The call-header lock serializes concurrent
        writers, and every validation happens before the first insert so an unsafe
        quarantine rolls back the complete operation.
        """
        if not isinstance(result.result_id, str) or not result.result_id.strip():
            raise ValueError("retrieval result identity must be a non-empty string")
        candidate = RetrievalCallResult.model_validate(result.model_dump(mode="python"))
        _validate_artifacts(candidate)
        safe_quarantines = _normalize_quarantines(candidate.call_id, quarantines)
        _validate_dispositions(candidate, safe_quarantines)
        try:
            with self._conn.transaction():
                call_row = self._fetchone(
                    "SELECT * FROM retrieval.retrieval_call WHERE call_id=%s FOR UPDATE",
                    (candidate.call_id,),
                )
                if call_row is None:
                    raise ValueError("retrieval result references an unknown call")
                history = self._fetchall(
                    """SELECT * FROM retrieval.retrieval_call_event
                        WHERE call_id=%s ORDER BY occurred_at,event_id""",
                    (candidate.call_id,),
                )
                self._validate_result_against_call(candidate, call_row, history)
                self._validate_quarantine_chronology(call_row, history, safe_quarantines)

                existing_rows = self._fetchall(
                    """SELECT * FROM retrieval.retrieval_result
                        WHERE call_id=%s OR result_id=%s ORDER BY result_id""",
                    (candidate.call_id, candidate.result_id),
                )
                if existing_rows:
                    existing = self._result_from_row(existing_rows[0])
                    existing_quarantines = self._quarantine_rows(candidate.call_id)
                    if (
                        len(existing_rows) == 1
                        and existing == candidate
                        and existing_quarantines == safe_quarantines
                    ):
                        return existing
                    raise RetrievalStoreConflict(
                        "retrieval result identity is already bound to different content"
                    )

                quarantine_ids = tuple(str(row.quarantine_id) for row in safe_quarantines)
                if quarantine_ids:
                    collision = self._conn.execute(
                        """SELECT 1 FROM retrieval.retrieval_quarantine
                            WHERE quarantine_id=ANY(%s) LIMIT 1""",
                        (list(quarantine_ids),),
                    ).fetchone()
                    if collision is not None:
                        raise RetrievalStoreConflict(
                            "quarantine metadata conflicts with an existing identity"
                        )

                self._conn.execute(
                    """INSERT INTO retrieval.retrieval_result (
                           result_id,call_id,outcome,requests,billable_units,
                           configured_price,computed_cost,provider_reported_cost,
                           raw_artifacts,admitted_artifacts,provider_run_id,
                           provider_request_id,recorded_at
                       ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        candidate.result_id,
                        candidate.call_id,
                        candidate.outcome.value,
                        candidate.usage.requests,
                        candidate.usage.billable_units,
                        candidate.usage.configured_price,
                        candidate.usage.computed_cost,
                        candidate.usage.provider_reported_cost,
                        Jsonb([row.model_dump(mode="json") for row in candidate.raw_artifacts]),
                        Jsonb(
                            [row.model_dump(mode="json") for row in candidate.admitted_artifacts]
                        ),
                        candidate.provider_run_id,
                        candidate.provider_request_id,
                        candidate.recorded_at,
                    ),
                )
                self._index_artifact_references(candidate)
                for row in safe_quarantines:
                    self._conn.execute(
                        """INSERT INTO retrieval.retrieval_quarantine (
                               quarantine_id,call_id,admission_outcome,
                               source_document,recorded_at
                           ) VALUES (%s,%s,%s,%s,%s)""",
                        (
                            row.quarantine_id,
                            row.call_id,
                            row.source.outcome.value,
                            Jsonb(row.source.model_dump(mode="json", exclude={"admitted"})),
                            row.recorded_at,
                        ),
                    )

                completed = int(candidate.outcome is RetrievalCallStatus.completed)
                failed = int(
                    candidate.outcome in (RetrievalCallStatus.failed, RetrievalCallStatus.cancelled)
                )
                self._conn.execute(
                    """UPDATE retrieval.retrieval_batch
                          SET completed_calls=completed_calls+%s,
                              failed_calls=failed_calls+%s,
                              computed_cost=computed_cost+%s,
                              provider_reported_cost=CASE
                                  WHEN %s::numeric IS NULL THEN provider_reported_cost
                                  ELSE COALESCE(provider_reported_cost,0)+%s
                              END
                        WHERE batch_id=%s""",
                    (
                        completed,
                        failed,
                        candidate.usage.computed_cost,
                        candidate.usage.provider_reported_cost,
                        candidate.usage.provider_reported_cost,
                        call_row["batch_id"],
                    ),
                )
        except psycopg.errors.UniqueViolation as exc:
            raise RetrievalStoreConflict(
                "retrieval result or quarantine identity is already durable"
            ) from exc
        return candidate

    def call(self, call_id: RetrievalCallId) -> RetrievalCall | None:
        row = self._fetchone("SELECT * FROM retrieval.retrieval_call WHERE call_id=%s", (call_id,))
        return None if row is None else self._call_from_row(row)

    def call_events(self, call_id: RetrievalCallId) -> tuple[RetrievalCallEvent, ...]:
        rows = self._fetchall(
            """SELECT * FROM retrieval.retrieval_call_event
                WHERE call_id=%s ORDER BY occurred_at,event_id""",
            (call_id,),
        )
        return tuple(self._event_from_row(row) for row in rows)

    def call_result(self, call_id: RetrievalCallId) -> RetrievalCallResult | None:
        row = self._fetchone(
            "SELECT * FROM retrieval.retrieval_result WHERE call_id=%s", (call_id,)
        )
        return None if row is None else self._result_from_row(row)

    def quarantine_records(
        self, call_id: RetrievalCallId
    ) -> tuple[RetrievalStoreQuarantineRecord, ...]:
        return tuple(
            row
            for row in self._quarantine_rows(call_id)
            if row.source.outcome is not AdmissionOutcome.admitted
        )

    def quarantine_count(self, call_id: RetrievalCallId) -> int:
        """Count quarantines without selecting or decoding their redacted content."""
        row = self._fetchone(
            "SELECT count(*) AS quarantine_count "
            "FROM retrieval.retrieval_quarantine "
            "WHERE call_id=%s AND admission_outcome<>'admitted'",
            (call_id,),
        )
        if row is None:
            raise RetrievalStoreConflict("retrieval quarantine count query returned no row")
        return int(row["quarantine_count"])

    def quarantine_total(self) -> int:
        """Count all adverse rows for #617's replay handoff, without reading content."""
        row = self._fetchone(
            "SELECT count(*) AS quarantine_count "
            "FROM retrieval.retrieval_quarantine "
            "WHERE admission_outcome<>'admitted'"
        )
        if row is None:
            raise RetrievalStoreConflict("retrieval quarantine total query returned no row")
        return int(row["quarantine_count"])

    def admission_audit_records(
        self, call_id: RetrievalCallId
    ) -> tuple[RetrievalStoreQuarantineRecord, ...]:
        """Return every metadata-only admission audit, including admitted redactions."""
        return self._quarantine_rows(call_id)

    def calls_requiring_reconciliation(
        self, batch_id: RetrievalBatchId
    ) -> tuple[RetrievalCall, ...]:
        """Return uncertain calls only when a durable provider identifier is known."""
        rows = self._fetchall(
            """SELECT call.* FROM retrieval.retrieval_call AS call
                WHERE call.batch_id=%s
                  AND call.status IN ('outcome_unknown','reconciled')
                  AND EXISTS (
                      SELECT 1 FROM retrieval.retrieval_call_event AS event
                       WHERE event.call_id=call.call_id
                         AND (event.provider_run_id IS NOT NULL
                              OR event.provider_request_id IS NOT NULL)
                  )
                ORDER BY call.created_at,call.call_id""",
            (batch_id,),
        )
        return tuple(self._call_from_row(row) for row in rows)

    def retention_candidates(self, *, cutoff: datetime) -> RetrievalRetentionCandidates:
        """Return a deterministic snapshot of non-tombstoned artifact references."""

        if cutoff.tzinfo is None:
            raise ValueError("retrieval retention cutoff must be timezone-aware")
        rows = self._fetchall(
            """SELECT reference.reference_key,reference.checksum,reference.role,
                      reference.referenced_at
                 FROM retrieval.retrieval_artifact_reference AS reference
                 LEFT JOIN retrieval.retrieval_artifact_reference_tombstone AS tombstone
                   ON tombstone.reference_key=reference.reference_key
                WHERE tombstone.reference_key IS NULL
                ORDER BY reference.checksum,reference.referenced_at,reference.reference_key"""
        )
        active = tuple(
            RetrievalRetentionReference(
                reference_key=str(row["reference_key"]).strip(),
                checksum=str(row["checksum"]).strip(),
                role=row["role"],
                referenced_at=row["referenced_at"],
            )
            for row in rows
        )
        return RetrievalRetentionCandidates(
            cutoff=cutoff,
            active_references=active,
            eligible_references=tuple(row for row in active if row.referenced_at < cutoff),
        )

    def tombstone_retention_artifact(
        self,
        checksum: str,
        *,
        expected_reference_keys: tuple[str, ...],
        cutoff: datetime,
        tombstoned_at: datetime,
    ) -> RetrievalArtifactTombstone:
        """Lock one checksum, recheck exact liveness, and append its tombstones."""

        expected = tuple(sorted(expected_reference_keys))
        if expected != expected_reference_keys or len(set(expected)) != len(expected):
            raise ValueError("expected retrieval reference keys must be unique and sorted")
        candidate = RetrievalArtifactTombstone(
            checksum=checksum,
            cutoff=cutoff,
            tombstoned_at=tombstoned_at,
            reference_count=len(expected),
            reference_set_checksum=retrieval_reference_set_checksum(expected),
        )
        try:
            with self._conn.transaction():
                # Runtime intentionally has no UPDATE privilege over immutable
                # artifact rows.  A transaction-scoped advisory lock serializes the
                # retention tombstone with result-reference appends for this checksum.
                self._lock_artifact_retention_checksum(candidate.checksum)
                self._conn.execute(
                    """INSERT INTO retrieval.retrieval_artifact (checksum,first_observed_at)
                       VALUES (%s,%s) ON CONFLICT (checksum) DO NOTHING""",
                    (candidate.checksum, tombstoned_at),
                )
                existing = self._fetchone(
                    "SELECT * FROM retrieval.retrieval_artifact_tombstone WHERE checksum=%s",
                    (candidate.checksum,),
                )
                if existing is not None:
                    return self._artifact_tombstone_from_row(existing)
                rows = self._fetchall(
                    """SELECT reference.reference_key,reference.referenced_at
                         FROM retrieval.retrieval_artifact_reference AS reference
                         LEFT JOIN retrieval.retrieval_artifact_reference_tombstone AS tombstone
                           ON tombstone.reference_key=reference.reference_key
                        WHERE reference.checksum=%s AND tombstone.reference_key IS NULL
                        ORDER BY reference.reference_key""",
                    (candidate.checksum,),
                )
                live = tuple(str(row["reference_key"]).strip() for row in rows)
                if live != expected:
                    raise RetrievalStoreConflict(
                        "retrieval artifact liveness changed during retention"
                    )
                if any(row["referenced_at"] >= cutoff for row in rows):
                    raise ValueError(
                        "active retrieval artifact references are not retention-eligible"
                    )
                for reference_key in live:
                    self._conn.execute(
                        """INSERT INTO retrieval.retrieval_artifact_reference_tombstone
                               (reference_key,checksum,reason,cutoff,tombstoned_at)
                           VALUES (%s,%s,%s,%s,%s)""",
                        (
                            reference_key,
                            candidate.checksum,
                            candidate.reason.value,
                            cutoff,
                            tombstoned_at,
                        ),
                    )
                self._conn.execute(
                    """INSERT INTO retrieval.retrieval_artifact_tombstone
                           (checksum,reason,cutoff,tombstoned_at,reference_count,
                            reference_set_checksum)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
                    (
                        candidate.checksum,
                        candidate.reason.value,
                        cutoff,
                        tombstoned_at,
                        candidate.reference_count,
                        candidate.reference_set_checksum,
                    ),
                )
        except psycopg.errors.UniqueViolation as exc:
            raise RetrievalStoreConflict(
                "retrieval artifact or reference tombstone is already durable"
            ) from exc
        return candidate

    def _index_artifact_references(self, result: RetrievalCallResult) -> None:
        """Bind D3 references to tombstone arbitration in the result transaction."""

        references = result.raw_artifacts + result.admitted_artifacts
        for checksum in sorted({reference.checksum for reference in references}):
            self._lock_artifact_retention_checksum(checksum)
            self._conn.execute(
                """INSERT INTO retrieval.retrieval_artifact (checksum,first_observed_at)
                   VALUES (%s,%s) ON CONFLICT (checksum) DO NOTHING""",
                (checksum, result.recorded_at),
            )
            if (
                self._fetchone(
                    "SELECT checksum FROM retrieval.retrieval_artifact_tombstone WHERE checksum=%s",
                    (checksum,),
                )
                is not None
            ):
                raise ValueError("retrieval artifact is retention-tombstoned")
        for reference in references:
            self._conn.execute(
                """INSERT INTO retrieval.retrieval_artifact_reference
                       (reference_key,result_id,artifact_id,role,checksum,byte_size,referenced_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (
                    retrieval_reference_key(
                        str(result.result_id),
                        reference.artifact_id,
                        reference.role,
                        reference.checksum,
                    ),
                    result.result_id,
                    reference.artifact_id,
                    reference.role.value,
                    reference.checksum,
                    reference.byte_size,
                    result.recorded_at,
                ),
            )

    def _lock_artifact_retention_checksum(self, checksum: str) -> None:
        """Serialize one immutable artifact's result and retention transitions.

        ``SELECT .. FOR UPDATE`` would require mutable-table authority.  The runtime
        principal is deliberately denied that capability, so this dedicated advisory
        key carries the short-lived arbitration lock instead.
        """

        self._conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, %s))",
            (checksum, _ARTIFACT_RETENTION_LOCK_SEED),
        ).fetchone()

    @staticmethod
    def _validate_intent_request(
        intent: RetrievalCallIntent,
        request: RetrievalRequest,
    ) -> None:
        mismatches: list[str] = []
        if intent.mode is not request.mode:
            mismatches.append("mode")
        if intent.tier is not request.tier:
            mismatches.append("tier")
        if intent.idempotency_key != request.idempotency_key:
            mismatches.append("idempotency_key")
        if intent.request_checksum != _request_checksum(request):
            mismatches.append("request_checksum")
        if mismatches:
            raise ValueError("call intent does not match request: " + ", ".join(mismatches))

    @staticmethod
    def _row_matches_intent(
        row: dict[str, Any],
        intent: RetrievalCallIntent,
        request_document: dict[str, Any],
    ) -> bool:
        return (
            row["call_id"] == intent.call_id
            and row["batch_id"] == intent.batch_id
            and row["subject_ref"] == intent.subject_ref
            and row["repeat_ordinal"] == intent.repeat_ordinal
            and row["mode"] == intent.mode.value
            and row["tier"] == intent.tier.value
            and row["request_document"] == request_document
            and str(row["request_checksum"]).strip() == intent.request_checksum
            and row["idempotency_key"] == intent.idempotency_key
            and row["provider_name"] == intent.provider_name
            and row["created_at"] == intent.created_at
        )

    @staticmethod
    def _validate_event_append(
        call_row: dict[str, Any],
        current: RetrievalCallStatus,
        history: list[dict[str, Any]],
        event: RetrievalCallEvent,
    ) -> None:
        terminal_statuses = {
            RetrievalCallStatus.completed,
            RetrievalCallStatus.failed,
            RetrievalCallStatus.cancelled,
        }
        if current in terminal_statuses:
            raise RetrievalStoreConflict("a terminal retrieval call cannot accept more events")
        if event.occurred_at < call_row["created_at"]:
            raise ValueError("call event cannot precede its durable intent")
        if history and event.occurred_at <= history[-1]["occurred_at"]:
            raise ValueError("call event time must strictly increase in append order")

        allowed: dict[RetrievalCallEventKind, set[RetrievalCallStatus]] = {
            RetrievalCallEventKind.call_intent: {RetrievalCallStatus.intent_recorded},
            RetrievalCallEventKind.dispatch: {RetrievalCallStatus.intent_recorded},
            RetrievalCallEventKind.poll: {
                RetrievalCallStatus.dispatched,
                RetrievalCallStatus.outcome_unknown,
                RetrievalCallStatus.reconciled,
            },
            RetrievalCallEventKind.provider_id_observed: {
                RetrievalCallStatus.dispatched,
                RetrievalCallStatus.outcome_unknown,
                RetrievalCallStatus.reconciled,
            },
            RetrievalCallEventKind.timeout: {RetrievalCallStatus.dispatched},
            RetrievalCallEventKind.reconciliation: {
                RetrievalCallStatus.outcome_unknown,
                RetrievalCallStatus.reconciled,
            },
            RetrievalCallEventKind.terminal: {
                RetrievalCallStatus.dispatched,
                RetrievalCallStatus.outcome_unknown,
                RetrievalCallStatus.reconciled,
            },
        }
        if current not in allowed[event.kind]:
            raise ValueError(
                f"{event.kind.value} event is invalid while call status is {current.value}"
            )
        if event.kind is RetrievalCallEventKind.call_intent and history:
            raise ValueError("call_intent must be the first lifecycle event")
        if event.kind is RetrievalCallEventKind.timeout and (
            event.outcome is not RetrievalEventOutcome.outcome_unknown
        ):
            raise ValueError("timeout events require the outcome_unknown outcome")
        if event.kind is RetrievalCallEventKind.terminal and any(
            row["kind"] == RetrievalCallEventKind.terminal.value for row in history
        ):
            raise RetrievalStoreConflict("a retrieval call may have at most one terminal event")

        for field in ("provider_run_id", "provider_request_id"):
            observed = {row[field] for row in history if row[field] is not None}
            supplied = getattr(event, field)
            if supplied is not None and observed and supplied not in observed:
                raise RetrievalStoreConflict(f"{field} cannot change once observed")

    @staticmethod
    def _validate_result_against_call(
        result: RetrievalCallResult,
        call_row: dict[str, Any],
        history: list[dict[str, Any]],
    ) -> None:
        if RetrievalCallStatus(call_row["status"]) is not result.outcome:
            raise ValueError("retrieval result disposition does not match terminal call state")
        terminal_times = [
            row["occurred_at"]
            for row in history
            if row["kind"] == RetrievalCallEventKind.terminal.value
        ]
        lifecycle_start = max([call_row["created_at"], *terminal_times])
        if result.recorded_at < lifecycle_start:
            raise ValueError("retrieval result cannot precede its terminal lifecycle")
        for field in ("provider_run_id", "provider_request_id"):
            supplied = getattr(result, field)
            if supplied is None:
                continue
            observed = {row[field] for row in history if row[field] is not None}
            if supplied not in observed:
                raise ValueError("retrieval result references an unobserved provider identifier")

    @staticmethod
    def _validate_quarantine_chronology(
        call_row: dict[str, Any],
        history: list[dict[str, Any]],
        quarantines: tuple[RetrievalStoreQuarantineRecord, ...],
    ) -> None:
        terminal_times = [
            row["occurred_at"]
            for row in history
            if row["kind"] == RetrievalCallEventKind.terminal.value
        ]
        lifecycle_start = max([call_row["created_at"], *terminal_times])
        if any(row.recorded_at < lifecycle_start for row in quarantines):
            raise ValueError("quarantine metadata cannot precede its terminal lifecycle")

    @staticmethod
    def _batch_from_row(row: dict[str, Any]) -> RetrievalBatch:
        return RetrievalBatch(
            batch_id=row["batch_id"],
            manifest_checksum=str(row["manifest_checksum"]).strip(),
            config_version=row["config_version"],
            config_checksum=str(row["config_checksum"]).strip(),
            pricing_version=row["pricing_version"],
            pricing_checksum=str(row["pricing_checksum"]).strip(),
            schema_version=row["schema_version"],
            schema_checksum=str(row["schema_checksum"]).strip(),
            requested_ceiling=row["requested_ceiling"],
            policy_id=row["policy_id"],
            policy_version=row["policy_version"],
            created_at=row["created_at"],
            sealed_at=row["sealed_at"],
            total_calls=row["total_calls"],
            completed_calls=row["completed_calls"],
            failed_calls=row["failed_calls"],
            computed_cost=row["computed_cost"],
            provider_reported_cost=row["provider_reported_cost"],
        )

    @staticmethod
    def _call_from_row(row: dict[str, Any]) -> RetrievalCall:
        request = RetrievalRequest.model_validate(row["request_document"])
        if retrieval_request_checksum(request) != str(row["request_checksum"]).strip():
            raise RetrievalStoreConflict(
                "durable retrieval request checksum does not match its sealed document"
            )
        return RetrievalCall(
            call_id=row["call_id"],
            batch_id=row["batch_id"],
            subject_ref=row["subject_ref"],
            repeat_ordinal=row["repeat_ordinal"],
            request=request,
            status=row["status"],
            provider_name=row["provider_name"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _event_from_row(row: dict[str, Any]) -> RetrievalCallEvent:
        return RetrievalCallEvent(
            event_id=row["event_id"],
            call_id=row["call_id"],
            kind=row["kind"],
            occurred_at=row["occurred_at"],
            provider_run_id=row["provider_run_id"],
            provider_request_id=row["provider_request_id"],
            outcome=row["outcome"],
            payload_artifact_id=row["payload_artifact_id"],
        )

    @staticmethod
    def _result_from_row(row: dict[str, Any]) -> RetrievalCallResult:
        return RetrievalCallResult(
            result_id=row["result_id"],
            call_id=row["call_id"],
            outcome=row["outcome"],
            usage=RetrievalUsage(
                requests=row["requests"],
                billable_units=row["billable_units"],
                configured_price=row["configured_price"],
                computed_cost=row["computed_cost"],
                provider_reported_cost=row["provider_reported_cost"],
            ),
            raw_artifacts=tuple(
                RetrievalArtifactReference.model_validate(value) for value in row["raw_artifacts"]
            ),
            admitted_artifacts=tuple(
                RetrievalArtifactReference.model_validate(value)
                for value in row["admitted_artifacts"]
            ),
            provider_run_id=row["provider_run_id"],
            provider_request_id=row["provider_request_id"],
            recorded_at=row["recorded_at"],
        )

    @staticmethod
    def _artifact_tombstone_from_row(row: dict[str, Any]) -> RetrievalArtifactTombstone:
        return RetrievalArtifactTombstone(
            checksum=str(row["checksum"]).strip(),
            reason=row["reason"],
            cutoff=row["cutoff"],
            tombstoned_at=row["tombstoned_at"],
            reference_count=row["reference_count"],
            reference_set_checksum=str(row["reference_set_checksum"]).strip(),
        )

    def _quarantine_rows(
        self, call_id: RetrievalCallId
    ) -> tuple[RetrievalStoreQuarantineRecord, ...]:
        rows = self._fetchall(
            """SELECT * FROM retrieval.retrieval_quarantine
                WHERE call_id=%s ORDER BY recorded_at,quarantine_id""",
            (call_id,),
        )
        loaded: list[RetrievalStoreQuarantineRecord] = []
        for row in rows:
            source: AdmissionDecision | RetrievalAdmissionAudit
            try:
                source = AdmissionDecision.model_validate(row["source_document"])
            except (TypeError, ValueError):
                try:
                    source = RetrievalAdmissionAudit.model_validate(row["source_document"])
                except (TypeError, ValueError):
                    raise ValueError(
                        "durable admission audit violates the redacted schema"
                    ) from None
            if row["admission_outcome"] != source.outcome.value or (
                isinstance(source, AdmissionDecision) and source.admitted is not None
            ):
                raise ValueError("durable quarantine metadata violates the redacted schema")
            loaded.append(
                RetrievalStoreQuarantineRecord(
                    quarantine_id=row["quarantine_id"],
                    call_id=row["call_id"],
                    source=source,
                    recorded_at=row["recorded_at"],
                )
            )
        return _normalize_quarantines(call_id, tuple(loaded))

    def _fetchone(self, statement: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        return self._conn.execute(statement, params).fetchone()  # type: ignore[return-value]

    def _fetchall(self, statement: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        return self._conn.execute(statement, params).fetchall()  # type: ignore[return-value]


def open_retrieval_store(dsn: str | None = None) -> PostgresRetrievalStore:
    """Open only the dedicated retrieval evaluation store."""
    return PostgresRetrievalStore.connect(dsn)


__all__ = [
    "PostgresRetrievalStore",
    "RetrievalStoreConflict",
    "RetrievalStoreNotConfigured",
    "harden_retrieval_runtime_grants",
    "open_retrieval_store",
]
