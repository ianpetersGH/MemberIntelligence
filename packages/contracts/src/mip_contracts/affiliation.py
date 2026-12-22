"""Sourced affiliation edges and temporal connection paths (issue #257, slice S1).

An **affiliation edge** is one person's sourced association with one organization —
a school attended, an employer worked for, a board served on — carrying the interval
the *source* stated and nothing the source did not.

An **affiliation path** is two such edges at one organization, one belonging to a
subject and one to a member. It is a **possible connection**: something worth a human
checking. It is not a relationship, not a proven tie, and not evidence that the two
people ever met. Rendering a path as a named connection is a fabrication, so the
distinction is structural here rather than conventional:

* **No relationship is representable.** There is no field on :class:`AffiliationPath`
  a ``friend``, ``colleague`` or ``classmate`` could be written to, ``extra="forbid"``
  closes the model, and the prose that accompanies a path comes from a closed template
  table whose every row is checked at import for the relationship vocabulary
  (:data:`FORBIDDEN_PATH_WORDS`, extending the graph core's list). See
  ``calibration.py`` C34/C35: "same college, employer, board or club is not a confirmed
  social tie".
* **Dates cannot silently become an overlap.** :class:`AffiliationInterval` refuses a
  boundary without a precision and a precision without a boundary; an interval with no
  dates can only carry ``basis=unknown``; and
  :class:`OverlapClass.confirmed_overlap` is unconstructible on a path unless the
  recorded overlap interval is bounded on both ends and stated (or source-bounded
  ``derived``). A graduation year is a ``single_year`` basis with one boundary — never a
  four-year span (#256 Ground Rule 4). Control E22 calibrates undated evidence by claim
  type; calibration is not permission to assume an overlap the dates do not support, and
  ``confidence`` on an edge never widens its interval.
* **One event is one edge.** Two sources describing one affiliation deduplicate onto a
  single edge that names its extra sources in ``additional_source_record_ids`` and its
  ``underlying_event_key``; ``edge_id`` is derived from the primary source record so the
  merge is deterministic and re-derivable.
* **Depth is bounded by the type.** ``depth: Literal[1]``. A two-hop path is refused by
  the contract, not merely unimplemented.
* **An edge is a person's, never a household's.** ``person_id`` is required, matching the
  ``research_evidence_education_names_a_person`` DDL constraint and the wrong-person
  anchor rule: an edge inherits its record's ``person_id`` and never re-attaches.

This module is vocabulary and shape only. Interval normalization, the overlap decision
and path derivation are S2's pure functions; the store surface is S4's; presentation is
#450's and scoring is #618's. Nothing here holds a weight, rank, count or prestige
signal, and :func:`assert_no_scoring_field_names` is a rail over that.
"""

from __future__ import annotations

import hashlib
import re
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from .education import EARLIEST_EDUCATION_YEAR, LATEST_EDUCATION_YEAR, EducationRecordSubtype
from .enums import ClaimConfidence
from .graph_core import FORBIDDEN_RELATIONSHIP_WORDS
from .ids import EvidenceRecordId, HouseholdId, PersonId
from .roles import DatePrecision, RoleRecordSubtype
from .source_chassis import canonical_json
from .timeutil import require_aware

AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]
NonBlank = Annotated[str, Field(min_length=1)]

#: Stamped on every edge, path and receipt. Bumping it means "these paths were produced
#: by different overlap mechanics", which is exactly when a stored path should stop
#: comparing equal to a freshly derived one. ``path_id`` includes it for that reason.
AFFILIATION_PATH_RULE_VERSION = "affiliation-path-v1"

AFFILIATION_EDGE_ID_PATTERN = r"^affiliation-edge-[0-9a-f]{64}$"
AFFILIATION_PATH_ID_PATTERN = r"^affiliation-path-[0-9a-f]{64}$"

#: The relationship vocabulary a path sentence may never use, extending the graph core's
#: list with the words that assert two people *met* rather than merely coincided. A path
#: says where two people both were; it never says what they were to each other.
FORBIDDEN_PATH_WORDS: frozenset[str] = FORBIDDEN_RELATIONSHIP_WORDS | frozenset(
    {
        "classmate",
        "classmates",
        "coworker",
        "coworkers",
        "teammate",
        "teammates",
        "knew",
        "knows",
        "know",
        "met",
        "meets",
        "mentor",
        "mentored",
        "associate",
        "associates",
        "confidant",
        "peer",
        "peers",
    }
)

#: Field-name tokens that would turn a lead into a score. Nothing in this module may
#: carry one; :func:`assert_no_scoring_field_names` is the rail. ``population`` and
#: ``count`` are deliberately *not* here — a receipt counts what it built, and a path
#: records how many people share the organization so #450 can collapse a 60-person
#: employer. Neither is a weight.
FORBIDDEN_SCORING_FIELD_TOKENS: frozenset[str] = frozenset(
    {"weight", "rank", "score", "prestige", "selectivity", "strength", "tier", "band"}
)

