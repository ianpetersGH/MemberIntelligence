"""The regional-tie projection over evidence records (issue #254 §3–§5).

:mod:`mip_contracts.regional` is the vocabulary and the payload. This module is everything
that reads a *record*: the joint-deed grounding ADR-0022 §3 ruled, the deterministic
relation between the typed layer and the three existing slots, the #259 proxy-review gate
on family regional embeddedness, the supersession filter, and the event deduplication that
keeps two parcels from becoming two units of anything.

It lives in ``contracts`` for the same reason :mod:`mip_contracts.role_projection` does:
the component dependency rail (Architecture E.1) lets ``workbench`` and ``assembler``
depend on ``contracts`` and on no other component, so a projection they must agree on
cannot live in either of them.

Four properties are the point of the module:

* **Nothing counts.** :func:`embeddedness_events` returns event *keys*, not a number. Two
  Alderbrook parcels are two events and one regional tie; the matrix marks the residence
  ``scoring`` and the vacant parcel non-scoring for exactly that reason (spec §5.1), and a
  count here would be one step from a feature.
* **Nothing scores.** :data:`SLOT_CANDIDACY` and :func:`candidate_slot_for_tie` name the
  canonical slot a tie *would have competed for*, which is what
  :attr:`~mip_contracts.evidence.EvidenceRecord.candidate_slot` already means: an audit
  string with no code path to ``store.resolve``. A record never resolves a slot; only a
  fact does (ADR-0021 §2).
* **A relative's fact stays a relative's, and a partner's stays a partner's.**
  :func:`household_feature_records` excludes ``parent`` and ``adult_child`` records, and it
  does so **unconditionally today** because the operator ruled on 2026-08-14 that family regional
  embeddedness is not inherited as admitted (ADR-0022 OP4). It excludes ``spouse`` records
  too, for the neighbouring reason: ADR-0022 §7 permits a spouse-attributed record to reach
  affinity and household fit "**only after #259**", and #259 has since ruled it not admitted
  (ADR-0025 §3.3). Opening either is a ruling written as a code change, not a flag, and the
  two are separate constants because they are separate rulings.
* **A superseded tie stops feeding renders and keeps its provenance.**
  :func:`active_records` drops a record another record supersedes. Nothing is edited and
  nothing is deleted — the superseded record is still in the store, still sourced, still
  dated (ADR-0020 §6.3; ADR-0021 §6).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from .evidence import (
    EvidenceRecord,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
)
from .ids import PersonId
from .regional import (
    OWNERSHIP_SUBTYPES,
    RELATIVE_SUBTYPES,
    RegionalTieBasis,
    RegionalTieDetail,
    RegionalTieSubtype,
    names_holder,
)
from .role_projection import ESTABLISHED_CURRENT_DAYS, is_established_current

#: The name of the **derived breadth feature** #254 leaves unbuilt. It is not a canonical
#: slot, it is not in :data:`~mip_contracts.slots.SLOT_SPECS`, and nothing in this module
#: computes it: its input would be the distinct in-target underlying events of a household
#: (:func:`embeddedness_events`), and admitting any such feature is #259's alone
#: (ADR-0021 §1; spec §8 item 1). It is named here so the three slots below can be related
#: to it deterministically without anybody having to invent a fourth slot to do it.
REGIONAL_EMBEDDEDNESS_FEATURE = "regional_embeddedness"

#: Attributions whose regional evidence is a *relative's* under ADR-0020 §1's grid.
FAMILY_ATTRIBUTIONS: frozenset[EvidenceSubjectAttribution] = frozenset(
    {EvidenceSubjectAttribution.parent, EvidenceSubjectAttribution.adult_child}
)

#: The deterministic relation between the typed tie vocabulary and the three canonical
#: slots this domain touches (spec §5.3; #254's own acceptance criterion).
#:
#: The three sets are **pairwise disjoint**, which is the property that makes the relation
#: deterministic: one tie is a candidate for at most one slot, and no tie's presence
#: implies another slot's. Specifically —
#:
#: * ``regional_property_tie`` is an **affinity**-family slot and stays narrowly literal: a
#:   held parcel, and only from a source that can speak to title.
#: * ``second_home_owner`` is an **intent**-family slot and is not the same question. A
#:   residence in the region may be a primary residence; a second home requires the source
#:   to say the person's home is elsewhere. A parcel record therefore never implies it and
#:   it never implies a parcel record (spec §5.3).
#: * ``relocation_signal`` is an **intent**-family slot about a *move*. A residence with no
#:   stated beginning is a residence, not a relocation, so candidacy needs a stated
#:   ``start_date`` — see :func:`candidate_slot_for_tie`.
#:
#: The other seven subtypes are candidates for **nothing**. They are the breadth that
#: :data:`REGIONAL_EMBEDDEDNESS_FEATURE` would read, and #259 owns whether it ever exists.
SLOT_CANDIDACY: dict[str, frozenset[RegionalTieSubtype]] = {
    "regional_property_tie": OWNERSHIP_SUBTYPES,
    "second_home_owner": frozenset({RegionalTieSubtype.second_home_indicator}),
    "relocation_signal": frozenset({RegionalTieSubtype.current_or_reported_residence}),
}


def candidate_slot_for_tie(detail: RegionalTieDetail) -> str | None:
    """The one canonical slot this tie would have competed for, or ``None`` (spec §5.3).

    Inert by construction: the return value is a *name*, of the same kind and with the same
    reach as :attr:`~mip_contracts.evidence.EvidenceRecord.candidate_slot` — which is to
    say none. Its purpose is that the relationship between the typed layer and the three
    slots is a stated function rather than a habit, so #259 can calibrate against something
    written down.

    The rules, in order, and every one of them is a refusal:

    1. **Out of region is a candidate for nothing.** An out-of-state company and a New York
       residence are real regional evidence and they are not Highlands affinity (spec
       §2.1).
    2. **A registry locality grounds nothing.** It cannot even reach a residence subtype
       (:class:`~mip_contracts.regional.RegionalTieDetail` refuses that), and it does not
       reach a slot either (spec Ground Rule 5).
    3. **Ownership needs an instrument.** Only ``public_instrument`` and ``first_party``
       may ground ``regional_property_tie`` — a magazine profile cannot (Ground Rule 6).
    4. **A relative's tie grounds nothing of the subject's**, in either direction, and it
       is barred here as well as by attribution, so a parent's parcel cannot reach the
       subject's second-home slot through a mis-set attribution (spec §5.2, §6.2).
    5. **A residence is a relocation only when the source dates its beginning.** The
       ``relocation_signal`` slot is "a publicly announced relocation or local move"; a
       residence the source never dated is not a move.
    """
    if detail.subtype in RELATIVE_SUBTYPES:
        return None
    if not detail.in_target_region:
        return None
    if detail.tie_basis is RegionalTieBasis.registry_locality:
        return None
    if detail.subtype in OWNERSHIP_SUBTYPES:
        return "regional_property_tie"
    if detail.subtype is RegionalTieSubtype.second_home_indicator:
        return "second_home_owner"
    if (
        detail.subtype is RegionalTieSubtype.current_or_reported_residence
        and detail.start_date is not None
    ):
        return "relocation_signal"
    return None


def regional_records(records: Iterable[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """The records carrying a regional-tie detail, in the order supplied."""
    return tuple(record for record in records if isinstance(record.detail, RegionalTieDetail))


def in_target_region(records: Iterable[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """The regional records whose tie is in the club's target region."""
    return tuple(
        record
        for record in regional_records(records)
        if isinstance(record.detail, RegionalTieDetail) and record.detail.in_target_region
    )


