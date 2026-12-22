"""Configuration and secrets for the retrieval seam (issue #465, slices S1 → A*/G*).

Two halves, deliberately kept apart (the ``mip_llm.settings`` shape):

* :class:`RetrievalSecrets` — reads **exactly** ``MIP_RETRIEVAL_PARALLEL_API_KEY`` from
  the environment. No aliases, no fallbacks, no other names. The value is a
  ``SecretStr``: it never appears in ``repr``, ``model_dump*``, errors, or logs.
* :class:`RetrievalConfig` — the ``config.yaml`` ``retrieval:`` block, disabled by
  default. Mode/tier defaults, repeats, timeout/poll/retry bounds, monetary per-call
  and per-batch ceilings (integer call-count guards ride alongside), and the
  dated/versioned pricing snapshot are all C1/C2 contract types. Domain lists are
  structurally absent — there is no field to populate and any unknown key is refused.

Nothing here performs I/O beyond reading one YAML file and one environment variable.
While ``enabled`` is ``False`` (the default) no provider registry returns a provider
and no network path exists.
"""

from __future__ import annotations

import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from mip_contracts.errors import ConfigError
from mip_contracts.ids import Money
from mip_contracts.retrieval import (
    BillingUnitKind,
    RetrievalMode,
    RetrievalPricingTable,
    RetrievalTier,
)

#: The one approved environment name. Frozen by the Phase 4 allowlist (slice S1):
#: reads outside it fail the environment-surface audit in contracts.
PARALLEL_API_KEY_ENV_VAR = "MIP_RETRIEVAL_PARALLEL_API_KEY"


class RetrievalSecrets(BaseModel):
    """Provider credentials for the retrieval seam.

    Only the allowlisted ``MIP_RETRIEVAL_PARALLEL_API_KEY`` is ever read from the
    environment. The value is a ``SecretStr`` so it is redacted in ``repr`` and in
    every Pydantic serialization. There is deliberately no alias and no fallback
    name: an operator typo must fail loudly, not silently satisfy the read.
    """

    model_config = ConfigDict(extra="forbid")

    parallel_api_key: SecretStr | None = None

    @classmethod
    def from_environment(cls, env: dict[str, str] | None = None) -> RetrievalSecrets:
        """Read exactly ``MIP_RETRIEVAL_PARALLEL_API_KEY`` — no aliases."""
        if env is None:
            value = os.getenv(PARALLEL_API_KEY_ENV_VAR)
        else:
            value = env.get(PARALLEL_API_KEY_ENV_VAR)
        if value is not None and not value.strip():
            raise ConfigError(
                f"{PARALLEL_API_KEY_ENV_VAR} is set but empty; unset it or provide a key"
            )
        return cls(parallel_api_key=SecretStr(value) if value is not None else None)

    def has_parallel_key(self) -> bool:
        return self.parallel_api_key is not None

    def reveal_parallel_api_key(self) -> str | None:
        """The one explicit, audit-named unredaction point (call sites are reviewable)."""
        if self.parallel_api_key is None:
            return None
        return self.parallel_api_key.get_secret_value()


def _validate_money_ceiling(value: Decimal) -> Decimal:
    if not value.is_finite() or value <= 0:
        raise ValueError("a monetary ceiling must be finite and greater than zero")
    return value


class RetrievalLimits(BaseModel):
    """Per-call and per-batch spend ceilings plus dispatch timing bounds.

    Expensive execution is disabled by default and protected by explicit ceilings
    (issue #465 settled decisions). The spend ceilings are **monetary** ``Money``
    limits: one provider call can never exceed ``call_ceiling_money`` and one batch
    can never exceed ``batch_ceiling_money``. The integer ``call_ceiling`` and
    ``batch_call_ceiling`` remain as additional operation-count guards — they may
    trip first, but never substitute for the dollar ceilings.
    """

    model_config = ConfigDict(extra="forbid")

    #: Absolute wall-clock deadline for one provider operation, in seconds.
    call_timeout_seconds: float = Field(default=900.0, gt=0)
    #: How often a research-mode run polls for a terminal status, in seconds.
    poll_interval_seconds: float = Field(default=15.0, gt=0)
    #: Bounded retry budget for *safe* pre-dispatch failures and polling GETs only.
    #: An ambiguous dispatch is never retried (C3's RetrievalOutcomeUnknown).
    max_retry_attempts: int = Field(default=2, ge=0, le=5)
    #: Independent default repeats for person-research evaluation live above the
    #: provider protocol; the provider adapter itself stays one-operation.
    repeats: int = Field(default=2, ge=1, le=5)
    #: Monetary ceiling for one call (all repeats included).
    call_ceiling_money: Money = Field(default=Decimal("5.00"))
    #: Monetary ceiling for one batch.
    batch_ceiling_money: Money = Field(default=Decimal("50.00"))
    #: Additional operation-count ceiling for one call (all repeats included).
    call_ceiling: int = Field(default=4, ge=1)
    #: Additional operation-count ceiling for one batch.
    batch_call_ceiling: int = Field(default=32, ge=1)

    @field_validator("call_ceiling_money", "batch_ceiling_money")
    @classmethod
    def _validate_ceilings_finite_positive(cls, v: Decimal) -> Decimal:
        return _validate_money_ceiling(v)

    @model_validator(mode="after")
    def _ceilings_are_consistent(self) -> RetrievalLimits:
        if self.call_ceiling < self.repeats:
            raise ValueError(
                "call_ceiling cannot be smaller than repeats; every configured repeat "
                "must be representable within one call's ceiling"
            )
        if self.batch_ceiling_money < self.call_ceiling_money:
            raise ValueError("batch_ceiling_money cannot be smaller than call_ceiling_money")
        return self


