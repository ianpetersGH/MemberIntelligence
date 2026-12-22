"""Typed regional embeddedness (issue #254).

Before this module the system had exactly one shape for "this person is connected to the
Highlands": the ``regional_property_tie`` slot, a singleton text judgment. The Issue #239
corpus put several sourced regional claims in front of it — property records, a business
role, an investment, an out-of-state company registration and a home elsewhere — and the
slot could hold at most one of them, as prose. Others are quarantined under
``named_slot_semantic_mismatch``. Every one of them
is a *different kind* of connection, and treating them all as property ownership is how a
registry address becomes a home and a magazine profile becomes a deed.

This module is #254's shape, and it is deliberately **a discriminator plus a detail payload
inside the existing** :class:`~mip_contracts.evidence.EvidenceRecord` — no new table and no
new contract (spec Ground Rule 3; ADR-0021 follow-up 3), exactly as #252's
:mod:`mip_contracts.roles` is.

Five properties are structural here rather than conventional:

* **A region label is a region.** The payload carries a municipality or region, and —
  where a public roll gives one — a tax parcel identifier. ``region_label`` runs the
  municipality shape check because a street address typed there is the wrong *kind* of
  value for the field, not because addresses are secret: ADR-0029 (issue #589) made street
  addresses admissible program-wide, and the deed row is where one is stored and rendered
  from. Every free-text field still runs the F9.6 scanner for phone numbers and emails,
  at construction rather than at render, because a record that carries one and is
  filtered on the way out has already stored it (spec §2.2).
* **A corporate-registry locality is not a residence.** ``registry_locality`` may never
  carry :attr:`RegionalTieSubtype.current_or_reported_residence`. Two corpus rows turn on
  this (``run-59c163556380-c8`` and ``-c9``): an out-of-state filing that lists a town as an
  officer's locality says where a filing says to write to him, not where he lives
  (spec Ground Rule 5).
* **A retreat is not title.** ``published_profile`` may never carry an ownership subtype. A
  magazine calling a house a home "where someone spends holidays" supports regional
  *presence* and says nothing whatever about who is on the deed (spec Ground Rule 6;
  ``run-ee50a597a09c-c30``).
* **Ownership names its holders.** ``ownership_named_holders`` records the names *the
  instrument itself lists*, and an ownership record grounded on a public instrument must
  carry at least one. This is ADR-0022 §3's joint-deed ruling reduced to one field: a slot
  grounded by a joint deed is grounded on the subject's **own** presence on the instrument,
  not on the spouse's, and the only way to check that is to have kept the names.
* **``in_target_region`` is stored, not inferred.** Four of the corpus's regional rows are
  genuinely out of region. They have to be representable without pretending to be Highlands
  affinity, and a consumer must not have to re-derive "is Cedar Lake VT in Larkspur County" from
  a label (spec §2.1).

This module is the vocabulary and the payload only. Everything that *reads* a record — the
joint-deed grounding, the deterministic slot relation, the family-embeddedness gate, the
supersession filter and the event deduplication — lives in
:mod:`mip_contracts.regional_projection`, so this file can be imported by
:mod:`mip_contracts.evidence` without a cycle.
"""

from __future__ import annotations

import re
from datetime import date
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .name_forms import name_tokens as _name_tokens
from .privacy import validate_municipality


class RegionalTieSubtype(StrEnum):
    """The frozen #254 vocabulary (spec §2.1).

    The members are separated by *what a consumer must not conflate*. Owned residential and
    owned non-residential property are two members because a 6-acre vacant parcel and a
    one-family residence are different claims about how somebody lives; a residence and a
    second-home indicator are two members because one is affinity-family evidence and the
    other is intent-family evidence, and ADR-0021 §1 keeps those slots apart on purpose.

    No member carries derived meaning. Which tie types contribute to affinity, to intent, or
    to both is a #259 calibration question that no ADR rules, and a taxonomy that answered
    it here would pre-empt the gate (spec §8 item 2).
    """

    owned_residential_property = "owned_residential_property"
    owned_nonresidential_property = "owned_nonresidential_property"
    current_or_reported_residence = "current_or_reported_residence"
    second_home_indicator = "second_home_indicator"
    regional_business_ownership = "regional_business_ownership"
    regional_employer_or_role = "regional_employer_or_role"
    regional_investment = "regional_investment"
    civic_or_nonprofit_governance = "civic_or_nonprofit_governance"
    club_or_resort_involvement = "club_or_resort_involvement"
    relative_regional_connection = "relative_regional_connection"
    other_sourced_regional_presence = "other_sourced_regional_presence"


