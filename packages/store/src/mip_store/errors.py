"""Translation from Postgres failures back into the ``contracts`` error vocabulary.

Every invariant exists twice (Architecture B.2 / E.3): a typed pre-check in the write API,
and a constraint or trigger in the database as the defense of last resort. The pre-check is
what callers normally see; this module is what they see when something bypassed the API and
the database caught it anyway — so a raw-SQL bypass fails with the *same* typed error a
legitimate caller would have got, rather than an opaque ``psycopg`` exception.

The mapping is data, and it is asserted from both directions: ``test_postgres_bypass``
provokes each database rule with raw SQL and checks the translation lands on the right
:class:`~mip_contracts.errors.InvariantViolation` subclass.
"""

from __future__ import annotations

from mip_contracts.errors import (
    ActivationConcurrentTransition,
    ActivationGateMissing,
    ActivationHistoryImmutable,
    ActivationIdempotencyConflict,
    AppearanceImmutable,
    CacheKeyConflict,
    ConfigError,
    EvaluationInvariantViolation,
    IllegalRenderTransition,
    InvariantViolation,
    MissingResearchProvenance,
    MonotonicSlotViolation,
    ResearchAbsentForbidden,
    SlotNotApplicable,
    SourceRecordImmutable,
    SupersessionRequired,
)

#: Custom SQLSTATEs raised by migration 0001's trigger functions.
SQLSTATE_TO_ERROR: dict[str, type[InvariantViolation]] = {
    "MI040": ActivationConcurrentTransition,
    "MI041": ActivationGateMissing,
    "MI042": ActivationHistoryImmutable,
    "MI043": ActivationIdempotencyConflict,
    "MI063": ActivationGateMissing,
    "MI064": ActivationIdempotencyConflict,
    "MI065": ActivationIdempotencyConflict,
    "MI003": MonotonicSlotViolation,
    "MI004": IllegalRenderTransition,
    "MI005": SupersessionRequired,
    "MI006": AppearanceImmutable,
    "MI007": SlotNotApplicable,
    "MI021": EvaluationInvariantViolation,
    "MI022": EvaluationInvariantViolation,
    "MI023": EvaluationInvariantViolation,
    "MI024": EvaluationInvariantViolation,
    "MI025": EvaluationInvariantViolation,
    "MI026": EvaluationInvariantViolation,
    "MI027": EvaluationInvariantViolation,
    "MI028": EvaluationInvariantViolation,
    "MI029": EvaluationInvariantViolation,
    "MI030": EvaluationInvariantViolation,
    "MI032": SourceRecordImmutable,
}

#: CHECK / UNIQUE constraint names that carry an invariant. A constraint is a better
#: enforcement than a trigger where the rule fits in one expression, so these are the rules
#: Tech §2 asks for as CHECKs by name.
CONSTRAINT_TO_ERROR: dict[str, type[InvariantViolation]] = {
    "slot_research_never_absent": ResearchAbsentForbidden,
    "fact_llm_research_provenance": MissingResearchProvenance,
    "research_run_cache_key_key": CacheKeyConflict,
    "outcome_appearance_pkey": AppearanceImmutable,
    "source_record_pkey": SourceRecordImmutable,
    "evaluation_run_state_check": EvaluationInvariantViolation,
    "evaluation_job_state_check": EvaluationInvariantViolation,
    "evaluation_stage_event_state_check": EvaluationInvariantViolation,
    "evaluation_provider_call_outcome_check": EvaluationInvariantViolation,
    "evaluation_provider_call_nonnegative": EvaluationInvariantViolation,
    "evaluation_provider_call_terminal_time": EvaluationInvariantViolation,
    "evaluation_stage_event_time_shape": EvaluationInvariantViolation,
    "evaluation_stage_one_start_idx": EvaluationInvariantViolation,
    "evaluation_stage_one_terminal_idx": EvaluationInvariantViolation,
}


def translate(exc: BaseException) -> InvariantViolation | None:
    """Return the typed invariant a Postgres error stands for, or ``None``.

    ``None`` means "this was not an invariant violation" — a connection drop, a syntax
    error, a genuine bug. Those are re-raised untouched: swallowing them into an
    ``InvariantViolation`` would tell a caller their data was illegal when the database was
    merely down.
    """
    diag = getattr(exc, "diag", None)
    if diag is None:
        return None

    sqlstate = getattr(diag, "sqlstate", None) or getattr(exc, "sqlstate", None)
    # Migration 0032 has a named diagnostic; MI032 alone remains the historical
    # source-record invariant from the reset baseline.
    if getattr(diag, "constraint_name", None) in {
        "render_review_integrity",
        "render_fallback_status_matches_depth",
    }:
        return IllegalRenderTransition(_message(exc))
    if sqlstate in SQLSTATE_TO_ERROR:
        return SQLSTATE_TO_ERROR[sqlstate](_message(exc))

    constraint = getattr(diag, "constraint_name", None)
    if constraint in CONSTRAINT_TO_ERROR:
        return CONSTRAINT_TO_ERROR[constraint](_message(exc))

    return None


def _message(exc: BaseException) -> str:
    diag = getattr(exc, "diag", None)
    primary = getattr(diag, "message_primary", None) if diag else None
    return str(primary or exc).strip()


class StoreNotConfigured(ConfigError):
    """No DSN was supplied and none could be read from the environment.

    A configuration the system refuses to start with, not an illegal write — so it sits in
    the ``ConfigError`` family, not the invariant one.
    """


__all__ = [
    "CONSTRAINT_TO_ERROR",
    "SQLSTATE_TO_ERROR",
    "StoreNotConfigured",
    "translate",
]
