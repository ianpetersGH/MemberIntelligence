"""Research-derived relationship edges (ADR-0020 Open Point 7, Option B).

Phase 8.17's :class:`~mip_contracts.first_party.FamilyRelationshipFact` is structurally
first-party: both of its subject columns are foreign keys into ``first_party_subject_node``
and every row is derived by a canonical-revision trigger. the operator ruled Option B — widen the
table — with four binding conditions, and this module is the contract half of them.

**Two origins, two Python types, one table.** ``family_relationship_fact`` now holds rows
of both origins, discriminated by a mandatory ``relationship_origin`` column. But a
research row is *not* a :class:`~mip_contracts.first_party.FamilyRelationshipFact` with
some fields blanked out — it is a :class:`ResearchRelationshipFact`, a distinct type with
no ``subject_node_id``, no ``source_id`` and no ``declared_basis``. That separation is
condition 4's teeth: an existing consumer that reads first-party relationships cannot start
seeing research rows by accident, because it would have to change its type annotations to
do so.

**What this module deliberately cannot do:**

* It cannot infer a date of birth. A producer may carry ``related_birth_date`` only when
  the cited source states it and identity has already been confirmed.
* It cannot spin off a candidate. ADR-0020 Open Point 1 is answered "no automatic
  candidate spin-off from these edges", so there is no queue-facing field here and nothing
  in ``entry`` imports this module.
* It cannot score. Nothing in ``scoring`` imports this module, and there is no confidence
  *weight* — :class:`RelationshipConfidence` is a tier a human reads, not a number a
  scorer multiplies.
* It is produced only by the typed family-payload mapper added in issue #616 S5. Prose is
  never parsed to infer a relationship or an owner.
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .first_party import AgeEligibility, FamilyRelationshipClass, FamilyRelationshipFact
from .ids import HouseholdId
from .source_chassis import canonical_json
from .timeutil import require_aware

#: ``family-relationship-<sha256 hex>``, the *same* shape a first-party row carries.
#:
#: This is deliberate, and it is the one place the shared table shows through. The baseline
#: puts one ``CHECK`` on ``relationship_fact_id`` and the research surface deliberately does
#: not touch it — dropping that constraint to make room for a second prefix would weaken a first-party guard to buy a
#: cosmetic distinction. Origin is read from ``relationship_origin``, which is the
#: discriminator the operator's condition 1 required precisely so that nothing else has to encode
#: it. One primary key, one id space, one authoritative answer to "which origin is this".
#:
#: Deterministic in (household, endpoints, type, source URL) so re-mapping the same source
#: cannot produce a second row for one edge — append-only and re-entrant are not in tension
#: when identity is derived from the thing being recorded.
RESEARCH_RELATIONSHIP_ID_PATTERN = r"^family-relationship-[0-9a-f]{64}$"


class RelationshipOrigin(StrEnum):
    """The provenance discriminator, condition 1's mandatory column.

    There is no third member and there must not be one: the whole point of the
    discriminator is that a reader can partition the table exhaustively.
    """

    first_party = "first_party"
    research = "research"


class RelationshipType(StrEnum):
    """ADR-0020's Impact Inventory vocabulary.

    A superset of the first-party ``relationship_class`` spelling (``parent_of``,
    ``guardian_of``, ``dependent_of``), which is unchanged and stays first-party-only. The
    reconciliation between the two is :data:`FIRST_PARTY_RELATIONSHIP_TYPE`, and it is
    deliberately partial — see that mapping's note.
    """

    SPOUSE = "SPOUSE"
    PARTNER = "PARTNER"
    PARENT = "PARENT"
    CHILD = "CHILD"
    CHILD_IN_LAW = "CHILD_IN_LAW"
    SIBLING = "SIBLING"
    CO_OWNER = "CO_OWNER"
    #: ADR-0023's first-party cart/booking-party relationship. It says only that the
    #: people transacted together; it never implies marriage or partnership.
    CO_PARTY = "CO_PARTY"
    CO_RESIDENT = "CO_RESIDENT"


#: The first-party spelling, projected into the ruled vocabulary. Read as "the subject is
#: <value> of the related subject", which is the direction
#: :class:`~mip_contracts.first_party.CanonicalFamilyRelationshipObservation` states.
#:
#: ``guardian_of`` maps to ``None`` on purpose. the operator's ruling names seven members and
#: ``GUARDIAN`` is not among them; collapsing a guardian into ``PARENT`` would assert a
#: parentage the club's own record did not, and inventing an eighth member would reopen a
#: settled vocabulary. A guardian edge therefore stays first-party-only and does not
#: project into the graph vocabulary at all — the honest answer until #252–#254 need one.
FIRST_PARTY_RELATIONSHIP_TYPE: dict[FamilyRelationshipClass, RelationshipType | None] = {
    FamilyRelationshipClass.parent_of: RelationshipType.PARENT,
    FamilyRelationshipClass.dependent_of: RelationshipType.CHILD,
    FamilyRelationshipClass.guardian_of: None,
}


class RelationshipConfidence(StrEnum):
    """ADR-0020 §4 "Graph": Confirmed / Probable / Unresolved.

    A tier, never a weight. Nothing multiplies these, because nothing scores them.
    """

    confirmed = "confirmed"
    probable = "probable"
    unresolved = "unresolved"


class SupersessionReason(StrEnum):
    """Why an edge stopped being current (ADR-0020 §6.3).

    ``dissolved`` is the divorce/separation/estrangement case, and ADR-0022 §6.4 requires a
    named operator for it when the evidence is web-derived. This vocabulary records the
    reason; it does not grant the authority.
    """

    dissolved = "dissolved"
    corrected = "corrected"
    superseded_by_first_party = "superseded_by_first_party"
    member_correction = "member_correction"


def research_relationship_id(
    household_id: HouseholdId,
    subject_key: str,
    related_subject_key: str,
    relationship_type: RelationshipType,
    source_url: str,
) -> str:
    """The identity of one asserted edge from one source."""

    digest = hashlib.sha256(
        canonical_json(
            [
                str(household_id),
                subject_key,
                related_subject_key,
                relationship_type.value,
                source_url,
            ]
        ).encode("utf-8")
    ).hexdigest()
    return f"family-relationship-{digest}"


class ResearchRelationshipFact(BaseModel):
    """One research-derived relationship edge, stored beside the first-party rows.

    Frozen and append-only, exactly as the first-party row is: the table's baseline
    immutability triggers refuse UPDATE and DELETE for every row of both origins, so a
    dissolution or a correction is a *new* row naming the one it retires
    (:attr:`supersedes_fact_id`) rather than an edit of it. The retired row keeps its
    tombstoned provenance, which is what ADR-0020 §6.3 asks for and what a member
    correction under §6.4 needs a target for.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    relationship_fact_id: str = Field(pattern=RESEARCH_RELATIONSHIP_ID_PATTERN)
    #: The household the edge is recorded under, and the removal target for §6.4.
    household_id: HouseholdId
    #: The two endpoints as the research path names them. Opaque here: binding them to
    #: person nodes is the mapper's work under #252–#254, and this layer does not do it.
    subject_key: str = Field(min_length=1)
    related_subject_key: str = Field(min_length=1)
    relationship_type: RelationshipType
    #: ADR-0022 §4 (and ADR-0015 §6 as amended by ADR-0026): an unstated age is
    #: ``unknown``, never ``adult``. The
    #: column is NOT NULL for both origins so the question cannot be skipped.
    related_age_eligibility: AgeEligibility
    related_birth_date: date | None = None
    confidence: RelationshipConfidence
    source_url: str = Field(min_length=1)
    # Required even when unknown: ``None`` is the explicit representation of an
    # undated source, while omission remains a malformed relationship document.
    source_date: date | None
    valid_from: datetime
    #: ``None`` means open, not unknown.
    valid_to: datetime | None = None
    #: The row this one retires, and why. Both or neither.
    supersedes_fact_id: str | None = None
    supersession_reason: SupersessionReason | None = None
    #: Stamped by the store on append, exactly as an evidence record is (Tech §2).
    recorded_at: datetime | None = None

    @model_validator(mode="after")
    def _endpoints_are_distinct(self) -> ResearchRelationshipFact:
        if self.subject_key == self.related_subject_key:
            raise ValueError("a relationship edge requires two distinct endpoints")
        return self

    @model_validator(mode="after")
    def _supersession_is_reasoned(self) -> ResearchRelationshipFact:
        if (self.supersedes_fact_id is None) != (self.supersession_reason is None):
            raise ValueError(
                "a superseding edge names both the edge it retires and why; recording one "
                "without the other loses the audit ADR-0020 §6.3 exists to keep"
            )
        if self.supersedes_fact_id == self.relationship_fact_id:
            raise ValueError("an edge cannot supersede itself")
        return self

    @model_validator(mode="after")
    def _validity_is_ordered_and_aware(self) -> ResearchRelationshipFact:
        require_aware(self.valid_from)
        if self.valid_to is not None:
            require_aware(self.valid_to)
            if self.valid_to < self.valid_from:
                raise ValueError("valid_to precedes valid_from")
        if self.recorded_at is not None:
            require_aware(self.recorded_at)
        return self

    @property
    def is_superseding(self) -> bool:
        return self.supersedes_fact_id is not None

    def document(self) -> dict[str, object]:
        """The row's ``research_json``, matching the baseline's document-agreement ``CHECK``."""

        payload = self.model_dump(mode="json")
        payload["relationship_origin"] = RelationshipOrigin.research.value
        return payload


