"""The producer that turns a finished research cohort into a coverage number (issue #320).

#256 shipped ``education_coverage()`` and ``coverage_report_markdown()`` as **pure functions
over rows nothing builds**. There was no producer and no command that turned a finished
cohort in the store into the :class:`~mip_contracts.education_projection.ProfileEducationOutcome`
rows they count, so the machinery existed and no measured number could. This module is that
missing rung, and ``mip education-coverage`` is its command.

It is **read-only by construction**, in the same three ways
:mod:`mip_orchestrator.identity_dry_run` is: every function here is typed against
:class:`EducationCoverageStore`, a protocol that declares six reads and no writer, so
``mypy`` rejects a call to any store method that could write; the CLI hands it a store whose
writers it never names; and the tests assert the store is unchanged afterwards.

Four fields have to be assembled from surfaces that already exist, and **three of them have
a wrong answer that is easy to reach and impossible to see afterwards**:

* ``records`` — the profile's **own** education records, never the household's.
  ``ProfileEducationOutcome.__post_init__`` refuses a record attached to another person, so
  handing over a household's records wholesale raises rather than miscounting; that is the
  correct failure and still a failure, so the filter is applied here.
* ``footprint`` — the R1 verdict. ``latest_profile_run`` returning ``None`` means *"no such
  run has been made"* and never *"no footprint"*. Collapsing the two into ``none_found``
  would put a profile nobody triaged into the "unresearchable and no education" cell of the
  missingness cross-tab — the one output that would absorb the mistake silently and the one
  #259 reads to decide whether coverage skews. So a profile with no R1 run is **excluded and
  reported**, never defaulted.
* ``identity_refusals`` — the count of education targets the §3.2 anchoring rule refused.
  #320 called this "the hard one" and asked whether the verdicts are durably recorded
  anywhere. Until #321 they
  were not — the judgment was never *made*. They now are: the mapper retains a refused claim
  as a household-attached evidence record under
  ``education_identity_not_anchored_to_profile``, and the record names the run that produced
  it, so the refusal is attributable to the profile that refused it **without a new column**.
* ``execution_route`` — carried from the frozen
  :class:`~mip_contracts.evaluation.EvaluationExecutionSnapshot` through
  :func:`~mip_contracts.education_projection.execution_route_of`, per profile, and **never
  re-derived from config or the environment** (#304, ADR-0025 §7.2). A research run with no
  evaluation run behind it has no frozen snapshot, so it has no honest route — and a route
  guessed wrong is worse than a profile left out, because the number it labels outlives the
  guess. Such a profile is excluded and reported too.

The report this renders makes no recommendation. It supplies the numbers
#261's go/no-go reads, and
it states what it does **not** cover before it states any of them.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, cast, runtime_checkable

from mip_contracts.config import AppConfig
from mip_contracts.education import EducationRecordDetail
from mip_contracts.education_projection import (
    KNOWN_SEARCH_BACKENDS,
    PROVENANCE_LINE_PREFIX,
    UNKNOWN_SEARCH_BACKEND,
    EducationCoverage,
    ExecutionRoute,
    ProfileEducationOutcome,
    coverage_report_markdown,
    education_coverage,
    execution_route_of,
    panel_search_backend_label,
    search_backend_label,
)
from mip_contracts.enums import CallSite, ClaimCategory
from mip_contracts.evaluation import EvaluationRunDetail
from mip_contracts.evidence import EVIDENCE_ATTACHMENT_REASONS, EvidenceRecord
from mip_contracts.ids import EvaluationRunId, HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.person_profile import PersonProfile, ProfileSupersession
from mip_contracts.research import ResearchRunRecord

from .roster_manifest import RosterManifest, build_roster_manifest

#: The attachment reason the mapper writes when the §3.2 anchoring rule refuses an education
#: claim for the profile being mapped (issue #321).
#:
#: A literal rather than an import from ``mip_research``: this module reads what the *store*
#: holds, and the record was written by whatever mapper ran at the time, which may not be the
#: one this process ships. But an unchecked literal is a string that silently stops matching,
#: so the module refuses to import if it is no longer a member of the closed
#: :data:`~mip_contracts.evidence.EVIDENCE_ATTACHMENT_REASONS` vocabulary. A refusal count
#: that quietly went to zero because a reason was renamed is precisely the failure this whole
#: issue exists to remove.
IDENTITY_REFUSAL_REASON = "education_identity_not_anchored_to_profile"

if IDENTITY_REFUSAL_REASON not in EVIDENCE_ATTACHMENT_REASONS:  # pragma: no cover - import guard
    raise RuntimeError(
        f"{IDENTITY_REFUSAL_REASON!r} is no longer an evidence attachment reason; the "
        "education coverage report would count zero identity refusals and look measured "
        "(#320, #321)"
    )

#: Why a profiled adult is not in the measured cohort. A closed vocabulary, and every member
#: is a statement about **our** coverage of them rather than about the person: a profile
#: nobody researched is not a profile with no education.
EXCLUSION_REASONS: dict[str, str] = {
    "no_deep_research_run": (
        "No R2 deep pass has been made for this profiled adult, so the education target was "
        "never asked. Counting them as `not_found` would report a gap in our own coverage "
        "as a finding about the public web."
    ),
    "no_footprint_verdict": (
        "No R1 triage run has been made for this profiled adult, so there is no "
        "researchability verdict to stratify their missingness by. The store's own read "
        "says `None` means 'no such run has been made', never 'no footprint' — and folding "
        "the two into `none_found` would file an untriaged profile in the cross-tab cell "
        "#259 reads to decide whether coverage skews toward published bios."
    ),
    "no_execution_snapshot": (
        "This adult's deep pass carries no evaluation run, so no frozen execution snapshot "
        "records which route and search backend produced it. A coverage number is "
        "route-bound (ADR-0025 §7.2, #304) and the route may never be re-derived from "
        "config or the environment: the number outlives the guess."
    ),
}


@dataclass(frozen=True)
class ExcludedProfile:
    """One profiled adult the cohort could not honestly measure, and why."""

    household_id: HouseholdId
    person_id: PersonId
    profile_id: ProfileId
    display_name: str
    reason: str

    def __post_init__(self) -> None:
        if self.reason not in EXCLUSION_REASONS:
            raise ValueError(
                f"unknown exclusion reason {self.reason!r}; the vocabulary is closed: "
                f"{sorted(EXCLUSION_REASONS)}"
            )


@dataclass(frozen=True)
class CohortEducationCoverage:
    """One cohort's measured coverage, plus everything it could not measure.

    The two travel together and are rendered together, deliberately. A coverage table whose
    denominator silently omitted the profiles nobody researched would report our own gaps as
    findings about the people in it — which is the failure mode this whole issue is about,
    one level up from the payload gap #321 fixed.
    """

    cohort_label: str
    outcomes: tuple[ProfileEducationOutcome, ...]
    excluded: tuple[ExcludedProfile, ...]

    @property
    def coverage(self) -> EducationCoverage:
        return education_coverage(self.outcomes)

    @property
    def profiles_considered(self) -> int:
        """Live profiled adults across the cohort's households, measured or not."""
        return len(self.outcomes) + len(self.excluded)


