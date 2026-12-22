"""``ManualSeedAdapter`` — the MVP's only working adapter and its whole data inlet.

The point of building this one adapter properly is the *seam*: every other Tech §2 source
(retail ticketing, CRM, access-control, PMS, roster, deeds, parcels) is the same shape — pull into the
vault, parse to :class:`~mip_contracts.ingest.CanonicalRow`, canonicalise, write. Proving the
seam once with a source the operator controls is cheaper than proving it
seven times against vendor mechanics nobody has seen yet (Architecture E.9).

The path, in order, because the order is the contract:

1. **vault** — the raw file lands immutable and dated *before* it is parsed;
2. **prepare** — a DOB is retained at its stated precision and derives the age-band cache;
3. **source-record identity resolution** — an immutable seed-file identity decides whether
   a re-seed refreshes an existing person; a name key only proposes a candidate match;
4. **slots initialised UNKNOWN** — every applicable slot, at creation, never implicit zero
   (F2.6: "the most likely bug in the whole system");
5. **operator facts** — ``source_kind=operator_seed`` with provenance
   ``{value, source: "operator", as_of, confidence}``;
6. **operator-asserted slot resolutions** — the fact written in step 5 is the ``fact_ref``,
   so an operator assertion is as auditable as a researched one;
7. **candidate event** — for ``kind: candidate`` only, and *not fired here*: the queue's
   single writer is ``entry`` (Architecture C.2), so the composition root supplies the
   hook. ``--kind member`` seeds an exemplar the same way with no event.

An attributed note is persisted beside its source-bound, non-scoring evidence record. It
does not resolve a slot or reach a prompt/render through this ingestion slice.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from mip_contracts.birth_date import age_band_for
from mip_contracts.config import ManualSeedFile
from mip_contracts.domain import (
    NewFact,
    Provenance,
    Slot,
)
from mip_contracts.entry import MANUAL_SEED_SURFACED_BY
from mip_contracts.enums import (
    DateStatus,
    PersonKind,
    ResolvedBy,
    SeedKind,
    SlotState,
    SourceKind,
)
from mip_contracts.identity import SourceRecordRef
from mip_contracts.ids import FactId, HouseholdId, PersonId
from mip_contracts.ingest import CanonicalRow, DateRange, IngestReport, RawBatch
from mip_contracts.note_ingest import (
    NoteImportCheckpoint,
    NoteImportChunk,
    NoteImportReceipt,
)
from mip_contracts.notes import (
    NoteContextKind,
    NoteSourceKind,
    NoteSourceTime,
    NoteSubject,
    effective_note_subject,
)
from mip_contracts.seed_identity import IDENTITY_FACT_PREFIX
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec

from .canonical import (
    MATCH_KEY,
    minimize_seed_document,
    person_key,
)
from .identity import (
    IdentityResolutionStore,
    manual_seed_source_ref,
    resolve_person,
    source_fingerprint,
)
from .notes import build_note_import_entry
from .vault import Vault

#: Every operator-seeded fact carries this. Silence is not absence: the operator not
#: mentioning something has not declared it missing, which is why the adapter's
#: ``completeness`` is ``unestablished`` and never ``complete``.
OPERATOR_SEED_SOURCE_KIND = SourceKind.operator_seed

#: ``source`` on the provenance of every operator-seeded fact (MVP §5.1).
OPERATOR_PROVENANCE_SOURCE = "operator"


def _now() -> datetime:
    return datetime.now(tz=UTC)


# --------------------------------------------------------------------------------------
# The store surface this adapter needs
# --------------------------------------------------------------------------------------


@runtime_checkable
class SeedStore(IdentityResolutionStore, Protocol):
    """The slice of ``store`` the seed path writes through. Every rule it can break —
    supersession, UNKNOWN-at-creation, monotone slots — is enforced on the far side of
    these calls, not here (Architecture E.3)."""

    def append(self, fact: NewFact) -> FactId: ...

    def initialize(self, household: HouseholdId, slots: list[Slot]) -> None: ...

    def resolve(
        self,
        household: HouseholdId,
        slot: str,
        state: SlotState,
        fact_ref: FactId | None,
        resolved_by: ResolvedBy,
    ) -> None: ...

    def link_fact_source_refs(self, fact_id: FactId, refs: list[SourceRecordRef]) -> None: ...

    def transaction(self): ...

    def commit_note_import_chunk(self, chunk: NoteImportChunk): ...

    def note_import_checkpoint(self, source_id: str, namespace: str): ...

    def note_import_receipts(self, replay_id: str) -> tuple[NoteImportReceipt, ...]: ...

    def note_history(self, subject: NoteSubject): ...


# --------------------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CandidateSeed:
    """What the seed path hands the composition root when a queue event is owed.

    ``ingest`` builds no queue row itself: ``candidate_queue`` has exactly one writer and
    it is ``entry``. This dataclass is the handoff, and its existence is why the rule
    survives contact with a CLI that could trivially have broken it.
    """

    household: HouseholdId
    person: PersonId
    fired_at: datetime
    strength: float = 0.5
    surfaced_by: str = MANUAL_SEED_SURFACED_BY


@dataclass
class SeedReceipt:
    """What one seeded document did. The operator's audit view of a single ``mip seed``."""

    household: HouseholdId
    person: PersonId
    label: str
    kind: SeedKind
    vault_path: str
    match_key_used: str = MATCH_KEY
    created: bool = True
    facts_written: list[FactId] = field(default_factory=list)
    slots_initialized: int = 0
    slots_resolved: list[str] = field(default_factory=list)
    candidate: CandidateSeed | None = None
    note_receipts: list[NoteImportReceipt] = field(default_factory=list)

    @property
    def reseeded(self) -> bool:
        """A re-seed updates via supersession; it never overwrites and never duplicates."""
        return not self.created