class RegionalTieBasis(StrEnum):
    """What kind of source establishes the tie, which is not the same as how good it is.

    The basis is a *capability* statement, and two of the four members are capability
    **restrictions** the corpus forced:

    * ``public_instrument`` — a municipal deed or assessment roll. The only basis that can
      speak to title, and the only basis that may name holders.
    * ``registry_locality`` — a corporate or regulatory filing's locality line. It says
      where a filing points, not where a person lives (spec Ground Rule 5).
    * ``published_profile`` — a press article, bio page or magazine feature. It can
      establish presence and can never establish ownership (spec Ground Rule 6).
    * ``first_party`` — a club-supplied record, under ADR-0018's ownership rules.
    """

    public_instrument = "public_instrument"
    registry_locality = "registry_locality"
    published_profile = "published_profile"
    first_party = "first_party"


#: Subtypes that assert somebody holds title to real property. These are the members
#: ``published_profile`` may never carry and the ones that must name their holders.
OWNERSHIP_SUBTYPES: frozenset[RegionalTieSubtype] = frozenset(
    {
        RegionalTieSubtype.owned_residential_property,
        RegionalTieSubtype.owned_nonresidential_property,
    }
)

#: Bases that can speak to who holds title. A registry locality and a magazine profile
#: cannot, which is the whole of Ground Rules 5 and 6 in one set.
TITLE_BEARING_BASES: frozenset[RegionalTieBasis] = frozenset(
    {RegionalTieBasis.public_instrument, RegionalTieBasis.first_party}
)

#: The subtype reserved for a relative's own regional connection. It is deliberately its own
#: member rather than a flag on the others: ADR-0022 §7 and spec §5.2 give family regional
#: embeddedness a different future from the subject's, gated on #259's proxy review, and a
#: taxonomy that merged them would have to be split again before #259 could rule.
RELATIVE_SUBTYPES: frozenset[RegionalTieSubtype] = frozenset(
    {RegionalTieSubtype.relative_regional_connection}
)

_PUNCTUATION = re.compile(r"[^0-9a-z]+")
#: Removed rather than folded to a separator, straight and curly alike, for the same reason
#: :mod:`mip_contracts.roles` removes them: "Brackett's Ridge" is two words, not three.
_APOSTROPHES = re.compile(r"[’'`]")


def normalize_region_key(label: str) -> str:
    """A stable identifier for one municipality or region (spec §2.1).

    "Alderbrook, NY", "alderbrook ny" and "ALDERBROOK, N.Y." become one key so two sources about one
    place deduplicate, while "Alderbrook, NY" and "Larkspur County, NY" stay two — this folds
    case and punctuation and performs no geography. It does not know that Alderbrook is in
    Larkspur County and must not learn: containment is a hierarchy someone would have to
    maintain, and a wrong entry would silently merge a county-level tie with a town-level
    one. Whether a place is the *target* region is a stored boolean on the record
    (``in_target_region``), not something this function infers from a name.
    """
    if not label.strip():
        raise ValueError("a region key needs a region label")
    folded = _PUNCTUATION.sub(" ", _APOSTROPHES.sub("", label.strip().lower())).strip()
    tokens = folded.split()
    if not tokens:
        raise ValueError(f"{label!r} normalizes to nothing; a region label needs a name")
    return "-".join(tokens)