REPORT_VERSION = "308-s2-v1"


@dataclass(frozen=True)
class StoredEducationProfile:
    """Stored, person-attributed education available before route eligibility.

    A row is emitted for every live profile in the frozen roster.  It deliberately does
    not call a missing R1/R2 run a negative education result: ``has_usable_evidence`` is
    about records already held, while the three ``missing_*`` flags explain whether the
    narrower route-comparable view can include the profile.
    """

    household_id: HouseholdId
    person_id: PersonId
    profile_id: ProfileId
    has_usable_evidence: bool
    record_count: int
    institution_keys: tuple[str, ...]
    education_kinds: tuple[str, ...]
    date_precisions: tuple[str, ...]
    missing_r1: bool
    missing_r2: bool
    missing_execution_snapshot: bool
    identity_refusals: int

    def as_document(self) -> dict[str, object]:
        return {
            "household_id": str(self.household_id),
            "person_id": str(self.person_id),
            "profile_id": str(self.profile_id),
            "has_usable_evidence": self.has_usable_evidence,
            "record_count": self.record_count,
            "institution_keys": list(self.institution_keys),
            "education_kinds": list(self.education_kinds),
            "date_precisions": list(self.date_precisions),
            "missing_r1": self.missing_r1,
            "missing_r2": self.missing_r2,
            "missing_execution_snapshot": self.missing_execution_snapshot,
            "identity_refusals": self.identity_refusals,
        }


