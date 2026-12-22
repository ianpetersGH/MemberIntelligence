"""Sealed retrieval planning (issue #465, slice O1).

Planning is deliberately a pure boundary around two injected reads: a source that returns
already-narrowed :class:`~mip_contracts.research.ResearchSeed` values, and R1's request
factory.  It has no provider, retrieval service, retrieval-result store, pricing, preflight,
or dispatch collaborator.  The returned manifest is plaintext only in memory; the CLI hands
its canonical bytes directly to the encrypted vault entry point.
"""

from __future__ import annotations

import hashlib
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from mip_contracts.ids import ProfileId
from mip_contracts.research import ResearchSeed
from mip_contracts.retrieval import RetrievalRequest, retrieval_request_checksum
from mip_contracts.source_chassis import canonical_json

RETRIEVAL_COHORT_FORMAT_VERSION: Literal["mip-retrieval-cohort-v1"] = "mip-retrieval-cohort-v1"
RETRIEVAL_PLAN_FORMAT_VERSION: Literal["mip-retrieval-plan-v1"] = "mip-retrieval-plan-v1"
RETRIEVAL_CONFIG_FORMAT_VERSION: Literal["mip-retrieval-config-v1"] = "mip-retrieval-config-v1"
RETRIEVAL_PLAN_VAULT_NAMESPACE = "retrieval-plans"

_MIN_PERSON_RESEARCH_REPEATS = 1
_MAX_PERSON_RESEARCH_REPEATS = 5
_EXACT_INT_LIMIT_FIELDS = (
    "max_retry_attempts",
    "repeats",
    "call_ceiling",
    "batch_call_ceiling",
)
_EXACT_DECIMAL_LIMIT_FIELDS = ("call_ceiling_money", "batch_ceiling_money")

Sha256 = str


def _sha256(value: object) -> Sha256:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


class RetrievalPlanCohort(BaseModel):
    """Operator-selected opaque profile IDs; no profile content belongs in this file."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    format_version: Literal["mip-retrieval-cohort-v1"] = RETRIEVAL_COHORT_FORMAT_VERSION
    cohort_id: str = Field(min_length=1)
    cohort_version: str = Field(min_length=1)
    profile_ids: tuple[ProfileId, ...] = Field(min_length=1)

    @field_validator("cohort_id", "cohort_version")
    @classmethod
    def _metadata_is_normalized(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("retrieval cohort ID and version must be non-empty")
        return normalized

    @model_validator(mode="after")
    def _profiles_are_unique_and_ordered(self) -> RetrievalPlanCohort:
        if len(self.profile_ids) != len(set(self.profile_ids)):
            raise ValueError("retrieval cohort contains duplicate profile IDs")
        ordered = tuple(sorted(self.profile_ids, key=str))
        if self.profile_ids != ordered:
            raise ValueError("retrieval cohort profile IDs must be in deterministic order")
        return self

    @property
    def checksum(self) -> Sha256:
        return _sha256(self.model_dump(mode="json"))


class RetrievalPlanRequest(BaseModel):
    """One opaque subject reference and its exact provider-neutral request."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile_id: ProfileId
    repeat_ordinal: int = Field(
        ge=_MIN_PERSON_RESEARCH_REPEATS,
        le=_MAX_PERSON_RESEARCH_REPEATS,
        strict=True,
    )
    request_checksum: Sha256 = Field(pattern=r"^[0-9a-f]{64}$")
    request: RetrievalRequest

    @model_validator(mode="after")
    def _request_checksum_matches(self) -> RetrievalPlanRequest:
        expected = _request_checksum(self.request)
        if self.request_checksum != expected:
            raise ValueError("retrieval plan request checksum does not match its content")
        return self


