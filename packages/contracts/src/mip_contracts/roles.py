"""Professional roles, governance, affiliations and milestones (issue #252).

The Issue #239 corpus put eighteen professional-role facts, thirteen board and advisory
relationships, eight career transitions and seven affiliations or recognitions in front of
one singleton ``exec_or_founder_role`` slot. Forty-six sourced claims competed for one
compact judgment, and forty-five of them lost. ADR-0021 answered that with a second layer —
the repeatable :class:`~mip_contracts.evidence.EvidenceRecord` — and left the domain shape
of those records to the domain issues. This module is #252's shape.

It is deliberately **a discriminator plus a detail payload inside the existing record**, not
a new table and not a new contract (spec §2.1, Ground Rule 3; ADR-0021 follow-up 3). The
record already owns provenance, temporal status, attribution, conflict membership and
deduplication; a parallel role table would have to re-implement every one of them, and the
second copy is where they would drift apart.

Four properties are structural here rather than conventional:

* **A subtype never carries a score.** Nothing in this module reaches
  :mod:`mip_scoring`, and :class:`RoleRecordDetail` has no weight, rank, count or band.
  Twelve board seats are twelve records and, quite possibly, one career (spec §4).
* **A date is only ever as precise as its source.** ``start_precision`` and
  ``end_precision`` are part of the payload, and a date that is absent stays absent rather
  than becoming the first of a year. Roughly half the corpus is undatable to a point, and
  inventing precision is how a 2019 directorship starts reading as today's job.
* **A derived date is marked as derived.** ``date_basis`` separates what a source stated
  from what a reader inferred, so :mod:`mip_contracts.role_projection` can refuse to let
  an inference narrow a stated interval.
* **Organization identity is a normalization, not an entity resolution service.**
  :func:`normalize_organization_key` folds case, punctuation and the common corporate
  suffixes and nothing else. A false split leaves two careers unlinked; a false merge
  silently collapses two careers into one, and that is the worse failure (spec §2.4).

This module is the vocabulary and the payload only. Everything that reads a *record* —
the pessimistic temporal derivation, the operator's staleness ruling, the per-organization timeline
and the event deduplication — lives in :mod:`mip_contracts.role_projection`, so this file
can be imported by :mod:`mip_contracts.evidence` without a cycle.
"""

from __future__ import annotations

import re
from datetime import date
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator


class RoleRecordSubtype(StrEnum):
    """The frozen #252 vocabulary (spec §2.1).

    The members are separated by *semantics a consumer must not conflate*, which is why
    a commercial board seat and a nonprofit board seat are two members rather than one
    with a flag: ADR-0022 §7 permits them different futures, and a taxonomy that merged
    them would have to be split again before #259 could rule on either.

    ``award_or_recognition`` and ``fellowship`` are likewise separate and carry no derived
    meaning: whether either indicates prominence, affiliation, or narrative context only is
    #259 calibration work, and the taxonomy must not pre-empt it (spec §5, §8.3).
    """

    employment = "employment"
    executive_role = "executive_role"
    founder_role = "founder_role"
    owner_or_partner_role = "owner_or_partner_role"
    investor_role = "investor_role"
    commercial_board_seat = "commercial_board_seat"
    nonprofit_board_seat = "nonprofit_board_seat"
    advisory_role = "advisory_role"
    institutional_membership = "institutional_membership"
    fellowship = "fellowship"
    civic_appointment = "civic_appointment"
    award_or_recognition = "award_or_recognition"
    career_transition = "career_transition"


#: Subtypes whose records describe governance of an organization. Named so a consumer can
#: *say* "governance" without counting: there is deliberately no ``governance_count`` here,
#: because a bounded governance summary is a derived feature and #259 owns admission
#: (spec §8.2; the operator's ruling, 2026-08-14: no governance-summary dimension yet).
GOVERNANCE_SUBTYPES: frozenset[RoleRecordSubtype] = frozenset(
    {
        RoleRecordSubtype.commercial_board_seat,
        RoleRecordSubtype.nonprofit_board_seat,
        RoleRecordSubtype.advisory_role,
    }
)