@dataclass(frozen=True)
class EducationCoverageReport:
    """Versioned envelope joining a S1 roster manifest to both coverage views."""

    manifest: RosterManifest
    stored_profiles: tuple[StoredEducationProfile, ...]
    route_coverage: CohortEducationCoverage
    report_version: str = REPORT_VERSION

    @property
    def stored_profiles_with_evidence(self) -> int:
        return sum(row.has_usable_evidence for row in self.stored_profiles)

    def reconcile(self) -> tuple[str, ...]:
        problems = list(self.manifest.reconcile())
        live_ids = {row.profile_id for row in self.manifest.profiles if row.is_effective_owner}
        stored_ids = {row.profile_id for row in self.stored_profiles}
        # ``ProfileEducationOutcome`` intentionally carries a person id, not a profile id:
        # its pure contract predates profile lineage.  Match outcomes through the frozen
        # manifest's live person rows rather than changing that established contract.
        live_person_ids = {
            row.person_id for row in self.manifest.profiles if row.is_effective_owner
        }
        route_ids = {row.person_id for row in self.route_coverage.outcomes}
        excluded_ids = {row.person_id for row in self.route_coverage.excluded}
        if stored_ids != live_ids:
            problems.append("stored profile rows do not reconcile to manifest live profiles")
        if route_ids | excluded_ids != live_person_ids or route_ids & excluded_ids:
            problems.append(
                "route outcomes and exclusions do not reconcile to manifest live profiles"
            )
        return tuple(problems)

    def to_json_bytes(self) -> bytes:
        """Sanitized, deterministic artifact: IDs and aggregates, never names or claim text."""
        document = {
            "report_version": self.report_version,
            "cohort_label": self.manifest.cohort_label,
            "manifest_checksum": self.manifest.manifest_checksum,
            "selection_rule": "effective-owner live profiles from frozen manifest",
            "roster": {
                "households": self.manifest.household_count,
                "profile_rows": self.manifest.profile_count,
                "live_profiles": self.manifest.effective_owner_count,
                "superseded_profiles": self.manifest.superseded_count,
            },
            "stored_evidence": {
                "profiles_with_usable_evidence": self.stored_profiles_with_evidence,
                "denominator": len(self.stored_profiles),
                "profiles": [row.as_document() for row in self.stored_profiles],
            },
            "route_comparable": {
                "eligible": len(self.route_coverage.outcomes),
                "excluded": len(self.route_coverage.excluded),
                "exclusions": [
                    {"profile_id": str(row.profile_id), "reason": row.reason}
                    for row in self.route_coverage.excluded
                ],
            },
        }
        return (json.dumps(document, sort_keys=True, indent=2) + "\n").encode("utf-8")


@runtime_checkable
class EducationCoverageStore(Protocol):
    """The complete surface this producer is allowed to touch. Six reads, no writer.

    Typed rather than probed for with ``getattr``: a store that cannot answer these reads
    cannot produce a coverage number either, and the failure that matters is the one where a
    missing read is quietly treated as an empty answer.
    """

    def list_households(self) -> list[HouseholdId]: ...

    def profiles_for_household(self, household: HouseholdId) -> tuple[PersonProfile, ...]: ...

    def supersessions_for_household(
        self, household: HouseholdId
    ) -> tuple[ProfileSupersession, ...]: ...

    def evidence_records_for(
        self, household: HouseholdId, *, category: ClaimCategory | None = None
    ) -> tuple[EvidenceRecord, ...]: ...

    def latest_profile_run(
        self, profile_id: ProfileId, call_site: CallSite
    ) -> ResearchRunRecord | None: ...

    def get_run(self, run_id: RunId) -> ResearchRunRecord | None: ...

    def run_detail(self, run: EvaluationRunId) -> EvaluationRunDetail | None: ...


