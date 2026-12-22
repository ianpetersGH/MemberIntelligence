"""NYS Department of State business-entity registry (Phase 2 step 2.6).

The state corporation register is the cheapest public answer to "does this person run
something?". Every active NY corporation, LLC and LP files a name, a filing date, a county,
a CEO (for corporations) and a service-of-process address; the file is free, dated, and
queryable by name through the NY Open Data SODA endpoint.

It is also, structurally, an address feed — and that is the interesting part of this
connector. Three of its five useful columns are addresses (DOS process, registered agent,
CEO), and every one of them is **classified and reduced to a join key** here. A registry
address is not a residence claim about the person — it is where an entity's papers are
served, very often a registered agent's office — so the value carries the role, and what
survives of the address is a salted-free SHA-256 digest carried on a
:class:`~mip_contracts.entity_resolution.RouteEvidence` row for the deterministic route
chain (Architecture §C.10: parcel tax-mailing → **DOS service of process** → RP-5217 →
mortgage instruments). That row (``entity_route_evidence``) is a join surface, not a
rendered one: entity resolution joins it on the digest against the parcel and deed
addresses, which travel in plaintext beside their own digests (ADR-0029).

Field → slot mapping
--------------------

===============================  ==================================================  ==========================
DOS column                       Treatment                                            Slot
===============================  ==================================================  ==========================
``current_entity_name``          entity the person is filed against                   ``exec_or_founder_role``
``entity_type``                  ownership form (DOMESTIC BUSINESS CORPORATION, …)    ``exec_or_founder_role``
``dos_id``                       registry id; provenance + join key                   ``exec_or_founder_role``
``chairman_name``                name match ⇒ role ``chief_executive_officer``        ``exec_or_founder_role``
``dos_process_name``             name match ⇒ role ``service_of_process_designee``    ``exec_or_founder_role``
``initial_dos_filing_date``      the source's own date — rides in ``value`` and       (provenance)
                                 sets the fact's ``as_of``
``county``, ``jurisdiction``     locality of record (a county is not an address)      ``exec_or_founder_role``
``dos_process_address_*``        **classified**, digest → route-chain join key        *(none)*
``registered_agent_address_*``   **classified**, digest → route-chain join key        *(none)*
``chairman_address_*``           **classified**, digest → route-chain join key        *(none)*
===============================  ==================================================  ==========================

A naming trap worth stating once, because it cost a live 400: on dataset ``n9v6-gdp6`` the
CEO columns are **named** ``chairman_*`` in the API and *labelled* "CEO Name", "CEO Address
1" … in the portal. Reading the human labels and querying ``ceo_name`` produces
``query.soql.no-such-column`` on every live call, which the transport correctly degrades to
:class:`ConnectorUnavailable` — i.e. the source silently never answers. The column group is
still called ``ceo`` internally, because that is what the data *is*; the wire names are the
dataset's and are pinned by :data:`SODA_COLUMNS` and its cassette.

Nothing here maps to ``capacity_band``. A person can incorporate an LLC for $200; the
registry evidences a *role*, not money, and inventing a capacity read from it would be
exactly the kind of inference the slot inventory exists to prevent.

Completeness is ``unestablished``, permanently. The file is complete for *New York*
entities, and a household with no NY filing may run three companies in Delaware — so a MISS
here is UNKNOWN and lowers completeness, never ABSENT (FR8, Functional §4). This connector
is not a door to negative evidence and must never be declared ``complete`` in config.

Confidence is a name-match statement, nothing more: an exact full-name match on
``ceo_name`` reads 0.75 (above the waterfall's confident-hit threshold), a match reached
only through ``dos_process_name`` reads 0.6 — evidence accrues, the slot stays open to a
better source, because a person named as an entity's process designee may be its lawyer's
client, its landlord, or its founder, and the registry does not say which.

Transport is a seam. The default is a lazily built stdlib HTTP call; every test drives a
cassette (recorded SODA JSON), so CI never touches the network.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from mip_contracts.address_join import address_join_key_from_parts
from mip_contracts.connectors import MISS, FieldResult, Found
from mip_contracts.domain import CanonicalRecord, Person
from mip_contracts.entity_resolution import RouteEvidence
from mip_contracts.enums import TTLClass
from mip_contracts.errors import ConnectorUnavailable

#: NY Open Data, "Active Corporations: Beginning 1800" (SODA v2.1).
DEFAULT_BASE_URL = "https://data.ny.gov"
DEFAULT_DATASET = "n9v6-gdp6"
#: A person with more than this many filings is a professional agent, not a founder; the
#: rows are still classified, they simply stop being read as a personal role.
MAX_ROWS = 25

#: The slot this connector resolves. One slot, from the frozen fifteen (Phase 2 §4).
SLOT = "exec_or_founder_role"

#: The dataset's own field name for the CEO name column. NY labels it "CEO Name" in the
#: portal and calls it ``chairman_name`` on the wire; the wire name is the only one SODA
#: accepts, and querying the label is a hard 400 on every call.
CEO_NAME_COLUMN = "chairman_name"
#: The name columns the query searches. Both are personal-name columns on the dataset.
QUERY_COLUMNS: tuple[str, ...] = (CEO_NAME_COLUMN, "dos_process_name")

CONFIDENCE_CEO = 0.75
CONFIDENCE_PROCESS_DESIGNEE = 0.6

_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "md", "esq", "phd", "dds"})
_WORD = re.compile(r"[a-z0-9]+")

#: Name markers of the commercial-agent industry. A hit means the address is a dead end for
#: the route chain — it is the agent's office, and a thousand unrelated entities share it
#: (Architecture C.10: "registered-agent/law-firm → dead end").
_COMMERCIAL_AGENT_MARKERS = (
    "c t corporation",
    "ct corporation",
    "corporation service company",
    "registered agent",
    "registered agents inc",
    "national registered agents",
    "cogency global",
    "incorp services",
    "legalinc",
    "urs agents",
    "vcorp",
    "northwest registered agent",
    "harvard business services",
    "business filings",
    "united states corporation agents",
)
_LAW_FIRM_MARKERS = (
    " llp",
    "attorney",
    "attorneys",
    "law office",
    "law offices",
    "law firm",
    " esq",
    "counsel",
    "pllc",
)


class AddressClass(StrEnum):
    """What kind of address a DOS row's address column is.

    The class says whether the *join key* derived from the address is a live lead or a
    dead end for entity resolution. The value carries the role, not the address: a
    registry address says where an entity is served, not where a person lives.
    """

    #: A commercial registered-agent service. Dead end: the address identifies the agent.
    commercial_agent = "commercial_agent"
    #: A law firm acting as agent or filer. Dead end for the same reason.
    law_firm = "law_firm"
    #: DOS service-of-process address that is the entity's own mailing address.
    service_of_process = "service_of_process"
    #: An individual's address of record. A live route-chain lead.
    individual_of_record = "individual_of_record"


#: Classes whose join key is a dead end for the route chain (Architecture C.10).
DEAD_END_CLASSES = frozenset({AddressClass.commercial_agent, AddressClass.law_firm})

#: The DOS columns that carry address material. Each group is reduced to one join key.
ADDRESS_COLUMNS: tuple[tuple[str, str], ...] = (
    ("dos_process", "dos_process_address_1"),
    ("dos_process", "dos_process_address_2"),
    ("dos_process", "dos_process_city"),
    ("dos_process", "dos_process_state"),
    ("dos_process", "dos_process_zip"),
    ("registered_agent", "registered_agent_address_1"),
    ("registered_agent", "registered_agent_address_2"),
    ("registered_agent", "registered_agent_city"),
    ("registered_agent", "registered_agent_state"),
    ("registered_agent", "registered_agent_zip"),
    ("ceo", "chairman_address_1"),
    ("ceo", "chairman_address_2"),
    ("ceo", "chairman_city"),
    ("ceo", "chairman_state"),
    ("ceo", "chairman_zip"),
)

#: Columns whose *values* may travel into a fact. Anything not on this list is dropped,
#: which makes the value shape a whitelist rather than a blacklist: a column NY adds next
#: year is left out by default rather than written into a role by accident.
RENDERABLE_COLUMNS: frozenset[str] = frozenset(
    {
        "dos_id",
        "current_entity_name",
        "entity_name",
        "entity_type",
        "initial_dos_filing_date",
        "county",
        "jurisdiction",
    }
)


@runtime_checkable
class DosTransport(Protocol):
    """The HTTP seam. A cassette is a transport; so is the live endpoint."""

    def __call__(self, url: str, params: Mapping[str, str]) -> Sequence[Mapping[str, Any]]: ...


def http_transport(
    url: str, params: Mapping[str, str], *, timeout_s: float = 20.0
) -> Sequence[Mapping[str, Any]]:
    """The live SODA call. Any failure is a transport failure (F3.7), never a finding."""
    from urllib.error import URLError
    from urllib.parse import urlencode
    from urllib.request import Request, urlopen

    request = Request(  # noqa: S310 - https URL built from config, not from user input
        f"{url}?{urlencode(dict(params))}",
        headers={"Accept": "application/json", "User-Agent": "membership-intelligence/0.1"},
    )
    try:
        with urlopen(request, timeout=timeout_s) as response:  # noqa: S310  # nosec B310
            payload = json.loads(response.read().decode("utf-8"))
    except (URLError, TimeoutError, ValueError, OSError) as exc:
        raise ConnectorUnavailable(f"nys_dos: {type(exc).__name__}: {exc}") from exc
    if not isinstance(payload, list):
        raise ConnectorUnavailable("nys_dos: SODA response was not a JSON array")
    return [row for row in payload if isinstance(row, dict)]


# --------------------------------------------------------------------------------------
# Names
# --------------------------------------------------------------------------------------


def soql_like_term(name: str) -> str:
    """A name, ready to sit between ``%`` wildcards inside a SoQL string literal.

    Two escapes, and they are different escapes: ``'`` doubles because the term rides in a
    single-quoted literal, and ``%``/``_`` are neutralised because they are ``like``
    wildcards — an unescaped one would turn a name search into a scan matching anything.
    """
    escaped = name.upper().replace("'", "''")
    return escaped.replace("%", "\\%").replace("_", "\\_")


def name_tokens(name: str) -> tuple[str, ...]:
    """Lowercased word tokens, suffixes and bare initials dropped.

    Bare initials are dropped rather than matched, for the reason PR #13 made concrete: an
    initial is not evidence of identity, and a registry match on one would attach a stranger's
    company to a household.
    """
    tokens = [token for token in _WORD.findall(name.lower()) if token not in _SUFFIXES]
    return tuple(token for token in tokens if len(token) > 1)


def names_match(person_name: str, row_name: str) -> bool:
    """Both real name tokens of the person appear in the row's name, and vice versa.

    Deliberately strict and deliberately dumb: the registry writes names as
    ``"SMITH JOHN"``, ``"JOHN SMITH"`` and ``"SMITH, JOHN A"`` interchangeably, so token
    containment beats any ordering rule — but a person with fewer than two usable tokens is
    never matched at all.
    """
    person = set(name_tokens(person_name))
    row = set(name_tokens(row_name))
    if len(person) < 2 or len(row) < 2:
        return False
    return person <= row or row <= person


def _candidate_names(person: Person) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for name in (person.full_name, *person.name_variants):
        if name and name.strip():
            seen.setdefault(name.strip(), None)
    return tuple(seen)


# --------------------------------------------------------------------------------------
# Addresses: classified and hashed into route-chain join keys
# --------------------------------------------------------------------------------------


def classify_address(
    *,
    column_group: str,
    agent_name: str,
    entity_name: str,
    address_parts: Sequence[str] = (),
) -> AddressClass:
    """Which kind of address this is (Architecture C.10's address classifier, source-side).

    It decides whether the join key derived from the address is a live route-chain lead or
    a dead end. The address text is read *here* — a ``c/o`` line naming a law firm is the
    commonest way a dead end disguises itself as an individual's address — and what
    travels on from this connector is the digest.
    """
    haystack = " ".join(
        [f" {agent_name.lower().strip()} ", *(part.lower() for part in address_parts)]
    )
    if any(marker in haystack for marker in _COMMERCIAL_AGENT_MARKERS):
        return AddressClass.commercial_agent
    if any(marker in haystack for marker in _LAW_FIRM_MARKERS):
        return AddressClass.law_firm
    if column_group == "dos_process" and names_match(agent_name or "", entity_name or ""):
        # The entity designating itself: a mailing address, not a person's residence.
        return AddressClass.service_of_process
    if column_group == "dos_process" and not agent_name.strip():
        return AddressClass.service_of_process
    return AddressClass.individual_of_record


def address_hash(parts: Sequence[str]) -> str:
    """A stable digest of a normalized address — the route chain's join key.

    The same digest the parcel and deed sources carry beside their plaintext addresses, so
    two rows that share an address join on it regardless of which source they came from.
    """
    return address_join_key_from_parts(parts) or ""


def _address_groups(row: Mapping[str, Any]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for group, column in ADDRESS_COLUMNS:
        value = row.get(column)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            groups.setdefault(group, []).append(text)
    return groups


_AGENT_NAME_COLUMN = {
    "dos_process": "dos_process_name",
    "registered_agent": "registered_agent_name",
    "ceo": CEO_NAME_COLUMN,
}


def join_keys_for_row(row: Mapping[str, Any]) -> list[RouteEvidence]:
    """Every address on a row, classified and reduced to a digest.

    ``RouteEvidence.detail`` carries the entity name and the address class and nothing else
    — the row is a join surface keyed on the digest, and the detail is a label for it.
    """
    entity = str(row.get("current_entity_name") or row.get("entity_name") or "").strip()
    origin_ref = str(row.get("dos_id") or entity).strip()
    filed = _parse_date(row.get("initial_dos_filing_date"))
    evidence: list[RouteEvidence] = []
    for group, parts in sorted(_address_groups(row).items()):
        agent_name = str(row.get(_AGENT_NAME_COLUMN.get(group, ""), "") or "").strip()
        address_class = classify_address(
            column_group=group,
            agent_name=agent_name,
            entity_name=entity,
            address_parts=parts,
        )
        evidence.append(
            RouteEvidence(
                route=f"nys_dos:{group}",
                detail=f"{entity or 'unnamed entity'} [{address_class.value}]"
                + (" dead_end" if address_class in DEAD_END_CLASSES else ""),
                address_hash=address_hash(parts),
                observed_at=filed.date() if filed else None,
                entity_name=entity or None,
                disposition=("dead_end" if address_class in DEAD_END_CLASSES else "live"),
                origin_kind="nys_dos",
                origin_ref=origin_ref or None,
            )
        )
    return evidence


def _parse_date(raw: Any) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip().replace("Z", "+00:00")
    for candidate in (text, text.split("T")[0]):
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return None


def renderable_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """The whitelist applied: only the columns that may travel into a fact body."""
    return {
        key: str(value).strip()
        for key, value in row.items()
        if key in RENDERABLE_COLUMNS and value is not None and str(value).strip()
    }


# --------------------------------------------------------------------------------------
# The connector
# --------------------------------------------------------------------------------------


class DosRegistryConnector:
    """NYS DOS business-entity registry → ``exec_or_founder_role`` (Phase 2 step 2.6)."""

    tier = "public"
    cost_per_call = 0.0
    license_confirmed = True
    #: A CONSTANT, and permanently ``unestablished``: no NY filing says nothing about
    #: Delaware, so this source may never resolve a slot ABSENT (FR8, Functional §4).
    completeness = "unestablished"
    source_id = "nys_dos"
    provides: tuple[str, ...] = (SLOT,)
    client_claims = {SLOT: "A state business record confirms an executive or founder role."}
    #: Business roles change on the scale of years, not weeks (F3.2).
    ttl_class = TTLClass.identity

    def __init__(
        self,
        transport: DosTransport | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        dataset: str = DEFAULT_DATASET,
        max_rows: int = MAX_ROWS,
    ) -> None:
        self._transport = transport
        self.base_url = base_url.rstrip("/")
        self.dataset = dataset
        self.max_rows = max_rows
        #: Classified address digests from the last pass — the route chain's inbox
        #: (Architecture C.10). Never written by this connector; drained by a caller.
        self.join_keys: list[RouteEvidence] = []

    # -- the seam ------------------------------------------------------------------------

    @property
    def url(self) -> str:
        return f"{self.base_url}/resource/{self.dataset}.json"

    def _call(self, name: str) -> Sequence[Mapping[str, Any]]:
        term = soql_like_term(name)
        params = {
            "$where": " OR ".join(f"upper({column}) like '%{term}%'" for column in QUERY_COLUMNS),
            "$limit": str(self.max_rows),
            "$order": "initial_dos_filing_date DESC",
        }
        transport = self._transport or http_transport
        rows = transport(self.url, params)
        if not isinstance(rows, (list, tuple)):
            raise ConnectorUnavailable("nys_dos: transport returned a non-sequence")
        return [row for row in rows if isinstance(row, Mapping)]

    # -- fetch ---------------------------------------------------------------------------

    def fetch(self, record: CanonicalRecord, fields: set[str]) -> dict[str, FieldResult]:
        """A ``Found`` or a ``Miss`` for every requested field this source provides.

        Only transport failures raise (:class:`ConnectorUnavailable`); "no NY entity names
        this person" is a MISS, which is a value (Tech §3).
        """
        wanted = {name for name in fields if name in self.provides}
        if not wanted:
            return {}

        self.join_keys = []
        roles: list[dict[str, Any]] = []
        best_confidence = 0.0
        latest: datetime | None = None
        seen_dos_ids: set[str] = set()

        for person in record.people:
            for name in _candidate_names(person):
                if len(name_tokens(name)) < 2:
                    # A bare name initial is not an identity claim (PR #13's rail).
                    continue
                for row in self._call(name):
                    # Every address on the row is classified and hashed, whether or not
                    # the row goes on to become a role — the discipline is not conditional.
                    self.join_keys.extend(join_keys_for_row(row))

                    role = self._role(row, person, name)
                    if role is None:
                        continue
                    dos_id = str(role.get("dos_id") or role.get("entity") or "")
                    if dos_id and dos_id in seen_dos_ids:
                        continue
                    seen_dos_ids.add(dos_id)
                    roles.append(role)
                    best_confidence = max(best_confidence, float(role["confidence"]))
                    filed = _parse_date(row.get("initial_dos_filing_date"))
                    if filed and (latest is None or filed > latest):
                        latest = filed

        if not roles:
            return dict.fromkeys(wanted, MISS)

        roles.sort(key=lambda item: (-float(item["confidence"]), str(item.get("entity", ""))))
        value = {
            "roles": roles,
            "registry": "NYS Department of State — active corporations and business entities",
            # The source's own publication date, inside the value: enrich_cache.as_of is the
            # cache stamp, not the filing date.
            "latest_filing_date": latest.date().isoformat() if latest else None,
            "addresses": "classified; carried as join keys",
        }
        found = Found(
            value=value,
            source=f"{self.source_id}:{self.dataset}",
            as_of=latest,
            confidence=best_confidence,
        )
        return dict.fromkeys(wanted, found)

    def _role(
        self, row: Mapping[str, Any], person: Person, queried_name: str
    ) -> dict[str, Any] | None:
        """One matched registry row, reduced to a role."""
        clean = renderable_row(row)
        entity = clean.get("current_entity_name") or clean.get("entity_name") or ""
        if not entity:
            return None

        ceo_name = str(row.get(CEO_NAME_COLUMN) or "")
        process_name = str(row.get("dos_process_name") or "")
        if names_match(queried_name, ceo_name):
            role, confidence = "chief_executive_officer", CONFIDENCE_CEO
        elif names_match(queried_name, process_name):
            role, confidence = "service_of_process_designee", CONFIDENCE_PROCESS_DESIGNEE
        else:
            # The SODA `like` matched a substring the token rule does not accept.
            return None

        return {
            "person_id": str(person.person_id),
            "role": role,
            "entity": entity,
            "entity_type": clean.get("entity_type", ""),
            "dos_id": clean.get("dos_id", ""),
            "county": clean.get("county", ""),
            "jurisdiction": clean.get("jurisdiction", ""),
            "filed_on": clean.get("initial_dos_filing_date", "")[:10],
            "confidence": confidence,
        }

    # -- the route chain's side channel ----------------------------------------------------

    def drain_join_keys(self) -> list[RouteEvidence]:
        """Hand over the classified digests and forget them.

        This is how an address leaves this connector: as the route chain's join key, for
        entity resolution (I6) to join against the parcel and deed sources.
        """
        keys, self.join_keys = self.join_keys, []
        return keys


__all__ = [
    "ADDRESS_COLUMNS",
    "CEO_NAME_COLUMN",
    "CONFIDENCE_CEO",
    "CONFIDENCE_PROCESS_DESIGNEE",
    "DEAD_END_CLASSES",
    "DEFAULT_BASE_URL",
    "DEFAULT_DATASET",
    "MAX_ROWS",
    "QUERY_COLUMNS",
    "RENDERABLE_COLUMNS",
    "SLOT",
    "AddressClass",
    "DosRegistryConnector",
    "DosTransport",
    "address_hash",
    "classify_address",
    "http_transport",
    "join_keys_for_row",
    "name_tokens",
    "names_match",
    "renderable_row",
    "soql_like_term",
]
