"""``ingest`` — sources, vault, identity spine (Architecture B.4).

**Depth: THIN+** (Phase 4.1). Manual seed and the territorial public-record area pull are
real adapters; both run the shared vault-first ingest shape.

Manual seed runs the whole ingest path rather than a shortcut of it:
vault copy → DOB minimisation → canonical person + household →
applicable slots initialised UNKNOWN → operator facts with ``source_kind=operator_seed`` →
operator-asserted slot resolutions citing those facts → a candidate handoff for ``entry``.
Attributed manual notes and supported CSV/JSON mappings also enter the append-only note
history with row receipts; they remain non-scoring context until later qualification.

Every remaining Tech §2 adapter stays a planned registry entry (Architecture G.2).
Cadence stays out of this component; Phase 4.7 composes the callable territorial service.
"""

from __future__ import annotations

from mip_contracts.errors import NotInMVP
from mip_contracts.ingest import IngestReport

from .canonical import (
    AGE_BANDS,
    MATCH_KEY,
    FutureDOBError,
    age_band_for_dob,
    household_id_for,
    minimize_person,
    minimize_seed_document,
    normalize_name,
    person_id_for,
    person_key,
)
from .evaluation import EvaluationSeedMaterializer
from .feeds import DeedFeedAdapter, ParcelFeedAdapter, TerritorialIngest
from .note_recovery import (
    LegacyNoteRecoveryService,
    LegacyNoteRecoveryStore,
    ManualSeedLegacyRawNoteReader,
)
from .notes import NoteImportRun, NoteImportService, build_note_import_entry
from .retrieval_retention import run_retrieval_retention
from .retrieval_vault import (
    RAW_ARTIFACT_RECORD_SCHEMA,
    RETRIEVAL_ADMITTED_NAMESPACE,
    RETRIEVAL_RAW_NAMESPACE,
    RETRIEVAL_VAULT_EPOCH,
    RETRIEVAL_VAULT_NAMESPACES,
    RETRIEVAL_VAULT_ROOT_ENV,
    RetrievalRawSinkError,
    RetrievalVaultArtifactMetadata,
    RetrievalVaultSink,
    is_retrieval_vault_path,
)
from .seed import (
    IDENTITY_FACT_PREFIX,
    OPERATOR_PROVENANCE_SOURCE,
    OPERATOR_SEED_SOURCE_KIND,
    CandidateSeed,
    ManualSeedAdapter,
    SeedReceipt,
    SeedRun,
    SeedStore,
    load_seed_file,
)
from .source_chassis import CaptureService, ReplayService, approve_mapping
from .source_mapping import diff_mappings, lint_mapping, propose_mapping
from .source_profile import PARSER_VERSION, parser_version_for_bounds, profile_rows
from .source_redaction import redact_file, redact_rows
from .vault import Vault

#: Adapter registry. Every other Tech §2 adapter (retail ticketing, CRM, access-control, PMS, roster,
#: deeds, parcels) is a registry entry, not a pipeline change (Architecture G.2).
ADAPTER_REGISTRY: dict[str, type] = {
    ManualSeedAdapter.source_id: ManualSeedAdapter,
    DeedFeedAdapter.source_id: DeedFeedAdapter,
    ParcelFeedAdapter.source_id: ParcelFeedAdapter,
}

#: Tech §2's adapter roster, named as data so the shape of what is missing is visible.
PLANNED_ADAPTERS: tuple[str, ...] = (
    "retail_ticketing",
    "crm",
    "access_scan",
    "pms",
    "roster",
)


def run_nightly(sources: list[str] | None = None) -> IngestReport:
    raise NotInMVP("ingest.run_nightly", "post-MVP on-ramp #3 (CRM adapter + detectors)")


def run_monthly_property() -> IngestReport:
    raise NotInMVP("ingest.run_monthly_property", "post-MVP on-ramp #6 (property tiers)")


__all__ = [
    "ADAPTER_REGISTRY",
    "AGE_BANDS",
    "FutureDOBError",
    "IDENTITY_FACT_PREFIX",
    "MATCH_KEY",
    "OPERATOR_PROVENANCE_SOURCE",
    "OPERATOR_SEED_SOURCE_KIND",
    "PLANNED_ADAPTERS",
    "CandidateSeed",
    "CaptureService",
    "DeedFeedAdapter",
    "EvaluationSeedMaterializer",
    "ManualSeedAdapter",
    "LegacyNoteRecoveryService",
    "LegacyNoteRecoveryStore",
    "ManualSeedLegacyRawNoteReader",
    "NoteImportRun",
    "NoteImportService",
    "ParcelFeedAdapter",
    "PARSER_VERSION",
    "parser_version_for_bounds",
    "RAW_ARTIFACT_RECORD_SCHEMA",
    "RETRIEVAL_ADMITTED_NAMESPACE",
    "RETRIEVAL_RAW_NAMESPACE",
    "RETRIEVAL_VAULT_EPOCH",
    "RETRIEVAL_VAULT_ROOT_ENV",
    "RETRIEVAL_VAULT_NAMESPACES",
    "ReplayService",
    "RetrievalRawSinkError",
    "RetrievalVaultArtifactMetadata",
    "RetrievalVaultSink",
    "SeedReceipt",
    "SeedRun",
    "SeedStore",
    "TerritorialIngest",
    "Vault",
    "age_band_for_dob",
    "approve_mapping",
    "build_note_import_entry",
    "diff_mappings",
    "household_id_for",
    "is_retrieval_vault_path",
    "load_seed_file",
    "lint_mapping",
    "minimize_person",
    "minimize_seed_document",
    "normalize_name",
    "person_id_for",
    "person_key",
    "profile_rows",
    "propose_mapping",
    "redact_file",
    "redact_rows",
    "run_monthly_property",
    "run_nightly",
    "run_retrieval_retention",
]
