"""Issue #257 §S7 — organization alias *candidates*, and applying them once decided.

This module is deliberately split from a merge. Two evidence records that name "IBM" and
"International Business Machines" on the same source page are a **candidate**: something a
human, or the deterministic rule below, thinks might be one organization spelled two ways.
Nothing here writes an alias into the store on its own — :func:`derive_alias_candidates` only
proposes, and :func:`apply_alias_candidates` only accepts a candidate that already carries its
evidence (``source_refs``) and refuses the shapes that would quietly merge two different
organizations into one (a conflicting alias, or a canonical that is itself someone else's
alias — a chain). This is the same posture ADR-0026 requires of person identity ("two
independent anchors before any claim, zero facts on an unconfirmed identity"), read onto
organization identity: a wrong-organization merge silently misattributes every role, board
seat or gift built on top of it, which is the same class of failure as a wrong-person merge.

S4 owns the durable store surface and migration that persist an applied alias. This module
talks to that surface only through :class:`OrganizationAliasStore`, a narrow structural
protocol matching the spec's `append_organization_alias` contract.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mip_contracts.affiliation import AffiliationOrganizationKind
from mip_contracts.education import EducationRecordDetail
from mip_contracts.enums import ResearchClaimState
from mip_contracts.evidence import EvidenceRecord
from mip_contracts.roles import RoleRecordDetail

#: The S1 organization-kind contract for a role-shaped record.
ROLE_ORGANIZATION_KIND = AffiliationOrganizationKind.employer
#: The S1 organization-kind contract for an education-shaped record (an institution key, not
#: an organization key — see :func:`_group_key_for`).
EDUCATION_ORGANIZATION_KIND = AffiliationOrganizationKind.school

#: `mip affiliation alias apply`'s two admissible bases (spec §S7).
BASIS_SAME_SOURCE_PAGE = "same_source_page"
BASIS_OPERATOR = "operator"
VALID_BASES = frozenset({BASIS_SAME_SOURCE_PAGE, BASIS_OPERATOR})


class AliasCandidate(BaseModel):
    """One proposed ``alias_key -> canonical_key`` mapping, with the evidence that produced
    it. Frozen and narrow like every contract in this codebase: a candidate is a claim about
    two spellings, not a decision, and it names exactly the evidence a reviewer would need to
    check that claim — nothing more, nothing implied.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    alias_key: str = Field(min_length=1)
    canonical_key: str = Field(min_length=1)
    organization_kind: AffiliationOrganizationKind
    #: Evidence record ids where one page carries both spellings. Never empty — a candidate
    #: with no evidence is not a candidate, it is an assertion, and is refused on apply.
    source_refs: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _alias_is_not_its_own_canonical(self) -> AliasCandidate:
        if self.alias_key == self.canonical_key:
            raise ValueError(
                f"{self.alias_key!r} cannot be its own canonical; a name is never an alias "
                "of itself"
            )
        return self


class AliasConflictError(ValueError):
    """One alias_key was proposed with more than one canonical_key in the same batch.

    Not a merge decision either way is safe to make automatically: picking one canonical
    over the other on the pipeline's own authority is exactly the kind of silent
    wrong-organization merge this slice exists to prevent. Both competing candidates are
    refused; the pipeline reports the conflict rather than resolving it.
    """

    def __init__(self, alias_key: str, canonical_keys: tuple[str, ...]) -> None:
        self.alias_key = alias_key
        self.canonical_keys = canonical_keys
        super().__init__(
            f"alias_conflict: {alias_key!r} was proposed as an alias of "
            f"{len(canonical_keys)} different canonicals {canonical_keys!r}; neither is applied"
        )


class AliasChainError(ValueError):
    """A candidate's canonical_key is itself proposed as an alias in the same batch.

    Refused rather than resolved by walking the chain: silently collapsing A -> B -> C into
    A -> C is a second, compounded merge decision made with no more evidence than the first
    one carried, and the wrong-organization risk compounds with it.
    """

    def __init__(self, alias_key: str, canonical_key: str) -> None:
        self.alias_key = alias_key
        self.canonical_key = canonical_key
        super().__init__(
            f"alias_chain: canonical {canonical_key!r} for alias {alias_key!r} is itself "
            "proposed as an alias in this batch; no chains"
        )