_WORD = re.compile(r"[a-z]+")


class AffiliationOrganizationKind(StrEnum):
    """What kind of organization the two people share.

    Separated by *what a consumer must not conflate*: a commercial and a nonprofit board
    seat stay two members for the same reason :class:`~mip_contracts.roles.RoleRecordSubtype`
    keeps them apart, and ``club_or_membership`` is not ``nonprofit_affiliation``.
    """

    school = "school"
    employer = "employer"
    commercial_board = "commercial_board"
    nonprofit_board = "nonprofit_board"
    club_or_membership = "club_or_membership"
    nonprofit_affiliation = "nonprofit_affiliation"
    investment = "investment"
    civic = "civic"


class AffiliationNormalizationRule(StrEnum):
    """Which normalizer produced ``organization_key``, recorded on every edge.

    Three normalizers exist in this codebase and they have deliberately opposite
    policies: :func:`~mip_contracts.education.normalize_institution_key` splits rather
    than merges (college/university/school are *not* folded), while
    :func:`~mip_contracts.roles.normalize_organization_key` folds legal-form suffixes.
    ``mip_graph.signals.normalize_employer`` is a third and is a slot-fact normalizer
    with its own recorded rule id; it is not admissible here (plan §3.2 item 3), and it
    has no member. Picking the wrong one silently merges two organizations or splits
    one, so the choice is a closed enum pinned to the kind by validator rather than a
    free string.
    """

    institution_key = "normalize_institution_key"
    organization_key = "normalize_organization_key"


#: The one normalizer each kind is allowed to have used. Total over the enum.
ORGANIZATION_KIND_NORMALIZATION: dict[AffiliationOrganizationKind, AffiliationNormalizationRule] = {
    AffiliationOrganizationKind.school: AffiliationNormalizationRule.institution_key,
    AffiliationOrganizationKind.employer: AffiliationNormalizationRule.organization_key,
    AffiliationOrganizationKind.commercial_board: AffiliationNormalizationRule.organization_key,
    AffiliationOrganizationKind.nonprofit_board: AffiliationNormalizationRule.organization_key,
    AffiliationOrganizationKind.club_or_membership: AffiliationNormalizationRule.organization_key,
    AffiliationOrganizationKind.nonprofit_affiliation: (
        AffiliationNormalizationRule.organization_key
    ),
    AffiliationOrganizationKind.investment: AffiliationNormalizationRule.organization_key,
    AffiliationOrganizationKind.civic: AffiliationNormalizationRule.organization_key,
}


def normalization_rule_for(kind: AffiliationOrganizationKind) -> AffiliationNormalizationRule:
    """The normalizer an edge of ``kind`` must have used."""

    return ORGANIZATION_KIND_NORMALIZATION[kind]


class AffiliationDateBasis(StrEnum):
    """Where the interval came from — the field the overlap rules read first.

    ``stated`` and ``derived`` are source-bounded statements; ``estimated`` and
    ``single_year`` are not, and can never produce a ``confirmed_overlap``. ``unknown``
    means the source dated nothing, and an interval carrying it holds no boundary at all.
    """

    stated = "stated"
    derived = "derived"
    estimated = "estimated"
    single_year = "single_year"
    unknown = "unknown"


#: The bases a ``confirmed_overlap`` may rest on: the source stated the interval, or a
#: reader derived it from something the source bounded. Never an estimate, never a lone
#: year, never nothing.
SOURCE_BOUNDED_BASES: frozenset[AffiliationDateBasis] = frozenset(
    {AffiliationDateBasis.stated, AffiliationDateBasis.derived}
)


