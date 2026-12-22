"""Pure, reproducible claim adjudication for issue #430 route comparison.

The module deliberately has no store or provider dependency.  A composition-root caller may
pass a bounded reviewer callable that records its own ``ProviderCallAttempt`` in the isolated
evaluation store; this module only consumes that recorded result.
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from mip_contracts.route_comparison import (
    AdjudicationRecord,
    AdjudicationTier,
    AdjudicationVerdict,
)

_WHITESPACE = re.compile(r"\s+")
_NON_SUBJECT_ATTRIBUTIONS = frozenset(
    {"spouse", "parent", "adult_child", "household", "firm", "fund", "foundation", "other"}
)


def normalized_value(value: str) -> str:
    """Return the exact-match normalization shared by reference and excerpt checks."""
    return _WHITESPACE.sub(" ", unicodedata.normalize("NFKC", value).casefold()).strip()


def source_origin(url: str) -> str:
    """Return a scheme- and ``www.``-independent source origin, never a fuzzy URL match."""
    host = (urlparse(url).hostname or "").casefold()
    return host[4:] if host.startswith("www.") else host


ReferenceKey = tuple[str, str]


@dataclass(frozen=True)
class ReferenceIndex:
    """Exact claim references plus provenance checksums for the two frozen inputs."""

    entries: Mapping[ReferenceKey, AdjudicationVerdict]
    evidence_refs: Mapping[ReferenceKey, str]
    provenance: Mapping[str, str]


def load_reference_index(claim_matrix: Path, analyst_review: Path) -> ReferenceIndex:
    """Load frozen references without treating aggregate analyst counts as claim verdicts."""
    entries: dict[ReferenceKey, AdjudicationVerdict] = {}
    evidence_refs: dict[ReferenceKey, str] = {}
    with claim_matrix.open(newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            key = (normalized_value(row["claim_text"]), source_origin(row["source_url"]))
            verdict: AdjudicationVerdict = (
                "unsupported" if row["state"].upper() == "CONTRADICTED" else "supported"
            )
            entries[key] = verdict
            evidence_refs[key] = f"{claim_matrix.as_posix()}#{row['claim_id']}"

    # Validate the pinned aggregate artifact. It deliberately contributes no claim key: it
    # contains household summaries only, and converting its counts into claim decisions would
    # fabricate evidence.
    review = json.loads(analyst_review.read_text(encoding="utf-8"))
    if not isinstance(review.get("summary"), dict):
        raise ValueError("analyst review must contain an aggregate summary")
    provenance = {
        claim_matrix.as_posix(): _sha256(claim_matrix),
        analyst_review.as_posix(): _sha256(analyst_review),
    }
    return ReferenceIndex(entries=entries, evidence_refs=evidence_refs, provenance=provenance)


@dataclass(frozen=True)
class ClaimForAdjudication:
    claim_key: str
    value: str
    source_url: str
    identity_confirmed: bool
    subject_attribution: str = "primary_person"
    citation_present: bool = True
    date_status: str | None = "undated"
    dedup_key: str | None = "present"
    admitted_excerpt: str | None = None
    is_direct_arm: bool = False


@dataclass(frozen=True)
class ReviewerRequest:
    claim_key: str
    value: str
    source_url: str
    rubric_version: str
    prompt_hash: str


@dataclass(frozen=True)
class ReviewerResult:
    verdict: AdjudicationVerdict
    evidence_ref: str
    rubric_version: str
    prompt_hash: str


Reviewer = Callable[[ReviewerRequest], ReviewerResult | None]


def check_identity_confirmed(claim: ClaimForAdjudication) -> str | None:
    return None if claim.identity_confirmed else "identity_not_confirmed"


def check_relative_attribution(claim: ClaimForAdjudication) -> str | None:
    return (
        None
        if claim.subject_attribution not in _NON_SUBJECT_ATTRIBUTIONS
        else "relative_not_subject"
    )


def check_citation_present(claim: ClaimForAdjudication) -> str | None:
    return (
        None
        if claim.citation_present and bool(source_origin(claim.source_url))
        else "citation_missing"
    )


def check_date_status(claim: ClaimForAdjudication) -> str | None:
    return None if claim.date_status in {"dated", "undated"} else "date_status_missing"


def check_dedup_key(claim: ClaimForAdjudication) -> str | None:
    return None if claim.dedup_key else "dedup_key_missing"


def adjudicate(
    claim: ClaimForAdjudication,
    references: ReferenceIndex,
    *,
    reviewer: Reviewer | None = None,
    rubric_version: str | None = None,
    prompt_hash: str | None = None,
) -> AdjudicationRecord:
    """Return exactly one verdict, in fixed tier order, without writes or fuzzy matching."""
    key = (normalized_value(claim.value), source_origin(claim.source_url))
    if key in references.entries:
        return AdjudicationRecord(
            claim_key=claim.claim_key,
            tier=AdjudicationTier.reference,
            verdict=references.entries[key],
            evidence_ref=references.evidence_refs[key],
        )

    for check in (
        check_identity_confirmed,
        check_relative_attribution,
        check_citation_present,
        check_date_status,
        check_dedup_key,
    ):
        failure = check(claim)
        if failure:
            return AdjudicationRecord(
                claim_key=claim.claim_key,
                tier=AdjudicationTier.code_checks,
                verdict="unsupported",
                evidence_ref=f"code-check:{failure}",
            )

    if not claim.is_direct_arm:
        contained = claim.admitted_excerpt is not None and normalized_value(
            claim.value
        ) in normalized_value(claim.admitted_excerpt)
        return AdjudicationRecord(
            claim_key=claim.claim_key,
            tier=AdjudicationTier.excerpt_containment,
            verdict="supported" if contained else "unsupported",
            evidence_ref="admitted-artifact:excerpt"
            if contained
            else "admitted-artifact:excerpt-miss",
        )

    if reviewer is None or rubric_version is None or prompt_hash is None:
        return _unadjudicated(claim.claim_key, "reviewer:unavailable")
    result = reviewer(
        ReviewerRequest(
            claim_key=claim.claim_key,
            value=claim.value,
            source_url=claim.source_url,
            rubric_version=rubric_version,
            prompt_hash=prompt_hash,
        )
    )
    if result is None:
        return _unadjudicated(claim.claim_key, "reviewer:unavailable")
    return AdjudicationRecord(
        claim_key=claim.claim_key,
        tier=AdjudicationTier.reviewer,
        verdict=result.verdict,
        evidence_ref=result.evidence_ref,
        rubric_version=result.rubric_version,
        prompt_hash=result.prompt_hash,
    )


def _unadjudicated(claim_key: str, evidence_ref: str) -> AdjudicationRecord:
    return AdjudicationRecord(
        claim_key=claim_key,
        tier=AdjudicationTier.reviewer,
        verdict="unadjudicated",
        evidence_ref=evidence_ref,
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


__all__ = [
    "ClaimForAdjudication",
    "ReferenceIndex",
    "Reviewer",
    "ReviewerRequest",
    "ReviewerResult",
    "adjudicate",
    "check_citation_present",
    "check_date_status",
    "check_dedup_key",
    "check_identity_confirmed",
    "check_relative_attribution",
    "load_reference_index",
    "normalized_value",
    "source_origin",
]
