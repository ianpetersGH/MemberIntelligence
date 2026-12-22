"""Mandatory public retrieval composition (issue #465, slice G3).

The raw provider adapter is deliberately not the application entry point.  Callers
load :class:`ConfiguredRetrievalService`, whose construction requires all four
security boundaries:

* a provider factory that receives the service-owned synchronous capture port;
* an injected :class:`~mip_contracts.retrieval.RawArtifactSink` (the production
  composition supplies G1's encrypted retrieval vault sink); and
* an injected :class:`~mip_contracts.retrieval.ContentAdmission` (G2's filter); and
* an injected recorder that durably hands raw receipts, the redacted decision,
  and the admitted artifact reference to O3/D3 without widening the return type.

The provider owns vendor parsing/normalization, but its capture port is invoked with
the exact response bytes before that work.  The service persists each payload inline
through the sink.  A failed capture aborts the provider stack immediately, is
reported as outcome-unknown (a dispatched operation must never be retried merely
because local persistence failed), and preserves a known remote run ID when the
provider had already exposed one.

Only :meth:`ConfiguredRetrievalService.run` is public.  It performs one provider
operation, requires a durably captured final payload before accepting a successful
provider return, applies admission exactly once, and returns only the admitted
provider-neutral value.  Raw results, capture receipts, provider identifiers, and
quarantine evidence do not cross its admitted-only return boundary; O3/D3 receive
their deterministic persistence handoff through the mandatory recorder port.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Protocol, cast, runtime_checkable

from mip_contracts.retrieval import (
    AdmissionDecision,
    AdmittedRetrievalResult,
    ContentAdmission,
    ProviderRetrievalResult,
    RawArtifactKind,
    RawArtifactPayload,
    RawArtifactReceipt,
    RawArtifactSink,
    RetrievalArtifactReference,
    RetrievalArtifactRole,
    RetrievalCancelled,
    RetrievalError,
    RetrievalOutcomeUnknown,
    RetrievalPreDispatchFailure,
    RetrievalProtocolError,
    RetrievalProvider,
    RetrievalProviderFailed,
    RetrievalRefused,
    RetrievalRequest,
    RetrievalService,
    RetrievalUsage,
)

# G1 accepts this exact conservative call-ID vocabulary.  Validate it before the
# provider is constructed or dispatched so a malformed local identity can never
# turn into paid work followed by a guaranteed sink refusal.
_CALL_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class RawCapturePort(Protocol):
    """The synchronous callback a raw provider must bind before construction."""

    def __call__(self, payload: RawArtifactPayload) -> None: ...


ProviderOperationFactory = Callable[[RawCapturePort], RetrievalProvider]


@runtime_checkable
class RetrievalExecutionRecorder(Protocol):
    """Deterministic O3/D3 handoff without widening ``RetrievalService.run``.

    Receipt callbacks happen synchronously in provider capture order.  The admission
    callback happens once, after local admission and before caller return.  It carries
    only the admitted/sanitized decision, exact provider-neutral usage/cost, and safe
    provider identifiers — never the pre-admission content or raw bytes.  Usage is
    handed off even when all content is rejected, so paid cost remains durable.  When
    admitted content exists, the recorder persists its normalized artifact and returns
    the closed admitted-role reference D3 needs; a rejected decision returns ``None``.
    """

    def raw_artifact_captured(
        self,
        *,
        call_id: str,
        kind: RawArtifactKind,
        receipt: RawArtifactReceipt,
    ) -> None: ...

    def admission_decided(
        self,
        *,
        call_id: str,
        provider_name: str,
        provider_request_id: str | None,
        provider_run_id: str | None,
        usage: RetrievalUsage,
        decision: AdmissionDecision,
    ) -> RetrievalArtifactReference | None: ...


class _CaptureFailure(Exception):
    """Body-free internal signal; the original sink exception is never retained."""

    def __init__(self, kind: RawArtifactKind) -> None:
        super().__init__(kind.value)
        self.kind = kind


class _KnownRunProvider(Protocol):
    """Optional identity surface used only to preserve reconcilability on failure."""

    @property
    def last_provider_run_id(self) -> str | None: ...


class ConfiguredRetrievalService:
    """The mandatory, admitted-only public retrieval service.

    ``provider_factory`` is intentionally different from an injected provider
    instance: the only way to construct the provider for this service is with the
    capture callback already bound.  ``call_id`` is supplied by the durable caller
    (O3 later uses its committed retrieval-call identity) and is checked before any
    provider construction or dispatch.
    """

    def __init__(
        self,
        *,
        call_id: str,
        provider_factory: ProviderOperationFactory,
        raw_sink: RawArtifactSink,
        admission: ContentAdmission,
        recorder: RetrievalExecutionRecorder,
    ) -> None:
        if not isinstance(call_id, str) or not _CALL_ID_PATTERN.fullmatch(call_id):
            raise ValueError(
                "call_id must be 1-128 ASCII letters, digits, dot, underscore, or hyphen, "
                "starting with a letter or digit"
            )
        if not isinstance(raw_sink, RawArtifactSink):
            raise TypeError("raw_sink must satisfy RawArtifactSink")
        if not isinstance(admission, ContentAdmission):
            raise TypeError("admission must satisfy ContentAdmission")
        if not isinstance(recorder, RetrievalExecutionRecorder):
            raise TypeError("recorder must satisfy RetrievalExecutionRecorder")
        if not callable(provider_factory):
            raise TypeError("provider_factory must be callable")

        self._call_id = call_id
        self._raw_sink = raw_sink
        self._admission = admission
        self._recorder = recorder
        self._captured_kinds: list[RawArtifactKind] = []
        self._started = False
        self._provider = provider_factory(self._capture)
        if not isinstance(self._provider, RetrievalProvider):
            raise TypeError("provider_factory must return a RetrievalProvider")

    def _capture(self, payload: RawArtifactPayload) -> None:
        """Persist one exact payload synchronously, before control returns to parsing."""

        if not isinstance(payload, RawArtifactPayload):
            raise _CaptureFailure(RawArtifactKind.error)
        try:
            receipt = self._raw_sink.put_raw_artifact(self._call_id, payload)
        except Exception:
            # Sink implementations are injected.  Never trust their exception text:
            # it could contain the raw body, a key, a path, or provider headers.
            raise _CaptureFailure(payload.kind) from None
        if not isinstance(receipt, RawArtifactReceipt):
            raise _CaptureFailure(payload.kind)
        try:
            self._recorder.raw_artifact_captured(
                call_id=self._call_id,
                kind=payload.kind,
                receipt=receipt,
            )
        except Exception:
            # The artifact exists but its durable reference handoff is uncertain.
            # Abort before parsing exactly as for a sink failure; never expose the
            # recorder's possibly sensitive exception.
            raise _CaptureFailure(payload.kind) from None
        self._captured_kinds.append(payload.kind)

    def _known_provider_run_id(self) -> str | None:
        provider = cast(_KnownRunProvider, self._provider)
        try:
            value = provider.last_provider_run_id
        except (AttributeError, TypeError):
            return None
        return value if isinstance(value, str) and value.strip() else None

    def _capture_failure(self, failure: _CaptureFailure) -> RetrievalOutcomeUnknown:
        return RetrievalOutcomeUnknown(
            self._provider.name,
            f"{failure.kind.value} response could not be durably captured",
            provider_run_id=self._known_provider_run_id(),
        )

    def _post_provider_failure(
        self,
        detail: str,
        pre_admission: object,
        *,
        outcome_unknown: bool,
    ) -> RetrievalError:
        """Build one body-free failure while retaining every normalized provider ID.

        Once the provider has returned, losing its identifiers would make an
        already-paid operation impossible to record or reconcile.  Protocol
        validation failures remain ``RetrievalProtocolError``; uncertain durable
        recorder/artifact handoffs remain ``RetrievalOutcomeUnknown`` so callers
        never retry them blindly.
        """

        provider_run_id = (
            pre_admission.provider_run_id
            if isinstance(pre_admission, ProviderRetrievalResult)
            else self._known_provider_run_id()
        )
        provider_request_id = (
            pre_admission.provider_request_id
            if isinstance(pre_admission, ProviderRetrievalResult)
            else None
        )
        if outcome_unknown:
            return RetrievalOutcomeUnknown(
                self._provider.name,
                detail,
                provider_run_id=provider_run_id,
                provider_request_id=provider_request_id,
            )
        error = RetrievalProtocolError(self._provider.name, detail)
        # C3's protocol error predates the provider-ID fields carried by the
        # outcome-unknown family.  Attach the same safe metadata locally without
        # widening the frozen shared contract in G3.
        error.provider_run_id = provider_run_id  # type: ignore[attr-defined]
        error.provider_request_id = provider_request_id  # type: ignore[attr-defined]
        return error

    def _require_capture_for_provider_error(self, error: Exception) -> None:
        """Fail closed if a response-derived error somehow bypassed raw capture."""

        response_errors = (
            RetrievalCancelled,
            RetrievalProviderFailed,
            RetrievalProtocolError,
            RetrievalRefused,
        )
        if isinstance(error, response_errors) and not self._captured_kinds:
            provider_run_id = getattr(error, "provider_run_id", None)
            provider_request_id = getattr(error, "provider_request_id", None)
            raise RetrievalOutcomeUnknown(
                self._provider.name,
                "provider response was not durably captured",
                provider_run_id=(provider_run_id if isinstance(provider_run_id, str) else None),
                provider_request_id=(
                    provider_request_id if isinstance(provider_request_id, str) else None
                ),
            ) from None

    def run(self, request: RetrievalRequest) -> AdmittedRetrievalResult:
        """Run one provider operation and return only content admitted for callers."""

        if self._started:
            raise RetrievalPreDispatchFailure(
                self._provider.name,
                "service instance is bound to one retrieval call and has already run",
            )
        self._started = True
        self._captured_kinds.clear()
        try:
            pre_admission = self._provider.retrieve(request)
        except _CaptureFailure as failure:
            raise self._capture_failure(failure) from None
        except Exception as error:
            self._require_capture_for_provider_error(error)
            raise

        if RawArtifactKind.final not in self._captured_kinds:
            raise self._post_provider_failure(
                "provider returned without a durably captured final response",
                pre_admission,
                outcome_unknown=True,
            )
        if not isinstance(pre_admission, ProviderRetrievalResult):
            raise self._post_provider_failure(
                "provider returned an invalid normalized result",
                pre_admission,
                outcome_unknown=False,
            )
        if pre_admission.provider_name != self._provider.name:
            raise self._post_provider_failure(
                "normalized result provider identity does not match",
                pre_admission,
                outcome_unknown=False,
            )
        if pre_admission.mode is not request.mode or pre_admission.tier is not request.tier:
            raise self._post_provider_failure(
                "normalized result mode or tier does not match request",
                pre_admission,
                outcome_unknown=False,
            )

        try:
            decision = self._admission.admit(pre_admission)
        except Exception:
            raise self._post_provider_failure(
                "local content admission failed",
                pre_admission,
                outcome_unknown=False,
            ) from None
        if not isinstance(decision, AdmissionDecision):
            raise self._post_provider_failure(
                "content admission returned an invalid decision",
                pre_admission,
                outcome_unknown=False,
            )
        try:
            admitted_reference = self._recorder.admission_decided(
                call_id=self._call_id,
                provider_name=pre_admission.provider_name,
                provider_request_id=pre_admission.provider_request_id,
                provider_run_id=pre_admission.provider_run_id,
                usage=pre_admission.usage,
                decision=decision,
            )
        except Exception:
            raise self._post_provider_failure(
                "content admission evidence could not be durably handed off",
                pre_admission,
                outcome_unknown=True,
            ) from None
        admitted = decision.admitted
        if admitted is None:
            if admitted_reference is not None:
                raise self._post_provider_failure(
                    "rejected admission cannot have an admitted artifact reference",
                    pre_admission,
                    outcome_unknown=True,
                )
        elif (
            not isinstance(admitted_reference, RetrievalArtifactReference)
            or admitted_reference.role is not RetrievalArtifactRole.admitted
        ):
            raise self._post_provider_failure(
                "admitted content was not durably handed off",
                pre_admission,
                outcome_unknown=True,
            )
        if admitted is None:
            # Intentionally omit rule/location/detail.  Those redacted records belong
            # to the later dedicated store boundary, not to an application exception.
            raise RetrievalRefused(
                self._provider.name,
                "local content admission rejected the provider result",
                provider_run_id=pre_admission.provider_run_id,
            )
        return admitted


# Static conformance makes accidental signature drift visible to mypy and reviewers.
_retrieval_service: type[RetrievalService] = ConfiguredRetrievalService


__all__ = [
    "ConfiguredRetrievalService",
    "ProviderOperationFactory",
    "RawCapturePort",
    "RetrievalExecutionRecorder",
]