class AliasMissingEvidenceError(ValueError):
    """A candidate named no source_refs."""

    def __init__(self, alias_key: str, canonical_key: str) -> None:
        self.alias_key = alias_key
        self.canonical_key = canonical_key
        super().__init__(
            f"candidate {alias_key!r} -> {canonical_key!r} names no source_refs; a candidate "
            "with no evidence is refused, never applied"
        )


@runtime_checkable
class OrganizationAliasStore(Protocol):
    """The S4 store surface this module calls, and the only contact point with it.

    Implemented by S4's PostgreSQL and in-memory stores. This narrow protocol keeps the
    application layer independent of either concrete store.
    """

    def append_organization_alias(
        self,
        *,
        alias_key: str,
        canonical_key: str,
        organization_kind: AffiliationOrganizationKind,
        basis: str,
        source_refs: tuple[str, ...],
        decision_ref: str | None = None,
    ) -> AppliedAlias: ...


class AppliedAlias(BaseModel):
    """What the store reports back for one applied (or already-applied) alias row."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    alias_key: str
    canonical_key: str
    organization_kind: AffiliationOrganizationKind
    basis: str
    source_refs: tuple[str, ...]
    decision_ref: str | None = None
    #: ``True`` the first time this exact row is recorded; ``False`` when applying it again
    #: (spec: "applying twice is idempotent") returned the row that already existed.
    created: bool = True


class AliasApplyReport(BaseModel):
    """The whole batch's outcome, so an operator sees every refusal, not just a count."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    applied: tuple[AppliedAlias, ...] = ()
    conflicts: tuple[str, ...] = ()  # error messages, one per AliasConflictError
    chains: tuple[str, ...] = ()  # error messages, one per AliasChainError
    missing_evidence: tuple[str, ...] = ()  # error messages, one per AliasMissingEvidenceError


def _group_key_for(
    record: EvidenceRecord,
) -> tuple[str, str, AffiliationOrganizationKind] | None:
    """``(subtype_bucket, key, organization_kind)`` for a role- or education-shaped record,
    or ``None`` for anything else. ``subtype_bucket`` keeps a role never grouping against an
    education record even if their normalized keys happened to collide."""
    detail = record.detail
    if isinstance(detail, RoleRecordDetail):
        return ("role", detail.organization_key, ROLE_ORGANIZATION_KIND)
    if isinstance(detail, EducationRecordDetail):
        return ("education", detail.institution_key, EDUCATION_ORGANIZATION_KIND)
    return None


