"""Immutable assessment-engine candidates and the production constructor registry.

The autonomous adoption ledger stores content checksums, not import strings.  This module
is the single bridge between those durable identities and the two deliberately retained
engine generations.  An unknown checksum/version is refused; production must never drift
back to whichever implementation happens to be imported as ``ScoringEngine``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from mip_contracts.adoption import (
    AdoptionCandidate,
    CandidateQualification,
    CandidateSubjectKind,
    ReleaseClass,
    adoption_checksum,
    build_adoption_candidate,
)
from mip_contracts.config import AppConfig

from .engine import MODEL_VERSION as SIXDIM_MODEL_VERSION
from .engine import ScoringEngine
from .legacy import LEGACY_MODEL_VERSION
from .legacy import ScoringEngine as LegacyScoringEngine

ASSESSMENT_ENGINE_SUBJECT_KEY = "production-assessment-engine"


class AssessmentEngineArtifact(BaseModel):
    """Content-addressed executable identity for one built-in scoring generation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_kind: Literal["assessment_engine"] = "assessment_engine"
    model_version: str
    engine_entrypoint: str
    content_checksum: str

    @model_validator(mode="after")
    def _checksum_matches(self) -> AssessmentEngineArtifact:
        document = self.model_dump(mode="json", exclude={"content_checksum"})
        if self.content_checksum != adoption_checksum(document):
            raise ValueError("assessment engine artifact checksum mismatch")
        return self


def _artifact(model_version: str, entrypoint: str) -> AssessmentEngineArtifact:
    document: dict[str, str] = {
        "artifact_kind": "assessment_engine",
        "model_version": model_version,
        "engine_entrypoint": entrypoint,
    }
    return AssessmentEngineArtifact(
        artifact_kind="assessment_engine",
        model_version=model_version,
        engine_entrypoint=entrypoint,
        content_checksum=adoption_checksum(document),
    )


LEGACY_ASSESSMENT_ARTIFACT = _artifact(LEGACY_MODEL_VERSION, "mip_scoring.legacy:ScoringEngine")
SIXDIM_ASSESSMENT_ARTIFACT = _artifact(SIXDIM_MODEL_VERSION, "mip_scoring.engine:ScoringEngine")

_BY_VERSION = {
    LEGACY_MODEL_VERSION: LEGACY_ASSESSMENT_ARTIFACT,
    SIXDIM_MODEL_VERSION: SIXDIM_ASSESSMENT_ARTIFACT,
}
_BY_CHECKSUM = {row.content_checksum: row for row in _BY_VERSION.values()}


def assessment_artifact(reference: str) -> AssessmentEngineArtifact | None:
    """Resolve one known version label or durable artifact checksum."""

    return _BY_VERSION.get(reference) or _BY_CHECKSUM.get(reference)


def assessment_candidate(
    model_version: str,
    *,
    created_at: datetime,
    submitted_by: str = "#596",
) -> AdoptionCandidate:
    """Build #622's immutable candidate wrapper for a built-in engine generation."""

    artifact = assessment_artifact(model_version)
    if artifact is None:
        raise ValueError(f"unknown assessment engine version {model_version!r}")
    incumbent = (
        LEGACY_ASSESSMENT_ARTIFACT
        if artifact is SIXDIM_ASSESSMENT_ARTIFACT
        else SIXDIM_ASSESSMENT_ARTIFACT
    )
    return build_adoption_candidate(
        subject_kind=CandidateSubjectKind.engine_version,
        subject_key=ASSESSMENT_ENGINE_SUBJECT_KEY,
        release_class=ReleaseClass.functional_measurement,
        qualification=CandidateQualification.qualified,
        payload_ref=artifact.content_checksum,
        submitted_by=submitted_by,
        supersedes=incumbent.content_checksum,
        created_at=created_at,
    )


def engine_for_version(model_version: str, config: AppConfig | None = None):
    """Construct exactly the selected built-in generation."""

    if model_version == SIXDIM_MODEL_VERSION:
        return ScoringEngine(config)
    if model_version == LEGACY_MODEL_VERSION:
        return LegacyScoringEngine(config)
    raise ValueError(f"unknown assessment engine version {model_version!r}")


__all__ = [
    "ASSESSMENT_ENGINE_SUBJECT_KEY",
    "LEGACY_ASSESSMENT_ARTIFACT",
    "SIXDIM_ASSESSMENT_ARTIFACT",
    "AssessmentEngineArtifact",
    "assessment_artifact",
    "assessment_candidate",
    "engine_for_version",
]
