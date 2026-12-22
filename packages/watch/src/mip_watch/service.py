"""Anchor build, matching, routing, and R4 sweep (Functional F6.3)."""

from __future__ import annotations

import hashlib
import importlib
import re
from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from mip_contracts.config import AppConfig
from mip_contracts.enums import (
    AnchorKind,
    CallSite,
    EventKind,
    MatchState,
    Sensitivity,
)
from mip_contracts.ids import HouseholdId, MatchId, PersonId
from mip_contracts.research import ResearchSeed
from mip_contracts.watch import (
    ANCHOR_INDEX_MAX_AGE_HOURS,
    AnchorIndexRow,
    IndexStamp,
    Match,
    RawHit,
    WatchEvent,
    anchor_is_stale,
    token_sequence_match,
)


class StaleAnchorIndex(RuntimeError):
    pass


# The precision harness hashes this exact vocabulary. Any expansion therefore changes the
# operator report and must carry a fresh measured precision result (Phase 5.3).
INCIDENT_VOCABULARY: tuple[str, ...] = ("shooting", "attack", "wildfire", "explosion")
MILESTONE_VOCABULARY: tuple[str, ...] = ("appointed", "acquired", "acquisition", "honor", "award")
AWARENESS_VOCABULARY: tuple[str, ...] = ("bereavement", "died", "death", "distress")
DEATH_VOCABULARY: tuple[str, ...] = ("died", "death", "bereavement")

# Public data solely for the precision instrument's content hash; classifier behavior is
# still owned by ``classify_and_route`` below.
CLASSIFIER_VOCABULARY: dict[str, tuple[str, ...]] = {
    "incident": INCIDENT_VOCABULARY,
    "milestone": MILESTONE_VOCABULARY,
    "awareness": AWARENESS_VOCABULARY,
    "death": DEATH_VOCABULARY,
}