def superseded_record_ids(records: Iterable[EvidenceRecord]) -> frozenset[str]:
    """The ids that some record in this set supersedes (ADR-0021 §6)."""
    return frozenset(
        str(record.supersedes_record_id)
        for record in records
        if record.supersedes_record_id is not None
    )


def active_records(records: Sequence[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """Every record no other record in the set supersedes (ADR-0020 §6.3; ADR-0021 §6).

    A dissolution — a holding sold, a relationship ended — is recorded by **appending a new
    record naming the one it replaces**, never by editing. So "is this still live?" is a
    read-time question over a set, exactly as staleness is, and the answer costs the
    superseded record nothing: it keeps its source, its date, its identity and its place in
    the store. Tombstoned provenance is retained; it simply stops feeding renders,
    aggregations and any future feature (spec §4).

    Note the direction: reading a dissolution *out of web evidence* in the first place
    requires a named operator (ADR-0022 §6 action 4). This function consumes that judgment;
    it never makes one.
    """
    dropped = superseded_record_ids(records)
    return tuple(record for record in records if str(record.record_id) not in dropped)


def family_regional_records(records: Iterable[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """A relative's regional records — stored, displayable, and labelled as theirs.

    ADR-0020 §1's grid permits storing and displaying a parent's or adult child's own public
    facts, and spec §5.2 keeps them there: the parents' 6-acre Alderbrook parcel and the
    parent's Fieldstone Library board seat are sourced, and *the parents'*.
    """
    return tuple(
        record
        for record in regional_records(records)
        if record.subject_attribution in FAMILY_ATTRIBUTIONS
    )


def household_feature_records(records: Iterable[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """The regional records a household-level feature may read (spec §5, §5.2).

    Two attributions reach it today, and neither is anybody's relative: ``primary_person``,
    the subject's own evidence, eligible subject to #259's calibration; and ``household``,
    which ADR-0022 §7 makes eligible on a jointly-evidenced fact for exactly the kind of
    feature this is — a household-level one, regional tie and family fit being its examples.

    **Family- and spouse-attributed records are excluded** unconditionally. Their separate
    named feature routes retain their attribution; neither is subject or jointly-instrumented
    regional evidence. The financial projection separately keeps spouse evidence out of
    personal capacity.

    ``firm``, ``fund``, ``foundation`` and ``other`` are excluded too: ADR-0022 §7 bars them
    entirely rather than gating them, so they are not waiting on #259 either.
    """
    admissible = {
        EvidenceSubjectAttribution.primary_person,
        EvidenceSubjectAttribution.household,
    }
    return tuple(
        record for record in regional_records(records) if record.subject_attribution in admissible
    )


def embeddedness_events(records: Iterable[EvidenceRecord]) -> tuple[str, ...]:
    """The distinct in-target underlying events these regional records describe.

    Keys, in first-seen order, and deliberately not a number. This is the input a derived
    :data:`REGIONAL_EMBEDDEDNESS_FEATURE` would read if #259 ever admitted one, and the
    reason it returns keys is spec §5.1's anti-count rail: the residence parcel and its
    assessed value share one event key, so a valuation cannot become a second tie, and two
    parcels are two events that still resolve one singleton slot.

    A record with no event key is its own event, keyed by its record id — the same rule
    ADR-0021 §3 already states.
    """
    seen: dict[str, None] = {}
    for record in in_target_region(records):
        seen.setdefault(record.underlying_event_key or str(record.record_id), None)
    return tuple(seen)


def profiles_grounded_by(
    record: EvidenceRecord, profile_names: Mapping[PersonId, str]
) -> tuple[PersonId, ...]:
    """The profiles whose holder is named on this record's instrument (ADR-0022 §3).

    This is the joint-deed ruling, executable. A parcel jointly held by the subject and
    their spouse attributes to ``household`` — the record names no person, because the act
    is joint — and it "may ground the *same-named slot on each profile whose holder is on
    the instrument*" (ADR-0023 §5). The grounding is per holder, so the subject's slot is
    grounded on **his own** presence on the roll and not on his wife's: a record listing
    only her grounds only her profile, however much the household benefits.

    Returns profiles in the mapping's order, and returns nothing at all for a record whose
    basis cannot speak to title — a magazine profile grounds no one's ownership, and
    :func:`~mip_contracts.regional.names_holder` splits rather than merges when two
    spellings might be one person.
    """
    detail = record.detail
    if not isinstance(detail, RegionalTieDetail) or not detail.ownership_named_holders:
        return ()
    return tuple(
        person_id
        for person_id, full_name in profile_names.items()
        if names_holder(detail, full_name)
    )


@dataclass(frozen=True)
class RegionalTieEntry:
    """One underlying regional event, with every record that reports it.

    Frozen and built only by :func:`regional_ties`, so a consumer cannot drop a reporting
    source on the way to a screen and leave a tie looking single-sourced. There is no count
    on it and no strength on it: "how embedded is this household" is the derived feature
    #259 owns, and an entry that answered it would be that feature under another name.
    """

    #: ``underlying_event_key`` when the records carry one, else the single record's id.
    event_key: str
    subtype: RegionalTieSubtype
    region_key: str
    region_label: str
    in_target_region: bool
    tie_basis: RegionalTieBasis
    parcel_identifier: str | None
    #: The slot this tie would have competed for, from :func:`candidate_slot_for_tie`.
    #: Inert: naming it resolves nothing.
    candidate_slot: str | None
    ownership_named_holders: tuple[str, ...]
    #: Every record describing this event, oldest source first. Never a subset.
    records: tuple[EvidenceRecord, ...]

    @property
    def temporal_statuses(self) -> tuple[EvidenceTemporalStatus, ...]:
        return tuple(dict.fromkeys(record.temporal_status for record in self.records))

    @property
    def is_contradicted(self) -> bool:
        """One source contesting a tie is enough to stop presenting it as settled."""
        return EvidenceTemporalStatus.contradicted in self.temporal_statuses

    @property
    def sources(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(record.source_url for record in self.records))

    def is_established_current(
        self, *, as_of: date, refresh_days: int = ESTABLISHED_CURRENT_DAYS
    ) -> bool:
        """Present tense is earned by a record, and lost to a contradiction.

        the operator's 2026-08-14 staleness ruling was given once for #252, #253 and #254, so this
        delegates to the projection #252 built rather than restating it: a ``current``
        record past the ADR-0017 refresh window stops being sayable in the present tense,
        nothing is auto-edited, and nothing decays negative.
        """
        if self.is_contradicted:
            return False
        return any(
            is_established_current(record, as_of=as_of, refresh_days=refresh_days)
            for record in self.records
        )


def _source_order(record: EvidenceRecord) -> tuple[date, str]:
    return (record.source_date or date.min, str(record.record_id))


def _preferred_detail(details: Sequence[RegionalTieDetail]) -> RegionalTieDetail:
    """The detail that describes one event, preferring the source that can say most.

    A public instrument outranks a registry locality and a published profile, because a
    deed and a magazine describing one parcel disagree about *what kind of thing they know*
    rather than about the facts. Among equals the first wins: ordering is the caller's and
    it is stable, and preferring one same-basis source over another would be a machine
    deciding which to believe — the judgment ADR-0021 §6 reserves for an appended record
    with a written rationale.
    """
    rank = {
        RegionalTieBasis.public_instrument: 0,
        RegionalTieBasis.first_party: 1,
        RegionalTieBasis.registry_locality: 2,
        RegionalTieBasis.published_profile: 3,
    }
    return min(details, key=lambda detail: rank[detail.tie_basis])


def regional_ties(records: Sequence[EvidenceRecord]) -> tuple[RegionalTieEntry, ...]:
    """Group regional records into the underlying events they report (spec §5.1).

    Grouping is by ``underlying_event_key`` and nothing else — never by region name and
    never by subtype. The residence parcel and its assessed valuation share
    ``event-osgood-alderbrook-residence-2026`` because the producer said so, and that shared
    key is what makes them one event and not two ties. Inferring sameness from a region and
    a subtype would silently merge two parcels in one town into one holding.

    Entries sort by region key then event key, so the same records render identically
    twice; there is deliberately no ordering by "strength", because there is no strength.
    """
    grouped: dict[str, list[EvidenceRecord]] = {}
    for record in regional_records(records):
        grouped.setdefault(record.underlying_event_key or str(record.record_id), []).append(record)

    entries: list[RegionalTieEntry] = []
    for event_key, group in grouped.items():
        ordered = tuple(sorted(group, key=_source_order))
        details = [
            record.detail for record in ordered if isinstance(record.detail, RegionalTieDetail)
        ]
        chosen = _preferred_detail(details)
        entries.append(
            RegionalTieEntry(
                event_key=event_key,
                subtype=chosen.subtype,
                region_key=chosen.region_key,
                region_label=chosen.region_label,
                in_target_region=chosen.in_target_region,
                tie_basis=chosen.tie_basis,
                parcel_identifier=chosen.parcel_identifier,
                candidate_slot=candidate_slot_for_tie(chosen),
                ownership_named_holders=chosen.ownership_named_holders,
                records=ordered,
            )
        )
    return tuple(sorted(entries, key=lambda entry: (entry.region_key, entry.event_key)))


def regions(entries: Iterable[RegionalTieEntry]) -> tuple[str, ...]:
    """The distinct region keys a set of ties touches, in entry order.

    Keys rather than a number, for the third time in this module and for the same reason:
    "how many regions" is a derived feature and #259 owns whether one exists.
    """
    return tuple(dict.fromkeys(entry.region_key for entry in entries))


__all__ = [
    "FAMILY_ATTRIBUTIONS",
    "REGIONAL_EMBEDDEDNESS_FEATURE",
    "SLOT_CANDIDACY",
    "RegionalTieEntry",
    "active_records",
    "candidate_slot_for_tie",
    "embeddedness_events",
    "family_regional_records",
    "household_feature_records",
    "in_target_region",
    "profiles_grounded_by",
    "regional_records",
    "regional_ties",
    "regions",
    "superseded_record_ids",
]
