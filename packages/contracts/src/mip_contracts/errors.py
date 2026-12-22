"""The typed error hierarchy (Architecture B.2, C.6, C.14).

Two families matter most:

* :class:`InvariantViolation` — a caller tried to make an illegal state real. Every
  subclass names exactly one rule so callers can test against it using ``contracts``
  fixtures without a Postgres instance.
* :class:`NotInMVP` — a stubbed surface whose invocation would be a *design error*, not
  a missing feature. Stubs that legitimately have nothing to say return empty/None; a
  stub raises ``NotInMVP`` only where silently returning nothing would let a caller
  believe work happened.
"""

from __future__ import annotations


class MipError(Exception):
    """Root of every error this system raises deliberately."""


class NotInMVP(MipError):
    """A surface deliberately unimplemented at this build step.

    Raised by stubs where returning a neutral value would hide a design error — e.g.
    asking the stub ``store`` to persist a fact, or routing a task kind the MVP
    ``llm`` narrow surface does not serve.
    """

    def __init__(self, surface: str, arrives_at: str | None = None) -> None:
        detail = f"{surface} is not implemented in this build step"
        if arrives_at:
            detail += f"; it arrives at {arrives_at}"
        super().__init__(detail)
        self.surface = surface
        self.arrives_at = arrives_at


# --------------------------------------------------------------------------------------
# Store invariants (Architecture B.2 / E.3 — every invariant exists twice: API + DB)
# --------------------------------------------------------------------------------------


class InvariantViolation(MipError):
    """A write that would make an illegal state representable."""


class ResearchAbsentForbidden(InvariantViolation):
    """FR8 / Core rail 1: ``resolved_by='research' AND state='ABSENT'`` is unrepresentable."""


class SupersessionRequired(InvariantViolation):
    """Tech §2: facts accrete. A superseding write closes ``valid_to``; it never overwrites."""


class IllegalRenderTransition(InvariantViolation):
    """Tech §6: ``draft -> review_pending -> review_passed -> delivered -> actioned|dismissed``."""


class MissingResearchProvenance(InvariantViolation):
    """Tech §2 CHECK: ``source_kind='llm_research'`` requires ``research_run_id`` + ``source_url``."""


class DoNotTrackForbidden(InvariantViolation):
    """Deprecated compatibility error for the retired ``dnt`` write veto.

    .. deprecated:: 1.1
       Kept for one release so historical callers can still import it. No current
       contract or store error mapping raises it.
    """


class SlotNotApplicable(InvariantViolation):
    """A slot outside the household's applicable set cannot be resolved."""


class MonotonicSlotViolation(InvariantViolation):
    """Tech §2: slot transitions are monotone per run (UNKNOWN -> resolved)."""


class CacheKeyConflict(InvariantViolation):
    """Tech §2: ``research_run.cache_key`` is UNIQUE — same input in window returns the row."""


class AppearanceImmutable(InvariantViolation):
    """FR5: ``digest_appearance_ts`` is append-only; the system's job is timestamps."""


class SourceRecordImmutable(InvariantViolation):
    """A source record's identity/linkage cannot be replaced or silently rebound."""


class WriterNotAuthorized(InvariantViolation):
    """Architecture C.2 writer registry: every table has exactly one owning write API."""


class EvidenceRecordImmutable(InvariantViolation):
    """ADR-0021: evidence records are append-only.

    Record identity is derived from (household, run, claim), so re-appending an identical
    record is an idempotent no-op — that is what makes re-mapping safe. Re-appending
    *different* content under the same identity is a rewrite of history and is refused;
    the append-only way to change a judgment is a new record that supersedes this one.
    """


class ResearchRelationshipImmutable(InvariantViolation):
    """ADR-0020 Open Point 7: research-derived relationship edges are append-only.

    Edge identity is derived from the household, its two endpoints, the relationship type
    and the source URL, so re-mapping the same source is an idempotent no-op. Asserting
    something *different* under that identity is a rewrite; the append-only way to retire
    an edge is a new row naming it in ``supersedes_fact_id`` (ADR-0020 §6.3), which is also
    what keeps the tombstoned provenance a member correction needs a target for.
    """