class RetrievalConfig(BaseModel):
    """The ``config.yaml`` ``retrieval:`` block, as a schema — disabled by default.

    Uses C1/C2 contract types for the neutral vocabulary (mode/tier defaults, the
    dated/versioned pricing snapshot). There is no domain field anywhere: source
    policy is the contracts ``SourcePolicy`` (``after_date`` only), and the shared
    scan forbids domain include/exclude lists from re-entering configuration.
    """

    model_config = ConfigDict(extra="forbid")

    #: Master switch. ``False`` (the default) means: registry yields no providers,
    #: no dispatch, no network. Nothing in this package may flip it implicitly.
    enabled: bool = False
    #: The default neutral provider/mode/tier for composed evaluation runs. Plain
    #: closed-vocabulary values; provider *adapters* are entry-point strings, not imports.
    default_provider: str = "parallel"
    #: Issue #465 settles Research/standard as the default evaluation posture.
    default_mode: RetrievalMode = RetrievalMode.research
    default_tier: RetrievalTier = RetrievalTier.standard
    limits: RetrievalLimits = Field(default_factory=RetrievalLimits)
    #: Dated/versioned pricing snapshot (C2): a frozen contract model with its own
    #: derived-verified checksum, so dry-run and execution can pin the exact price set.
    pricing: RetrievalPricingTable | None = None

    @field_validator("default_provider")
    @classmethod
    def _validate_default_provider(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("default_provider must be a non-empty string")
        return v.strip()

    def estimated_batch_cost(self, calls: int) -> Money:
        """A conservative dry-run estimate for ``calls`` provider operations.

        Respects the matched pricing row's :class:`RetrievalBillingUnit` — the price
        is per unit, and the unit count is derived from the operation count by the
        unit's kind:

        - ``requests`` (per_unit_count N): ``ceil(calls / N)`` units;
        - ``results``/``custom``: unit count is unknowable before dispatch, so
          estimating would fabricate a number — fail closed instead.

        Raises :class:`ConfigError` when no pricing snapshot is configured or no row
        matches the configured provider/mode/tier: missing pricing is never silently
        estimated as ``$0``.
        """
        if self.pricing is None:
            raise ConfigError(
                "no retrieval pricing snapshot configured; dry-run cost is unavailable "
                "(fail closed — missing pricing is never estimated as $0)"
            )
        for row in self.pricing.rows:
            if (
                row.provider == self.default_provider
                and row.mode is self.default_mode
                and row.tier is self.default_tier
            ):
                unit = row.billing_unit
                if unit.kind is not BillingUnitKind.requests:
                    raise ConfigError(
                        f"cannot estimate cost for billing unit kind {unit.kind.value!r} "
                        "before dispatch (fail closed)"
                    )
                per = unit.per_unit_count
                if per <= 0:
                    raise ConfigError("billing unit per_unit_count must be positive")
                # ceil(calls / per) via integer-style ceiling division on Decimal.
                units = (Decimal(calls) + per - Decimal(1)) // per
                return Money(row.unit_price * units)
        raise ConfigError(
            f"no pricing row for provider {self.default_provider!r}, "
            f"mode {self.default_mode.value}, tier {self.default_tier.value}; "
            "dry-run cost is unavailable (fail closed)"
        )


def load_retrieval_secrets(env: dict[str, str] | None = None) -> RetrievalSecrets:
    """Load provider secrets from the (allowlisted) environment."""
    return RetrievalSecrets.from_environment(env)


def load_retrieval_config(
    path: str | Path,
    *,
    section: str = "retrieval",
) -> RetrievalConfig:
    """Load the ``retrieval:`` block from ``config.yaml``; unknown fields are refused."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: expected a mapping at the top level")
    block = raw.get(section, {})
    if block is None:
        block = {}
    if not isinstance(block, dict):
        raise ConfigError(f"{path}: {section!r} must be a mapping")
    return build_retrieval_config(block)


def build_retrieval_config(block: dict[str, Any]) -> RetrievalConfig:
    """The parsed-mapping half of :func:`load_retrieval_config`, exposed for tests."""
    try:
        return RetrievalConfig.model_validate(block)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


__all__ = [
    "PARALLEL_API_KEY_ENV_VAR",
    "RetrievalConfig",
    "RetrievalLimits",
    "RetrievalSecrets",
    "build_retrieval_config",
    "load_retrieval_config",
    "load_retrieval_secrets",
]
