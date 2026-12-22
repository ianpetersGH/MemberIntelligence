"""Deterministic LLC/trust resolution over already-ingested route records."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from mip_contracts.address_join import address_join_key, is_address_join_key
from mip_contracts.address_join import normalize_address as _normalize_address
from mip_contracts.config import AppConfig, EntityResolutionConfig
from mip_contracts.domain import Fact, NewFact
from mip_contracts.entity_resolution import (
    DeedInstrument,
    Resolution,
    RouteEvidence,
)
from mip_contracts.enums import DateStatus, EntityTier, SourceKind
from mip_contracts.errors import ConfigError
from mip_contracts.ids import DeedId, HouseholdId, PersonId
from mip_contracts.ingest import TerritorialDeedRecord
from mip_contracts.research import EntityHypothesis
from mip_contracts.store import (
    EntityRouteEvidenceStore,
    FactReader,
    FactWriter,
    HouseholdReader,
    SnapshotReader,
    TerritorialDeedStore,
)

CONFIRMED_CORROBORATION_MINIMUM = 2
PROBABLE_NOTE_CATEGORY = "entity_resolution.note"

# Route order is config data, not control-flow order hidden in code. Exporting the default
# preserves the original public constant and gives tests/operators a single visible rail.
ROUTE_CHAIN: tuple[str, ...] = EntityResolutionConfig().route_chain
DETERMINISTIC_ROUTES: frozenset[str] = frozenset(ROUTE_CHAIN[:-1])
R3_ROUTE = ROUTE_CHAIN[-1]
SECTION_206_ROUTE = "section_206_publication"


@dataclass(frozen=True)
class CanonicalRoute:
    """One config-order route and the reader that owns its stored-data interpretation."""

    route: str
    reader: str
    source_kind: str


# ``ROUTE_TABLE`` is a compatibility view of the validated default config, never an
# independent registration constant.  A composed resolver uses its supplied config below.
ROUTE_TABLE: tuple[CanonicalRoute, ...] = tuple(
    CanonicalRoute(item.route, item.reader, item.source_kind)
    for item in EntityResolutionConfig().route_table
)
ROUTES_BY_NAME: dict[str, CanonicalRoute] = {item.route: item for item in ROUTE_TABLE}


class AddressDisposition(StrEnum):
    live = "live"
    dead_end = "dead_end"


def normalize_address(address: str) -> str:
    """Normalize only for classification and hashing; never return it from resolution."""
    return _normalize_address(address)


def address_hash(address: str) -> str:
    """The irreversible join key that replaces a resolved address (F9.6)."""
    return address_join_key(address) or ""


_NAME_PUNCTUATION = re.compile(r"[^\w\s]", flags=re.UNICODE)
_NAME_WHITESPACE = re.compile(r"\s+")
_TRAILING_ENTITY_SUFFIXES = frozenset({"llc", "inc", "corp", "co", "ltd", "lp", "llp"})


def tidy_name(name: str) -> str:
    """Casefold, drop punctuation, collapse spaces, and drop a trailing entity suffix."""
    if not name:
        return ""
    cleaned = _NAME_PUNCTUATION.sub(" ", name.casefold().replace(".", "")).strip()
    tokens = _NAME_WHITESPACE.split(cleaned) if cleaned else []
    while len(tokens) > 1 and tokens[-1] in _TRAILING_ENTITY_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def classify_address(
    address: str,
    *,
    label: str = "",
    config: EntityResolutionConfig | None = None,
) -> AddressDisposition:
    """Classify a raw route address, then let the caller discard the raw string."""
    settings = config or EntityResolutionConfig()
    haystack = f" {normalize_address(label)} {normalize_address(address)} "
    if " registered agent " in haystack or " c o " in haystack or " care of " in haystack:
        return AddressDisposition.dead_end
    if any(
        f" {normalize_address(pattern)} " in haystack
        for pattern in settings.registered_agent_patterns
    ):
        return AddressDisposition.dead_end
    if any(f" {normalize_address(pattern)} " in haystack for pattern in settings.law_firm_patterns):
        return AddressDisposition.dead_end
    return AddressDisposition.live


@dataclass(frozen=True)
class RouteLead:
    """One raw-address or already-hashed address route lead.

    The resolver does not persist ``address``: it classifies it, derives the join key, and
    drops the text; only :class:`RouteEvidence`, carrying the join key, leaves the
    evaluation. That is a join design, not a privacy rule (ADR-0029): the plaintext of a
    parcel's situs address is stored on the territorial deed row, and the route tables join
    on the key because it is what the DOS, parcel and deed sources agree on byte-for-byte.
    """

    route: str
    address: str | None = None
    address_digest: str | None = None
    label: str = ""
    observed_at: date | None = None
    #: Underlying public-record identity. Route names are *not* independence evidence:
    #: two paths reading one instrument count only once (Phase 5.2 / F3.8).
    source_kind: str = ""
    source_ref: str = ""

    def __post_init__(self) -> None:
        if (self.address is None) == (self.address_digest is None):
            raise ValueError("a route lead carries exactly one of address or address_digest")


def source_identity(lead: RouteLead, address_digest: str) -> tuple[str, str]:
    """The source-level key used by the corroboration tierer.

    Defaults preserve Phase 4 fixtures while making real route readers explicit. A
    digest-only lead with no metadata is treated as a route-local source, never as proof
    that two different route names independently saw the same public record.
    """
    return (lead.source_kind or lead.route, lead.source_ref or address_digest)


def independently_corroborates(
    existing: Iterable[tuple[str, str]], lead: RouteLead, address_digest: str
) -> bool:
    """Whether a candidate lead comes from a new ``source_kind + source_ref`` pair."""
    return source_identity(lead, address_digest) not in set(existing)


@runtime_checkable
class EntityRecordSource(Protocol):
    """Read-only seam over deed/parcel/registry rows owned by the store composition root."""

    # ASSUMPTION(Phase 4.3): the frozen Store protocol has no deed/parcel/registry route
    # reader and the Phase-2 connectors intentionally discarded raw addresses after
    # hashing. Keep this component behind a typed read seam until a canonical entity-route
    # table is specified; do not reach into connector internals or add an ad-hoc store
    # method. A composition may source these ephemeral leads from already-ingested raw
    # records, but only their digest can cross back out of the resolver.

    def leads(
        self,
        route: str,
        grantee_name: str,
        instrument: DeedInstrument,
        hypotheses: Sequence[EntityHypothesis] = (),
    ) -> Sequence[RouteLead]: ...

    def households_at(self, address_digest: str) -> Sequence[HouseholdId]: ...


@runtime_checkable
class HypothesisSource(Protocol):
    def hypothesize_entities(self, entity_name: str, deed_id: DeedId) -> list[EntityHypothesis]: ...


@runtime_checkable
class EntityRouteReader(
    FactReader,
    HouseholdReader,
    SnapshotReader,
    TerritorialDeedStore,
    EntityRouteEvidenceStore,
    Protocol,
):
    """Typed, read-only source surface for deterministic entity routes."""


class EmptyEntityRecordSource:
    """Explicit test collaborator; never selected by production composition."""

    def leads(
        self,
        route: str,
        grantee_name: str,
        instrument: DeedInstrument,
        hypotheses: Sequence[EntityHypothesis] = (),
    ) -> Sequence[RouteLead]:
        return ()

    def households_at(self, address_digest: str) -> Sequence[HouseholdId]:
        return ()


class StoreEntityRecordSource:
    """Entity routes derived from stored deed, parcel, and registry-fact rows.

    Canonical rows supply address hashes for parcel reverse joins. Registry facts provide
    DOS service-of-process leads, while raw vault payloads are opened only while evaluating
    RP-5217 and mortgage routes, then discarded; no raw address crosses this boundary.
    """

    def __init__(
        self,
        store: EntityRouteReader,
        *,
        config: EntityResolutionConfig | None = None,
        vault_reader: Callable[[str | Path], bytes] | None = None,
    ) -> None:
        if not isinstance(store, EntityRouteReader):
            raise ConfigError(
                "entity resolution requires a store with read_territorial_deeds, facts, "
                "snapshots, and household enumeration; refusing an inert route reader"
            )
        self._read = store.read_territorial_deeds
        self._store = store
        self._list_households = store.list_households
        self._facts_for = store.facts_for
        self._snapshot = store.snapshot
        self._route_evidence_for = store.route_evidence_for
        # The ingest-owned encrypted-vault reader crosses composition as a callable so
        # this package retains its contracts-only dependency boundary.
        self._vault_reader = vault_reader
        settings = config or EntityResolutionConfig()
        self._routes_by_name = {
            item.route: CanonicalRoute(item.route, item.reader, item.source_kind)
            for item in settings.route_table
        }

    def leads(
        self,
        route: str,
        grantee_name: str,
        instrument: DeedInstrument,
        hypotheses: Sequence[EntityHypothesis] = (),
    ) -> Sequence[RouteLead]:
        definition = self._routes_by_name.get(route)
        if definition is None:
            return ()
        row = self._deed(instrument.deed_id)
        if row is None:
            return ()
        reader = getattr(self, definition.reader)
        return tuple(reader(row, route, grantee_name, hypotheses))

    def households_at(self, address_digest: str) -> Sequence[HouseholdId]:
        if not is_address_join_key(address_digest):
            return ()
        households: list[HouseholdId] = []
        for row in self._rows():
            if row.grantee_kind != "person" or row.household_id is None:
                continue
            if address_digest in {row.property_address_hash, row.tax_mailing_address_hash}:
                households.append(row.household_id)
        for fact in self._facts():
            household = fact.household_id or self._household_for_person(fact.person_id)
            if household is not None and address_digest in _fact_address_digests(fact.body):
                households.append(household)
        return tuple(dict.fromkeys(households))

    def _rows(self) -> list[TerritorialDeedRecord]:
        return list(self._read())

    def _deed(self, deed_id: DeedId) -> TerritorialDeedRecord | None:
        return next((row for row in self._rows() if row.deed_id == deed_id), None)

    def _facts(self) -> list[Fact]:
        return [
            fact for household in self._list_households() for fact in self._facts_for(household)
        ]

    def _household_for_person(self, person_id: PersonId | None) -> HouseholdId | None:
        if person_id is None:
            return None
        for household in self._list_households():
            if any(person.person_id == person_id for person in self._snapshot(household).people):
                return household
        return None

    def _parcel_leads(
        self,
        row: TerritorialDeedRecord,
        route: str,
        _grantee_name: str,
        _hypotheses: Sequence[EntityHypothesis],
    ) -> Sequence[RouteLead]:
        if not row.tax_mailing_address_hash or not is_address_join_key(
            row.tax_mailing_address_hash
        ):
            return ()
        assessor_origin = row.source_id.startswith("nys_parcel") and bool(row.parcel_ref)
        return (
            RouteLead(
                route=route,
                address_digest=row.tax_mailing_address_hash,
                observed_at=row.recorded_on,
                source_kind="county_parcel" if assessor_origin else "county_deed",
                # A territorial parcel derived from a deed has the deed as its origin;
                # an independently maintained assessor row is intentionally independent.
                source_ref=(
                    f"parcel:{row.parcel_ref}" if assessor_origin else f"deed:{row.instrument_ref}"
                ),
            ),
        )

    def _dos_leads(
        self,
        _row: TerritorialDeedRecord,
        route: str,
        grantee_name: str,
        _hypotheses: Sequence[EntityHypothesis],
    ) -> Sequence[RouteLead]:
        return tuple(
            RouteLead(
                route=route,
                address_digest=evidence.address_join_key,
                label=evidence.disposition,
                observed_at=evidence.observed_at,
                source_kind=evidence.origin_kind,
                source_ref=evidence.origin_ref,
            )
            for evidence in self._route_evidence_for(grantee_name, route)
            if evidence.disposition == AddressDisposition.live.value
            and is_address_join_key(evidence.address_join_key)
        )

    def _inert_206_leads(
        self,
        _row: TerritorialDeedRecord,
        _route: str,
        _grantee_name: str,
        _hypotheses: Sequence[EntityHypothesis],
    ) -> Sequence[RouteLead]:
        # §206 is intentionally registered as data but needs a selected publication source.
        return ()

    def _vault_leads(
        self,
        row: TerritorialDeedRecord,
        route: str,
        grantee_name: str,
        _hypotheses: Sequence[EntityHypothesis],
    ) -> Sequence[RouteLead]:
        if row.vault_path.startswith("deleted://"):
            # Retention leaves an explicit provenance tombstone rather than a dangling
            # filesystem path. There is intentionally no raw route left to inspect.
            return ()
        if self._vault_reader is None:
            raise ConfigError(
                "entity resolution needs the composed encrypted vault reader for raw routes"
            )
        try:
            payload = json.loads(self._vault_reader(row.vault_path).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError):
            return ()

        # ASSUMPTION(Phase 4.3): the county-clerk raw feed shape is adapter-owned and not
        # frozen. Current payloads place instruments under `results`, identify them with
        # `instrument_id`/`document_id`, put RP-5217 data under `rp5217`, and mortgages
        # under `mortgage`/`mortgages`. These aliases are deliberately local to this
        # ephemeral reader; canonical contracts remain unchanged when a vendor shape moves.
        rows = payload.get("results", payload) if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            return ()
        raw = next(
            (
                item
                for item in rows
                if isinstance(item, dict)
                and str(item.get("instrument_id") or item.get("document_id") or "").strip()
                == row.instrument_ref
            ),
            None,
        )
        if raw is None:
            return ()
        if route == "rp_5217":
            rp = raw.get("rp5217")
            candidates: list[dict[str, Any]] = [rp] if isinstance(rp, dict) else []
            keys = ("buyer_address", "grantee_address", "mailing_address")
        else:
            mortgage = raw.get("mortgages", raw.get("mortgage"))
            if isinstance(mortgage, list):
                candidates = [item for item in mortgage if isinstance(item, dict)]
            elif isinstance(mortgage, dict):
                candidates = [mortgage]
            else:
                candidates = []
            keys = ("borrower_address", "mortgagor_address", "mailing_address")
        result: list[RouteLead] = []
        wanted = tidy_name(grantee_name)
        for candidate in candidates:
            parties = " ".join(
                str(candidate.get(key) or "")
                for key in ("buyer", "grantee", "borrower", "mortgagor", "name")
            )
            # An absent party label is tolerated because the surrounding instrument is
            # already deed-bound; a conflicting populated label is not.
            if parties.strip() and wanted not in tidy_name(parties):
                continue
            for key in keys:
                address = candidate.get(key)
                if isinstance(address, str) and normalize_address(address):
                    result.append(
                        RouteLead(
                            route=route,
                            address=address,
                            label=str(candidate.get("role") or ""),
                            observed_at=row.recorded_on,
                            source_kind=self._routes_by_name[route].source_kind,
                            source_ref=f"deed:{row.instrument_ref}",
                        )
                    )
        return result

    def _hypothesis_index_leads(
        self,
        _row: TerritorialDeedRecord,
        _route: str,
        grantee_name: str,
        hypotheses: Sequence[EntityHypothesis],
    ) -> Sequence[RouteLead]:
        """Search existing person/parcel rows; the R3 text chooses where to look only."""
        terms = _hypothesis_terms(hypotheses)
        if not terms:
            # ASSUMPTION(Phase 5.2): if R3 declines, sufficiently distinctive entity-name
            # tokens can still seed a deterministic index lookup. Generic LLC/trust words
            # are excluded, and this remains one parcel route, never R3 corroboration.
            terms = _entity_terms(grantee_name)
        if not terms:
            return ()
        leads: list[RouteLead] = []
        for candidate in self._rows():
            if candidate.grantee_kind != "person" or not _name_has_any(
                candidate.grantee_name, terms
            ):
                continue
            for digest in (candidate.tax_mailing_address_hash, candidate.property_address_hash):
                if digest:
                    leads.append(
                        RouteLead(
                            route="parcel_tax_mailing_address",
                            address_digest=digest,
                            observed_at=candidate.recorded_on,
                            source_kind="county_parcel",
                            source_ref=f"deed:{candidate.instrument_ref}",
                        )
                    )
        return tuple(leads)


def _first_text(body: object, *keys: str) -> str:
    if not isinstance(body, dict):
        return ""
    for key in keys:
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _fact_matches_entity(body: object, entity_name: str) -> bool:
    """Require an explicit entity field before a registry fact can enter the route."""
    expected = tidy_name(entity_name)
    if not expected:
        return False
    return expected in {
        tidy_name(_first_text(body, key))
        for key in ("entity_name", "entity", "registered_entity", "grantee_name", "owner_name")
    }


def _fact_address_digests(body: object) -> set[str]:
    if not isinstance(body, dict):
        return set()
    values = {
        _first_text(body, key)
        for key in (
            "service_of_process_address_hash",
            "service_address_hash",
            "property_address_hash",
            "tax_mailing_address_hash",
            "address_hash",
        )
    }
    return {value for value in values if value}


def _hypothesis_terms(hypotheses: Sequence[EntityHypothesis]) -> set[str]:
    return {
        token
        for hypothesis in hypotheses
        for token in tidy_name(hypothesis.hypothesized_link).split()
        if len(token) >= 3
    }


def _entity_terms(entity_name: str) -> set[str]:
    ignored = {"llc", "ltd", "inc", "corp", "trust", "holdings", "company", "the"}
    return {
        token
        for token in tidy_name(entity_name).split()
        if len(token) >= 4 and token not in ignored
    }


def _name_has_any(name: str, terms: set[str]) -> bool:
    return bool(set(tidy_name(name).split()) & terms)


@dataclass
class InMemoryEntityRecordSource:
    """Deterministic fixture/reference implementation of the read seam."""

    route_rows: Mapping[str, Sequence[RouteLead]] = field(default_factory=dict)
    address_households: Mapping[str, Sequence[HouseholdId]] = field(default_factory=dict)
    r3_rows: Sequence[RouteLead] = ()

    def leads(
        self,
        route: str,
        grantee_name: str,
        instrument: DeedInstrument,
        hypotheses: Sequence[EntityHypothesis] = (),
    ) -> Sequence[RouteLead]:
        if route == SECTION_206_ROUTE:
            # Registered-but-inert until a §206 publication source is composed.
            return ()
        if route == R3_ROUTE:
            if not hypotheses:
                return ()
            # ASSUMPTION(Phase 4.3): the storage schema for hypothesis-directed matching is
            # unspecified. This reference source treats configured R3 rows as results a
            # deterministic index search found after receiving at least one direction;
            # each row still names its real deterministic origin route.
            return tuple(self.r3_rows)
        return tuple(self.route_rows.get(route, ()))

    def households_at(self, address_digest: str) -> Sequence[HouseholdId]:
        return tuple(self.address_households.get(address_digest, ()))


class _NoHypotheses:
    def hypothesize_entities(self, entity_name: str, deed_id: DeedId) -> list[EntityHypothesis]:
        return []


@dataclass(frozen=True)
class _Corroboration:
    evidence: RouteEvidence
    source: tuple[str, str]


class EntityResolver:
    """Evaluate the frozen route chain, tier the result, and write only probable notes."""

    def __init__(
        self,
        *,
        source: EntityRecordSource,
        store: FactWriter,
        research: HypothesisSource,
        config: EntityResolutionConfig | None = None,
    ) -> None:
        self.source = source
        self.store = store
        self.research = research
        self.config = config or EntityResolutionConfig()
        self._validate_route_chain()

    def resolve(self, grantee_name: str, instrument: DeedInstrument) -> Resolution:
        return self._resolve(
            grantee_name,
            instrument,
            record_probable_note=True,
            use_hypotheses=True,
        )

    def inspect(self, grantee_name: str, instrument: DeedInstrument) -> Resolution:
        """Read-only deterministic evaluation for the operator report.

        The health/report surface must not invoke R3, network transports, or a model. It
        therefore evaluates the stored route table with R3 directions absent and never
        writes a probable-note fact while an operator merely inspects the system.
        """
        return self._resolve(
            grantee_name,
            instrument,
            record_probable_note=False,
            use_hypotheses=False,
        )

    def _resolve(
        self,
        grantee_name: str,
        instrument: DeedInstrument,
        *,
        record_probable_note: bool,
        use_hypotheses: bool,
    ) -> Resolution:
        by_household: dict[HouseholdId, dict[str, _Corroboration]] = defaultdict(dict)
        hypotheses: list[EntityHypothesis] = []

        for route in self.config.route_chain:
            if route == R3_ROUTE:
                hypotheses = (
                    list(self.research.hypothesize_entities(grantee_name, instrument.deed_id))
                    if use_hypotheses
                    else []
                )
            leads = self.source.leads(route, grantee_name, instrument, hypotheses)
            for lead in leads:
                # An R3 result can expose a deterministic row to inspect, but R3 itself is
                # never a corroboration. A row with no deterministic origin is dropped.
                evidence_route = lead.route
                if evidence_route not in DETERMINISTIC_ROUTES:
                    continue
                if route != R3_ROUTE and evidence_route != route:
                    continue
                if lead.address_digest is not None:
                    # The evidence is attributed only to `lead.route` (already checked
                    # above), never to the route that happened to discover the hash. Thus
                    # an R3-directed hash can contribute its named deterministic route at
                    # most once and can never make R3 itself a corroboration.
                    digest = lead.address_digest
                    if not is_address_join_key(digest):
                        # Pre-Phase-5 digests lack a normalization version.  Treating
                        # them as current would manufacture corroboration across unknown
                        # algorithms, so re-ingestion is required before they can route.
                        continue
                else:
                    assert lead.address is not None
                    if (
                        classify_address(lead.address, label=lead.label, config=self.config)
                        is not AddressDisposition.live
                    ):
                        continue
                    digest = address_hash(lead.address)
                households = tuple(dict.fromkeys(self.source.households_at(digest)))
                # Shared/ambiguous reverse-address matches are not identity evidence.
                if len(households) != 1:
                    continue
                household = households[0]
                evidence = by_household[household]
                if evidence_route in evidence or not independently_corroborates(
                    (item.source for item in evidence.values()), lead, digest
                ):
                    continue
                evidence[evidence_route] = _Corroboration(
                    evidence=RouteEvidence(
                        route=evidence_route,
                        detail=f"{evidence_route} reverse-address match",
                        address_hash=digest,
                        observed_at=lead.observed_at,
                    ),
                    source=source_identity(lead, digest),
                )

        confirmed = [
            (household, evidence)
            for household, evidence in by_household.items()
            if len(evidence) >= CONFIRMED_CORROBORATION_MINIMUM
        ]
        if len(confirmed) == 1:
            household, evidence = confirmed[0]
            return Resolution(
                tier=EntityTier.confirmed,
                household=household,
                corroborations=self._ordered(evidence),
            )
        if confirmed:
            # ASSUMPTION(Phase 4.3): two households independently reaching Confirmed is an
            # identity conflict, not two successes. The contract has no ambiguous tier, so
            # fail closed to unresolved and bind neither.
            return Resolution(tier=EntityTier.unresolved)

        probable = [
            (household, evidence) for household, evidence in by_household.items() if evidence
        ]
        if len(probable) != 1:
            # Competing single-route households are ambiguous and write nothing.
            return Resolution(tier=EntityTier.unresolved)
        household, evidence = probable[0]
        corroborations = self._ordered(evidence)
        if record_probable_note:
            self._write_probable_note(household, grantee_name, instrument, corroborations)
        return Resolution(
            tier=EntityTier.probable,
            corroborations=corroborations,
            note="One deterministic route matched; retained as a non-scoring research note.",
        )

    def _ordered(self, evidence: Mapping[str, _Corroboration]) -> list[RouteEvidence]:
        return [evidence[route].evidence for route in self.config.route_chain if route in evidence]

    def _write_probable_note(
        self,
        household: HouseholdId,
        grantee_name: str,
        instrument: DeedInstrument,
        corroborations: Sequence[RouteEvidence],
    ) -> None:
        # ASSUMPTION(Phase 4.3): the plan specifies a non-scoring research-note fact but no
        # SourceKind. It is deterministic public-record work, so use `enrichment` rather
        # than `llm_research`; R3 text never enters the body or provenance.
        self.store.append(
            NewFact(
                household_id=household,
                category=PROBABLE_NOTE_CATEGORY,
                body={
                    "note_kind": "entity_resolution_probable",
                    "scoring": False,
                    "entity_name": grantee_name,
                    "instrument_id": instrument.instrument_id,
                    "routes": [item.route for item in corroborations],
                },
                source_kind=SourceKind.enrichment,
                source_ref=instrument.instrument_id,
                confidence=0.5,
                source_date=instrument.recorded_on,
                date_status=(
                    DateStatus.dated if instrument.recorded_on is not None else DateStatus.undated
                ),
                created_by="entity_resolution",
            )
        )

    def _validate_route_chain(self) -> None:
        if (
            tuple(self.config.route_chain) != ROUTE_CHAIN
            or tuple(item.route for item in self.config.route_table) != ROUTE_CHAIN
        ):
            raise ValueError(
                "entity-resolution route order is frozen by Tech §3; configure exactly "
                f"{list(ROUTE_CHAIN)}"
            )


class StubEntityResolution:
    """Legacy contract-conformant stub retained for narrow component tests."""

    def resolve(self, grantee_name: str, instrument: DeedInstrument) -> Resolution:
        return Resolution(
            tier=EntityTier.unresolved,
            note="entity resolution has no composed route source; nothing was inferred",
        )


def build_resolver(
    *,
    store: FactWriter,
    config: AppConfig | EntityResolutionConfig,
    source: EntityRecordSource | None = None,
    research: HypothesisSource | None = None,
    vault_reader: Callable[[str | Path], bytes] | None = None,
) -> EntityResolver:
    """Composition factory; production never silently substitutes an empty route source."""
    settings = config.entity_resolution if isinstance(config, AppConfig) else config
    return EntityResolver(
        source=source or StoreEntityRecordSource(store, config=settings, vault_reader=vault_reader),
        store=store,
        research=research or _NoHypotheses(),
        config=settings,
    )


__all__ = [
    "CONFIRMED_CORROBORATION_MINIMUM",
    "CanonicalRoute",
    "DETERMINISTIC_ROUTES",
    "PROBABLE_NOTE_CATEGORY",
    "ROUTE_CHAIN",
    "ROUTE_TABLE",
    "R3_ROUTE",
    "SECTION_206_ROUTE",
    "AddressDisposition",
    "EmptyEntityRecordSource",
    "EntityRecordSource",
    "EntityRouteReader",
    "EntityResolver",
    "InMemoryEntityRecordSource",
    "HypothesisSource",
    "RouteLead",
    "StoreEntityRecordSource",
    "StubEntityResolution",
    "address_hash",
    "build_resolver",
    "classify_address",
    "independently_corroborates",
    "normalize_address",
    "source_identity",
    "tidy_name",
]