#: Subtypes that state a standing relationship with an organization, and can therefore be
#: current or historical. A transition, an award and a fellowship class are *events*: they
#: happened once, so "is it still true?" is not a question about them.
STANDING_SUBTYPES: frozenset[RoleRecordSubtype] = frozenset(
    {
        RoleRecordSubtype.employment,
        RoleRecordSubtype.executive_role,
        RoleRecordSubtype.founder_role,
        RoleRecordSubtype.owner_or_partner_role,
        RoleRecordSubtype.investor_role,
        RoleRecordSubtype.commercial_board_seat,
        RoleRecordSubtype.nonprofit_board_seat,
        RoleRecordSubtype.advisory_role,
        RoleRecordSubtype.institutional_membership,
        RoleRecordSubtype.civic_appointment,
    }
)


class DatePrecision(StrEnum):
    """How precisely the source dated the boundary. ``unknown`` means it did not."""

    day = "day"
    month = "month"
    year = "year"
    unknown = "unknown"


#: Precision ordering, coarsest last. Used to compare two statements about one event
#: without ever *increasing* precision (:mod:`mip_contracts.role_projection`).
PRECISION_RANK: dict[DatePrecision, int] = {
    DatePrecision.day: 0,
    DatePrecision.month: 1,
    DatePrecision.year: 2,
    DatePrecision.unknown: 3,
}


class DateBasis(StrEnum):
    """Whether the interval came from the source or from a reader.

    ``derived`` is not a lesser confidence — it is a different kind of statement. A filing
    that says a successor took office on 9 June 2025 lets a reader *derive* that the
    predecessor's tenure ended around then; that derivation is worth recording and must
    never be presented as, or allowed to narrow, something the source stated (spec §2.1).
    """

    stated = "stated"
    derived = "derived"


#: Corporate and legal-form suffixes folded by :func:`normalize_organization_key`. Kept
#: small on purpose: every entry is a token that never distinguishes two real
#: organizations, and anything more aggressive starts merging careers. ``group``,
#: ``partners``, ``capital``, ``ventures`` and ``foundation`` are deliberately absent —
#: "North Harbor Partners" and "North Harbor" may or may not be one organization, and this
#: function does not get to decide that.
ORGANIZATION_SUFFIXES: frozenset[str] = frozenset(
    {
        "inc",
        "incorporated",
        "llc",
        "l l c",
        "lp",
        "l p",
        "llp",
        "ltd",
        "limited",
        "corp",
        "corporation",
        "co",
        "company",
        "plc",
        "sa",
        "nv",
        "gmbh",
    }
)

_PUNCTUATION = re.compile(r"[^0-9a-z]+")
#: Apostrophes are *removed* rather than folded to a separator, straight and curly alike:
#: "Children's Lantern Guild" is three words, and splitting on the apostrophe would
#: make it four. Sources in this corpus use both characters for the same name.
_APOSTROPHES = re.compile(r"[’'`]")


def normalize_organization_key(name: str) -> str:
    """A stable identifier for one organization name (spec §2.4).

    "Pinwheel Garages", "Pinwheel Garages, Inc." and "PINWHEEL GARAGES INC" become one key so two
    sources describing one relationship deduplicate. Case, punctuation and the legal-form
    suffix are all the function folds; the raw ``organization_name`` is kept beside the key
    on every record, so nothing is lost to the normalization and a reviewer can always see
    what the source actually wrote.

    Where folding would leave nothing — a name that is only a legal form, or only
    punctuation — the un-suffixed normalization is kept instead. An empty key would merge
    every such organization into one, which is precisely the false merge this function
    exists to avoid.
    """
    if not name.strip():
        raise ValueError("an organization key needs an organization name")
    folded = _PUNCTUATION.sub(" ", _APOSTROPHES.sub("", name.strip().lower())).strip()
    tokens = folded.split()
    kept = list(tokens)
    while len(kept) > 1 and kept[-1] in ORGANIZATION_SUFFIXES:
        kept.pop()
    if not kept:  # pragma: no cover - guarded by the empty-name check above
        kept = tokens
    return "-".join(kept)


