"""Thread-safe in-memory implementation of the dedicated retrieval store.

This fake mirrors the durable D2/D3 lifecycle closely enough that callers can run the
same conformance and adversarial suites without a Postgres process.  Stored values are
defensively reconstructed on every boundary: Pydantic's frozen models prevent attribute
assignment, but some of their JSON-shaped members are mutable containers.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from threading import RLock
from typing import Any, Iterator, TypeVar
from urllib.parse import unquote, unquote_plus, urlsplit

from mip_contracts.privacy import find_contact_details, redact_contact_details
from mip_contracts.retrieval import (
    AdmissionDecision,
    AdmissionOutcome,
    RetrievalAdmissionAudit,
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
    retrieval_request_checksum,
)
from mip_contracts.retrieval_retention import (
    RetrievalArtifactTombstone,
    RetrievalRetentionCandidates,
    RetrievalRetentionReference,
    retrieval_reference_key,
    retrieval_reference_set_checksum,
)

_ModelT = TypeVar("_ModelT")
_MAX_METADATA_CHARS = 4096


def _clone(model_type: type[_ModelT], value: Any) -> _ModelT:
    """Revalidate and detach one contract model from caller-owned containers."""
    return model_type.model_validate(value.model_dump(mode="python"))  # type: ignore[attr-defined,no-any-return]


def _request_checksum(request: RetrievalRequest) -> str:
    return retrieval_request_checksum(request)


def _status_after_event(
    current: RetrievalCallStatus,
    event: RetrievalCallEvent,
) -> RetrievalCallStatus:
    if event.kind is RetrievalCallEventKind.dispatch:
        return RetrievalCallStatus.dispatched
    if event.kind is RetrievalCallEventKind.timeout:
        return RetrievalCallStatus.outcome_unknown
    if event.kind is RetrievalCallEventKind.reconciliation:
        return RetrievalCallStatus.reconciled
    if event.kind is not RetrievalCallEventKind.terminal:
        return current
    assert event.outcome is not None
    return {
        RetrievalEventOutcome.ok: RetrievalCallStatus.completed,
        RetrievalEventOutcome.provider_failed: RetrievalCallStatus.failed,
        RetrievalEventOutcome.refused: RetrievalCallStatus.failed,
        RetrievalEventOutcome.cancelled: RetrievalCallStatus.cancelled,
        RetrievalEventOutcome.outcome_unknown: RetrievalCallStatus.outcome_unknown,
    }[event.outcome]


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
    """A source URL is safe only when decoded path/query/fragment carry no contact text."""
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
    call_id: str,
    quarantines: tuple[RetrievalStoreQuarantineRecord, ...],
) -> tuple[RetrievalStoreQuarantineRecord, ...]:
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


class InMemoryRetrievalStore:
    """An isolated, immutable-history retrieval store for tests and local composition."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._batches: dict[str, RetrievalBatch] = {}
        self._policies: dict[str, RetrievalExecutionPolicy] = {}
        self._calls: dict[str, RetrievalCall] = {}
        self._events: dict[str, RetrievalCallEvent] = {}
        self._results: dict[str, RetrievalCallResult] = {}
        self._result_ids: dict[str, str] = {}
        self._quarantines: dict[str, RetrievalStoreQuarantineRecord] = {}
        self._artifact_tombstones: dict[str, RetrievalArtifactTombstone] = {}
        self._reference_tombstones: set[str] = set()

    def create_policy(self, policy: RetrievalExecutionPolicy) -> RetrievalExecutionPolicy:
        candidate = _clone(RetrievalExecutionPolicy, policy)
        if candidate.superseded_by is not None:
            raise ValueError("new policy must be active")
        with self._lock:
            existing = self._policies.get(candidate.policy_id)
            if existing is not None:
                if existing.model_dump(exclude={"superseded_by"}) != candidate.model_dump(
                    exclude={"superseded_by"}
                ):
                    raise ValueError("policy identity is already bound")
                return _clone(RetrievalExecutionPolicy, existing)
            if any(
                row.cohort_scope_checksum == candidate.cohort_scope_checksum
                and row.policy_version == candidate.policy_version
                for row in self._policies.values()
            ):
                raise ValueError("cohort policy version is already bound")
            self._policies[candidate.policy_id] = candidate
            return _clone(RetrievalExecutionPolicy, candidate)

    def active_policy(self, policy_id: str) -> RetrievalExecutionPolicy | None:
        with self._lock:
            policy = self._policies.get(policy_id)
            if policy is None or policy.superseded_by is not None:
                return None
            return _clone(RetrievalExecutionPolicy, policy)

    def policy(self, policy_id: str) -> RetrievalExecutionPolicy | None:
        """Read immutable authority history, including a superseded policy."""
        with self._lock:
            row = self._policies.get(policy_id)
            return None if row is None else _clone(RetrievalExecutionPolicy, row)

    def supersede_policy(self, policy_id: str, superseded_by: str) -> RetrievalExecutionPolicy:
        with self._lock:
            policy = self._policies.get(policy_id)
            replacement = self._policies.get(superseded_by)
            if policy is not None and policy.superseded_by == superseded_by:
                return _clone(RetrievalExecutionPolicy, policy)
            if (
                policy is None
                or replacement is None
                or replacement.superseded_by is not None
                or replacement.cohort_scope_checksum != policy.cohort_scope_checksum
                or replacement.policy_version <= policy.policy_version
                or policy.superseded_by not in (None, superseded_by)
            ):
                raise ValueError("invalid policy supersession")
            updated = RetrievalExecutionPolicy.model_validate(
                {**policy.model_dump(), "superseded_by": superseded_by}
            )
            self._policies[policy_id] = updated
            return _clone(RetrievalExecutionPolicy, updated)

    def create_batch(self, batch: RetrievalBatch) -> RetrievalBatch:
        candidate = _clone(RetrievalBatch, batch)
        if candidate.sealed_at is not None and candidate.sealed_at < candidate.created_at:
            raise ValueError("batch seal cannot precede batch creation")
        key = str(candidate.batch_id)
        with self._lock:
            if candidate.policy_id is not None:
                policy = self._policies.get(candidate.policy_id)
                if policy is None or policy.policy_version != candidate.policy_version:
                    raise ValueError("batch policy binding is invalid")
            existing = self._batches.get(key)
            if existing is not None:
                projection_fields = {
                    "completed_calls",
                    "failed_calls",
                    "computed_cost",
                    "provider_reported_cost",
                }
                if existing.model_dump(exclude=projection_fields) != candidate.model_dump(
                    exclude=projection_fields
                ):
                    raise ValueError("batch identity is already bound to different content")
                return _clone(RetrievalBatch, existing)
            self._batches[key] = candidate
            return _clone(RetrievalBatch, candidate)

    @contextmanager
    def read_only_transaction(self) -> Iterator[InMemoryRetrievalStore]:
        """Mirror the promotion reader's snapshot boundary without exposing writes."""
        with self._lock:
            yield self

    def batch(self, batch_id: str) -> RetrievalBatch | None:
        with self._lock:
            row = self._batches.get(str(batch_id))
            return None if row is None else _clone(RetrievalBatch, row)

    def batch_calls(self, batch_id: str) -> tuple[RetrievalCall, ...]:
        """List one batch's calls in stable lifecycle order for redacted status."""
        with self._lock:
            rows = [row for row in self._calls.values() if str(row.batch_id) == str(batch_id)]
            rows.sort(key=lambda row: (row.created_at, str(row.call_id)))
            return tuple(_clone(RetrievalCall, row) for row in rows)

    def append_call_intent(
        self,
        intent: RetrievalCallIntent,
        request: RetrievalRequest,
    ) -> RetrievalCall:
        intent = _clone(RetrievalCallIntent, intent)
        request = _clone(RetrievalRequest, request)
        self._validate_intent_request(intent, request)
        candidate = RetrievalCall(
            call_id=intent.call_id,
            batch_id=intent.batch_id,
            subject_ref=intent.subject_ref,
            repeat_ordinal=intent.repeat_ordinal,
            request=request,
            provider_name=intent.provider_name,
            created_at=intent.created_at,
        )
        with self._lock:
            if str(intent.batch_id) not in self._batches:
                raise ValueError("retrieval call references an unknown batch")
            matches = [
                row
                for row in self._calls.values()
                if row.call_id == intent.call_id
                or (
                    row.batch_id == intent.batch_id
                    and row.subject_ref == intent.subject_ref
                    and row.repeat_ordinal == intent.repeat_ordinal
                )
                or row.request.idempotency_key == intent.idempotency_key
            ]
            for existing in matches:
                if (
                    existing.model_copy(update={"status": RetrievalCallStatus.intent_recorded})
                    == candidate
                ):
                    return _clone(RetrievalCall, existing)
            if matches:
                raise ValueError("call intent identity is already bound to different content")
            self._calls[str(candidate.call_id)] = candidate
            return _clone(RetrievalCall, candidate)

    def append_call_event(self, event: RetrievalCallEvent) -> RetrievalCallEvent:
        event = _clone(RetrievalCallEvent, event)
        with self._lock:
            call = self._calls.get(str(event.call_id))
            if call is None:
                raise ValueError("retrieval event references an unknown call")
            if str(event.event_id) in self._events:
                raise ValueError("retrieval event is already durable")
            history = self._event_rows(event.call_id)
            self._validate_event_append(call, history, event)
            next_status = _status_after_event(call.status, event)
            self._events[str(event.event_id)] = event
            if next_status is not call.status:
                self._calls[str(call.call_id)] = call.model_copy(update={"status": next_status})
            return _clone(RetrievalCallEvent, event)

    def finish_call(
        self,
        event: RetrievalCallEvent,
        result: RetrievalCallResult,
        quarantines: tuple[RetrievalStoreQuarantineRecord, ...] = (),
    ) -> RetrievalCallResult:
        """Commit terminal status and its captured result together."""
        if event.kind is not RetrievalCallEventKind.terminal or event.call_id != result.call_id:
            raise ValueError("terminal event and result must identify the same call")
        with self._lock:
            # Event projection must roll back if result validation refuses.
            calls, events = self._calls.copy(), self._events.copy()
            try:
                self.append_call_event(event)
                return self.record_result(result, quarantines)
            except BaseException:
                self._calls, self._events = calls, events
                raise

    def record_result(
        self,
        result: RetrievalCallResult,
        quarantines: tuple[RetrievalStoreQuarantineRecord, ...] = (),
    ) -> RetrievalCallResult:
        if not isinstance(result.result_id, str) or not result.result_id.strip():
            raise ValueError("retrieval result identity must be a non-empty string")
        candidate = _clone(RetrievalCallResult, result)
        _validate_artifacts(candidate)
        safe_quarantines = _normalize_quarantines(candidate.call_id, quarantines)
        _validate_dispositions(candidate, safe_quarantines)
        with self._lock:
            call = self._calls.get(str(candidate.call_id))
            if call is None:
                raise ValueError("retrieval result references an unknown call")
            self._validate_result_against_call(candidate, call, self._event_rows(call.call_id))
            self._validate_quarantine_chronology(
                call, self._event_rows(call.call_id), safe_quarantines
            )

            existing = self._results.get(str(candidate.call_id))
            result_owner = self._result_ids.get(str(candidate.result_id))
            existing_quarantines = self._quarantine_rows(candidate.call_id)
            if existing is not None or result_owner is not None:
                if (
                    existing == candidate
                    and result_owner == str(candidate.call_id)
                    and existing_quarantines == safe_quarantines
                ):
                    return _clone(RetrievalCallResult, existing)
                raise ValueError("retrieval result identity is already bound to different content")
            if any(str(row.quarantine_id) in self._quarantines for row in safe_quarantines):
                raise ValueError("quarantine metadata conflicts with an existing identity")

            if any(
                reference.checksum in self._artifact_tombstones
                for reference in candidate.raw_artifacts + candidate.admitted_artifacts
            ):
                raise ValueError("retrieval artifact is retention-tombstoned")

            batch = self._batches[str(call.batch_id)]
            completed = int(candidate.outcome is RetrievalCallStatus.completed)
            failed = int(
                candidate.outcome in (RetrievalCallStatus.failed, RetrievalCallStatus.cancelled)
            )
            updated_batch = _clone(
                RetrievalBatch,
                batch.model_copy(
                    update={
                        "completed_calls": batch.completed_calls + completed,
                        "failed_calls": batch.failed_calls + failed,
                        "computed_cost": batch.computed_cost + candidate.usage.computed_cost,
                        "provider_reported_cost": (
                            batch.provider_reported_cost
                            if candidate.usage.provider_reported_cost is None
                            else (batch.provider_reported_cost or Decimal(0))
                            + candidate.usage.provider_reported_cost
                        ),
                    }
                ),
            )
            # All validation precedes these assignments: a failed multi-row append is atomic.
            self._results[str(candidate.call_id)] = candidate
            self._result_ids[str(candidate.result_id)] = str(candidate.call_id)
            for row in safe_quarantines:
                self._quarantines[str(row.quarantine_id)] = row
            self._batches[str(batch.batch_id)] = updated_batch
            return _clone(RetrievalCallResult, candidate)

    def call(self, call_id: str) -> RetrievalCall | None:
        with self._lock:
            row = self._calls.get(str(call_id))
            return None if row is None else _clone(RetrievalCall, row)

    def call_events(self, call_id: str) -> tuple[RetrievalCallEvent, ...]:
        with self._lock:
            return tuple(_clone(RetrievalCallEvent, row) for row in self._event_rows(call_id))

    def call_result(self, call_id: str) -> RetrievalCallResult | None:
        with self._lock:
            row = self._results.get(str(call_id))
            return None if row is None else _clone(RetrievalCallResult, row)

    def quarantine_records(self, call_id: str) -> tuple[RetrievalStoreQuarantineRecord, ...]:
        with self._lock:
            return tuple(
                _clone(RetrievalStoreQuarantineRecord, row)
                for row in self._quarantine_rows(call_id)
                if row.source.outcome is not AdmissionOutcome.admitted
            )

    def quarantine_count(self, call_id: str) -> int:
        """Return only the aggregate required by content-minimizing readers."""
        with self._lock:
            return sum(
                row.source.outcome is not AdmissionOutcome.admitted
                for row in self._quarantine_rows(call_id)
            )

    def quarantine_total(self) -> int:
        """Count all adverse rows without exposing their redacted contents."""
        with self._lock:
            return sum(
                row.source.outcome is not AdmissionOutcome.admitted
                for call_id in self._calls
                for row in self._quarantine_rows(call_id)
            )

    def admission_audit_records(self, call_id: str) -> tuple[RetrievalStoreQuarantineRecord, ...]:
        """Return every metadata-only admission audit, including admitted redactions."""
        with self._lock:
            return tuple(
                _clone(RetrievalStoreQuarantineRecord, row)
                for row in self._quarantine_rows(call_id)
            )

    def calls_requiring_reconciliation(self, batch_id: str) -> tuple[RetrievalCall, ...]:
        with self._lock:
            rows = [
                row
                for row in self._calls.values()
                if row.batch_id == batch_id
                and row.status
                in (
                    RetrievalCallStatus.outcome_unknown,
                    RetrievalCallStatus.reconciled,
                )
                and any(
                    event.provider_run_id is not None or event.provider_request_id is not None
                    for event in self._event_rows(row.call_id)
                )
            ]
            rows.sort(key=lambda row: (row.created_at, str(row.call_id)))
            return tuple(_clone(RetrievalCall, row) for row in rows)

    def retention_candidates(self, *, cutoff: datetime) -> RetrievalRetentionCandidates:
        """Project live references without mutating immutable terminal results."""

        if cutoff.tzinfo is None:
            raise ValueError("retrieval retention cutoff must be timezone-aware")
        with self._lock:
            active: list[RetrievalRetentionReference] = []
            for result in self._results.values():
                for reference in result.raw_artifacts + result.admitted_artifacts:
                    key = retrieval_reference_key(
                        str(result.result_id),
                        reference.artifact_id,
                        reference.role,
                        reference.checksum,
                    )
                    if key in self._reference_tombstones:
                        continue
                    active.append(
                        RetrievalRetentionReference(
                            reference_key=key,
                            checksum=reference.checksum,
                            role=reference.role,
                            referenced_at=result.recorded_at,
                        )
                    )
            ordered = tuple(
                sorted(
                    active,
                    key=lambda row: (row.checksum, row.referenced_at, row.reference_key),
                )
            )
            eligible = tuple(row for row in ordered if row.referenced_at < cutoff)
            return RetrievalRetentionCandidates(
                cutoff=cutoff,
                active_references=ordered,
                eligible_references=eligible,
            )

    def tombstone_retention_artifact(
        self,
        checksum: str,
        *,
        expected_reference_keys: tuple[str, ...],
        cutoff: datetime,
        tombstoned_at: datetime,
    ) -> RetrievalArtifactTombstone:
        """Atomically recheck liveness and append path-free tombstones."""

        expected = tuple(sorted(expected_reference_keys))
        if expected != expected_reference_keys or len(set(expected)) != len(expected):
            raise ValueError("expected retrieval reference keys must be unique and sorted")
        reference_set_checksum = retrieval_reference_set_checksum(expected)
        candidate = RetrievalArtifactTombstone(
            checksum=checksum,
            cutoff=cutoff,
            tombstoned_at=tombstoned_at,
            reference_count=len(expected),
            reference_set_checksum=reference_set_checksum,
        )
        with self._lock:
            existing = self._artifact_tombstones.get(checksum)
            if existing is not None:
                return existing.model_copy()
            snapshot = self.retention_candidates(cutoff=cutoff)
            live = tuple(
                sorted(
                    row.reference_key
                    for row in snapshot.active_references
                    if row.checksum == checksum
                )
            )
            if live != expected:
                raise ValueError("retrieval artifact liveness changed during retention")
            eligible = {
                row.reference_key
                for row in snapshot.eligible_references
                if row.checksum == checksum
            }
            if any(key not in eligible for key in live):
                raise ValueError("active retrieval artifact references are not retention-eligible")
            self._reference_tombstones.update(live)
            self._artifact_tombstones[checksum] = candidate
            return candidate.model_copy()

    def _event_rows(self, call_id: str) -> tuple[RetrievalCallEvent, ...]:
        return tuple(
            sorted(
                (row for row in self._events.values() if row.call_id == call_id),
                key=lambda row: (row.occurred_at, str(row.event_id)),
            )
        )

    def _quarantine_rows(self, call_id: str) -> tuple[RetrievalStoreQuarantineRecord, ...]:
        return tuple(
            sorted(
                (row for row in self._quarantines.values() if row.call_id == call_id),
                key=lambda row: (row.recorded_at, str(row.quarantine_id)),
            )
        )

    @staticmethod
    def _validate_intent_request(
        intent: RetrievalCallIntent,
        request: RetrievalRequest,
    ) -> None:
        if (
            intent.mode is not request.mode
            or intent.tier is not request.tier
            or intent.idempotency_key != request.idempotency_key
            or intent.request_checksum != _request_checksum(request)
        ):
            raise ValueError("call intent does not match request")

    @staticmethod
    def _validate_event_append(
        call: RetrievalCall,
        history: tuple[RetrievalCallEvent, ...],
        event: RetrievalCallEvent,
    ) -> None:
        if call.status in (
            RetrievalCallStatus.completed,
            RetrievalCallStatus.failed,
            RetrievalCallStatus.cancelled,
        ):
            raise ValueError("a terminal retrieval call cannot accept more events")
        if event.occurred_at < call.created_at:
            raise ValueError("call event cannot precede its durable intent")
        if history and event.occurred_at <= history[-1].occurred_at:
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
        if call.status not in allowed[event.kind]:
            raise ValueError("retrieval event is invalid for the current call status")
        if event.kind is RetrievalCallEventKind.call_intent and history:
            raise ValueError("call_intent must be the first lifecycle event")
        if event.kind is RetrievalCallEventKind.timeout and (
            event.outcome is not RetrievalEventOutcome.outcome_unknown
        ):
            raise ValueError("timeout events require the outcome_unknown outcome")
        if event.kind is RetrievalCallEventKind.terminal and any(
            row.kind is RetrievalCallEventKind.terminal for row in history
        ):
            raise ValueError("a retrieval call may have at most one terminal event")
        for field in ("provider_run_id", "provider_request_id"):
            observed = {getattr(row, field) for row in history if getattr(row, field) is not None}
            supplied = getattr(event, field)
            if supplied is not None and observed and supplied not in observed:
                raise ValueError("a durable provider identifier cannot change")

    @staticmethod
    def _validate_result_against_call(
        result: RetrievalCallResult,
        call: RetrievalCall,
        history: tuple[RetrievalCallEvent, ...],
    ) -> None:
        if call.status is not result.outcome:
            raise ValueError("retrieval result disposition does not match terminal call state")
        terminal_times = [
            row.occurred_at for row in history if row.kind is RetrievalCallEventKind.terminal
        ]
        lifecycle_start = max([call.created_at, *terminal_times])
        if result.recorded_at < lifecycle_start:
            raise ValueError("retrieval result cannot precede its terminal lifecycle")
        for field in ("provider_run_id", "provider_request_id"):
            supplied = getattr(result, field)
            if supplied is None:
                continue
            observed = {getattr(row, field) for row in history if getattr(row, field) is not None}
            if supplied not in observed:
                raise ValueError("retrieval result references an unobserved provider identifier")

    @staticmethod
    def _validate_quarantine_chronology(
        call: RetrievalCall,
        history: tuple[RetrievalCallEvent, ...],
        quarantines: tuple[RetrievalStoreQuarantineRecord, ...],
    ) -> None:
        terminal_times = [
            row.occurred_at for row in history if row.kind is RetrievalCallEventKind.terminal
        ]
        lifecycle_start = max([call.created_at, *terminal_times])
        if any(row.recorded_at < lifecycle_start for row in quarantines):
            raise ValueError("quarantine metadata cannot precede its terminal lifecycle")


__all__ = ["InMemoryRetrievalStore"]
