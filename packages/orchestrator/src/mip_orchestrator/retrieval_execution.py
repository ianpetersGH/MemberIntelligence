"""O3 execution of a sealed retrieval plan over the mandatory retrieval service.

O2 owns every fail-closed gate and hands over immutable bindings; this module only
composes them in the only admitted order:

    durable batch -> durable call intent (per sealed repeat) -> dispatch event ->
    the G3 ``ConfiguredRetrievalService`` (capture-bound provider, dedicated raw
    vault sink, mandatory content admission, execution recorder) -> terminal event
    -> admitted result.

Every write goes to the dedicated retrieval store and vault.  Nothing here touches
primary production tables, facts, slots, scores, or projections.  Operator-facing
failures are value-free ``ConfigError``s raised before any durable write.

Lifecycle timestamps are deterministic functions of the sealed manifest, mirroring
the vault's dateless ``RETRIEVAL_VAULT_EPOCH`` precedent: re-running the same seal
replays byte-identical intents and events, so a crash-resume is an exact durable
replay — finished calls are skipped, a call interrupted between intent and
dispatch resumes, and a call that was already dispatched is closed as
outcome-unknown instead of ever being created again.  Outcome-unknown calls get
no result row: final dispositions belong to O4 reconciliation.
"""

from __future__ import annotations

import contextlib
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Callable

from mip_contracts.errors import ConfigError
from mip_contracts.ids import (
    RetrievalBatchId,
    RetrievalCallEventId,
    RetrievalCallId,
    RetrievalQuarantineId,
    RetrievalResultId,
)
from mip_contracts.retrieval import (
    AdmissionOutcome,
    RetrievalArtifactReference,
    RetrievalArtifactRole,
    RetrievalBatch,
    RetrievalCallEvent,
    RetrievalCallEventKind,
    RetrievalCallIntent,
    RetrievalCallResult,
    RetrievalCallStatus,
    RetrievalCancelled,
    RetrievalError,
    RetrievalEventOutcome,
    RetrievalExecutionPolicy,
    RetrievalOutcomeUnknown,
    RetrievalRefused,
    RetrievalRequest,
    RetrievalStoreQuarantineRecord,
    RetrievalUsage,
    retrieval_request_checksum,
)

#: One durable clock step between two lifecycle writes of one call.  The ledger
#: requires strictly increasing event times; a deterministic monotone counter
#: keeps replays and crash recovery reproducible.
CLOCK_STEP = timedelta(microseconds=1)

#: The epoch every lifecycle timestamp derives from, exactly like the vault's
#: dateless artifact epoch.  Deterministic timestamps are what make an
#: interrupted run resumable as an exact replay instead of a conflicting write.
LIFECYCLE_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_CALL_SLOT = 1000  # lifecycle slots reserved per call; a call uses a handful


@dataclass(frozen=True)
class RetrievalBatchBindings:
    """The immutable O2-verified inputs this executor composes, nothing more."""

    manifest: Any
    config: Any
    estimate: Any
    report: Any
    policy_id: str | None = None
    policy_version: int | None = None


def resolve_execution_authority(
    bindings: RetrievalBatchBindings, *, store: Any
) -> RetrievalExecutionPolicy:
    """Validate every authority binding before the first ledger write or provider call."""
    from .retrieval_plan import RetrievalPlanManifest, retrieval_config_checksum
    from .retrieval_preflight import ENVIRONMENT_PREFLIGHT_ENTRYPOINT, load_entrypoint

    try:
        # Revalidate even caller-created/model_copy manifests before trusting scope.
        manifest = RetrievalPlanManifest.model_validate(bindings.manifest.model_dump())
        policy = store.active_policy(bindings.policy_id)
        if policy is None or bindings.policy_version != policy.policy_version:
            raise ValueError("policy unavailable or version mismatch")
        batch = store.batch(RetrievalBatchId(f"batch-{manifest.manifest_checksum[:24]}"))
        if batch is not None and (
            batch.policy_id != policy.policy_id or batch.policy_version != policy.policy_version
        ):
            raise ValueError("durable batch authority mismatch")
        estimate = bindings.estimate
        remaining_cost = estimate.computed_cost
        if batch is not None:
            # Only calls with durable results have already contributed actual cost.
            for index, row in enumerate(manifest.requests):
                call_id = _sealed_call_id(
                    manifest.manifest_checksum, row.profile_id, row.repeat_ordinal, index
                )
                if store.call_result(RetrievalCallId(call_id)) is not None:
                    remaining_cost -= estimate.estimates[index].computed_cost
        if (
            policy.config_checksum != retrieval_config_checksum(bindings.config)
            or policy.config_checksum != manifest.retrieval_config_checksum
            or policy.cohort_scope_checksum != manifest.cohort_checksum
            or estimate.provider not in policy.provider_set
            or estimate.pricing_version != policy.pricing_version
            or estimate.pricing_checksum != policy.pricing_checksum
            or len(manifest.requests) > policy.budget_ceiling_calls
            or remaining_cost + (batch.computed_cost if batch else Decimal(0))
            > policy.budget_ceiling_money
        ):
            raise ValueError("policy authority mismatch")
        load_entrypoint(ENVIRONMENT_PREFLIGHT_ENTRYPOINT)(
            expected_database_name=policy.database_name,
            expected_cluster_fingerprint=policy.cluster_fingerprint,
            expected_runtime_role=policy.runtime_role,
        )
    except Exception as exc:
        raise ConfigError("retrieval execution authority validation failed") from exc
    return policy  # type: ignore[no-any-return]


