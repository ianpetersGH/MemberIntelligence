"""The role-timeline projection over evidence records (issue #252 §3–§4).

:mod:`mip_contracts.roles` is the vocabulary and the payload. This module is everything
that reads a *record*: the pessimistic temporal derivation a producer needs, the operator's
staleness ruling, the per-organization timeline a dossier renders, and the deduplication
that keeps two sources about one relationship from becoming two of anything.

It lives in ``contracts`` for the same reason :mod:`mip_contracts.conflict_projection`
does: the component dependency rail (Architecture E.1) lets ``workbench`` depend on
``contracts`` and on no other component, so a projection that ``assembler``, ``workbench``
and ``research`` must all agree on cannot live in any one of them.

Three properties are the point of the module:

* **Nothing counts.** There is no ``seat_count``, no ``role_count``, no rank and no band.
  :func:`distinct_underlying_events` returns the event *keys*, not a number, because the
  one thing a caller must not do with twelve board seats named in a single sentence is
  turn them into twelve units of anything (spec §4; #259's named correlation risk).
* **Nothing is netted.** A contradicted record stays in the timeline, marked. The
  conflict set is :mod:`mip_contracts.conflict_projection`'s job and this module does not
  quietly pick a winner on the way to a screen.
* **Nothing becomes current by arithmetic.** :func:`is_established_current` can only ever
  *withdraw* the present tense, never grant it, and it withdraws it without editing a
  record or making anything negative.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from .enums import DateStatus, ResearchClaimState
from .evidence import EvidenceRecord, EvidenceTemporalStatus
from .ids import PersonId
from .roles import PRECISION_RANK, DateBasis, RoleRecordDetail, RoleRecordSubtype

#: ADR-0017's standing refresh window, in days. A ``current`` role older than this is
#: re-checked by nothing in this layer, so the honest reading of it is "the source said so,
#: that long ago" (Test Operator, 2026-08-14).
ESTABLISHED_CURRENT_DAYS = 180


def role_temporal_status(
    *,
    state: ResearchClaimState,
    date_status: DateStatus,
    source_states_currency: bool = False,
    source_states_past: bool = False,
    contested: bool = False,
) -> EvidenceTemporalStatus:
    """Derive a role record's temporal status pessimistically (spec §3; ADR-0021 §5).

    The order of the tests is the rule:

    1. a CONTRADICTED claim is ``contradicted``, and so is a claim whose proposition group
       is contested — a record may not present as support while another record disputes it;
    2. a source that *states* currency, contested by nothing, earns ``current``. Nothing
       else does. A recent publication date in particular does not: a page's date is
       evidence about the page, not a statement about the present;
    3. a source that states the relationship in the past — an end date, a departure, a past
       tense — is ``historical``;
    4. an undated source is ``undated``;
    5. everything else is ``unknown``.

    Both currency and pastness are things a **source says**, passed in by the producer that
    read it, and never inferred here from a publication date. That is the whole asymmetry
    the corpus needed: an old page does not make a role historical any more than a new one
    makes it current, and a dated source that says neither leaves ``unknown`` — which is
    honest, and is never negative (FR8).
    """
    if source_states_currency and source_states_past:
        raise ValueError(
            "a source cannot state both that a relationship holds now and that it is over; "
            "a source that says both is a contradiction and belongs in a proposition group"
        )
    if state is ResearchClaimState.CONTRADICTED or contested:
        return EvidenceTemporalStatus.contradicted
    if source_states_currency:
        return EvidenceTemporalStatus.current
    if source_states_past:
        return EvidenceTemporalStatus.historical
    if date_status is DateStatus.undated:
        return EvidenceTemporalStatus.undated
    return EvidenceTemporalStatus.unknown


def is_established_current(
    record: EvidenceRecord,
    *,
    as_of: date,
    refresh_days: int = ESTABLISHED_CURRENT_DAYS,
) -> bool:
    """Whether a ``current`` record may still be read in the present tense.

    the operator's staleness ruling, given once for #252, #253 and #254 on 2026-08-14: **records
    are never auto-edited**; a record claiming ``current`` that has outlived the ADR-0017
    refresh window renders with explicit as-of framing, and derived features treat it as
    no-longer-established-current; **nothing ever decays negative.**

    So this is a read-time question, not a state change. A stale record's stored
    ``temporal_status`` is still ``current`` — no producer rewrites it and no record is
    edited — but a consumer asking "may I say this in the present tense?" gets ``False``
    once the window has passed, and says "as of <date>" instead. A record with no source
    date never establishes currency at all, because there is no date for the window to run
    from. Neither outcome is a negative signal about anybody: an unestablished role is an
    unknown, and an unknown stays unknown (FR8).
    """
    if refresh_days <= 0:
        raise ValueError("the established-current window is a positive number of days")
    if record.temporal_status is not EvidenceTemporalStatus.current:
        return False
    if record.source_date is None:
        return False
    return (as_of - record.source_date).days <= refresh_days


def as_of_note(record: EvidenceRecord, *, as_of: date, refresh_days: int) -> str:
    """The explicit as-of framing a stale ``current`` record renders with.

    Empty for every record that is not a stale ``current`` one, so a caller can append it
    unconditionally and change nothing for the records the ruling does not touch.
    """
    if record.temporal_status is not EvidenceTemporalStatus.current:
        return ""
    if is_established_current(record, as_of=as_of, refresh_days=refresh_days):
        return ""
    if record.source_date is None:
        return "stated as current by an undated source; currency not established"
    return (
        f"stated as current as of {record.source_date.isoformat()}; "
        f"not re-confirmed within {refresh_days} days"
    )


def role_records(records: Iterable[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """The records carrying a role detail, in the order supplied."""
    return tuple(record for record in records if isinstance(record.detail, RoleRecordDetail))


def records_for_profile(
    records: Iterable[EvidenceRecord], person_id: PersonId
) -> tuple[EvidenceRecord, ...]:
    """One profiled adult's own records — never another adult's (ADR-0023 §5).

    Attachment is the whole test. A record naming a different ``person_id`` belongs to that
    person, and a household-attached record belongs to the household block, not to either
    adult's section: a joint gala co-chairship rendered inside one partner's section would
    read as that partner's role.
    """
    return tuple(record for record in records if record.person_id == person_id)


def household_attached(records: Iterable[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """Records attached to the household rather than to any profiled adult."""
    return tuple(record for record in records if record.person_id is None)


def distinct_underlying_events(records: Iterable[EvidenceRecord]) -> tuple[str, ...]:
    """The distinct underlying events these records describe, in first-seen order.

    Two sources reporting one board seat share one ``underlying_event_key`` and appear here
    once: multiple sources strengthen auditability, and they never multiply value
    (ADR-0021 §3; epic #260 principle 2). A record with no event key is its own event and
    is keyed by its record id, which is the same rule ADR-0021 §3 already states.

    This returns keys rather than a count on purpose. A number is one step from a feature,
    and the anti-count rail in spec §4 is the reason this module exists in the shape it
    does.
    """
    seen: dict[str, None] = {}
    for record in records:
        seen.setdefault(record.underlying_event_key or str(record.record_id), None)
    return tuple(seen)


def _coarseness(detail: RoleRecordDetail) -> int:
    """How imprecise a detail's interval is, coarsest highest."""
    return min(PRECISION_RANK[detail.start_precision], PRECISION_RANK[detail.end_precision])


def preferred_detail(details: Sequence[RoleRecordDetail]) -> RoleRecordDetail | None:
    """The detail that best describes one underlying event, without narrowing anything.

    Two rules, and both of them are refusals:

    * **A stated interval always beats a derived one.** A derivation may fill a gap the
      sources left; it may never replace what a source actually said (spec §2.1). Among
      stated details the first one wins: ordering is the caller's and it is stable, and
      preferring the *most precise* one would be a machine deciding which source to
      believe — the judgment ADR-0021 §6 reserves for an appended record with a written
      rationale.
    * **Among derivations, the coarsest wins.** If nothing was stated, the projection takes
      the least precise derivation available, because "never narrows a stated interval" is
      only half a rule if a derivation may quietly narrow another derivation.

    Returns ``None`` for an empty sequence — a caller with no details has no event.
    """
    if not details:
        return None
    stated = [detail for detail in details if detail.date_basis is DateBasis.stated]
    if stated:
        return stated[0]
    return max(details, key=_coarseness)


@dataclass(frozen=True)
class RoleTimelineEntry:
    """One underlying role event, with every record that reports it.

    Frozen, and built only by :func:`role_timeline`, so a consumer cannot drop a reporting
    source on the way to a screen and leave a claim looking single-sourced.
    """

    #: ``underlying_event_key`` when the records carry one, else the single record's id.
    event_key: str
    subtype: RoleRecordSubtype
    organization_key: str
    organization_name: str
    role_title: str | None
    #: The interval :func:`preferred_detail` chose, and the basis it came from.
    start_date: date | None
    end_date: date | None
    date_basis: DateBasis
    #: Every record describing this event, oldest source first. Never a subset.
    records: tuple[EvidenceRecord, ...]

    @property
    def temporal_statuses(self) -> tuple[EvidenceTemporalStatus, ...]:
        return tuple(dict.fromkeys(record.temporal_status for record in self.records))

    @property
    def is_contradicted(self) -> bool:
        """True when any reporting record is contradicted.

        Any, not all: one source contesting a role is enough for the timeline to stop
        presenting it as settled (ADR-0021 §6).
        """
        return EvidenceTemporalStatus.contradicted in self.temporal_statuses

    @property
    def sources(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(record.source_url for record in self.records))

    def is_established_current(
        self, *, as_of: date, refresh_days: int = ESTABLISHED_CURRENT_DAYS
    ) -> bool:
        """Present tense is earned by a record, and lost to a contradiction."""
        if self.is_contradicted:
            return False
        return any(
            is_established_current(record, as_of=as_of, refresh_days=refresh_days)
            for record in self.records
        )


def _source_order(record: EvidenceRecord) -> tuple[date, str]:
    return (record.source_date or date.min, str(record.record_id))


def role_timeline(records: Sequence[EvidenceRecord]) -> tuple[RoleTimelineEntry, ...]:
    """Group role records into the underlying events they report (spec §4).

    Grouping is by ``underlying_event_key`` and nothing else. Two records describing "a
    Children's Lantern Guild directorship" — one bio page, one Form 990 — are one entry because
    the producer said so with a shared key, not because this function inferred sameness
    from an organization name and a title. Inferring it would be an entity-resolution
    judgment, and a wrong one silently merges two roles at one organization into one.

    Entries sort by earliest stated start date, then by organization and event key, so the
    same records render identically twice. Undated events sort last: a timeline that opened
    with everything it could not date would bury the part it can.
    """
    grouped: dict[str, list[EvidenceRecord]] = {}
    for record in role_records(records):
        grouped.setdefault(record.underlying_event_key or str(record.record_id), []).append(record)

    entries: list[RoleTimelineEntry] = []
    for event_key, group in grouped.items():
        ordered = tuple(sorted(group, key=_source_order))
        # ``isinstance`` rather than a ``None`` check: since #253 and #254 the detail is a
        # union, and ``role_records`` above has already narrowed this group to the role
        # member. The filter restates that for the type checker and costs nothing at runtime.
        details = [
            record.detail for record in ordered if isinstance(record.detail, RoleRecordDetail)
        ]
        chosen = preferred_detail(details)
        if chosen is None:  # pragma: no cover - role_records guarantees a detail per record
            continue
        entries.append(
            RoleTimelineEntry(
                event_key=event_key,
                subtype=chosen.subtype,
                organization_key=chosen.organization_key,
                organization_name=chosen.organization_name,
                role_title=chosen.role_title,
                start_date=chosen.start_date,
                end_date=chosen.end_date,
                date_basis=chosen.date_basis,
                records=ordered,
            )
        )
    return tuple(sorted(entries, key=_entry_order))


def _entry_order(entry: RoleTimelineEntry) -> tuple[int, date, str, str]:
    return (
        1 if entry.start_date is None else 0,
        entry.start_date or date.min,
        entry.organization_key,
        entry.event_key,
    )


def organizations(entries: Iterable[RoleTimelineEntry]) -> tuple[str, ...]:
    """The distinct organization keys a timeline touches, in timeline order.

    Keys, again, rather than a number: "how many organizations" is a derived feature and
    #259 owns whether any such feature is admitted (spec §5, §8.2).
    """
    return tuple(dict.fromkeys(entry.organization_key for entry in entries))


__all__ = [
    "ESTABLISHED_CURRENT_DAYS",
    "RoleTimelineEntry",
    "as_of_note",
    "distinct_underlying_events",
    "household_attached",
    "is_established_current",
    "organizations",
    "preferred_detail",
    "records_for_profile",
    "role_records",
    "role_temporal_status",
    "role_timeline",
]