class RelationshipEdge(BaseModel):
    """One relationship, normalised across both origins, for graph consumption.

    ADR-0020's Impact Inventory asks for exactly this shape: ``source_person_id``,
    ``target_person_id``, ``relationship_type``, ``confidence``, ``valid_from``,
    ``valid_to``. :attr:`origin` is added because condition 3's precedence rule — a
    first-party edge outranks a research-derived edge for the same pair — is not decidable
    without it.

    It carries no evidence, no source URL and no claim text. An edge is a shape, and the
    provenance stays on the row it came from.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    edge_id: str = Field(min_length=1)
    source_person_id: str = Field(min_length=1)
    target_person_id: str = Field(min_length=1)
    relationship_type: RelationshipType
    origin: RelationshipOrigin
    confidence: RelationshipConfidence
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    #: True when a later row retired this one (ADR-0020 §6.3). A superseded edge stops
    #: feeding renders, aggregations and scoring; it is carried here rather than dropped so
    #: the tombstone stays legible to an audit.
    superseded: bool = False

    @model_validator(mode="after")
    def _endpoints_are_distinct(self) -> RelationshipEdge:
        if self.source_person_id == self.target_person_id:
            raise ValueError("a relationship edge requires two distinct endpoints")
        return self

    @property
    def pair(self) -> tuple[str, str]:
        """The unordered endpoint pair. Precedence is per pair, not per direction: a
        first-party ``PARENT`` edge and a research ``CHILD`` edge between the same two
        people are one relationship read from two ends, and the club's record wins."""

        return tuple(sorted((self.source_person_id, self.target_person_id)))  # type: ignore[return-value]