class AffiliationInterval(BaseModel):
    """When a person was at an organization, exactly as far as the source says.

    A boundary and its precision are one statement, so neither travels alone: a present
    boundary carries a real precision, and ``unknown`` precision is only legal beside
    ``None``. That single rule is what stops "attended 2004" becoming a day-precise
    interval, and what stops a day-precise date arriving with its precision dropped.

    A graduation-year-only record maps to ``start=None, end=date(y, 12, 31),
    end_precision=year, basis=single_year`` — an end boundary the source stated, and no
    start invented (#256 Ground Rule 4). ``basis=estimated`` must name the
    ``origin_year`` it was projected from, so the projection is always auditable back to
    the year a source actually wrote.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: date | None = None
    end: date | None = None
    start_precision: DatePrecision = DatePrecision.unknown
    end_precision: DatePrecision = DatePrecision.unknown
    basis: AffiliationDateBasis = AffiliationDateBasis.unknown
    #: The year an ``estimated`` interval was projected from; forbidden on every other
    #: basis, because an estimate's origin is the only thing that makes it checkable.
    origin_year: int | None = None

    @property
    def bounded(self) -> bool:
        """Both boundaries present. Not an overlap decision — S2 owns that."""

        return self.start is not None and self.end is not None

    @property
    def open_ended(self) -> bool:
        """A start with no end: "at the firm since 2011", not "to this day"."""

        return self.start is not None and self.end is None

    @property
    def has_dates(self) -> bool:
        return self.start is not None or self.end is not None

    @model_validator(mode="after")
    def _end_is_not_before_start(self) -> AffiliationInterval:
        if self.start is not None and self.end is not None and self.end < self.start:
            raise ValueError(
                f"an affiliation interval ends before it starts ({self.start} → {self.end})"
            )
        return self

    @model_validator(mode="after")
    def _precision_travels_with_its_boundary(self) -> AffiliationInterval:
        for label, boundary, precision in (
            ("start", self.start, self.start_precision),
            ("end", self.end, self.end_precision),
        ):
            if boundary is None and precision is not DatePrecision.unknown:
                raise ValueError(
                    f"{label}_precision {precision.value!r} without a {label} boundary: "
                    "a precision is a statement about a date, and there is no date"
                )
            if boundary is not None and precision is DatePrecision.unknown:
                raise ValueError(
                    f"{label} {boundary} carries unknown precision: a stored boundary "
                    "must say how precisely its source dated it (#252 §2.1)"
                )
        return self

    @model_validator(mode="after")
    def _basis_matches_the_boundaries(self) -> AffiliationInterval:
        present = (self.start is not None) + (self.end is not None)
        if self.basis is AffiliationDateBasis.unknown:
            if present:
                raise ValueError(
                    "basis=unknown with a boundary: an interval that has a date knows "
                    "where the date came from"
                )
        elif not present:
            raise ValueError(
                f"basis={self.basis.value!r} with no boundary at all; an interval with no "
                "usable date is basis=unknown, and it never becomes an overlap"
            )
        if self.basis is AffiliationDateBasis.single_year and present != 1:
            raise ValueError(
                "basis=single_year requires exactly one boundary: a single stated year is "
                "one endpoint, and widening it to a span invents an attendance interval "
                "(#256 Ground Rule 4)"
            )
        return self

    @model_validator(mode="after")
    def _an_estimate_names_its_origin(self) -> AffiliationInterval:
        if self.basis is AffiliationDateBasis.estimated:
            if self.origin_year is None:
                raise ValueError(
                    "basis=estimated requires origin_year: an estimate that cannot be "
                    "traced back to the year a source stated is indistinguishable from "
                    "an invented interval"
                )
            if not EARLIEST_EDUCATION_YEAR <= self.origin_year <= LATEST_EDUCATION_YEAR:
                raise ValueError(
                    f"origin_year {self.origin_year} is outside "
                    f"{EARLIEST_EDUCATION_YEAR}–{LATEST_EDUCATION_YEAR}"
                )
        elif self.origin_year is not None:
            raise ValueError(
                f"origin_year is only meaningful for basis=estimated, not {self.basis.value!r}"
            )
        return self


#: The interval an undated affiliation gets. Named so that no caller has to spell out
#: "no dates" and accidentally spell it differently.
UNDATED_INTERVAL = AffiliationInterval()


class AffiliationEdgeStatus(StrEnum):
    """Whether this edge still speaks for the record behind it.

    ``superseded`` is derived from a record a later record replaced; ``contradicted``
    from one a later source contradicted; ``corrected`` is the replacement edge and names
    what it corrects. ``active`` and replacement ``corrected`` edges may be paired into
    paths; superseded and contradicted edges may not. Lineage survives the rebuild rather
    than being deleted by it.
    """

    active = "active"
    superseded = "superseded"
    contradicted = "contradicted"
    corrected = "corrected"


#: Every subtype value an edge may carry, from the two payload vocabularies that produce
#: affiliations today. Held as data so a new subtype is a one-line addition and a typo is
#: a refusal.
AFFILIATION_SUBTYPES: frozenset[str] = frozenset(
    {member.value for member in EducationRecordSubtype}
    | {member.value for member in RoleRecordSubtype}
)


def affiliation_edge_id(
    *,
    person_id: PersonId | str,
    canonical_organization_key: str,
    organization_kind: AffiliationOrganizationKind,
    subtype: str,
    source_record_id: EvidenceRecordId | str,
) -> str:
    """Deterministic identity of one edge (plan §3.2 item 8).

    Edges are recomputable from stored records, so an audit can rebuild this id rather
    than trust it. ``source_record_id`` is the *primary* source of a deduplicated edge —
    the lowest-sorted record id of the merged set — so two sources describing one
    affiliation land on one id rather than two.
    """

    document = [
        str(person_id),
        canonical_organization_key,
        AffiliationOrganizationKind(organization_kind).value,
        subtype,
        str(source_record_id),
    ]
    digest = hashlib.sha256(canonical_json(document).encode()).hexdigest()
    return f"affiliation-edge-{digest}"


def affiliation_path_id(
    edge_ids: tuple[str, ...] | list[str], *, rule_version: str = AFFILIATION_PATH_RULE_VERSION
) -> str:
    """Order-independent identity of one path.

    Sorting the edge ids is what makes "subject and member" and "member and subject" one
    path rather than two, so a pair of edges can never produce two paths. The rule
    version is inside the digest: different overlap mechanics are different paths.
    """

    document = [sorted(str(edge_id) for edge_id in edge_ids), rule_version]
    digest = hashlib.sha256(canonical_json(document).encode()).hexdigest()
    return f"affiliation-path-{digest}"


class AffiliationEdge(BaseModel):
    """One person's sourced affiliation with one organization.

    The edge adds domain shape and re-implements nothing the evidence record already
    owns beyond the provenance a consumer needs in hand: it inherits the record's
    ``person_id`` (never re-attaching a fact to another person), its source url, date and
    confidence, and its own identity is a function of those.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    edge_id: str = Field(pattern=AFFILIATION_EDGE_ID_PATTERN)
    #: An affiliation is a person's, never a household's. Required, matching the
    #: education DDL constraint ``research_evidence_education_names_a_person``.
    person_id: PersonId = Field(min_length=1)
    household_id: HouseholdId = Field(min_length=1)
    organization_kind: AffiliationOrganizationKind
    #: The normalization of ``organization_name`` under ``normalization_rule``.
    organization_key: NonBlank
    #: ``organization_key`` after the sourced alias table has been applied. Equal to
    #: ``organization_key`` when no alias row matched.
    canonical_organization_key: NonBlank
    #: Exactly as the source wrote it, kept beside both keys so normalization stays
    #: auditable and nothing is lost to it.
    organization_name: NonBlank
    #: An ``EducationRecordSubtype`` or ``RoleRecordSubtype`` value.
    subtype: NonBlank
    interval: AffiliationInterval
    source_record_id: EvidenceRecordId = Field(min_length=1)
    #: Further records describing the *same* affiliation, folded into this one edge
    #: (protected surface: one underlying event, one credit). Never contains
    #: ``source_record_id``.
    additional_source_record_ids: tuple[EvidenceRecordId, ...] = ()
    #: The record-level dedup key the merge above was made on, when there was one.
    underlying_event_key: str | None = None
    source_url: NonBlank
    source_date: date | None = None
    source_kind: NonBlank
    confidence: ClaimConfidence
    status: AffiliationEdgeStatus = AffiliationEdgeStatus.active
    supersedes_edge_id: str | None = Field(default=None, pattern=AFFILIATION_EDGE_ID_PATTERN)
    corrected_from_edge_id: str | None = Field(default=None, pattern=AFFILIATION_EDGE_ID_PATTERN)
    normalization_rule: AffiliationNormalizationRule
    #: Whether this edge may be paired into a path at all. False for a conferred rather
    #: than attended affiliation — an honorary degree is a real edge on a person's
    #: affiliation list and never a shared-attendance lead (plan §3.2 item 7).
    path_eligible: bool = True
    rule_version: NonBlank = AFFILIATION_PATH_RULE_VERSION

    @model_validator(mode="after")
    def _subtype_is_a_known_member(self) -> AffiliationEdge:
        if self.subtype not in AFFILIATION_SUBTYPES:
            raise ValueError(
                f"subtype {self.subtype!r} is neither an EducationRecordSubtype nor a "
                "RoleRecordSubtype value"
            )
        return self

    @model_validator(mode="after")
    def _normalization_rule_matches_the_kind(self) -> AffiliationEdge:
        expected = ORGANIZATION_KIND_NORMALIZATION[self.organization_kind]
        if self.normalization_rule is not expected:
            raise ValueError(
                f"organization_kind {self.organization_kind.value!r} is keyed by "
                f"{expected.value!r}, not {self.normalization_rule.value!r}: the two "
                "normalizers have opposite folding policies and picking the wrong one "
                "silently merges or splits organizations (#257 §3.2 item 3)"
            )
        return self

    @model_validator(mode="after")
    def _honorary_degrees_are_never_paths(self) -> AffiliationEdge:
        if self.subtype == EducationRecordSubtype.honorary_degree.value and self.path_eligible:
            raise ValueError(
                "an honorary degree is conferred, not attended, so it is never "
                "path_eligible (#256 'honorary never attended'; #257 §3.2 item 7)"
            )
        return self

    @model_validator(mode="after")
    def _a_correction_names_what_it_corrects(self) -> AffiliationEdge:
        corrected = self.status is AffiliationEdgeStatus.corrected
        if corrected != (self.corrected_from_edge_id is not None):
            raise ValueError(
                "status=corrected and corrected_from_edge_id imply each other: a "
                "correction with no predecessor loses the lineage the append-only "
                "record exists to keep"
            )
        if self.corrected_from_edge_id == self.edge_id or self.supersedes_edge_id == self.edge_id:
            raise ValueError("an edge cannot supersede or correct itself")
        return self

    @model_validator(mode="after")
    def _merged_sources_are_distinct(self) -> AffiliationEdge:
        extra = self.additional_source_record_ids
        if len(set(extra)) != len(extra):
            raise ValueError("additional_source_record_ids repeats a record")
        if self.source_record_id in extra:
            raise ValueError(
                "additional_source_record_ids repeats source_record_id: the primary "
                "source is named once, and counting it twice is how one event becomes two"
            )
        return self