class RegionalTieDetail(BaseModel):
    """The typed payload a regional-tie evidence record carries (spec §2.1).

    Frozen and ``extra="forbid"`` like every contract here. It adds domain shape and never
    re-implements a field the record already owns: there is no source, no confidence, no
    attribution and no proposition key in this payload, and — the point of the whole issue —
    no weight, no rank, no band and no count. Two Alderbrook parcels are two records and one
    regional tie (spec §5.1).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    subtype: RegionalTieSubtype
    #: :func:`normalize_region_key` of ``region_label``, validated to be exactly that. A
    #: hand-set key is how one municipality quietly becomes two, or two become one.
    region_key: str = Field(min_length=1)
    #: The municipality or region as a reader should see it — "Alderbrook, NY", "Larkspur
    #: County, NY", "Cedar Lake, VT". A region, not a street address; see the module docstring.
    region_label: str = Field(min_length=1)
    #: The tax parcel identifier where a public roll provides one. A parcel id is a
    #: cadastral reference, not a location a person can be found at, which is why it is the
    #: one identifier ADR-0002's minimization posture leaves available (spec §2.2).
    parcel_identifier: str | None = None
    #: Whether this tie is in the club's target region. Stored rather than derived: the
    #: corpus contains four genuinely out-of-region ties that must be representable without
    #: reading as Highlands affinity (spec §2.1).
    in_target_region: bool
    tie_basis: RegionalTieBasis
    #: What the source's own as-of is, when it states one at a day's precision. An
    #: assessment roll's *tax year* is not one: it is a year, this payload has no precision
    #: pair, and writing 1 January would state a day the roll never gave (spec §4).
    as_of_date: date | None = None
    start_date: date | None = None
    end_date: date | None = None
    #: The names the instrument itself lists, in the order it lists them. Empty for every
    #: basis that cannot speak to title. This is ADR-0022 §3's joint-deed rail in one field.
    ownership_named_holders: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _key_matches_the_label(self) -> RegionalTieDetail:
        expected = normalize_region_key(self.region_label)
        if self.region_key != expected:
            raise ValueError(
                f"region_key {self.region_key!r} is not the normalization of "
                f"{self.region_label!r} ({expected!r}); a hand-set key is how one "
                "municipality splits into two, or two collapse into one (#254 §2.1)"
            )
        return self

    @model_validator(mode="after")
    def _fields_hold_their_shape(self) -> RegionalTieDetail:
        """Spec §2.2, applied at construction rather than at render.

        ``region_label`` runs
        :func:`~mip_contracts.privacy.validate_municipality` because the field's right
        answer is two words and a street address in it is a data-entry error (the address
        belongs on the deed row, ADR-0029).
        """
        try:
            validate_municipality(self.region_label)
        except ValueError as error:
            raise ValueError(
                "region_label looks like a street address: a regional record's label is a "
                f"municipality or region; the situs address lives on the deed row — {error}"
            ) from error
        return self

    @model_validator(mode="after")
    def _a_registry_locality_is_never_a_residence(self) -> RegionalTieDetail:
        """Spec Ground Rule 5 — ``run-59c163556380-c8``/``-c9``.

        A corporate filing's locality line is an address for service, an agent's town, or a
        convenience. It is not a statement that a person lives there, and the two corpus
        rows that depend on this are the ones that would otherwise turn an out-of-state LLC into
        an out-of-state home.
        """
        if (
            self.tie_basis is RegionalTieBasis.registry_locality
            and self.subtype is RegionalTieSubtype.current_or_reported_residence
        ):
            raise ValueError(
                "a corporate-registry locality is not proof of primary residence: record "
                "it as other_sourced_regional_presence, not as a residence (#254 Ground "
                "Rule 5)"
            )
        return self

    @model_validator(mode="after")
    def _a_retreat_is_never_title(self) -> RegionalTieDetail:
        """Spec Ground Rule 6 — ``run-ee50a597a09c-c30``.

        A published profile can put someone in a place. It cannot put their name on an
        instrument, and the difference is the whole of the difference between "spends time
        at Cedar Lake" and "owns a house at Cedar Lake".
        """
        if self.subtype in OWNERSHIP_SUBTYPES and self.tie_basis not in TITLE_BEARING_BASES:
            raise ValueError(
                f"tie_basis={self.tie_basis.value!r} cannot ground {self.subtype.value!r}: "
                "a profile calling a home a retreat supports regional presence and says "
                "nothing about title (#254 Ground Rule 6)"
            )
        return self

    @model_validator(mode="after")
    def _holders_come_from_an_instrument(self) -> RegionalTieDetail:
        """Named holders are what an instrument lists, so only an instrument may list them.

        And an ownership record grounded on one must name at least one holder: without the
        names there is no way to ask ADR-0022 §3's question — is the *subject* on this
        instrument? — and a joint deed whose holders were dropped is indistinguishable from
        one that names somebody else entirely.
        """
        if self.ownership_named_holders and self.tie_basis not in TITLE_BEARING_BASES:
            raise ValueError(
                "ownership_named_holders records the names an instrument lists; a "
                f"{self.tie_basis.value!r} source lists no holders (#254 §2.1)"
            )
        if (
            self.subtype in OWNERSHIP_SUBTYPES
            and self.tie_basis is RegionalTieBasis.public_instrument
            and not self.ownership_named_holders
        ):
            raise ValueError(
                "an ownership record from a public instrument must name the holders the "
                "instrument lists: ADR-0022 §3 grounds a joint deed on the subject's own "
                "presence, and a record with no names cannot be asked whether he is there"
            )
        cleaned = [holder.strip() for holder in self.ownership_named_holders]
        if any(not holder for holder in cleaned):
            raise ValueError("a named holder is a name; a blank string is not one")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError(
                "ownership_named_holders lists each holder once; a repeated name is one "
                "holder counted twice, which is the count inflation #254 exists to refuse"
            )
        return self

    @model_validator(mode="after")
    def _interval_runs_forwards(self) -> RegionalTieDetail:
        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("a regional tie's end_date precedes its start_date")
        return self

    @model_validator(mode="after")
    def _a_parcel_identifier_is_an_identifier_or_absent(self) -> RegionalTieDetail:
        if self.parcel_identifier is not None and not self.parcel_identifier.strip():
            raise ValueError(
                "parcel_identifier is a public roll's identifier or is absent; a blank "
                "string is neither"
            )
        return self

    @property
    def has_interval(self) -> bool:
        return self.start_date is not None or self.end_date is not None

    @property
    def is_ownership(self) -> bool:
        """Whether this tie asserts title to real property."""
        return self.subtype in OWNERSHIP_SUBTYPES

    @property
    def is_relative_tie(self) -> bool:
        """Whether the tie is a relative's rather than the subject's (spec §5.2)."""
        return self.subtype in RELATIVE_SUBTYPES


def regional_tie_detail(
    *,
    subtype: RegionalTieSubtype,
    region_label: str,
    in_target_region: bool,
    tie_basis: RegionalTieBasis,
    parcel_identifier: str | None = None,
    as_of_date: date | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    ownership_named_holders: tuple[str, ...] = (),
) -> RegionalTieDetail:
    """Build a detail with the region key derived rather than supplied."""
    return RegionalTieDetail(
        subtype=subtype,
        region_key=normalize_region_key(region_label),
        region_label=region_label,
        parcel_identifier=parcel_identifier,
        in_target_region=in_target_region,
        tie_basis=tie_basis,
        as_of_date=as_of_date,
        start_date=start_date,
        end_date=end_date,
        ownership_named_holders=ownership_named_holders,
    )


def names_holder(detail: RegionalTieDetail, full_name: str) -> bool:
    """Whether the instrument's holder list names this person (ADR-0022 §3, ADR-0020 OP6).

    Assessment rolls write surnames first — "Osgood Frederick and Osgood Nell" — and a
    profile writes "Frederick Osgood", so this compares **token sets** rather than strings.
    A match requires one side's tokens to contain the other's and at least two tokens on
    both sides, which means the function **splits rather than merges when it is unsure**.
    Shared name-form tokenization keeps initials and suffixes as optional tokens, so
    "Philip W. Thornbury" matches "Philip Thornbury" while contradictory initials or
    suffixes remain separate; "Philip W. Thornbury" still does not match "Phil Thornbury".
    "Stanley Thornbury" does not match "Miriam Thornbury".

    That asymmetry is deliberate and it points the safe way. A false split costs a slot
    that could have been grounded; a false merge grounds the subject's regional tie on
    somebody else's presence on a deed, which is the exact contamination ADR-0022 exists to
    prevent. A genuine match a human can see and this cannot is an operator disposition
    (ADR-0022 §6), never an inference made here.
    """
    person = _name_tokens(full_name)
    if len(person) < 2:
        return False
    return any(
        len(holder) >= 2 and (holder <= person or person <= holder)
        for holder in (_name_tokens(name) for name in detail.ownership_named_holders)
    )


__all__ = [
    "OWNERSHIP_SUBTYPES",
    "RELATIVE_SUBTYPES",
    "TITLE_BEARING_BASES",
    "RegionalTieBasis",
    "RegionalTieDetail",
    "RegionalTieSubtype",
    "names_holder",
    "normalize_region_key",
    "regional_tie_detail",
]
