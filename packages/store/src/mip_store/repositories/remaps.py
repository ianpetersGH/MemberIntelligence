"""PostgreSQL append-only claim-remap audit and confidence-policy reads."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from mip_contracts.confidence import PropositionClass, UndatedConfidencePolicy
from mip_contracts.ids import RunId
from mip_contracts.slot_semantics import ClaimRemapRecord

if TYPE_CHECKING:
    from ._base import _PostgresBase
else:
    _PostgresBase = object


def _record(row: dict[str, Any]) -> ClaimRemapRecord:
    return ClaimRemapRecord(
        remap_id=row["remap_id"],
        run_id=RunId(row["run_id"]),
        claim_id=row["claim_id"],
        from_disposition=row["from_disposition"],
        to_slot=row["to_slot"],
        basis=row["basis"],
        rule_id=row["rule_id"],
        rule_version=row["rule_version"],
        recorded_by=row["recorded_by"],
        decision_ref=row["decision_ref"],
        recorded_at=row["recorded_at"],
    )


class RemapsRepo(_PostgresBase):
    """Persist remap decisions once and expose the active E22 store policy."""

    def append_claim_remap_record(self, record: ClaimRemapRecord) -> ClaimRemapRecord:
        with self._write(record.recorded_by):
            existing = self._fetchone(
                "SELECT * FROM claim_remap_record WHERE remap_id = %s",
                (record.remap_id,),
            )
            if existing is not None:
                stored = _record(existing)
                if stored != record:
                    raise ValueError(
                        f"claim remap {record.remap_id!r} already exists with different content"
                    )
                return stored

            owner = self._fetchone(
                "SELECT 1 AS present FROM research_claim WHERE claim_id = %s AND run_id = %s",
                (record.claim_id, record.run_id),
            )
            if owner is None:
                raise ValueError("claim remap must reference a claim from the same research run")

            self._conn.execute(
                """
                INSERT INTO claim_remap_record(
                    remap_id, run_id, claim_id, from_disposition, to_slot, basis,
                    rule_id, rule_version, recorded_by, decision_ref, recorded_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (remap_id) DO NOTHING
                """,
                (
                    record.remap_id,
                    record.run_id,
                    record.claim_id,
                    record.from_disposition,
                    record.to_slot,
                    record.basis.value,
                    record.rule_id,
                    record.rule_version,
                    record.recorded_by,
                    record.decision_ref,
                    record.recorded_at,
                ),
            )
            stored_row = self._fetchone(
                "SELECT * FROM claim_remap_record WHERE remap_id = %s",
                (record.remap_id,),
            )
            assert stored_row is not None
            stored = _record(stored_row)
            if stored != record:
                raise ValueError(
                    f"claim remap {record.remap_id!r} already exists with different content"
                )
            return stored

    def claim_remap_records_for(self, run_id: RunId) -> tuple[ClaimRemapRecord, ...]:
        rows = self._fetchall(
            """SELECT * FROM claim_remap_record
                 WHERE run_id = %s
                 ORDER BY recorded_at, remap_id""",
            (run_id,),
        )
        return tuple(_record(row) for row in rows)

    def undated_confidence_policy(self) -> UndatedConfidencePolicy:
        rows = self._fetchall(
            """SELECT proposition_class, confidence_cap, policy_version
                 FROM undated_confidence_policy
                 ORDER BY proposition_class"""
        )
        versions = {row["policy_version"] for row in rows}
        if len(versions) != 1:
            raise ValueError("stored undated confidence policy must have one version")
        return UndatedConfidencePolicy(
            caps={
                PropositionClass(row["proposition_class"]): float(row["confidence_cap"])
                for row in rows
            },
            version=versions.pop(),
        )


__all__ = ["RemapsRepo"]