class OverlapClass(StrEnum):
    """How much two intervals at one organization are *known* to overlap.

    The four members are the whole vocabulary and they are ordered by what the sources
    support, not by how useful the answer is:

    * ``confirmed_overlap`` — both sides source-bounded and both boundaries present, and
      the ranges intersect. This is the only member that asserts the two people were
      there at the same time, and even it asserts nothing about their having met.
    * ``possible_overlap`` — consistent with an overlap, but at least one side is
      estimated, open-ended or a single year. A lead, not a finding.
    * ``no_overlap`` — both sides stated and disjoint.
    * ``unknown`` — a side has no usable date. Missing dates are unknown, never a
      quiet ``possible_overlap`` and never a ``no_overlap``.
    """

    confirmed_overlap = "confirmed_overlap"
    possible_overlap = "possible_overlap"
    no_overlap = "no_overlap"
    unknown = "unknown"


#: The classes that assert some intersection and therefore must record the interval they
#: intersect over. The other two record ``None``.
OVERLAPPING_CLASSES: frozenset[OverlapClass] = frozenset(
    {OverlapClass.confirmed_overlap, OverlapClass.possible_overlap}
)

#: How each kind of shared organization is said out loud. One ``{organization}``
#: placeholder each, and no verb that implies the two people interacted.
ORGANIZATION_KIND_PHRASE: dict[AffiliationOrganizationKind, str] = {
    AffiliationOrganizationKind.school: "attended {organization}",
    AffiliationOrganizationKind.employer: "worked at {organization}",
    AffiliationOrganizationKind.commercial_board: "sat on the board of {organization}",
    AffiliationOrganizationKind.nonprofit_board: "sat on the nonprofit board of {organization}",
    AffiliationOrganizationKind.club_or_membership: "held a membership at {organization}",
    AffiliationOrganizationKind.nonprofit_affiliation: "was affiliated with {organization}",
    AffiliationOrganizationKind.investment: "was an investor in {organization}",
    AffiliationOrganizationKind.civic: "held a civic appointment at {organization}",
}