@dataclass
class SeedRun:
    receipts: list[SeedReceipt] = field(default_factory=list)
    report: IngestReport = field(default_factory=IngestReport)


# --------------------------------------------------------------------------------------
# File loading
# --------------------------------------------------------------------------------------


def parse_document(payload: bytes, *, filename: str = "person.yaml") -> dict[str, Any]:
    """Parse a seed document. YAML when available, JSON always.

    JSON is a subset of YAML, so a ``.json`` seed file is not a second format — it is the
    same format spelled with more punctuation, and it keeps the inlet usable if PyYAML is
    ever unavailable.
    """
    text = payload.decode("utf-8")
    if Path(filename).suffix.lower() == ".json":
        return json.loads(text)
    try:
        import yaml
    except ImportError as exc:  # pragma: no cover - PyYAML is a declared dependency
        raise RuntimeError(
            "PyYAML is required to read a .yaml seed file; a .json seed file needs nothing"
        ) from exc
    loaded = yaml.safe_load(text)
    if not isinstance(loaded, dict):
        raise ValueError(f"{filename}: a seed file is a mapping, not {type(loaded).__name__}")
    return loaded


def load_seed_file(
    payload: bytes,
    *,
    filename: str = "person.yaml",
    today: date | None = None,
    errors: list[str] | None = None,
) -> ManualSeedFile:
    """Parse a typed seed, retaining any DOB at its recorded precision."""
    document = minimize_seed_document(
        parse_document(payload, filename=filename), today=today, errors=errors
    )
    return ManualSeedFile.model_validate(document)


# --------------------------------------------------------------------------------------
# The adapter
# --------------------------------------------------------------------------------------