class RetrievalPlanManifest(BaseModel):
    """Versioned, self-verifying plaintext that is stored only as encrypted bytes."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    format_version: Literal["mip-retrieval-plan-v1"] = RETRIEVAL_PLAN_FORMAT_VERSION
    cohort_id: str = Field(min_length=1)
    cohort_version: str = Field(min_length=1)
    cohort_checksum: Sha256 = Field(pattern=r"^[0-9a-f]{64}$")
    repeat_count: int = Field(
        ge=_MIN_PERSON_RESEARCH_REPEATS,
        le=_MAX_PERSON_RESEARCH_REPEATS,
        strict=True,
    )
    request_factory_version: str = Field(min_length=1)
    request_schema_id: str = Field(min_length=1)
    request_schema_version: str = Field(min_length=1)
    request_schema_checksum: Sha256 = Field(pattern=r"^[0-9a-f]{64}$")
    retrieval_config_format_version: Literal["mip-retrieval-config-v1"] = (
        RETRIEVAL_CONFIG_FORMAT_VERSION
    )
    retrieval_config_checksum: Sha256 = Field(pattern=r"^[0-9a-f]{64}$")
    requests_checksum: Sha256 = Field(pattern=r"^[0-9a-f]{64}$")
    manifest_checksum: Sha256 = Field(pattern=r"^[0-9a-f]{64}$")
    requests: tuple[RetrievalPlanRequest, ...] = Field(min_length=1)

    @field_validator(
        "cohort_id",
        "cohort_version",
        "request_factory_version",
        "request_schema_id",
        "request_schema_version",
    )
    @classmethod
    def _metadata_is_normalized(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized or normalized != value:
            raise ValueError("retrieval plan version metadata must be normalized")
        return normalized

    @model_validator(mode="after")
    def _sealed_checksums_match(self) -> RetrievalPlanManifest:
        identities = tuple((row.profile_id, row.repeat_ordinal) for row in self.requests)
        if len(identities) != len(set(identities)):
            raise ValueError("retrieval plan contains duplicate profile/repeat identities")
        if identities != tuple(sorted(identities, key=lambda item: (str(item[0]), item[1]))):
            raise ValueError(
                "retrieval plan requests must be in deterministic profile/repeat order"
            )
        profile_ids = tuple(dict.fromkeys(row.profile_id for row in self.requests))
        if profile_ids != tuple(sorted(profile_ids, key=str)):
            raise ValueError("retrieval plan profiles must be in deterministic order")
        expected_ordinals = tuple(range(1, self.repeat_count + 1))
        for profile_id in profile_ids:
            ordinals = tuple(
                row.repeat_ordinal for row in self.requests if row.profile_id == profile_id
            )
            if ordinals != expected_ordinals:
                raise ValueError(
                    "retrieval plan requests do not match the sealed configured repeat count"
                )
        idempotency_keys = tuple(row.request.idempotency_key for row in self.requests)
        if len(idempotency_keys) != len(set(idempotency_keys)):
            raise ValueError("retrieval plan request idempotency keys must be globally unique")
        cohort_document = {
            "format_version": RETRIEVAL_COHORT_FORMAT_VERSION,
            "cohort_id": self.cohort_id,
            "cohort_version": self.cohort_version,
            "profile_ids": [str(profile_id) for profile_id in profile_ids],
        }
        if self.cohort_checksum != _sha256(cohort_document):
            raise ValueError("retrieval plan cohort checksum does not match its requests")
        if any(
            row.request.schema_id != self.request_schema_id
            or row.request.schema_version != self.request_schema_version
            or row.request.schema_checksum != self.request_schema_checksum
            for row in self.requests
        ):
            raise ValueError("retrieval plan requests do not share the sealed schema metadata")
        if self.requests_checksum != _requests_checksum(self.requests):
            raise ValueError("retrieval plan requests checksum does not match its content")
        if self.manifest_checksum != _manifest_checksum(self):
            raise ValueError("retrieval plan manifest checksum does not match its content")
        return self

    def canonical_bytes(self) -> bytes:
        """Return deterministic UTF-8 bytes; the caller must encrypt before persistence."""
        return (canonical_json(self.model_dump(mode="json")) + "\n").encode("utf-8")


class ReadOnlyResearchSeedSource(Protocol):
    """The complete source-store authority O1 accepts.

    The implementation must prove its authority before reading and must return the narrow
    six-field type directly.  No snapshot, profile model, fact, slot, or writer is exposed.
    """

    def require_read_only_authority(self) -> None: ...

    def read_research_seeds(
        self, profile_ids: tuple[ProfileId, ...]
    ) -> Mapping[ProfileId, ResearchSeed]: ...

    def close(self) -> None: ...


class RequestFactory(Protocol):
    """R1's exact callable shape, loaded by entry-point string at the CLI boundary."""

    def __call__(
        self, seed: ResearchSeed, *, repeat_ordinal: int, version: str = ...
    ) -> RetrievalRequest: ...


