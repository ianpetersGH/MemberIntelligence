"""Retrieval-vault reference and retention contracts (issue #465, slice D4).

The retrieval result remains immutable.  Liveness is projected into an append-only
reference index, and retirement is represented by separate append-only tombstones.
Only opaque identities, checksums, closed roles, counts, and timestamps cross this
boundary; tombstones never contain vault paths or artifact plaintext.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .retrieval import RetrievalArtifactRole

_REFERENCE_SEPARATOR = "\x1f"

# The two retrieval-only vault namespaces are a D4 retention boundary.  They live
# here rather than in the ingest adapter so the contracts-only orchestrator can
# exclude them from territorial-deed retention without taking an ingest dependency.
RETRIEVAL_RAW_NAMESPACE = "retrieval-raw"
RETRIEVAL_ADMITTED_NAMESPACE = "retrieval-admitted"
RETRIEVAL_VAULT_NAMESPACES = frozenset({RETRIEVAL_RAW_NAMESPACE, RETRIEVAL_ADMITTED_NAMESPACE})


def is_retrieval_vault_path(root: str | Path, path: str | Path) -> bool:
    """Classify a reserved retrieval namespace lexically, without following links."""

    root_path = Path(root).absolute()
    candidate = Path(path).absolute()
    try:
        relative = candidate.relative_to(root_path)
    except ValueError:
        return False
    return bool(relative.parts and relative.parts[0] in RETRIEVAL_VAULT_NAMESPACES)


def retrieval_reference_key(
    result_id: str,
    artifact_id: str,
    role: RetrievalArtifactRole | str,
    checksum: str,
) -> str:
    """Return the stable opaque identity used by both Python and migration backfill."""

    role_value = role.value if isinstance(role, RetrievalArtifactRole) else str(role)
    material = _REFERENCE_SEPARATOR.join((str(result_id), artifact_id, role_value, checksum))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def retrieval_reference_set_checksum(reference_keys: tuple[str, ...]) -> str:
    """Bind a tombstone to one deterministically sorted live-reference snapshot."""

    canonical = json.dumps(sorted(reference_keys), separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sha256(value: Any, *, field: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ValueError(f"{field} must be a lowercase SHA-256 hex digest")
    return value


def _aware(value: Any, *, field: str) -> Any:
    if isinstance(value, datetime) and value.tzinfo is None:
        raise ValueError(f"{field} datetime must be timezone-aware")
    return value


class RetrievalRetentionReason(StrEnum):
    """Closed reason stored in retrieval artifact/reference tombstones."""

    expired = "retention_expired"


class RetrievalRetentionReference(BaseModel):
    """One live or eligible reference projected from an immutable result row.

    ``reference_key`` is the SHA-256 of the stable result/reference identity.  It is
    the only per-reference value copied into a tombstone, preventing an artifact ID
    from becoming a plaintext side channel in the retirement ledger.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    reference_key: str
    checksum: str
    role: RetrievalArtifactRole
    referenced_at: datetime

    @field_validator("reference_key", mode="before")
    @classmethod
    def _validate_reference_key(cls, value: Any) -> str:
        return _sha256(value, field="reference_key")

    @field_validator("checksum", mode="before")
    @classmethod
    def _validate_checksum(cls, value: Any) -> str:
        return _sha256(value, field="checksum")

    @field_validator("referenced_at", mode="before")
    @classmethod
    def _validate_referenced_at(cls, value: Any) -> Any:
        return _aware(value, field="referenced_at")


class RetrievalRetentionCandidates(BaseModel):
    """Deterministically ordered live references and their cutoff eligibility."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cutoff: datetime
    active_references: tuple[RetrievalRetentionReference, ...] = ()
    eligible_references: tuple[RetrievalRetentionReference, ...] = ()

    @field_validator("cutoff", mode="before")
    @classmethod
    def _validate_cutoff(cls, value: Any) -> Any:
        return _aware(value, field="cutoff")

    @model_validator(mode="after")
    def _validate_subset_and_order(self) -> RetrievalRetentionCandidates:
        active = tuple(
            sorted(
                self.active_references,
                key=lambda row: (row.checksum, row.referenced_at, row.reference_key),
            )
        )
        eligible = tuple(
            sorted(
                self.eligible_references,
                key=lambda row: (row.checksum, row.referenced_at, row.reference_key),
            )
        )
        if self.active_references != active or self.eligible_references != eligible:
            raise ValueError("retrieval retention references must be deterministically ordered")
        active_keys = {row.reference_key for row in active}
        if len(active_keys) != len(active):
            raise ValueError("active retrieval retention reference identities must be unique")
        if any(row.reference_key not in active_keys for row in eligible):
            raise ValueError("eligible retrieval references must be an active subset")
        if any(row.referenced_at >= self.cutoff for row in eligible):
            raise ValueError("eligible retrieval references must strictly predate cutoff")
        return self


class RetrievalArtifactTombstone(BaseModel):
    """Append-only, path-free proof that one ciphertext checksum was retired."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    checksum: str
    reason: RetrievalRetentionReason = RetrievalRetentionReason.expired
    cutoff: datetime
    tombstoned_at: datetime
    reference_count: int = Field(ge=0)
    reference_set_checksum: str

    @field_validator("checksum", "reference_set_checksum", mode="before")
    @classmethod
    def _validate_checksums(cls, value: Any, info: Any) -> str:
        return _sha256(value, field=info.field_name)

    @field_validator("cutoff", "tombstoned_at", mode="before")
    @classmethod
    def _validate_times(cls, value: Any, info: Any) -> Any:
        return _aware(value, field=info.field_name)

    @model_validator(mode="after")
    def _validate_time_order(self) -> RetrievalArtifactTombstone:
        if self.tombstoned_at < self.cutoff:
            raise ValueError("retrieval artifact tombstone cannot predate its cutoff")
        return self


class RetrievalRetentionReport(BaseModel):
    """One path-free retrieval retention plan or applied outcome."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dry_run: bool
    cutoff: datetime
    active_references: int = Field(ge=0)
    eligible_references: int = Field(ge=0)
    protected_artifacts: int = Field(ge=0)
    eligible_artifacts: int = Field(ge=0)
    unreferenced_artifacts: int = Field(ge=0)
    tombstoned_artifacts: int = Field(default=0, ge=0)

    @field_validator("cutoff", mode="before")
    @classmethod
    def _validate_cutoff(cls, value: Any) -> Any:
        return _aware(value, field="cutoff")


@runtime_checkable
class RetrievalRetentionStore(Protocol):
    """Store half of the joint retrieval store/vault retention boundary."""

    def retention_candidates(self, *, cutoff: datetime) -> RetrievalRetentionCandidates: ...

    def tombstone_retention_artifact(
        self,
        checksum: str,
        *,
        expected_reference_keys: tuple[str, ...],
        cutoff: datetime,
        tombstoned_at: datetime,
    ) -> RetrievalArtifactTombstone: ...


__all__ = [
    "RetrievalArtifactTombstone",
    "RetrievalRetentionCandidates",
    "RetrievalRetentionReason",
    "RetrievalRetentionReference",
    "RetrievalRetentionReport",
    "RetrievalRetentionStore",
    "RETRIEVAL_ADMITTED_NAMESPACE",
    "RETRIEVAL_RAW_NAMESPACE",
    "RETRIEVAL_VAULT_NAMESPACES",
    "is_retrieval_vault_path",
    "retrieval_reference_key",
    "retrieval_reference_set_checksum",
]
