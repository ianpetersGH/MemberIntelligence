"""Bounded, zero-provider recovery for evidence held by retired #616 rules."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from mip_contracts.config import ManualSeedFile
from mip_contracts.ids import HouseholdId
from mip_contracts.notes import NoteSubject, NoteSubjectKind, note_subject_lineage

RULE_VERSION = "e616-v1"
DISPOSITIONS = ("recovered", "unchanged", "unsupported", "irrecoverable")
SOURCES = ("contact_claim", "ambiguous_claim", "relative_attribution", "raw_hit")


@dataclass(frozen=True)
class HandoffScan:
    """Population owned by another issue, including whether it was actually inventoried."""

    count: int | None
    available: bool
    detail: str


class HeldEvidenceOwnerUnavailable(ValueError):
    """A historical profile run no longer has a valid current owner."""


@dataclass(frozen=True)
class ReprocessRow:
    key: str
    source: str
    disposition: str
    reason: str = ""


@dataclass(frozen=True)
class ReprocessReport:
    rule_version: str
    checkpoint_id: str
    dry_run: bool
    recovered: int
    unchanged: int
    unsupported: int
    irrecoverable: int
    by_source: Mapping[str, Mapping[str, int]]
    handed_to: Mapping[str, int | None]
    handoff_coverage: Mapping[str, Mapping[str, Any]]
    population_coverage: Mapping[str, Mapping[str, Any]]
    processed_items: int

    def json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))


@dataclass
class _Checkpoint:
    checkpoint_id: str
    scope: str
    inventory_fingerprint: str
    recovered_at: datetime
    rows: dict[str, ReprocessRow] = field(default_factory=dict)


class HeldEvidenceReprocessor:
    """Reprocess the frozen held populations with only current pure domain code."""

    def __init__(
        self,
        *,
        store: Any,
        research_pass_factory: Callable[[Any], Any],
        match_hit: Callable[..., list[Any]],
        classify_and_route: Callable[..., Any],
        note_scan: HandoffScan,
        retrieval_scan: HandoffScan,
        clock: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
        after_write: Callable[[str], None] | None = None,
    ) -> None:
        self.store = store
        self.research_pass_factory = research_pass_factory
        self.match_hit = match_hit
        self.classify_and_route = classify_and_route
        self.note_scan = note_scan
        self.retrieval_scan = retrieval_scan
        self.clock = clock
        self.after_write = after_write or (lambda _key: None)

    def run(
        self,
        *,
        household: HouseholdId | None = None,
        dry_run: bool = False,
        checkpoint_path: Path | None = None,
    ) -> ReprocessReport:
        scope = str(household or "all")
        households = (
            [household] if household is not None else sorted(self.store.list_households(), key=str)
        )
        runs = [
            run
            for household_id in households
            for run in sorted(
                self.store.research_runs_for_household(household_id),
                key=lambda row: str(row.run_id),
            )
        ]
        held_hits = self.store.held_raw_hits()
        population_keys = _held_population_keys(self.store, runs, held_hits)
        inventory = _inventory_fingerprint(runs, held_hits, scope, population_keys)
        checkpoint = self._load_checkpoint(
            checkpoint_path,
            scope,
            inventory,
            population_keys,
            dry_run=dry_run,
        )
        if not dry_run and checkpoint_path is not None and not checkpoint_path.exists():
            # Persist the real recovery instant before the first data write. A crash after
            # a store commit but before its row cursor advances must resume with this same
            # instant rather than inventing a later timestamp for the remaining rows.
            self._save_checkpoint(checkpoint_path, checkpoint, {})
        # A checkpoint preserves the stable execution receipt. It is never authority to
        # skip a source row; every current output is re-read and verified on resume.
        rows: dict[str, ReprocessRow] = {}
        for run in runs:
            item_key = f"run:{run.run_id}"
            try:
                pass_ = self.research_pass_factory(run)
                outcome = pass_.recover_held_claims(
                    run.run_id,
                    decision_ref=checkpoint.checkpoint_id,
                    recovered_at=checkpoint.recovered_at,
                    dry_run=dry_run,
                )
                produced = {
                    f"{item_key}:{row.claim_id}": ReprocessRow(
                        key=f"{item_key}:{row.claim_id}",
                        source=row.population,
                        disposition=row.disposition,
                        reason=row.reason,
                    )
                    for row in outcome.rows
                }
            except HeldEvidenceOwnerUnavailable as exc:
                produced = self._unsupported_owner_rows(run, item_key, str(exc))
            rows = {key: value for key, value in rows.items() if not key.startswith(f"{item_key}:")}
            if not dry_run:
                self.after_write(item_key)
                rows.update(produced)
                self._save_checkpoint(checkpoint_path, checkpoint, rows)
            else:
                rows.update(produced)

        existing_events = {str(event.match_id) for event in self.store.events_for_digest()}
        for hit in held_hits:
            item_key = f"raw_hit:{hit.hit_id}"
            stored_all = self.store.matches_for_hit(hit.hit_id)
            stored_in_scope = [
                match
                for match in stored_all
                if household is None
                or self.store.effective_household_for_person(match.person_id) == household
            ]
            current, refusal_disposition, refusal = self._current_raw_hit(hit)
            if refusal:
                if household is not None and not stored_in_scope:
                    rows.pop(item_key, None)
                    continue
                row = ReprocessRow(item_key, "raw_hit", refusal_disposition, refusal)
                rows[item_key] = row
                if not dry_run:
                    self._save_checkpoint(checkpoint_path, checkpoint, rows)
                continue
            assert current is not None
            planned = self.match_hit(current, store=self.store, persist=False)
            if household is not None:
                planned = [
                    match
                    for match in planned
                    if self.store.effective_household_for_person(match.person_id) == household
                ]
            if household is not None and not planned and not stored_in_scope:
                rows.pop(item_key, None)
                continue
            stored = {str(match.match_id): match for match in stored_all}
            for match in planned:
                existing = stored.get(str(match.match_id))
                if (existing is None or not _same_match_decision(existing, match)) and not dry_run:
                    stable = match.model_copy(
                        update={
                            "confirmed_at": checkpoint.recovered_at
                            if match.state.value == "confirmed"
                            else None
                        }
                    )
                    self.store.record_match(stable)
                if match.state.value == "confirmed" and str(match.match_id) not in existing_events:
                    event = self.classify_and_route(current, match, store=self.store, persist=False)
                    if event is not None and not dry_run:
                        persisted = self.classify_and_route(
                            current, match, store=self.store, persist=True
                        )
                        if persisted is not None:
                            existing_events.add(str(match.match_id))
            row = ReprocessRow(
                key=item_key,
                source="raw_hit",
                disposition="recovered" if planned else "unchanged",
                reason="" if planned else "current_matcher_produced_no_output",
            )
            if not dry_run:
                self.after_write(item_key)
                rows[item_key] = row
                self._save_checkpoint(checkpoint_path, checkpoint, rows)
            else:
                rows[item_key] = row

        history_scan = self._raw_history_scan(household)
        return _report(checkpoint, rows, dry_run, self.note_scan, self.retrieval_scan, history_scan)

    def _unsupported_owner_rows(
        self, run: Any, item_key: str, reason: str
    ) -> dict[str, ReprocessRow]:
        populations: dict[Any, str] = {}
        for claim in run.claims:
            if claim.quarantine_reason == "contact_detail_present":
                populations[claim.claim_id] = "contact_claim"
            elif claim.quarantine_reason == "category_ambiguous_without_slot":
                populations[claim.claim_id] = "ambiguous_claim"
        for record in self.store.evidence_records_for(run.household_id):
            if (
                record.run_id == run.run_id
                and record.attachment_reason == "claim_attributes_to_relative_not_subject"
                and record.subject_attribution.value == "other"
                and record.supersedes_record_id is None
            ):
                populations[record.claim_id] = "relative_attribution"
        return {
            f"{item_key}:{claim_id}": ReprocessRow(
                key=f"{item_key}:{claim_id}",
                source=population,
                disposition="unsupported",
                reason=reason,
            )
            for claim_id, population in populations.items()
        }

    def _current_raw_hit(self, hit: Any) -> tuple[Any | None, str, str]:
        has_event = hit.upstream_event_id is not None
        has_revision = hit.upstream_revision_id is not None
        if not has_event and not has_revision:
            if hit.operation != "upsert":
                return None, "unsupported", "source_revision_lineage_unavailable"
            # Legacy snapshots predate the recorded-feed revision contract.  A plain
            # upsert with no source identity is the complete retained object; it can be
            # re-matched, but a correction/deletion cannot be ordered safely.
            return hit, "", ""
        if has_event != has_revision:
            return None, "unsupported", "source_revision_lineage_incomplete"
        revisions = [
            row
            for row in self.store.recorded_feed_revisions(hit.feed_id)
            if row.upstream_event_id == hit.upstream_event_id
        ]
        if not revisions:
            return None, "unsupported", "source_revision_ledger_unavailable"
        superseded = {
            row.supersedes_revision_id
            for row in revisions
            if row.supersedes_revision_id is not None
        }
        heads = [row for row in revisions if row.upstream_revision_id not in superseded]
        if len(heads) != 1:
            return None, "unsupported", "source_revision_head_ambiguous"
        head = heads[0]
        if head.upstream_revision_id != hit.upstream_revision_id:
            return None, "unchanged", "superseded_source_revision"
        if head.operation == "deletion":
            return None, "unchanged", "current_source_revision_deleted"
        if (
            head.source_url != hit.url
            or head.title != hit.title
            or head.body_snippet != hit.body_snippet
            or head.published_at != hit.published_at
            or head.incident_location != hit.incident_location
            or head.operation != hit.operation
            or head.dnt_class != hit.dnt_class
        ):
            return None, "unsupported", "source_revision_content_mismatch"
        return hit, "", ""

    def _raw_history_scan(self, household: HouseholdId | None) -> HandoffScan:
        if household is not None:
            return HandoffScan(
                None,
                False,
                "aggregate raw-hit removal history has no household association",
            )
        reader = getattr(self.store, "unavailable_evidence", None)
        if not callable(reader):
            return HandoffScan(None, False, "historical unavailability inventory is not exposed")
        unavailable = sum(
            row.unavailable_count for row in reader() if row.subject_kind == "raw_hit"
        )
        return HandoffScan(unavailable, True, "retention unavailability inventory read")

    def _load_checkpoint(
        self,
        path: Path | None,
        scope: str,
        inventory: str,
        allowed_keys: set[str],
        *,
        dry_run: bool,
    ) -> _Checkpoint:
        digest = hashlib.sha256(f"{RULE_VERSION}\x1f{scope}\x1f{inventory}".encode()).hexdigest()[
            :16
        ]
        checkpoint_id = f"held-evidence-{digest}"
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("reprocessing clock must return an aware datetime")
        if path is None or dry_run or not path.exists():
            return _Checkpoint(checkpoint_id, scope, inventory, now)
        payload = json.loads(path.read_text(encoding="utf-8"))
        if (
            payload.get("rule_version") != RULE_VERSION
            or payload.get("scope") != scope
            or payload.get("inventory_fingerprint") != inventory
            or payload.get("checkpoint_id") != checkpoint_id
        ):
            raise ValueError("checkpoint rule version, scope, or source inventory does not match")
        raw_rows = payload.get("rows", {})
        if not isinstance(raw_rows, dict):
            raise ValueError("checkpoint rows must be an object")
        parsed = {key: ReprocessRow(**value) for key, value in raw_rows.items()}
        if any(
            key != row.key
            or key not in allowed_keys
            or row.source not in SOURCES
            or row.disposition not in DISPOSITIONS
            for key, row in parsed.items()
        ):
            raise ValueError("checkpoint contains an invalid recovery row")
        recovered_at = datetime.fromisoformat(payload["recovered_at"])
        if recovered_at.tzinfo is None or recovered_at.utcoffset() is None:
            raise ValueError("checkpoint recovered_at must be timezone-aware")
        return _Checkpoint(
            checkpoint_id=str(payload["checkpoint_id"]),
            scope=scope,
            inventory_fingerprint=inventory,
            recovered_at=recovered_at,
            rows=parsed,
        )

    @staticmethod
    def _save_checkpoint(
        path: Path | None, checkpoint: _Checkpoint, rows: Mapping[str, ReprocessRow]
    ) -> None:
        if path is None:
            return
        payload = {
            "rule_version": RULE_VERSION,
            "checkpoint_id": checkpoint.checkpoint_id,
            "scope": checkpoint.scope,
            "inventory_fingerprint": checkpoint.inventory_fingerprint,
            "recovered_at": checkpoint.recovered_at.isoformat(),
            "rows": {key: asdict(value) for key, value in sorted(rows.items())},
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
        temporary.write_text(
            json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)


def _report(
    checkpoint: _Checkpoint,
    rows: Mapping[str, ReprocessRow],
    dry_run: bool,
    note_scan: HandoffScan,
    retrieval_scan: HandoffScan,
    history_scan: HandoffScan,
) -> ReprocessReport:
    by_source = {
        source: {
            disposition: sum(
                row.source == source and row.disposition == disposition for row in rows.values()
            )
            for disposition in DISPOSITIONS
        }
        for source in SOURCES
    }
    totals = {
        disposition: sum(row.disposition == disposition for row in rows.values())
        for disposition in DISPOSITIONS
    }
    unavailable_raw = history_scan.count if history_scan.available else None
    if unavailable_raw is not None:
        by_source["raw_hit"]["irrecoverable"] += unavailable_raw
        totals["irrecoverable"] += unavailable_raw
    return ReprocessReport(
        rule_version=RULE_VERSION,
        checkpoint_id=checkpoint.checkpoint_id,
        dry_run=dry_run,
        recovered=totals["recovered"],
        unchanged=totals["unchanged"],
        unsupported=totals["unsupported"],
        irrecoverable=totals["irrecoverable"],
        by_source=by_source,
        handed_to={"#598": note_scan.count, "#617": retrieval_scan.count},
        handoff_coverage={
            "#598": asdict(note_scan),
            "#617": asdict(retrieval_scan),
        },
        population_coverage={
            "claim_history": asdict(
                HandoffScan(
                    None,
                    False,
                    "deleted or unreadable research runs have no historical inventory",
                )
            ),
            "raw_hit_history": asdict(history_scan),
        },
        processed_items=len(rows),
    )


def _held_population_keys(store: Any, runs: list[Any], held_hits: tuple[Any, ...]) -> set[str]:
    keys = {f"raw_hit:{hit.hit_id}" for hit in held_hits}
    evidence_by_household: dict[Any, tuple[Any, ...]] = {}
    for run in runs:
        if run.household_id not in evidence_by_household:
            evidence_by_household[run.household_id] = tuple(
                store.evidence_records_for(run.household_id)
            )
        evidence = evidence_by_household[run.household_id]
        superseded_evidence_ids = {
            row.supersedes_record_id for row in evidence if row.supersedes_record_id is not None
        }
        evidence_claims = {
            row.claim_id
            for row in evidence
            if row.run_id == run.run_id
            and row.attachment_reason == "claim_attributes_to_relative_not_subject"
            and row.subject_attribution.value == "other"
            and row.supersedes_record_id is None
            and row.record_id not in superseded_evidence_ids
        }
        audited_claims = {
            row.claim_id
            for row in store.claim_remap_records_for(run.run_id)
            if row.basis.value == "reprocess" and row.rule_version == RULE_VERSION
        }
        keys.update(
            f"run:{run.run_id}:{claim.claim_id}"
            for claim in run.claims
            if getattr(claim, "quarantine_reason", None)
            in {"contact_detail_present", "category_ambiguous_without_slot"}
            or claim.claim_id in evidence_claims
            or claim.claim_id in audited_claims
        )
    return keys


def _inventory_fingerprint(
    runs: list[Any], held_hits: tuple[Any, ...], scope: str, population_keys: set[str]
) -> str:
    claim_fields = (
        "claim_id",
        "claim",
        "source_url",
        "source_date",
        "date_status",
        "category",
        "state",
        "confidence",
        "anchors",
    )
    hit_fields = (
        "hit_id",
        "feed_id",
        "url",
        "title",
        "body_snippet",
        "published_at",
        "fetched_at",
        "incident_location",
        "dnt_class",
        "dedupe_hash",
        "upstream_event_id",
        "upstream_revision_id",
        "operation",
    )
    payload = {
        "scope": scope,
        "population_keys": sorted(population_keys),
        "runs": [
            {
                "run_id": str(run.run_id),
                "household_id": str(run.household_id),
                "profile_id": str(getattr(run, "profile_id", None) or ""),
                "person_id": str(getattr(run, "person_id", None) or ""),
                "identity_status": str(getattr(run, "identity_status", "")),
                "review_state": str(getattr(run, "review_state", "")),
                "outcome": str(getattr(run, "outcome", "")),
                "claims": [
                    {field: getattr(claim, field, None) for field in claim_fields}
                    for claim in run.claims
                ],
            }
            for run in runs
        ],
        "held_hits": [
            {field: getattr(hit, field, None) for field in hit_fields} for hit in held_hits
        ],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _same_match_decision(left: Any, right: Any) -> bool:
    fields = (
        "match_id",
        "hit_id",
        "person_id",
        "household_id",
        "score",
        "anchors_hit",
        "state",
        "confirmed_by",
    )
    return all(getattr(left, field) == getattr(right, field) for field in fields)


def scan_manual_seed_notes(
    *, vault: Any, store: Any, household: HouseholdId | None = None
) -> HandoffScan:
    """Count note-bearing manual-seed artifacts not represented in note history."""
    if household is not None:
        return HandoffScan(
            None,
            False,
            "unimported vault notes have no safe household association for scoped recovery",
        )
    try:
        paths = tuple(
            path
            for path in vault.expired_paths(before=datetime.max.replace(tzinfo=UTC))
            if "manual_seed" in path.relative_to(vault.root.resolve()).parts
        )
        imported_refs: set[str] = set()
        for household_id in store.list_households():
            subjects = [
                NoteSubject(
                    kind=NoteSubjectKind.household,
                    household_id=household_id,
                    effective_owner_version=1,
                )
            ]
            for profile in store.profiles_for_household(household_id):
                if (
                    store.profile_for_person(household_id, profile.person_id) == profile
                    and store.supersession_for(profile.profile_id) is None
                ):
                    subjects.extend(note_subject_lineage(store, current_profile=profile))
            for subject in subjects:
                for note in store.note_history(subject).revisions:
                    imported_refs.add(note.source.raw_statement_ref)
                    imported_refs.add(str(Path(note.source.raw_statement_ref).resolve()))
        count = 0
        for path in paths:
            raw = vault.read(path).decode("utf-8")
            payload = yaml.safe_load(raw)
            seed = ManualSeedFile.model_validate(payload)
            if seed.notes is None:
                continue
            if str(path) in imported_refs or str(path.resolve()) in imported_refs:
                continue
            count += 1
        return HandoffScan(count, True, "public vault inventory and note histories read")
    except Exception as exc:  # noqa: BLE001 - unavailable coverage is reportable state
        return HandoffScan(None, False, f"manual-seed inventory unavailable: {type(exc).__name__}")


def scan_retrieval_quarantine(open_store: Callable[[], Any] | None) -> HandoffScan:
    """Read the dedicated retrieval store when it is explicitly configured."""
    if open_store is None:
        return HandoffScan(None, False, "dedicated retrieval database is not configured")
    retrieval = None
    try:
        retrieval = open_store()
        return HandoffScan(
            int(retrieval.quarantine_total()),
            True,
            "dedicated retrieval quarantine inventory read",
        )
    except Exception as exc:  # noqa: BLE001 - unavailable coverage is reportable state
        return HandoffScan(None, False, f"retrieval inventory unavailable: {type(exc).__name__}")
    finally:
        close = getattr(retrieval, "close", None)
        if callable(close):
            close()


__all__ = [
    "DISPOSITIONS",
    "RULE_VERSION",
    "SOURCES",
    "HandoffScan",
    "HeldEvidenceOwnerUnavailable",
    "HeldEvidenceReprocessor",
    "ReprocessReport",
    "ReprocessRow",
    "scan_manual_seed_notes",
    "scan_retrieval_quarantine",
]