def load_retrieval_cohort(payload: bytes) -> RetrievalPlanCohort:
    """Load an opaque cohort without echoing possibly malformed input in errors."""
    try:
        return RetrievalPlanCohort.model_validate_json(payload)
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("invalid retrieval planning cohort") from exc


def _request_checksum(request: RetrievalRequest) -> Sha256:
    """Use C4/D2's exact serialized-request checksum for direct intent handoff."""
    return retrieval_request_checksum(request)


def _requests_checksum(requests: tuple[RetrievalPlanRequest, ...]) -> Sha256:
    return _sha256(
        [
            {
                "profile_id": str(row.profile_id),
                "repeat_ordinal": row.repeat_ordinal,
                "request_checksum": row.request_checksum,
            }
            for row in requests
        ]
    )


def _manifest_checksum_document(manifest: RetrievalPlanManifest) -> dict[str, object]:
    return manifest.model_dump(mode="json", exclude={"manifest_checksum"})


def _manifest_checksum(manifest: RetrievalPlanManifest) -> Sha256:
    return _sha256(_manifest_checksum_document(manifest))


@dataclass(frozen=True)
class _RetrievalConfigSnapshot:
    repeat_count: int
    checksum: Sha256


def _is_exact_supported_config_model(value: object, *, class_name: str) -> bool:
    """Recognize the optional component nominally without importing it into orchestrator."""
    model_type = type(value)
    # The orchestrator package deliberately has no retrieval-package dependency.  This exact
    # nominal check keeps that import rail while refusing arbitrary BaseModels and subclasses.
    supported_module = "mip_" + "retrieval.settings"
    owner_module = sys.modules.get(supported_module)
    return (
        isinstance(value, BaseModel)
        and model_type.__module__ == supported_module
        and model_type.__qualname__ == class_name
        and model_type.__bases__ == (BaseModel,)
        and owner_module is not None
        and getattr(owner_module, class_name, None) is model_type
    )


def _validated_retrieval_config_snapshot(config: object) -> _RetrievalConfigSnapshot:
    """Revalidate one exact config snapshot before any profile-store authority is used."""
    if not _is_exact_supported_config_model(config, class_name="RetrievalConfig"):
        raise TypeError("retrieval config must be the supported RetrievalConfig type")
    config_model = cast(BaseModel, config)
    limits = getattr(config_model, "limits", None)
    if not _is_exact_supported_config_model(limits, class_name="RetrievalLimits"):
        raise TypeError("retrieval config limits must be the supported RetrievalLimits type")
    config_type = type(config_model)

    # Pydantic model_copy/model_construct can bypass validation.  Capture Python values first:
    # JSON would normalize bool to 1 and erase the exact type evidence this boundary needs.
    raw_document = config_type.model_dump(config_model, mode="python", warnings="error")
    if not isinstance(raw_document, dict):
        raise TypeError("retrieval config must serialize to an object")
    raw_limits = raw_document.get("limits")
    if not isinstance(raw_limits, dict):
        raise TypeError("retrieval config limits must serialize to an object")
    for field_name in _EXACT_INT_LIMIT_FIELDS:
        if type(raw_limits.get(field_name)) is not int:
            raise TypeError(f"retrieval config {field_name} must be an exact integer")
    for field_name in _EXACT_DECIMAL_LIMIT_FIELDS:
        if type(raw_limits.get(field_name)) is not Decimal:
            raise TypeError(f"retrieval config {field_name} must be an exact Decimal")

    # Strictly re-run every field and cross-field validator against the detached Python
    # snapshot before any JSON conversion or source-store access.
    validated = config_type.model_validate(raw_document, strict=True)
    validated_limits = getattr(validated, "limits", None)
    if not _is_exact_supported_config_model(validated_limits, class_name="RetrievalLimits"):
        raise TypeError("validated retrieval config did not produce RetrievalLimits")
    validated_python_document = config_type.model_dump(validated, mode="python", warnings="error")
    if raw_document != validated_python_document:
        raise ValueError("retrieval config snapshot changed during strict revalidation")
    repeat_count = getattr(validated_limits, "repeats", None)
    if type(repeat_count) is not int:
        raise TypeError("validated retrieval config repeat count must be an integer")
    validated_json_document = config_type.model_dump(validated, mode="json", warnings="error")
    return _RetrievalConfigSnapshot(
        repeat_count=repeat_count,
        checksum=_sha256(validated_json_document),
    )