def derive_alias_candidates(records: Iterable[EvidenceRecord]) -> list[AliasCandidate]:
    """Propose alias candidates from evidence the store already holds.

    The detection rule is intentionally narrow, because the failure mode on the other side
    (proposing that two genuinely different organizations are one) is exactly the risk this
    slice exists to guard against. A candidate is only proposed for two organization/
    institution keys that:

    1. appear on the **same source page** (``source_url``) — the spec's "one page carries
       both spellings", and
    2. describe the **same person's same kind of record** (role vs. education never mix,
       and the two records share ``household_id`` and ``person_id``) — so a page that
       legitimately names two different employers for two different household members
       never becomes a false alias, and
    3. either share the #250 dedup key (``underlying_event_key``) when both records carry
       one — the strongest available signal that they describe one underlying stint — or,
       when neither does, have overlapping stated intervals (or both are undated with no
       stated interval to conflict) — a page is far more likely to be spelling-varying one
       relationship than describing two overlapping-but-distinct ones.

    A source page that names two real, different organizations for the same person (a prior
    employer and a current one) is refused by rule 3 whenever the two intervals do not
    overlap — the ordinary case for "was at X until 2019, has been at Y since 2020." Nothing
    here decides fewer than two anchors are enough; it only narrows *candidates*, which still
    require a `same_source_page` decision on apply.

    The canonical form is the more common spelling across the whole set of records passed in
    (ties broken alphabetically, for determinism) — a candidate is symmetric evidence of "one
    organization, two spellings," and the more frequent spelling is the more defensible
    default canonical, not a claim about which spelling is "correct."
    """
    scoped = [
        record
        for record in records
        if record.person_id is not None
        and record.state is ResearchClaimState.CONFIRMED
        and _group_key_for(record) is not None
    ]

    # Count every (bucket, key) occurrence across the whole corpus, to pick a canonical.
    frequency: Counter[tuple[str, str]] = Counter()
    for record in scoped:
        bucket, key, _kind = _group_key_for(record)  # type: ignore[misc]
        frequency[(bucket, key)] += 1

    # Group by the page + subject the "one page, two spellings" rule is about.
    pages: dict[tuple[str, str, str | None, str], list[EvidenceRecord]] = defaultdict(list)
    for record in scoped:
        bucket, _key, _kind = _group_key_for(record)  # type: ignore[misc]
        pages[(bucket, record.source_url, record.person_id, str(record.household_id))].append(
            record
        )

    # alias_key -> canonical_key -> set(source_refs), preserving first-seen organization_kind.
    pairs: dict[tuple[str, str], set[str]] = defaultdict(set)
    kinds: dict[tuple[str, str], AffiliationOrganizationKind] = {}

    for (bucket, _source_url, _person, _household), group in pages.items():
        by_key: dict[str, list[EvidenceRecord]] = defaultdict(list)
        for record in group:
            _bucket, key, _kind = _group_key_for(record)  # type: ignore[misc]
            by_key[key].append(record)
        if len(by_key) < 2:
            continue  # one spelling on this page: nothing to propose
        keys = sorted(by_key)
        for i, key_a in enumerate(keys):
            for key_b in keys[i + 1 :]:
                if not _describe_one_relationship(by_key[key_a], by_key[key_b]):
                    continue
                canon, alias = _pick_canonical(bucket, key_a, key_b, frequency)
                refs = {r.record_id for r in by_key[key_a]} | {r.record_id for r in by_key[key_b]}
                pairs[(alias, canon)] |= refs
                _bucket2, _key2, kind = _group_key_for(by_key[key_a][0])  # type: ignore[misc]
                kinds.setdefault((alias, canon), kind)

    candidates = [
        AliasCandidate(
            alias_key=alias,
            canonical_key=canon,
            organization_kind=kinds[(alias, canon)],
            source_refs=tuple(sorted(refs)),
        )
        for (alias, canon), refs in pairs.items()
    ]
    candidates.sort(key=lambda c: (c.alias_key, c.canonical_key))
    return candidates


def _describe_one_relationship(
    left: Sequence[EvidenceRecord], right: Sequence[EvidenceRecord]
) -> bool:
    """Rule 3: a shared underlying event, or overlapping/absent stated intervals.

    An event key on either side is affirmative evidence that the source records describe a
    particular event. It must therefore agree on both sides; falling back to dates when the
    keys differ (or one is absent) would turn two explicitly separate events into an alias.
    """
    for a in left:
        for b in right:
            if a.underlying_event_key is not None or b.underlying_event_key is not None:
                if (
                    a.underlying_event_key is not None
                    and a.underlying_event_key == b.underlying_event_key
                ):
                    return True
                continue
            if _intervals_compatible(a, b):
                return True
    return False


def _intervals_compatible(a: EvidenceRecord, b: EvidenceRecord) -> bool:
    a_from, a_to = a.effective_from, a.effective_to
    b_from, b_to = b.effective_from, b.effective_to
    if a_from is None and a_to is None:
        return True  # nothing stated on this side: cannot contradict the other
    if b_from is None and b_to is None:
        return True
    # Overlap test with open ends treated as unbounded.
    if a_to is not None and b_from is not None and a_to < b_from:
        return False
    return not (b_to is not None and a_from is not None and b_to < a_from)