def first_party_edge(
    fact: FamilyRelationshipFact, *, superseded: bool = False
) -> RelationshipEdge | None:
    """Project a first-party row into the graph vocabulary, or decline to.

    ``None`` for a ``guardian_of`` row: see :data:`FIRST_PARTY_RELATIONSHIP_TYPE`. A caller
    that drops the ``None`` loses a first-party edge, which is the conservative direction —
    it never invents one.

    First-party edges are :attr:`RelationshipConfidence.confirmed` by construction. That is
    not a judgement about the club's data quality; it is what "the club declared this link
    in its own record" means next to a web page that mentioned two names.
    """

    relationship_type = FIRST_PARTY_RELATIONSHIP_TYPE[fact.relationship_class]
    if relationship_type is None:
        return None
    return RelationshipEdge(
        edge_id=fact.relationship_fact_id,
        source_person_id=fact.subject_node_id,
        target_person_id=fact.related_subject_node_id,
        relationship_type=relationship_type,
        origin=RelationshipOrigin.first_party,
        confidence=RelationshipConfidence.confirmed,
        valid_from=fact.effective_at,
        valid_to=None,
        superseded=superseded,
    )


def research_edge(fact: ResearchRelationshipFact, *, superseded: bool = False) -> RelationshipEdge:
    """Project a research row into the graph vocabulary."""

    return RelationshipEdge(
        edge_id=fact.relationship_fact_id,
        source_person_id=fact.subject_key,
        target_person_id=fact.related_subject_key,
        relationship_type=fact.relationship_type,
        origin=RelationshipOrigin.research,
        confidence=fact.confidence,
        valid_from=fact.valid_from,
        valid_to=fact.valid_to,
        superseded=superseded,
    )


def content_equal(left: ResearchRelationshipFact, right: ResearchRelationshipFact) -> bool:
    """Whether two edges assert the same thing, ignoring the store's append stamp."""

    blank: dict[str, object] = {"recorded_at": None}
    return left.model_copy(update=blank) == right.model_copy(update=blank)


__all__ = [
    "FIRST_PARTY_RELATIONSHIP_TYPE",
    "RESEARCH_RELATIONSHIP_ID_PATTERN",
    "RelationshipConfidence",
    "RelationshipEdge",
    "RelationshipOrigin",
    "RelationshipType",
    "ResearchRelationshipFact",
    "SupersessionReason",
    "content_equal",
    "first_party_edge",
    "research_edge",
    "research_relationship_id",
]