def _live_profiles(
    store: EducationCoverageStore, household: HouseholdId
) -> tuple[PersonProfile, ...]:
    """The household's profiled adults a repair has not retired (ADR-0024 §1/§2).

    ``person_profile`` is append-only, so a repair retires a profile without removing it and
    ``profiles_for_household`` keeps returning the tombstoned row. Measuring it would count
    one person twice — once as the live successor and once as the retired profile whose
    slots the baseline's freeze refuses to write — and inflate the "no education" denominator
    with a person who is not a research subject at all.
    """
    superseded = {row.superseded_profile_id for row in store.supersessions_for_household(household)}
    return tuple(
        profile
        for profile in store.profiles_for_household(household)
        if profile.profile_id not in superseded
    )


@dataclass(frozen=True)
class RunProvenance:
    """The labels carried by one run's frozen evaluation snapshot."""

    route: ExecutionRoute
    search_backend: str
    search_backend_recognised: bool
    panel_search_backend: str | None
    route_backends: dict[str, str]


def current_configuration_backend_label(
    config: AppConfig,
    llm_config: Mapping[str, object] | None,
    *,
    task: str = "research_r2",
) -> tuple[str, bool]:
    """Describe the backend a *new* run would use under the loaded configuration.

    This is deliberately separate from :func:`_provenance_for`: a report may show today's
    configuration as a preview, but it must never use that configuration to label a measured
    outcome. The CLI supplies the already-loaded ``AppConfig`` and component ``llm`` block;
    this function performs no file or environment reads.
    """
    components = llm_config if isinstance(llm_config, Mapping) else {}
    execution = components.get("execution")
    execution_kind = execution.get("kind") if isinstance(execution, Mapping) else None
    if execution_kind == "local":
        codex_cli = components.get("codex_cli")
        search_mode = codex_cli.get("search_mode") if isinstance(codex_cli, Mapping) else None
        if not isinstance(search_mode, str) or not search_mode.strip():
            return UNKNOWN_SEARCH_BACKEND, False
        label = f"codex_web_search_{search_mode}"
        return label, label in KNOWN_SEARCH_BACKENDS

    backend: object | None = None
    for entry in config.routing.entries:
        entry_task = getattr(entry.task, "value", entry.task)
        if entry_task == task:
            backend = entry.search_backend
            break
    # ``components.llm.routing`` is the service-facing copy of the app routing table. It
    # remains a useful fallback for callers with a partially materialized AppConfig.
    if backend is None:
        routing = components.get("routing")
        if isinstance(routing, Sequence) and not isinstance(routing, (str, bytes)):
            for entry in routing:
                if not isinstance(entry, Mapping):
                    continue
                if entry.get("task") == task:
                    backend = entry.get("search_backend")
                    break
    if not isinstance(backend, str) or not backend.strip():
        return UNKNOWN_SEARCH_BACKEND, False
    return backend, backend in KNOWN_SEARCH_BACKENDS


def _provenance_for(store: EducationCoverageStore, run: ResearchRunRecord) -> RunProvenance | None:
    """Carry route and backend provenance from the run's frozen snapshot, or ``None``.

    ``None`` is returned rather than a default. Both fields are frozen before the run is
    queued and no worker consults the environment afterwards, which is precisely why they
    are the values a coverage number may be labelled with — and why there is no substitute
    when they are absent. Every route label is read from this same snapshot so a report cannot
    accidentally combine R1/R2/R4 provenance from different runs or today's configuration.
    """
    if run.evaluation_run_id is None:
        return None
    detail = store.run_detail(run.evaluation_run_id)
    if detail is None:
        return None
    snapshot = detail.run.snapshot
    route = execution_route_of(snapshot.execution, snapshot.profile)
    label, recognised = search_backend_label(snapshot)
    route_backends = {
        task: search_backend_label(snapshot, task=task)[0]
        for task in ("research_r1", "research_r2", "research_r4")
    }
    return RunProvenance(
        route=route,
        search_backend=label,
        search_backend_recognised=recognised,
        panel_search_backend=panel_search_backend_label(snapshot),
        route_backends=route_backends,
    )