def _pick_canonical(
    bucket: str, key_a: str, key_b: str, frequency: Mapping[tuple[str, str], int]
) -> tuple[str, str]:
    """Returns ``(canonical, alias)``: the more frequent key wins; ties go alphabetically
    first (deterministic, and never a claim about which spelling is "correct")."""
    freq_a = frequency.get((bucket, key_a), 0)
    freq_b = frequency.get((bucket, key_b), 0)
    if freq_a > freq_b:
        return key_a, key_b
    if freq_b > freq_a:
        return key_b, key_a
    return (key_a, key_b) if key_a < key_b else (key_b, key_a)


def apply_alias_candidates(
    store: OrganizationAliasStore,
    candidates: Iterable[AliasCandidate],
    *,
    basis: str,
    decision_ref: str | None = None,
) -> AliasApplyReport:
    """Adjudicate and apply one batch of candidates.

    Refusal order matters for the report an operator reads: missing evidence is checked
    first (a candidate that names no source_refs is not a candidate), then conflicts (one
    alias mapped to two canonicals), then chains (a canonical that is itself a proposed
    alias). Everything that survives all three is applied via
    :meth:`OrganizationAliasStore.append_organization_alias`, which is itself required to be
    idempotent (spec: "applying twice is idempotent") — this function calls it once per
    surviving candidate and trusts the store's own append-or-return-existing contract, the
    same pattern :func:`mip_contracts...append_evidence_record` already uses.
    """
    if basis not in VALID_BASES:
        raise ValueError(f"basis must be one of {sorted(VALID_BASES)}, got {basis!r}")
    if basis == BASIS_OPERATOR and not decision_ref:
        raise ValueError("basis='operator' requires --decision-ref: an operator addition names why")

    candidates = list(candidates)

    missing_evidence: list[str] = []
    with_evidence: list[AliasCandidate] = []
    for candidate in candidates:
        if not candidate.source_refs:
            missing_evidence.append(
                str(AliasMissingEvidenceError(candidate.alias_key, candidate.canonical_key))
            )
        else:
            with_evidence.append(candidate)

    by_alias: dict[str, list[AliasCandidate]] = defaultdict(list)
    for candidate in with_evidence:
        by_alias[candidate.alias_key].append(candidate)

    conflicts: list[str] = []
    conflicted_aliases: set[str] = set()
    for alias_key, group in by_alias.items():
        canonicals = tuple(sorted({c.canonical_key for c in group}))
        if len(canonicals) > 1:
            conflicted_aliases.add(alias_key)
            conflicts.append(str(AliasConflictError(alias_key, canonicals)))

    non_conflicting = [c for c in with_evidence if c.alias_key not in conflicted_aliases]
    alias_keys_in_batch = {c.alias_key for c in non_conflicting}

    chains: list[str] = []
    applicable: list[AliasCandidate] = []
    for candidate in non_conflicting:
        if candidate.canonical_key in alias_keys_in_batch:
            chains.append(str(AliasChainError(candidate.alias_key, candidate.canonical_key)))
            continue
        applicable.append(candidate)

    applied = tuple(
        store.append_organization_alias(
            alias_key=candidate.alias_key,
            canonical_key=candidate.canonical_key,
            organization_kind=candidate.organization_kind,
            basis=basis,
            source_refs=candidate.source_refs,
            decision_ref=decision_ref,
        )
        for candidate in applicable
    )

    return AliasApplyReport(
        applied=applied,
        conflicts=tuple(conflicts),
        chains=tuple(chains),
        missing_evidence=tuple(missing_evidence),
    )


__all__ = [
    "AliasApplyReport",
    "AliasCandidate",
    "AliasChainError",
    "AliasConflictError",
    "AliasMissingEvidenceError",
    "AppliedAlias",
    "BASIS_OPERATOR",
    "BASIS_SAME_SOURCE_PAGE",
    "EDUCATION_ORGANIZATION_KIND",
    "OrganizationAliasStore",
    "ROLE_ORGANIZATION_KIND",
    "VALID_BASES",
    "apply_alias_candidates",
    "derive_alias_candidates",
]