class LedgerRecorder:
    """The execution recorder the G3 service calls synchronously during ``run``.

    It appends durable raw-capture and admission evidence to the call ledger,
    encrypts the admitted artifact into the dedicated vault's admitted namespace,
    and returns its admitted-role reference to the service.  It also owns the
    call's monotone lifecycle clock so every event — including the executor's
    terminal event — lands in one strictly increasing sequence.  It never
    persists pre-admission content, keys, or raw provider bodies.
    """

    def __init__(
        self,
        *,
        store: Any,
        call_id: str,
        started_at: datetime,
        vault_store: Callable[..., str],
        admitted_namespace: str,
        artifact_epoch: datetime,
        last_event_at: datetime | None,
        event_scope: str = "",
    ) -> None:
        self._store = store
        self._event_scope = event_scope
        self._call_id = call_id
        self._started_at = started_at
        self._vault_store = vault_store
        self._admitted_namespace = admitted_namespace
        self._artifact_epoch = artifact_epoch
        self._cursor = max(started_at, last_event_at or started_at)
        self.raw_receipts: list[tuple[str, Any]] = []
        self.decision: Any = None
        self.usage: RetrievalUsage | None = None
        self.provider_request_id: str | None = None
        self.provider_run_id: str | None = None
        self.admitted_reference: RetrievalArtifactReference | None = None

    def next_instant(self) -> datetime:
        """Return the next strictly increasing lifecycle instant for this call."""
        events = self._store.call_events(RetrievalCallId(self._call_id))
        if events:
            self._cursor = max(self._cursor, events[-1].occurred_at)
        self._cursor += CLOCK_STEP
        return self._cursor

    def raw_artifact_captured(
        self,
        *,
        call_id: str,
        kind: Any,
        receipt: Any,
    ) -> None:
        if call_id != self._call_id:
            raise ValueError("raw capture recorded against a different durable call")
        self.raw_receipts.append((kind.value, receipt))
        self._store.append_call_event(
            RetrievalCallEvent(
                event_id=RetrievalCallEventId(
                    f"event:{call_id}:{self._event_scope}raw:{kind.value}:{len(self.raw_receipts)}"
                ),
                call_id=RetrievalCallId(call_id),
                kind=RetrievalCallEventKind.poll,
                occurred_at=self.next_instant(),
                payload_artifact_id=receipt.artifact_id,
            )
        )

    def admission_decided(
        self,
        *,
        call_id: str,
        provider_name: str,
        provider_request_id: str | None,
        provider_run_id: str | None,
        usage: RetrievalUsage,
        decision: Any,
    ) -> RetrievalArtifactReference | None:
        if call_id != self._call_id:
            raise ValueError("admission evidence recorded against a different durable call")
        self.decision = decision
        self.usage = usage
        self.provider_request_id = provider_request_id
        self.provider_run_id = provider_run_id
        admitted = decision.admitted
        if admitted is not None:
            body = admitted.model_dump_json().encode("utf-8")
            digest = hashlib.sha256(body).hexdigest()
            self._vault_store(
                body,
                source_id=self._admitted_namespace,
                filename=f"{digest[:12]}.enc",
                at=self._artifact_epoch,
            )
            self.admitted_reference = RetrievalArtifactReference(
                artifact_id=f"admitted-{call_id}-{digest[:12]}",
                role=RetrievalArtifactRole.admitted,
                checksum=digest,
                byte_size=len(body),
            )
        self._store.append_call_event(
            RetrievalCallEvent(
                event_id=RetrievalCallEventId(f"event:{call_id}:{self._event_scope}admission"),
                call_id=RetrievalCallId(call_id),
                kind=RetrievalCallEventKind.poll,
                occurred_at=self.next_instant(),
                provider_run_id=provider_run_id,
                provider_request_id=provider_request_id,
                payload_artifact_id=(
                    self.admitted_reference.artifact_id if self.admitted_reference else None
                ),
            )
        )
        return self.admitted_reference