class ManualSeedAdapter:
    """An :class:`~mip_contracts.ingest.IngestSource` over operator-authored seed files.

    ``completeness`` is ``unestablished`` deliberately and permanently: an operator who did
    not mention a fact has not declared it absent. Declaring this feed ``complete`` would be
    the never-ABSENT rule failing at the front door rather than in the research pass.
    """

    source_id = "manual_seed"
    completeness = "unestablished"

    def __init__(
        self,
        *,
        paths: Sequence[str | Path] = (),
        vault: Vault | None = None,
        inventory: Sequence[SlotSpec] = DEFAULT_SLOT_INVENTORY,
        kind: SeedKind | None = None,
        now: Callable[[], datetime] = _now,
        tenant_id: str = "local",
    ) -> None:
        self.paths = [Path(p) for p in paths]
        self.vault = vault or Vault("vault")
        self.inventory = tuple(inventory)
        #: ``mip seed --kind member`` overrides the file's own ``kind`` (MVP §5.2), so one
        #: file can be seeded either way without being edited.
        self.kind = kind
        self._now = now
        self.tenant_id = tenant_id

    def _read(self, entry: dict[str, Any], *, errors: list[str] | None = None) -> ManualSeedFile:
        seed = load_seed_file(
            entry["text"].encode("utf-8"),
            filename=entry.get("filename", "person.yaml"),
            errors=errors,
        )
        if self.kind is not None and seed.kind is not self.kind:
            seed = seed.model_copy(update={"kind": self.kind})
        return seed

    # -- IngestSource -------------------------------------------------------------------

    def pull(self, window: DateRange) -> RawBatch:
        """Land every configured file in the vault, then return the batch.

        The vault write happens here — before ``parse`` — so a file that fails validation
        is still recoverable and still auditable. ``window`` does not filter a manual seed:
        the operator's act of running the command is the event, so the batch is whatever
        was handed in.
        """
        at = self._now()
        payload: list[dict[str, Any]] = []
        for path in self.paths:
            raw = path.read_bytes()
            vault_path = self.vault.store_file(path, source_id=self.source_id, at=at)
            payload.append(
                {
                    "filename": path.name,
                    # This is transient pull metadata only. ``manual_seed_source_ref``
                    # records a digest of the resolved locator, never this raw path.
                    "source_locator": str(path.resolve()),
                    "vault_path": vault_path,
                    "artifact_checksum": hashlib.sha256(raw).hexdigest(),
                    "text": raw.decode("utf-8"),
                }
            )
        return RawBatch(
            source_id=self.source_id,
            window=window,
            vault_path=self.vault.batch_path(self.source_id, at),
            row_count=len(payload),
            payload=payload,
        )

    def parse(self, raw: RawBatch) -> list[CanonicalRow]:
        """The frozen output contract: canonical rows, one per person and asserted fact."""
        rows: list[CanonicalRow] = []
        for entry in raw.payload:
            seed = self._read(entry)
            person = seed.person
            key = person_key(person.name, person.municipality)
            body: dict[str, Any] = {
                "name": person.name,
                "spouse_name": person.spouse_name,
                "municipality": person.municipality,
                "occupation_hint": person.occupation_hint,
                "disambiguators": [d.value for d in person.disambiguators],
                "kind": seed.kind.value,
                # `notes` is absent by construction: it is vaulted, never canonical.
            }
            if person.phone is not None:
                body["phone"] = person.phone
            if person.email is not None:
                body["email"] = person.email
            if person.birth_date is not None:
                assert person.birth_date_precision is not None
                body["birth_date"] = person.birth_date.isoformat()
                body["birth_date_precision"] = person.birth_date_precision.value
            if person.aliases:
                body["aliases"] = list(person.aliases)
            rows.append(
                CanonicalRow(
                    source_id=self.source_id,
                    source_kind=OPERATOR_SEED_SOURCE_KIND,
                    external_ref=key,
                    age_band=person.age_band,
                    body=body,
                )
            )
            for fact in seed.facts:
                rows.append(
                    CanonicalRow(
                        source_id=self.source_id,
                        source_kind=OPERATOR_SEED_SOURCE_KIND,
                        external_ref=f"{key}#{fact.slot}",
                        body={
                            "slot": fact.slot,
                            "state": fact.state.value,
                            "note": fact.note,
                            "confidence": fact.confidence,
                        },
                    )
                )
        return rows

    # -- the write path -----------------------------------------------------------------

    def seed_into(
        self,
        store: SeedStore,
        *,
        on_candidate: Callable[[CandidateSeed], None] | None = None,
    ) -> SeedRun:
        """Run the whole inlet against ``store`` and return what happened.

        ``on_candidate`` is the queue hook. It is a parameter rather than a call because
        ``candidate_queue``'s single writer is ``entry``, and ``ingest`` importing ``entry``
        to fire one event would trade the whole component boundary for four lines.
        """
        window_end = self._now().date()
        batch = self.pull(DateRange(start=window_end, end=window_end))
        run = SeedRun()
        run.report.rows = batch.row_count

        for entry in batch.payload:
            seed = self._read(entry, errors=run.report.errors)
            with store.transaction():
                receipt = self._seed_one(
                    store,
                    seed,
                    vault_path=entry["vault_path"],
                    source_locator=entry["source_locator"],
                    artifact_checksum=entry["artifact_checksum"],
                )
            run.receipts.append(receipt)
            if receipt.candidate is not None and on_candidate is not None:
                on_candidate(receipt.candidate)

        run.report.fill_rates = _fill_rates(run.receipts)
        return run

    # -- internals ----------------------------------------------------------------------

    def _seed_one(
        self,
        store: SeedStore,
        seed: ManualSeedFile,
        *,
        vault_path: str,
        source_locator: str,
        artifact_checksum: str,
    ) -> SeedReceipt:
        person = seed.person
        label = f"{person.name} Household"

        now = self._now()

        # 3/4 — immutable source linkage decides the canonical spine.  Name+municipality
        # is only a candidate proposal; the resolver creates a hold instead of reusing an
        # existing derived identity when distinguishing fields conflict.
        primary_ref = manual_seed_source_ref(
            source_locator=source_locator,
            name=person.name,
            municipality=person.municipality,
            age_band=person.age_band,
            spouse_name=person.spouse_name,
            observed_at=now,
        )
        primary = resolve_person(
            store,
            ref=primary_ref,
            full_name=person.name,
            municipality=person.municipality,
            age_band=person.age_band,
            spouse_name=person.spouse_name,
            kind=PersonKind.member if seed.kind is SeedKind.member else PersonKind.candidate,
            label=label,
            applicable={spec.slot_name for spec in self.inventory},
            name_variants=person.aliases,
        )
        household = primary.household_id
        person_id = primary.person_id
        receipt = SeedReceipt(
            household=household,
            person=person_id,
            label=label,
            kind=seed.kind,
            vault_path=vault_path,
            created=primary.created,
            slots_initialized=len(self.inventory) if primary.created else 0,
        )

        if person.spouse_name:
            spouse_ref = primary_ref.model_copy(
                update={
                    "upstream_id": f"{primary_ref.upstream_id}:spouse",
                    "payload_fingerprint": source_fingerprint(
                        name=person.spouse_name,
                        municipality=person.municipality,
                        age_band=None,
                        spouse_name=person.name,
                    ),
                }
            )
            resolve_person(
                store,
                ref=spouse_ref,
                full_name=person.spouse_name,
                municipality=person.municipality,
                age_band=None,
                spouse_name=person.name,
                kind=PersonKind.household_member,
                label=label,
                applicable={spec.slot_name for spec in self.inventory},
                new_household=household,
            )

        # 5 — the identity anchors, as operator-seeded facts.
        for category, value in _identity_values(seed).items():
            detail: dict[str, Any] = {}
            if category == "birth_date":
                assert person.birth_date_precision is not None
                detail = {
                    "precision": person.birth_date_precision.value,
                    "verified_by": OPERATOR_PROVENANCE_SOURCE,
                }
            fact_id = store.append(
                _operator_fact(
                    household=household,
                    person=person_id,
                    category=f"{IDENTITY_FACT_PREFIX}{category}",
                    value=value,
                    at=now,
                    confidence=0.9,
                    detail=detail,
                )
            )
            receipt.facts_written.append(fact_id)
            store.link_fact_source_refs(fact_id, [primary_ref])

        # A verified date owns the derived age-band cache. Read the persisted Person first
        # and replace only that one field so aliases, spouse and later source enrichment
        # cannot be reset by this write.
        if person.birth_date is not None:
            assert person.birth_date_precision is not None
            persisted_person = store.person_by_id(person_id)
            if persisted_person is None:
                raise ValueError(f"seeded person disappeared before age-band update: {person_id}")
            derived_band = age_band_for(
                person.birth_date,
                on=now.date(),
                precision=person.birth_date_precision,
            )
            if persisted_person.age_band != derived_band:
                store.update_person_from_source(
                    persisted_person.model_copy(
                        update={"age_band": derived_band, "updated_at": now}
                    )
                )

        # 5/6 — operator-asserted facts, then the slot resolutions that cite them.
        for asserted in seed.facts:
            fact_id = store.append(
                _operator_fact(
                    household=household,
                    person=person_id,
                    category=asserted.slot,
                    value=asserted.state.value,
                    at=now,
                    confidence=asserted.confidence,
                    note=asserted.note,
                )
            )
            receipt.facts_written.append(fact_id)
            store.link_fact_source_refs(fact_id, [primary_ref])
            store.resolve(
                household,
                asserted.slot,
                asserted.state,
                fact_id,
                # Operator-seeded evidence is deterministic-tier: it never sets
                # research_contributed, which is what keeps the research-free backtest
                # variant honest (F4.9).
                ResolvedBy.deterministic,
            )
            receipt.slots_resolved.append(asserted.slot)

        if seed.notes is not None:
            raw_note = seed.notes
            source_revision = hashlib.sha256(raw_note.encode("utf-8")).hexdigest()
            replay_digest = hashlib.sha256(
                "".join(
                    (
                        f"{len(primary_ref.upstream_id.encode('utf-8'))}:{primary_ref.upstream_id};",
                        f"{len(source_revision)}:{source_revision};",
                        f"{len(artifact_checksum)}:{artifact_checksum};",
                    )
                ).encode("utf-8")
            ).hexdigest()
            replay_id = f"manual-note-{replay_digest}"
            subject = effective_note_subject(
                store,
                household_id=household,
            )
            entry = build_note_import_entry(
                replay_id=replay_id,
                source_id=self.source_id,
                row_ordinal=0,
                tenant_id=self.tenant_id,
                namespace="manual_seed",
                source_record_id=primary_ref.upstream_id,
                source_revision=source_revision,
                raw_statement=raw_note,
                raw_statement_ref=vault_path,
                subject=subject,
                recorded_at=now,
                source_kind=NoteSourceKind.operator,
                asserted_time=NoteSourceTime(),
                context_kind=NoteContextKind.other,
            )
            existing_note = next(
                (
                    note
                    for note in store.note_history(subject).revisions
                    if note.note_id == entry.note.note_id
                ),
                None,
            )
            if existing_note is not None:
                entry = entry.model_copy(update={"note": existing_note})
            checkpoint = store.note_import_checkpoint(self.source_id, "manual_seed")
            if (
                checkpoint is not None
                and checkpoint.replay_id == replay_id
                and checkpoint.artifact_checksum == artifact_checksum
                and checkpoint.through_row_ordinal == 0
            ):
                receipt.note_receipts.extend(store.note_import_receipts(replay_id))
            else:
                generation = 1 if checkpoint is None else checkpoint.generation + 1
                next_checkpoint = NoteImportCheckpoint(
                    source_id=self.source_id,
                    namespace="manual_seed",
                    generation=generation,
                    replay_id=replay_id,
                    artifact_checksum=artifact_checksum,
                    through_row_ordinal=0,
                    advanced_at=now,
                )
                note_result = store.commit_note_import_chunk(
                    NoteImportChunk(
                        source_id=self.source_id,
                        namespace="manual_seed",
                        replay_id=replay_id,
                        artifact_checksum=artifact_checksum,
                        expected_checkpoint_generation=generation - 1,
                        entries=(entry,),
                        checkpoint=next_checkpoint,
                    )
                )
                receipt.note_receipts.extend(note_result.receipts)

        # 7 — a candidate owes a queue event; an exemplar member owes none (MVP step 3).
        if seed.kind is SeedKind.candidate:
            receipt.candidate = CandidateSeed(household=household, person=person_id, fired_at=now)
        return receipt