def retrieval_config_checksum(config: object) -> Sha256:
    """Bind the exact validated retrieval config, never raw YAML key ordering."""
    return _validated_retrieval_config_snapshot(config).checksum


def _validated_factory_request(request: object) -> RetrievalRequest:
    """Revalidate a factory result so bypass-constructed requests cannot enter a plan."""
    if not isinstance(request, RetrievalRequest):
        raise TypeError("retrieval request factory must return RetrievalRequest")
    validated = RetrievalRequest.model_validate(request.model_dump(mode="python"))
    if validated != request:
        raise ValueError("retrieval request factory returned nonconforming request content")
    return request


def build_retrieval_plan(
    cohort: RetrievalPlanCohort,
    *,
    source: ReadOnlyResearchSeedSource,
    request_factory: RequestFactory,
    request_factory_version: str,
    retrieval_config: object,
) -> RetrievalPlanManifest:
    """Build a sealed deterministic plan without a provider or result-store dependency."""
    if not request_factory_version.strip():
        raise ValueError("request factory version must be non-empty")
    config_snapshot = _validated_retrieval_config_snapshot(retrieval_config)
    repeat_count = config_snapshot.repeat_count
    repeat_ordinals = tuple(range(1, repeat_count + 1))
    source.require_read_only_authority()
    seeds = source.read_research_seeds(cohort.profile_ids)
    if set(seeds) != set(cohort.profile_ids):
        raise ValueError("read-only profile source did not return the exact requested cohort")
    if any(not isinstance(seed, ResearchSeed) for seed in seeds.values()):
        raise TypeError("read-only profile source must narrow profiles to ResearchSeed")

    rows = tuple(
        RetrievalPlanRequest(
            profile_id=profile_id,
            repeat_ordinal=repeat_ordinal,
            request_checksum=_request_checksum(request),
            request=request,
        )
        for profile_id in cohort.profile_ids
        for repeat_ordinal in repeat_ordinals
        for request in (
            _validated_factory_request(
                request_factory(
                    seeds[profile_id],
                    repeat_ordinal=repeat_ordinal,
                    version=request_factory_version,
                )
            ),
        )
    )
    first = rows[0].request
    if first.schema_id is None or first.schema_version is None or first.schema_checksum is None:
        raise ValueError("retrieval request factory returned unversioned schema metadata")
    requests_checksum = _requests_checksum(rows)
    values: dict[str, object] = {
        "format_version": RETRIEVAL_PLAN_FORMAT_VERSION,
        "cohort_id": cohort.cohort_id.strip(),
        "cohort_version": cohort.cohort_version.strip(),
        "cohort_checksum": cohort.checksum,
        "repeat_count": repeat_count,
        "request_factory_version": request_factory_version.strip(),
        "request_schema_id": first.schema_id,
        "request_schema_version": first.schema_version,
        "request_schema_checksum": first.schema_checksum,
        "retrieval_config_format_version": RETRIEVAL_CONFIG_FORMAT_VERSION,
        "retrieval_config_checksum": config_snapshot.checksum,
        "requests_checksum": requests_checksum,
        "requests": rows,
    }
    checksum_values = dict(values)
    checksum_values["requests"] = [row.model_dump(mode="json") for row in rows]
    values["manifest_checksum"] = _sha256(checksum_values)
    return RetrievalPlanManifest.model_validate(values)


def load_retrieval_plan(payload: bytes) -> RetrievalPlanManifest:
    """Authenticate the self-seal after the vault has decrypted the payload."""
    try:
        return RetrievalPlanManifest.model_validate_json(payload)
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("invalid or unsealed retrieval plan manifest") from exc


__all__ = [
    "RETRIEVAL_COHORT_FORMAT_VERSION",
    "RETRIEVAL_CONFIG_FORMAT_VERSION",
    "RETRIEVAL_PLAN_FORMAT_VERSION",
    "RETRIEVAL_PLAN_VAULT_NAMESPACE",
    "ReadOnlyResearchSeedSource",
    "RetrievalPlanCohort",
    "RetrievalPlanManifest",
    "RetrievalPlanRequest",
    "build_retrieval_plan",
    "load_retrieval_cohort",
    "load_retrieval_plan",
    "retrieval_config_checksum",
]