class ProfileImmutable(InvariantViolation):
    """ADR-0023: a profiled adult's instantiation origin is append-only.

    Research posture and refresh cadence have their own narrow write method. A changed
    person, basis, source, human, timestamp, or origin flag is a re-instantiation and is
    refused rather than quietly turning history into a different assertion.
    """


class FeatureMeasurementImmutable(InvariantViolation):
    """Issue #618 S3: ``feature_measurement`` rows are append-only.

    Identity is derived from ``(household_id, person_id, feature_key, feature_version,
    computed_as_of)``, so re-appending an identical measurement is an idempotent no-op —
    the recompute path can always replay safely. Re-appending *different* content under
    the same identity is a rewrite of history and is refused; a changed value needs a new
    ``computed_as_of`` or a new ``feature_version``.
    """


class FeatureAdmissionConcurrentTransition(InvariantViolation):
    """Issue #618 S3: the feature admission ledger's expected sequence no longer holds.

    ``record_feature_admission`` is a compare-and-set append: the caller states the
    sequence it believes is current, and the store refuses when another writer's event
    landed first, exactly as :class:`ActivationConcurrentTransition` does for activation.
    """


class FeatureAdmissionHistoryImmutable(InvariantViolation):
    """Issue #618 S3: ``feature_admission_event`` rows are append-only.

    #622 owns the trial/adopt/rollback judgment; this table is the durable record of that
    judgment's effect and never rewrites or removes a past entry.
    """


class EvaluationInvariantViolation(InvariantViolation):
    """A Phase 6 aggregate, lineage, lifecycle, or append-only invariant was violated."""


class ActivationInvariantViolation(InvariantViolation):
    """A Phase 8.1 activation history, gate, or compare-and-append rule was violated."""


class ActivationConcurrentTransition(ActivationInvariantViolation):
    """The expected applied state no longer matches the latest durable transition."""


class ActivationGateMissing(ActivationInvariantViolation):
    """An active transition lacks one or more current affirmative gate records."""


class ActivationHistoryImmutable(ActivationInvariantViolation):
    """Activation evidence and transitions are append-only."""


class ActivationIdempotencyConflict(ActivationInvariantViolation):
    """A request fingerprint was reused for a different activation payload."""


class EvaluationCancellationRequested(MipError):
    """A durable evaluation cancellation was observed at an outbound/stage boundary."""


# --------------------------------------------------------------------------------------
# LLM service errors (Architecture C.6)
# --------------------------------------------------------------------------------------


class LLMError(MipError):
    """Root of the LLMService error family."""


class LLMRefused(LLMError):
    """A policy refusal. Never internally retried for research tasks (F3.13).

    Refusal is operational, not evidential: the *caller's* routing chain advances.
    """

    def __init__(self, provider: str, reason: str) -> None:
        super().__init__(f"{provider} refused: {reason}")
        self.provider = provider
        self.reason = reason


class LLMSchemaError(LLMError):
    """Structured output failed validation after bounded retries."""

    def __init__(self, attempts: int, detail: str = "") -> None:
        super().__init__(f"schema validation failed after {attempts} attempt(s): {detail}")
        self.attempts = attempts
        self.detail = detail


class LLMUnavailable(LLMError):
    """Transport or provider outage."""

    def __init__(self, provider: str, detail: str = "") -> None:
        super().__init__(f"{provider} unavailable: {detail}")
        self.provider = provider
        self.detail = detail


class LLMTimeout(LLMUnavailable):
    """A provider or local transport exceeded its configured request deadline."""


class LLMPreDispatchFailure(LLMUnavailable):
    """The adapter proves the request did not leave the process."""


class LLMProviderOutcomeUnknown(LLMUnavailable):
    """Dispatch may have occurred, so automatic retry could double-spend."""


# --------------------------------------------------------------------------------------
# Other component-boundary errors
# --------------------------------------------------------------------------------------


class ConnectorError(MipError):
    """Root of connector failures that are safe to degrade for one pass."""