#: What each overlap class is allowed to claim. ``{phrase}`` is substituted from
#: :data:`ORGANIZATION_KIND_PHRASE` at table build time, not at render time.
OVERLAP_CLASS_FRAME: dict[OverlapClass, str] = {
    OverlapClass.confirmed_overlap: (
        "Both {phrase}, and the dates their sources state overlap. That is a shared "
        "institution to ask about, not a confirmed tie."
    ),
    OverlapClass.possible_overlap: (
        "Both {phrase}, and the dates may overlap: at least one side is estimated, "
        "open-ended or a single year. Worth checking, not a finding."
    ),
    OverlapClass.no_overlap: ("Both {phrase}, but the dates their sources state do not overlap."),
    OverlapClass.unknown: (
        "Both {phrase}. One side carries no usable dates, so no overlap is claimed."
    ),
}


def assert_neutral_template(text: str) -> str:
    """Refuse a sentence that names a relationship or asserts an encounter.

    Applied to every row of :data:`PATH_EXPLANATION_TEMPLATES` at import, so a template
    that says two people were colleagues cannot reach a reader — the module fails to
    import instead. Word-boundary matching on the template only; the substituted
    organization name is never scanned, because an organization may legitimately be
    called "Family Partners".
    """

    offending = sorted(set(_WORD.findall(text.lower())) & FORBIDDEN_PATH_WORDS)
    if offending:
        raise ValueError(
            f"path explanation template names a relationship or an encounter "
            f"({', '.join(offending)}): a path is a possible connection, and prose that "
            "asserts a tie is a fabrication (#601, C34/C35)"
        )
    return text