def _identity_refusals_by_run(records: Iterable[EvidenceRecord]) -> dict[RunId, int]:
    """How many education targets each run had refused under the §3.2 anchoring rule.

    Keyed by run rather than by person because a refused record names **no** person — that
    is the whole of the refusal, and giving it one would be accepting the schooling onto the
    profile the sources did not tie it to. The run is the link: a profile pass's run names
    its profile, so "how many did *this adult's* research refuse" is answerable without a
    column that would have had to store the very attachment the rule declined to make.
    """
    counts: dict[RunId, int] = {}
    for record in records:
        if record.attachment_reason == IDENTITY_REFUSAL_REASON:
            counts[record.run_id] = counts.get(record.run_id, 0) + 1
    return counts


def _effective_evidence_records(records: Sequence[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """Return the current evidence rows, retaining a correction but not what it replaced.

    Evidence is append-only, so a replacement row points *back* to the row it supersedes.
    Filtering on ``supersedes_record_id is None`` would therefore keep the withdrawn row
    and discard its correction.  Coverage is a current stored-evidence census, not a
    history count: only rows no later record has retired may supply its numerator, refusal
    count, or route outcome.
    """
    superseded_ids = {
        record.supersedes_record_id for record in records if record.supersedes_record_id is not None
    }
    return tuple(record for record in records if record.record_id not in superseded_ids)


def _excluded(household: HouseholdId, profile: PersonProfile, reason: str) -> ExcludedProfile:
    """One profiled adult left out of the measurement, named so it can be acted on."""
    return ExcludedProfile(
        household_id=household,
        person_id=profile.person_id,
        profile_id=profile.profile_id,
        display_name=profile.display_name,
        reason=reason,
    )


def measure_cohort(
    store: EducationCoverageStore,
    households: Sequence[HouseholdId],
    *,
    cohort_label: str,
) -> CohortEducationCoverage:
    """Assemble one cohort's outcomes from the store. Reads only; writes nothing.

    Every profiled adult of every named household is either measured or excluded with a
    stated reason. There is no third outcome and nothing is defaulted: the three fields that
    have an easy wrong answer — the footprint verdict, the execution route and the refusal
    count — each cause an exclusion rather than a guess when the store cannot answer them.
    """
    if not cohort_label.strip():
        raise ValueError(
            "a coverage number is reported against the cohort it measured; an unlabelled "
            "one cannot be told apart from any other (#256 §5.2)"
        )
    outcomes: list[ProfileEducationOutcome] = []
    excluded: list[ExcludedProfile] = []

    for household in households:
        records = _effective_evidence_records(
            store.evidence_records_for(household, category=ClaimCategory.education)
        )
        refusals = _identity_refusals_by_run(records)
        for profile in _live_profiles(store, household):
            deep_run = store.latest_profile_run(profile.profile_id, CallSite.R2)
            if deep_run is None:
                excluded.append(_excluded(household, profile, "no_deep_research_run"))
                continue
            triage_run = store.latest_profile_run(profile.profile_id, CallSite.R1)
            # ``None`` here means "no such run has been made", never "no footprint".
            footprint = triage_run.footprint_verdict if triage_run is not None else None
            if footprint is None:
                excluded.append(_excluded(household, profile, "no_footprint_verdict"))
                continue
            provenance = _provenance_for(store, deep_run)
            if provenance is None:
                excluded.append(_excluded(household, profile, "no_execution_snapshot"))
                continue
            outcomes.append(
                ProfileEducationOutcome(
                    household_id=household,
                    person_id=profile.person_id,
                    footprint=footprint,
                    execution_route=provenance.route,
                    search_backend=provenance.search_backend,
                    search_backend_recognised=provenance.search_backend_recognised,
                    panel_search_backend=provenance.panel_search_backend,
                    route_backends=provenance.route_backends,
                    # This profile's own records and never the household's (ADR-0023 §5).
                    records=tuple(
                        record for record in records if record.person_id == profile.person_id
                    ),
                    identity_refusals=refusals.get(deep_run.run_id, 0),
                )
            )

    return CohortEducationCoverage(
        cohort_label=cohort_label,
        outcomes=tuple(outcomes),
        excluded=tuple(excluded),
    )


def _stored_profile(
    store: EducationCoverageStore,
    household: HouseholdId,
    profile: PersonProfile,
    records: Sequence[EvidenceRecord],
    refusals_by_run: Mapping[RunId, int],
) -> StoredEducationProfile:
    """Read one profile's effective, own-person payload without requiring a research route."""
    details = [
        cast(EducationRecordDetail, record.detail)
        for record in records
        if record.person_id == profile.person_id
        and isinstance(record.detail, EducationRecordDetail)
    ]
    r1 = store.latest_profile_run(profile.profile_id, CallSite.R1)
    r2 = store.latest_profile_run(profile.profile_id, CallSite.R2)
    return StoredEducationProfile(
        household_id=household,
        person_id=profile.person_id,
        profile_id=profile.profile_id,
        has_usable_evidence=bool(details),
        record_count=len(details),
        institution_keys=tuple(sorted({detail.institution_key for detail in details})),
        education_kinds=tuple(sorted({detail.subtype.value for detail in details})),
        date_precisions=tuple(sorted({detail.date_precision.value for detail in details})),
        missing_r1=r1 is None or r1.footprint_verdict is None,
        missing_r2=r2 is None,
        missing_execution_snapshot=r2 is None or _provenance_for(store, r2) is None,
        identity_refusals=0 if r2 is None else refusals_by_run.get(r2.run_id, 0),
    )


def build_education_coverage_report(
    store: EducationCoverageStore,
    households: Sequence[HouseholdId],
    *,
    cohort_label: str,
) -> EducationCoverageReport:
    """Build the S2 report with stored evidence before the frozen-route filter.

    The manifest deduplicates household input and supplies the sole denominator.  Both
    stored and route views then read those exact households, so a profile with imported
    education but no R2 remains visible in stored coverage and explicit in route exclusion.
    """
    manifest = build_roster_manifest(store, households, cohort_label=cohort_label)
    stored: list[StoredEducationProfile] = []
    for household in manifest.households:
        records = _effective_evidence_records(
            store.evidence_records_for(household, category=ClaimCategory.education)
        )
        refusals = _identity_refusals_by_run(records)
        stored.extend(
            _stored_profile(store, household, profile, records, refusals)
            for profile in _live_profiles(store, household)
        )
    report = EducationCoverageReport(
        manifest=manifest,
        stored_profiles=tuple(
            sorted(stored, key=lambda row: (str(row.household_id), str(row.profile_id)))
        ),
        route_coverage=measure_cohort(store, manifest.households, cohort_label=cohort_label),
    )
    problems = report.reconcile()
    if problems:
        raise ValueError("education coverage report cannot reconcile: " + "; ".join(problems))
    return report


def excluded_profiles_note(measured: CohortEducationCoverage) -> str | None:
    """The sentence that keeps the denominator honest, or ``None`` when it is already.

    Rendered **above** the coverage table rather than below it. A caveat a reader reaches
    after the numbers is a caveat they reach after forming a view of them, and the whole
    reason this report states what it is not before it states any number is that a coverage
    table read without that sentence turns into a ranking of households.
    """
    if not measured.excluded:
        return None
    considered = measured.profiles_considered
    return (
        f"**This number covers {len(measured.outcomes)} of {considered} live profiled adults "
        f"in the cohort.** {len(measured.excluded)} are excluded below and counted in no cell "
        "of any table here. An excluded profile is a gap in **our** coverage of them, never a "
        "finding that they have no education — folding one into `not_found` would report our "
        "own missing run as a fact about a person."
    )


def excluded_profiles_section(measured: CohortEducationCoverage) -> str:
    """The named list of who was left out and why. Empty string when nobody was."""
    if not measured.excluded:
        return ""
    lines = [
        "## Profiles this measurement does not cover",
        "",
        "Named rather than counted, so the exclusions can be acted on. Each reason is a "
        "statement about a run that was not made, not about the person.",
        "",
        "| Profiled adult | Household | Why not measured |",
        "| :--- | :--- | :--- |",
    ]
    lines.extend(
        f"| {row.display_name} | `{row.household_id}` | `{row.reason}` |"
        for row in sorted(
            measured.excluded, key=lambda row: (str(row.household_id), row.display_name)
        )
    )
    lines.extend(["", "| Reason | What it means |", "| :--- | :--- |"])
    used = sorted({row.reason for row in measured.excluded})
    lines.extend(f"| `{reason}` | {EXCLUSION_REASONS[reason]} |" for reason in used)
    lines.append("")
    return "\n".join(lines)


def cohort_report_markdown(
    measured: CohortEducationCoverage,
    *,
    config: AppConfig | None = None,
    llm_config: Mapping[str, object] | None = None,
) -> str:
    """The whole document: the §5.2 report, plus what it does not cover.

    The §5.2 renderer is called unchanged and its output is not edited — the exclusions ride
    in through its own ``excluded_profiles_note`` parameter and as a section after it, so
    what #256 froze stays what #256 froze. When the caller supplies the loaded configuration, a
    clearly separated preview says how new runs would be labelled. That preview is never a
    measurement of the already-frozen outcomes above it.
    """
    report = coverage_report_markdown(
        measured.coverage,
        cohort_label=measured.cohort_label,
        excluded_profiles_note=excluded_profiles_note(measured),
    )
    if not measured.outcomes and measured.excluded:
        empty_cohort_line = (
            f"{PROVENANCE_LINE_PREFIX} none — this cohort contains no profiled adults, so "
            "no route produced it and no coverage number here is route-labelled."
        )
        unavailable_line = (
            f"{PROVENANCE_LINE_PREFIX} unavailable — 0 of "
            f"{measured.profiles_considered} live profiled adults have the frozen execution "
            "metadata required for a route-comparable measurement. No historical route or "
            "backend is inferred from today's configuration."
        )
        if empty_cohort_line not in report:  # pragma: no cover - pure renderer contract
            raise RuntimeError("empty route subset has no provenance line to qualify")
        report = report.replace(empty_cohort_line, unavailable_line, 1)
    if config is not None:
        backend, recognised = current_configuration_backend_label(config, llm_config)
        if backend == UNKNOWN_SEARCH_BACKEND:
            qualifier = " (backend metadata unavailable)"
        elif not recognised:
            qualifier = " (unrecognised backend label retained verbatim)"
        else:
            qualifier = ""
        preview = (
            "**Current configuration preview — NOT measured coverage:** current "
            f"configuration would label new runs: `{backend}`{qualifier}."
        )
        marker = "## Coverage\n"
        if marker not in report:  # pragma: no cover - coverage_report_markdown always emits it
            raise RuntimeError("coverage report has no coverage section for config preview")
        report = report.replace(marker, f"{preview}\n\n{marker}", 1)
    section = excluded_profiles_section(measured)
    return f"{report}\n{section}" if section else report


def coverage_report_with_stored_evidence(
    report: EducationCoverageReport,
    *,
    config: AppConfig | None = None,
    llm_config: Mapping[str, object] | None = None,
) -> str:
    """Human-readable companion to the JSON envelope, keeping the two denominators apart."""
    stored_denominator = len(report.stored_profiles)
    lines = [
        f"**Stored-evidence report version:** `{report.report_version}`  ",
        f"**Frozen manifest checksum:** `{report.manifest.manifest_checksum}`",
        "",
        "## Stored-evidence coverage",
        "",
        f"{report.stored_profiles_with_evidence} of {stored_denominator} live profiles have usable, "
        "person-attributed education evidence already stored. This view includes imported evidence "
        "without an R1/R2 run; missing research is unknown, not `not_found`.",
        "",
    ]
    route_report = cohort_report_markdown(
        report.route_coverage, config=config, llm_config=llm_config
    )
    marker = "## Coverage\n"
    stored_section = "\n".join(lines) + "\n\n"
    if marker not in route_report:  # pragma: no cover - pure renderer contract
        raise RuntimeError("coverage report has no coverage section for stored evidence")
    return route_report.replace(marker, stored_section + marker, 1)


__all__ = [
    "EXCLUSION_REASONS",
    "IDENTITY_REFUSAL_REASON",
    "CohortEducationCoverage",
    "EducationCoverageReport",
    "EducationCoverageStore",
    "ExcludedProfile",
    "RunProvenance",
    "StoredEducationProfile",
    "REPORT_VERSION",
    "build_education_coverage_report",
    "current_configuration_backend_label",
    "cohort_report_markdown",
    "coverage_report_with_stored_evidence",
    "excluded_profiles_note",
    "excluded_profiles_section",
    "measure_cohort",
]