class RoleRecordDetail(BaseModel):
    """The typed payload a role-shaped evidence record carries (spec §2.1).

    Frozen and ``extra="forbid"`` like every contract here, and deliberately narrow: it adds
    domain shape and never re-implements a field the record already has. There is no source,
    no confidence, no attribution and no proposition key in this payload, because the record
    owns all four and two copies of provenance is one too many.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    subtype: RoleRecordSubtype
    #: Exactly as the source wrote it. Kept beside the key so normalization is auditable.
    organization_name: str = Field(min_length=1)
    #: :func:`normalize_organization_key` of ``organization_name``, and validated to be
    #: exactly that — a hand-set key is how two spellings of one organization quietly stop
    #: deduplicating, or how two organizations quietly start.
    organization_key: str = Field(min_length=1)
    #: The title the source gave. ``None`` for a record that has no title to give: an award,
    #: a fellowship class, a founding date. An empty string is not a title.
    role_title: str | None = None
    start_date: date | None = None
    end_date: date | None = None
    start_precision: DatePrecision = DatePrecision.unknown
    end_precision: DatePrecision = DatePrecision.unknown
    date_basis: DateBasis = DateBasis.stated

    @model_validator(mode="after")
    def _key_matches_the_name(self) -> RoleRecordDetail:
        expected = normalize_organization_key(self.organization_name)
        if self.organization_key != expected:
            raise ValueError(
                f"organization_key {self.organization_key!r} is not the normalization of "
                f"{self.organization_name!r} ({expected!r}); a hand-set key is how one "
                "organization splits into two, or two collapse into one (#252 §2.4)"
            )
        return self

    @model_validator(mode="after")
    def _precision_matches_the_dates(self) -> RoleRecordDetail:
        """A date and its precision are one statement, so neither may travel alone.

        A date with ``unknown`` precision claims a point the source never gave; a precision
        with no date claims a boundary that does not exist.
        """
        for label, value, precision in (
            ("start", self.start_date, self.start_precision),
            ("end", self.end_date, self.end_precision),
        ):
            if value is None and precision is not DatePrecision.unknown:
                raise ValueError(
                    f"{label}_precision={precision.value!r} with no {label}_date states the "
                    "precision of a boundary the record does not have"
                )
            if value is not None and precision is DatePrecision.unknown:
                raise ValueError(
                    f"a {label}_date needs a {label}_precision: a date carried at unknown "
                    "precision reads as a day the source never stated (#252 §2.1)"
                )
        return self

    @model_validator(mode="after")
    def _interval_runs_forwards(self) -> RoleRecordDetail:
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("a role's end_date precedes its start_date")
        return self

    @model_validator(mode="after")
    def _title_is_a_title_or_absent(self) -> RoleRecordDetail:
        if self.role_title is not None and not self.role_title.strip():
            raise ValueError("role_title is a title or is absent; a blank string is neither")
        return self

    @property
    def entity_display_name(self) -> str:
        """The organization this record is about, for a render that must name it.

        Shared name with :class:`~mip_contracts.financial.FinancialRecordDetail` (issue
        #253) so a consumer holding an
        :data:`~mip_contracts.evidence.EvidenceRecordDetail` union can print the subject of
        either payload without narrowing the type first.
        """
        return self.organization_name

    @property
    def has_interval(self) -> bool:
        return self.start_date is not None or self.end_date is not None

    @property
    def is_governance(self) -> bool:
        return self.subtype in GOVERNANCE_SUBTYPES

    @property
    def is_standing(self) -> bool:
        """Whether "is this still true?" is even a question about this subtype."""
        return self.subtype in STANDING_SUBTYPES


def role_detail(
    *,
    subtype: RoleRecordSubtype,
    organization_name: str,
    role_title: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    start_precision: DatePrecision = DatePrecision.unknown,
    end_precision: DatePrecision = DatePrecision.unknown,
    date_basis: DateBasis = DateBasis.stated,
) -> RoleRecordDetail:
    """Build a detail with the organization key derived rather than supplied."""
    return RoleRecordDetail(
        subtype=subtype,
        organization_name=organization_name,
        organization_key=normalize_organization_key(organization_name),
        role_title=role_title,
        start_date=start_date,
        end_date=end_date,
        start_precision=start_precision,
        end_precision=end_precision,
        date_basis=date_basis,
    )


__all__ = [
    "GOVERNANCE_SUBTYPES",
    "ORGANIZATION_SUFFIXES",
    "PRECISION_RANK",
    "STANDING_SUBTYPES",
    "DateBasis",
    "DatePrecision",
    "RoleRecordDetail",
    "RoleRecordSubtype",
    "normalize_organization_key",
    "role_detail",
]