def path_explanation_template_key(kind: AffiliationOrganizationKind, overlap: OverlapClass) -> str:
    """The key tying one sentence to exactly one (kind, overlap) pair."""

    return f"{AffiliationOrganizationKind(kind).value}:{OverlapClass(overlap).value}"


def _build_templates() -> dict[str, str]:
    table: dict[str, str] = {}
    for kind, phrase in ORGANIZATION_KIND_PHRASE.items():
        for overlap, frame in OVERLAP_CLASS_FRAME.items():
            text = frame.format(phrase=phrase)
            assert_neutral_template(text)
            if "{organization}" not in text:
                raise ValueError(  # pragma: no cover - guarded by the phrase table
                    f"template {kind.value}:{overlap.value} names no organization"
                )
            table[path_explanation_template_key(kind, overlap)] = text
    return table


#: Closed and total over ``AffiliationOrganizationKind × OverlapClass``. Every sentence a
#: path can carry is in here; there is no free-text route to a reader.
PATH_EXPLANATION_TEMPLATES: dict[str, str] = _build_templates()


class AffiliationPathExplanation(BaseModel):
    """The plain sentence a path shows, and the closed template it came from.

    Both are stored: the key so a reviewer can see which of the thirty-two allowed
    sentences was used, and the text so a renderer never re-derives it and drifts. The
    validator proves the text *is* the template with the organization name substituted,
    which is what makes the import-time neutrality check binding on the rendered string.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    template_key: NonBlank
    text: NonBlank

    @property
    def organization_name(self) -> str:
        """The substituted organization name — the only unchecked span in ``text``."""

        prefix, _, suffix = PATH_EXPLANATION_TEMPLATES[self.template_key].partition(
            "{organization}"
        )
        return self.text[len(prefix) : len(self.text) - len(suffix)]

    @model_validator(mode="after")
    def _text_is_the_template_with_a_name_substituted(self) -> AffiliationPathExplanation:
        template = PATH_EXPLANATION_TEMPLATES.get(self.template_key)
        if template is None:
            raise ValueError(
                f"template_key {self.template_key!r} is not one of the "
                f"{len(PATH_EXPLANATION_TEMPLATES)} allowed path sentences"
            )
        prefix, _, suffix = template.partition("{organization}")
        if (
            len(self.text) <= len(prefix) + len(suffix)
            or not self.text.startswith(prefix)
            or not self.text.endswith(suffix)
        ):
            raise ValueError(
                "explanation text is not template "
                f"{self.template_key!r} with an organization name substituted; free "
                "prose about a path is unreviewable and is how a possible connection "
                "becomes a stated one"
            )
        return self


def affiliation_path_explanation(
    *,
    organization_kind: AffiliationOrganizationKind,
    overlap: OverlapClass,
    organization_name: str,
) -> AffiliationPathExplanation:
    """Build the one sentence this (kind, overlap, organization) is allowed to have."""

    if not organization_name.strip():
        raise ValueError("a path explanation needs the organization name as written")
    key = path_explanation_template_key(organization_kind, overlap)
    return AffiliationPathExplanation(
        template_key=key,
        text=PATH_EXPLANATION_TEMPLATES[key].format(organization=organization_name),
    )


class AffiliationPath(BaseModel):
    """Two people, one organization, and exactly how much their dates are known to overlap.

    A **possible connection**. There is no relationship field, no tie type and no
    confidence in a tie, because none of those is a thing this contract knows. What it
    knows is which two edges it stands on, which rule version classified them, and what
    the classification was.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    path_id: str = Field(pattern=AFFILIATION_PATH_ID_PATTERN)
    subject_person_id: PersonId = Field(min_length=1)
    subject_household_id: HouseholdId = Field(min_length=1)
    counterpart_person_id: PersonId = Field(min_length=1)
    counterpart_household_id: HouseholdId = Field(min_length=1)
    #: v1 pairs a subject against club members only; the validator refuses False rather
    #: than leaving a prospect–prospect path silently representable.
    counterpart_is_member: bool = True
    #: The counterpart's research posture, recorded rather than filtered on, so #450 and
    #: #618 can decide what an ambiguous member's path is worth (plan §3.3).
    counterpart_posture: NonBlank
    organization_kind: AffiliationOrganizationKind
    canonical_organization_key: NonBlank
    organization_name: NonBlank
    #: ``(subject edge, counterpart edge)`` — two distinct edges belonging to two
    #: distinct people.
    edge_ids: tuple[str, str]
    #: person → organization → member, and nothing longer. A two-hop path is refused by
    #: the type rather than merely unimplemented.
    depth: Literal[1] = 1
    overlap: OverlapClass
    #: The span the two intervals are known to share; ``None`` unless the class asserts
    #: an intersection.
    overlap_interval: AffiliationInterval | None = None
    #: Distinct people with an active edge to this organization across the corpus. A
    #: dilution signal for #450 to collapse on, never a weight.
    organization_population: int = Field(ge=2)
    common_organization: bool = False
    #: Graph edges (``shared_employer``, typically) describing the same underlying fact.
    #: Recorded so #450 can merge the two rows; a path never suppresses a graph edge.
    coincident_graph_edge_ids: tuple[str, ...] = ()
    explanation: AffiliationPathExplanation
    rule_version: NonBlank = AFFILIATION_PATH_RULE_VERSION
    rebuild_version: NonBlank
    as_of: AwareDatetime

    @model_validator(mode="after")
    def _two_different_people_and_two_different_edges(self) -> AffiliationPath:
        if self.subject_person_id == self.counterpart_person_id:
            raise ValueError(
                "a path needs two different people; one person's two affiliations with "
                "one organization are not a connection to anyone"
            )
        if self.edge_ids[0] == self.edge_ids[1]:
            raise ValueError("a path needs two different edges")
        for edge_id in self.edge_ids:
            if not re.match(AFFILIATION_EDGE_ID_PATTERN, edge_id):
                raise ValueError(f"{edge_id!r} is not an affiliation edge id")
        return self

    @model_validator(mode="after")
    def _counterpart_is_a_member_in_v1(self) -> AffiliationPath:
        if not self.counterpart_is_member:
            raise ValueError(
                "counterpart_is_member is True in v1: a path exists to point a subject at "
                "a club member, and a prospect-to-prospect path has no consumer"
            )
        return self

    @model_validator(mode="after")
    def _path_id_is_derived_from_its_edges(self) -> AffiliationPath:
        expected = affiliation_path_id(self.edge_ids, rule_version=self.rule_version)
        if self.path_id != expected:
            raise ValueError(
                f"path_id {self.path_id!r} is not affiliation_path_id({self.edge_ids!r}, "
                f"{self.rule_version!r}); a hand-set id is how one pair of edges produces "
                "two paths"
            )
        return self

    @model_validator(mode="after")
    def _the_interval_matches_the_claim(self) -> AffiliationPath:
        asserts_overlap = self.overlap in OVERLAPPING_CLASSES
        if not asserts_overlap:
            if self.overlap_interval is not None:
                raise ValueError(
                    f"overlap={self.overlap.value!r} carries an overlap_interval: a path "
                    "that claims no intersection may not show one"
                )
            return self
        if self.overlap_interval is None:
            raise ValueError(
                f"overlap={self.overlap.value!r} requires the interval it intersects "
                "over; an overlap nobody can date is not an overlap"
            )
        if self.overlap is OverlapClass.confirmed_overlap:
            if self.overlap_interval.basis not in SOURCE_BOUNDED_BASES:
                raise ValueError(
                    "confirmed_overlap requires a source-bounded interval (stated or "
                    f"derived), not {self.overlap_interval.basis.value!r}: an estimated "
                    "or single-year interval can only ever be a possible_overlap "
                    "(#257 §3.2 item 2)"
                )
            if not self.overlap_interval.bounded:
                raise ValueError(
                    "confirmed_overlap requires both boundaries: an open-ended interval "
                    "is not a claim of presence to today, and unknown or open dates "
                    "never silently become a confirmed overlap"
                )
        elif self.overlap_interval.basis is AffiliationDateBasis.unknown:
            raise ValueError(
                "possible_overlap requires dates; a side with no usable date is "
                "OverlapClass.unknown"
            )
        return self

    @model_validator(mode="after")
    def _explanation_says_this_and_only_this(self) -> AffiliationPath:
        expected = path_explanation_template_key(self.organization_kind, self.overlap)
        if self.explanation.template_key != expected:
            raise ValueError(
                f"explanation template {self.explanation.template_key!r} does not match "
                f"this path ({expected!r}); a confirmed-overlap sentence on an unknown "
                "path is a fabricated claim"
            )
        if self.explanation.organization_name != self.organization_name:
            raise ValueError("the explanation names a different organization than the path does")
        return self

    @model_validator(mode="after")
    def _coincident_graph_edges_are_distinct(self) -> AffiliationPath:
        ids = self.coincident_graph_edge_ids
        if len(set(ids)) != len(ids):
            raise ValueError("coincident_graph_edge_ids repeats an edge")
        return self