def normalize(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


def rebuild_anchor_index(
    *, store: Any, config: AppConfig | None = None, clock=lambda: datetime.now(tz=UTC)
) -> IndexStamp:
    settings = (config or AppConfig()).watch
    today = clock().date()
    cutoff = today - timedelta(days=settings.anchor_reconfirm_days)
    rows: list[AnchorIndexRow] = []
    for household in store.list_households():
        snapshot = store.snapshot(household)
        record = _household(store, household)
        for person in snapshot.people:
            for variant in dict.fromkeys([person.full_name, *person.name_variants]):
                rows.append(
                    _anchor(
                        household, person.person_id, AnchorKind.name_variant, variant, today, cutoff
                    )
                )
            person_facts = (
                store.facts_for_person(person.person_id)
                if callable(getattr(store, "facts_for_person", None))
                else []
            )
            rows.extend(
                _fact_anchors(
                    household,
                    person.person_id,
                    [*snapshot.facts, *person_facts],
                    today,
                    cutoff,
                )
            )
            if record is not None:
                rows.extend(
                    _geo_anchors(household, person.person_id, record.geo_anchors, today, cutoff)
                )
    return store.replace_anchor_index(_dedupe(rows))


def _anchor(
    household: HouseholdId,
    person: PersonId,
    kind: AnchorKind,
    value: str,
    confirmed: date,
    cutoff: date,
    *,
    as_of: date | None = None,
    geo: tuple[float, float] | None = None,
) -> AnchorIndexRow:
    return AnchorIndexRow(
        person_id=person,
        household_id=household,
        anchor_kind=kind,
        value_normalized=normalize(value),
        geo=geo,
        as_of=as_of,
        confirmed_at=confirmed,
        stale=confirmed < cutoff,
    )


def _fact_anchors(
    household: HouseholdId, person: PersonId, facts: Iterable[Any], today: date, cutoff: date
) -> list[AnchorIndexRow]:
    out: list[AnchorIndexRow] = []
    mapping = {
        "exec_or_founder_role": AnchorKind.employer,
        "occupation": AnchorKind.employer,
        "club_or_membership_affiliation": AnchorKind.affiliation,
    }
    for fact in facts:
        kind = mapping.get(fact.category)
        if kind is None or (fact.person_id is not None and fact.person_id != person):
            continue
        value = _first_text(fact.body)
        if value:
            out.append(
                _anchor(
                    household,
                    person,
                    kind,
                    value,
                    fact.retrieved_at.date(),
                    cutoff,
                    as_of=fact.source_date or fact.valid_from.date(),
                )
            )
    return out


def _geo_anchors(
    household: HouseholdId, person: PersonId, anchors: dict[str, Any], today: date, cutoff: date
) -> list[AnchorIndexRow]:
    out: list[AnchorIndexRow] = []
    for key, value in anchors.items():
        if not isinstance(value, dict):
            continue
        municipality = str(value.get("municipality") or "")
        lat, lon = value.get("latitude"), value.get("longitude")
        geo = (float(lat), float(lon)) if lat is not None and lon is not None else None
        if municipality:
            # ASSUMPTION(Phase 4.5): geo_anchors has no registered key vocabulary. Keys
            # explicitly containing ``office`` are office anchors; every other current
            # source (including territorial_property) describes a residence.
            kind = (
                AnchorKind.office_geo
                if "office" in str(key).casefold()
                else AnchorKind.residence_geo
            )
            out.append(
                _anchor(
                    household,
                    person,
                    kind,
                    municipality,
                    today,
                    cutoff,
                    geo=geo,
                )
            )
    return out


def _first_text(body: Any) -> str:
    if isinstance(body, str):
        return body
    if isinstance(body, dict):
        # ASSUMPTION(Phase 4.5): fact bodies have no frozen anchor-value key. Prefer the
        # vocabularies already emitted by public connectors, then recurse.
        preferred = ("employer", "entity_name", "organization", "name", "value", "claim")
        for key in preferred:
            if isinstance(body.get(key), str) and body[key].strip():
                return body[key]
        for value in body.values():
            found = _first_text(value)
            if found:
                return found
    if isinstance(body, list):
        for value in body:
            found = _first_text(value)
            if found:
                return found
    return ""


def _dedupe(rows: list[AnchorIndexRow]) -> list[AnchorIndexRow]:
    unique: dict[tuple[str, str, str, str], AnchorIndexRow] = {}
    for row in rows:
        if row.value_normalized:
            unique[
                (
                    str(row.household_id or ""),
                    str(row.person_id),
                    row.anchor_kind.value,
                    row.value_normalized,
                )
            ] = row
    return sorted(
        unique.values(),
        key=lambda row: (
            str(row.household_id or ""),
            str(row.person_id),
            row.anchor_kind.value,
            row.value_normalized,
        ),
    )


def read_anchor_index(
    *,
    store: Any,
    config: AppConfig | None = None,
    clock=lambda: datetime.now(tz=UTC),
    require_fresh: bool = False,
) -> tuple[list[AnchorIndexRow], IndexStamp | None, bool]:
    """Read-only freshness check. It never calls the watch-owned rebuild function."""
    rows, stamp = store.read_anchor_index()
    settings = config or AppConfig()
    rows = [
        row.model_copy(
            update={
                "stale": row.stale
                or anchor_is_stale(
                    row,
                    on=clock().date(),
                    reconfirm_days=settings.watch.anchor_reconfirm_days,
                )
            }
        )
        for row in rows
    ]
    stale = stamp is None or clock() - stamp.built_at > timedelta(hours=ANCHOR_INDEX_MAX_AGE_HOURS)
    if stale and require_fresh:
        raise StaleAnchorIndex("anchor index is stale; only watch may rebuild it")
    return rows, stamp, stale


def match_hit(
    hit: RawHit,
    *,
    store: Any,
    rows: Sequence[AnchorIndexRow] | None = None,
    persist: bool = True,
) -> list[Match]:
    anchors = list(rows if rows is not None else store.read_anchor_index()[0])
    by_person: dict[PersonId, list[AnchorKind]] = {}
    for row in anchors:
        if (
            row.stale
            or not row.value_normalized
            or not token_sequence_match(row.value_normalized, f"{hit.title} {hit.body_snippet}")
        ):
            continue
        kinds = by_person.setdefault(row.person_id, [])
        if row.anchor_kind not in kinds:
            kinds.append(row.anchor_kind)
    matches: list[Match] = []
    for person, kinds in by_person.items():
        household = _effective_household_for_person(store, person)
        if household is None:
            continue
        confirmed = len(kinds) >= 2
        token = hashlib.sha256(f"{hit.hit_id}:{person}".encode()).hexdigest()[:16]
        row = Match(
            match_id=MatchId(f"match-{token}"),
            hit_id=hit.hit_id,
            person_id=person,
            household_id=household,
            score=min(1.0, len(kinds) / 2),
            anchors_hit=kinds,
            state=MatchState.confirmed if confirmed else MatchState.possible,
            confirmed_by="multi_anchor" if confirmed else None,
            confirmed_at=datetime.now(tz=UTC) if confirmed else None,
        )
        if persist:
            store.record_match(row)
        matches.append(row)
    return matches


def classify_and_route(
    hit: RawHit, match: Match, *, store: Any, persist: bool = True
) -> WatchEvent | None:
    """Precision-first classifier; incident classes remain raw-hit only."""
    if match.state is not MatchState.confirmed:
        return None
    household = _effective_household_for_person(store, match.person_id)
    if household is None:
        return None
    text = normalize(f"{hit.title} {hit.body_snippet}")
    # ASSUMPTION(Phase 4.5): no taxonomy feed is selected yet, so the recorded-fixture
    # classifier uses a deliberately narrow precision-first vocabulary.
    if any(term in text for term in INCIDENT_VOCABULARY):
        return None
    kind: EventKind | None = None
    sensitivity = Sensitivity.none
    if any(term in text for term in MILESTONE_VOCABULARY):
        kind = EventKind.milestone
    elif any(term in text for term in AWARENESS_VOCABULARY):
        kind = EventKind.awareness
        sensitivity = (
            Sensitivity.death
            if any(term in text for term in DEATH_VOCABULARY)
            else Sensitivity.distress
        )
    if kind is None:
        return None
    event = WatchEvent(
        person_id=match.person_id,
        match_id=match.match_id,
        kind=kind,
        sensitivity=sensitivity,
        occurred_at=hit.published_at or hit.fetched_at or datetime.now(tz=UTC),
        summary=hit.title or hit.body_snippet,
        evidence={
            "source_url": hit.url,
            "source_date": (hit.published_at or hit.fetched_at or datetime.now(tz=UTC))
            .date()
            .isoformat(),
        },
    )
    if not persist:
        return event
    event_id = store.record(event)
    return event.model_copy(update={"event_id": event_id})


def ingest_hit(hit: RawHit, *, store: Any) -> list[WatchEvent]:
    if not store.record_raw_hit(hit):
        return []
    return [
        event
        for match in match_hit(hit, store=store)
        if (event := classify_and_route(hit, match, store=store)) is not None
    ]


def seed_for_r4(
    household: HouseholdId,
    *,
    store: Any,
    config: AppConfig | None = None,
    clock=lambda: datetime.now(tz=UTC),
) -> ResearchSeed:
    snapshot = store.snapshot(household)
    if not snapshot.people:
        raise ValueError(f"household {household} has no person for R4")
    primary = snapshot.people[0]
    rows = [
        row
        for row in read_anchor_index(store=store, config=config, clock=clock)[0]
        if row.person_id == primary.person_id and not row.stale
    ]
    employer = next(
        (row.value_normalized for row in rows if row.anchor_kind is AnchorKind.employer), None
    )
    municipality = next(
        (
            row.value_normalized
            for row in rows
            if row.anchor_kind in {AnchorKind.residence_geo, AnchorKind.office_geo}
        ),
        "",
    )
    return ResearchSeed(
        name=primary.full_name,
        spouse_name=snapshot.people[1].full_name if len(snapshot.people) > 1 else None,
        municipality=municipality,
        age_band=primary.age_band or "unknown",
        occupation_hint=employer,
        disambiguators=(),
    )


def run_sweep(
    rotation_slice: Sequence[HouseholdId] | str,
    *,
    store: Any,
    llm: Any,
    gates: Any,
    config: AppConfig,
    clock=lambda: datetime.now(tz=UTC),
) -> list[Any]:
    """Run R4 through the normal research review → mapper transaction path."""
    households = [
        HouseholdId(str(household))
        for household in (store.list_households() if rotation_slice == "all" else rotation_slice)
    ]
    module_name, attribute = config.watch.research_pass_entrypoint.split(":", 1)
    research_pass_cls = getattr(importlib.import_module(module_name), attribute)
    runs = []
    for household in households:
        now = clock()
        latest = (
            store.latest_run(household, CallSite.R4)
            if callable(getattr(store, "latest_run", None))
            else None
        )
        if (
            latest is not None
            and latest.completed_at is not None
            and latest.completed_at >= now - timedelta(days=config.watch.r4_ttl_days)
        ):
            ttl_window = latest.cache_key.rsplit("|", 1)[-1]
        else:
            ttl_window = f"r4-{now.date().isoformat()}"
        pass_ = research_pass_cls(
            household=household,
            store=store,
            llm=llm,
            gates=gates,
            config=config,
            call_site=CallSite.R4,
            clock=clock,
        )
        seed = seed_for_r4(household, store=store, config=config, clock=clock)
        runs.append(pass_.research(seed, CallSite.R4, ttl_window))
    return runs


def _effective_household_for_person(store: Any, person: PersonId) -> HouseholdId | None:
    """Resolve stale anchor owners through tombstones before any outbound watch action."""
    resolver = getattr(store, "effective_household_for_person", None)
    if callable(resolver):
        try:
            household = resolver(person)
        except Exception:
            return None
        return None if household is None else HouseholdId(str(household))
    # A store that cannot establish the owner of a stale anchor cannot safely surface it.
    return None


def route_quiet_prospects(
    *, store: Any, config: AppConfig, clock=lambda: datetime.now(tz=UTC)
) -> list[WatchEvent]:
    """Surface subscribed prospects with no recorded movement inside the quiet window."""
    now = clock()
    cutoff = now - timedelta(days=config.watch.quiet_days)
    subscribed = (
        store.subscribed_households()
        if callable(getattr(store, "subscribed_households", None))
        else []
    )
    person_households = {
        row.person_id: row.household_id
        for row in store.read_anchor_index()[0]
        if row.household_id is not None
    }
    existing = {
        person_households.get(event.person_id)
        for event in store.events_for_digest()
        if event.kind is EventKind.quiet_prospect
    }
    routed: list[WatchEvent] = []
    for household in subscribed:
        snapshot = store.snapshot(household)
        person = next((row for row in snapshot.people if row.kind.value == "prospect"), None)
        if person is None or household in existing:
            continue
        source_events = getattr(store, "outcome_events", [])
        movements = (
            source_events(household)
            if callable(source_events)
            else [event for event in source_events if event.household == household]
        )
        latest = max((event.observed_at for event in movements), default=None)
        # ASSUMPTION(Phase 4.5): before the CRM adapter lands, outcome_event is the only
        # authoritative movement clock. No event means no recorded movement, not a negative.
        if latest is not None and latest > cutoff:
            continue
        event = WatchEvent(
            person_id=person.person_id,
            kind=EventKind.quiet_prospect,
            occurred_at=now,
            summary=f"No recorded prospect movement for {config.watch.quiet_days} days",
            evidence={
                "source": "outcome_history",
                "last_movement": latest.isoformat() if latest is not None else "none recorded",
            },
        )
        event_id = store.record(event)
        routed.append(event.model_copy(update={"event_id": event_id}))
    return routed


def _household(store: Any, household: HouseholdId) -> Any:
    getter = getattr(store, "household", None)
    if callable(getter):
        return getter(household)
    return getattr(store, "households", {}).get(household)


__all__ = [
    "StaleAnchorIndex",
    "CLASSIFIER_VOCABULARY",
    "classify_and_route",
    "ingest_hit",
    "match_hit",
    "normalize",
    "read_anchor_index",
    "rebuild_anchor_index",
    "run_sweep",
    "route_quiet_prospects",
    "seed_for_r4",
]