def _failure_disposition(error: Exception) -> tuple[RetrievalEventOutcome, RetrievalCallStatus]:
    if isinstance(error, RetrievalCancelled):
        return RetrievalEventOutcome.cancelled, RetrievalCallStatus.cancelled
    if isinstance(error, RetrievalRefused):
        return RetrievalEventOutcome.refused, RetrievalCallStatus.failed
    return RetrievalEventOutcome.provider_failed, RetrievalCallStatus.failed


def _result(
    *,
    call_id: str,
    outcome: RetrievalCallStatus,
    recorded_at: datetime,
    recorder: LedgerRecorder,
) -> RetrievalCallResult:
    """Assemble one immutable result row from the recorder's durable evidence."""
    # Polling commonly returns the same provider snapshot more than once. The raw
    # sink content-addresses those captures to the same artifact identity, while
    # the event ledger still records every poll. A result references each immutable
    # artifact once; repeated poll events must not create duplicate references.
    raw_by_id: dict[str, RetrievalArtifactReference] = {}
    for _kind, receipt in recorder.raw_receipts:
        key = str(receipt.artifact_id)
        existing = raw_by_id.get(key)
        if existing is not None:
            if existing.checksum != receipt.checksum or existing.byte_size != receipt.byte_size:
                raise ValueError(
                    f"conflicting metadata for raw artifact {key}: "
                    f"checksum {existing.checksum} vs {receipt.checksum}, "
                    f"byte_size {existing.byte_size} vs {receipt.byte_size}"
                )
            continue
        reference = RetrievalArtifactReference(
            artifact_id=receipt.artifact_id,
            role=RetrievalArtifactRole.raw,
            checksum=receipt.checksum,
            byte_size=receipt.byte_size,
        )
        raw_by_id[key] = reference
    raw_artifacts = tuple(raw_by_id.values())
    admitted_artifacts = (
        (recorder.admitted_reference,) if recorder.admitted_reference is not None else ()
    )
    return RetrievalCallResult(
        result_id=RetrievalResultId(f"result-{call_id}"),
        call_id=RetrievalCallId(call_id),
        outcome=outcome,
        usage=recorder.usage if recorder.usage is not None else RetrievalUsage(),
        raw_artifacts=raw_artifacts,
        admitted_artifacts=admitted_artifacts,
        provider_run_id=recorder.provider_run_id,
        provider_request_id=recorder.provider_request_id,
        recorded_at=recorded_at,
    )


def _admission_audit_record(
    *,
    call_id: str,
    recorded_at: datetime,
    decision: Any,
) -> RetrievalStoreQuarantineRecord:
    prefix = "quarantine" if decision.quarantines else "admission"
    return RetrievalStoreQuarantineRecord(
        quarantine_id=RetrievalQuarantineId(f"{prefix}-{call_id}"),
        call_id=RetrievalCallId(call_id),
        source=decision,
        recorded_at=recorded_at,
    )