class AffiliationSkipReason(StrEnum):
    """Why one candidate edge or pair produced nothing. Counted, never silent."""

    no_person = "no_person"
    superseded_source = "superseded_source"
    honorary_not_path_eligible = "honorary_not_path_eligible"
    no_member_counterpart = "no_member_counterpart"
    self_pair = "self_pair"
    alias_conflict = "alias_conflict"
    organization_unnormalizable = "organization_unnormalizable"


class AffiliationSkip(BaseModel):
    """A counted, named refusal."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    reason: AffiliationSkipReason
    count: int = Field(ge=1)


class AffiliationRebuildReceipt(BaseModel):
    """What one affiliation rebuild did.

    ``content_checksum`` is the determinism proof over the path set, so "the same store
    state rebuilds to the same paths" is a comparison anyone can make, in memory or in
    PostgreSQL. ``by_kind`` and ``by_overlap`` are both breakdowns of ``path_count`` —
    every path has exactly one organization kind and exactly one overlap class — and each
    must partition it, so a path cannot go uncounted.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    rebuild_version: NonBlank
    rule_version: NonBlank = AFFILIATION_PATH_RULE_VERSION
    as_of: AwareDatetime
    edge_count: int = Field(ge=0)
    path_count: int = Field(ge=0)
    by_kind: tuple[tuple[AffiliationOrganizationKind, int], ...] = ()
    by_overlap: tuple[tuple[OverlapClass, int], ...] = ()
    skips: tuple[AffiliationSkip, ...] = ()
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _breakdowns_partition_the_paths(self) -> AffiliationRebuildReceipt:
        for label, rows in (("by_kind", self.by_kind), ("by_overlap", self.by_overlap)):
            keys = [key for key, _ in rows]
            if len(set(keys)) != len(keys):
                raise ValueError(f"{label} repeats a key")
            if any(count < 0 for _, count in rows):
                raise ValueError(f"{label} carries a negative count")
            if sum(count for _, count in rows) != self.path_count:
                raise ValueError(f"{label} must partition path_count")
        reasons = [skip.reason for skip in self.skips]
        if len(set(reasons)) != len(reasons):
            raise ValueError("skips repeats a reason; each reason is counted once")
        return self