class ConnectorUnavailable(ConnectorError):
    """Transport failure in a connector. MISS is a value, not an exception (Tech §3);
    only transport failures raise, and enrichment converts them to UNKNOWN (F3.7)."""


class CacheUnavailable(MipError):
    """A cache substrate outage; cache failure must not become a domain answer."""


class LicenseNotConfirmed(MipError):
    """F9.3: a paid connector refuses to run in production until ``license_confirmed``."""


class DeliveryFailed(MipError):
    def __init__(self, detail: str, *, retryable: bool) -> None:
        super().__init__(detail)
        self.retryable = retryable


class RecipientNotAllowed(MipError):
    """F9.7 / Functional §1: the recipient allowlist is a hard fail. No send path to a subject."""


class GateInfrastructureFailure(MipError):
    """Gates never raise on *content* — only on infrastructure (Architecture C.7)."""


class ConfigError(MipError):
    """A configuration the system refuses to start with."""


class SelfGradingForbidden(ConfigError):
    """F8.2b: a reviewer model may not be a producer model at any call site."""


class ReviewPolicyUnqualified(ConfigError):
    """A configured review route lacks the evidence required by its independence policy."""


class RenderHeld(MipError):
    """A render is deliberately held because no qualified review path may surface it."""


class GraphRebuildNotLeased(InvariantViolation):
    """Phase 8.6: a graph rebuild commits under its lease or not at all."""


class GraphRebuildConcurrent(InvariantViolation):
    """Phase 8.6: one rebuild owner. The loser is refused, never queued behind it."""


class GraphRebuildVersionReused(InvariantViolation):
    """Phase 8.6: a ``rebuild_version`` names exactly one rebuild, forever.

    A second receipt under an existing version would leave the receipt log unable to say
    which run produced the current edge set. PostgreSQL refuses it with a primary key
    regardless; both stores raise this before the write so they fail identically under one
    conformance suite rather than one raising a driver error and the other accepting.
    """


class CoPresenceGateClosed(InvariantViolation):
    """Phase 8.6 / F5.1: a production co-presence edge needs every ``access_rfid`` gate.

    Raised on the write path *and* enforced inside the PostgreSQL function, so a forged
    row cannot be inserted by a caller that skips the repository.
    """


class BudgetExhausted(MipError):
    """F3.3: on breach the queue holds, ranked. Never overspend, never force-enrich."""


__all__ = [
    "ActivationConcurrentTransition",
    "ActivationGateMissing",
    "ActivationHistoryImmutable",
    "ActivationIdempotencyConflict",
    "ActivationInvariantViolation",
    "AppearanceImmutable",
    "BudgetExhausted",
    "CacheKeyConflict",
    "CacheUnavailable",
    "ConfigError",
    "ConnectorError",
    "ConnectorUnavailable",
    "CoPresenceGateClosed",
    "DeliveryFailed",
    "DoNotTrackForbidden",
    "EvaluationInvariantViolation",
    "EvidenceRecordImmutable",
    "FeatureAdmissionConcurrentTransition",
    "FeatureAdmissionHistoryImmutable",
    "FeatureMeasurementImmutable",
    "GateInfrastructureFailure",
    "GraphRebuildConcurrent",
    "GraphRebuildNotLeased",
    "GraphRebuildVersionReused",
    "IllegalRenderTransition",
    "InvariantViolation",
    "LLMError",
    "LLMRefused",
    "LLMSchemaError",
    "LLMUnavailable",
    "LicenseNotConfirmed",
    "MipError",
    "MissingResearchProvenance",
    "MonotonicSlotViolation",
    "NotInMVP",
    "ProfileImmutable",
    "RecipientNotAllowed",
    "RenderHeld",
    "ReviewPolicyUnqualified",
    "ResearchAbsentForbidden",
    "ResearchRelationshipImmutable",
    "SourceRecordImmutable",
    "SelfGradingForbidden",
    "SlotNotApplicable",
    "SupersessionRequired",
    "WriterNotAuthorized",
]
