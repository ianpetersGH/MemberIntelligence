# ruff: noqa: F401, F403, F405, F811, PERF401
"""Research, enrichment, retention, and route-evidence repository."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, cast

from psycopg import sql
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from mip_contracts.bootstrap_research import (
    BootstrapAttemptOutcome,
    BootstrapBatchKind,
    BootstrapResearchAttempt,
    BootstrapResearchAttemptResult,
    BootstrapResearchBatch,
    BootstrapResearchBatchProfile,
)
from mip_contracts.enums import TaskKind
from mip_contracts.ids import HouseholdId, Money, PersonId, ProfileId, RenderId, RunId
from mip_contracts.llm import (
    CallLogEntry,
    ResearchSpendReport,
    RunSpend,
    SpendAttributionCause,
    TaskSpend,
    UnattributedSpend,
)
from mip_contracts.retention import (
    ArtifactClass,
    DisposalReason,
    EvidenceUnavailable,
    EvidenceUnavailableReason,
    RetentionBackfillReport,
    RetentionCandidates,
    RetentionDecision,
    RetentionPreview,
    RetentionSubjectKind,
    RetentionTombstone,
    VaultRetentionReference,
)

from ..migrations import RESEARCH_CALL_ATTRIBUTION_VERSION
from ._base import *  # noqa: F401,F403

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


class ResearchRepo(_PostgresBase):
    """Mechanical ResearchRepo mixin; state and transaction ownership remain on the facade."""

    def persist(self, run: ResearchRunRecord) -> RunId:
        """Every run, whatever its outcome — refusals and ambiguities are completeness
        information and prompt-tuning signal, not failures to discard (Tech §3)."""
        run = run.model_copy(
            update={
                "review_reasons": [
                    PersistedRejectReason.from_value(reason) for reason in run.review_reasons
                ]
            }
        )
        clash = self._fetchone(
            "SELECT run_id FROM research_run WHERE cache_key = %s AND run_id <> %s",
            (run.cache_key, run.run_id),
        )
        if clash is not None:
            raise CacheKeyConflict(
                f"cache_key {run.cache_key!r} already belongs to run {clash['run_id']!r}; "
                "look up before calling (F3.15)"
            )
        with self._write("research"):
            self._conn.execute(
                """
                INSERT INTO research_run (
                    run_id, household_id, deed_id, profile_id, person_id, call_site, prompt_version, model, gateway,
                    search_engine, identity_status, identity_anchors_used,
                    ambiguous_candidates, footprint_verdict, source_leads, outcome,
                    exhaustion_cause, searches_used,
                    tokens_in, tokens_out, truncation_axis, truncation_mode, cost,
                    claims_returned, claims_mapped,
                    review_state, review_reasons, run_kind, parent_run_id, narrative,
                    unknowns, contradictions, sources_checked_but_empty, refusal_reason,
                    started_at, completed_at, cache_key)
                VALUES (%s,%s,%s,%s,%s,%s::call_site,%s,%s,%s,%s,%s::identity_status,%s,%s,
                        %s::footprint_verdict,%s,%s::run_outcome,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                        %s::review_state,%s,%s::run_kind,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (run_id) DO UPDATE SET
                    identity_status = EXCLUDED.identity_status,
                    ambiguous_candidates = EXCLUDED.ambiguous_candidates,
                    footprint_verdict = EXCLUDED.footprint_verdict,
                    source_leads = EXCLUDED.source_leads,
                    outcome = EXCLUDED.outcome,
                    exhaustion_cause = EXCLUDED.exhaustion_cause,
                    searches_used = EXCLUDED.searches_used,
                    tokens_in = EXCLUDED.tokens_in,
                    tokens_out = EXCLUDED.tokens_out,
                    truncation_axis = EXCLUDED.truncation_axis,
                    truncation_mode = EXCLUDED.truncation_mode,
                    cost = EXCLUDED.cost,
                    claims_returned = EXCLUDED.claims_returned,
                    claims_mapped = EXCLUDED.claims_mapped,
                    review_state = EXCLUDED.review_state,
                    review_reasons = EXCLUDED.review_reasons,
                    narrative = EXCLUDED.narrative,
                    unknowns = EXCLUDED.unknowns,
                    contradictions = EXCLUDED.contradictions,
                    sources_checked_but_empty = EXCLUDED.sources_checked_but_empty,
                    refusal_reason = EXCLUDED.refusal_reason,
                    completed_at = EXCLUDED.completed_at,
                    cache_key = EXCLUDED.cache_key
                """,
                (
                    run.run_id,
                    run.household_id,
                    run.deed_id,
                    run.profile_id,
                    run.person_id,
                    run.call_site.value,
                    run.prompt_version,
                    run.model,
                    run.gateway,
                    run.search_engine,
                    run.identity_status.value if run.identity_status else None,
                    Jsonb(run.identity_anchors_used),
                    Jsonb(run.ambiguous_candidates),
                    run.footprint_verdict.value if run.footprint_verdict else None,
                    Jsonb([lead.model_dump() for lead in run.source_leads]),
                    run.outcome.value,
                    run.exhaustion_cause,
                    run.searches_used,
                    run.tokens_in,
                    run.tokens_out,
                    run.truncation_axis,
                    run.truncation_mode,
                    run.cost,
                    run.claims_returned,
                    run.claims_mapped,
                    run.review_state.value,
                    Jsonb(run.model_dump(mode="json")["review_reasons"]),
                    run.run_kind.value,
                    run.parent_run_id,
                    run.narrative,
                    Jsonb(run.unknowns),
                    Jsonb(run.contradictions),
                    Jsonb(run.sources_checked_but_empty),
                    run.refusal_reason,
                    run.started_at,
                    run.completed_at,
                    run.cache_key,
                ),
            )
            for claim in run.claims:
                self._persist_claim(claim)
            if run.evaluation_run_id is not None:
                self._conn.execute(
                    "UPDATE research_run SET evaluation_run_id=%s WHERE run_id=%s",
                    (run.evaluation_run_id, run.run_id),
                )
        return run.run_id

    def register_bootstrap_research_batch(
        self, batch: BootstrapResearchBatch
    ) -> BootstrapResearchBatch:
        with self._write("orchestrator"):
            existing = self._fetchone(
                "SELECT batch_checksum FROM bootstrap_research_batch WHERE batch_id=%s",
                (batch.batch_id,),
            )
            if existing is not None and existing["batch_checksum"] != batch.batch_checksum:
                raise ValueError("bootstrap batch ID is already bound to different content")
            if existing is None:
                for row in batch.profiles:
                    owner = self._fetchone(
                        """SELECT 1 AS hit FROM person_profile
                           WHERE profile_id=%s AND household_id=%s AND person_id=%s""",
                        (row.profile_id, row.household_id, row.person_id),
                    )
                    if owner is None:
                        raise ValueError(
                            "bootstrap batch profile is not live on the identity spine"
                        )
                    if batch.kind is BootstrapBatchKind.initial:
                        prior = self._fetchone(
                            """SELECT batch_id FROM bootstrap_research_batch_profile
                               WHERE profile_id=%s AND kind='initial'""",
                            (row.profile_id,),
                        )
                        if prior is not None:
                            raise ValueError(
                                "profile already belongs to an initial bootstrap research batch"
                            )
                self._conn.execute(
                    """INSERT INTO bootstrap_research_batch
                           (batch_id,batch_checksum,kind,source_manifest_checksum,
                            source_content_checksum,planned_by,decision_ref,profile_count)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        batch.batch_id,
                        batch.batch_checksum,
                        batch.kind.value,
                        batch.source_manifest_checksum,
                        batch.source_content_checksum,
                        batch.planned_by,
                        batch.decision_ref,
                        len(batch.profiles),
                    ),
                )
                for row in batch.profiles:
                    self._conn.execute(
                        """INSERT INTO bootstrap_research_batch_profile
                               (batch_id,ordinal,kind,household_id,person_id,profile_id,anchor_digest)
                           VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                        (
                            batch.batch_id,
                            row.ordinal,
                            batch.kind.value,
                            row.household_id,
                            row.person_id,
                            row.profile_id,
                            row.anchor_digest,
                        ),
                    )
        stored = self.bootstrap_research_batch(batch.batch_id)
        # The append-only ledger persists the durable batch identity (the ID and full
        # checksum), while the sealed JSON manifest remains the source for its extended
        # execution fields.  In particular, S8's rerun reason and generation are bound
        # into that checksum without changing the historic ledger schema.
        if stored is None or stored.batch_checksum != batch.batch_checksum:
            raise ValueError("stored bootstrap batch does not match its immutable manifest")
        return batch

    def bootstrap_research_batch(self, batch_id: str) -> BootstrapResearchBatch | None:
        header = self._fetchone(
            "SELECT * FROM bootstrap_research_batch WHERE batch_id=%s", (batch_id,)
        )
        if header is None:
            return None
        rows = self._fetchall(
            """SELECT ordinal,household_id,person_id,profile_id,anchor_digest
               FROM bootstrap_research_batch_profile WHERE batch_id=%s ORDER BY ordinal""",
            (batch_id,),
        )
        if len(rows) != header["profile_count"]:
            raise ValueError("bootstrap batch profile count is corrupt")
        return BootstrapResearchBatch(
            batch_id=header["batch_id"],
            batch_checksum=header["batch_checksum"],
            kind=header["kind"],
            source_manifest_checksum=header["source_manifest_checksum"],
            source_content_checksum=header["source_content_checksum"],
            planned_by=header["planned_by"],
            decision_ref=header["decision_ref"],
            profiles=tuple(BootstrapResearchBatchProfile(**row) for row in rows),
        )

    def start_bootstrap_research_attempt(
        self,
        batch_id: str,
        profile_id: ProfileId,
        *,
        started_at: datetime,
        retry_failed: bool = False,
    ) -> BootstrapResearchAttempt:
        if started_at.tzinfo is None or started_at.utcoffset() is None:
            raise ValueError("bootstrap research attempt time must be timezone-aware")
        with self._write("orchestrator"):
            # The batch membership row is immutable and the operator role deliberately has no
            # UPDATE grant, so it cannot be used as a FOR UPDATE mutex.  Serialize attempt
            # creation with a transaction-scoped advisory lock instead.
            self._conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (batch_id, str(profile_id)),
            )
            member = self._fetchone(
                """SELECT 1 AS hit FROM bootstrap_research_batch_profile
                   WHERE batch_id=%s AND profile_id=%s""",
                (batch_id, profile_id),
            )
            if member is None:
                raise ValueError("profile is not a member of the bootstrap research batch")
            latest = self._fetchone(
                """SELECT attempt.attempt_id,attempt.attempt_number,attempt.started_at,
                          result.outcome
                     FROM bootstrap_research_attempt AS attempt
                     LEFT JOIN bootstrap_research_attempt_result AS result USING (attempt_id)
                    WHERE attempt.batch_id=%s AND attempt.profile_id=%s
                    ORDER BY attempt.attempt_number DESC LIMIT 1""",
                (batch_id, profile_id),
            )
            if latest is not None and (
                latest["outcome"] is None
                or latest["outcome"] != BootstrapAttemptOutcome.failed.value
                or not retry_failed
            ):
                attempt_id = latest["attempt_id"]
            else:
                attempt_number = 1 if latest is None else latest["attempt_number"] + 1
                digest = hashlib.sha256(
                    f"{batch_id}|{profile_id}|{attempt_number}".encode()
                ).hexdigest()[:24]
                attempt_id = f"bootstrap-attempt-{digest}"
                self._conn.execute(
                    """INSERT INTO bootstrap_research_attempt
                           (attempt_id,batch_id,profile_id,attempt_number,started_at)
                       VALUES (%s,%s,%s,%s,%s)""",
                    (attempt_id, batch_id, profile_id, attempt_number, started_at),
                )
        return self._bootstrap_research_attempt(attempt_id)

    def complete_bootstrap_research_attempt(
        self, attempt_id: str, result: BootstrapResearchAttemptResult
    ) -> BootstrapResearchAttempt:
        with self._write("orchestrator"):
            # Attempt headers are append-only, so the operator role cannot lock them FOR UPDATE.
            # Use the same transaction-scoped mutex as attempt creation to keep completion
            # idempotent under concurrent replays without broadening table privileges.
            self._conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (attempt_id,))
            attempt = self._fetchone(
                "SELECT attempt_id FROM bootstrap_research_attempt WHERE attempt_id=%s",
                (attempt_id,),
            )
            if attempt is None:
                raise ValueError("unknown bootstrap research attempt")
            existing = self._fetchone(
                "SELECT 1 AS hit FROM bootstrap_research_attempt_result WHERE attempt_id=%s",
                (attempt_id,),
            )
            if existing is None:
                self._conn.execute(
                    """INSERT INTO bootstrap_research_attempt_result
                           (attempt_id,outcome,identity_status,r1_run_id,r2_run_id,r1_cached,
                            r2_cached,marginal_spend,review_state,review_reasons,failure_type,
                            completed_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        attempt_id,
                        result.outcome.value,
                        result.identity_status.value if result.identity_status else None,
                        result.r1_run_id,
                        result.r2_run_id,
                        result.r1_cached,
                        result.r2_cached,
                        result.marginal_spend,
                        result.review_state.value if result.review_state else None,
                        Jsonb(list(result.review_reasons)),
                        result.failure_type,
                        result.completed_at,
                    ),
                )
            elif self._bootstrap_research_attempt(attempt_id).result != result:
                raise ValueError("bootstrap research attempt already has a different result")
        return self._bootstrap_research_attempt(attempt_id)

    def _bootstrap_research_attempt(self, attempt_id: str) -> BootstrapResearchAttempt:
        row = self._fetchone(
            """SELECT attempt.*,result.outcome,result.identity_status,result.r1_run_id,
                      result.r2_run_id,result.r1_cached,result.r2_cached,result.marginal_spend,
                      result.review_state,result.review_reasons,result.failure_type,
                      result.completed_at
                 FROM bootstrap_research_attempt AS attempt
                 LEFT JOIN bootstrap_research_attempt_result AS result USING (attempt_id)
                WHERE attempt.attempt_id=%s""",
            (attempt_id,),
        )
        if row is None:
            raise ValueError("unknown bootstrap research attempt")
        result = None
        if row["outcome"] is not None:
            result = BootstrapResearchAttemptResult(
                outcome=row["outcome"],
                identity_status=row["identity_status"],
                r1_run_id=RunId(row["r1_run_id"]) if row["r1_run_id"] else None,
                r2_run_id=RunId(row["r2_run_id"]) if row["r2_run_id"] else None,
                r1_cached=row["r1_cached"],
                r2_cached=row["r2_cached"],
                marginal_spend=Money(row["marginal_spend"]),
                review_state=row["review_state"],
                review_reasons=tuple(row["review_reasons"]),
                failure_type=row["failure_type"],
                completed_at=row["completed_at"],
            )
        return BootstrapResearchAttempt(
            attempt_id=row["attempt_id"],
            batch_id=row["batch_id"],
            profile_id=ProfileId(row["profile_id"]),
            attempt_number=row["attempt_number"],
            started_at=row["started_at"],
            result=result,
        )

    def bootstrap_research_attempts(self, batch_id: str) -> tuple[BootstrapResearchAttempt, ...]:
        rows = self._fetchall(
            """SELECT attempt_id FROM bootstrap_research_attempt
               WHERE batch_id=%s ORDER BY profile_id,attempt_number""",
            (batch_id,),
        )
        return tuple(self._bootstrap_research_attempt(row["attempt_id"]) for row in rows)

    def bootstrap_research_spend(self, *, since: datetime) -> dict[HouseholdId, Money]:
        if since.tzinfo is None or since.utcoffset() is None:
            raise ValueError("bootstrap research spend lower bound must be timezone-aware")
        rows = self._fetchall(
            """SELECT member.household_id,sum(result.marginal_spend) AS spend
                 FROM bootstrap_research_attempt_result AS result
                 JOIN bootstrap_research_attempt AS attempt USING (attempt_id)
                 JOIN bootstrap_research_batch_profile AS member
                   ON member.batch_id=attempt.batch_id AND member.profile_id=attempt.profile_id
                WHERE result.completed_at >= %s
                GROUP BY member.household_id""",
            (since,),
        )
        return {HouseholdId(row["household_id"]): Money(row["spend"]) for row in rows}

    @contextmanager
    def lock_bootstrap_batch(self, batch_id: str) -> Iterator[None]:
        self._conn.execute(
            "SELECT pg_catalog.pg_advisory_lock(pg_catalog.hashtextextended('mip:bootstrap-batch:'||%s, 0))",
            (batch_id,),
        )
        try:
            yield
        finally:
            self._conn.execute(
                "SELECT pg_catalog.pg_advisory_unlock(pg_catalog.hashtextextended('mip:bootstrap-batch:'||%s, 0))",
                (batch_id,),
            )

    def in_flight_bootstrap_research_attempt(self, profile_id: ProfileId) -> bool:
        row = self._fetchone(
            """SELECT 1 AS hit
                 FROM bootstrap_research_attempt a
                 LEFT JOIN bootstrap_research_attempt_result r USING (attempt_id)
                WHERE a.profile_id = %s AND r.attempt_id IS NULL
                LIMIT 1""",
            (str(profile_id),),
        )
        return row is not None

    def lookup(self, cache_key: str) -> ResearchRunRecord | None:
        """F3.15 — called before any model call."""
        row = self._fetchone("SELECT * FROM research_run WHERE cache_key = %s", (cache_key,))
        return None if row is None else self._run_from_row(row)

    def reserve_panel_slot(self, week_key: str, max_count: int) -> bool:
        """Atomically claim one process-safe weekly panel allowance.

        ASSUMPTION(Phase 4.4): the existing namespaced ``dial`` row is the smallest
        durable counter available without adding a panel-only table. Phase 4.6 owns the
        human tuning dials; the ``panel_week:`` namespace cannot collide with them.
        """
        if max_count < 1:
            return False
        key = f"panel_week:{week_key}"
        with self._write("research:panel-counter"):
            self._conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))
            row = self._fetchone("SELECT value FROM dial WHERE dial = %s", (key,))
            used = int(row["value"]) if row is not None else 0
            if used >= max_count:
                return False
            self._conn.execute(
                """
                INSERT INTO dial (dial, value, flag, reason)
                VALUES (%s, %s, NULL, 'research panel weekly counter (Phase 4.4)')
                ON CONFLICT (dial) DO UPDATE
                    SET value = EXCLUDED.value, flag = NULL, reason = EXCLUDED.reason,
                        set_at = now()
                """,
                (key, float(used + 1)),
            )
        return True

    def latest_run(self, household: HouseholdId, call_site: CallSite) -> ResearchRunRecord | None:
        """The household's most recent run at a call site (Architecture B.7).

        This is how the enrichment planner learns R1's verdict: a store read, as data.
        ``None`` means "no such run has been made", never "no footprint" — a gap in
        coverage is not a statement about the person (FR8).
        """
        row = self._fetchone(
            """
            SELECT * FROM research_run
            WHERE household_id = %s AND call_site = %s::call_site
            ORDER BY completed_at DESC NULLS LAST, started_at DESC NULLS LAST, run_id DESC
            LIMIT 1
            """,
            (household, call_site.value),
        )
        return None if row is None else self._run_from_row(row)

    def latest_profile_run(
        self, profile_id: ProfileId, call_site: CallSite
    ) -> ResearchRunRecord | None:
        """Read one named adult's own run, never the household's last arbitrary run."""

        row = self._fetchone(
            """
            SELECT * FROM research_run
            WHERE profile_id = %s AND call_site = %s::call_site
            ORDER BY completed_at DESC NULLS LAST, started_at DESC NULLS LAST, run_id DESC
            LIMIT 1
            """,
            (profile_id, call_site.value),
        )
        return None if row is None else self._run_from_row(row)

    def get_run(self, run_id: RunId) -> ResearchRunRecord | None:
        row = self._fetchone("SELECT * FROM research_run WHERE run_id = %s", (run_id,))
        return None if row is None else self._run_from_row(row)

    def research_runs_for_household(self, household: HouseholdId) -> tuple[ResearchRunRecord, ...]:
        """Return complete household history, including runs with no mapped output."""
        rows = self._fetchall(
            "SELECT * FROM research_run WHERE household_id = %s ORDER BY run_id",
            (household,),
        )
        return tuple(self._run_from_row(row) for row in rows)

    def get_claim(self, claim_id: str) -> ResearchClaim | None:
        row = self._fetchone("SELECT run_id FROM research_claim WHERE claim_id = %s", (claim_id,))
        if row is None:
            return None
        run = self.get_run(RunId(row["run_id"]))
        return (
            next((claim for claim in run.claims if claim.claim_id == claim_id), None)
            if run
            else None
        )

    def write_enrich_cache(self, row: EnrichCacheRow) -> None:
        """Upsert on the table's primary key ``(household_id, field_name, source)``.

        A MISS caches exactly like a hit: "this source has nothing on them" is the answer
        that stops the waterfall buying the same nothing twice (Core logic 2). ``as_of`` is
        the cache stamp the TTL is measured from, not the source's publication date — that
        rides inside ``value`` with the rest of the provenance quartet.
        """
        with self._write("enrichment"):
            self._conn.execute(
                """
                INSERT INTO enrich_cache (household_id, field_name, source, value, as_of, ttl_class)
                VALUES (%s, %s, %s, %s, %s, %s::ttl_class)
                ON CONFLICT (household_id, field_name, source) DO UPDATE
                    SET value = EXCLUDED.value,
                        as_of = EXCLUDED.as_of,
                        ttl_class = EXCLUDED.ttl_class
                """,
                (
                    row.household_id,
                    row.field_name,
                    row.source,
                    Jsonb(row.value) if row.value is not None else None,
                    row.as_of,
                    row.ttl_class.value,
                ),
            )

    def read_enrich_cache(
        self, household: HouseholdId, field_name: str, source: str
    ) -> EnrichCacheRow | None:
        """The row, whatever its age. Freshness is the caller's judgement: the TTL days are
        config (``AppConfig.ttls``) and a store that expired rows itself would bury a config
        value in the database (F3.2)."""
        row = self._fetchone(
            "SELECT * FROM enrich_cache WHERE household_id = %s AND field_name = %s "
            "AND source = %s",
            (household, field_name, source),
        )
        if row is None:
            return None
        return EnrichCacheRow(
            household_id=HouseholdId(row["household_id"]),
            field_name=row["field_name"],
            source=row["source"],
            value=row["value"],
            as_of=row["as_of"],
            ttl_class=TTLClass(row["ttl_class"]),
        )

    def record_health_event(
        self,
        *,
        component: str,
        event_type: str,
        source: str,
        error_type: str,
        at: datetime,
    ) -> None:
        """Write a redacted degradation marker to the existing audit surface."""
        del at
        with self._write(component):
            self._conn.execute(
                "INSERT INTO audit (actor, action, object_kind, object_id) VALUES (%s,%s,%s,%s)",
                (component, f"{event_type}:{error_type}", f"{component}_health", source),
            )

    def write_territorial_deed(self, record: TerritorialDeedRecord) -> DeedId:
        """Upsert a sanitised area-pull row by stable instrument identity."""
        with self._write("ingest"):
            self._lock_vault_provenance(record.vault_path)
            existing = self._fetchone(
                "SELECT vault_deleted_at FROM territorial_deed WHERE deed_id = %s",
                (record.deed_id,),
            )
            canonical_path = str(Path(record.vault_path).resolve())
            if existing is None or existing["vault_deleted_at"] is None:
                tombstone = self._fetchone(
                    "SELECT 1 FROM vault_retention_tombstone WHERE vault_path = %s",
                    (canonical_path,),
                )
                if tombstone is not None:
                    if not Path(record.vault_path).is_file():
                        raise RuntimeError(
                            "vault artifact was retention-tombstoned; land a fresh artifact before ingest"
                        )
                    self._conn.execute(
                        "DELETE FROM vault_retention_tombstone WHERE vault_path = %s",
                        (canonical_path,),
                    )
            self._conn.execute(
                """
                INSERT INTO territorial_deed (
                    deed_id, source_id, instrument_ref, grantee_name, grantee_kind,
                    household_id, person_id, fact_ref, consideration_band,
                    municipality, recorded_on, parcel_ref,
                    property_address, tax_mailing_address,
                    property_address_hash, tax_mailing_address_hash, vault_path, ingested_at
                ) VALUES (
                    %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
                )
                ON CONFLICT (deed_id) DO UPDATE SET
                    grantee_name = EXCLUDED.grantee_name,
                    grantee_kind = EXCLUDED.grantee_kind,
                    household_id = EXCLUDED.household_id,
                    person_id = EXCLUDED.person_id,
                    fact_ref = EXCLUDED.fact_ref,
                    consideration_band = EXCLUDED.consideration_band,
                    municipality = EXCLUDED.municipality,
                    recorded_on = EXCLUDED.recorded_on,
                    parcel_ref = EXCLUDED.parcel_ref,
                    -- A re-ingest that carries no address (an older parser, a source row
                    -- that lost its street line) keeps the address already on file rather
                    -- than blanking it; a backfill is idempotent for the same reason.
                    property_address = COALESCE(EXCLUDED.property_address, territorial_deed.property_address),
                    tax_mailing_address = COALESCE(EXCLUDED.tax_mailing_address, territorial_deed.tax_mailing_address),
                    property_address_hash = EXCLUDED.property_address_hash,
                    tax_mailing_address_hash = EXCLUDED.tax_mailing_address_hash,
                    -- A re-ingest must not resurrect an artifact retention deliberately
                    -- tombstoned. The provenance row remains a tombstone until an
                    -- operator performs an explicit restoration procedure.
                    vault_path = CASE
                        WHEN territorial_deed.vault_deleted_at IS NULL THEN EXCLUDED.vault_path
                        ELSE territorial_deed.vault_path
                    END,
                    ingested_at = EXCLUDED.ingested_at
                """,
                (
                    record.deed_id,
                    record.source_id,
                    record.instrument_ref,
                    record.grantee_name,
                    record.grantee_kind,
                    record.household_id,
                    record.person_id,
                    record.fact_ref,
                    record.consideration_band,
                    record.municipality,
                    record.recorded_on,
                    record.parcel_ref,
                    record.property_address,
                    record.tax_mailing_address,
                    record.property_address_hash,
                    record.tax_mailing_address_hash,
                    record.vault_path,
                    record.ingested_at,
                ),
            )
        return record.deed_id

    def read_territorial_deeds(self, since: datetime | None = None) -> list[TerritorialDeedRecord]:
        if since is None:
            rows = self._fetchall("SELECT * FROM territorial_deed ORDER BY recorded_on, deed_id")
        else:
            rows = self._fetchall(
                "SELECT * FROM territorial_deed WHERE ingested_at >= %s "
                "ORDER BY recorded_on, deed_id",
                (since,),
            )
        return [
            TerritorialDeedRecord(
                deed_id=DeedId(row["deed_id"]),
                source_id=row["source_id"],
                instrument_ref=row["instrument_ref"],
                grantee_name=row["grantee_name"],
                grantee_kind=row["grantee_kind"],
                household_id=(HouseholdId(row["household_id"]) if row["household_id"] else None),
                person_id=PersonId(row["person_id"]) if row["person_id"] else None,
                fact_ref=FactId(row["fact_ref"]) if row["fact_ref"] else None,
                consideration_band=row["consideration_band"],
                municipality=row["municipality"],
                recorded_on=row["recorded_on"],
                parcel_ref=row["parcel_ref"],
                property_address=row["property_address"],
                tax_mailing_address=row["tax_mailing_address"],
                property_address_hash=row["property_address_hash"],
                tax_mailing_address_hash=row["tax_mailing_address_hash"],
                vault_path=row["vault_path"],
                ingested_at=row["ingested_at"],
            )
            for row in rows
        ]

    def update_household_geo(
        self, household: HouseholdId, *, municipality: str, geo_anchors: dict[str, object]
    ) -> None:
        with self._write("ingest"):
            self._conn.execute(
                "UPDATE household SET municipality = %s, "
                "geo_anchors = geo_anchors || %s, updated_at = now() WHERE household_id = %s",
                (municipality, Jsonb(geo_anchors), household),
            )

    def _retention_ref(self, prefix: str, document: object) -> str:
        row = self._fetchone(
            "SELECT public.retention_document_ref(%s,%s) AS ref", (prefix, Jsonb(document))
        )
        assert row is not None
        return row["ref"]

    @staticmethod
    def _retention_named_ref(prefix: str, identity: str) -> str:
        return f"{prefix}-{hashlib.sha256(identity.encode()).hexdigest()}"

    def _lock_retention_subject(self, subject_kind: str, subject_id: str) -> None:
        self._conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"retention:{subject_kind}:{subject_id}",),
        )

    def _retention_live_reference_count(
        self, subject_kind: RetentionSubjectKind, subject_id: str
    ) -> int:
        if subject_kind == "raw_hit":
            row = self._fetchone(
                """SELECT
                       (SELECT count(*) FROM match WHERE hit_id=%s)
                     + (SELECT count(*) FROM fastlane_processing f JOIN raw_hit h USING (dedupe_hash)
                         WHERE h.hit_id=%s) AS count""",
                (subject_id, subject_id),
            )
            return int(row["count"]) if row else 0
        if subject_kind == "first_party_record" and subject_id.startswith("territorial_deed:"):
            deed_id = subject_id.removeprefix("territorial_deed:")
            row = self._fetchone(
                "SELECT count(*) AS count FROM territorial_deed WHERE deed_id=%s AND fact_ref IS NOT NULL",
                (deed_id,),
            )
            return int(row["count"]) if row else 0
        if subject_kind == "vault_artifact" and subject_id.startswith("captured_artifact:"):
            receipt_id = subject_id.removeprefix("captured_artifact:")
            row = self._fetchone(
                "SELECT source_id,evidence_scope::text,artifact_checksum,vault_path "
                "FROM captured_artifact WHERE receipt_id=%s",
                (receipt_id,),
            )
            if row is None:
                return 0
            counts = self._fetchone(
                """SELECT
                    (SELECT count(*) FROM source_replay WHERE source_id=%s AND evidence_scope::text=%s
                        AND artifact_checksum=%s)
                  + (SELECT count(*) FROM source_checkpoint WHERE source_id=%s AND evidence_scope::text=%s
                        AND artifact_checksum=%s)
                  + (SELECT count(*) FROM source_profile WHERE artifact_checksum=%s)
                  + (SELECT count(*) FROM source_observation_occurrence WHERE source_id=%s
                        AND evidence_scope::text=%s AND artifact_checksum=%s)
                  + (SELECT count(*) FROM source_quarantine WHERE source_id=%s
                        AND evidence_scope::text=%s AND artifact_checksum=%s)
                  + (SELECT count(*) FROM note_import_checkpoint WHERE source_id=%s
                        AND artifact_checksum=%s)
                  + (SELECT count(*) FROM attributed_note WHERE document#>>'{source,raw_statement_ref}'=%s)
                  + (SELECT count(*) FROM research_evidence_record WHERE document->>'source_url'=%s)
                  + (SELECT count(*) FROM territorial_deed WHERE vault_deleted_at IS NULL AND vault_path=%s)
                    AS count""",
                (
                    # source_replay
                    row["source_id"],
                    row["evidence_scope"],
                    row["artifact_checksum"],
                    # source_checkpoint — these three were transposed, so the term matched
                    # nothing and every artifact whose replay had advanced a watermark was
                    # under-counted by one against the SQL trigger's own recomputation
                    # (#597 S6). A retention decision then always read "stale".
                    row["source_id"],
                    row["evidence_scope"],
                    row["artifact_checksum"],
                    # source_profile
                    row["artifact_checksum"],
                    # source_observation_occurrence
                    row["source_id"],
                    row["evidence_scope"],
                    row["artifact_checksum"],
                    # source_quarantine
                    row["source_id"],
                    row["evidence_scope"],
                    row["artifact_checksum"],
                    # note_import_checkpoint
                    row["source_id"],
                    row["artifact_checksum"],
                    # attributed_note, research_evidence_record, territorial_deed
                    row["vault_path"],
                    row["vault_path"],
                    row["vault_path"],
                ),
            )
            return int(counts["count"]) if counts else 0
        return 0

    def _raw_duplicate_basis(self, subject_id: str) -> str | None:
        row = self._fetchone(
            """SELECT survivor.hit_id FROM raw_hit duplicate
               JOIN raw_hit survivor ON survivor.hit_id < duplicate.hit_id
                AND survivor.dedupe_hash=duplicate.dedupe_hash
                AND survivor.feed_id=duplicate.feed_id AND survivor.url=duplicate.url
                AND survivor.title=duplicate.title
                AND survivor.body_snippet=duplicate.body_snippet
                AND survivor.published_at IS NOT DISTINCT FROM duplicate.published_at
                AND survivor.incident_location IS NOT DISTINCT FROM duplicate.incident_location
                AND survivor.dnt_class=duplicate.dnt_class
                AND survivor.upstream_event_id IS NOT DISTINCT FROM duplicate.upstream_event_id
                AND survivor.upstream_revision_id IS NOT DISTINCT FROM duplicate.upstream_revision_id
                AND survivor.operation=duplicate.operation
              WHERE duplicate.hit_id=%s ORDER BY survivor.hit_id LIMIT 1""",
            (subject_id,),
        )
        return row["hit_id"] if row else None

    def _validate_retention_decision_basis(self, decision: RetentionDecision) -> None:
        if decision.subject_kind == "raw_hit":
            exists = self._fetchone(
                "SELECT 1 AS found FROM raw_hit WHERE hit_id=%s", (decision.subject_id,)
            )
        elif decision.subject_kind == "first_party_record" and decision.subject_id.startswith(
            "territorial_deed:"
        ):
            exists = self._fetchone(
                "SELECT 1 AS found FROM territorial_deed WHERE deed_id=%s",
                (decision.subject_id.removeprefix("territorial_deed:"),),
            )
        elif decision.subject_kind == "vault_artifact" and decision.subject_id.startswith(
            "captured_artifact:"
        ):
            exists = self._fetchone(
                "SELECT 1 AS found FROM captured_artifact WHERE receipt_id=%s",
                (decision.subject_id.removeprefix("captured_artifact:"),),
            )
        else:
            exists = None
        if exists is None:
            raise ValueError("retention decision subject does not exist")
        if decision.disposal_reason is DisposalReason.exact_duplicate_of and (
            decision.subject_kind != "raw_hit"
            or self._raw_duplicate_basis(decision.subject_id) != decision.disposal_basis_ref
        ):
            raise ValueError(
                "exact-duplicate disposal requires byte/content identity and provenance"
            )

    def append_retention_decisions(
        self, decisions: tuple[RetentionDecision, ...]
    ) -> tuple[RetentionDecision, ...]:
        stored: list[RetentionDecision] = []
        with self._write("retention"):
            for decision in sorted(
                decisions, key=lambda row: (row.subject_kind, row.subject_id, row.decided_at)
            ):
                self._lock_retention_subject(decision.subject_kind, decision.subject_id)
                self._validate_retention_decision_basis(decision)
                current_count = self._retention_live_reference_count(
                    decision.subject_kind, decision.subject_id
                )
                if current_count != decision.live_reference_count:
                    raise RuntimeError("retention decision live-reference count is stale")
                document = decision.model_dump(mode="json")
                decision_ref = self._retention_ref("retention-decision", document)
                self._conn.execute(
                    """INSERT INTO retention_decision
                       (decision_ref,subject_kind,subject_id,artifact_class,disposal_reason,
                        live_reference_count,decided_at,decided_by,document)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (decision_ref) DO NOTHING""",
                    (
                        decision_ref,
                        decision.subject_kind,
                        decision.subject_id,
                        decision.artifact_class.value,
                        decision.disposal_reason.value if decision.disposal_reason else None,
                        decision.live_reference_count,
                        decision.decided_at,
                        decision.decided_by,
                        Jsonb(document),
                    ),
                )
                row = self._fetchone(
                    "SELECT document FROM retention_decision WHERE decision_ref=%s",
                    (decision_ref,),
                )
                assert row is not None
                stored.append(RetentionDecision.model_validate(row["document"]))
        return tuple(stored)

    def retention_decisions(
        self,
        subject_kind: RetentionSubjectKind | None = None,
        subject_id: str | None = None,
    ) -> tuple[RetentionDecision, ...]:
        clauses: list[str] = []
        params: list[object] = []
        if subject_kind is not None:
            clauses.append("subject_kind=%s")
            params.append(subject_kind)
        if subject_id is not None:
            clauses.append("subject_id=%s")
            params.append(subject_id)
        where = (
            sql.SQL(" WHERE {} ").format(sql.SQL(" AND ").join(map(sql.SQL, clauses)))
            if clauses
            else sql.SQL("")
        )
        rows = self._fetchall(
            sql.SQL(
                "SELECT document FROM retention_decision{}"
                " ORDER BY subject_kind,subject_id,decided_at,decision_ref"
            )
            .format(where)
            .as_string(),
            tuple(params),
        )
        return tuple(RetentionDecision.model_validate(row["document"]) for row in rows)

    def retention_decision(
        self, subject_kind: RetentionSubjectKind, subject_id: str
    ) -> RetentionDecision | None:
        row = self._fetchone(
            """SELECT document FROM retention_decision
               WHERE subject_kind=%s AND subject_id=%s
               ORDER BY decided_at DESC,decision_ref DESC LIMIT 1""",
            (subject_kind, subject_id),
        )
        return RetentionDecision.model_validate(row["document"]) if row else None

    def append_retention_tombstones(
        self, tombstones: tuple[RetentionTombstone, ...]
    ) -> tuple[RetentionTombstone, ...]:
        stored: list[RetentionTombstone] = []
        with self._write("retention"):
            for tombstone in tombstones:
                self._lock_retention_subject(tombstone.subject_kind, tombstone.subject_id)
                latest = self.retention_decision(tombstone.subject_kind, tombstone.subject_id)
                if latest != tombstone.decision:
                    raise RuntimeError("retention tombstone requires the current latest decision")
                if (
                    self._retention_live_reference_count(
                        tombstone.subject_kind, tombstone.subject_id
                    )
                    != 0
                ):
                    raise RuntimeError("retention tombstone subject gained a live reference")
                decision_document = tombstone.decision.model_dump(mode="json")
                decision_ref = self._retention_ref("retention-decision", decision_document)
                document = tombstone.model_dump(mode="json")
                tombstone_ref = self._retention_ref("retention-tombstone", document)
                self._conn.execute(
                    """INSERT INTO retention_tombstone
                       (tombstone_ref,subject_kind,subject_id,tombstoned_at,decision_ref,
                        recoverable_from,document)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (subject_kind,subject_id) DO NOTHING""",
                    (
                        tombstone_ref,
                        tombstone.subject_kind,
                        tombstone.subject_id,
                        tombstone.tombstoned_at,
                        decision_ref,
                        tombstone.recoverable_from,
                        Jsonb(document),
                    ),
                )
                row = self._fetchone(
                    "SELECT document FROM retention_tombstone WHERE subject_kind=%s AND subject_id=%s",
                    (tombstone.subject_kind, tombstone.subject_id),
                )
                if row is None or row["document"] is None:
                    raise RuntimeError("historical unavailable tombstone cannot be overwritten")
                existing = RetentionTombstone.model_validate(row["document"])
                if existing != tombstone:
                    raise RuntimeError("retention tombstone subject already has different history")
                unavailable = EvidenceUnavailable(
                    subject_kind=tombstone.subject_kind,
                    subject_id=tombstone.subject_id,
                    reason=EvidenceUnavailableReason.tombstoned,
                    tombstone_ref=tombstone_ref,
                )
                unavailable_document = unavailable.model_dump(mode="json")
                unavailable_ref = self._retention_named_ref("retention-unavailable", tombstone_ref)
                self._conn.execute(
                    """INSERT INTO retention_evidence_unavailable
                       (unavailable_ref,subject_kind,subject_id,reason,unavailable_count,
                        removal_run_ref,tombstone_ref,document)
                       VALUES (%s,%s,%s,%s,1,NULL,%s,%s) ON CONFLICT DO NOTHING""",
                    (
                        unavailable_ref,
                        unavailable.subject_kind,
                        unavailable.subject_id,
                        unavailable.reason.value,
                        tombstone_ref,
                        Jsonb(unavailable_document),
                    ),
                )
                stored.append(existing)
        return tuple(stored)

    def retention_tombstone(
        self, subject_kind: RetentionSubjectKind, subject_id: str
    ) -> RetentionTombstone | None:
        row = self._fetchone(
            "SELECT document FROM retention_tombstone WHERE subject_kind=%s AND subject_id=%s",
            (subject_kind, subject_id),
        )
        if row is None or row["document"] is None:
            return None
        return RetentionTombstone.model_validate(row["document"])

    def unavailable_evidence(self) -> tuple[EvidenceUnavailable, ...]:
        rows = self._fetchall(
            """SELECT document FROM retention_evidence_unavailable
               ORDER BY subject_kind,COALESCE(subject_id,''),reason,
                        COALESCE(tombstone_ref,''),COALESCE(removal_run_ref,'')"""
        )
        return tuple(EvidenceUnavailable.model_validate(row["document"]) for row in rows)

    def retention_preview(self, *, at: datetime) -> RetentionPreview:
        """Build a read-only snapshot from current subjects and latest recorded decisions."""

        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("retention preview time must be timezone-aware")
        if (
            not self._conn.autocommit
            or self._conn.info.transaction_status is not TransactionStatus.IDLE
        ):
            raise RuntimeError("retention preview requires an independent read-only snapshot")
        with self._conn.transaction():
            self._conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            read_only = self._fetchone("SHOW transaction_read_only")
            if read_only is None or str(next(iter(read_only.values()))).lower() != "on":
                raise RuntimeError("retention preview transaction is not read-only")
            return self._retention_preview_snapshot(at=at)

    def _retention_preview_snapshot(self, *, at: datetime) -> RetentionPreview:
        raw_rows = self._fetchall("SELECT hit_id FROM raw_hit ORDER BY hit_id")
        deed_rows = self._fetchall(
            "SELECT deed_id FROM territorial_deed WHERE vault_deleted_at IS NULL ORDER BY deed_id"
        )
        artifact_rows = self._fetchall(
            """SELECT receipt_id,vault_path,byte_count FROM captured_artifact
               ORDER BY receipt_id"""
        )
        subjects: list[tuple[RetentionSubjectKind, str]] = [
            ("raw_hit", row["hit_id"]) for row in raw_rows
        ]
        subjects.extend(
            ("first_party_record", f"territorial_deed:{row['deed_id']}") for row in deed_rows
        )
        subjects.extend(
            ("vault_artifact", f"captured_artifact:{row['receipt_id']}")
            for row in artifact_rows
            if self.retention_tombstone("vault_artifact", f"captured_artifact:{row['receipt_id']}")
            is None
        )

        decisions: list[RetentionDecision] = []
        unclassified: list[str] = []
        current_counts: dict[str, int] = {}
        ineligible: dict[str, str] = {}
        classes: dict[str, ArtifactClass] = {}
        retained = {artifact_class: 0 for artifact_class in ArtifactClass}
        disposal_eligible = 0
        protected = 0
        candidates = self.retention_candidates(now=at)
        raw_candidates = set(candidates.raw_hit_ids)

        def reference_identity(reference: VaultRetentionReference) -> tuple[object, ...]:
            return (
                reference.owner_kind,
                reference.reference_id,
                reference.subject_kind,
                reference.subject_id,
            )

        active_by_path: dict[Path, list[VaultRetentionReference]] = {}
        eligible_by_path: dict[Path, list[VaultRetentionReference]] = {}
        for reference in candidates.active_vault_references:
            active_by_path.setdefault(Path(reference.path).resolve(), []).append(reference)
        for reference in candidates.vault_references:
            eligible_by_path.setdefault(Path(reference.path).resolve(), []).append(reference)
        eligible_vault_subjects: set[str] = set()
        blocked_vault_subjects: dict[str, int] = {}
        physical_reference_ids: dict[str, set[tuple[object, ...]]] = {}
        for path, active_references in active_by_path.items():
            eligible_references = eligible_by_path.get(path, [])
            active_ids = {reference_identity(reference) for reference in active_references}
            eligible_ids = {reference_identity(reference) for reference in eligible_references}
            subject_ids = {
                f"{reference.subject_kind}:{reference.subject_id}"
                for reference in active_references
                if reference.subject_kind is not None and reference.subject_id is not None
            }
            for reference_key in subject_ids:
                own_ids = {
                    reference_identity(reference)
                    for reference in active_references
                    if f"{reference.subject_kind}:{reference.subject_id}" == reference_key
                }
                physical_reference_ids.setdefault(reference_key, set()).update(active_ids - own_ids)
            if active_ids == eligible_ids:
                eligible_vault_subjects.update(
                    f"{reference.subject_kind}:{reference.subject_id}"
                    for reference in eligible_references
                    if reference.subject_kind is not None and reference.subject_id is not None
                )
                continue
            missing_count = len(active_ids - eligible_ids)
            for reference in active_references:
                if reference.subject_kind is not None and reference.subject_id is not None:
                    blocked_vault_subjects[f"{reference.subject_kind}:{reference.subject_id}"] = (
                        max(1, missing_count)
                    )
        for subject_kind, subject_id in subjects:
            historical = tuple(
                decision
                for decision in self.retention_decisions(subject_kind, subject_id)
                if decision.decided_at <= at
            )
            decision = historical[-1] if historical else None
            reference_key = f"{subject_kind}:{subject_id}"
            current_count = self._retention_live_reference_count(subject_kind, subject_id)
            physical_count = len(physical_reference_ids.get(reference_key, set()))
            if subject_kind == "first_party_record":
                current_count += physical_count
            elif subject_kind == "vault_artifact":
                current_count = max(current_count, physical_count)
            current_counts[reference_key] = current_count
            artifact_class = (
                decision.artifact_class if decision is not None else ArtifactClass.useful_history
            )
            classes[reference_key] = artifact_class
            if decision is not None and decision.disposal_reason is not None:
                if subject_kind == "raw_hit":
                    if current_count:
                        protected += 1
                    elif subject_id not in raw_candidates:
                        ineligible[reference_key] = (
                            "latest decision is not in the current raw-hit candidate set"
                        )
                        retained[artifact_class] += 1
                    elif decision.disposal_reason is DisposalReason.exact_duplicate_of and (
                        self._raw_duplicate_basis(subject_id) != decision.disposal_basis_ref
                        or decision.disposal_basis_ref in raw_candidates
                    ):
                        ineligible[reference_key] = (
                            "exact-duplicate survivor is missing, changed, or also a candidate"
                        )
                        retained[artifact_class] += 1
                    else:
                        disposal_eligible += 1
                elif reference_key in eligible_vault_subjects:
                    current_counts[reference_key] = 0
                    disposal_eligible += 1
                elif reference_key in blocked_vault_subjects:
                    current_counts[reference_key] = blocked_vault_subjects[reference_key]
                    protected += 1
                else:
                    ineligible[reference_key] = (
                        "latest decision has no current fully classified physical reference group"
                    )
                    retained[artifact_class] += 1
            else:
                retained[artifact_class] += 1
            if decision is None:
                unclassified.append(reference_key)
            else:
                decisions.append(decision)

        def allocate_relation_bytes(
            total_bytes: int, subject_keys: list[str]
        ) -> dict[ArtifactClass, int]:
            allocation = {artifact_class: 0 for artifact_class in ArtifactClass}
            if not subject_keys:
                return allocation
            counts = {
                artifact_class: sum(classes[key] is artifact_class for key in subject_keys)
                for artifact_class in ArtifactClass
            }
            previous = 0
            cumulative = 0
            for artifact_class in ArtifactClass:
                cumulative += counts[artifact_class]
                boundary = total_bytes * cumulative // len(subject_keys)
                allocation[artifact_class] = boundary - previous
                previous = boundary
            return allocation

        raw_relation = self._fetchone("SELECT pg_total_relation_size('raw_hit'::regclass) AS bytes")
        deed_relation = self._fetchone(
            "SELECT pg_total_relation_size('territorial_deed'::regclass) AS bytes"
        )
        raw_keys = [f"raw_hit:{row['hit_id']}" for row in raw_rows]
        deed_keys = [f"first_party_record:territorial_deed:{row['deed_id']}" for row in deed_rows]
        raw_relation_bytes = int(raw_relation["bytes"]) if raw_relation else 0
        deed_relation_bytes = int(deed_relation["bytes"]) if deed_relation else 0
        raw_bytes = raw_relation_bytes if raw_rows else 0
        deed_bytes = deed_relation_bytes if deed_rows else 0
        current_bytes = {artifact_class: 0 for artifact_class in ArtifactClass}
        for allocation in (
            allocate_relation_bytes(raw_bytes, raw_keys),
            allocate_relation_bytes(deed_bytes, deed_keys),
        ):
            for artifact_class, byte_count in allocation.items():
                current_bytes[artifact_class] += byte_count

        source_bytes_available = True
        source_bytes = 0
        physical_paths: dict[str, tuple[int, ArtifactClass]] = {}
        for artifact in artifact_rows:
            subject_key = f"vault_artifact:captured_artifact:{artifact['receipt_id']}"
            if subject_key not in classes:
                continue
            path = Path(artifact["vault_path"])
            if not path.is_absolute():
                source_bytes_available = False
                continue
            canonical = str(path.resolve())
            candidate = (int(artifact["byte_count"]), classes[subject_key])
            existing = physical_paths.get(canonical)
            if existing is not None and existing != candidate:
                source_bytes_available = False
                continue
            physical_paths[canonical] = candidate
        if source_bytes_available:
            for byte_count, artifact_class in physical_paths.values():
                source_bytes += byte_count
                current_bytes[artifact_class] += byte_count

        detail = (
            "current basis measured: captured source plaintext byte_count deduplicated by "
            "canonical local vault path, plus PostgreSQL pg_total_relation_size for live "
            "raw_hit and territorial_deed relations allocated by current row count (a per-class "
            "estimate; fixed relation bytes with no live rows remain unallocated); this is not total "
            "database or encrypted on-disk size. 90-day net growth and the 12-month linear "
            "projection are unavailable because no historical storage-size observations exist"
        )
        if not source_bytes_available:
            detail = (
                "current bytes unavailable: captured artifacts include a non-local vault "
                "reference, conflicting byte_count aliases, or a shared path with different "
                "classes; PostgreSQL relation sizes were "
                "measured separately. 90-day net growth and the 12-month projection are also "
                "unavailable because no historical storage-size observations exist"
            )
        return RetentionPreview(
            at=at,
            decisions=tuple(
                sorted(
                    decisions, key=lambda row: (row.subject_kind, row.subject_id, row.decided_at)
                )
            ),
            unclassified_subjects=tuple(sorted(unclassified)),
            current_live_reference_counts=current_counts,
            ineligible_disposal_reasons=ineligible,
            retained_by_class=retained,
            disposal_eligible=disposal_eligible,
            protected_by_live_reference=protected,
            current_bytes_by_class=current_bytes if source_bytes_available else None,
            growth_90d_bytes_by_class=None,
            projected_bytes_by_class=None,
            captured_source_bytes=source_bytes if source_bytes_available else None,
            canonical_relation_bytes=raw_relation_bytes + deed_relation_bytes,
            unallocated_relation_bytes=(
                (0 if raw_rows else raw_relation_bytes) + (0 if deed_rows else deed_relation_bytes)
            ),
            storage_measurement_detail=detail,
            indefinite_classes=("accepted_evidence", "useful_history"),
            unavailable=self.unavailable_evidence(),
        )

    def backfill_retention_classifications(
        self,
        *,
        operation_key: str,
        decided_at: datetime,
        decided_by: str,
    ) -> RetentionBackfillReport:
        if decided_at.tzinfo is None or decided_at.utcoffset() is None:
            raise ValueError("retention backfill time must be timezone-aware")
        subject_rows: list[tuple[RetentionSubjectKind, str]] = []
        subject_rows.extend(
            ("raw_hit", row["hit_id"])
            for row in self._fetchall("SELECT hit_id FROM raw_hit ORDER BY hit_id")
        )
        deed_rows = self._fetchall(
            "SELECT deed_id FROM territorial_deed WHERE vault_deleted_at IS NULL ORDER BY deed_id"
        )
        subject_rows.extend(
            ("first_party_record", f"territorial_deed:{row['deed_id']}") for row in deed_rows
        )
        artifact_rows = self._fetchall(
            "SELECT receipt_id FROM captured_artifact ORDER BY receipt_id"
        )
        subject_rows.extend(
            ("vault_artifact", f"captured_artifact:{row['receipt_id']}") for row in artifact_rows
        )
        written = 0
        existing = 0
        with self._write("retention"):
            self._conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (f"retention-backfill:{operation_key}",),
            )
            completed = self._fetchone(
                "SELECT report_json FROM retention_backfill_operation WHERE operation_key=%s",
                (operation_key,),
            )
            if completed is not None:
                return RetentionBackfillReport.model_validate(completed["report_json"])
            for subject_kind, subject_id in subject_rows:
                self._lock_retention_subject(subject_kind, subject_id)
                if self.retention_decision(subject_kind, subject_id) is not None:
                    existing += 1
                    continue
                reference_count = self._retention_live_reference_count(subject_kind, subject_id)
                duplicate_basis = (
                    self._raw_duplicate_basis(subject_id)
                    if subject_kind == "raw_hit" and reference_count == 0
                    else None
                )
                decision = RetentionDecision(
                    subject_kind=subject_kind,
                    subject_id=subject_id,
                    artifact_class=(
                        ArtifactClass.duplicate
                        if duplicate_basis is not None
                        else ArtifactClass.useful_history
                    ),
                    disposal_reason=(
                        DisposalReason.exact_duplicate_of if duplicate_basis is not None else None
                    ),
                    disposal_basis_ref=duplicate_basis,
                    live_reference_count=reference_count,
                    decided_at=decided_at,
                    decided_by=decided_by,
                )
                document = decision.model_dump(mode="json")
                decision_ref = self._retention_ref("retention-decision", document)
                result = self._conn.execute(
                    """INSERT INTO retention_decision
                       (decision_ref,subject_kind,subject_id,artifact_class,disposal_reason,
                        live_reference_count,decided_at,decided_by,operation_key,document)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT DO NOTHING""",
                    (
                        decision_ref,
                        subject_kind,
                        subject_id,
                        decision.artifact_class.value,
                        decision.disposal_reason.value if decision.disposal_reason else None,
                        decision.live_reference_count,
                        decided_at,
                        decided_by,
                        operation_key,
                        Jsonb(document),
                    ),
                )
                if result.rowcount:
                    written += 1
                else:
                    existing += 1
            before = len(self.unavailable_evidence())
            self._sync_historical_retention_unavailable()
            unavailable_written = len(self.unavailable_evidence()) - before
            report = RetentionBackfillReport(
                operation_key=operation_key,
                completed_at=decided_at,
                raw_hits_seen=sum(kind == "raw_hit" for kind, _ in subject_rows),
                vault_references_seen=len(deed_rows),
                captured_artifacts_seen=len(artifact_rows),
                decisions_written=written,
                decisions_already_present=existing,
                unavailable_written=unavailable_written,
            )
            self._conn.execute(
                """INSERT INTO retention_backfill_operation(operation_key,completed_at,report_json)
                   VALUES (%s,%s,%s)""",
                (operation_key, decided_at, Jsonb(report.model_dump(mode="json"))),
            )
        return report

    def _sync_historical_retention_unavailable(self) -> None:
        for row in self._fetchall(
            """SELECT audit_id,action FROM audit
               WHERE action ~ '^retention:raw=[0-9]+,dnt=[0-9]+$' ORDER BY audit_id"""
        ):
            match = re.fullmatch(r"retention:raw=(\d+),dnt=(\d+)", row["action"])
            assert match is not None
            count = int(match.group(1)) + int(match.group(2))
            if count == 0:
                continue
            unavailable = EvidenceUnavailable(
                subject_kind="raw_hit",
                subject_id=None,
                reason=EvidenceUnavailableReason.expired_under_retired_timer,
                unavailable_count=count,
                removal_run_ref=f"audit:{row['audit_id']}",
            )
            document = unavailable.model_dump(mode="json")
            ref = self._retention_named_ref("retention-unavailable", f"audit:{row['audit_id']}")
            self._conn.execute(
                """INSERT INTO retention_evidence_unavailable
                   (unavailable_ref,subject_kind,subject_id,reason,unavailable_count,
                    removal_run_ref,tombstone_ref,document)
                   VALUES (%s,%s,NULL,%s,%s,%s,NULL,%s) ON CONFLICT DO NOTHING""",
                (
                    ref,
                    unavailable.subject_kind,
                    unavailable.reason.value,
                    unavailable.unavailable_count,
                    unavailable.removal_run_ref,
                    Jsonb(document),
                ),
            )

    def _vault_active_references(self) -> tuple[VaultRetentionReference, ...]:
        references: list[VaultRetentionReference] = []
        for row in self._fetchall(
            "SELECT deed_id,vault_path FROM territorial_deed WHERE vault_deleted_at IS NULL"
        ):
            references.append(
                VaultRetentionReference(
                    reference_id=row["deed_id"],
                    path=row["vault_path"],
                    owner_kind="territorial_deed",
                    subject_kind="first_party_record",
                    subject_id=f"territorial_deed:{row['deed_id']}",
                )
            )
        for row in self._fetchall(
            """SELECT note_id AS reference_id,document#>>'{source,raw_statement_ref}' AS path
                 FROM attributed_note
                WHERE document#>>'{source,raw_statement_ref}' LIKE '/%%'"""
        ):
            references.append(
                VaultRetentionReference(
                    reference_id=row["reference_id"],
                    path=row["path"],
                    owner_kind="attributed_note",
                )
            )
        for row in self._fetchall(
            """SELECT record_id AS reference_id,document->>'source_url' AS path
                 FROM research_evidence_record
                WHERE document->>'source_url' LIKE '/%%'"""
        ):
            references.append(
                VaultRetentionReference(
                    reference_id=row["reference_id"],
                    path=row["path"],
                    owner_kind="research_evidence",
                )
            )
        artifacts = self._fetchall(
            """SELECT receipt_id,source_id,evidence_scope::text,artifact_checksum,vault_path
               FROM captured_artifact ORDER BY receipt_id"""
        )
        for artifact in artifacts:
            path = artifact["vault_path"]
            subject_id = f"captured_artifact:{artifact['receipt_id']}"
            if self.retention_tombstone("vault_artifact", subject_id) is None:
                references.append(
                    VaultRetentionReference(
                        reference_id=artifact["receipt_id"],
                        path=path,
                        owner_kind="captured_artifact",
                        subject_kind="vault_artifact",
                        subject_id=subject_id,
                    )
                )
            params = (
                artifact["source_id"],
                artifact["evidence_scope"],
                artifact["artifact_checksum"],
            )
            for row in self._fetchall(
                """SELECT replay_id AS reference_id FROM source_replay
                   WHERE source_id=%s AND evidence_scope::text=%s AND artifact_checksum=%s""",
                params,
            ):
                references.append(
                    VaultRetentionReference(
                        reference_id=row["reference_id"], path=path, owner_kind="source_replay"
                    )
                )
            for row in self._fetchall(
                """SELECT source_id || ':' || evidence_scope::text || ':' || generation::text
                          AS reference_id FROM source_checkpoint
                   WHERE source_id=%s AND evidence_scope::text=%s AND artifact_checksum=%s""",
                params,
            ):
                references.append(
                    VaultRetentionReference(
                        reference_id=row["reference_id"], path=path, owner_kind="source_checkpoint"
                    )
                )
            for row in self._fetchall(
                """SELECT artifact_checksum || ':' || parser_version AS reference_id
                     FROM source_profile WHERE artifact_checksum=%s""",
                (artifact["artifact_checksum"],),
            ):
                references.append(
                    VaultRetentionReference(
                        reference_id=row["reference_id"], path=path, owner_kind="source_profile"
                    )
                )
            for row in self._fetchall(
                """SELECT replay_id || ':' || row_ordinal::text AS reference_id
                     FROM source_observation_occurrence
                    WHERE source_id=%s AND evidence_scope::text=%s AND artifact_checksum=%s""",
                params,
            ):
                references.append(
                    VaultRetentionReference(
                        reference_id=row["reference_id"],
                        path=path,
                        owner_kind="source_observation_occurrence",
                    )
                )
            for row in self._fetchall(
                """SELECT replay_id || ':' || row_ordinal::text AS reference_id
                     FROM source_quarantine
                    WHERE source_id=%s AND evidence_scope::text=%s AND artifact_checksum=%s""",
                params,
            ):
                references.append(
                    VaultRetentionReference(
                        reference_id=row["reference_id"], path=path, owner_kind="source_quarantine"
                    )
                )
            for row in self._fetchall(
                """SELECT source_id || ':' || namespace || ':' || generation::text AS reference_id
                     FROM note_import_checkpoint
                    WHERE source_id=%s AND artifact_checksum=%s""",
                (artifact["source_id"], artifact["artifact_checksum"]),
            ):
                references.append(
                    VaultRetentionReference(
                        reference_id=row["reference_id"],
                        path=path,
                        owner_kind="note_import_checkpoint",
                    )
                )
        return tuple(
            sorted(
                references,
                key=lambda row: (str(Path(row.path).resolve()), row.owner_kind, row.reference_id),
            )
        )

    def retention_candidates(self, *, now: datetime) -> RetentionCandidates:
        """Read explicitly disposal-eligible rows without deleting them.

        Age and absence of a match/reference are not disposal evidence. S7 adds the
        persisted decision reads; until then ordinary history has no candidates.
        Legacy category metadata remains stored for history.
        """

        _ = now
        active = self._vault_active_references()
        eligible = tuple(
            reference
            for reference in active
            if (
                (
                    decision := self.retention_decision(
                        reference.subject_kind or "first_party_record",
                        reference.subject_id or "",
                    )
                )
                is not None
                and decision.disposal_reason is not None
                and self._retention_live_reference_count(
                    reference.subject_kind or "first_party_record", reference.subject_id or ""
                )
                == 0
            )
            if reference.subject_kind is not None
        )
        raw_ids = tuple(
            row["hit_id"]
            for row in self._fetchall(
                """SELECT h.hit_id FROM raw_hit h
                   JOIN LATERAL (
                       SELECT document FROM retention_decision d
                        WHERE d.subject_kind='raw_hit' AND d.subject_id=h.hit_id
                        ORDER BY decided_at DESC,decision_ref DESC LIMIT 1
                   ) d ON true
                  WHERE d.document->>'disposal_reason' IS NOT NULL
                    AND NOT EXISTS (SELECT 1 FROM match m WHERE m.hit_id=h.hit_id)
                    AND NOT EXISTS (SELECT 1 FROM fastlane_processing f
                                    WHERE f.dedupe_hash=h.dedupe_hash)
                  ORDER BY h.hit_id"""
            )
        )
        return RetentionCandidates(
            raw_hits=len(raw_ids),
            dnt_hits=0,
            vault_references=eligible,
            active_vault_references=active,
            raw_hit_ids=raw_ids,
        )

    def apply_expired_raw_hits(
        self, *, now: datetime, expected_subject_ids: tuple[str, ...] | None = None
    ) -> tuple[int, int]:
        """Apply explicitly authorized raw-hit disposal decisions.

        S7 owns durable decisions. Until that seam exists there are no authorized rows;
        age, matching state, and legacy category metadata never create authority.
        """

        with self._write("store"):
            current = self.retention_candidates(now=now).raw_hit_ids
            expected = current if expected_subject_ids is None else expected_subject_ids
            if current != expected:
                raise RuntimeError("retention raw-hit candidate set changed during apply")
            initial_decisions = {
                hit_id: self.retention_decision("raw_hit", hit_id) for hit_id in current
            }
            lock_ids = set(current)
            lock_ids.update(
                decision.disposal_basis_ref
                for decision in initial_decisions.values()
                if decision is not None
                and decision.disposal_reason is DisposalReason.exact_duplicate_of
                and decision.disposal_basis_ref is not None
            )
            for hit_id in sorted(lock_ids):
                self._lock_retention_subject("raw_hit", hit_id)
            locked_rows = self._fetchall(
                "SELECT hit_id FROM raw_hit WHERE hit_id=ANY(%s) ORDER BY hit_id FOR UPDATE",
                (list(sorted(lock_ids)),),
            )
            if {row["hit_id"] for row in locked_rows} != lock_ids:
                raise RuntimeError("raw-hit disposal identity changed during apply")
            if self.retention_candidates(now=now).raw_hit_ids != current:
                raise RuntimeError("retention raw-hit candidate set changed during apply")
            for hit_id in current:
                decision = self.retention_decision("raw_hit", hit_id)
                if decision is None or decision.disposal_reason is None:
                    raise RuntimeError("raw-hit disposal lost its latest decision")
                if decision != initial_decisions[hit_id]:
                    raise RuntimeError("raw-hit disposal decision changed during apply")
                if self._retention_live_reference_count("raw_hit", hit_id):
                    raise RuntimeError("raw-hit disposal gained a live reference")
                if decision.disposal_reason is DisposalReason.exact_duplicate_of and (
                    decision.disposal_basis_ref in current
                    or self._raw_duplicate_basis(hit_id) != decision.disposal_basis_ref
                ):
                    raise RuntimeError(
                        "exact-duplicate disposal lost its retained identical survivor"
                    )
                tombstone = RetentionTombstone(
                    subject_kind="raw_hit",
                    subject_id=hit_id,
                    tombstoned_at=now,
                    decision=decision,
                )
                result = self._conn.execute("DELETE FROM raw_hit WHERE hit_id=%s", (hit_id,))
                if result.rowcount != 1:
                    raise RuntimeError("raw-hit disposal changed during apply")
                self.append_retention_tombstones((tombstone,))
            self._conn.execute(
                "INSERT INTO audit (actor, action, object_kind, object_id) VALUES (%s,%s,%s,%s)",
                (
                    "store",
                    f"retention:v2:classified:raw={len(current)},dnt=0",
                    "retention",
                    "raw_hit",
                ),
            )
        return len(current), 0

    def tombstone_vault_references(
        self,
        references: Sequence[VaultRetentionReference],
        *,
        active_references: Sequence[VaultRetentionReference],
        now: datetime,
    ) -> None:
        """Atomically tombstone one unchanged, fully-eligible physical artifact group."""

        if not references or not active_references:
            raise ValueError("a vault tombstone requires at least one provenance reference")
        target_paths = {Path(reference.path).resolve() for reference in active_references}
        if len(target_paths) != 1:
            raise ValueError("a vault tombstone must name one physical artifact")

        def identity(reference: VaultRetentionReference) -> tuple[object, ...]:
            return (
                reference.owner_kind,
                reference.reference_id,
                reference.path,
                reference.subject_kind,
                reference.subject_id,
            )

        expected = {identity(reference) for reference in active_references}
        requested = {identity(reference) for reference in references}
        if requested != expected:
            raise RuntimeError(
                "vault provenance is not fully retention-eligible; refusing to tombstone"
            )
        target_path = next(iter(target_paths))
        with self._write("store"):
            self._lock_vault_provenance(target_path)
            current_refs = tuple(
                row
                for row in self._vault_active_references()
                if Path(row.path).resolve() == target_path
            )
            current = {identity(reference) for reference in current_refs}
            if current != expected:
                raise RuntimeError(
                    "vault provenance changed while retention was running; refusing to tombstone"
                )
            self._conn.execute(
                """
                INSERT INTO vault_retention_tombstone (vault_path, deleted_at)
                VALUES (%s, %s)
                ON CONFLICT (vault_path) DO UPDATE SET deleted_at = EXCLUDED.deleted_at
                """,
                (str(target_path), now),
            )
            tombstones: list[RetentionTombstone] = []
            for reference in sorted(
                references, key=lambda row: (row.subject_kind or "", row.subject_id or "")
            ):
                if reference.subject_kind is None or reference.subject_id is None:
                    raise RuntimeError("vault disposal cannot tombstone an unclassified owner")
                self._lock_retention_subject(reference.subject_kind, reference.subject_id)
                decision = self.retention_decision(reference.subject_kind, reference.subject_id)
                if decision is None or decision.disposal_reason is None:
                    raise RuntimeError("vault disposal lost its latest decision")
                tombstones.append(
                    RetentionTombstone(
                        subject_kind=reference.subject_kind,
                        subject_id=reference.subject_id,
                        tombstoned_at=now,
                        decision=decision,
                    )
                )
                if reference.owner_kind != "territorial_deed":
                    continue
                tombstone = f"deleted://retention/territorial_deed/{reference.reference_id}"
                result = self._conn.execute(
                    """
                    UPDATE territorial_deed
                       SET vault_path = %s, vault_deleted_at = %s, vault_deletion_reason = 'retention_1y'
                     WHERE deed_id = %s AND vault_path = %s AND vault_deleted_at IS NULL
                    """,
                    (tombstone, now, reference.reference_id, reference.path),
                )
                if result.rowcount != 1:
                    raise RuntimeError(
                        "vault provenance changed while retention was running; refusing to tombstone"
                    )
                self._conn.execute(
                    "INSERT INTO audit (actor, action, object_kind, object_id) VALUES (%s,%s,%s,%s)",
                    ("store", "retention:tombstone", "territorial_deed", reference.reference_id),
                )
            self.append_retention_tombstones(tuple(tombstones))

    def tombstone_vault_reference(
        self, reference: VaultRetentionReference, *, now: datetime
    ) -> None:
        """Compatibility wrapper for one provenance row."""

        self.tombstone_vault_references((reference,), active_references=(reference,), now=now)

    def tombstone_unreferenced_vault_path(self, path: str | Path, *, now: datetime) -> None:
        """Durably reserve an artifact deletion only while it still has no live reference.

        Retention hides the filesystem path before calling this method. The transaction's
        advisory lock shares the ingest writer's path key, so a writer that wins first is
        observed here and causes the staged file to be restored. A writer that arrives after
        this durable tombstone must land a fresh artifact before it can create provenance.
        """

        target_path = Path(path).resolve()
        with self._write("store"):
            self._lock_vault_provenance(target_path)
            has_live_reference = any(
                Path(row["vault_path"]).resolve() == target_path
                for row in self._fetchall(
                    "SELECT vault_path FROM territorial_deed WHERE vault_deleted_at IS NULL"
                )
            )
            if has_live_reference:
                raise RuntimeError(
                    "vault provenance changed while retention was running; refusing to delete"
                )
            self._conn.execute(
                """
                INSERT INTO vault_retention_tombstone (vault_path, deleted_at, reason)
                VALUES (%s, %s, 'retention_unreferenced_1y')
                ON CONFLICT (vault_path) DO UPDATE
                    SET deleted_at = EXCLUDED.deleted_at, reason = EXCLUDED.reason
                """,
                (str(target_path), now),
            )
            self._conn.execute(
                "INSERT INTO audit (actor, action, object_kind, object_id) VALUES (%s,%s,%s,%s)",
                ("store", "retention:tombstone_unreferenced", "vault_artifact", "unreferenced"),
            )

    def record_retention_run(self, report: RetentionReport) -> None:
        """Persist every dry-run, apply, and redacted failure to health and audit surfaces."""

        with self._write("store"):
            self._conn.execute(
                """
                INSERT INTO retention_run
                    (dry_run, raw_hits, dnt_hits, vault_references, vault_files,
                     vault_unreferenced_files, failed, completed_at, detail)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    report.dry_run,
                    report.raw_hits,
                    report.dnt_hits,
                    report.vault_references,
                    report.vault_files,
                    report.vault_unreferenced_files,
                    report.failed,
                    report.at or _now(),
                    report.detail,
                ),
            )
            self._conn.execute(
                "INSERT INTO audit (actor, action, object_kind, object_id) VALUES (%s,%s,%s,%s)",
                ("store", f"retention:{report.summary()}", "retention", "latest"),
            )

    def record_route_evidence(self, evidence: list[PersistedRouteEvidence]) -> None:
        if not evidence:
            return
        with self._write("enrichment"):
            for row in evidence:
                self._conn.execute(
                    """
                    INSERT INTO entity_route_evidence
                        (entity_identity, route, address_join_key, disposition, observed_at,
                         origin_kind, origin_ref)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)
                    ON CONFLICT (entity_identity, route, address_join_key, origin_kind, origin_ref)
                    DO UPDATE SET disposition = EXCLUDED.disposition,
                                  observed_at = COALESCE(EXCLUDED.observed_at,
                                                         entity_route_evidence.observed_at)
                    """,
                    (
                        _entity_identity(row.entity_name),
                        row.route,
                        row.address_join_key,
                        row.disposition,
                        row.observed_at,
                        row.origin_kind,
                        row.origin_ref,
                    ),
                )

    def route_evidence_for(self, entity_name: str, route: str) -> list[PersistedRouteEvidence]:
        return [
            PersistedRouteEvidence(
                entity_name=row["entity_identity"],
                route=row["route"],
                address_join_key=row["address_join_key"],
                disposition=row["disposition"],
                observed_at=row["observed_at"],
                origin_kind=row["origin_kind"],
                origin_ref=row["origin_ref"],
            )
            for row in self._fetchall(
                """
                SELECT * FROM entity_route_evidence
                 WHERE entity_identity = %s AND route = %s
                 ORDER BY observed_at NULLS LAST, origin_kind, origin_ref
                """,
                (_entity_identity(entity_name), route),
            )
        ]

    def park_ambiguous(self, household: HouseholdId, run_id: RunId) -> None:
        """AMBIGUOUS parks; NOT_FOUND deliberately does not (F3.12)."""
        self.set_research_flags(
            household, ResearchFlags(research_blocked_ambiguous=True, last_run_id=run_id)
        )

    def apply_research_outcome(self, run: ResearchRunRecord) -> None:
        """The AMBIGUOUS / NOT_FOUND split, in one place.

        Treating NOT_FOUND as ambiguity would park households for being private, so it
        sets no flag and lowers nothing but completeness (F3.12).
        """
        if run.household_id is None:
            return
        current = self.research_flags(run.household_id)
        self.set_research_flags(
            run.household_id,
            current.model_copy(
                update={
                    "last_run_id": run.run_id,
                    "research_blocked_ambiguous": current.research_blocked_ambiguous
                    or run.identity_status is IdentityStatus.AMBIGUOUS,
                    "research_exhausted": current.research_exhausted
                    or run.outcome in {RunOutcome.refused, RunOutcome.exhausted},
                }
            ),
        )

    def set_research_flags(self, household: HouseholdId, flags: ResearchFlags) -> None:
        with self._write("research"):
            self._conn.execute(
                """
                UPDATE household SET research_blocked_ambiguous = %s,
                                     research_exhausted = %s,
                                     last_research_run_id = %s,
                                     updated_at = now()
                 WHERE household_id = %s
                """,
                (
                    flags.research_blocked_ambiguous,
                    flags.research_exhausted,
                    flags.last_run_id,
                    household,
                ),
            )

    # -- the LLM call log (Architecture B.3; ``llm`` writes, audit and cost reports read)

    def record_call(self, entry: CallLogEntry) -> None:
        """One row per provider call — the provenance substrate FR7 needs.

        ``llm`` binds to this duck-typed method rather than importing ``store``, which is
        what keeps the single-shared-dependency rule intact while still making the log
        durable: an in-process log cannot answer "which model produced this claim, through
        which gateway, at what cost" three months later.
        """
        with self._write("llm"):
            self._conn.execute(
                """
                INSERT INTO call_log (task, model, gateway, search_engine, tokens_in,
                                      tokens_out, cost, modeled_cost, provider_reported_cost,
                                      provider_input_cost, provider_output_cost, provider_tool_cost,
                                      provider_generation_id, cost_source, duration_ms, at, evaluation_run_id,
                                      evaluation_stage, evaluation_attempt, research_run_id, render_id,
                                      outcome, searches_used, search_telemetry_source, error_code)
                VALUES (%s::task_kind,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s, now()),%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    entry.task.value,
                    entry.model,
                    entry.gateway,
                    entry.search_engine,
                    entry.tokens_in,
                    entry.tokens_out,
                    entry.cost,
                    entry.modeled_cost,
                    entry.provider_reported_cost,
                    entry.provider_input_cost,
                    entry.provider_output_cost,
                    entry.provider_tool_cost,
                    entry.provider_generation_id,
                    entry.cost_source,
                    entry.duration_ms,
                    entry.at,
                    entry.evaluation_run_id,
                    entry.evaluation_stage,
                    entry.evaluation_attempt,
                    entry.research_run_id,
                    entry.render_id,
                    entry.outcome,
                    entry.searches_used,
                    entry.search_telemetry_source,
                    entry.error_code,
                ),
            )

    @staticmethod
    def _call_log_entry(row: dict[str, Any]) -> CallLogEntry:
        """Rehydrate one durable ``call_log`` row exactly as it was written.

        One mapping, so the whole-log report and the attributed read of issue #597 S3
        can never disagree about what a stored row means — in particular about
        ``cost_source``, which decides which bucket a receipt is rolled up into.
        """
        return CallLogEntry(
            task=row["task"],
            model=ModelRef(row["model"]),
            gateway=row["gateway"],
            search_engine=row["search_engine"],
            tokens_in=row["tokens_in"],
            tokens_out=row["tokens_out"],
            cost=row["cost"],
            modeled_cost=row.get("modeled_cost", row["cost"]),
            provider_reported_cost=row.get("provider_reported_cost"),
            provider_input_cost=row.get("provider_input_cost"),
            provider_output_cost=row.get("provider_output_cost"),
            provider_tool_cost=row.get("provider_tool_cost"),
            provider_generation_id=row.get("provider_generation_id"),
            cost_source=row.get("cost_source", "configured_pricing"),
            duration_ms=row["duration_ms"],
            at=row["at"],
            evaluation_run_id=(
                EvaluationRunId(row["evaluation_run_id"]) if row.get("evaluation_run_id") else None
            ),
            evaluation_stage=row.get("evaluation_stage"),
            evaluation_attempt=row.get("evaluation_attempt"),
            research_run_id=(RunId(row["research_run_id"]) if row.get("research_run_id") else None),
            render_id=(RenderId(row["render_id"]) if row.get("render_id") else None),
            outcome=row.get("outcome"),
            searches_used=row.get("searches_used", 0),
            search_telemetry_source=row.get("search_telemetry_source"),
            error_code=row.get("error_code"),
        )

    def cost_report(self) -> CostReport:
        """Every logged call and what it cost. The cost-per-qualified-lead audit falls out
        of these rows (Tech §3)."""
        calls = [
            self._call_log_entry(row)
            for row in self._fetchall("SELECT * FROM call_log ORDER BY call_seq")
        ]
        return CostReport(calls=calls, total_cost=sum((c.cost for c in calls), Decimal(0)))

    def call_log_rows_for(
        self,
        *,
        research_run_ids: Sequence[RunId] = (),
        render_ids: Sequence[RenderId] = (),
    ) -> tuple[CallLogEntry, ...]:
        """Rows attributed to any named research run or any named render, in write order.

        The two columns are ORed rather than joined because they are different
        attributions, not two halves of one: a ``render_review`` row carries only
        ``render_id`` and belongs to that render alone, and a research row whose run
        record never landed still carries the correlation id it was stamped with.

        Empty on both arguments returns no rows rather than the whole log: a roll-up
        that quietly widened to "everything" would report another cohort's spend as
        this one's.
        """
        runs = list(dict.fromkeys(str(run_id) for run_id in research_run_ids))
        renders = list(dict.fromkeys(str(render_id) for render_id in render_ids))
        if not runs and not renders:
            return ()
        rows = self._fetchall(
            """
            SELECT * FROM call_log
             WHERE research_run_id = ANY(%s::text[])
                OR render_id = ANY(%s::text[])
             ORDER BY call_seq
            """,
            (runs, renders),
        )
        return tuple(self._call_log_entry(row) for row in rows)

    def research_spend(self, *, since: datetime | None = None) -> ResearchSpendReport:
        """Per-run provider spend, with the unattributed remainder as part of the answer.

        Issue #185. ``cost_report()`` answers "everything, all time" by loading every row;
        this answers "what did each run cost" by rolling up in SQL, and — the reason it
        exists — it reports the spend *no* run claims as a number rather than as absence.

        Two unrelated populations carry ``research_run_id IS NULL``: rows logged before
        the attribution cutover reached this database, and rows from call sites that are not
        correlated at all. ``NULL`` cannot tell them apart, and neither is zero, so a
        rollup that quietly drops them reports pre-cutover work as free — a wrong number
        wearing the shape of a right one. The cutover comes from ``schema_migrations``,
        because the migration lands when production deploys, not when it merged.

        ``since`` bounds every population alike. Passing the cutover itself yields the
        report whose attributed side is complete by construction.
        """
        cutover = self._fetchone(
            "SELECT applied_at FROM schema_migrations WHERE version = %s",
            (RESEARCH_CALL_ATTRIBUTION_VERSION,),
        )
        cutover_at = cutover["applied_at"] if cutover else None

        # LEFT JOIN, not JOIN: the correlation is stamped before dispatch, so a run whose
        # process died mid-chain has real spend and no parent row. An inner join would
        # silently move that spend into the unattributed side, where it does not belong.
        attributed = self._fetchall(
            """
            SELECT c.research_run_id AS run_id,
                   r.household_id AS household_id,
                   c.task AS task,
                   count(*) AS calls,
                   sum(c.cost) AS cost,
                   sum(c.searches_used) AS searches_used
              FROM call_log c
              LEFT JOIN research_run r ON r.run_id = c.research_run_id
             WHERE c.research_run_id IS NOT NULL
               AND (%s::timestamptz IS NULL OR c.at >= %s::timestamptz)
             GROUP BY 1, 2, 3
            """,
            (since, since),
        )
        unattributed_rows = self._fetchall(
            """
            SELECT c.task AS task,
                   CASE WHEN %s::timestamptz IS NULL THEN 'cutover_unknown'
                        WHEN c.at < %s::timestamptz THEN 'pre_cutover'
                        ELSE 'uncorrelated_site' END AS cause,
                   count(*) AS calls,
                   sum(c.cost) AS cost,
                   sum(c.searches_used) AS searches_used
              FROM call_log c
             WHERE c.research_run_id IS NULL
               AND (%s::timestamptz IS NULL OR c.at >= %s::timestamptz)
             GROUP BY 1, 2
            """,
            (cutover_at, cutover_at, since, since),
        )

        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in attributed:
            grouped.setdefault(row["run_id"], []).append(row)
        runs = [
            RunSpend(
                run_id=RunId(run_id),
                household_id=(
                    HouseholdId(rows[0]["household_id"]) if rows[0]["household_id"] else None
                ),
                calls=sum(row["calls"] for row in rows),
                cost=Money(sum((row["cost"] for row in rows), Decimal(0))),
                searches_used=sum(row["searches_used"] for row in rows),
                by_task=tuple(
                    sorted(
                        (
                            TaskSpend(
                                task=TaskKind(row["task"]),
                                calls=row["calls"],
                                cost=Money(row["cost"]),
                                searches_used=row["searches_used"],
                            )
                            for row in rows
                        ),
                        key=lambda spend: (-spend.cost, spend.task.value),
                    )
                ),
            )
            for run_id, rows in grouped.items()
        ]
        runs.sort(key=lambda run: (-run.cost, run.run_id))

        unattributed = [
            UnattributedSpend(
                cause=SpendAttributionCause(row["cause"]),
                task=TaskKind(row["task"]),
                calls=row["calls"],
                cost=Money(row["cost"]),
                searches_used=row["searches_used"],
            )
            for row in unattributed_rows
        ]
        unattributed.sort(key=lambda row: (row.cause.value, -row.cost, row.task.value))

        return ResearchSpendReport(
            cutover_at=cutover_at,
            since=since,
            runs=tuple(runs),
            unattributed=tuple(unattributed),
        )
