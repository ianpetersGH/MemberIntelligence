"""PostgreSQL repeatable research evidence records (ADR-0021, issues #250/#258)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from mip_contracts.education import EducationRecordDetail
from mip_contracts.enums import ClaimCategory
from mip_contracts.errors import EvidenceRecordImmutable
from mip_contracts.evidence import EvidenceRecord, content_equal
from mip_contracts.financial import FinancialRecordDetail
from mip_contracts.ids import HouseholdId
from mip_contracts.regional import RegionalTieDetail

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _record(document: dict[str, Any]) -> EvidenceRecord:
    return EvidenceRecord.model_validate_json(json.dumps(document, default=str))


def _amount_kind(record: EvidenceRecord) -> str | None:
    """Whose amount the record's figure is, for the query surface only (issue #253 §2.2)."""
    detail = record.detail
    if not isinstance(detail, FinancialRecordDetail) or detail.amount_kind is None:
        return None
    return detail.amount_kind.value


def _personal_bridge_supported(record: EvidenceRecord) -> bool:
    """Whether a source stated the person's own interest in the amount (issue #253 §2.1)."""
    detail = record.detail
    return isinstance(detail, FinancialRecordDetail) and detail.personal_bridge_supported


class EvidenceRepo(_PostgresBase):
    """Append and read. The table carries no UPDATE or DELETE grant, so append-only is a
    privilege boundary here and not only a convention in Python."""

    def append_evidence_record(self, record: EvidenceRecord) -> EvidenceRecord:
        existing = self._fetchone(
            "SELECT document FROM research_evidence_record WHERE record_id = %s",
            (record.record_id,),
        )
        if existing is not None:
            stored = _record(existing["document"])
            if not content_equal(stored, record):
                raise EvidenceRecordImmutable(
                    f"evidence record {record.record_id!r} already exists with different "
                    "content; append a superseding record instead of rewriting one"
                )
            return stored
        if record.recorded_at is None:
            # The store stamps the append, exactly as it does for a fact (Tech §2).
            record = record.model_copy(update={"recorded_at": datetime.now(UTC)})
        document = record.model_dump(mode="json")
        with self._write("research"):
            if Path(record.source_url).is_absolute():
                self._lock_vault_provenance(record.source_url)
                if self._fetchone(
                    "SELECT 1 AS found FROM vault_retention_tombstone WHERE vault_path=%s",
                    (str(Path(record.source_url).resolve()),),
                ):
                    raise RuntimeError("vault path is retention-tombstoned")
            self._conn.execute(
                """
                INSERT INTO research_evidence_record (
                    record_id, household_id, person_id, category, run_id, claim_id,
                    record_kind, record_subtype, region_key, institution_key, amount_kind,
                    personal_bridge_supported, temporal_status, subject_attribution,
                    scoring_eligibility, resolution_state, proposition_key,
                    underlying_event_key, qualifies_record_id, supersedes_record_id,
                    recorded_at, document
                ) VALUES (
                    %s, %s, %s, %s::claim_category, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                ON CONFLICT (record_id) DO NOTHING
                """,
                (
                    record.record_id,
                    record.household_id,
                    record.person_id,
                    record.category.value,
                    record.run_id,
                    record.claim_id,
                    record.record_kind.value,
                    # The column is the query surface; the document remains the record.
                    # ``None`` for every record with no domain payload, which is every
                    # record written before #252's query columns existed.
                    str(record.detail.subtype) if record.detail is not None else None,
                    # The regional query surface. ``None`` for every record
                    # that is not a regional tie — a role payload has no region, and the
                    # document-agreement CHECK refuses a column that claims otherwise.
                    record.detail.region_key
                    if isinstance(record.detail, RegionalTieDetail)
                    else None,
                    # The education query surface (issue #256). "Every education record for
                    # this household" is what the coverage report and the per-profile
                    # dossier section both ask for; ``None`` for every record that is not
                    # one, held to the document by the same agreement CHECK.
                    record.detail.institution_key
                    if isinstance(record.detail, EducationRecordDetail)
                    else None,
                    # Issue #253's two columns. ``amount_kind`` says whose
                    # amount the figure is, which ``subject_attribution`` beside it does
                    # not; both stay NULL/FALSE for a role or regional payload and for no
                    # payload at all, and the table's agreement CHECK holds them to the
                    # document.
                    _amount_kind(record),
                    _personal_bridge_supported(record),
                    record.temporal_status.value,
                    record.subject_attribution.value,
                    record.scoring_eligibility.value,
                    record.resolution_state.value,
                    record.proposition_key,
                    record.underlying_event_key,
                    record.qualifies_record_id,
                    record.supersedes_record_id,
                    record.recorded_at,
                    Jsonb(document),
                ),
            )
        return record

    def evidence_records_for(
        self, household: HouseholdId, *, category: ClaimCategory | None = None
    ) -> tuple[EvidenceRecord, ...]:
        if category is None:
            rows = self._fetchall(
                """SELECT document FROM research_evidence_record
                    WHERE household_id = %s
                    ORDER BY recorded_at, record_id""",
                (household,),
            )
        else:
            rows = self._fetchall(
                """SELECT document FROM research_evidence_record
                    WHERE household_id = %s AND category = %s::claim_category
                    ORDER BY recorded_at, record_id""",
                (household, category.value),
            )
        return tuple(_record(row["document"]) for row in rows)


__all__ = ["EvidenceRepo"]