def execute_sealed_retrieval_plan(
    bindings: RetrievalBatchBindings,
    *,
    store: Any,
    provider_factory: Callable[[Any], Any],
    raw_sink: Any,
    content_admission: Any,
    vault_store: Callable[..., str],
    admitted_namespace: str,
    artifact_epoch: datetime,
    provider_run_id_recovery: Callable[[str], str] | None = None,
    service_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Compose one sealed batch through the mandatory service into durable evidence.

    ``provider_factory`` is the capture-bound factory the G3 service requires; any
    configuration failure it can raise (missing credentials, bad pricing binding)
    must have been raised by the caller before this function, so pre-dispatch
    configuration problems never leave a durable write behind.  ``service_factory``
    is resolved by the CLI from the mandatory G3 service entry point; the engine
    itself imports no implementation packages (frozen dependency direction).
    """
    service_factory = service_factory or _load_mandatory_service()
    manifest = bindings.manifest
    estimate = bindings.estimate
    if not manifest.requests:
        raise ConfigError("sealed retrieval plan contains no requests")
    policy = resolve_execution_authority(bindings, store=store)

    provider_name = estimate.provider
    batch_id = RetrievalBatchId(f"batch-{manifest.manifest_checksum[:24]}")
    store.create_batch(
        RetrievalBatch(
            batch_id=batch_id,
            manifest_checksum=manifest.manifest_checksum,
            config_version=manifest.retrieval_config_format_version,
            config_checksum=manifest.retrieval_config_checksum,
            pricing_version=estimate.pricing_version,
            pricing_checksum=estimate.pricing_checksum,
            schema_version=manifest.request_schema_version,
            schema_checksum=manifest.request_schema_checksum,
            requested_ceiling=policy.budget_ceiling_calls,
            policy_id=policy.policy_id,
            policy_version=policy.policy_version,
            created_at=LIFECYCLE_EPOCH,
            sealed_at=LIFECYCLE_EPOCH,
            total_calls=len(manifest.requests),
        )
    )

    completed = 0
    failed = 0
    reconcilable = 0
    skipped = 0
    computed_cost = Decimal(0)
    # The provider's short refusal reason (e.g. "create rejected with HTTP 402")
    # has no durable field to live in without a schema migration, so it is
    # surfaced only here, in this run's own returned summary.
    refusal_reasons: list[str] = []

    for index, row in enumerate(manifest.requests):
        call_id = _sealed_call_id(
            manifest.manifest_checksum, row.profile_id, row.repeat_ordinal, index
        )
        request: RetrievalRequest = row.request
        if retrieval_request_checksum(request) != row.request_checksum:
            raise ConfigError("sealed request content no longer matches its sealed checksum")
        intent_created_at = LIFECYCLE_EPOCH + CLOCK_STEP * (_CALL_SLOT * index + 1)
        call = store.append_call_intent(
            RetrievalCallIntent(
                call_id=RetrievalCallId(call_id),
                batch_id=batch_id,
                subject_ref=str(row.profile_id),
                repeat_ordinal=row.repeat_ordinal,
                provider_name=provider_name,
                mode=request.mode,
                tier=request.tier,
                request_checksum=row.request_checksum,
                idempotency_key=request.idempotency_key,
                created_at=intent_created_at,
            ),
            request,
        )
        if call.status is not RetrievalCallStatus.intent_recorded:
            # Already dispatched by an earlier or concurrent run: never dispatch
            # again.  Resolved calls stay finished; unresolved ones stay open for
            # O4 reconciliation without a duplicate create.
            if call.status in (RetrievalCallStatus.dispatched, RetrievalCallStatus.outcome_unknown):
                ready = _prepare_existing_call_for_reconciliation(
                    store=store,
                    call=call,
                    provider_run_id_recovery=provider_run_id_recovery,
                )
                if not ready:
                    skipped += 1
                    continue
                reconcilable += 1
            else:
                skipped += 1
            continue
        try:
            store.append_call_event(
                RetrievalCallEvent(
                    event_id=RetrievalCallEventId(f"event:{call_id}:dispatch"),
                    call_id=RetrievalCallId(call_id),
                    kind=RetrievalCallEventKind.dispatch,
                    occurred_at=intent_created_at + CLOCK_STEP,
                )
            )
        except ValueError:
            # A concurrent writer dispatched this exact call first.
            durable = store.call(RetrievalCallId(call_id))
            if durable is not None and _prepare_existing_call_for_reconciliation(
                store=store,
                call=durable,
                provider_run_id_recovery=provider_run_id_recovery,
            ):
                reconcilable += 1
            else:
                skipped += 1
            continue

        recorder = LedgerRecorder(
            store=store,
            call_id=call_id,
            started_at=intent_created_at,
            vault_store=vault_store,
            admitted_namespace=admitted_namespace,
            artifact_epoch=artifact_epoch,
            last_event_at=_last_event_at(store, call_id),
        )
        service = service_factory(
            call_id=call_id,
            provider_factory=provider_factory,
            raw_sink=raw_sink,
            admission=content_admission,
            recorder=recorder,
        )
        try:
            service.run(request)
        except RetrievalOutcomeUnknown as unknown:
            _close_outcome_unknown(store=store, call_id=call_id, recorder=recorder, error=unknown)
            reconcilable += 1
            continue
        except RetrievalRefused as refusal:
            # A full admission rejection is a value-free refusal by design; the
            # redacted evidence is already durable via the recorder.  Close the
            # call failed with that evidence rather than raising.
            _close_failed(store=store, call_id=call_id, recorder=recorder, error=refusal)
            failed += 1
            refusal_reasons.append(refusal.reason)
            continue
        except RetrievalError as error:
            _close_failed(store=store, call_id=call_id, recorder=recorder, error=error)
            failed += 1
            continue

        decision = recorder.decision
        if decision is None:
            _close_failed(store=store, call_id=call_id, recorder=recorder, error=None)
            failed += 1
            continue
        rejected = decision.outcome is AdmissionOutcome.rejected
        outcome = RetrievalEventOutcome.refused if rejected else RetrievalEventOutcome.ok
        when = recorder.next_instant()
        store.append_call_event(
            RetrievalCallEvent(
                event_id=RetrievalCallEventId(f"event:{call_id}:terminal"),
                call_id=RetrievalCallId(call_id),
                kind=RetrievalCallEventKind.terminal,
                occurred_at=when,
                provider_run_id=recorder.provider_run_id,
                provider_request_id=recorder.provider_request_id,
                outcome=outcome,
            )
        )
        admission_audits: tuple[RetrievalStoreQuarantineRecord, ...] = ()
        if decision.quarantines or decision.redactions:
            admission_audits = (
                _admission_audit_record(call_id=call_id, recorded_at=when, decision=decision),
            )
        store.record_result(
            _result(
                call_id=call_id,
                outcome=(RetrievalCallStatus.failed if rejected else RetrievalCallStatus.completed),
                recorded_at=when,
                recorder=recorder,
            ),
            admission_audits,
        )
        if rejected:
            failed += 1
        else:
            completed += 1
        if recorder.usage is not None:
            computed_cost += recorder.usage.computed_cost

    return {
        "batch_id": str(batch_id),
        "total_calls": len(manifest.requests),
        "completed_calls": completed,
        "failed_calls": failed,
        "reconcilable_calls": reconcilable,
        "skipped_calls": skipped,
        "computed_cost": str(computed_cost),
        "refusal_reasons": tuple(refusal_reasons),
    }


def _last_event_at(store: Any, call_id: str) -> datetime | None:
    events = store.call_events(RetrievalCallId(call_id))
    return events[-1].occurred_at if events else None


def _provider_run_id(events: tuple[RetrievalCallEvent, ...]) -> str | None:
    identifiers = {event.provider_run_id for event in events if event.provider_run_id is not None}
    if len(identifiers) > 1:
        raise ConfigError("retrieval call has conflicting durable provider run identifiers")
    return next(iter(identifiers), None)


def _prepare_existing_call_for_reconciliation(
    *,
    store: Any,
    call: Any,
    provider_run_id_recovery: Callable[[str], str] | None,
) -> bool:
    """Make an interrupted dispatched call GET-reconcilable without another create."""

    call_id = str(call.call_id)
    events = tuple(store.call_events(RetrievalCallId(call_id)))
    provider_run_id = _provider_run_id(events)
    if provider_run_id is None:
        create_artifacts = tuple(
            event.payload_artifact_id
            for event in events
            if event.payload_artifact_id is not None
            and event.payload_artifact_id.startswith(f"create:{call_id}:")
        )
        if not create_artifacts:
            return False
        if provider_run_id_recovery is None:
            raise ConfigError(
                "retrieval replay found a durable create response but no recovery reader"
            )
        try:
            recovered = {provider_run_id_recovery(artifact_id) for artifact_id in create_artifacts}
        except Exception as exc:
            raise ConfigError(
                "retrieval replay could not recover the provider run identity"
            ) from exc
        if len(recovered) != 1 or not next(iter(recovered)).strip():
            raise ConfigError("retrieval replay found conflicting provider run identities")
        provider_run_id = next(iter(recovered)).strip()
        observed_event = RetrievalCallEvent(
            event_id=RetrievalCallEventId(f"event:{call_id}:provider-id-recovered"),
            call_id=RetrievalCallId(call_id),
            kind=RetrievalCallEventKind.provider_id_observed,
            occurred_at=_strictly_after_history(store, call_id, call.created_at),
            provider_run_id=provider_run_id,
        )
        try:
            store.append_call_event(observed_event)
        except ValueError:
            # A concurrent recovery may have won. Accept only the same durable ID.
            provider_run_id = _provider_run_id(tuple(store.call_events(RetrievalCallId(call_id))))
            if provider_run_id is None or provider_run_id not in recovered:
                raise ConfigError(
                    "retrieval replay could not bind the recovered provider run"
                ) from None

    durable = store.call(RetrievalCallId(call_id))
    if durable is None:
        raise ConfigError("retrieval replay lost its durable call")
    if durable.status is RetrievalCallStatus.dispatched:
        timeout_event = RetrievalCallEvent(
            event_id=RetrievalCallEventId(f"event:{call_id}:recovered-timeout"),
            call_id=RetrievalCallId(call_id),
            kind=RetrievalCallEventKind.timeout,
            occurred_at=_strictly_after_history(store, call_id, durable.created_at),
            provider_run_id=provider_run_id,
            outcome=RetrievalEventOutcome.outcome_unknown,
        )
        try:
            store.append_call_event(timeout_event)
        except ValueError:
            durable = store.call(RetrievalCallId(call_id))
            if durable is None or durable.status not in (
                RetrievalCallStatus.outcome_unknown,
                RetrievalCallStatus.reconciled,
                RetrievalCallStatus.completed,
                RetrievalCallStatus.failed,
                RetrievalCallStatus.cancelled,
            ):
                raise ConfigError(
                    "retrieval replay could not close the interrupted dispatch"
                ) from None

    durable = store.call(RetrievalCallId(call_id))
    return durable is not None and durable.status in (
        RetrievalCallStatus.outcome_unknown,
        RetrievalCallStatus.reconciled,
    )


def _strictly_after_history(store: Any, call_id: str, floor: datetime) -> datetime:
    """Choose a timestamp after the ledger, never from an event-count assumption."""

    latest = _last_event_at(store, call_id)
    anchor = max(floor, latest or floor)
    return anchor + CLOCK_STEP


def _close_outcome_unknown(
    *,
    store: Any,
    call_id: str,
    recorder: LedgerRecorder,
    error: RetrievalOutcomeUnknown,
) -> None:
    """Close an ambiguous dispatch as outcome-unknown; never re-create, never raise."""
    retained_run_id = getattr(error, "provider_run_id", None)
    if retained_run_id is not None and recorder.provider_run_id is None:
        recorder.provider_run_id = retained_run_id
    with contextlib.suppress(Exception):
        # The dispatch is already durable; a crashed writer owns the closure.
        store.append_call_event(
            RetrievalCallEvent(
                event_id=RetrievalCallEventId(f"event:{call_id}:timeout"),
                call_id=RetrievalCallId(call_id),
                kind=RetrievalCallEventKind.timeout,
                occurred_at=recorder.next_instant(),
                provider_run_id=recorder.provider_run_id,
                provider_request_id=recorder.provider_request_id,
                outcome=RetrievalEventOutcome.outcome_unknown,
            )
        )


def _close_failed(
    *,
    store: Any,
    call_id: str,
    recorder: LedgerRecorder,
    error: Exception | None,
) -> None:
    """Close a call as terminal-failed with value-free evidence; never raise."""
    outcome, status = (
        _failure_disposition(error)
        if error is not None
        else (
            RetrievalEventOutcome.provider_failed,
            RetrievalCallStatus.failed,
        )
    )
    try:
        when = recorder.next_instant()
        store.append_call_event(
            RetrievalCallEvent(
                event_id=RetrievalCallEventId(f"event:{call_id}:terminal"),
                call_id=RetrievalCallId(call_id),
                kind=RetrievalCallEventKind.terminal,
                occurred_at=when,
                provider_run_id=recorder.provider_run_id,
                provider_request_id=recorder.provider_request_id,
                outcome=outcome,
            )
        )
        admission_audits: tuple[RetrievalStoreQuarantineRecord, ...] = ()
        if recorder.decision is not None and (
            recorder.decision.quarantines or recorder.decision.redactions
        ):
            admission_audits = (
                _admission_audit_record(
                    call_id=call_id,
                    recorded_at=when,
                    decision=recorder.decision,
                ),
            )
        store.record_result(
            _result(
                call_id=call_id,
                outcome=status,
                recorded_at=when,
                recorder=recorder,
            ),
            admission_audits,
        )
    except Exception:
        # Failure handling must never mask the original error, and the operator
        # surface only ever sees value-free ConfigErrors from the preflight seam.
        pass
    return


#: The G3 service raises this exact refusal (body-free by design) when local
#: content admission rejects the whole provider result.  The redacted quarantine
#: evidence itself was already handed to the recorder, so the executor turns this
#: refusal into a terminal failed call with durable evidence instead of an error.
_ADMISSION_REFUSAL_REASON = "local content admission rejected the provider result"

#: The frozen mandatory-service entry point (config_io owns the same string for
#: configuration; the engine resolves it lazily so no implementation package is
#: statically imported from the orchestrator tree).
_MANDATORY_SERVICE_ENTRYPOINT = "mip_retrieval.service:ConfiguredRetrievalService"


def _load_mandatory_service() -> Callable[..., Any]:
    from .entrypoints import load_entrypoint

    factory = load_entrypoint(_MANDATORY_SERVICE_ENTRYPOINT)
    if not callable(factory):
        raise ConfigError("the mandatory retrieval service entry point is not callable")
    return factory


def _sealed_call_id(
    manifest_checksum: str, profile_id: Any, repeat_ordinal: int, index: int
) -> str:
    """Build a deterministic call id the service's strict id pattern accepts."""
    profile_text = str(profile_id)
    safe = "".join(
        character if character.isalnum() or character in "._-" else "-"
        for character in f"call-{manifest_checksum[:12]}-{index}-{profile_text}-{repeat_ordinal}"
    )
    if not safe or not safe[0].isalnum():
        safe = f"r{safe}"
    return safe[:128]


def recover_completed_call(
    call: Any,
    provider_run_id: str,
    *,
    store: Any,
    provider_factory: Callable[..., Any],
    raw_sink: Any,
    content_admission: Any,
    vault_store: Callable[..., str],
    admitted_namespace: str,
    artifact_epoch: datetime,
) -> bool:
    """GET an existing result through the normal capture, admission and vault path."""
    events = store.call_events(call.call_id)
    recorder = LedgerRecorder(
        store=store,
        call_id=str(call.call_id),
        started_at=call.created_at,
        vault_store=vault_store,
        admitted_namespace=admitted_namespace,
        artifact_epoch=artifact_epoch,
        last_event_at=events[-1].occurred_at,
        event_scope=f"recovery-{len(events)}:",
    )

    def known_run_factory(capture: Any) -> Any:
        provider = provider_factory(capture)

        class KnownRun:
            name = provider.name
            capabilities = provider.capabilities

            @property
            def last_provider_run_id(self) -> str:
                return provider_run_id

            def retrieve(self, request: RetrievalRequest) -> Any:
                return provider.reconcile(request, provider_run_id)

        return KnownRun()

    service = _load_mandatory_service()(
        call_id=str(call.call_id),
        provider_factory=known_run_factory,
        raw_sink=raw_sink,
        admission=content_admission,
        recorder=recorder,
    )
    try:
        service.run(call.request)
    except RetrievalRefused:
        # Only an actual admission decision can close a rejected recovered result.
        if recorder.decision is None:
            return False
    except RetrievalError:
        return False
    decision = recorder.decision
    if decision is None:
        return False
    rejected = decision.outcome is AdmissionOutcome.rejected
    when = recorder.next_instant()
    audits = (
        (_admission_audit_record(call_id=str(call.call_id), recorded_at=when, decision=decision),)
        if decision.quarantines or decision.redactions
        else ()
    )
    store.finish_call(
        RetrievalCallEvent(
            event_id=RetrievalCallEventId(f"event:{call.call_id}:terminal"),
            call_id=call.call_id,
            kind=RetrievalCallEventKind.terminal,
            occurred_at=when,
            provider_run_id=recorder.provider_run_id,
            provider_request_id=recorder.provider_request_id,
            outcome=RetrievalEventOutcome.refused if rejected else RetrievalEventOutcome.ok,
        ),
        _result(
            call_id=str(call.call_id),
            outcome=RetrievalCallStatus.failed if rejected else RetrievalCallStatus.completed,
            recorded_at=when,
            recorder=recorder,
        ),
        audits,
    )
    return True