def affiliation_path_set_checksum(
    paths: tuple[AffiliationPath, ...] | list[AffiliationPath],
) -> str:
    """Order-independent identity of a path set (path ids are already deterministic)."""

    document = sorted(
        (path.model_dump(mode="json") for path in paths), key=lambda row: str(row["path_id"])
    )
    return hashlib.sha256(canonical_json(document).encode()).hexdigest()


def assert_no_scoring_field_names(model: type[BaseModel]) -> None:
    """Rail: nothing in this module holds a weight, rank or prestige signal.

    Collection is not scoring (#614). A path is a lead for a human; the moment an edge
    carries a number that ranks it, #618's admission decision has been made in the wrong
    module.
    """

    for name in model.model_fields:
        tokens = set(_WORD.findall(name.lower()))
        offending = sorted(tokens & FORBIDDEN_SCORING_FIELD_TOKENS)
        if offending:
            raise ValueError(
                f"{model.__name__}.{name} names a scoring concept ({', '.join(offending)})"
            )


def assert_no_relationship_field_names(model: type[BaseModel]) -> None:
    """Rail: no field a relationship type could be written to."""

    for name in model.model_fields:
        tokens = set(_WORD.findall(name.lower()))
        offending = sorted(tokens & FORBIDDEN_PATH_WORDS)
        if offending:
            raise ValueError(
                f"{model.__name__}.{name} names a relationship ({', '.join(offending)})"
            )


for _model in (AffiliationEdge, AffiliationPath, AffiliationInterval):
    assert_no_scoring_field_names(_model)
    assert_no_relationship_field_names(_model)
del _model


__all__ = [
    "AFFILIATION_EDGE_ID_PATTERN",
    "AFFILIATION_PATH_ID_PATTERN",
    "AFFILIATION_PATH_RULE_VERSION",
    "AFFILIATION_SUBTYPES",
    "FORBIDDEN_PATH_WORDS",
    "FORBIDDEN_SCORING_FIELD_TOKENS",
    "ORGANIZATION_KIND_NORMALIZATION",
    "ORGANIZATION_KIND_PHRASE",
    "OVERLAPPING_CLASSES",
    "OVERLAP_CLASS_FRAME",
    "PATH_EXPLANATION_TEMPLATES",
    "SOURCE_BOUNDED_BASES",
    "UNDATED_INTERVAL",
    "AffiliationDateBasis",
    "AffiliationEdge",
    "AffiliationEdgeStatus",
    "AffiliationInterval",
    "AffiliationNormalizationRule",
    "AffiliationOrganizationKind",
    "AffiliationPath",
    "AffiliationPathExplanation",
    "AffiliationRebuildReceipt",
    "AffiliationSkip",
    "AffiliationSkipReason",
    "OverlapClass",
    "affiliation_edge_id",
    "affiliation_path_explanation",
    "affiliation_path_id",
    "affiliation_path_set_checksum",
    "assert_neutral_template",
    "assert_no_relationship_field_names",
    "assert_no_scoring_field_names",
    "normalization_rule_for",
    "path_explanation_template_key",
]
