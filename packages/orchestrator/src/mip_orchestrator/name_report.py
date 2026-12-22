"""Read-only stored-claim report for current name-matching semantics (#314 S4)."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Protocol, runtime_checkable

from mip_contracts.domain import HouseholdSnapshot
from mip_contracts.evidence import EvidenceRecord
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.name_forms import NameForm, candidate_forms_in_text, forms_identify
from mip_contracts.person_profile import PersonProfile
from mip_contracts.research import ResearchRunRecord
from mip_contracts.seed_identity import select_research_person

MISMATCH_REASON = "named_slot_semantic_mismatch"
RELATIVE_REASON = "named_slot_identifies_relative_not_subject"
RELATIVE_ATTACHMENT_REASON = "claim_attributes_to_relative_not_subject"


@runtime_checkable
class NameReportStore(Protocol):
    """The complete store surface the report may read; it deliberately has no writers."""

    def list_households(self) -> list[HouseholdId]: ...

    def snapshot(self, household: HouseholdId) -> HouseholdSnapshot: ...

    def evidence_records_for(self, household: HouseholdId) -> tuple[EvidenceRecord, ...]: ...

    def research_runs_for_household(
        self, household: HouseholdId
    ) -> tuple[ResearchRunRecord, ...]: ...

    def profile_for_person(
        self, household: HouseholdId, person: PersonId
    ) -> PersonProfile | None: ...


@dataclass(frozen=True)
class NameMapper:
    """Mapper entry points injected by the composition root without a package dependency."""

    check_semantics: Callable[..., str | None]
    subject_names: Callable[..., tuple[tuple[NameForm, ...], tuple[NameForm, ...]]]
    profile_names: Callable[..., tuple[tuple[NameForm, ...], tuple[NameForm, ...]]]
    identity_prompt_versions: frozenset[str]


@dataclass(frozen=True)
class NameReportRow:
    run_id: str
    claim_id: str
    household_id: str
    stored_subject_full_name: str
    reason_before: str
    reason_after: str
    would_change: bool
    context_status: str = "available"


@dataclass(frozen=True)
class UnattestedCandidate:
    run_id: str
    claim_id: str
    household_id: str
    stored_subject_full_name: str
    candidate_forms: tuple[str, ...]


@dataclass(frozen=True)
class NameReport:
    households_scanned: int
    runs_scanned: int
    claims: tuple[NameReportRow, ...]
    unattested_candidates: tuple[UnattestedCandidate, ...]
    admission_note: str = (
        "would_change describes only the name gate. Run `mip remap <run_id>` to determine "
        "admission under every current identity, source, date, category, and slot guard."
    )

    @property
    def has_changes(self) -> bool:
        return any(row.would_change for row in self.claims)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _subject_context(
    store: NameReportStore,
    mapper: NameMapper,
    run: ResearchRunRecord,
    snapshot: HouseholdSnapshot,
) -> tuple[str, tuple[NameForm, ...], tuple[NameForm, ...], str]:
    if run.person_id is not None:
        person = next((row for row in snapshot.people if row.person_id == run.person_id), None)
        profile = store.profile_for_person(snapshot.household_id, run.person_id)
        stored_name = person.full_name if person is not None else ""
        if person is None or profile is None or profile.profile_id != run.profile_id:
            return stored_name, (), (), "run_person_profile_unavailable"
        subjects, relatives = mapper.profile_names(snapshot, profile)
        return stored_name, subjects, relatives, "available"

    person = select_research_person(snapshot.people)
    if person is None:
        return "", (), (), "household_subject_unavailable"
    subjects, relatives = mapper.subject_names(snapshot)
    return person.full_name, subjects, relatives, "available"


def _credible_name_surface(source: str, claim_text: str, surname: str) -> bool:
    """Keep natural names and bounded list-style surname-first forms, without case cues."""
    words = re.findall(r"[^\W\d_]+(?:[-'’][^\W\d_]+)*", source)
    normalized = [word.casefold() for word in words]
    if len(normalized) < 2:
        return False
    if normalized[-1] == surname:
        return True
    if normalized[0] != surname:
        return False
    if re.search(rf"\b{re.escape(words[0])}\s*,\s*", source, re.IGNORECASE):
        return True
    match = re.search(re.escape(source), claim_text, re.IGNORECASE)
    if match is None:
        return False
    return bool(re.match(r"\s*(?:[,;&]|\band\b)", claim_text[match.end() :], re.I))


def _unattested_candidates(
    claim_text: str, subject_forms: Sequence[NameForm], relative_forms: Sequence[NameForm]
) -> tuple[str, ...]:
    candidates: list[str] = []
    comparable_lengths = {len(form.comparable) for form in subject_forms}
    for surname in dict.fromkeys(form.surname for form in subject_forms):
        for candidate in candidate_forms_in_text(claim_text, surname):
            source = " ".join(candidate.source.split())
            if len(candidate.comparable) not in comparable_lengths:
                continue
            if not _credible_name_surface(source, claim_text, surname):
                continue
            if forms_identify(candidate, subject_forms) or forms_identify(
                candidate, relative_forms
            ):
                continue
            if source not in candidates:
                candidates.append(source)
    return tuple(candidates)


def build_name_report(
    store: NameReportStore,
    mapper: NameMapper,
    *,
    household: HouseholdId | None = None,
) -> NameReport:
    """Recompute the name gate without predicting what the full remap will admit."""

    households = [household] if household is not None else sorted(store.list_households())
    rows: list[NameReportRow] = []
    unattested: list[UnattestedCandidate] = []
    runs_scanned = 0
    for household_id in households:
        snapshot = store.snapshot(household_id)
        relative_ids_by_run: dict[str, set[str]] = {}
        for record in store.evidence_records_for(household_id):
            if record.attachment_reason == RELATIVE_ATTACHMENT_REASON:
                relative_ids_by_run.setdefault(str(record.run_id), set()).add(str(record.claim_id))

        for run in store.research_runs_for_household(household_id):
            runs_scanned += 1
            stored_name, subject_forms, relative_forms, context_status = _subject_context(
                store, mapper, run, snapshot
            )
            relative_ids = relative_ids_by_run.get(str(run.run_id), set())
            for claim in run.claims:
                candidates = (
                    _unattested_candidates(claim.claim, subject_forms, relative_forms)
                    if context_status == "available"
                    else ()
                )
                if candidates:
                    unattested.append(
                        UnattestedCandidate(
                            run_id=str(run.run_id),
                            claim_id=str(claim.claim_id),
                            household_id=str(household_id),
                            stored_subject_full_name=stored_name,
                            candidate_forms=candidates,
                        )
                    )
                before_reason = (
                    claim.quarantine_reason
                    if claim.quarantine_reason in {MISMATCH_REASON, RELATIVE_REASON}
                    else (RELATIVE_REASON if str(claim.claim_id) in relative_ids else None)
                )
                if before_reason is None:
                    continue
                after_reason = before_reason
                if context_status == "available":
                    after_reason = (
                        mapper.check_semantics(
                            claim,
                            subject_names=subject_forms,
                            relative_names=relative_forms,
                            require_subject_identity=(
                                run.prompt_version in mapper.identity_prompt_versions
                            ),
                        )
                        or "none"
                    )
                rows.append(
                    NameReportRow(
                        run_id=str(run.run_id),
                        claim_id=str(claim.claim_id),
                        household_id=str(household_id),
                        stored_subject_full_name=stored_name,
                        reason_before=before_reason,
                        reason_after=after_reason,
                        would_change=before_reason != after_reason,
                        context_status=context_status,
                    )
                )
    return NameReport(
        households_scanned=len(households),
        runs_scanned=runs_scanned,
        claims=tuple(sorted(rows, key=lambda row: (row.run_id, row.claim_id))),
        unattested_candidates=tuple(sorted(unattested, key=lambda row: (row.run_id, row.claim_id))),
    )


__all__ = [
    "MISMATCH_REASON",
    "RELATIVE_ATTACHMENT_REASON",
    "RELATIVE_REASON",
    "NameMapper",
    "NameReport",
    "NameReportRow",
    "NameReportStore",
    "UnattestedCandidate",
    "build_name_report",
]
