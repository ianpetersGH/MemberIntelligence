"""The waterfall executor — what the planner intended, actually run (Architecture B.7).

Everything structural about this module is one of four rules.

**F3.7 — a transport failure degrades, it never halts and it never zeroes.** A connector
that raises takes down *its own fields on this pass* and nothing else: the fields are logged
``degraded``, they stay UNKNOWN, completeness is lower for it, and the walk continues to the
next connector. There is no branch anywhere below that turns an outage into a value.

**F3.1 — stop at the first confident hit.** A field leaves the open set the moment a hit at
or above the confidence threshold lands. Everything after that is a fallback chain for what
is still open, not a corroboration budget.

**Functional §4 / H6 — ABSENT has exactly one door, and it is a cited one.** A MISS
resolves ABSENT only when the answering connector declares ``completeness == "complete"``
*and* config agrees *and* the MISS names the query it ran. Config may downgrade a source's
declaration; it can never upgrade one. Every other MISS leaves the slot UNKNOWN, which
lowers completeness and says nothing about the person. Research cannot reach this code path
at all — it is not a Connector (Tech §3).

**An absence's provenance is the query URL plus the check date.** A negative has no
publication date and no document to link, which for a while meant the ABSENT fact carried
neither — and a dossier line with a date and no source is exactly what the render gate
refuses (both-or-neither, F7.10). The absence's source is the *question that was asked*,
and its date is the day it was asked; the connector supplies the URL (``Miss.checked_url``)
and this module stamps the date, sanitizes the URL (``provenance.sanitize_query_url`` — a
stored query URL never carries a credential) and writes both. Because it lives here rather
than in a connector, every declared-complete feed gets it: FEC, EDGAR, and the next one.
Confidence stays capped at :data:`ABSENT_CONFIDENCE`; the cap used to arrive by way of the
``undated`` rule and now has to be stated, because the fact is dated.

**Architecture C.2 — zero writes bypass the store's APIs.** Every fact goes through
``FactWriter.append`` and every slot through ``SlotResolver.resolve``, each with
``source_kind=enrichment`` and ``resolved_by=deterministic``. A connector never writes; it
returns values, and this module decides what — if anything — they mean.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from mip_contracts.config import AppConfig
from mip_contracts.connectors import (
    DEGRADABLE_ERRORS,
    EnrichmentReport,
    FieldLogEntry,
    FieldResult,
    Found,
    Miss,
)
from mip_contracts.domain import CanonicalRecord, HouseholdSnapshot, NewFact
from mip_contracts.entity_resolution import PersistedRouteEvidence
from mip_contracts.enums import (
    Completeness,
    DateStatus,
    FieldOutcome,
    ResolvedBy,
    SlotState,
    SourceKind,
)
from mip_contracts.ids import HouseholdId, Money
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec

from .cache import EnrichCache
from .planner import (
    CONFIDENT_HIT,
    FieldNeed,
    applicable_weight,
    open_needs,
    plan,
    walk,
)
from .provenance import sanitize_query_url
from .record import build_record
from .registry import RegisteredConnector, may_run

#: Ceiling on an ABSENT fact's confidence (F3.18's cap, restated).
#:
#: It was previously implicit: the fact was written ``undated``, and the store capped any
#: undated fact at 0.5. Now that an absence is dated — with the day it was checked — the cap
#: has to be a number in this module, or making the fact honest about its date would quietly
#: promote every negative in the system from 0.5 to 0.8.
ABSENT_CONFIDENCE = 0.5


def _now() -> datetime:
    return datetime.now(tz=UTC)


def declared_completeness(config: AppConfig, source_id: str, connector: Any) -> Completeness:
    """The effective completeness of a feed — **config-first, and downgrade-only**.

    The per-feed declaration in ``config.feed_completeness`` is what decides ABSENT vs
    UNKNOWN downstream (Phase 2 §3, H6's mechanism). It may disagree with the connector by
    declaring *less* completeness than the code does; it may never declare more. So an
    operator can retract a source's authority to establish absence with a config edit —
    the direction you want to be a config edit — while a connector that quietly upgraded
    itself past the operator's declaration would be manufacturing negative evidence.
    """
    code_side = Completeness(getattr(connector, "completeness", Completeness.unestablished))
    for feed in config.feed_completeness:
        if feed.source_id == source_id:
            if feed.completeness is Completeness.complete and code_side is Completeness.complete:
                return Completeness.complete
            return Completeness.unestablished
    # Undeclared in config: the connector's own constant stands, and the H6 rail below
    # still requires it to be "complete".
    return code_side


@dataclass
class EnrichmentPass:
    """One record's trip down the waterfall."""

    store: Any
    config: AppConfig
    registered: list[RegisteredConnector]
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY
    confident_hit: float = CONFIDENT_HIT
    now: datetime | None = None
    #: Set after :meth:`run` — the plan as it was before any spend, for audit/backtest.
    last_plan: list[Any] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.cache = EnrichCache(self.store, self.config.ttls, now=self.now)

    # -- the pass ------------------------------------------------------------------------

    def run(self, snapshot: HouseholdSnapshot) -> EnrichmentReport:
        household = snapshot.household_id
        report = EnrichmentReport(household_id=str(household))

        record, _excluded = build_record(snapshot)
        if record is None:
            report.field_log.append(
                FieldLogEntry(
                    field_name="*",
                    connector="-",
                    source_id="-",
                    outcome=FieldOutcome.skipped,
                    note="record construction returned no eligible record; no connector was called",
                )
            )
            return report

        needs = open_needs(snapshot, inventory=self.inventory)
        denominator = applicable_weight(snapshot, inventory=self.inventory)
        self.last_plan = plan(snapshot, registered=self.registered, inventory=self.inventory)
        report.calls = list(self.last_plan)

        open_fields = {need.slot_name for need in needs}
        resolved_weight = 0.0
        cost = Decimal(0)

        for item in walk(snapshot, self.registered, inventory=self.inventory):
            wanted = item.provides & open_fields
            self._log_already_satisfied(report, item, needs, open_fields)
            if not wanted:
                continue
            allowed, reason = may_run(item.connector)
            if not allowed:
                self._log_all(report, item, wanted, FieldOutcome.skipped, note=reason)
                continue

            cached, to_fetch = self._read_cache(household, item, wanted)
            results: dict[str, FieldResult] = dict(cached)
            for name in cached:
                report.cache_hits.append(name)

            if to_fetch:
                fetched, outage = self._fetch(item, record, to_fetch)
                if outage is not None:
                    # F3.7: the outage costs this connector its fields on this pass and
                    # nothing else. The walk continues; another provider may still answer.
                    self._log_all(
                        report,
                        item,
                        to_fetch,
                        FieldOutcome.degraded,
                        note=f"transport failure: {outage}",
                    )
                    for name in to_fetch:
                        if name not in report.degraded:
                            report.degraded.append(name)
                    continue
                cost += Decimal(str(item.connector.cost_per_call))
                self._persist_route_evidence(item.connector)
                for name, result in fetched.items():
                    self.cache.put(
                        household, name, item.source_id, item.connector.ttl_class, result
                    )
                results.update(fetched)

            for name in sorted(wanted):
                result = results.get(name)
                if result is None:
                    # A connector that skipped a requested field. Not an error, not a zero.
                    report.field_log.append(
                        self._entry(
                            item,
                            name,
                            FieldOutcome.unknown,
                            note="connector returned no answer for this field",
                        )
                    )
                    continue
                outcome, weight, note = self._apply(
                    household, item, name, result, needs, cached=name in cached, snapshot=snapshot
                )
                report.field_log.append(
                    self._entry(
                        item,
                        name,
                        outcome,
                        cached=name in cached,
                        result=result,
                        cost=Money(str(item.connector.cost_per_call))
                        if name not in cached
                        else Money(0),
                        note=note,
                    )
                )
                if outcome in {FieldOutcome.resolved, FieldOutcome.absent}:
                    open_fields.discard(name)
                    resolved_weight += weight
                    report.fields_resolved[name] = (
                        SlotState.CONFIRMED.value
                        if outcome is FieldOutcome.resolved
                        else SlotState.ABSENT.value
                    )

        report.cost = Money(cost)
        report.completeness_gain = (
            0.0 if denominator <= 0.0 else min(1.0, resolved_weight / denominator)
        )
        return report

    # -- steps ---------------------------------------------------------------------------

    def _read_cache(
        self, household: HouseholdId, item: RegisteredConnector, wanted: frozenset[str]
    ) -> tuple[dict[str, FieldResult], set[str]]:
        """Cache first, always. A field answered inside its TTL is never re-fetched (F3.2)."""
        cached: dict[str, FieldResult] = {}
        to_fetch: set[str] = set()
        for name in sorted(wanted):
            hit = self.cache.get(household, name, item.source_id, item.connector.ttl_class)
            if hit is None:
                to_fetch.add(name)
            else:
                cached[name] = hit
        return cached, to_fetch

    def _fetch(
        self, item: RegisteredConnector, record: CanonicalRecord, fields: set[str]
    ) -> tuple[dict[str, FieldResult], str | None]:
        """Call the connector; only the typed degradation set becomes UNKNOWN."""
        try:
            fetched = item.connector.fetch(record, set(fields))
        except DEGRADABLE_ERRORS as exc:
            self._record_degradation(source=item.source_id, error=exc)
            return {}, type(exc).__name__
        if not isinstance(fetched, dict):
            raise TypeError(f"connector returned {type(fetched).__name__}, not a dict of results")
        return {name: value for name, value in fetched.items() if name in fields}, None

    def _record_degradation(self, *, source: str, error: BaseException) -> None:
        self.store.record_health_event(
            component="enrichment",
            event_type="connector_degraded",
            source=source,
            error_type=type(error).__name__,
            at=self.now or _now(),
        )

    def _persist_route_evidence(self, connector: Any) -> None:
        """Drain DOS's sanitised keys into the durable entity-route inbox.

        The connector deliberately never receives a store.  Persisting immediately after
        its successful fetch makes the output survive connector/process lifetime while
        keeping raw addresses confined to the adapter.  Other connectors do not expose
        this narrow drain protocol and cannot write this table by accident.
        """
        drain = getattr(connector, "drain_join_keys", None)
        if not callable(drain):
            return
        rows = []
        for key in drain():
            if not (
                key.entity_name
                and key.address_hash
                and key.disposition
                and key.origin_kind
                and key.origin_ref
            ):
                continue
            rows.append(
                PersistedRouteEvidence(
                    entity_name=key.entity_name,
                    route="dos_service_of_process",
                    address_join_key=key.address_hash,
                    disposition=key.disposition,
                    observed_at=key.observed_at,
                    origin_kind=key.origin_kind,
                    origin_ref=key.origin_ref,
                )
            )
        if rows:
            self.store.record_route_evidence(rows)

    def _apply(
        self,
        household: HouseholdId,
        item: RegisteredConnector,
        name: str,
        result: FieldResult,
        needs: tuple[FieldNeed, ...],
        *,
        cached: bool,
        snapshot: HouseholdSnapshot | None = None,
    ) -> tuple[FieldOutcome, float, str]:
        """Turn one field result into store writes, or into nothing at all.

        Returns ``(outcome, weight, note)`` — the note is why a resolution did *not*
        happen, and it goes straight into the field log, because "this could have been an
        ABSENT and wasn't" is the single most important thing the audit can tell an
        operator about a declared-complete feed.
        """
        weight = next((n.value_weight for n in needs if n.slot_name == name), 0.0)

        if isinstance(result, Found):
            fact_id = self._write_fact(household, item, name, result, snapshot=snapshot)
            if result.confidence < self.confident_hit:
                # Evidence accrues, the slot stays open: a weak read does not stop the
                # waterfall, and it certainly does not resolve the slot (F3.1).
                return FieldOutcome.unknown, 0.0, ""
            if fact_id is None or not self._resolve(household, name, SlotState.CONFIRMED, fact_id):
                return FieldOutcome.unknown, 0.0, ""
            return FieldOutcome.resolved, weight, ""

        assert isinstance(result, Miss)
        completeness = declared_completeness(self.config, item.source_id, item.connector)
        if completeness is not Completeness.complete:
            # The only honest reading of a MISS from a source of unestablished coverage:
            # we do not know. It lowers C and says nothing about the person (FR8).
            return FieldOutcome.unknown, 0.0, ""

        checked_url = sanitize_query_url(result.checked_url)
        if checked_url is None:
            # An absence nobody can cite is not evidence of absence. The feed may well be
            # complete, but a negative that cannot name the query it rests on is exactly
            # the line the render gate refuses, and the honest state for it is UNKNOWN.
            return (
                FieldOutcome.unknown,
                0.0,
                "a MISS from a declared-complete source carried no citable query URL; "
                "an absence that cannot be cited stays UNKNOWN (Functional §4)",
            )

        fact_id = self._write_absence(household, item, name, result, checked_url, snapshot=snapshot)
        if fact_id is None or not self._resolve(household, name, SlotState.ABSENT, fact_id):
            return FieldOutcome.unknown, 0.0, ""
        return FieldOutcome.absent, weight, ""

    # -- writes (all of them through the store's own APIs) --------------------------------

    def _write_fact(
        self,
        household: HouseholdId,
        item: RegisteredConnector,
        name: str,
        found: Found,
        snapshot: HouseholdSnapshot | None = None,
    ) -> str | None:
        source_date = found.as_of.date() if found.as_of else None
        source_url = sanitize_query_url(found.source_url)
        joint_ids = (
            [str(p.person_id) for p in snapshot.people] if (snapshot and snapshot.people) else None
        )
        body: dict[str, Any] = {
            "value": found.value,
            "source": found.source,
            "as_of": found.as_of.isoformat() if found.as_of else None,
            "confidence": found.confidence,
            "connector": item.name,
        }
        if found.source_event_id:
            body["source_event_id"] = found.source_event_id
        if joint_ids:
            body["joint_instrument_person_ids"] = joint_ids
        return self._append(
            NewFact(
                household_id=household,
                person_id=None,
                category=name,
                body=body,
                source_kind=SourceKind.enrichment,
                source_ref=item.source_id,
                source_url=source_url,
                confidence=found.confidence,
                source_date=source_date,
                date_status=DateStatus.dated if source_date else DateStatus.undated,
                created_by=f"enrichment:{item.source_id}",
            )
        )

    def _write_absence(
        self,
        household: HouseholdId,
        item: RegisteredConnector,
        name: str,
        miss: Miss,
        checked_url: str,
        snapshot: HouseholdSnapshot | None = None,
    ) -> str | None:
        """Negative evidence carries provenance too — which source was checked, on what
        authority it is allowed to mean absence, **and when** (F4.6, H6).

        ``source_date`` is the check date, and that is not a violation of F3.18's
        source-date-governs rule but the one reading of it that applies to a negative: there
        is no publication to take a date from, so the fact that has a date is the check. It
        is written ``dated`` because it is dated — the alternative rendered as a line with a
        date and no source, which the render gate correctly refused.
        """
        checked_on = (self.now or _now()).date()
        joint_ids = (
            [str(p.person_id) for p in snapshot.people] if (snapshot and snapshot.people) else None
        )
        body: dict[str, Any] = {
            "state": SlotState.ABSENT.value,
            "checked_source": item.source_id,
            "checked_url": checked_url,
            "checked_on": checked_on.isoformat(),
            "completeness": Completeness.complete.value,
            # Functional §4: an ABSENT reads neutral-to-slightly-negative *only*
            # where presence was likely. The renderer needs to be told which.
            "presence_likely": bool(miss.presence_likely),
            "reason": miss.reason,
            "connector": item.name,
        }
        if joint_ids:
            body["joint_instrument_person_ids"] = joint_ids
        return self._append(
            NewFact(
                household_id=household,
                person_id=None,
                category=name,
                body=body,
                source_kind=SourceKind.enrichment,
                source_ref=item.source_id,
                source_url=checked_url,
                confidence=ABSENT_CONFIDENCE,
                source_date=checked_on,
                date_status=DateStatus.dated,
                created_by=f"enrichment:{item.source_id}",
            )
        )

    def _append(self, fact: NewFact) -> str | None:
        try:
            return self.store.append(fact)
        except DEGRADABLE_ERRORS as exc:
            self._record_degradation(source=fact.source_ref or fact.category, error=exc)
            return None

    def _resolve(self, household: HouseholdId, name: str, state: SlotState, fact_id: Any) -> bool:
        try:
            self.store.resolve(household, name, state, fact_id, ResolvedBy.deterministic)
        except DEGRADABLE_ERRORS as exc:
            self._record_degradation(source=name, error=exc)
            return False
        return True

    # -- logging -------------------------------------------------------------------------

    def _entry(
        self,
        item: RegisteredConnector,
        name: str,
        outcome: FieldOutcome,
        *,
        cached: bool = False,
        result: FieldResult | None = None,
        cost: Money = Money(0),
        note: str = "",
    ) -> FieldLogEntry:
        found = result if isinstance(result, Found) else None
        return FieldLogEntry(
            field_name=name,
            connector=item.name,
            source_id=item.source_id,
            outcome=outcome,
            cached=cached,
            confidence=found.confidence if found else None,
            as_of=found.as_of if found else None,
            cost=Money(0) if cached else cost,
            note=note,
        )

    def _log_all(
        self,
        report: EnrichmentReport,
        item: RegisteredConnector,
        fields: frozenset[str] | set[str],
        outcome: FieldOutcome,
        *,
        note: str = "",
    ) -> None:
        for name in sorted(fields):
            report.field_log.append(self._entry(item, name, outcome, note=note))

    def _log_already_satisfied(
        self,
        report: EnrichmentReport,
        item: RegisteredConnector,
        needs: tuple[FieldNeed, ...],
        open_fields: set[str],
    ) -> None:
        """The fallback chain that was *not* walked, recorded (F3.1).

        A connector skipped because a cheaper one already answered is the waterfall working,
        and the log is the only place that is visible after the fact.
        """
        needed = {need.slot_name for need in needs}
        for name in sorted(item.provides & needed - open_fields):
            report.field_log.append(
                self._entry(
                    item,
                    name,
                    FieldOutcome.skipped,
                    note="a cheaper connector already answered confidently (F3.1)",
                )
            )


__all__ = ["ABSENT_CONFIDENCE", "EnrichmentPass", "declared_completeness"]