def _identity_values(seed: ManualSeedFile) -> dict[str, Any]:
    person = seed.person
    values: dict[str, Any] = {
        "name": person.name,
        "municipality": person.municipality,
        "age_band": person.age_band,
    }
    if person.spouse_name:
        values["spouse_name"] = person.spouse_name
    if person.occupation_hint:
        values["occupation_hint"] = person.occupation_hint
    if person.disambiguators:
        values["disambiguators"] = [d.value for d in person.disambiguators]
    if person.street_address:
        values["street_address"] = person.street_address
    if person.phone:
        values["phone"] = person.phone
    if person.email:
        values["email"] = person.email
    if person.birth_date:
        values["birth_date"] = person.birth_date.isoformat()
    if person.aliases:
        values["aliases"] = list(person.aliases)
    return values


def _operator_fact(
    *,
    household: HouseholdId,
    person: PersonId | None,
    category: str,
    value: Any,
    at: datetime,
    confidence: float,
    note: str | None = None,
    detail: dict[str, Any] | None = None,
) -> NewFact:
    """``{value, source, as_of, confidence}`` on every fact — Tenet 4, F2.6.

    ``date_status`` is ``dated`` with ``source_date`` set to the seeding date, because an
    operator assertion genuinely *is* dated: it is as-of the day the operator made it. The
    undated-confidence cap (F3.18) exists for sources that carry no date, not for a person
    telling you something today.
    """
    return NewFact(
        household_id=household,
        person_id=person,
        category=category,
        body={
            "value": value,
            "note": note,
            **(detail or {}),
            "provenance": Provenance(
                value=value,
                source=OPERATOR_PROVENANCE_SOURCE,
                as_of=at,
                confidence=confidence,
            ).model_dump(mode="json"),
        },
        source_kind=OPERATOR_SEED_SOURCE_KIND,
        source_ref="manual_seed",
        confidence=confidence,
        source_date=at.date(),
        date_status=DateStatus.dated,
        created_by="ingest:manual_seed",
    )


def _fill_rates(receipts: list[SeedReceipt]) -> dict[str, float]:
    """Per-run fill rate: the share of applicable slots an operator seed actually resolved.

    It will be low, and that is the MVP working: most slots stay UNKNOWN until the
    waterfall exists (MVP §6). Logging it from day one is what makes "low" legible.
    """
    live = [r for r in receipts if r.slots_initialized]
    if not live:
        return {}
    resolved = sum(len(r.slots_resolved) for r in live)
    applicable = sum(r.slots_initialized for r in live)
    return {"slots_resolved": resolved / applicable}


__all__ = [
    "IDENTITY_FACT_PREFIX",
    "OPERATOR_PROVENANCE_SOURCE",
    "OPERATOR_SEED_SOURCE_KIND",
    "CandidateSeed",
    "ManualSeedAdapter",
    "SeedReceipt",
    "SeedRun",
    "SeedStore",
    "load_seed_file",
    "parse_document",
]
